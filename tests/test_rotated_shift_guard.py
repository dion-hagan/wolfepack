"""Hermetic backend + UI tests for rotated-shift reply guard & live-leaf redirect (wp-4y0.1).

Covers:
1. Cycle-safe multi-hop ``resolve_live_shift_leaf`` + cycle guard + missing-target fallback + max_hops.
2. Hard server guard on ``POST /api/sessions/<id>/reply`` returning HTTP 409 ``shift_rotated``
   (with ``rotated_to`` & ``live_target_id`` and ZERO process spawns), plus explicit
   ``follow_rotation: true`` opt-in redirect and broken-chain protection.
3. Transparent live-leaf redirect in ``_deliver_bridge_message_to_thread``,
   ``_deliver_parent_callback_to_thread``, ``_enqueue_parent_callback``, and seat lookups.
4. Boot & session-list normalization auto-archive sweep for ``rotated_to != null`` sessions
   plus uncapped ``archived_ids`` preservation during rotation (>500 entries).
5. UI rotated-shift banner, disabled composer & live re-enable, 1-click jump to live leaf,
   ``409 shift_rotated`` draft-preserving handler, dark + light CSS parity, and ``node --check``.
"""

import http.client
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
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402
import thread_rotation as _tr  # noqa: E402


def _write_harness_session(runs_dir: pathlib.Path, run_id: str, meta: dict, events=None):
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta_path = runs_dir / f"{run_id}.meta.json"
    ev_path = runs_dir / f"{run_id}.events.jsonl"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    lines = [json.dumps(e) for e in (events or [])]
    ev_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return meta_path, ev_path


def _fake_warm_pool(busy_ids=None):
    busy_set = set(busy_ids or ())
    wp = mock.MagicMock()
    wp.is_busy.side_effect = lambda sid: sid in busy_set
    wp.is_warm.return_value = False
    wp.info.return_value = None
    wp.stop.return_value = None
    wp.send_message.return_value = None
    return wp


class _FakeReplyHandler:
    """Minimal stand-in binding WolfeDenHandler._post_reply without sockets."""

    def __init__(self, caller=None):
        self.responses = []
        self._caller = caller or {
            "kind": "human",
            "tier": "human",
            "project_id": "",
            "thread_id": "",
            "alpha_handle": "",
        }

    def _require_valid_caller(self):
        return self._caller

    def _require_authenticated_caller(self, drain_body=False):
        return self._caller

    def _json(self, status, obj):
        self.responses.append((status, obj))

    def _trigger_alpha_mentions_detailed(self, *args, **kwargs):
        return {"consulted": [], "council_ids": [], "live_threads": []}

    _post_reply = _server.WolfeDenHandler._post_reply


def _common_reply_patches(runs_dir, cfg_path, warm_pool):
    return [
        mock.patch.object(_server, "DEMO_MODE", False),
        mock.patch.object(_server, "RUNS_DIR", runs_dir),
        mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
        mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path),
        mock.patch.object(_server, "_WARM_POOL", warm_pool),
        mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
        mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]),
        mock.patch.object(_server, "_pid_alive", return_value=False),
        mock.patch.object(_server, "_attach_git_pr", return_value=None),
        mock.patch.object(_server, "_compute_spend_guard", return_value={}),
        mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
        mock.patch.object(_server, "_launch_worker", side_effect=AssertionError("cold worker must not spawn")),
        mock.patch.object(_server, "_spawn_agy_run_thread", side_effect=AssertionError("agy worker must not spawn")),
        mock.patch.object(_server, "_spawn_claude_reply", side_effect=AssertionError("claude worker must not spawn")),
        mock.patch.object(
            _providers,
            "resolve_execution_route",
            return_value={
                "effective_model": "claude-opus",
                "transport": "claude_cli",
                "blocked": False,
                "requires_confirmation": False,
            },
        ),
        mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True}),
        mock.patch.object(_council, "list_alphas", return_value=[]),
        mock.patch.object(
            _projects,
            "load_projects_state",
            return_value={"projects": [], "thread_projects": {}},
        ),
        mock.patch.object(_projects, "load_den_lead", return_value={}),
        mock.patch.object(_tr, "_trigger_recall_index", return_value=None),
    ]


