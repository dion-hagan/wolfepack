"""Hermetic tests for the A/B update-transaction state machine, Pulse interlock,
G_n rollback and the ``update-gate.v1`` Action Card facade (Bead wp-3qi.6).

Covers:
1. Atomic ``os.replace`` Zone C writes (temp-dir ``local_dir``; corrupt reads
   fail closed; retry budget under simulated Windows ``PermissionError``).
2. The strict spec §7 stage machine (happy path + illegal-transition rejection
   + create conflict over an in-flight tx).
3. ``G_n`` snapshots and the startup reconciler (interrupted SWAPPING, stale
   vs fresh VERIFYING, expired tx, settled/no-tx passthrough) with pointer
   restore.
4. Graduation (full + partialAbsorb), quarantine, migrate and bind-slot
   resolutions through the Human/CEO-gated HTTP facade, including the 401/403
   auth walls and the ``confirm: true`` requirement.
5. The update-gate.v1 Action Card (query-string actions split into the body,
   Stay-Pinned escape hatch, dedupe, fence render + task-ledger extraction).
6. The Pulse interlock: GATE_BLOCKED skip + card, STAGED window takeover +
   drain, checkpoint swap prep (teardown + DRAINING->SWAPPING->VERIFYING),
   safe-mode teardown, boot-watchdog commit, failed-restart rollback.
7. ``scripts/update.py`` ``run_preflight`` with fake git/probe runners
   (STAGED vs GATE_BLOCKED vs conflict).
8. Thin server.py delegation (no ``/api/updates/tx`` route literals in the
   monolith; ``SAFE_MODE`` global present).

Safety rails:
- NEVER touches live ``~/.wolfepack`` or ``~/.claude``: every state machine
  call passes an explicit temp ``local_dir`` (or the sandboxed
  ``WOLFEPACK_LOCAL_DIR`` env), and ``install_test_sandbox()`` runs first.
- NEVER spawns plugin processes or restarts a real server: restart executors,
  git runners, probe runners, worker teardowns and drain entry are injected
  fakes.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import pulse as _pulse  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
import update_tx as ut  # noqa: E402


def _load_update_script():
    """Load ``scripts/update.py`` (a script, not a package) for run_preflight."""
    spec = importlib.util.spec_from_file_location(
        "wp_update_script_under_test", REPO_ROOT / "scripts" / "update.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclasses resolve their module via sys.modules — register before exec.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


update_script = _load_update_script()

NOW = datetime.datetime(2026, 12, 28, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, 0, tzinfo=datetime.timezone.utc)


def _gate_payload(tx_id: str, conditions: list[dict] | None = None) -> dict:
    return {
        "schema": "update-gate.v1",
        "txId": tx_id,
        "status": "GATE_BLOCKED" if conditions else "STAGED",
        "target": {"version": "2.4.0", "coreSha": "bbb2222"},
        "headline": "Update to 2.4.0 is paused until the open conditions are resolved",
        "conditions": conditions or [],
    }


def _graduation_condition(tx_id: str, plugin_id: str = "local.demo", cond_id: str = "cond_1") -> dict:
    return {
        "id": cond_id,
        "pluginId": plugin_id,
        "state": "open",
        "class": "GRADUATION_PENDING",
        "mode": "graduate",
        "reason": "Core now exports the capability this plugin absorbed",
        "canAgentResolve": False,
        "actions": [
            {"label": "Graduate State to Core",
             "api": f"/api/updates/tx/{tx_id}/graduate/{plugin_id}", "tier": 3},
            {"label": "Keep Custom Slots Only (Partial)",
             "api": f"/api/updates/tx/{tx_id}/graduate/{plugin_id}?partial=1", "tier": 3},
            {"label": "Quarantine & Proceed",
             "api": f"/api/updates/tx/{tx_id}/quarantine/{plugin_id}", "tier": 3},
            {"label": "Stay Pinned on Current Version",
             "api": f"/api/updates/tx/{tx_id}/cancel", "tier": 2},
        ],
    }


class _TxTestCase(unittest.TestCase):
    """Base: a fresh temp ``local_dir`` per test (never the live ~/.wolfepack)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-3qi-6-tests-")
        self.root = pathlib.Path(self.tmp.name)
        self.local = self.root / "local"
        self.local.mkdir(parents=True, exist_ok=True)
        _restart_drain.reset_drain_state()
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self) -> None:
        for host in ut.registered_plugin_hosts():
            ut.unregister_plugin_host(host)
        _restart_drain.reset_drain_state()
        super().tearDown()

    def make_tx(self, *, now: datetime.datetime = NOW, **kwargs) -> dict:
        kwargs.setdefault("channel", "stable")
        kwargs.setdefault("target_ref", "v2.4.0")
        kwargs.setdefault("prev_core_sha", "aaa1111")
        kwargs.setdefault("target_core_sha", "bbb2222")
        kwargs.setdefault("target_version", "2.4.0")
        return ut.create_tx(local_dir=self.local, now=now, **kwargs)

    def walk_to(self, tx: dict, target: str, *, now: datetime.datetime = NOW,
                fields: dict | None = None) -> dict:
        """Advance a fresh tx along the legal path to ``target``."""
        path = [ut.STAGE_PREFLIGHT, ut.STAGE_STAGED, ut.STAGE_DRAINING,
                ut.STAGE_SWAPPING, ut.STAGE_VERIFYING, ut.STAGE_COMMITTED, ut.STAGE_IDLE]
        for stage in path:
            use_fields = fields if stage == target else None
            tx = ut.transition_tx(tx, stage, local_dir=self.local, now=now, fields=use_fields)
            if stage == target:
                return tx
        raise AssertionError(f"unreachable target stage {target!r}")

    def make_gated_tx(self, conditions: list[dict] | None = None, *,
                      now: datetime.datetime = NOW, **tx_kwargs) -> dict:
        tx = self.make_tx(now=now, **tx_kwargs)
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=now)
        tx_id = tx["txId"]
        conds = conditions if conditions is not None else [_graduation_condition(tx_id)]
        return ut.transition_tx(
            tx, ut.STAGE_GATE_BLOCKED, local_dir=self.local, now=now,
            fields={"gate": _gate_payload(tx_id, conds)},
        )


# --- 1. Atomic writes & file-lock retry ---------------------------------------


