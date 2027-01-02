"""Hermetic regression tests for wp-4y0.80: Outbox & Up Next Queue isolation.

Bug 1: Multi-scope ``callback_wiring.drain_child_callbacks`` sweeps used to call
``store.retry_pending`` / ``store.claim`` across EVERY project without strict
scope filtering, so a later foreign project (e.g. ``proj_d5763dc6``) clobbered
another project's pending/deferred child record (e.g. ``proj_ad9bad73``) with
``decision='hold', reason='child_project_mismatch'`` even though the record
had ``project_id == child_project_id == 'proj_ad9bad73'``.

Bug 2: ``callback_wiring.audit_view`` dropped ``original_parent_id`` (and
display/staleness fields), and ``queue_triage.project_outbox_records`` returned
ALL global outbox records for EVERY thread on
``GET /api/sessions/<tid>/queue?include_outbox=1``. Stale orphan holds older
than 48h also haunted threads indefinitely.

All tests are strictly hermetic (temp dirs only, never touches live
``~/.wolfepack/`` state).
"""

from __future__ import annotations

import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

_WOLFEDEN_DIR = str(pathlib.Path(__file__).resolve().parents[1] / "packages" / "wolfeden")
if _WOLFEDEN_DIR not in sys.path:
    sys.path.insert(0, _WOLFEDEN_DIR)

import callback_outbox as co  # noqa: E402
import callback_wiring as cw  # noqa: E402
import queue_triage  # noqa: E402
import server as _server  # noqa: E402


def _make_project(pid: str, slug: str, name: str, lead_tid: str = "") -> dict:
    packs = [{"id": f"pack_{slug}", "state": "active", "priority": 1}]
    thread_packs = {}
    if lead_tid:
        packs[0]["lead_alpha_handle"] = slug
        packs[0]["lead_thread_id"] = lead_tid
        thread_packs[lead_tid] = f"pack_{slug}"
    return {
        "id": pid,
        "slug": slug,
        "name": name,
        "primary_pack_id": f"pack_{slug}",
        "packs": packs,
        "thread_packs": thread_packs,
    }


def _make_child(
    child_id: str,
    parent_id: str,
    *,
    project_id: str = "",
    turn_seq: int = 1,
    finished_at: str = "2027-01-02T15:05:11Z",
    message: str = "Child finished cleanly",
) -> dict:
    return {
        "child_id": child_id,
        "parent_id": parent_id,
        "project_id": project_id,
        "turn_seq": turn_seq,
        "finished_at": finished_at,
        "message": message,
        "status": "done",
        "sender": "beta_callback",
    }