class ResolveLiveShiftLeafTests(unittest.TestCase):
    """Unit tests for thread_rotation.resolve_live_shift_leaf."""

    def test_unrotated_session_returns_self_as_live(self):
        store = {"harness:s1": {"id": "harness:s1", "rotated_to": None}}
        res = _tr.resolve_live_shift_leaf("harness:s1", lookup_fn=store.get)
        self.assertEqual(res["start_id"], "harness:s1")
        self.assertEqual(res["target_id"], "harness:s1")
        self.assertIsNone(res["immediate_rotated_to"])
        self.assertEqual(res["hops"], 0)
        self.assertFalse(res["rotated"])
        self.assertTrue(res["is_live"])
        self.assertFalse(res["cycle_detected"])
        self.assertFalse(res["missing_target"])
        self.assertEqual(res["chain"], ["harness:s1"])

    def test_multi_hop_chain_resolves_live_leaf_and_hop_count(self):
        store = {
            "harness:s1": {"rotated_to": "harness:s2", "rotation_reason": "compaction_limit"},
            "harness:s2": {"rotated_to": "harness:s3", "rotation_reason": "child_limit"},
            "harness:s3": {"rotated_to": "harness:s4", "rotation_reason_text": "2 compactions reached"},
            "harness:s4": {"rotated_to": None},
        }
        res = _tr.resolve_live_shift_leaf("harness:s1", lookup_fn=store.get)
        self.assertEqual(res["target_id"], "harness:s4")
        self.assertEqual(res["immediate_rotated_to"], "harness:s2")
        self.assertEqual(res["hops"], 3)
        self.assertTrue(res["rotated"])
        self.assertTrue(res["is_live"])
        self.assertFalse(res["cycle_detected"])
        self.assertFalse(res["missing_target"])
        self.assertEqual(res["chain"], ["harness:s1", "harness:s2", "harness:s3", "harness:s4"])
        self.assertEqual(res["reason_text"], "2 compactions reached")

    def test_self_loop_and_multi_node_cycle_guard(self):
        self_loop = {"harness:a": {"rotated_to": "harness:a"}}
        res_self = _tr.resolve_live_shift_leaf("harness:a", lookup_fn=self_loop.get)
        self.assertTrue(res_self["rotated"])
        self.assertTrue(res_self["cycle_detected"])
        self.assertFalse(res_self["is_live"])
        self.assertEqual(res_self["hops"], 0)
        self.assertEqual(res_self["target_id"], "harness:a")

        ring = {
            "harness:a": {"rotated_to": "harness:b"},
            "harness:b": {"rotated_to": "harness:c"},
            "harness:c": {"rotated_to": "harness:a"},
        }
        res_ring = _tr.resolve_live_shift_leaf("harness:a", lookup_fn=ring.get)
        self.assertTrue(res_ring["rotated"])
        self.assertTrue(res_ring["cycle_detected"])
        self.assertFalse(res_ring["is_live"])
        self.assertEqual(res_ring["hops"], 2)
        self.assertEqual(res_ring["target_id"], "harness:c")
        self.assertEqual(res_ring["chain"], ["harness:a", "harness:b", "harness:c"])

    def test_missing_target_fallback_and_max_hops_cap(self):
        dangling_first = {"harness:a": {"rotated_to": "harness:gone"}}
        res_d1 = _tr.resolve_live_shift_leaf("harness:a", lookup_fn=dangling_first.get)
        self.assertTrue(res_d1["rotated"])
        self.assertTrue(res_d1["missing_target"])
        self.assertEqual(res_d1["missing_target_id"], "harness:gone")
        self.assertEqual(res_d1["target_id"], "harness:a")
        self.assertEqual(res_d1["hops"], 0)
        self.assertFalse(res_d1["is_live"])

        dangling_second = {
            "harness:a": {"rotated_to": "harness:b"},
            "harness:b": {"rotated_to": "harness:gone"},
        }
        res_d2 = _tr.resolve_live_shift_leaf("harness:a", lookup_fn=dangling_second.get)
        self.assertTrue(res_d2["missing_target"])
        self.assertEqual(res_d2["missing_target_id"], "harness:gone")
        self.assertEqual(res_d2["target_id"], "harness:b")
        self.assertEqual(res_d2["hops"], 1)
        self.assertFalse(res_d2["is_live"])

        deep = {f"harness:n{i}": {"rotated_to": f"harness:n{i+1}"} for i in range(6)}
        deep["harness:n6"] = {"rotated_to": None}
        res_cap = _tr.resolve_live_shift_leaf("harness:n0", lookup_fn=deep.get, max_hops=2)
        self.assertTrue(res_cap["truncated"])
        self.assertFalse(res_cap["is_live"])
        self.assertEqual(res_cap["hops"], 2)
        self.assertEqual(res_cap["target_id"], "harness:n2")

    def test_srv_disk_lookup_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            _write_harness_session(runs_dir, "d1", {"run_id": "d1", "rotated_to": "harness:d2"})
            _write_harness_session(runs_dir, "d2", {"run_id": "d2", "rotated_to": "harness:d3"})
            _write_harness_session(runs_dir, "d3", {"run_id": "d3"})
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), mock.patch.object(
                _server, "EXTRA_RUNS_DIRS", []
            ):
                res = _tr.resolve_live_shift_leaf("harness:d1", srv=_server)
                self.assertTrue(res["is_live"])
                self.assertEqual(res["target_id"], "harness:d3")
                self.assertEqual(res["hops"], 2)