class TestAtomicWrites(_TxTestCase):
    def test_write_uses_os_replace_and_leaves_no_tmp(self) -> None:
        real_replace = ut.os.replace
        seen: list[tuple[str, str]] = []

        def spy_replace(src, dst):
            seen.append((str(src), str(dst)))
            return real_replace(src, dst)

        with mock.patch.object(ut.os, "replace", side_effect=spy_replace):
            self.make_tx()
        self.assertEqual(len(seen), 1, seen)
        src, dst = seen[0]
        self.assertEqual(dst, str(ut.tx_path(local_dir=self.local)))
        self.assertIn(".tmp-", src)  # write-temp then replace (atomic on NTFS)
        leftovers = [p for p in self.local.iterdir() if ".tmp-" in p.name]
        self.assertEqual(leftovers, [])
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_IDLE)

    def test_corrupt_record_fails_closed(self) -> None:
        (self.local / "update-tx.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ut.UpdateTxError):
            ut.read_tx(local_dir=self.local)
        report = ut.reconcile_on_startup(local_dir=self.local, now=NOW)
        self.assertEqual(report["reason"], "tx_unreadable")

    def test_active_generation_roundtrip(self) -> None:
        self.assertIsNone(ut.read_active_generation(local_dir=self.local))
        ut.write_active_generation(
            {"generation": "G_0001", "coreSha": "aaa1111"},
            local_dir=self.local, now=NOW,
        )
        ag = ut.read_active_generation(local_dir=self.local)
        self.assertEqual(ag["generation"], "G_0001")
        self.assertEqual(ag["coreSha"], "aaa1111")

    def test_permission_error_retry_then_success(self) -> None:
        real_replace = ut.os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "locked by indexer")
            return real_replace(src, dst)

        clock_state = {"now": 0.0}
        with mock.patch.object(ut.os, "replace", side_effect=flaky_replace):
            info = ut._atomic_write_json_with_retry(
                ut.tx_path(local_dir=self.local),
                {"schema": ut.TX_SCHEMA, "txId": "t1", "channel": "stable",
                 "targetRef": "v1", "prevCoreSha": "x", "stage": ut.STAGE_IDLE},
                budget_s=10.0,
                clock=lambda: clock_state["now"],
                sleep_fn=lambda s: clock_state.update(now=clock_state["now"] + s),
            )
        self.assertEqual(calls["n"], 3)
        self.assertEqual(info["attempts"], 3)
        self.assertGreaterEqual(info["locked_seconds"], 0.0)
        self.assertIsNotNone(ut.read_tx(local_dir=self.local))

    def test_permission_error_exhausts_budget(self) -> None:
        def always_locked(src, dst):  # noqa: ARG001
            raise PermissionError(13, "locked")

        clock_state = {"now": 0.0}
        with mock.patch.object(ut.os, "replace", side_effect=always_locked):
            with self.assertRaises(ut.UpdateTxError):
                ut._atomic_write_json_with_retry(
                    ut.tx_path(local_dir=self.local),
                    {"schema": ut.TX_SCHEMA},
                    budget_s=2.0,
                    clock=lambda: clock_state["now"],
                    sleep_fn=lambda s: clock_state.update(now=clock_state["now"] + s),
                )
        self.assertGreaterEqual(clock_state["now"], 2.0)

    def test_rollback_restore_retries_under_lock(self) -> None:
        snap = ut.snapshot_generation(local_dir=self.local, core_sha="aaa1111", now=NOW)
        gen = snap["generation"]
        real_replace = ut.os.replace
        calls = {"n": 0}

        def locked_twice(src, dst):
            calls["n"] += 1
            if calls["n"] <= 1:
                raise PermissionError(13, "locked")
            return real_replace(src, dst)

        clock_state = {"now": 0.0}
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_SWAPPING, now=NOW)
        tx = ut.write_tx({**tx, "snapshotGen": gen}, local_dir=self.local)
        with mock.patch.object(ut.os, "replace", side_effect=locked_twice):
            restore = ut.restore_generation_snapshot(
                tx, local_dir=self.local, now=NOW,
                budget_s=5.0,
                clock=lambda: clock_state["now"],
                sleep_fn=lambda s: clock_state.update(now=clock_state["now"] + s),
            )
        self.assertTrue(restore["restored"], restore)
        self.assertGreaterEqual(calls["n"], 2)


# --- 2. Stage machine ----------------------------------------------------------


class TestStateMachine(_TxTestCase):
    def test_happy_path_walks_the_spec_graph(self) -> None:
        tx = self.make_tx()
        self.assertEqual(tx["stage"], ut.STAGE_IDLE)
        self.assertEqual(tx["txId"], "tx_20261228_01")
        self.assertIsNotNone(tx["expiresAt"])
        for stage in (ut.STAGE_PREFLIGHT, ut.STAGE_STAGED, ut.STAGE_DRAINING,
                      ut.STAGE_SWAPPING, ut.STAGE_VERIFYING, ut.STAGE_COMMITTED,
                      ut.STAGE_IDLE):
            tx = ut.transition_tx(tx, stage, local_dir=self.local, now=NOW)
            self.assertEqual(tx["stage"], stage)
        self.assertGreaterEqual(len(tx["history"]), 7)

    def test_illegal_transitions_raise_valueerror_subclass(self) -> None:
        self.assertTrue(issubclass(ut.InvalidTransitionError, ValueError))
        tx = self.make_tx()
        for bad in (ut.STAGE_STAGED, ut.STAGE_COMMITTED, ut.STAGE_ROLLED_BACK,
                    ut.STAGE_VERIFYING, "NOPE"):
            with self.assertRaises(ut.InvalidTransitionError, msg=f"{ut.STAGE_IDLE}->{bad}"):
                ut.transition_tx(tx, bad, local_dir=self.local, now=NOW)
        tx2 = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        with self.assertRaises(ut.InvalidTransitionError):
            ut.transition_tx(tx2, ut.STAGE_COMMITTED, local_dir=self.local, now=NOW)

    def test_gate_blocked_edges(self) -> None:
        tx = self.make_gated_tx()
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        with self.assertRaises(ut.InvalidTransitionError):
            ut.transition_tx(tx, ut.STAGE_SWAPPING, local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_STAGED, local_dir=self.local, now=NOW)
        with self.assertRaises(ut.InvalidTransitionError):
            ut.transition_tx(tx, ut.STAGE_GATE_BLOCKED, local_dir=self.local, now=NOW)

    def test_create_conflicts_over_in_flight_tx(self) -> None:
        self.make_tx()
        tx = ut.read_tx(local_dir=self.local)
        ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        with self.assertRaises(ut.TransactionConflictError):
            self.make_tx(channel="beta", target_ref="v3.0.0")
        # Settled tx allows a fresh one (sequence increments).
        ut.write_tx({**tx, "stage": ut.STAGE_IDLE}, local_dir=self.local)
        second = self.make_tx(channel="beta", target_ref="v3.0.0")
        self.assertEqual(second["txId"], "tx_20261228_02")

    def test_invalid_channel_and_fields_rejected(self) -> None:
        with self.assertRaises(ut.UpdateTxError):
            self.make_tx(channel="nightly")
        tx = self.make_tx()
        with self.assertRaises(ut.UpdateTxError):
            ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW,
                             fields={"stage": ut.STAGE_STAGED})
        with self.assertRaises(ut.UpdateTxError):
            ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW,
                             fields={"txId": "hijack"})

    def test_mark_rolled_back_is_recovery_only(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_VERIFYING, now=NOW)
        rolled = ut.mark_rolled_back(tx, reason="crash", local_dir=self.local, now=NOW)
        self.assertEqual(rolled["stage"], ut.STAGE_ROLLED_BACK)
        self.assertEqual(rolled["rollbackReason"], "crash")
        with self.assertRaises(ut.InvalidTransitionError):
            ut.mark_rolled_back(rolled, reason="again", local_dir=self.local, now=NOW)


# --- 3. G_n snapshots & startup reconciler -------------------------------------


