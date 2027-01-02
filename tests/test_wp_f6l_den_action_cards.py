"""Hermetic regression tests for wp-f6l (brg_b18804efa9):
fresh/sandbox Den Lead & Alpha seats must emit fenced action-cards instead of
plain-text "Reply with 1, 2, or 3" menus even with zero synced home-dir skills.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import bootstrap_contract as bc  # noqa: E402
import codex_bootstrap as cb  # noqa: E402
import server as _server  # noqa: E402
import thread_rotation as _tr  # noqa: E402


class TestWpF6lSeatPreambles(unittest.TestCase):
    def _assert_interactive_card_directive(self, preamble: str) -> None:
        self.assertIn("```action-card", preamble)
        self.assertIn('"id"', preamble)
        self.assertIn('"title"', preamble)
        self.assertIn('"options"', preamble)
        self.assertIn('"label"', preamble)
        self.assertIn('"value"', preamble)
        self.assertIn('"tier":"tier3"', preamble)
        self.assertIn("Reply with 1, 2, or 3", preamble)
        self.assertIn("NEVER", preamble)
        self.assertNotIn("@", preamble)

    def test_den_lead_seat_preamble_requires_action_card_and_bans_text_menus(self) -> None:
        preamble = _server._build_den_lead_seat_preamble(
            {"alpha_handle": "sara", "direct_wake_policy": "only_when_no_live_lead"},
            {"name": "Sara", "handle": "sara"},
        )
        self.assertIn("[WolfeDen Den Lead Seat", preamble)
        self._assert_interactive_card_directive(preamble)

    def test_project_alpha_seat_preamble_requires_action_card_and_bans_text_menus(self) -> None:
        preamble = _server._build_project_seat_preamble(
            {"id": "proj_test", "name": "Demo", "slug": "demo", "root_cwd": "/srv/demo"},
            {"name": "Torin", "handle": "torin"},
        )
        self.assertIn("[Project Lead Alpha Seat]", preamble)
        self._assert_interactive_card_directive(preamble)


class TestWpF6lBootstrapContractAndProviders(unittest.TestCase):
    def test_checklist_item_length_and_schema(self) -> None:
        item = bc.CRITICAL_CHECKLIST_ITEMS["interactive_cards"]
        self.assertEqual(item, bc.CHECKLIST_INTERACTIVE_CARDS)
        self.assertLessEqual(len(item), 220)
        self.assertIn("```action-card", item)
        for token in ('"id"', '"title"', '"options"', '"label"', '"value"', '"tier":"tier3"', "Reply with 1, 2, or 3"):
            self.assertIn(token, item)
        self.assertNotIn("@", item)

    def test_alpha_and_den_lead_include_interactive_cards_others_unchanged(self) -> None:
        item = bc.CRITICAL_CHECKLIST_ITEMS["interactive_cards"]
        for role in ("alpha", "den_lead", "Wolfe", "Den-Lead"):
            checklist = bc.critical_checklist(role)
            self.assertIn(item, checklist, role)

        for role in ("beta", "pup", "reviewer", "manager", "worker"):
            checklist = bc.critical_checklist(role)
            self.assertNotIn(item, checklist, role)
            for line in checklist:
                self.assertNotIn("action-card", line, role)

    def test_all_provider_contracts_carry_directive_for_alpha_and_den_lead(self) -> None:
        # Provider-neutral bootstrap contract (Claude / Antigravity / generic)
        for role in ("alpha", "den_lead"):
            payload = bc.build_bootstrap_payload(role=role, project_id="proj_f6l")
            self.assertIn(bc.CHECKLIST_INTERACTIVE_CARDS, payload["text"], role)
            self.assertIn("```action-card", payload["text"], role)
            self.assertIn("Reply with 1, 2, or 3", payload["text"], role)

        # Codex developer contract
        for role in ("alpha", "den_lead"):
            contract = cb.build_codex_developer_contract(role=role, project_id="proj_f6l")
            self.assertIn(bc.CHECKLIST_INTERACTIVE_CARDS, contract["text"], role)
            self.assertIn("Reply with 1, 2, or 3", contract["text"], role)
            self.assertNotIn("@", contract["text"], role)

        # Non-decision seats stay free of action-card text in Codex too.
        # Inspect the checklist and Codex delta (skip the [Session Init Reminder]
        # path line, which may contain "action-card" if the checkout dir does).
        for role in ("beta", "pup", "reviewer"):
            contract = cb.build_codex_developer_contract(role=role, project_id="proj_f6l")
            for line in contract["critical_checklist"]:
                self.assertNotIn("action-card", line, role)
            for line in contract["codex_guidelines"]:
                self.assertNotIn("action-card", line, role)

    def test_fresh_sandbox_without_home_skills_injects_action_card_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_home = pathlib.Path(tmp) / "empty_home"
            empty_home.mkdir()
            env_patch = {
                "HOME": str(empty_home),
                "USERPROFILE": str(empty_home),
                "CLAUDE_HOME": str(empty_home / ".claude"),
                "GEMINI_CONFIG_DIR": str(empty_home / ".gemini"),
                "CODEX_HOME": str(empty_home / ".codex"),
                "WOLFEPACK_DIR": str(empty_home / ".wolfepack"),
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                # Confirm no synced skills exist in the fresh sandbox home.
                self.assertEqual(list(empty_home.rglob("SKILL.md")), [])

                for role in ("den_lead", "alpha"):
                    payload = _tr.build_launch_bootstrap_payload(
                        role=role,
                        project_id="proj_sandbox",
                        cwd=str(empty_home),
                        thread_id=f"harness:{role}-sandbox-1",
                        snapshot={},
                        unread_inbox_count=0,
                        max_chars=0,
                    )
                    self.assertIsNotNone(payload, role)
                    embedded = bc.embed_bootstrap("Reporting in.", payload=payload)
                    self.assertIn(bc.CHECKLIST_INTERACTIVE_CARDS, embedded, role)
                    self.assertIn("```action-card", embedded, role)
                    self.assertIn("Reply with 1, 2, or 3", embedded, role)
                    self.assertIn("Reporting in.", embedded, role)

                    # Also verify the schema snippet parses as valid JSON.
                    schema_start = bc.CHECKLIST_INTERACTIVE_CARDS.index("{")
                    schema_end = bc.CHECKLIST_INTERACTIVE_CARDS.rindex("}") + 1
                    parsed = json.loads(bc.CHECKLIST_INTERACTIVE_CARDS[schema_start:schema_end])
                    self.assertIn("id", parsed)
                    self.assertIn("title", parsed)
                    self.assertIn("options", parsed)
                    self.assertIn("label", parsed["options"][0])
                    self.assertIn("value", parsed["options"][0])


if __name__ == "__main__":
    unittest.main()