class TestBug1MultiScopeDrainIsolation(unittest.TestCase):
    """Same-project children are never clobbered to child_project_mismatch."""

    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="wp4y080-bug1-")
        self.addCleanup(td.cleanup)
        self.state_dir = pathlib.Path(td.name)
        self.meta_dir = self.state_dir / "runs"
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self.proj_wp = _make_project("proj_ad9bad73", "wolfepack", "WolfePack", "harness:torin")
        self.proj_mar = _make_project("proj_d5763dc6", "marionette", "Marionette", "harness:mica")
        self.proj_bs = _make_project("proj_199f063a", "beatstash", "Beat Stash", "harness:vela")
        self.projects = [self.proj_bs, self.proj_wp, self.proj_mar]
        self.sessions = [
            {"id": "harness:torin", "status": "busy", "archived": False, "project_id": "proj_ad9bad73"},
            {"id": "harness:vela", "status": "busy", "archived": False, "project_id": "proj_199f063a"},
            {"id": "harness:mica", "status": "idle", "archived": False, "project_id": "proj_d5763dc6"},
        ]
        self.delivered: list[tuple[str, str, str]] = []

    def _write_child_meta(self, run_id: str):
        p = self.meta_dir / f"{run_id}.json"
        p.write_text(json.dumps({"notify_parent_on_done": True}), encoding="utf-8")
        return p

    def _meta_finder(self, run_id: str):
        return self.meta_dir / f"{run_id}.json", self.meta_dir / f"{run_id}.events.jsonl"

    def _meta_updater(self, _path, _patch, run_id=None):
        return None

    def _deliver_fn(self, target_id, message, sender="beta_callback"):
        self.delivered.append((target_id, message, sender))
        return True, ""

    def _project_provider(self):
        return {"projects": list(self.projects)}

    def _deps(self):
        return {
            "state_dir": self.state_dir,
            "project_provider": self._project_provider,
            "sessions_provider": lambda: list(self.sessions),
            "is_busy": lambda tid: any(
                s["id"] == tid and s.get("status") == "busy" for s in self.sessions
            ),
            "deliver_fn": self._deliver_fn,
            "meta_finder": self._meta_finder,
            "meta_updater": self._meta_updater,
        }

    def _records(self) -> list[dict]:
        return cw._store(self.state_dir).snapshot()

    def test_same_project_deferred_child_not_clobbered_by_later_scope(self):
        # proj_mar runs AFTER proj_wp in scopes; previously it overwrote
        # proj_wp's pending/deferred record with hold/child_project_mismatch.
        child = _make_child(
            "harness:pup-wp-1",
            "harness:torin",
            project_id="proj_ad9bad73",
        )
        enq = cw.enqueue_child_done(
            child,
            state_dir=self.state_dir,
            project_provider=self._project_provider,
            sessions_provider=lambda: list(self.sessions),
            is_busy=lambda tid: tid == "harness:torin",
        )
        self.assertTrue(enq["queued"])
        self.assertEqual(enq["decision"], co.DECISION_DEFER)
        self.assertEqual(enq["reason"], co.DEFER_TARGET_BUSY)

        # Drain while Torin is still busy (proj_mar is last scope).
        cw.drain_child_callbacks(**self._deps())
        rec = self._records()[0]
        self.assertEqual(rec["project_id"], "proj_ad9bad73")
        self.assertEqual(rec["child_project_id"], "proj_ad9bad73")
        self.assertEqual(rec["decision"], co.DECISION_DEFER)
        self.assertEqual(rec["reason"], co.DEFER_TARGET_BUSY)
        self.assertEqual(rec["target_id"], "harness:torin")
        self.assertEqual(self.delivered, [])

        # Once Torin goes idle, the next drain delivers and acks cleanly.
        self._write_child_meta("pup-wp-1")
        self.sessions[0]["status"] = "idle"
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:torin"])
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_ACKED)
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_ORIGINAL)

    def test_cross_project_child_still_holds_as_mismatch(self):
        # Genuine cross-project isolation MUST stay fail-closed.
        child_a = _make_child(
            "harness:pup-cross",
            "harness:torin",
            project_id="proj_ad9bad73",
        )
        route = co.route_child_callback(self.proj_mar, self.sessions, child_a)
        self.assertEqual(route["decision"], co.DECISION_HOLD)
        self.assertEqual(route["reason"], co.HOLD_CHILD_PROJECT_MISMATCH)

        store = co.CallbackOutbox(self.state_dir / "direct-outbox.json")
        held = store.enqueue(child_a, project=self.proj_mar, sessions=self.sessions)
        self.assertEqual(held["decision"], co.DECISION_HOLD)
        self.assertEqual(held["reason"], co.HOLD_CHILD_PROJECT_MISMATCH)

        # Direct single-scope retry with the foreign project stays held.
        retry = store.retry_pending(project=self.proj_mar, sessions=self.sessions)
        self.assertEqual(retry["held"], 1)
        rec = store.snapshot()[0]
        self.assertEqual(rec["decision"], co.DECISION_HOLD)
        self.assertEqual(rec["reason"], co.HOLD_CHILD_PROJECT_MISMATCH)

        # Retry with the matching project resolves cleanly.
        self.sessions[0]["status"] = "idle"
        retry_ok = store.retry_pending(project=self.proj_wp, sessions=self.sessions)
        self.assertEqual(retry_ok["routed"], 1)
        rec = store.snapshot()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(rec["target_id"], "harness:torin")

    def test_shared_parent_across_projects_never_clobbered_during_claim(self):
        # Two declared children targeting the same thread id under different
        # projects: claiming in proj_bs scope must not clobber proj_wp's record.
        self.sessions = [
            {"id": "harness:shared", "status": "idle", "archived": False},
        ]
        self._write_child_meta("pup-wp-s")
        self._write_child_meta("pup-bs-s")
        cw.enqueue_child_done(
            _make_child("harness:pup-wp-s", "harness:shared", project_id="proj_ad9bad73", turn_seq=1),
            state_dir=self.state_dir,
            project_provider=self._project_provider,
            sessions_provider=lambda: list(self.sessions),
        )
        cw.enqueue_child_done(
            _make_child("harness:pup-bs-s", "harness:shared", project_id="proj_199f063a", turn_seq=1),
            state_dir=self.state_dir,
            project_provider=self._project_provider,
            sessions_provider=lambda: list(self.sessions),
        )
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 2)
        for rec in self._records():
            self.assertEqual(rec["state"], co.STATE_ACKED)
            self.assertNotEqual(rec["reason"], co.HOLD_CHILD_PROJECT_MISMATCH)

    def test_deleted_project_holds_record_unavailable_not_mismatch(self):
        # Child declares a project that was later removed from projects.json.
        child = _make_child(
            "harness:pup-ghost",
            "harness:torin",
            project_id="proj_deleted_xyz",
        )
        store = cw._store(self.state_dir)
        store.enqueue(child, project=_make_project("proj_deleted_xyz", "ghost", "Ghost"), sessions=self.sessions)
        cw.drain_child_callbacks(**self._deps())
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_PENDING)
        self.assertEqual(rec["decision"], co.DECISION_HOLD)
        self.assertEqual(rec["reason"], co.HOLD_PROJECT_RECORD)
        self.assertEqual(self.delivered, [])