class TestSnapshotAndReconcile(_TxTestCase):
    def test_snapshot_names_the_preserved_generation(self) -> None:
        ut.write_active_generation({"generation": "G_0001", "coreSha": "aaa"},
                                   local_dir=self.local, now=NOW)
        snap = ut.snapshot_generation(
            local_dir=self.local, core_sha="aaa",
            plugin_manifests={"local.demo": {"id": "local.demo"}}, now=NOW,
        )
        self.assertEqual(snap["generation"], "G_0001")
        self.assertEqual(snap["activeGeneration"]["generation"], "G_0001")
        read_back = ut.read_generation_snapshot("G_0001", local_dir=self.local)
        self.assertIsNotNone(read_back)
        self.assertEqual(read_back["pluginManifests"]["local.demo"]["id"], "local.demo")
        self.assertEqual(ut.next_generation_id(local_dir=self.local), "G_0002")

    def test_reconcile_interrupted_swapping_restores_and_rolls_back(self) -> None:
        ut.write_active_generation({"generation": "G_0001", "coreSha": "aaa"},
                                   local_dir=self.local, now=NOW)
        snap = ut.snapshot_generation(local_dir=self.local, core_sha="aaa1111", now=NOW)
        # The mid-flight swap flips the live pointer to the new generation.
        ut.write_active_generation({"generation": "G_0002", "coreSha": "bbb"},
                                   local_dir=self.local, now=NOW)
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_SWAPPING, now=NOW)
        tx = ut.write_tx({**tx, "snapshotGen": snap["generation"]}, local_dir=self.local)
        report = ut.reconcile_on_startup(local_dir=self.local, now=NOW)
        self.assertTrue(report["reconciled"], report)
        self.assertEqual(report["action"], "rolled_back")
        self.assertEqual(report["fromStage"], ut.STAGE_SWAPPING)
        self.assertTrue(report["interrupted"])
        self.assertTrue(report["restore"]["restored"], report["restore"])
        ag = ut.read_active_generation(local_dir=self.local)
        self.assertEqual(ag["generation"], "G_0001")  # pointer flipped back
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["stage"], ut.STAGE_ROLLED_BACK)
        self.assertEqual(final["rollbackReason"], "interrupted_swap")
        self.assertIn("rolled back", report["rollbackCard"]["summary"].lower())

    def test_reconcile_fresh_verifying_is_watchdog_armed(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_VERIFYING, now=NOW,
                          fields={"verifyingAt": ut._iso(NOW)})
        report = ut.reconcile_on_startup(local_dir=self.local, now=_utc(2026, 12, 28, 12, 2))
        self.assertFalse(report["reconciled"])
        self.assertEqual(report["reason"], "verify_watchdog_armed")
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_VERIFYING)

    def test_reconcile_stale_verifying_rolls_back(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_VERIFYING, now=NOW,
                          fields={"verifyingAt": ut._iso(NOW)})
        # 10 minutes later with no commit: mid-verify crash -> fail closed.
        report = ut.reconcile_on_startup(local_dir=self.local,
                                         now=_utc(2026, 12, 28, 12, 10))
        self.assertTrue(report["reconciled"], report)
        self.assertEqual(report["fromStage"], ut.STAGE_VERIFYING)
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_ROLLED_BACK)

    def test_reconcile_verifying_without_timestamp_fails_closed(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_VERIFYING, now=NOW)
        stripped = {k: v for k, v in tx.items() if k not in ("verifyingAt", "updatedAt")}
        ut.write_tx(stripped, local_dir=self.local)
        report = ut.reconcile_on_startup(local_dir=self.local, now=NOW)
        self.assertTrue(report["reconciled"], report)
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_ROLLED_BACK)

    def test_reconcile_expired_tx_rolls_back(self) -> None:
        tx = self.make_tx(ttl_hours=1.0, now=NOW)  # expires 13:00
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        early = ut.reconcile_on_startup(local_dir=self.local, now=_utc(2026, 12, 28, 12, 30))
        self.assertFalse(early["reconciled"])
        self.assertEqual(early["reason"], "healthy")
        late = ut.reconcile_on_startup(local_dir=self.local, now=_utc(2026, 12, 28, 14, 0))
        self.assertTrue(late["reconciled"], late)
        self.assertTrue(late["expired"])
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_ROLLED_BACK)

    def test_reconcile_settled_and_absent_are_noops(self) -> None:
        self.assertEqual(ut.reconcile_on_startup(local_dir=self.local, now=NOW)["reason"], "no_tx")
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_COMMITTED, now=NOW)
        report = ut.reconcile_on_startup(local_dir=self.local, now=NOW)
        self.assertFalse(report["reconciled"])
        self.assertEqual(report["reason"], "settled:COMMITTED")
        # STAGED (settled-ish window stage) is healthy, not interrupted.
        tx2 = self.make_tx(channel="beta", target_ref="v3")
        tx2 = ut.transition_tx(tx2, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        tx2 = ut.transition_tx(tx2, ut.STAGE_STAGED, local_dir=self.local, now=NOW)
        healthy = ut.reconcile_on_startup(local_dir=self.local, now=NOW)
        self.assertFalse(healthy["reconciled"])
        self.assertEqual(healthy["reason"], "healthy")


# --- 4. HTTP facade: auth walls & gate actions ----------------------------------


class _FakeHandler:
    """Minimal stand-in for ``WolfeDenHandler`` (tests/test_onboarding_routes.py
    pattern): records the JSON response instead of writing to a socket."""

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

    def _read_json_body(self, max_bytes=None):  # noqa: ARG002
        if self.raw_body_error is not None:
            raise self.raw_body_error
        return self.body

    def _require_human_caller(self, *, agent_code="human_approval_required",
                              agent_msg="", drain_body=False):
        if drain_body:
            self._drain_unread_body()
        if self.caller is None or self.caller.get("kind") == "unauthenticated":
            self._json(401, {"ok": False, "error": "Human auth required",
                             "code": "human_auth_required"})
            return None
        if self.caller.get("kind") != "human":
            self._json(403, {"ok": False, "error": agent_msg, "code": agent_code})
            return None
        return self.caller


HUMAN = {"kind": "human", "handle": "manager"}
AGENT = {"kind": "agent", "handle": "pup-rowan"}


class TestFacadeAuthWalls(_TxTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {ut.LOCAL_DIR_ENV_VAR: str(self.local)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.srv = types.SimpleNamespace(DEMO_MODE=False)

    def _get_status(self, caller, body=None):
        handler = _FakeHandler(caller=caller, body=body)
        handled = ut.handle_update_tx_request(
            handler, "GET", "/api/updates/tx/status",
            ["api", "updates", "tx", "status"], None, srv=self.srv,
        )
        self.assertTrue(handled)
        return handler

    def _post(self, caller, action, target=None, body=None, segs_extra=None):
        segs = ["api", "updates", "tx"]
        path = "/api/updates/tx"
        tx_id = (ut.read_tx(local_dir=self.local) or {}).get("txId") or "tx_missing"
        segs.append(tx_id if segs_extra is None else segs_extra[0])
        path += f"/{segs[-1]}"
        segs.append(action)
        path += f"/{action}"
        if target:
            segs.append(target)
            path += f"/{target}"
        handler = _FakeHandler(caller=caller, body=body if body is not None else {"confirm": True})
        handled = ut.handle_update_tx_request(handler, "POST", path, segs, None, srv=self.srv)
        self.assertTrue(handled)
        return handler

    def test_unrelated_paths_are_not_handled(self) -> None:
        handler = _FakeHandler(caller=HUMAN)
        self.assertFalse(ut.handle_update_tx_request(
            handler, "GET", "/api/updates", ["api", "updates"], None, srv=self.srv))
        self.assertFalse(ut.handle_update_tx_request(
            handler, "GET", "/api/updates/tx", ["api", "updates", "tx"], None, srv=self.srv))
        self.assertIsNone(handler.status)

    def test_status_requires_human(self) -> None:
        h_unauth = self._get_status(None)
        self.assertEqual(h_unauth.status, 401)
        self.assertEqual(h_unauth.response["code"], "human_auth_required")
        h_agent = self._get_status(AGENT)
        self.assertEqual(h_agent.status, 403)
        self.assertEqual(h_agent.response["code"], "human_approval_required")

    def test_status_human_200_with_tx_and_card(self) -> None:
        self.make_gated_tx()
        handler = self._get_status(HUMAN)
        self.assertEqual(handler.status, 200, handler.response)
        body = handler.response
        self.assertTrue(body["ok"])
        self.assertEqual(body["stage"], ut.STAGE_GATE_BLOCKED)
        self.assertIsNotNone(body["gateCard"])

    def test_status_demo_mode_canned(self) -> None:
        demo = types.SimpleNamespace(DEMO_MODE=True)
        handler = _FakeHandler(caller=HUMAN)
        ut.handle_update_tx_request(handler, "GET", "/api/updates/tx/status",
                                    ["api", "updates", "tx", "status"], None, srv=demo)
        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.response["demo"])

    def test_corrupt_tx_status_409(self) -> None:
        (self.local / "update-tx.json").write_text("{oops", encoding="utf-8")
        handler = self._get_status(HUMAN)
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.response["code"], "tx_invalid")

    def test_actions_require_human(self) -> None:
        self.make_gated_tx()
        for caller, code in ((None, "human_auth_required"), (AGENT, "human_approval_required")):
            handler = _FakeHandler(caller=caller, body={"confirm": True})
            ut.handle_update_tx_request(
                handler, "POST", "/api/updates/tx/tx_20261228_01/cancel",
                ["api", "updates", "tx", "tx_20261228_01", "cancel"], None, srv=self.srv,
            )
            self.assertEqual(handler.status, 403 if caller else 401)
            self.assertEqual(handler.response["code"], code)
            self.assertTrue(handler.drained)  # body drained even on refusal

    def test_demo_mode_actions_readonly(self) -> None:
        self.make_gated_tx()
        demo = types.SimpleNamespace(DEMO_MODE=True)
        handler = _FakeHandler(caller=HUMAN, body={"confirm": True})
        ut.handle_update_tx_request(
            handler, "POST", "/api/updates/tx/tx_20261228_01/cancel",
            ["api", "updates", "tx", "tx_20261228_01", "cancel"], None, srv=demo,
        )
        self.assertEqual(handler.status, 403)
        self.assertEqual(handler.response["code"], "demo_mode")

    def test_confirm_flag_required(self) -> None:
        self.make_gated_tx()
        for bad_body in ({}, {"confirm": False}, {"confirm": "yes"}, None):
            handler = _FakeHandler(caller=HUMAN, body=bad_body)
            ut.handle_update_tx_request(
                handler, "POST", "/api/updates/tx/tx_20261228_01/cancel",
                ["api", "updates", "tx", "tx_20261228_01", "cancel"], None, srv=self.srv,
            )
            self.assertEqual(handler.status, 400, bad_body)
            self.assertEqual(handler.response["code"], "confirm_required")

    def test_invalid_body_400(self) -> None:
        handler = _FakeHandler(caller=HUMAN, raw_body_error=ValueError("bad json"))
        ut.handle_update_tx_request(
            handler, "POST", "/api/updates/tx/tx_20261228_01/cancel",
            ["api", "updates", "tx", "tx_20261228_01", "cancel"], None, srv=self.srv,
        )
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.response["code"], "invalid_body")

    def test_unknown_tx_404_and_unknown_action_404(self) -> None:
        handler = self._post(HUMAN, "cancel", segs_extra=("tx_nope",))
        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.response["code"], "tx_not_found")
        self.make_gated_tx()
        handler = self._post(HUMAN, "self-destruct")
        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.response["code"], "unknown_update_tx_action")


