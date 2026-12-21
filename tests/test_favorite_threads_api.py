"""Hermetic unit tests for thread favorites persistence, API, and SSE prefs sync (wp-e3l.16)."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

import server as _server


def _encode_seg(tid):
    return urllib.parse.quote(tid, safe="")


class _FakeHandler(_server.WolfeDenHandler):
    def __init__(self, headers=None):
        if headers is not None:
            self.headers = dict(headers)
        else:
            self.headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((int(status), payload))

    @property
    def last(self):
        return self.responses[-1] if self.responses else (None, None)


class TestFavoriteThreadsAPI(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-fav-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = pathlib.Path(self._tmp.name)
        self.cfg_path = self.tmp_dir / "wolfeden.json"
        self.runs_dir = self.tmp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        p_cfg = mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path)
        p_runs = mock.patch.object(_server, "RUNS_DIR", self.runs_dir)
        p_demo = mock.patch.object(_server, "DEMO_MODE", False)
        p_cfg.start()
        p_runs.start()
        p_demo.start()
        self.addCleanup(p_cfg.stop)
        self.addCleanup(p_runs.stop)
        self.addCleanup(p_demo.stop)

    def _read_cfg(self):
        if not self.cfg_path.exists():
            return {}
        return json.loads(self.cfg_path.read_text(encoding="utf-8"))

    def test_get_ui_config_includes_favorite_ids_default_empty(self):
        with mock.patch.object(_server, "_list_sessions", return_value=[]):
            cfg = _server._get_ui_config()
        self.assertIn("favorite_ids", cfg)
        self.assertEqual(cfg["favorite_ids"], [])
        self.assertEqual(cfg["pinned_ids"], [])

    def test_post_session_favorite_persists_independently_of_pinned_ids(self):
        published = []

        def _capture_pub(event_name, payload):
            published.append((event_name, dict(payload)))

        tid = "harness:20261221-010101-fav001"
        other_pin = "harness:20261221-010101-pin001"
        h = _FakeHandler()

        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=_capture_pub):
            # Pin another thread first
            h._post_session_pin(_encode_seg(other_pin), {"pinned": True})
            st, body = h.last
            self.assertEqual(st, 200)
            self.assertEqual(body["pinned_ids"], [other_pin])
            self.assertEqual(body["favorite_ids"], [])

            # Favorite tid — must NOT mutate pinned_ids
            h._post_session_favorite(_encode_seg(tid), {"favorite": True, "alias_ids": ["claude:legacy-fav001"]})
            st, body = h.last
            self.assertEqual(st, 200)
            self.assertTrue(body["ok"])
            self.assertTrue(body["favorite"])
            self.assertEqual(body["favorite_ids"], [tid])
            self.assertEqual(body["pinned_ids"], [other_pin])
            self.assertGreaterEqual(body["prefs_version"], 2)

            # Verify disk persistence
            on_disk = self._read_cfg()
            self.assertEqual(on_disk.get("favorite_ids"), [tid])
            self.assertEqual(on_disk.get("pinned_ids"), [other_pin])

            # Verify SSE broadcast carried both lists + prefs_version
            fav_events = [p for name, p in published if name == "prefs"]
            self.assertGreaterEqual(len(fav_events), 2)
            last_ev = fav_events[-1]
            self.assertEqual(last_ev["favorite_ids"], [tid])
            self.assertEqual(last_ev["pinned_ids"], [other_pin])
            self.assertEqual(last_ev["prefs_version"], body["prefs_version"])

            # Unfavorite via alias
            h._post_session_favorite(_encode_seg(tid), {"favorite": False, "alias_ids": ["claude:legacy-fav001"]})
            st, body = h.last
            self.assertEqual(st, 200)
            self.assertFalse(body["favorite"])
            self.assertEqual(body["favorite_ids"], [])
            self.assertEqual(body["pinned_ids"], [other_pin])

    def test_post_session_pin_preserves_favorite_ids_in_response_and_sse(self):
        published = []
        tid_fav = "harness:20261221-020202-fav002"
        tid_pin = "harness:20261221-020202-pin002"
        h = _FakeHandler()

        with mock.patch.object(
            _server._SIDEBAR_SSE_HUB,
            "publish",
            side_effect=lambda name, payload: published.append((name, dict(payload))),
        ):
            h._post_session_favorite(_encode_seg(tid_fav), {"favorite": True})
            h._post_session_pin(_encode_seg(tid_pin), {"pinned": True})
            st, body = h.last
            self.assertEqual(st, 200)
            self.assertEqual(body["pinned_ids"], [tid_pin])
            self.assertEqual(body["favorite_ids"], [tid_fav])
            self.assertEqual(published[-1][0], "prefs")
            self.assertEqual(published[-1][1]["favorite_ids"], [tid_fav])

    def test_post_session_favorite_validation_and_demo_mode(self):
        tid = "harness:20261221-030303-val001"
        h = _FakeHandler()

        h._post_session_favorite(_encode_seg(tid), {"favorite": "yes"})
        self.assertEqual(h.last[0], 400)

        h._post_session_favorite(_encode_seg(tid), {"favorite": True, "alias_ids": "bad"})
        self.assertEqual(h.last[0], 400)

        h._post_session_favorite("bad..id", {"favorite": True})
        self.assertEqual(h.last[0], 400)

        with mock.patch.object(_server, "DEMO_MODE", True):
            h._post_session_favorite(_encode_seg(tid), {"favorite": True})
            self.assertEqual(h.last[0], 403)

    def test_post_config_favorite_ids_enforces_prefs_version(self):
        tid = "harness:20261221-040404-cfg001"
        h = _FakeHandler()

        # First favorite bumps prefs_version to 1
        h._post_session_favorite(_encode_seg(tid), {"favorite": True})
        self.assertEqual(h.last[0], 200)
        cur_ver = h.last[1]["prefs_version"]

        # Missing expected_prefs_version -> 409 carrying favorite_ids
        h._post_config({"favorite_ids": []})
        st, body = h.last
        self.assertEqual(st, 409)
        self.assertEqual(body["favorite_ids"], [tid])
        self.assertEqual(body["prefs_version"], cur_ver)

        # Invalid favorite_ids type with valid version -> 400
        h._post_config({"favorite_ids": "not-a-list", "expected_prefs_version": cur_ver})
        self.assertEqual(h.last[0], 400)

        # Matching expected_prefs_version -> 200 & broadcasts prefs with favorite_ids
        published = []
        tid2 = "harness:20261221-040404-cfg002"
        with mock.patch.object(
            _server._SIDEBAR_SSE_HUB,
            "publish",
            side_effect=lambda name, payload: published.append((name, dict(payload))),
        ):
            h._post_config({"favorite_ids": [tid, tid2], "expected_prefs_version": cur_ver})
        self.assertEqual(h.last[0], 200)
        self.assertEqual(self._read_cfg().get("favorite_ids"), [tid, tid2])
        prefs_ev = [p for name, p in published if name == "prefs"]
        self.assertEqual(len(prefs_ev), 1)
        self.assertEqual(prefs_ev[0]["favorite_ids"], [tid, tid2])

    def test_archive_removes_thread_and_cascaded_child_from_favorite_ids(self):
        parent_id = "harness:20261221-050505-par001"
        child_id = "harness:20261221-050505-kid001"
        keep_id = "harness:20261221-050505-keep01"
        _server._set_thread_favorite(parent_id, True)
        _server._set_thread_favorite(child_id, True)
        _server._set_thread_favorite(keep_id, True)

        sessions = [
            {"id": parent_id, "status": "done", "parent_id": ""},
            {"id": child_id, "status": "done", "parent_id": parent_id},
            {"id": keep_id, "status": "done", "parent_id": ""},
        ]
        res = _server._set_thread_archived(parent_id, True, sessions=sessions)
        self.assertIn(parent_id, res["archived_ids"])
        self.assertIn(child_id, res["cascaded_ids"])
        self.assertEqual(res["favorite_ids"], [keep_id])
        self.assertEqual(self._read_cfg().get("favorite_ids"), [keep_id])

    def test_post_session_favorite_agent_caller_and_alias_access_checks(self):
        tid = "harness:20261221-060606-ag001"
        foreign_alias = "harness:20261221-060606-foreign"
        h = _FakeHandler()
        agent_caller = {"kind": "agent", "session_id": "harness:caller"}

        with mock.patch.object(h, "_resolve_caller", return_value=agent_caller):
            # Denied on primary thread id
            with mock.patch.object(
                _server._session_ops,
                "check_session_access",
                return_value=(False, 403, {"error": "forbidden_primary"}),
            ):
                h._post_session_favorite(_encode_seg(tid), {"favorite": True})
            self.assertEqual(h.last, (403, {"error": "forbidden_primary"}))

            # Allowed on primary thread id, denied on foreign alias_id
            def _allow_primary_deny_alias(_caller, sess, **_kw):
                if sess.get("id") == foreign_alias:
                    return (False, 403, {"error": "forbidden_alias"})
                return (True, 200, {})

            with mock.patch.object(
                _server._session_ops,
                "check_session_access",
                side_effect=_allow_primary_deny_alias,
            ):
                h._post_session_favorite(_encode_seg(tid), {"favorite": True, "alias_ids": [foreign_alias]})
            self.assertEqual(h.last, (403, {"error": "forbidden_alias"}))

            # Allowed on primary, malformed alias_id -> 400
            with mock.patch.object(
                _server._session_ops,
                "check_session_access",
                return_value=(True, 200, {}),
            ):
                h._post_session_favorite(_encode_seg(tid), {"favorite": True, "alias_ids": ["bad..alias"]})
            self.assertEqual(h.last[0], 400)


if __name__ == "__main__":
    unittest.main()
