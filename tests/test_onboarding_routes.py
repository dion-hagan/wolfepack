"""Hermetic HTTP route & auth tests for /api/onboarding (wp-06a.35 Phase 2A).

Covers spec §8.1 row BE-6:
- GET /api/onboarding open to valid callers (200) and demo-safe (200, canned)
- PATCH /api/onboarding:
  - Demo mode -> 403 demo_mode
  - Unauthenticated -> 401
  - Agent-tier caller -> 403 human_approval_required
  - Human/CEO caller -> 200
  - Invalid payload / illegal transition / D-1 skip->celebration -> 400
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

from tests import _isolation

_isolation.install_test_sandbox()

if str(_isolation.WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(_isolation.WOLFEDEN_DIR))

import onboarding  # noqa: E402
import projects  # noqa: E402


class _FakeHandler:
    def __init__(self, *, caller=None, body=None, raw_body_error=None):
        self.caller = caller
        self.body = body
        self.raw_body_error = raw_body_error
        self.status = None
        self.response = None
        self.drained = False

    def _json(self, status, payload):
        self.status = status
        self.response = payload

    def _drain_unread_body(self):
        self.drained = True

    def _read_json_body(self, max_bytes=None):
        if self.raw_body_error is not None:
            raise self.raw_body_error
        return self.body

    def _require_human_caller(self, *, agent_code="human_approval_required", agent_msg="", drain_body=False):
        if drain_body:
            self._drain_unread_body()
        if self.caller is None or self.caller.get("kind") == "unauthenticated":
            self._json(401, {"ok": False, "error": "Human auth required", "code": "human_auth_required"})
            return None
        if self.caller.get("kind") != "human":
            self._json(403, {"ok": False, "error": agent_msg, "code": agent_code})
            return None
        return self.caller


class OnboardingRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-06a-35-routes-")
        self.root = pathlib.Path(self.tmp.name)
        self.state_path = self.root / ".wolfepack" / "onboarding-state.json"
        self.den_lead_path = self.root / ".wolfepack" / "den-lead.json"
        self.projects_path = self.root / ".claude" / "wolfeden-projects.json"
        self.projects_dir = self.root / ".wolfepack" / "projects"
        self.patchers = [
            mock.patch.object(onboarding, "ONBOARDING_STATE_PATH", self.state_path),
            mock.patch.object(projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(projects, "PROJECTS_DIR", self.projects_dir),
        ]
        for p in self.patchers:
            p.start()
        self.srv = types.SimpleNamespace(
            DEMO_MODE=False,
            _list_sessions_readonly=lambda: [],
            _read_app_version=lambda: "1.5.0",
        )

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def test_unrelated_path_returns_false(self):
        h = _FakeHandler()
        self.assertFalse(onboarding.handle_get_onboarding(h, "/api/other", ["api", "other"], {}, srv=self.srv))
        self.assertFalse(onboarding.handle_patch_onboarding(h, "/api/other", ["api", "other"], srv=self.srv))
        self.assertIsNone(h.status)

    def test_get_open_and_fresh_detection(self):
        h = _FakeHandler(caller=None)
        handled = onboarding.handle_get_onboarding(h, "/api/onboarding", ["api", "onboarding"], {}, srv=self.srv)
        self.assertTrue(handled)
        self.assertEqual(h.status, 200)
        self.assertTrue(h.response["ok"])
        self.assertEqual(h.response["install_profile"], "fresh")
        self.assertEqual(h.response["state"], "not_started")
        self.assertIn("nudge", h.response)

    def test_demo_mode_get_canned_and_patch_403(self):
        demo_srv = types.SimpleNamespace(DEMO_MODE=True, _read_app_version=lambda: "1.5.0")
        h_get = _FakeHandler()
        self.assertTrue(onboarding.handle_get_onboarding(h_get, "/api/onboarding", ["api", "onboarding"], {}, srv=demo_srv))
        self.assertEqual(h_get.status, 200)
        self.assertTrue(h_get.response["demo"])
        self.assertFalse(self.state_path.exists())

        h_patch = _FakeHandler(caller={"kind": "human"}, body={"state": "welcome"})
        self.assertTrue(onboarding.handle_patch_onboarding(h_patch, "/api/onboarding", ["api", "onboarding"], srv=demo_srv))
        self.assertEqual(h_patch.status, 403)
        self.assertEqual(h_patch.response["code"], "demo_mode")
        self.assertTrue(h_patch.drained)

    def test_patch_auth_unauthenticated_401_and_agent_403(self):
        h_unauth = _FakeHandler(caller={"kind": "unauthenticated"}, body={"state": "welcome"})
        self.assertTrue(onboarding.handle_patch_onboarding(h_unauth, "/api/onboarding", ["api", "onboarding"], srv=self.srv))
        self.assertEqual(h_unauth.status, 401)

        h_agent = _FakeHandler(caller={"kind": "agent", "tier": "pup"}, body={"state": "welcome"})
        self.assertTrue(onboarding.handle_patch_onboarding(h_agent, "/api/onboarding", ["api", "onboarding"], srv=self.srv))
        self.assertEqual(h_agent.status, 403)
        self.assertEqual(h_agent.response["code"], "human_approval_required")

    def test_patch_human_200_and_invalid_400(self):
        h_ok = _FakeHandler(caller={"kind": "human"}, body={"state": "welcome"})
        self.assertTrue(onboarding.handle_patch_onboarding(h_ok, "/api/onboarding", ["api", "onboarding"], srv=self.srv))
        self.assertEqual(h_ok.status, 200)
        self.assertEqual(h_ok.response["state"], "welcome")

        h_bad_json = _FakeHandler(caller={"kind": "human"}, raw_body_error=ValueError("bad json"))
        self.assertTrue(onboarding.handle_patch_onboarding(h_bad_json, "/api/onboarding", ["api", "onboarding"], srv=self.srv))
        self.assertEqual(h_bad_json.status, 400)
        self.assertEqual(h_bad_json.response["code"], "invalid_body")

        h_bad_trans = _FakeHandler(caller={"kind": "human"}, body={"state": "celebration_complete"})
        self.assertTrue(onboarding.handle_patch_onboarding(h_bad_trans, "/api/onboarding", ["api", "onboarding"], srv=self.srv))
        self.assertEqual(h_bad_trans.status, 400)
        self.assertEqual(h_bad_trans.response["code"], "invalid_onboarding_patch")

    def test_server_imports_onboarding_without_route_literals(self):
        import server as srv_mod
        self.assertTrue(hasattr(srv_mod, "_onboarding"))
        self.assertIs(srv_mod._onboarding.handle_get_onboarding, onboarding.handle_get_onboarding)
        self.assertIs(srv_mod._onboarding.handle_patch_onboarding, onboarding.handle_patch_onboarding)


if __name__ == "__main__":
    unittest.main()