class TestFacadeGateActions(_TxTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {ut.LOCAL_DIR_ENV_VAR: str(self.local)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.srv = types.SimpleNamespace(DEMO_MODE=False)

    def _post(self, action: str, target: str | None = None, body=None):
        tx = ut.read_tx(local_dir=self.local)
        tx_id = (tx or {}).get("txId") or "tx_missing"
        segs = ["api", "updates", "tx", tx_id, action] + ([target] if target else [])
        path = "/".join([""] + segs)
        handler = _FakeHandler(
            caller=HUMAN, body=body if body is not None else {"confirm": True},
        )
        handled = ut.handle_update_tx_request(handler, "POST", path, segs, None, srv=self.srv)
        self.assertTrue(handled)
        return handler

    def test_cancel_only_from_gate_blocked(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_STAGED, now=NOW)
        handler = self._post("cancel")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.response["code"], "tx_conflict")
        (self.local / "update-tx.json").unlink()
        gated = self.make_gated_tx(channel="beta", target_ref="v3")
        handler = self._post("cancel")
        self.assertEqual(handler.status, 200, handler.response)
        self.assertTrue(handler.response["transitioned"])
        self.assertEqual(handler.response["tx"]["stage"], ut.STAGE_IDLE)
        self.assertEqual(gated["channel"], "beta")

    def test_quarantine_resolves_conditions_and_repreflights(self) -> None:
        tx_id = "tx_20261228_01"
        conds = [
            _graduation_condition(tx_id, plugin_id="local.demo", cond_id="cond_1"),
            {**_graduation_condition(tx_id, plugin_id="local.other", cond_id="cond_2"),
             "quarantine_ok": True},
        ]
        self.make_gated_tx(conds)
        handler = self._post("quarantine", "local.demo")
        self.assertEqual(handler.status, 200, handler.response)
        body = handler.response
        self.assertFalse(body["transitioned"])  # local.other still open
        self.assertEqual(body["openConditionsRemaining"], 1)
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["quarantinedPlugins"], ["local.demo"])
        cond1 = next(c for c in final["gate"]["conditions"] if c["id"] == "cond_1")
        self.assertEqual(cond1["state"], "resolved")
        self.assertEqual(cond1["resolution"], "quarantine")
        handler = self._post("quarantine", "local.other")
        self.assertTrue(handler.response["transitioned"])
        self.assertEqual(handler.response["tx"]["stage"], ut.STAGE_PREFLIGHT)

    def test_quarantine_validates_plugin_id_and_open_conditions(self) -> None:
        self.make_gated_tx()
        handler = self._post("quarantine", "Not A Plugin")
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.response["code"], "invalid_plugin_id")
        handler = self._post("quarantine", "local.nobody")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.response["code"], "no_open_conditions")

    def test_graduate_full_and_partial_absorb(self) -> None:
        tx_id = "tx_20261228_01"
        self.make_gated_tx([_graduation_condition(tx_id, plugin_id="local.a")])
        handler = self._post("graduate", "local.a", body={"confirm": True})
        self.assertEqual(handler.status, 200, handler.response)
        final = ut.read_tx(local_dir=self.local)
        cond = final["gate"]["conditions"][0]
        self.assertEqual(cond["resolution"], "graduate_full")
        self.assertEqual(cond["graduation"]["mode"], "full")
        self.assertFalse(cond["graduation"]["partial"])
        self.assertTrue(handler.response["transitioned"])

        # Fresh gated tx for the partialAbsorb decision.
        (self.local / "update-tx.json").unlink()
        tx = ut.create_tx(channel="stable", target_ref="v2.4.1", prev_core_sha="c",
                          local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        conds = [_graduation_condition(tx["txId"], plugin_id="local.b")]
        tx = ut.transition_tx(tx, ut.STAGE_GATE_BLOCKED, local_dir=self.local, now=NOW,
                              fields={"gate": _gate_payload(tx["txId"], conds)})
        handler = self._post("graduate", "local.b", body={"confirm": True, "partial": "1"})
        self.assertEqual(handler.status, 200, handler.response)
        final = ut.read_tx(local_dir=self.local)
        cond = final["gate"]["conditions"][0]
        self.assertEqual(cond["resolution"], "graduate_partial")
        self.assertEqual(cond["graduation"]["mode"], "partialAbsorb")
        self.assertTrue(cond["graduation"]["partial"])

    def test_graduate_requires_graduation_condition(self) -> None:
        tx_id = "tx_20261228_01"
        self.make_gated_tx([_graduation_condition(tx_id, plugin_id="local.demo")])
        handler = self._post("graduate", "local.nograd")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.response["code"], "no_graduation_condition")

    def test_migrate_auto_migratable_only(self) -> None:
        tx_id = "tx_20261228_01"
        auto = {**_graduation_condition(tx_id, plugin_id="local.auto", cond_id="cond_1"),
                "class": "AUTO_MIGRATABLE", "mode": "auto_migrate"}
        self.make_gated_tx([auto])
        handler = self._post("migrate", "cond_1")
        self.assertEqual(handler.status, 200, handler.response)
        final = ut.read_tx(local_dir=self.local)
        cond = final["gate"]["conditions"][0]
        self.assertEqual(cond["state"], "migration_requested")
        self.assertEqual(cond["migrationRequestedBy"], "manager")
        self.assertTrue(handler.response["transitioned"])  # last condition -> PREFLIGHT

        (self.local / "update-tx.json").unlink()
        tx = ut.create_tx(channel="beta", target_ref="v3", prev_core_sha="c",
                          local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        gated = {**_graduation_condition(tx["txId"], plugin_id="local.demo"),
                 "class": "GRADUATION_PENDING"}
        tx = ut.transition_tx(tx, ut.STAGE_GATE_BLOCKED, local_dir=self.local, now=NOW,
                              fields={"gate": _gate_payload(tx["txId"], [gated])})
        handler = self._post("migrate", "cond_1")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.response["code"], "condition_not_migratable")
        handler = self._post("migrate", "cond_9")
        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.response["code"], "condition_not_found")

    def test_bind_slot_persists_and_resolves(self) -> None:
        tx_id = "tx_20261228_01"
        cond = _graduation_condition(tx_id, plugin_id="local.demo", cond_id="cond_1")
        cond["actions"].append({
            "label": "Bind header.status to local.demo",
            "api": f"/api/updates/tx/{tx_id}/bind-slot?slot=header.status&owner=local.demo",
            "tier": 3,
        })
        self.make_gated_tx([cond])
        handler = self._post("bind-slot", body={"confirm": True, "slot": "header.status",
                                                "owner": "local.demo"})
        self.assertEqual(handler.status, 200, handler.response)
        store = pc.SlotBindingsStore(ut.slot_bindings_path(local_dir=self.local))
        bindings = store.load()["bindings"]
        self.assertEqual(bindings["header.status"]["owner"], "local.demo")
        self.assertEqual(bindings["header.status"]["boundBy"], "human")
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["gate"]["conditions"][0]["state"], "resolved")
        self.assertEqual(final["gate"]["conditions"][0]["resolution"], "slot_bound")
        self.assertTrue(handler.response["transitioned"])

    def test_bind_slot_validates_slot_and_owner(self) -> None:
        self.make_gated_tx()
        handler = self._post("bind-slot", body={"confirm": True, "slot": "Bad Slot!",
                                                "owner": "local.demo"})
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.response["code"], "invalid_bind_slot")
        handler = self._post("bind-slot", body={"confirm": True, "slot": "header.status",
                                                "owner": "not a plugin"})
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.response["code"], "invalid_bind_slot")

    def test_actions_reject_wrong_stage(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_STAGED, now=NOW)
        handler = self._post("quarantine", "local.demo")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.response["code"], "tx_conflict")