class ReplyEndpointRotatedGuardTests(unittest.TestCase):
    """Hard HTTP 409 shift_rotated guard on POST /api/sessions/<id>/reply."""

    def test_reply_to_rotated_shift_returns_409_and_spawns_zero_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_session(runs_dir, "shift-1", {
                "run_id": "shift-1", "label": "Lead Alpha", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:shift-2",
            })
            _write_harness_session(runs_dir, "shift-2", {
                "run_id": "shift-2", "label": "Lead Alpha", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:shift-3",
            })
            _write_harness_session(runs_dir, "shift-3", {
                "run_id": "shift-3", "label": "Lead Alpha", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "shift_number": 3,
            })

            warm_pool = _fake_warm_pool()
            patches = _common_reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                h = _FakeReplyHandler()
                h._post_reply("harness:shift-1", {"message": "Wake zombie?"})
                status, body = h.responses[-1]
                self.assertEqual(status, 409)
                self.assertFalse(body["ok"])
                self.assertEqual(body["code"], "shift_rotated")
                self.assertEqual(body["rotated_to"], "harness:shift-2")
                self.assertEqual(body["live_target_id"], "harness:shift-3")
                self.assertEqual(body["hops"], 2)
                warm_pool.send_message.assert_not_called()

                # Invalid non-bool follow_rotation rejected with 400
                h._post_reply("harness:shift-1", {"message": "Hi", "follow_rotation": "yes"})
                self.assertEqual(h.responses[-1][0], 400)
                warm_pool.send_message.assert_not_called()

                # Explicit opt-in follow_rotation=True redirects to live leaf shift-3
                h._post_reply("harness:shift-1", {"message": "Follow to live", "follow_rotation": True})
                status_ok, body_ok = h.responses[-1]
                self.assertEqual(status_ok, 202)
                self.assertEqual(body_ok["id"], "harness:shift-3")
                self.assertEqual(body_ok["rotated_from"], "harness:shift-1")
                self.assertEqual(body_ok["rotated_to"], "harness:shift-3")
                warm_pool.send_message.assert_called_once()
                self.assertEqual(warm_pool.send_message.call_args.kwargs["run_id"], "shift-3")
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_reply_to_broken_or_cyclic_rotated_chain_always_rejects_409(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_session(runs_dir, "dangling-1", {
                "run_id": "dangling-1", "label": "Lead", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:does-not-exist",
            })
            _write_harness_session(runs_dir, "cyc-a", {
                "run_id": "cyc-a", "label": "Lead", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:cyc-b",
            })
            _write_harness_session(runs_dir, "cyc-b", {
                "run_id": "cyc-b", "label": "Lead", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:cyc-a",
            })

            warm_pool = _fake_warm_pool()
            patches = _common_reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                h = _FakeReplyHandler()
                for target in ("harness:dangling-1", "harness:cyc-a"):
                    for follow in (False, True):
                        h._post_reply(target, {"message": "Never wake", "follow_rotation": follow})
                        st, body = h.responses[-1]
                        self.assertEqual(st, 409)
                        self.assertFalse(body["ok"])
                        self.assertEqual(body["code"], "shift_rotated")
                        self.assertIsNone(body["live_target_id"])
                warm_pool.send_message.assert_not_called()
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_http_server_post_reply_returns_409_and_get_sessions_exposes_live_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_session(runs_dir, "http-old", {
                "run_id": "http-old", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:http-live",
            })
            _write_harness_session(runs_dir, "http-live", {
                "run_id": "http-live", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "shift_number": 2,
            })

            warm_pool = _fake_warm_pool()
            patches = _common_reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                _server._invalidate_sessions_cache()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                enc_id = urllib.parse.quote("harness:http-old", safe="")
                conn.request(
                    "POST",
                    f"/api/sessions/{enc_id}/reply",
                    body=json.dumps({"message": "Stale tab reply"}),
                    headers={
                        "Content-Type": "application/json",
                        _server.HUMAN_SESSION_HEADER: _server.get_human_session_token(),
                    },
                )
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 409)
                self.assertEqual(data["code"], "shift_rotated")
                self.assertEqual(data["rotated_to"], "harness:http-live")
                self.assertEqual(data["live_target_id"], "harness:http-live")
                warm_pool.send_message.assert_not_called()

                conn.request("GET", "/api/sessions")
                resp_ls = conn.getresponse()
                ls_data = json.loads(resp_ls.read().decode("utf-8"))
                self.assertEqual(resp_ls.status, 200)
                by_id = {s["id"]: s for s in ls_data["sessions"]}
                self.assertFalse(by_id["harness:http-old"]["can_reply"])
                self.assertEqual(by_id["harness:http-old"]["live_target_id"], "harness:http-live")
                self.assertTrue(by_id["harness:http-live"]["can_reply"])
                conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                for p in reversed(patches):
                    p.stop()