class TestBug2OutboxThreadIsolationAndStaleness(unittest.TestCase):
    """audit_view preserves ownership fields; Up Next filters strictly by thread."""

    def setUp(self):
        queue_triage._reset_queue_triage_state()
        self.addCleanup(queue_triage._reset_queue_triage_state)
        td = tempfile.TemporaryDirectory(prefix="wp4y080-bug2-")
        self.addCleanup(td.cleanup)
        self.state_dir = pathlib.Path(td.name)

    def test_audit_view_preserves_ownership_and_display_fields(self):
        child = _make_child(
            "harness:pup-audit",
            "harness:torin-old",
            project_id="proj_ad9bad73",
            finished_at="2027-01-02T15:05:11Z",
            message="Report ready",
        )
        proj_wp = _make_project("proj_ad9bad73", "wolfepack", "WolfePack", "harness:torin-old")
        cw.enqueue_child_done(
            child,
            state_dir=self.state_dir,
            project_provider=lambda: {"projects": [proj_wp]},
            sessions_provider=lambda: [{"id": "harness:torin-old", "status": "busy", "archived": False}],
        )
        view = cw.audit_view(state_dir=self.state_dir)
        self.assertEqual(len(view["undelivered"]), 1)
        entry = view["undelivered"][0]
        self.assertEqual(entry["original_parent_id"], "harness:torin-old")
        self.assertEqual(entry["target_id"], "harness:torin-old")
        self.assertEqual(entry["child_id"], "harness:pup-audit")
        self.assertEqual(entry["child_project_id"], "proj_ad9bad73")
        self.assertEqual(entry["finished_at"], "2027-01-02T15:05:11Z")
        self.assertEqual(entry["message"], "Report ready")
        self.assertEqual(entry["sender"], "beta_callback")
        self.assertTrue(entry["created_at"])
        self.assertTrue(entry["updated_at"])

    def test_project_outbox_records_strictly_isolates_threads(self):
        recs = [
            {
                "dedup_id": "cb-torin-1",
                "child_id": "harness:pup-t",
                "original_parent_id": "harness:torin",
                "target_id": "harness:torin",
                "decision": "defer",
                "reason": "target_busy",
                "state": "pending",
                "created_at": "2027-01-02T15:00:00Z",
            },
            {
                "dedup_id": "cb-vela-1",
                "child_id": "harness:pup-v",
                "original_parent_id": "harness:vela",
                "target_id": "",
                "decision": "hold",
                "reason": "parent_session_missing",
                "state": "pending",
                "created_at": "2027-01-02T15:00:00Z",
            },
            {
                "dedup_id": "cb-orphan-no-owner",
                "child_id": "harness:pup-o",
                "original_parent_id": "",
                "target_id": "",
                "decision": "hold",
                "reason": "no_parent_reference",
                "state": "pending",
                "created_at": "2027-01-02T15:00:00Z",
            },
        ]
        now = "2027-01-02T15:30:00Z"
        torin_items = queue_triage.project_outbox_records(recs, thread_id="harness:torin", now=now, overlay={})
        self.assertEqual([it["dedup_id"] for it in torin_items], ["cb-torin-1"])

        vela_items = queue_triage.project_outbox_records(recs, thread_id="harness:vela", now=now, overlay={})
        self.assertEqual([it["dedup_id"] for it in vela_items], ["cb-vela-1"])

        sara_items = queue_triage.project_outbox_records(recs, thread_id="harness:sara", now=now, overlay={})
        self.assertEqual(sara_items, [])

    def test_rotation_lineage_matches_ancestor_without_ambiguous_alias_leak(self):
        fake_sessions = [
            {
                "id": "harness:torin-v1",
                "archived": True,
                "rotated_to": "harness:torin-v2",
                "alias_ids": ["shared-ambig"],
            },
            {
                "id": "harness:torin-v2",
                "archived": False,
                "rotated_from": "harness:torin-v1",
                "alias_ids": ["torin-alias"],
            },
            {
                "id": "harness:vela",
                "archived": False,
                "alias_ids": ["shared-ambig"],
            },
        ]
        fake_srv = mock.MagicMock()
        fake_srv._list_sessions.return_value = fake_sessions

        recs = [
            {
                "dedup_id": "cb-old-shift",
                "original_parent_id": "harness:torin-v1",
                "target_id": "",
                "decision": "hold",
                "reason": "retired_no_promised_redirect",
                "state": "pending",
                "created_at": "2027-01-02T14:00:00Z",
            },
            {
                "dedup_id": "cb-alias-match",
                "original_parent_id": "torin-alias",
                "target_id": "torin-alias",
                "decision": "defer",
                "reason": "target_busy",
                "state": "pending",
                "created_at": "2027-01-02T14:00:00Z",
            },
            {
                "dedup_id": "cb-vela-other",
                "original_parent_id": "harness:vela",
                "target_id": "harness:vela",
                "decision": "defer",
                "reason": "target_busy",
                "state": "pending",
                "created_at": "2027-01-02T14:00:00Z",
            },
        ]
        now = "2027-01-02T15:30:00Z"
        torin_peek = queue_triage.peek_queue(
            "harness:torin-v2",
            srv=fake_srv,
            include_outbox=True,
            outbox_records=recs,
            now=now,
        )
        self.assertEqual(
            {it["dedup_id"] for it in torin_peek["outbox"]},
            {"cb-old-shift", "cb-alias-match"},
        )

        # Vela must NOT see Torin's callbacks even though they share "shared-ambig".
        vela_peek = queue_triage.peek_queue(
            "harness:vela",
            srv=fake_srv,
            include_outbox=True,
            outbox_records=recs,
            now=now,
        )
        self.assertEqual([it["dedup_id"] for it in vela_peek["outbox"]], ["cb-vela-other"])

    def test_stale_orphan_hold_flagged_hidden_by_default_and_dismissable(self):
        old_hold = {
            "dedup_id": "cb-stale-dec29",
            "original_parent_id": "harness:torin",
            "target_id": "",
            "decision": "hold",
            "reason": "project_record_unavailable",
            "state": "pending",
            "created_at": "2026-12-29T13:49:50Z",
            "finished_at": "2026-12-29T13:49:47Z",
            # Watcher sweeps bump updated_at — staleness must ignore it.
            "updated_at": "2027-01-02T15:20:00Z",
        }
        fresh_hold = {
            "dedup_id": "cb-fresh-today",
            "original_parent_id": "harness:torin",
            "target_id": "",
            "decision": "hold",
            "reason": "parent_session_missing",
            "state": "pending",
            "created_at": "2027-01-02T14:00:00Z",
        }
        fresh_defer = {
            "dedup_id": "cb-old-defer-still-active",
            "original_parent_id": "harness:torin",
            "target_id": "harness:torin",
            "decision": "defer",
            "reason": "target_busy",
            "state": "pending",
            "created_at": "2026-12-29T00:00:00Z",
        }
        now = "2027-01-02T15:30:00Z"

        default_peek = queue_triage.peek_queue(
            "harness:torin",
            include_outbox=True,
            outbox_records=[old_hold, fresh_hold, fresh_defer],
            now=now,
        )
        self.assertEqual(
            {it["dedup_id"] for it in default_peek["outbox"]},
            {"cb-fresh-today", "cb-old-defer-still-active"},
        )

        with_stale = queue_triage.peek_queue(
            "harness:torin",
            include_outbox=True,
            include_stale_outbox=True,
            outbox_records=[old_hold, fresh_hold, fresh_defer],
            now=now,
        )
        by_did = {it["dedup_id"]: it for it in with_stale["outbox"]}
        self.assertTrue(by_did["cb-stale-dec29"]["is_stale"])
        self.assertFalse(by_did["cb-fresh-today"]["is_stale"])
        self.assertFalse(by_did["cb-old-defer-still-active"]["is_stale"])

        # Explicit overlay dismiss hides it permanently even with include_stale=True.
        res = queue_triage.dismiss_stale_outbox_holds(
            [old_hold, fresh_hold, fresh_defer], now=now
        )
        self.assertEqual(res["stale_count"], 1)
        self.assertEqual(res["dismissed_count"], 1)
        after = queue_triage.peek_queue(
            "harness:torin",
            include_outbox=True,
            include_stale_outbox=True,
            outbox_records=[old_hold, fresh_hold, fresh_defer],
            now=now,
        )
        self.assertNotIn("cb-stale-dec29", {it["dedup_id"] for it in after["outbox"]})