# --- 5. Action card -------------------------------------------------------------


class TestGateActionCard(_TxTestCase):
    def test_card_splits_query_into_body_and_keeps_confirm(self) -> None:
        tx_id = "tx_20261228_01"
        gated = self.make_gated_tx([_graduation_condition(tx_id)])
        card = ut.build_gate_action_card(gated)
        self.assertIsNotNone(card)
        self.assertEqual(len(card["options"]), 4)
        by_label = {o["label"]: o for o in card["options"]}
        q = by_label["Quarantine & Proceed"]
        self.assertEqual(q["api_action"], {
            "method": "POST",
            "path": f"/api/updates/tx/{tx_id}/quarantine/local.demo",
            "body": {"confirm": True},
        })
        p = by_label["Keep Custom Slots Only (Partial)"]
        self.assertEqual(p["api_action"]["body"], {"confirm": True, "partial": True})
        self.assertNotIn("?", p["api_action"]["path"])
        self.assertEqual(q["style"], "primary")  # the 1-click proceed affordance

    def test_card_dedupes_and_always_keeps_escape_hatch(self) -> None:
        tx_id = "tx_20261228_01"
        cond = _graduation_condition(tx_id)
        dup = {**cond, "id": "cond_2"}
        gated = self.make_gated_tx([cond, dup])
        card = ut.build_gate_action_card(gated)
        self.assertEqual(len(card["options"]), 4)  # duplicates collapse
        labels = [o["label"] for o in card["options"]]
        self.assertIn("Stay Pinned on Current Version", labels)
        # Malformed gate: no usable actions -> the escape hatch still ships.
        broken = ut.transition_tx(
            gated, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW,
        )
        broken = ut.transition_tx(broken, ut.STAGE_GATE_BLOCKED, local_dir=self.local, now=NOW,
                                  fields={"gate": {"conditions": [
                                      {"id": "cond_x", "state": "open", "class": "BLOCKED",
                                       "pluginId": "local.demo", "reason": "r",
                                       "actions": []}]}})
        card2 = ut.build_gate_action_card(broken)
        self.assertIsNotNone(card2)
        self.assertTrue(any("Stay Pinned" in o["label"] for o in card2["options"]), card2)

    def test_fence_renders_and_task_ledger_extracts(self) -> None:
        tx_id = "tx_20261228_01"
        gated = self.make_gated_tx([_graduation_condition(tx_id)])
        card = ut.build_gate_action_card(gated)
        fence = ut.render_gate_card_fence(card)
        self.assertTrue(fence.startswith("```action-card"))
        extracted = _task_ledger.extract_cards_from_text(fence)
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0]["title"], card["title"])

    def test_rollback_card_is_plain_english(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_VERIFYING, now=NOW)
        rolled = ut.mark_rolled_back(tx, reason="interrupted_swap",
                                     restore={"restored": True, "generation": "G_0001"},
                                     local_dir=self.local, now=NOW)
        card = ut.build_rollback_action_card(rolled, {"restored": True, "generation": "G_0001"})
        self.assertIn("rolled back", card["summary"].lower())
        self.assertTrue(card["options"])