class BridgeAndCallbackLiveLeafRedirectTests(unittest.TestCase):
    """Bridge & parent-callback delivery transparently walk rotated_to chains."""

    def test_deliver_bridge_message_redirects_across_two_hop_rotation_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(
                json.dumps({"archived_ids": ["harness:br-1", "harness:br-2"]}) + "\n",
                encoding="utf-8",
            )
            _write_harness_session(runs_dir, "br-1", {
                "run_id": "br-1", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:br-2",
            })
            _write_harness_session(runs_dir, "br-2", {
                "run_id": "br-2", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:br-3",
            })
            _write_harness_session(runs_dir, "br-3", {
                "run_id": "br-3", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "shift_number": 3,
            })

            warm_pool = _fake_warm_pool()
            patches = _common_reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                ok, err = _server._deliver_bridge_message_to_thread("harness:br-1", "[Bridge] Urgent update")
                self.assertTrue(ok, f"expected delivery ok, got err={err!r}")
                self.assertEqual(err, "")
                warm_pool.send_message.assert_called_once()
                call_kw = warm_pool.send_message.call_args.kwargs
                self.assertEqual(call_kw["run_id"], "br-3")
                self.assertEqual(call_kw["session_key"], "harness:br-3")
                self.assertIn("[Bridge] Urgent update", call_kw["prompt_text"])
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_deliver_bridge_message_refuses_cyclic_or_missing_rotated_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_session(runs_dir, "bad-1", {
                "run_id": "bad-1", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:bad-2",
            })
            _write_harness_session(runs_dir, "bad-2", {
                "run_id": "bad-2", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:bad-1",
            })
            _write_harness_session(runs_dir, "miss-1", {
                "run_id": "miss-1", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:missing-leaf",
            })

            warm_pool = _fake_warm_pool()
            patches = _common_reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                ok_cyc, err_cyc = _server._deliver_bridge_message_to_thread("harness:bad-1", "Hello?")
                self.assertFalse(ok_cyc)
                self.assertIn("unavailable", err_cyc)

                ok_miss, err_miss = _server._deliver_bridge_message_to_thread("harness:miss-1", "Hello?")
                self.assertFalse(ok_miss)
                self.assertIn("unavailable", err_miss)
                warm_pool.send_message.assert_not_called()
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_parent_callback_and_den_lead_seat_redirect_to_live_leaf(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"archived_ids": ["harness:p-old"]}) + "\n", encoding="utf-8")
            _write_harness_session(runs_dir, "p-old", {
                "run_id": "p-old", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:p-live",
            })
            _write_harness_session(runs_dir, "p-live", {
                "run_id": "p-live", "label": "Den Lead", "role": "den_lead", "model": "claude-opus",
                "cwd": tmp, "status": "done", "shift_number": 2,
            })

            warm_pool = _fake_warm_pool()
            patches = _common_reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                _server._invalidate_sessions_cache()
                ok, err = _server._deliver_parent_callback_to_thread("harness:p-old", "[Beta Completed] Done")
                self.assertTrue(ok, f"expected callback ok, got err={err!r}")
                warm_pool.send_message.assert_called_once()
                self.assertEqual(warm_pool.send_message.call_args.kwargs["run_id"], "p-live")

                # Stale den_lead.thread_id pointing at rotated shift resolves to live leaf
                seat, seat_status = _server._find_live_den_lead_seat({"thread_id": "harness:p-old"})
                self.assertIsNotNone(seat)
                self.assertEqual(seat["id"], "harness:p-live")
                self.assertEqual(seat_status, "idle")
            finally:
                for p in reversed(patches):
                    p.stop()