class TestBug2HttpQueueIsolation(unittest.TestCase):
    """End-to-end HTTP test: GET /api/sessions/<tid>/queue?include_outbox=1."""

    ENV_KEYS = (
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_THREAD_QUEUES_PATH",
        "WOLFEPACK_PROJECTS_DIR",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        td = tempfile.TemporaryDirectory(prefix="wp4y080-http-")
        self.addCleanup(td.cleanup)
        self.tmp = pathlib.Path(td.name).resolve()
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_THREAD_QUEUES_PATH"] = str(self.tmp / "thread-queues.json")
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        self.addCleanup(self._restore_env)
        self.addCleanup(self._reset_state)
        self._reset_state()

        self._patchers = []

        def _patch(target, attr, **kwargs):
            p = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(p)
            return p.start()

        _patch(_server, "DEMO_MODE", new=False)
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server, "_list_sessions", return_value=[
            {"id": "harness:torin", "status": "busy", "archived": False},
            {"id": "harness:vela", "status": "busy", "archived": False},
            {"id": "harness:sara", "status": "idle", "archived": False},
            {"id": "harness:mica", "status": "idle", "archived": False},
        ])
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown)

        proj_wp = _make_project("proj_ad9bad73", "wolfepack", "WolfePack", "harness:torin")
        proj_bs = _make_project("proj_199f063a", "beatstash", "Beat Stash", "harness:vela")
        proj_provider = lambda: {"projects": [proj_wp, proj_bs]}
        sess_provider = lambda: [
            {"id": "harness:torin", "status": "busy", "archived": False, "project_id": "proj_ad9bad73"},
            {"id": "harness:vela", "status": "busy", "archived": False, "project_id": "proj_199f063a"},
        ]
        self.torin_enq = cw.enqueue_child_done(
            _make_child("harness:pup-torin", "harness:torin", project_id="proj_ad9bad73"),
            state_dir=self.projects_dir,
            project_provider=proj_provider,
            sessions_provider=sess_provider,
        )
        self.vela_enq = cw.enqueue_child_done(
            _make_child("harness:pup-vela", "harness:vela", project_id="proj_199f063a"),
            state_dir=self.projects_dir,
            project_provider=proj_provider,
            sessions_provider=sess_provider,
        )

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _reset_state(self):
        queue_triage._reset_queue_triage_state()
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def _teardown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self._server_thread.join(timeout=5)
        except Exception:
            pass
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass

    def _get_queue(self, tid: str):
        enc = urllib.parse.quote(tid, safe="")
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            conn.request("GET", f"/api/sessions/{enc}/queue?include_outbox=1", headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
        finally:
            conn.close()

    def test_http_queue_only_returns_owning_threads_outbox_records(self):
        st, body = self._get_queue("harness:torin")
        self.assertEqual(st, 200, body)
        self.assertEqual([it["dedup_id"] for it in body["outbox"]], [self.torin_enq["dedup_id"]])

        st, body = self._get_queue("harness:vela")
        self.assertEqual(st, 200, body)
        self.assertEqual([it["dedup_id"] for it in body["outbox"]], [self.vela_enq["dedup_id"]])

        for other in ("harness:sara", "harness:mica"):
            st, body = self._get_queue(other)
            self.assertEqual(st, 200, body)
            self.assertEqual(body["outbox"], [], f"leaked outbox onto {other}")
            self.assertEqual(body["counts"]["outbox"], 0)


if __name__ == "__main__":
    unittest.main()