# --- 6. Pulse interlock ----------------------------------------------------------


class _StubHub:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def publish(self, name: str, payload: dict) -> None:
        self.events.append((name, payload))

    def names(self) -> list[str]:
        return [name for name, _ in self.events]


class _StubSrv:
    def __init__(self) -> None:
        self._RESTART_IN_PROGRESS = False
        self._SIDEBAR_SSE_HUB = _StubHub()
        self.SAFE_MODE = False
        self.cfg = {
            "pulse_enabled": True,
            "pulse_interval_min": 60,
            "pulse_wind_down_min": 5,
            "pulse_grace_sec": 180,
            "pulse_skip_if_clean": True,
        }

    def _read_wolfeden_config(self) -> dict:
        return dict(self.cfg)

    def _list_sessions(self, **kw):  # noqa: ARG002
        return []


class _FakeWorker:
    def __init__(self, pid: str, bundled: bool) -> None:
        self.spec = types.SimpleNamespace(bundled=bundled)
        self.pid = pid
        self.stop_calls = 0

    def stop(self, grace_s: float = 5.0) -> None:  # noqa: ARG002
        self.stop_calls += 1


class _FakeHost:
    def __init__(self, workers: list[_FakeWorker]) -> None:
        self._workers = {w.pid: w for w in workers}
        self.stop_all_calls = 0

    def health(self) -> dict:
        return {pid: types.SimpleNamespace(state="running") for pid in self._workers}

    def get_worker(self, pid: str):
        return self._workers.get(pid)

    def stop_all(self, grace_s: float = 5.0) -> None:  # noqa: ARG002
        self.stop_all_calls += 1


