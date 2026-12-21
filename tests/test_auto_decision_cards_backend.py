#!/usr/bin/env python3
"""Hermetic backend tests for Auto Decision-Card Mode (wp-e3l.29)."""
from __future__ import annotations

import datetime
import json
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import server as _server  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
from tests.test_zero_drop_compaction import (  # noqa: E402
    _HermeticLedgerMixin,
    _write_harness_session,
    _write_json,
)


def _card_block(kind: str, payload: dict) -> str:
    return f"```{kind}\n{json.dumps(payload, indent=2)}\n```"


def _backdate_commitment(ledger_path: pathlib.Path, commitment_id: str, created_at: str) -> None:
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("op") == "create" and ev.get("id") == commitment_id:
            ev["created_at"] = created_at
            ev["updated_at"] = created_at
        out.append(json.dumps(ev))
    ledger_path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


def _past_iso(seconds_ago: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _future_iso(seconds_ahead: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds_ahead)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestAutoDecisionConfigApi(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env(start_http=True)

    def tearDown(self):
        self._teardown_env()

    def test_get_post_patch_config_persists_validates_and_publishes_sse(self):
        status, body = self._http("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(body["auto_decide_cards"])
        self.assertEqual(body["auto_decide_timeout_sec"], 600)

        published = []
        with mock.patch.object(
            _server._SIDEBAR_SSE_HUB,
            "publish",
            side_effect=lambda event, data: published.append((event, data)),
        ):
            st, res = self._http(
                "PATCH",
                "/api/config",
                {"auto_decide_cards": False, "auto_decide_timeout_sec": 900},
            )
        self.assertEqual(st, 200)
        self.assertFalse(res["auto_decide_cards"])
        self.assertEqual(res["auto_decide_timeout_sec"], 900)
        self.assertEqual(
            published,
            [("config", {"auto_decide_cards": False, "auto_decide_timeout_sec": 900})],
        )

        # Reload via GET
        st2, body2 = self._http("GET", "/api/config")
        self.assertEqual(st2, 200)
        self.assertFalse(body2["auto_decide_cards"])
        self.assertEqual(body2["auto_decide_timeout_sec"], 900)

        # POST updates timeout and emits SSE
        published.clear()
        with mock.patch.object(
            _server._SIDEBAR_SSE_HUB,
            "publish",
            side_effect=lambda event, data: published.append((event, data)),
        ):
            st3, res3 = self._http(
                "POST",
                "/api/config",
                {"auto_decide_cards": True, "auto_decide_timeout_sec": 300},
            )
        self.assertEqual(st3, 200)
        self.assertTrue(res3["auto_decide_cards"])
        self.assertEqual(res3["auto_decide_timeout_sec"], 300)
        self.assertEqual(
            published,
            [("config", {"auto_decide_cards": True, "auto_decide_timeout_sec": 300})],
        )

        # Validation rejects non-bool, bool-as-int, and out-of-range timeouts
        for bad_payload in (
            {"auto_decide_cards": "yes"},
            {"auto_decide_timeout_sec": True},
            {"auto_decide_timeout_sec": "600"},
            {"auto_decide_timeout_sec": 29},
            {"auto_decide_timeout_sec": 86401},
        ):
            bad_st, _ = self._http("PATCH", "/api/config", bad_payload)
            self.assertEqual(bad_st, 400, f"expected 400 for {bad_payload!r}")

    def test_demo_mode_get_config_exposes_auto_decide_defaults(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            st, body = self._http("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertTrue(body["auto_decide_cards"])
        self.assertEqual(body["auto_decide_timeout_sec"], 600)


class TestAutoDecisionExtractionAndHelpers(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env(start_http=False)

    def tearDown(self):
        self._teardown_env()

    def test_capture_emitted_cards_metadata_for_action_decision_and_dispatch(self):
        action_md = _card_block(
            "action-card",
            {
                "id": "card-deploy-1",
                "title": "Deploy Strategy",
                "recommended_option_id": "opt_safe",
                "options": [
                    {
                        "id": "opt_safe",
                        "label": "Canary first",
                        "reply_text": "Roll out canary to 10% traffic",
                        "api_action": {"method": "POST", "path": "/api/fleet/apply"},
                    },
                    {"id": "opt_fast", "label": "All at once"},
                ],
            },
        )
        decision_md = _card_block(
            "decision-card",
            {
                "id": "card-theme-1",
                "title": "Default Theme",
                "recommended_option_id": "opt_dark",
                "options": [
                    {"id": "opt_dark", "label": "Dark mode"},
                    {"id": "opt_light", "label": "Light mode"},
                ],
            },
        )
        no_rec_md = _card_block(
            "action-card",
            {
                "id": "card-norec",
                "title": "No Rec Card",
                "options": [{"id": "a", "label": "Option A"}],
            },
        )
        dangling_md = _card_block(
            "decision-card",
            {
                "id": "card-dangling",
                "title": "Dangling Rec",
                "recommended_option_id": "does_not_exist",
                "options": [{"id": "a", "label": "Option A"}],
            },
        )
        dispatch_md = _card_block(
            "dispatch-card",
            {
                "id": "card-disp-1",
                "title": "Handoff to Nova",
                "recommended_option_id": "opt_go",
                "options": [{"id": "opt_go", "label": "Send now", "reply_text": "Send now"}],
            },
        )

        recs = _task_ledger.capture_emitted_cards(
            "\n\n".join([action_md, decision_md, no_rec_md, dangling_md, dispatch_md]),
            project_id="proj-a",
            thread_id="harness:t-extract",
            path=self.ledger_path,
        )
        by_key = {r["card_key"]: r for r in recs}

        act = by_key["card-deploy-1"]["meta"]
        self.assertEqual(act["recommended_option_id"], "opt_safe")
        self.assertEqual(act["recommended_label"], "Canary first")
        self.assertEqual(act["recommended_reply_text"], "Roll out canary to 10% traffic")
        self.assertTrue(act["has_api_action"])
        self.assertEqual(act["recommended_api_action_path"], "/api/fleet/apply")
        self.assertEqual(act["option_replies"], ["Roll out canary to 10% traffic"])

        dec = by_key["card-theme-1"]["meta"]
        self.assertEqual(dec["recommended_option_id"], "opt_dark")
        self.assertEqual(dec["recommended_label"], "Dark mode")
        self.assertEqual(dec["recommended_reply_text"], "Dark mode")
        self.assertFalse(dec["has_api_action"])
        self.assertEqual(dec["recommended_api_action_path"], "")

        for empty_key in ("card-norec", "card-dangling", "card-disp-1"):
            meta = by_key[empty_key]["meta"]
            self.assertEqual(meta["recommended_option_id"], "")
            self.assertEqual(meta["recommended_label"], "")
            self.assertEqual(meta["recommended_reply_text"], "")
            self.assertFalse(meta["has_api_action"])
            self.assertEqual(meta["recommended_api_action_path"], "")

    def test_pure_helpers_formatting_tier3_and_iso_now(self):
        self.assertEqual(
            _task_ledger.format_auto_decision_reply("Ship", "Go live", timeout_sec=600),
            "Decision (Ship): Go live [Auto-selected after 10m]",
        )
        self.assertEqual(
            _task_ledger.format_auto_decision_reply("Ship", "Go live", timeout_sec=95),
            "Decision (Ship): Go live [Auto-selected after 1m 35s]",
        )
        self.assertEqual(
            _task_ledger.format_auto_decision_reply("Ship", "Go live", timeout_sec=45),
            "Decision (Ship): Go live [Auto-selected after 45s]",
        )

        for blocked in (
            "/api/fleet/apply",
            "/api/fleet/apply?force=1",
            "/api/fleet/policy/",
            "/api/den-lead/mutate",
            "/api/server/restart",
            "/api/permissions/grant",
            "/api/projects/x/failover",
            "/api/items/delete",
            "/api/cache/purge",
        ):
            self.assertTrue(_task_ledger.is_tier3_or_destructive_api_action(blocked), blocked)

        for safe in ("", "/api/fleet/snapshot", "/api/config", "/api/beads"):
            self.assertFalse(_task_ledger.is_tier3_or_destructive_api_action(safe), safe)

        # ISO string `now` parsing and oldest-first sorting
        md_old = _card_block(
            "action-card",
            {
                "id": "due-old",
                "title": "Old",
                "recommended_option_id": "a",
                "options": [{"id": "a", "label": "Yes A"}],
            },
        )
        md_new = _card_block(
            "action-card",
            {
                "id": "due-new",
                "title": "New",
                "recommended_option_id": "a",
                "options": [{"id": "a", "label": "Yes B"}],
            },
        )
        recs = _task_ledger.capture_emitted_cards(
            md_old + "\n" + md_new, thread_id="harness:t-order", path=self.ledger_path
        )
        by_key = {r["card_key"]: r for r in recs}
        _backdate_commitment(self.ledger_path, by_key["due-old"]["id"], "2026-12-21T10:00:00Z")
        _backdate_commitment(self.ledger_path, by_key["due-new"]["id"], "2026-12-21T10:05:00Z")

        due = _task_ledger.find_due_auto_decide_cards(
            timeout_sec=600, now="2026-12-21T10:15:00Z", path=self.ledger_path
        )
        self.assertEqual([d["card_key"] for d in due], ["due-old", "due-new"])

        due_partial = _task_ledger.find_due_auto_decide_cards(
            timeout_sec=600, now="2026-12-21T10:11:00Z", path=self.ledger_path
        )
        self.assertEqual([d["card_key"] for d in due_partial], ["due-old"])


class TestAutoDecisionSweepAndLifecycle(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env(start_http=True)

    def tearDown(self):
        self._teardown_env()

    def _make_idle_session(self, run_id: str, **overrides) -> str:
        meta = {
            "id": f"harness:{run_id}",
            "run_id": run_id,
            "source": "harness",
            "status": "idle",
            "archived": False,
            "cwd": str(self.repo_a),
            "title": run_id,
        }
        meta.update(overrides)
        _write_harness_session(self.runs_dir, run_id, meta, events=[])
        _server._invalidate_sessions_cache()
        return f"harness:{run_id}"

    def _capture_due_card(
        self,
        thread_id: str,
        *,
        card_key: str = "card-1",
        title: str = "Rollout Plan",
        option_id: str = "opt_a",
        label: str = "Gradual rollout",
        reply_text: str = "Use gradual rollout across nodes",
        api_action: dict | None = None,
        seconds_ago: int = 720,
        project_id: str = "",
    ) -> dict:
        opt: dict = {"id": option_id, "label": label, "reply_text": reply_text}
        if api_action is not None:
            opt["api_action"] = api_action
        md = _card_block(
            "action-card",
            {
                "id": card_key,
                "title": title,
                "recommended_option_id": option_id,
                "options": [opt],
            },
        )
        rec = _task_ledger.capture_emitted_cards(
            md, project_id=project_id, thread_id=thread_id, path=self.ledger_path
        )[0]
        _backdate_commitment(self.ledger_path, rec["id"], _past_iso(seconds_ago))
        return rec

    def test_sweep_happy_path_idempotency_and_sse(self):
        tid = self._make_idle_session("run-happy")
        rec = self._capture_due_card(tid, title="Pick Region", reply_text="Deploy to us-west-2")

        delivered = []
        published = []

        def fake_deliver(target_tid, text, sender=""):
            delivered.append((target_tid, text, sender))
            return (True, "")

        with mock.patch.object(
            _server._SIDEBAR_SSE_HUB,
            "publish",
            side_effect=lambda event, data: published.append((event, data)),
        ):
            res1 = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path, deliver_fn=fake_deliver
            )
            res2 = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path, deliver_fn=fake_deliver
            )

        self.assertEqual(res1["decided"], 1)
        self.assertEqual(res2["decided"], 0)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], tid)
        self.assertEqual(
            delivered[0][1],
            "Decision (Pick Region): Deploy to us-west-2 [Auto-selected after 10m]",
        )
        self.assertEqual(delivered[0][2], "auto_decide")

        stored = _task_ledger.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(stored["status"], "resolved")
        self.assertEqual(stored["resolution"], "auto_decided")
        self.assertEqual(stored["meta"]["auto_decided_thread_id"], tid)
        self.assertFalse(stored["meta"]["api_action_skipped"])

        self.assertEqual(len(published), 1)
        self.assertEqual(published[0][0], "action_card_auto_decided")
        self.assertEqual(published[0][1]["commitment_id"], rec["id"])
        self.assertEqual(published[0][1]["thread_id"], tid)

    def test_sweep_disabled_by_config(self):
        tid = self._make_idle_session("run-disabled")
        self._capture_due_card(tid)
        _write_json(self.config_path, {"warm_sessions_enabled": True, "auto_decide_cards": False})

        delivered = []
        res = _server._run_auto_decide_sweep_once(
            ledger_path=self.ledger_path,
            deliver_fn=lambda *a, **kw: delivered.append((a, kw)) or (True, ""),
        )
        self.assertFalse(res["enabled"])
        self.assertEqual(res["decided"], 0)
        self.assertEqual(delivered, [])

    def test_tier3_api_action_is_never_executed(self):
        tid = self._make_idle_session("run-tier3")
        rec = self._capture_due_card(
            tid,
            title="Fleet Apply",
            reply_text="Proceed with recommended fleet policy",
            api_action={"method": "POST", "path": "/api/fleet/apply"},
        )

        delivered = []
        api_calls = []

        with mock.patch.object(
            _server.WolfeDenHandler,
            "_post_config",
            side_effect=lambda *a, **kw: api_calls.append(("post_config", a, kw)),
        ), mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not call HTTP")):
            res = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path,
                deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
            )

        self.assertEqual(res["decided"], 1)
        self.assertEqual(api_calls, [])
        self.assertEqual(len(delivered), 1)
        self.assertIn("Tier-3 api_action not auto-executed", delivered[0][1])
        stored = _task_ledger.get_commitment(rec["id"], path=self.ledger_path)
        self.assertTrue(stored["meta"]["api_action_skipped"])
        self.assertTrue(stored["meta"]["tier3_api_action_skipped"])
        self.assertEqual(stored["meta"]["recommended_api_action_path"], "/api/fleet/apply")

    def test_manual_reply_cancellation_keeps_card_open_and_prevents_auto_decide(self):
        tid = self._make_idle_session("run-cancel")
        rec = self._capture_due_card(tid, title="Keep Open")

        cancelled = _task_ledger.cancel_auto_decide_for_thread(
            tid, reason="manual_reply", path=self.ledger_path
        )
        self.assertEqual(len(cancelled), 1)
        stored = _task_ledger.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(stored["status"], "open")
        self.assertTrue(stored["meta"]["auto_decide_cancelled"])
        self.assertEqual(stored["meta"]["auto_decide_cancel_reason"], "manual_reply")
        # Earlier metadata survives shallow merge
        self.assertEqual(stored["meta"]["recommended_option_id"], "opt_a")

        delivered = []
        orig_load = _server._load_session_meta_light

        def _fake_load(src, key, need_context_pct=False):
            meta = orig_load(src, key, need_context_pct=need_context_pct)
            if key == "run-running":
                meta = dict(meta)
                meta["status"] = "running"
            return meta

        with mock.patch.object(_server, "_load_session_meta_light", side_effect=_fake_load):
            res = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path,
                deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
            )
        self.assertEqual(res["decided"], 0)
        self.assertEqual(delivered, [])

    def test_dismiss_card_endpoint(self):
        tid = self._make_idle_session("run-dismiss")
        rec = self._capture_due_card(tid, card_key="dismiss-me", title="Dismiss Me")

        st, body = self._http(
            "POST",
            "/api/commitments/dismiss-card",
            {"thread_id": tid, "card_key": "dismiss-me", "title": "Dismiss Me"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(body, {"ok": True, "resolved": 1})

        stored = _task_ledger.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(stored["status"], "resolved")
        self.assertEqual(stored["resolution"], "dismissed")

        # Validation error when neither thread_id nor card_key supplied
        st_bad, _ = self._http("POST", "/api/commitments/dismiss-card", {"title": "Only Title"})
        self.assertEqual(st_bad, 400)

        # Demo mode blocks dismiss
        with mock.patch.object(_server, "DEMO_MODE", True):
            st_demo, _ = self._http(
                "POST", "/api/commitments/dismiss-card", {"thread_id": tid, "card_key": "dismiss-me"}
            )
        self.assertEqual(st_demo, 403)

    def test_rotated_thread_delivers_to_live_leaf_and_dead_skips(self):
        old_tid = self._make_idle_session("run-rot-old", rotated_to="harness:run-rot-leaf")
        leaf_tid = self._make_idle_session("run-rot-leaf")
        rec = self._capture_due_card(old_tid, title="Rotated Card", reply_text="Follow leaf")

        self.assertEqual(
            _task_ledger.resolve_live_leaf_thread_id(old_tid, srv=_server), leaf_tid
        )

        delivered = []
        res = _server._run_auto_decide_sweep_once(
            ledger_path=self.ledger_path,
            deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
        )
        self.assertEqual(res["decided"], 1)
        self.assertEqual(delivered[0][0], leaf_tid)
        stored = _task_ledger.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(stored["meta"]["auto_decided_thread_id"], leaf_tid)

        # Rotated to dead target -> resolve_live_leaf_thread_id returns ""
        dead_old = self._make_idle_session("run-rot-dead-src", rotated_to="harness:run-rot-dead-dst")
        self._make_idle_session("run-rot-dead-dst", status="stopped")
        self._capture_due_card(dead_old, card_key="dead-rot-card")
        with mock.patch.object(
            _server,
            "_resolve_live_shift_leaf_for_session",
            return_value={"rotated": True, "is_live": False, "target_id": "harness:run-rot-dead-dst"},
        ):
            self.assertEqual(_task_ledger.resolve_live_leaf_thread_id(dead_old, srv=_server), "")
            delivered.clear()
            res_dead = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path,
                deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
            )
        self.assertEqual(res_dead["decided"], 0)
        self.assertEqual(delivered, [])

    def test_skips_archived_dead_running_and_antigravity_threads(self):
        archived_cfg_tid = self._make_idle_session("run-arch-cfg")
        archived_meta_tid = self._make_idle_session("run-arch-meta", archived=True)
        stopped_tid = self._make_idle_session("run-stopped", status="stopped")
        running_tid = self._make_idle_session("run-running", status="running")
        _write_json(
            self.config_path,
            {"warm_sessions_enabled": True, "archived_ids": [archived_cfg_tid]},
        )

        for idx, tid in enumerate(
            (archived_cfg_tid, archived_meta_tid, stopped_tid, running_tid, "antigravity:ro-1")
        ):
            self._capture_due_card(tid, card_key=f"skip-{idx}")

        delivered = []
        res = _server._run_auto_decide_sweep_once(
            ledger_path=self.ledger_path,
            deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
        )
        self.assertEqual(res["decided"], 0)
        self.assertEqual(delivered, [])

    def test_not_due_card_is_ignored_until_timeout(self):
        tid = self._make_idle_session("run-fresh")
        rec = self._capture_due_card(tid, seconds_ago=60)
        delivered = []
        res = _server._run_auto_decide_sweep_once(
            now=_future_iso(0),
            ledger_path=self.ledger_path,
            deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
        )
        self.assertEqual(res["decided"], 0)
        self.assertEqual(delivered, [])
        self.assertEqual(_task_ledger.get_commitment(rec["id"], path=self.ledger_path)["status"], "open")

    def test_m1_manual_reply_on_rotated_leaf_cancels_pre_rotation_card(self):
        old_tid = self._make_idle_session("run-m1-old", rotated_to="harness:run-m1-leaf")
        leaf_tid = self._make_idle_session("run-m1-leaf")
        rec = self._capture_due_card(old_tid, card_key="m1-card", title="Rotated Cancel Test")

        # Human replies to the live leaf (not old_tid): cancel must match via live leaf
        cancelled = _task_ledger.cancel_auto_decide_for_thread(
            leaf_tid, reason="manual_reply", srv=_server, path=self.ledger_path
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["id"], rec["id"])

        delivered = []
        res = _server._run_auto_decide_sweep_once(
            ledger_path=self.ledger_path,
            deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
        )
        self.assertEqual(res["decided"], 0)
        self.assertEqual(delivered, [])

    def test_m2_oserror_after_delivery_never_double_posts(self):
        tid = self._make_idle_session("run-m2-oserr")
        rec1 = self._capture_due_card(tid, card_key="m2-card-1", title="First Card", seconds_ago=900)
        rec2 = self._capture_due_card(tid, card_key="m2-card-2", title="Second Card", seconds_ago=800)

        delivered = []
        orig_update = _task_ledger.update_commitment

        def _flaky_update(cid, **kwargs):
            # Allow claim_auto_decide (status=None), fail the post-delivery resolve on rec1
            if cid == rec1["id"] and kwargs.get("status") == "resolved":
                raise OSError("simulated sharing violation")
            return orig_update(cid, **kwargs)

        with mock.patch.object(_task_ledger, "update_commitment", side_effect=_flaky_update):
            res1 = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path,
                deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
            )

        # rec1 delivered once (in_flight persisted), loop did not crash and rec2 also decided!
        self.assertEqual(len(delivered), 2)
        self.assertEqual(res1["decided"], 1)
        stored1 = _task_ledger.get_commitment(rec1["id"], path=self.ledger_path)
        self.assertTrue(stored1["meta"].get("auto_decide_in_flight"))

        # Second sweep must NOT re-deliver rec1 or rec2
        res2 = _server._run_auto_decide_sweep_once(
            ledger_path=self.ledger_path,
            deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
        )
        self.assertEqual(res2["decided"], 0)
        self.assertEqual(len(delivered), 2)

    def test_m3_atomic_claim_and_release_prevents_race_with_manual_reconcile(self):
        tid = self._make_idle_session("run-m3-race")
        rec = self._capture_due_card(tid, card_key="m3-card", title="Race Card")

        # Claim succeeds once; second claim returns None
        first_claim = _task_ledger.claim_auto_decide(rec["id"], path=self.ledger_path)
        self.assertIsNotNone(first_claim)
        self.assertIsNone(_task_ledger.claim_auto_decide(rec["id"], path=self.ledger_path))

        # Delivery failure releases claim so a future tick can retry
        self.assertTrue(_task_ledger.release_auto_decide_claim(rec["id"], path=self.ledger_path))
        # Manual click reconciles the card -> claim must now return None
        _task_ledger.reconcile_card_decision(
            "Decision (Race Card): Proceed with A",
            thread_id=tid,
            path=self.ledger_path,
        )
        self.assertIsNone(_task_ledger.claim_auto_decide(rec["id"], path=self.ledger_path))

        # Delivery failure in sweep releases claim so next sweep succeeds
        rec_retry = self._capture_due_card(tid, card_key="m3-retry", title="Retry Card")
        attempts = []

        def _fail_once(t, txt, sender=""):
            attempts.append(txt)
            return (False, "transient") if len(attempts) == 1 else (True, "")

        res_fail = _server._run_auto_decide_sweep_once(ledger_path=self.ledger_path, deliver_fn=_fail_once)
        self.assertEqual(res_fail["decided"], 0)
        res_ok = _server._run_auto_decide_sweep_once(ledger_path=self.ledger_path, deliver_fn=_fail_once)
        self.assertEqual(res_ok["decided"], 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(
            _task_ledger.get_commitment(rec_retry["id"], path=self.ledger_path)["status"],
            "resolved",
        )

    def test_m4_cancel_auto_decide_endpoint_resolves_clicked_and_cancels_sibling(self):
        tid = self._make_idle_session("run-m4-api")
        clicked = self._capture_due_card(tid, card_key="m4-clicked", title="Clicked API Card")
        sibling = self._capture_due_card(tid, card_key="m4-sibling", title="Sibling Card")

        st, body = self._http(
            "POST",
            "/api/commitments/cancel-auto-decide",
            {
                "thread_id": tid,
                "card_key": "m4-clicked",
                "title": "Clicked API Card",
                "reason": "card_action",
                "resolve_card": True,
                "resolution": "Run Cleanup",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(body, {"ok": True, "cancelled": 1, "resolved": 1})

        self.assertEqual(
            _task_ledger.get_commitment(clicked["id"], path=self.ledger_path)["status"],
            "resolved",
        )
        sib_stored = _task_ledger.get_commitment(sibling["id"], path=self.ledger_path)
        self.assertEqual(sib_stored["status"], "open")
        self.assertTrue(sib_stored["meta"].get("auto_decide_cancelled"))
        self.assertEqual(sib_stored["meta"].get("auto_decide_cancel_reason"), "card_action")

        # Missing thread_id -> 400
        st_bad, _ = self._http("POST", "/api/commitments/cancel-auto-decide", {"reason": "card_action"})
        self.assertEqual(st_bad, 400)

        # Demo mode -> 403
        with mock.patch.object(_server, "DEMO_MODE", True):
            st_demo, _ = self._http("POST", "/api/commitments/cancel-auto-decide", {"thread_id": tid})
            self.assertEqual(st_demo, 403)

    def test_m7_more_than_500_open_commitments_still_finds_oldest_due_card(self):
        tid = self._make_idle_session("run-m7-many")
        oldest = self._capture_due_card(tid, card_key="m7-oldest", title="Oldest Due Card", seconds_ago=3600)
        # Append 510 newer non-card commitments directly so the ledger has >500 open rows
        lines = []
        base_ts = _future_iso(-10)
        for i in range(510):
            ev = {
                "op": "record",
                "id": f"cmt_noise_{i:04d}",
                "kind": "bridge_memo",
                "title": f"Memo {i}",
                "summary": "",
                "project_id": "proj_test",
                "thread_id": tid,
                "status": "open",
                "created_at": base_ts,
                "updated_at": base_ts,
                "meta": {},
            }
            lines.append(json.dumps(ev))
        with self.ledger_path.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        due = _task_ledger.find_due_auto_decide_cards(timeout_sec=600, path=self.ledger_path)
        self.assertEqual([r["id"] for r in due], [oldest["id"]])

    def test_m8_standard_api_action_notes_action_not_auto_executed(self):
        tid = self._make_idle_session("run-m8-std-api")
        self._capture_due_card(
            tid,
            card_key="m8-std",
            title="Run Janitor",
            reply_text="Proceed with janitor sweep",
            api_action={"method": "POST", "path": "/api/janitor/run", "body": {"dry_run": True}},
        )
        delivered = []
        res = _server._run_auto_decide_sweep_once(
            ledger_path=self.ledger_path,
            deliver_fn=lambda t, txt, sender="": delivered.append((t, txt, sender)) or (True, ""),
        )
        self.assertEqual(res["decided"], 1)
        self.assertIn("api_action not auto-executed", delivered[0][1])
        self.assertNotIn("Tier-3", delivered[0][1])


if __name__ == "__main__":
    unittest.main()