class AutoArchiveSweepTests(unittest.TestCase):
    """Boot & rotation auto-archive sweeps spare live leaves & running shifts."""

    def test_boot_sweep_archives_non_running_rotated_shifts_and_spares_live_and_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(
                json.dumps({"archived_ids": [], "pinned_ids": ["harness:rot-1", "harness:live-1"]}) + "\n",
                encoding="utf-8",
            )
            warm_pool = _fake_warm_pool(busy_ids={"harness:rot-busy"})
            sessions = [
                {
                    "id": "harness:rot-1",
                    "status": "done",
                    "rotated_to": "harness:live-1",
                    "alias_ids": ["claude:uuid-rot-1"],
                },
                {
                    "id": "harness:rot-running",
                    "status": "running",
                    "rotated_to": "harness:live-1",
                },
                {
                    "id": "harness:rot-busy",
                    "status": "done",
                    "rotated_to": "harness:live-1",
                },
                {
                    "id": "harness:live-1",
                    "status": "done",
                    "rotated_to": None,
                },
            ]
            with mock.patch.object(_server, "DEMO_MODE", False), \
                 mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool):
                res = _tr.sweep_archive_rotated_shifts(srv=_server, sessions=sessions, publish_sse=False)
                self.assertTrue(res["ok"])
                self.assertEqual(res["archived_count"], 2)
                self.assertIn("harness:rot-1", res["archived_ids"])
                self.assertIn("claude:uuid-rot-1", res["archived_ids"])
                self.assertIn("harness:rot-running", res["skipped_running"])
                self.assertIn("harness:rot-busy", res["skipped_running"])

                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertIn("harness:rot-1", saved["archived_ids"])
                self.assertIn("claude:uuid-rot-1", saved["archived_ids"])
                self.assertNotIn("harness:live-1", saved["archived_ids"])
                self.assertNotIn("harness:rot-running", saved["archived_ids"])
                self.assertNotIn("harness:rot-busy", saved["archived_ids"])
                # Unpinned rotated shift while sparing live pin
                self.assertNotIn("harness:rot-1", saved["pinned_ids"])
                self.assertIn("harness:live-1", saved["pinned_ids"])

    def test_rotation_preserves_over_500_archived_ids_without_fifo_eviction(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            existing = [f"harness:old-shift-{i:04d}" for i in range(540)]
            cfg_path.write_text(json.dumps({"archived_ids": existing, "pinned_ids": []}) + "\n", encoding="utf-8")

            with mock.patch.object(_server, "DEMO_MODE", False), \
                 mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path):
                _tr._transfer_thread_prefs(
                    _server,
                    "harness:new-retired",
                    ["claude:alias-new-retired"],
                    "harness:fresh-leaf",
                    ["harness:new-retired", "claude:alias-new-retired"],
                    fallback_title="Den Lead",
                )
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                # Must keep ALL 540 prior IDs + 2 newly retired IDs (zero 500-entry truncation)
                self.assertEqual(len(saved["archived_ids"]), 542)
                self.assertIn("harness:old-shift-0000", saved["archived_ids"])
                self.assertIn("harness:new-retired", saved["archived_ids"])
                self.assertIn("claude:alias-new-retired", saved["archived_ids"])

    def test_list_sessions_normalization_heals_unarchived_rotated_shift(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"archived_ids": []}) + "\n", encoding="utf-8")
            _write_harness_session(runs_dir, "norm-old", {
                "run_id": "norm-old", "label": "Alpha", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:norm-live",
            })
            _write_harness_session(runs_dir, "norm-live", {
                "run_id": "norm-live", "label": "Alpha", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done",
            })

            warm_pool = _fake_warm_pool()
            patches = _common_reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                _server._invalidate_sessions_cache()
                sessions = _server._list_sessions(use_cache=False)
                by_id = {s["id"]: s for s in sessions}
                self.assertEqual(by_id["harness:norm-old"]["live_target_id"], "harness:norm-live")
                self.assertFalse(by_id["harness:norm-old"]["can_reply"])
                self.assertTrue(by_id["harness:norm-live"]["can_reply"])

                # The read path annotates rotated shifts read-only: it must never
                # mutate wolfeden.json. Auto-archive lives on the background sweep.
                saved_before = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_before["archived_ids"], [])

                _server._run_rotated_shift_sweep_once()

                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertIn("harness:norm-old", saved["archived_ids"])
                self.assertNotIn("harness:norm-live", saved["archived_ids"])
            finally:
                for p in reversed(patches):
                    p.stop()