class TestPulseInterlock(_TxTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.srv = _StubSrv()
        self.fake_now = _utc(2026, 12, 28, 12, 0)
        self.fake_drift = 0
        self.fake_uptime = 0.0
        self.cards: list[dict] = []
        self.executor_calls: list[dict] = []
        self.teardown_calls: list[dict] = []
        self.drain_requests: list[dict] = []

        def fake_enter_drain(srv, *, reason="", requested_by="human"):  # noqa: ARG001
            self.drain_requests.append({"reason": reason, "requested_by": requested_by})
            with _restart_drain._DRAIN_LOCK:
                _restart_drain._DRAIN_STATE.update({
                    "draining": True, "started_at": "2026-12-28T13:00:00Z",
                    "mode": "passive", "reason": reason, "requested_by": requested_by,
                    "bridge_id": None, "den_lead_thread_id": None,
                    "affected_project_ids": [], "affected_projects": [],
                })
            return {"ok": True, "active_count": 0, "draining": True, "reason": reason}

        self._patches = [
            mock.patch.object(_restart_drain, "enter_graceful_drain", side_effect=fake_enter_drain),
            mock.patch.object(_pulse, "collect_auto_resume_threads", return_value=[]),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

        self.ctrl = _pulse.PulseController(
            self.srv,
            repo_dir=REPO_ROOT,
            boot_sha="f" * 40,
            now_fn=lambda: self.fake_now,
            drift_provider=lambda _boot: self.fake_drift,
            drift_cache_ttl_s=0.0,
            update_tx_local_dir=self.local,
            gate_card_sink=self.cards.append,
            boot_uptime_provider=lambda: self.fake_uptime,
            restart_executor=self._fake_executor,
            worker_teardown_fn=self._fake_teardown,
        )

    def _fake_executor(self, **kwargs):
        self.executor_calls.append(kwargs)
        return {"ok": True, "pid": 4242}

    def _fake_teardown(self, **kwargs):
        self.teardown_calls.append(kwargs)
        return {"ok": True, "safeMode": bool(kwargs.get("safe_mode")), "stopped": [],
                "skipped": [], "errors": []}

    def _cfg(self) -> dict:
        return self.ctrl._read_pulse_config()

    def _interlock(self, window_iso: str = "2026-12-28T13:00:00Z"):
        return self.ctrl._update_tx_window_interlock(
            dt=self.fake_now, cfg=self._cfg(), drift=self.fake_drift,
            head_sha=None, window_iso=window_iso,
        )

    def test_no_tx_means_normal_pulse(self) -> None:
        self.assertIsNone(self._interlock())

    def test_gate_blocked_skips_and_surfaces_card(self) -> None:
        self.make_gated_tx()
        out = self._interlock()
        self.assertIsNotNone(out)
        self.assertEqual(out["action"], "skipped_update_gate")
        self.assertEqual(out["update_tx"]["stage"], ut.STAGE_GATE_BLOCKED)
        self.assertIsNotNone(out["update_tx"]["gateCard"])
        self.assertEqual(len(self.cards), 1)
        self.assertIn("update_gate_card", self.srv._SIDEBAR_SSE_HUB.names())
        # No drain was entered and the tx stayed GATE_BLOCKED.
        self.assertEqual(self.drain_requests, [])
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_GATE_BLOCKED)

    def test_preflight_also_skips_window(self) -> None:
        tx = self.make_tx()
        ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        out = self._interlock()
        self.assertEqual(out["action"], "skipped_update_gate")
        self.assertEqual(out["update_tx"]["stage"], ut.STAGE_PREFLIGHT)

    def test_swapping_in_flight_skips_window(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_SWAPPING, now=NOW)
        out = self._interlock()
        self.assertEqual(out["action"], "skipped_update_in_progress")
        self.assertEqual(self.drain_requests, [])

    def test_unreadable_tx_fails_closed(self) -> None:
        (self.local / "update-tx.json").write_text("{oops", encoding="utf-8")
        out = self._interlock()
        self.assertFalse(out["ok"])
        self.assertEqual(out["action"], "update_tx_error")
        self.assertEqual(self.drain_requests, [])

    def test_staged_takes_over_clean_window(self) -> None:
        tx = self.make_tx()
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_STAGED, local_dir=self.local, now=NOW)
        out = self._interlock()
        self.assertEqual(out["action"], "entered_lock_drain")
        self.assertEqual(out["update_tx"]["stage"], ut.STAGE_DRAINING)
        self.assertEqual(len(self.drain_requests), 1)
        self.assertIn("update-transaction drain", self.drain_requests[0]["reason"])
        self.assertEqual(self.drain_requests[0]["requested_by"], "pulse_update_tx")
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_DRAINING)
        self.assertTrue(self.ctrl._update_tx_swap_pending)

    def test_full_tick_wiring_gate_blocked_and_staged(self) -> None:
        # tick() itself must run the interlock at a clock boundary even when
        # git is clean (skip_if_clean) — the tx owns the window.
        self.make_gated_tx()
        self.fake_now = _utc(2026, 12, 28, 13, 5)
        res = self.ctrl.tick(now=self.fake_now, allow_when_env_disabled=True)
        self.assertEqual(res["action"], "skipped_update_gate")
        self.assertEqual(self.drain_requests, [])

        # Fresh local dir state: STAGED tx, clean git -> drain entered.
        for p in sorted(self.local.iterdir()):
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
        tx = self.make_tx()
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_STAGED, local_dir=self.local, now=NOW)
        self.fake_now = _utc(2026, 12, 28, 14, 5)
        res = self.ctrl.tick(now=self.fake_now, allow_when_env_disabled=True)
        self.assertEqual(res["action"], "entered_lock_drain")
        self.assertEqual(len(self.drain_requests), 1)

    def test_checkpoint_swap_prepares_teardown_and_verifying(self) -> None:
        tx = self.make_tx()
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_STAGED, local_dir=self.local, now=NOW,
                              fields={"snapshotGen": "G_0009"})
        self.ctrl._update_tx_swap_pending = True
        self.ctrl._update_tx_id = tx["txId"]
        ut.transition_tx(tx, ut.STAGE_DRAINING, local_dir=self.local, now=NOW)

        res = self.ctrl._execute_checkpoint_restart(
            dt=self.fake_now, cfg=self._cfg(), drift=0, head_sha=None,
            snap={"active_runs": [], "active_count": 0}, grace_elapsed=False,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.executor_calls), 1)
        swap = self.executor_calls[0]["extra_resume_fields"]["update_tx"]
        self.assertFalse(swap["aborted"])
        self.assertEqual(swap["generation"], "G_0009")
        self.assertTrue(swap["teardown"]["ok"])
        self.assertEqual(self.teardown_calls[0], {"safe_mode": False})
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["stage"], ut.STAGE_VERIFYING)
        self.assertEqual(res["update_tx"]["stage"], ut.STAGE_VERIFYING)

    def test_swap_snapshot_fallback_when_missing(self) -> None:
        tx = self.make_tx()
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_STAGED, local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_DRAINING, local_dir=self.local, now=NOW)
        self.ctrl._update_tx_swap_pending = True
        self.ctrl._update_tx_id = tx["txId"]
        # No pre-made snapshot: the swap prep must fall back to freezing G_n itself.
        expected_gen = ut.next_generation_id(local_dir=self.local)
        record = self.ctrl._prepare_update_swap(dt=self.fake_now)
        self.assertFalse(record["aborted"])
        self.assertEqual(record["generation"], expected_gen)
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["stage"], ut.STAGE_SWAPPING)
        self.assertEqual(final["snapshotGen"], expected_gen)
        self.assertIsNotNone(ut.read_generation_snapshot(expected_gen, local_dir=self.local))

    def test_safe_mode_teardown_skips_non_bundled(self) -> None:
        bundled_w = _FakeWorker("pid-bundled", bundled=True)
        third_party = _FakeWorker("pid-third", bundled=False)
        host = _FakeHost([bundled_w, third_party])
        ut.register_plugin_host(host)
        result = ut.default_worker_teardown(safe_mode=True, sleep_fn=lambda s: None)
        self.assertTrue(result["ok"])
        self.assertEqual(result["stopped"], ["pid-bundled"])
        self.assertEqual(result["skipped"], ["pid-third"])
        self.assertEqual(bundled_w.stop_calls, 1)
        self.assertEqual(third_party.stop_calls, 0)
        self.assertEqual(host.stop_all_calls, 0)

        # Normal mode stops everything through stop_all.
        result2 = ut.default_worker_teardown(safe_mode=False, sleep_fn=lambda s: None)
        self.assertTrue(result2["ok"])
        self.assertEqual(result2["skipped"], [])
        self.assertEqual(host.stop_all_calls, 1)

    def test_swap_honors_srv_safe_mode(self) -> None:
        tx = self.make_tx(channel="beta", target_ref="v3")
        tx = ut.transition_tx(tx, ut.STAGE_PREFLIGHT, local_dir=self.local, now=NOW)
        tx = ut.transition_tx(tx, ut.STAGE_STAGED, local_dir=self.local, now=NOW,
                              fields={"snapshotGen": "G_0004"})
        tx = ut.transition_tx(tx, ut.STAGE_DRAINING, local_dir=self.local, now=NOW)
        self.srv.SAFE_MODE = True
        self.ctrl._update_tx_swap_pending = True
        self.ctrl._update_tx_id = tx["txId"]
        record = self.ctrl._prepare_update_swap(dt=self.fake_now)
        self.assertFalse(record["aborted"])
        self.assertTrue(record["safeMode"])
        self.assertEqual(self.teardown_calls[0], {"safe_mode": True})

    def test_boot_watchdog_commits_verifying_tx(self) -> None:
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_VERIFYING, now=NOW,
                          fields={"verifyingAt": ut._iso(NOW)})
        self.fake_uptime = 10.0
        self.ctrl.tick(now=self.fake_now, allow_when_env_disabled=True)
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_VERIFYING)
        self.fake_uptime = 35.0
        self.ctrl.tick(now=self.fake_now, allow_when_env_disabled=True)
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["stage"], ut.STAGE_IDLE)
        self.assertIn("update_tx_committed", self.srv._SIDEBAR_SSE_HUB.names())

    def test_failed_restart_rolls_back_interrupted_tx(self) -> None:
        ut.write_active_generation({"generation": "G_0001", "coreSha": "aaa"},
                                   local_dir=self.local, now=NOW)
        snap = ut.snapshot_generation(local_dir=self.local, core_sha="aaa1111", now=NOW)
        ut.write_active_generation({"generation": "G_0002", "coreSha": "bbb"},
                                   local_dir=self.local, now=NOW)
        tx = self.make_tx()
        tx = self.walk_to(tx, ut.STAGE_SWAPPING, now=NOW)
        tx = ut.write_tx({**tx, "snapshotGen": snap["generation"]}, local_dir=self.local)

        def failing_executor(**kwargs):
            self.executor_calls.append(kwargs)
            return {"ok": False, "error": "spawn refused"}

        self.ctrl._restart_executor = failing_executor
        self.ctrl._update_tx_swap_pending = True
        self.ctrl._update_tx_id = tx["txId"]
        # The tx is already SWAPPING on disk (walked above); _prepare_update_swap
        # passes SWAPPING through, so a failed executor hits the rollback hook.
        self.ctrl._in_lock_drain = True
        self.ctrl._drain_started_at = self.fake_now

        res = self.ctrl._execute_checkpoint_restart(
            dt=self.fake_now, cfg=self._cfg(), drift=0, head_sha=None,
            snap={"active_runs": [], "active_count": 0}, grace_elapsed=False,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["action"], "restart_failed")
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["stage"], ut.STAGE_ROLLED_BACK)
        self.assertTrue(final["rollbackReason"].startswith("failed_restart:"))
        ag = ut.read_active_generation(local_dir=self.local)
        self.assertEqual(ag["generation"], "G_0001")  # pointer restored
        self.assertTrue(self.cards, "rollback Action Card must surface")
        self.assertIn("update_tx_rolled_back", self.srv._SIDEBAR_SSE_HUB.names())

    def test_swap_prep_aborts_on_tx_change(self) -> None:
        self.ctrl._update_tx_swap_pending = True
        self.ctrl._update_tx_id = "tx_stale"
        other = self.make_tx(channel="beta", target_ref="v3")
        record = self.ctrl._prepare_update_swap(dt=self.fake_now)
        self.assertTrue(record["aborted"])
        self.assertEqual(record["reason"], "tx_changed")
        self.assertFalse(self.ctrl._update_tx_swap_pending)


