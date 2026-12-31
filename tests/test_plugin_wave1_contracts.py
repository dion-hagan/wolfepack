"""Hermetic tests for WolfeDen Wave 1 plugin contract expansion (wp-3qi.9):
chatCards, schedules, notifiers, and savedViews.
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


def _base_manifest(*, runtime_kind: str = "subprocess_rpc", contracts: dict | None = None, contributes: dict | None = None) -> dict:
    runtime: dict = {"kind": runtime_kind}
    if runtime_kind == "subprocess_rpc":
        runtime["entry"] = "worker.py"
    return {
        "schema": pc.MANIFEST_SCHEMA,
        "id": "local.wave-one-demo",
        "name": "Wave 1 Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": contracts if contracts is not None else {
            "ui.chat_cards": "^1.0.0",
            "schedules.declarative": "^1.0.0",
            "notifier.v1": "^1.0.0",
            "ui.saved_views": "^1.0.0",
        },
        "runtime": runtime,
        "contributes": contributes if contributes is not None else {},
    }


def _valid_chat_card(**overrides) -> dict:
    card = {
        "id": "deploy-summary",
        "fence": "deploy-card",
        "slot": "thread.card",
        "mode": "sandboxed-iframe",
        "entry": "ui/deploy-card.html",
        "title": "Deploy Summary",
        "maxHeightPx": 320,
    }
    card.update(overrides)
    return card


def _valid_schedule(**overrides) -> dict:
    sched = {
        "id": "bridge-heartbeat",
        "cron": "*/15 * * * *",
        "action": "rpc:check_bridge",
        "description": "Poll bridge health every 15 minutes.",
        "enabledByDefault": True,
        "offlinePolicy": "standby_degraded",
        "minGapSec": 60,
    }
    sched.update(overrides)
    return sched


def _valid_notifier(**overrides) -> dict:
    notif = {
        "id": "desk-lamp",
        "name": "Desk Lamp Alert",
        "signals": ["incident", "attention"],
        "action": "rpc:send_alert",
        "cooldownSec": 30,
        "quietHours": {
            "startHour": 22,
            "endHour": 7,
            "bypassSignals": ["incident"],
        },
        "offlinePolicy": "standby_degraded",
    }
    notif.update(overrides)
    return notif


def _valid_saved_view(**overrides) -> dict:
    view = {
        "id": "triage-queue",
        "label": "Triage Queue",
        "description": "Open high-priority bugs and tasks.",
        "layout": "kanban",
        "groupBy": "priority",
        "sortBy": "updated",
        "filters": {
            "status": ["open", "in_progress"],
            "priority": [0, 1],
            "labels": ["wave1", "plugin:core", "v1.0_beta-2"],
            "issueTypes": ["task", "bug"],
            "search": "contract",
            "hasParent": True,
        },
    }
    view.update(overrides)
    return view


def _valid_theme() -> dict:
    return {
        "id": "wave-one-slate",
        "label": "Wave One Slate",
        "scheme": "dark",
        "tokens": {
            "bg": "#0e1116",
            "sidebar": "#11161d",
            "surface": "#161b22",
            "surface2": "#1c222b",
            "border": "#2a323d",
            "borderStrong": "#3b4554",
            "text": "#e6edf3",
            "muted": "#8b949e",
            "dim": "#6e7681",
            "accent": "#58a6ff",
            "ok": "#3fb950",
            "warn": "#d29922",
            "danger": "#f85149",
        },
    }


def _error_codes(result: dict) -> set[str]:
    return {e["code"] for e in result["errors"]}


class TestWave1CoreContracts(unittest.TestCase):
    def test_additive_surfaces_and_existing_versions_preserved(self) -> None:
        reg = pc.load_core_contracts()
        contracts = reg["contracts"]
        expected = {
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
        }
        for surface, ver in expected.items():
            self.assertEqual(contracts.get(surface), ver, f"surface {surface}")

    def test_thread_card_slot_registered_non_exclusive(self) -> None:
        reg = pc.load_core_contracts()
        pat, spec = pc.match_v1_ui_slot("thread.card", reg)
        self.assertEqual(pat, "thread.card")
        self.assertEqual(
            spec,
            {
                "exclusive": False,
                "maxOwners": None,
                "backingModule": "js/plugin-slots.js",
            },
        )


class TestWave1ChatCards(unittest.TestCase):
    def test_valid_chat_card_and_preflight_ready(self) -> None:
        minimal = {"id": "mini-card", "fence": "mini-card", "entry": "ui/mini.html"}
        manifest = _base_manifest(
            contracts={"ui.chat_cards": "^1.0.0"},
            contributes={"chatCards": [_valid_chat_card(), minimal]},
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")
        self.assertFalse(pf["blocksUpdate"])

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        ok_res = pc.validate_manifest(_base_manifest(contributes={"chatCards": []}))
        self.assertTrue(ok_res["ok"], ok_res["errors"])

        too_many = [
            _valid_chat_card(id=f"card-{i}", fence=f"fence-{i}")
            for i in range(pc.MAX_CHAT_CARDS_PER_PLUGIN + 1)
        ]
        bad_res = pc.validate_manifest(_base_manifest(contributes={"chatCards": too_many}))
        self.assertFalse(bad_res["ok"])
        self.assertIn("TOO_MANY_CHAT_CARDS", _error_codes(bad_res))

    def test_reserved_fences_and_duplicates_rejected(self) -> None:
        for reserved in sorted(pc.RESERVED_CHAT_CARD_FENCES):
            res = pc.validate_manifest(
                _base_manifest(contributes={"chatCards": [_valid_chat_card(fence=reserved)]})
            )
            self.assertFalse(res["ok"], f"expected reserved fence {reserved!r} to fail")
            self.assertIn("RESERVED_CHAT_CARD_FENCE", _error_codes(res))

        dup = pc.validate_manifest(
            _base_manifest(
                contributes={
                    "chatCards": [
                        _valid_chat_card(id="card-one", fence="same-fence"),
                        _valid_chat_card(id="card-one", fence="same-fence"),
                    ]
                }
            )
        )
        codes = _error_codes(dup)
        self.assertIn("DUPLICATE_CHAT_CARD_ID", codes)
        self.assertIn("DUPLICATE_CHAT_CARD_FENCE", codes)

    def test_entry_traversal_scheme_and_extension_rejected(self) -> None:
        bad_entries = [
            "../secret.html",
            "ui/../../secret.html",
            "ui/%2e%2e/secret.html",
            "ui/%252e%252e/secret.html",
            "/abs/card.html",
            "C:\\evil\\card.html",
            "https://evil.example/card.html",
            "javascript:alert(1).html",
            "data:text/html,hi.html",
            "ui/card.html?a=1",
            "ui/card.html#frag",
            "ui/card.js",
            "ui/card.svg",
            "ui/card.htm",
            "ui/card.html.js",
            "ui/card.html\n",
        ]
        for entry in bad_entries:
            res = pc.validate_manifest(
                _base_manifest(contributes={"chatCards": [_valid_chat_card(entry=entry)]})
            )
            self.assertFalse(res["ok"], f"expected entry {entry!r} to fail")
            self.assertIn("INVALID_CHAT_CARD_ENTRY", _error_codes(res))

    def test_slot_mode_title_and_height_bounds(self) -> None:
        res = pc.validate_manifest(
            _base_manifest(
                contributes={
                    "chatCards": [
                        _valid_chat_card(
                            slot="header.status",
                            mode="unsandboxed",
                            title="<b>Bad</b>",
                            maxHeightPx=True,
                        )
                    ]
                }
            )
        )
        codes = _error_codes(res)
        self.assertIn("INVALID_CHAT_CARD_SLOT", codes)
        self.assertIn("INVALID_CHAT_CARD_MODE", codes)
        self.assertIn("INVALID_CHAT_CARD_TITLE", codes)
        self.assertIn("INVALID_CHAT_CARD_MAX_HEIGHT", codes)

        for bad_h in (59, 2401, "320"):
            r2 = pc.validate_manifest(
                _base_manifest(contributes={"chatCards": [_valid_chat_card(maxHeightPx=bad_h)]})
            )
            self.assertIn("INVALID_CHAT_CARD_MAX_HEIGHT", _error_codes(r2))

        for ok_h in (60, 2400):
            r3 = pc.validate_manifest(
                _base_manifest(contributes={"chatCards": [_valid_chat_card(maxHeightPx=ok_h)]})
            )
            self.assertTrue(r3["ok"], r3["errors"])


class TestWave1Schedules(unittest.TestCase):
    def test_valid_schedule_and_preflight_ready(self) -> None:
        minimal = {"id": "nightly-sync", "cron": "0 9 * * 1-5", "action": "rpc:sync_now"}
        manifest = _base_manifest(
            contracts={"schedules.declarative": "^1.0.0"},
            contributes={"schedules": [_valid_schedule(), minimal]},
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        self.assertTrue(pc.validate_manifest(_base_manifest(contributes={"schedules": []}))["ok"])
        too_many = [_valid_schedule(id=f"sched-{i}") for i in range(pc.MAX_SCHEDULES_PER_PLUGIN + 1)]
        res = pc.validate_manifest(_base_manifest(contributes={"schedules": too_many}))
        self.assertIn("TOO_MANY_SCHEDULES", _error_codes(res))

    def test_cron_and_action_shell_injection_rejected(self) -> None:
        bad_crons = [
            "* * * *",
            "0 * * * * *",
            "0 9 * * *; rm -rf /",
            "0 9 * * $(id)",
            "0 9 * * `whoami`",
            "0 9 * * * | cat",
            "0\t9 * * *",
            "*/15 * * * *\n",
            "@daily",
        ]
        for cron in bad_crons:
            res = pc.validate_manifest(
                _base_manifest(contributes={"schedules": [_valid_schedule(cron=cron)]})
            )
            self.assertIn("INVALID_SCHEDULE_CRON", _error_codes(res), f"cron={cron!r}")

        bad_actions = [
            "sh:echo hi",
            "bash -c id",
            "check_bridge",
            "rpc:",
            "rpc:check;rm",
            "rpc:check$(id)",
            "rpc:check\n",
            "rpc:" + ("a" * 65),
        ]
        for action in bad_actions:
            res = pc.validate_manifest(
                _base_manifest(contributes={"schedules": [_valid_schedule(action=action)]})
            )
            self.assertIn("INVALID_SCHEDULE_ACTION", _error_codes(res), f"action={action!r}")

    def test_optional_schedule_fields_validated(self) -> None:
        res = pc.validate_manifest(
            _base_manifest(
                contributes={
                    "schedules": [
                        _valid_schedule(
                            description="x" * 201,
                            enabledByDefault=1,
                            offlinePolicy="drop",
                            minGapSec=True,
                        )
                    ]
                }
            )
        )
        codes = _error_codes(res)
        self.assertIn("INVALID_SCHEDULE_DESCRIPTION", codes)
        self.assertIn("INVALID_SCHEDULE_ENABLED", codes)
        self.assertIn("INVALID_SCHEDULE_OFFLINE_POLICY", codes)
        self.assertIn("INVALID_SCHEDULE_MIN_GAP", codes)

        for ok_policy in ("standby_degraded", "skip", "pause"):
            r = pc.validate_manifest(
                _base_manifest(contributes={"schedules": [_valid_schedule(offlinePolicy=ok_policy)]})
            )
            self.assertTrue(r["ok"], r["errors"])


class TestWave1Notifiers(unittest.TestCase):
    def test_valid_notifier_and_preflight_ready(self) -> None:
        minimal = {
            "id": "ping-bot",
            "name": "Ping Bot",
            "signals": ["incident", "attention", "celebrate", "calm"],
            "action": "rpc:notify.dispatch",
        }
        manifest = _base_manifest(
            contracts={"notifier.v1": "^1.0.0"},
            contributes={"notifiers": [_valid_notifier(), minimal]},
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        self.assertTrue(pc.validate_manifest(_base_manifest(contributes={"notifiers": []}))["ok"])
        too_many = [_valid_notifier(id=f"notif-{i}") for i in range(pc.MAX_NOTIFIERS_PER_PLUGIN + 1)]
        res = pc.validate_manifest(_base_manifest(contributes={"notifiers": too_many}))
        self.assertIn("TOO_MANY_NOTIFIERS", _error_codes(res))

    def test_notifier_invalid_fields_rejected(self) -> None:
        res = pc.validate_manifest(
            _base_manifest(
                contributes={
                    "notifiers": [
                        _valid_notifier(
                            name="<script>x</script>",
                            signals=["incident", "incident", "bogus"],
                            action="curl https://evil",
                            cooldownSec=False,
                            quietHours={"startHour": 24, "endHour": True, "bypassSignals": ["bogus"]},
                            offlinePolicy="skip",
                        )
                    ]
                }
            )
        )
        codes = _error_codes(res)
        self.assertIn("INVALID_NOTIFIER_NAME", codes)
        self.assertIn("INVALID_NOTIFIER_SIGNALS", codes)
        self.assertIn("INVALID_NOTIFIER_ACTION", codes)
        self.assertIn("INVALID_NOTIFIER_COOLDOWN", codes)
        self.assertIn("INVALID_NOTIFIER_QUIET_HOURS", codes)
        self.assertIn("INVALID_NOTIFIER_OFFLINE_POLICY", codes)

        for ok_policy in ("standby_degraded", "drop", "queue"):
            r = pc.validate_manifest(
                _base_manifest(contributes={"notifiers": [_valid_notifier(offlinePolicy=ok_policy)]})
            )
            self.assertTrue(r["ok"], r["errors"])


class TestWave1SavedViews(unittest.TestCase):
    def test_valid_saved_view_allowed_on_declarative_and_subprocess(self) -> None:
        minimal = {"id": "empty-filters", "label": "Empty Filters", "filters": {}}
        for kind in ("declarative", "subprocess_rpc"):
            contributes: dict = {"savedViews": [_valid_saved_view(), minimal]}
            if kind == "declarative":
                contributes["themes"] = [_valid_theme()]
            manifest = _base_manifest(
                runtime_kind=kind,
                contracts={"ui.saved_views": "^1.0.0"},
                contributes=contributes,
            )
            res = pc.validate_manifest(manifest)
            self.assertTrue(res["ok"], f"{kind}: {res['errors']}")
            pf = pc.preflight_plugin(manifest)
            self.assertEqual(pf["verdict"], "READY")

    def test_reserved_view_ids_and_duplicates_rejected(self) -> None:
        for reserved in sorted(pc.RESERVED_SAVED_VIEW_IDS):
            res = pc.validate_manifest(
                _base_manifest(contributes={"savedViews": [_valid_saved_view(id=reserved)]})
            )
            self.assertIn("RESERVED_SAVED_VIEW_ID", _error_codes(res), f"reserved={reserved!r}")

        dup = pc.validate_manifest(
            _base_manifest(
                contributes={
                    "savedViews": [
                        _valid_saved_view(id="dup-view"),
                        _valid_saved_view(id="dup-view"),
                    ]
                }
            )
        )
        self.assertIn("DUPLICATE_SAVED_VIEW_ID", _error_codes(dup))

    def test_unknown_filter_key_and_bad_filter_values_rejected(self) -> None:
        res = pc.validate_manifest(
            _base_manifest(
                contributes={
                    "savedViews": [
                        _valid_saved_view(
                            layout="grid",
                            groupBy="owner",
                            sortBy="random",
                            filters={
                                "status": ["archived"],
                                "priority": [True, 5],
                                "labels": ["bad label!"],
                                "issueTypes": ["story"],
                                "search": "<b>xss</b>",
                                "hasParent": "yes",
                                "sqlWhere": "1=1",
                            },
                        )
                    ]
                }
            )
        )
        codes = _error_codes(res)
        self.assertIn("INVALID_SAVED_VIEW_LAYOUT", codes)
        self.assertIn("INVALID_SAVED_VIEW_GROUP_BY", codes)
        self.assertIn("INVALID_SAVED_VIEW_SORT_BY", codes)
        self.assertIn("UNKNOWN_SAVED_VIEW_FILTER_KEY", codes)
        self.assertIn("INVALID_SAVED_VIEW_FILTER", codes)

    def test_max_limit_enforced(self) -> None:
        too_many = [_valid_saved_view(id=f"view-{i}") for i in range(pc.MAX_SAVED_VIEWS_PER_PLUGIN + 1)]
        res = pc.validate_manifest(_base_manifest(contributes={"savedViews": too_many}))
        self.assertIn("TOO_MANY_SAVED_VIEWS", _error_codes(res))


class TestWave1RuntimeBoundariesAndRegressions(unittest.TestCase):
    def test_declarative_blocks_chat_cards_schedules_and_notifiers(self) -> None:
        manifest = _base_manifest(
            runtime_kind="declarative",
            contributes={
                "savedViews": [_valid_saved_view()],
                "chatCards": [_valid_chat_card()],
                "schedules": [_valid_schedule()],
                "notifiers": [_valid_notifier()],
            },
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        blocked_fields = {e["field"] for e in res["errors"] if e["code"] == "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED"}
        self.assertEqual(
            blocked_fields,
            {"contributes.chatCards", "contributes.schedules", "contributes.notifiers"},
        )
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "BLOCKED")

    def test_all_four_wave1_surfaces_together_ready(self) -> None:
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={
                "chatCards": [_valid_chat_card()],
                "schedules": [_valid_schedule()],
                "notifiers": [_valid_notifier()],
                "savedViews": [_valid_saved_view()],
            },
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")
        self.assertFalse(pf["blocksUpdate"])

    def test_unhashable_enum_values_fail_validation_cleanly(self) -> None:
        sched = _valid_schedule()
        sched["offlinePolicy"] = ["standby_degraded"]
        notif = _valid_notifier()
        notif["offlinePolicy"] = {"mode": "drop"}
        view = _valid_saved_view()
        view["layout"] = ["lanes"]
        view["groupBy"] = {"by": "priority"}
        view["sortBy"] = ["priority"]
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={
                "schedules": [sched],
                "notifiers": [notif],
                "savedViews": [view],
            },
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        codes = {e["code"] for e in res["errors"]}
        self.assertTrue(
            {
                "INVALID_SCHEDULE_OFFLINE_POLICY",
                "INVALID_NOTIFIER_OFFLINE_POLICY",
                "INVALID_SAVED_VIEW_LAYOUT",
                "INVALID_SAVED_VIEW_GROUP_BY",
                "INVALID_SAVED_VIEW_SORT_BY",
            }.issubset(codes),
            res["errors"],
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