class RotatedShiftUiGuardTests(unittest.TestCase):
    """Static CSS/HTML parity, node --check, and JS behavioral harness for index.html."""

    @classmethod
    def setUpClass(cls):
        cls.html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")

    def test_markup_and_dark_light_css_parity(self):
        self.assertIn('id="composerRotatedBanner"', self.html)
        self.assertIn('id="composerJumpLiveShiftBtn"', self.html)
        self.assertIn(
            "This shift rotated to a newer session — replies are disabled to prevent duplicate agents.",
            self.html,
        )
        self.assertIn("Jump to Live Shift", self.html)
        self.assertIn('data.code === "shift_rotated"', self.html)
        self.assertIn("resolveLiveShiftTarget", self.html)
        self.assertIn("syncComposerRotatedBanner", self.html)
        self.assertIn("jumpToLiveShift", self.html)

        # Dark + light CSS parity
        self.assertIn(".rotated-shift-banner {", self.html)
        self.assertIn(".rotated-shift-banner.show { display: flex; }", self.html)
        self.assertIn(':root[data-theme="light"] .rotated-shift-banner,', self.html)
        self.assertIn("body.theme-light .rotated-shift-banner,", self.html)
        self.assertIn("body.light .rotated-shift-banner {", self.html)
        self.assertIn(':root[data-theme="light"] .rotated-shift-icon,', self.html)

    def test_node_check_inline_scripts_green(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, flags=re.S | re.I)
        self.assertTrue(scripts, "expected inline script in index.html")
        for idx, body in enumerate(scripts):
            if not body.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(body)
                tmp_js = tf.name
            try:
                proc = subprocess.run([node_bin, "--check", tmp_js], capture_output=True, text=True)
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"node --check failed on script[{idx}]: {proc.stderr}",
                )
            finally:
                pathlib.Path(tmp_js).unlink(missing_ok=True)

    def test_js_behavioral_banner_composer_lock_jump_and_409_draft_preservation(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        # Extract the verbatim functions from index.html so this tests real production JS.
        def _extract_fn(signature: str) -> str:
            start = self.html.find(signature)
            self.assertNotEqual(start, -1, f"missing {signature}")
            brace_open = self.html.find("{", start)
            depth = 0
            in_str = None
            esc = False
            for pos in range(brace_open, len(self.html)):
                ch = self.html[pos]
                if esc:
                    esc = False
                    continue
                if in_str:
                    if ch == "\\":
                        esc = True
                    elif ch == in_str:
                        in_str = None
                    continue
                if ch in ('"', "'", "`"):
                    in_str = ch
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return self.html[start : pos + 1]
            self.fail(f"unclosed function {signature}")

        fn_resolve = _extract_fn("function resolveLiveShiftTarget(meta)")
        fn_sync = _extract_fn("function syncComposerRotatedBanner(meta)")
        fn_jump = _extract_fn("async function jumpToLiveShift(targetId, preservedDraft)")
        fn_send = _extract_fn("async function sendReply(forceApi, confirmApiFallback, overrideMessage)")
        fn_dispatch_queued = _extract_fn("async function dispatchQueuedSessionMessage(sessionId, item)")

        harness_js = f"""
const assert = require("assert");
const ROTATED_SHIFT_BANNER_TEXT = "This shift rotated to a newer session — replies are disabled to prevent duplicate agents.";
function makeClassList() {{
  const s = new Set();
  return {{
    add: (c) => s.add(c),
    remove: (c) => s.delete(c),
    contains: (c) => s.has(c),
    toggle: (c, v) => (v ? s.add(c) : s.delete(c)),
  }};
}}
function makeEl() {{
  return {{
    classList: makeClassList(),
    style: {{}},
    dataset: {{}},
    disabled: false,
    value: "",
    textContent: "",
    innerHTML: "",
    placeholder: "",
    focused: false,
    focus() {{ this.focused = true; }},
  }};
}}
const el = {{
  composerRotatedBanner: makeEl(),
  composerRotatedText: makeEl(),
  composerJumpLiveShiftBtn: makeEl(),
  replyInput: makeEl(),
  replySend: makeEl(),
  replyModel: makeEl(),
  replyEffort: makeEl(),
  replyPermMode: makeEl(),
  replyCwd: makeEl(),
  replyError: makeEl(),
  composerStatus: makeEl(),
}};
const state = {{
  view: "threads",
  activeId: "harness:s1",
  activeMeta: null,
  activeCouncilId: null,
  replyInFlight: false,
  attachments: [],
  messageQueues: {{}},
  sessions: [
    {{ id: "harness:s1", rotated_to: "harness:s2", can_reply: false }},
    {{ id: "harness:s2", rotated_to: "harness:s3", can_reply: false }},
    {{ id: "harness:s3", rotated_to: null, can_reply: true }},
  ],
}};
const composerBridge = {{ active: false, mode: "inbox" }};
const chatChromeAutoHide = null;
const calls = {{ selected: [], fetched: 0, toasts: [], views: [], headerUpdates: 0 }};
function esc(v) {{ return String(v == null ? "" : v); }}
function isCurrentTargetBusy() {{ return false; }}
function saveMessageQueues() {{}}
function renderQueuedMessagesBar() {{}}
function renderSidebar() {{}}
async function pollActive() {{}}
function switchView(v) {{ calls.views.push(v); state.view = v; }}
async function fetchSessions() {{ calls.fetched++; }}
async function selectSession(id) {{
  calls.selected.push(id);
  state.activeId = id;
  state.activeMeta = state.sessions.find((s) => s.id === id) || null;
  updateHeader(state.activeMeta);
}}
function showRotationToast(msg, tid) {{ calls.toasts.push({{ msg, tid }}); }}
function updateHeader(meta) {{
  calls.headerUpdates++;
  syncComposerRotatedBanner(meta);
  const isRotatedShift = Boolean(meta && meta.rotated_to);
  const canReply = Boolean(meta && meta.can_reply) && !isRotatedShift;
  el.replyInput.disabled = !canReply;
  el.replySend.disabled = !canReply;
}}

{fn_resolve}
{fn_sync}
{fn_jump}
{fn_send}
{fn_dispatch_queued}

(async () => {{
  // 1. Multi-hop live-leaf resolution + banner & composer disabled on rotated shift
  assert.strictEqual(resolveLiveShiftTarget(state.sessions[0]), "harness:s3");
  updateHeader(state.sessions[0]);
  assert.strictEqual(el.composerRotatedBanner.classList.contains("show"), true);
  assert.strictEqual(el.composerJumpLiveShiftBtn.dataset.liveTargetId, "harness:s3");
  assert.strictEqual(el.replyInput.disabled, true);
  assert.strictEqual(el.replySend.disabled, true);

  // 2. Switching to live leaf hides banner and re-enables composer cleanly
  await jumpToLiveShift(el.composerJumpLiveShiftBtn.dataset.liveTargetId);
  assert.deepStrictEqual(calls.selected, ["harness:s3"]);
  assert.strictEqual(el.composerRotatedBanner.classList.contains("show"), false);
  assert.strictEqual(el.replyInput.disabled, false);
  assert.strictEqual(el.replySend.disabled, false);

  // 3. Stale client receives 409 shift_rotated on submit -> preserves draft, toasts, jumps to live_target_id
  state.activeId = "harness:stale";
  state.activeMeta = {{ id: "harness:stale", rotated_to: null, can_reply: true }};
  el.replyInput.value = "Important unsent draft message";
  global.fetch = async () => ({{
    ok: false,
    status: 409,
    json: async () => ({{
      ok: false,
      code: "shift_rotated",
      error: "This shift has rotated to a newer thread.",
      rotated_to: "harness:s2",
      live_target_id: "harness:s3",
    }}),
  }});
  const outcome = await sendReply();
  assert.strictEqual(outcome, "rotated");
  assert.strictEqual(state.activeId, "harness:s3");
  assert.strictEqual(el.replyInput.value, "Important unsent draft message");
  assert.strictEqual(el.replyInput.focused, true);
  assert.strictEqual(el.replyInput.disabled, false);
  assert.strictEqual(calls.toasts.length >= 1, true);
  assert.strictEqual(calls.toasts[calls.toasts.length - 1].tid, "harness:s3");

  // 4. Queued reply hitting 409 shift_rotated migrates cleanly onto live leaf queue
  state.activeId = "harness:s1";
  state.activeMeta = state.sessions[0];
  const migratedOk = await dispatchQueuedSessionMessage("harness:s1", {{ message: "Queued follow-up" }});
  assert.strictEqual(migratedOk, true);
  assert.strictEqual(Array.isArray(state.messageQueues["session:harness:s3"]), true);
  assert.strictEqual(state.messageQueues["session:harness:s3"][0].message, "Queued follow-up");
  assert.strictEqual(state.activeId, "harness:s3");

  // 5. Cycle safety in JS resolveLiveShiftTarget
  state.sessions.push({{ id: "harness:c1", rotated_to: "harness:c2" }});
  state.sessions.push({{ id: "harness:c2", rotated_to: "harness:c1" }});
  assert.strictEqual(resolveLiveShiftTarget({{ id: "harness:c1", rotated_to: "harness:c2" }}), "harness:c2");

  console.log("JS_BEHAVIORAL_HARNESS_OK");
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(harness_js)
            tmp_js = tf.name
        try:
            proc = subprocess.run([node_bin, tmp_js], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"JS harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("JS_BEHAVIORAL_HARNESS_OK", proc.stdout)
        finally:
            pathlib.Path(tmp_js).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