# --- 7. Preflight runner (scripts/update.py) --------------------------------------


def _fake_git_runner(tags: str = "v2.3.0\nv2.4.0", head: str = "prev1234"):
    def runner(args, cwd=None, timeout=30):  # noqa: ARG001
        if args[:2] == ["rev-parse", "--short"]:
            return (0, head if args[2] == "HEAD" else "tgt5678", "")
        if args == ["tag", "-l"]:
            return (0, tags, "")
        if args[:2] == ["worktree", "add"]:
            return (0, "", "")
        if args[:2] == ["worktree", "remove"]:
            return (0, "", "")
        return (1, "", f"unexpected git args: {args}")
    return runner


class TestPreflightRunner(_TxTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.plugins = self.root / "plugins"
        self.plugins.mkdir()
        self.zone_c = self.root / "zone-c"
        self.zone_c.mkdir()
        (self.zone_c / "some-state.json").write_text('{"keep": true}', encoding="utf-8")
        (self.zone_c / "update-tx.json").write_text("{}", encoding="utf-8")
        self.sandbox = self.root / "sandbox"

    def _run(self, **kwargs):
        kwargs.setdefault("channel", "stable")
        kwargs.setdefault("target_ref", "v2.4.0")
        kwargs.setdefault("local_dir", self.local)
        kwargs.setdefault("plugins_dir", self.plugins)
        kwargs.setdefault("zone_c_dir", self.zone_c)
        kwargs.setdefault("sandbox_root", self.sandbox)
        kwargs.setdefault("git_runner", _fake_git_runner())
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("keep_sandbox", True)
        self.sandbox.mkdir(parents=True, exist_ok=True)
        return update_script.run_preflight(**kwargs)

    def test_clean_zone_b_stages(self) -> None:
        result = self._run()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], ut.STAGE_STAGED)
        self.assertEqual(result["conditions"], 0)
        self.assertEqual(result["plugins"], 0)
        self.assertEqual(result["targetVersion"], "2.4.0")
        self.assertEqual(result["prevCoreSha"], "prev1234")
        self.assertEqual(result["targetCoreSha"], "tgt5678")
        tx = ut.read_tx(local_dir=self.local)
        self.assertEqual(tx["stage"], ut.STAGE_STAGED)
        self.assertEqual(tx["snapshotGen"], result["snapshotGen"])
        # Staging copy exists and excludes tx state + generations.
        staging = self.sandbox / "staging" / result["stagingGen"] / "state-copy"
        self.assertTrue(staging.is_dir())
        self.assertTrue((staging / "some-state.json").is_file())
        self.assertFalse((staging / "update-tx.json").exists())
        self.assertFalse((staging / "generations").exists())

    def test_probe_failure_gates(self) -> None:
        (self.plugins / "local-demo").mkdir()
        manifest = {
            "schema": "wolfeden-plugin.v1",
            "id": "local.demo",
            "name": "Demo",
            "version": "1.0.0",
        }
        (self.plugins / "local-demo" / "plugin.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )

        def probe(m, staging_dir):  # noqa: ARG001
            return {"ok": False, "detail": "worker exited 139"}

        result = self._run(probe_runner=probe)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], ut.STAGE_GATE_BLOCKED)
        self.assertGreaterEqual(result["conditions"], 1)
        tx = ut.read_tx(local_dir=self.local)
        gate = tx["gate"]
        # build_update_gate renumbers condition ids to cond_N, so match on content.
        probe_conds = [c for c in gate["conditions"]
                       if "Headless probe failed" in str(c.get("reason", ""))]
        self.assertEqual(len(probe_conds), 1)
        self.assertEqual(probe_conds[0]["pluginId"], "local.demo")
        apis = [a["api"] for a in probe_conds[0]["actions"]]
        self.assertIn(f"/api/updates/tx/{tx['txId']}/quarantine/local.demo", apis)

    def test_probe_crash_blocks_without_raising(self) -> None:
        (self.plugins / "local-demo").mkdir()
        manifest = {"schema": "wolfeden-plugin.v1", "id": "local.demo", "version": "1.0.0"}
        (self.plugins / "local-demo" / "plugin.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )

        def probe(m, staging_dir):  # noqa: ARG001
            raise RuntimeError("probe exploded")

        result = self._run(probe_runner=probe)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], ut.STAGE_GATE_BLOCKED)

    def test_second_run_conflicts_over_staged_tx(self) -> None:
        first = self._run()
        self.assertTrue(first["ok"])
        second = self._run()
        self.assertFalse(second["ok"])
        self.assertEqual(second["state"], "conflict")

    def test_invalid_channel_errors(self) -> None:
        result = self._run(channel="nightly")
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "error")

    def test_beta_channel_accepts_prerelease_tag(self) -> None:
        result = self._run(channel="beta", target_ref=None,
                           git_runner=_fake_git_runner(tags="v2.4.0\nv2.5.0-beta.1"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["targetRef"], "v2.5.0-beta.1")


# --- 8. Thin server.py delegation -------------------------------------------------


class TestServerDelegation(unittest.TestCase):
    def test_server_delegates_without_route_literals(self) -> None:
        import server as _server  # heavy import; sandbox already installed

        self.assertTrue(
            _server._update_tx.handle_update_tx_request is ut.handle_update_tx_request
        )
        self.assertFalse(_server.SAFE_MODE)
        src = (WOLFEDEN_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn('handle_update_tx_request(self, "GET"', src)
        self.assertIn('handle_update_tx_request(self, "POST"', src)
        self.assertIn("--safe-mode", src)
        self.assertIn("reconcile_on_startup", src)
        # Monolith Freeze: no /api/updates/tx route literals grew into server.py.
        self.assertNotIn('"/api/updates/tx', src)
        self.assertNotIn("'/api/updates/tx", src)

    def test_snapshot_path_and_read_reject_traversal_generation_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("../escape", "..\\escape", "G_1/../../etc", "", "bad"):
                with self.assertRaises(ut.UpdateTxError):
                    ut.snapshot_path(bad, local_dir=tmp)
                with self.assertRaises(ut.UpdateTxError):
                    ut.read_generation_snapshot(bad, local_dir=tmp)
            res = ut.restore_generation_snapshot(
                {"txId": "tx_1", "snapshotGen": "../escape"}, local_dir=tmp
            )
            self.assertFalse(res["restored"])
            self.assertEqual(res["reason"], "snapshot_unreadable")


if __name__ == "__main__":
    unittest.main()