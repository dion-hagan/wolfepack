"""Hermetic tests for the Basalt <-> vLLM Engine Swap Orchestrator (wp-vvg.1).

Covers:
1. ``TestBasaltSlotsSwapHold`` -- cross-process swap drain/hold queue in
   ``basalt_slots.py`` (blocks new leases, queues waiting callers until clear,
   transition-scoped clearing, stale dead-PID reaping, diagnostics).
2. ``TestEngineSwapStateMachineUnit`` -- full forward & reverse state machine
   transitions, preflight fail-fast when Docker is offline (before holding slots
   or stopping Basalt), in-flight Pup draining & drain timeout, VRAM >= 26-28 GiB
   verification, ``/v1/models`` 200 OK polling, auto-rollback on VRAM / start /
   readiness failure in both directions, interrupted-state boot recovery,
   dry-run zero-side-effects, noop & concurrent swap conflict guards, and
   ``/api/fleet/audit`` JSONL entries.
3. ``TestEngineModeHttpApiAndGovernance`` -- real hermetic ``WolfeDenServer``
   on ephemeral loopback ``:0``: ``GET/POST /api/fleet/engine-mode``,
   ``dry_run`` & ``DEMO_MODE``, Human/CEO default governance, opt-in
   ``allow_den_lead_engine_switch`` Tier-2 Den Lead governance, permanent 403
   for Alpha/Beta/Pup agents, async 202 + synchronous preflight fail-fast, and
   ``GET /api/fleet/audit`` round-trip.

ZERO live Basalt, Docker, vLLM, or GPU processes are ever touched: all adapters
are cleanly mocked inside ``tests._isolation.install_test_sandbox()``.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import (  # noqa: E402
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

import basalt_slots as _bs  # noqa: E402
import engine_swap as _es  # noqa: E402
import fleet_planner as _fp  # noqa: E402
import server as _srv  # noqa: E402


class _FakeClock:
    """Deterministic monotonic clock + sleep advance for instant timeout tests."""

    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.t = float(start)

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += max(0.01, float(dt))


def _make_mock_adapters(
    *,
    docker_ok: bool = True,
    docker_msg: str = "Docker engine online (v28.0)",
    vllm_preflight_ok: bool = True,
    basalt_preflight_ok: bool = True,
    vram_seq: list[tuple[float | None, float | None, str]] | None = None,
    probe_seq_by_mode: dict[str, list[tuple[bool, int, str]]] | None = None,
    stop_basalt_ok: bool = True,
    stop_vllm_ok: bool = True,
    start_basalt_ok: bool = True,
    start_vllm_ok: bool = True,
    active_pups_seq: list[int] | None = None,
    clock: _FakeClock | None = None,
) -> tuple[dict, dict]:
    """Return ``(adapters, calls)`` with zero real subprocess or network I/O."""
    calls: dict = {
        "check_docker": 0,
        "check_vllm_preflight": 0,
        "check_basalt_preflight": 0,
        "stop_basalt": 0,
        "stop_vllm": 0,
        "start_basalt": 0,
        "start_vllm": 0,
        "vram_queries": 0,
        "probes": [],
        "states": [],
        "mode_changed": [],
    }
    vram_iter = list(vram_seq) if vram_seq is not None else [(29.5, 32.0, "ok")]
    probe_map = {
        k: list(v)
        for k, v in (
            probe_seq_by_mode
            or {
                _es.MODE_PERFORMANCE: [(True, 200, "200 OK")],
                _es.MODE_QUALITY: [(True, 200, "200 OK")],
            }
        ).items()
    }
    pups_iter = list(active_pups_seq) if active_pups_seq is not None else None
    clk = clock or _FakeClock()

    def _check_docker():
        calls["check_docker"] += 1
        return docker_ok, docker_msg

    def _check_vllm_pf(compose_p, script_p):
        calls["check_vllm_preflight"] += 1
        return (
            vllm_preflight_ok,
            "packrun-vllm ready" if vllm_preflight_ok else "docker-compose.vllm.yml missing",
            {"compose_path": str(compose_p), "script_path": str(script_p)},
        )

    def _check_basalt_pf(script_p):
        calls["check_basalt_preflight"] += 1
        return (
            basalt_preflight_ok,
            "start-basalt.ps1 ready" if basalt_preflight_ok else "start-basalt.ps1 missing",
            {"script_path": str(script_p)},
        )

    def _query_vram():
        calls["vram_queries"] += 1
        if len(vram_iter) > 1:
            return vram_iter.pop(0)
        return vram_iter[0]

    def _probe(url, mode):
        calls["probes"].append((mode, url))
        seq = probe_map.get(mode) or [(True, 200, "200 OK")]
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    def _stop_basalt():
        calls["stop_basalt"] += 1
        return stop_basalt_ok, "Basalt stopped" if stop_basalt_ok else "taskkill failed"

    def _stop_vllm(_compose_p):
        calls["stop_vllm"] += 1
        return stop_vllm_ok, "packrun-vllm stopped" if stop_vllm_ok else "docker stop failed"

    def _start_basalt(_script_p):
        calls["start_basalt"] += 1
        return start_basalt_ok, "start-basalt.ps1 launched" if start_basalt_ok else "basalt failed"

    def _start_vllm(_script_p, _compose_p):
        calls["start_vllm"] += 1
        return start_vllm_ok, "start-vllm.ps1 ok" if start_vllm_ok else "compose up failed"

    adapters: dict = {
        "check_docker_online": _check_docker,
        "check_vllm_preflight": _check_vllm_pf,
        "check_basalt_preflight": _check_basalt_pf,
        "query_free_vram_gib": _query_vram,
        "probe_models_url": _probe,
        "stop_basalt": _stop_basalt,
        "stop_vllm": _stop_vllm,
        "start_basalt": _start_basalt,
        "start_vllm": _start_vllm,
        "now_fn": clk.now,
        "sleep_fn": clk.sleep,
        "on_state_change": lambda s, snap: calls["states"].append(
            (s, _bs.is_swap_hold_active(snap.get("_runs_dir_unused") or ""))
        ),
        "on_mode_changed": lambda m: calls["mode_changed"].append(m),
    }
    if pups_iter is not None:
        def _inspect(_runs_dir):
            if len(pups_iter) > 1:
                cnt = pups_iter.pop(0)
            else:
                cnt = pups_iter[0]
            return {"total_active": cnt, "active_slots": []}
        adapters["inspect_active_local_pups"] = _inspect

    return adapters, calls


# ---------------------------------------------------------------------------
# 1. basalt_slots swap drain/hold queue
# ---------------------------------------------------------------------------


class TestBasaltSlotsSwapHold(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-vvg1-slots-"))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_swap_hold_blocks_new_leases_and_queues_until_cleared(self) -> None:
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))
        hold = _bs.set_swap_hold(
            self.runs_dir,
            target_mode="performance",
            transition_id="swap_abc123",
            state="draining_to_performance",
            reason="switching to vLLM",
        )
        self.assertTrue(hold["active"])
        self.assertTrue(_bs.is_swap_hold_active(self.runs_dir))

        # Immediate non-waiting acquisition is denied with local_engine_swap_draining.
        out = _bs.acquire_slot_detailed(
            self.runs_dir, "run-blocked", "local-basalt", role="pup", cap=4, wait_timeout_s=0.0
        )
        self.assertFalse(out["acquired"])
        self.assertIsNone(out["lease"])
        self.assertEqual(out["denied_reason"], _bs.SPILLOVER_REASON_ENGINE_SWAP_DRAINING)
        self.assertEqual(out["swap_hold"]["transition_id"], "swap_abc123")

        # Diagnostics inspect_active_slots reports swap_hold_active.
        view = _bs.inspect_active_slots(self.runs_dir)
        self.assertTrue(view["swap_hold_active"])
        self.assertEqual(view["swap_hold"]["target_mode"], "performance")

        # Clearing with mismatched transition_id keeps the hold intact.
        self.assertFalse(_bs.clear_swap_hold(self.runs_dir, transition_id="swap_other"))
        self.assertTrue(_bs.is_swap_hold_active(self.runs_dir))

        # A waiting caller queues until clear_swap_hold releases the hold.
        def _release_soon() -> None:
            time.sleep(0.06)
            _bs.clear_swap_hold(self.runs_dir, transition_id="swap_abc123")

        t = threading.Thread(target=_release_soon, daemon=True)
        t.start()
        queued = _bs.acquire_slot_detailed(
            self.runs_dir,
            "run-queued",
            "local-basalt",
            role="pup",
            cap=4,
            wait_timeout_s=2.0,
            poll_interval_s=0.015,
        )
        t.join(timeout=2.0)
        self.assertTrue(queued["acquired"])
        self.assertIsNotNone(queued["lease"])
        queued["lease"].release()
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))

    def test_stale_swap_hold_from_dead_pid_is_auto_reaped(self) -> None:
        _bs.set_swap_hold(
            self.runs_dir,
            target_mode="performance",
            transition_id="swap_dead",
            state="draining_to_performance",
            pid=999_999,
        )
        dead_checker = lambda p: p != 999_999
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir, pid_checker=dead_checker))
        out = _bs.acquire_slot_detailed(
            self.runs_dir,
            "run-after-reap",
            "local-basalt",
            cap=4,
            pid_checker=dead_checker,
        )
        self.assertTrue(out["acquired"])
        out["lease"].release()

    def test_live_pid_swap_hold_expires_after_max_age(self) -> None:
        _bs.set_swap_hold(
            self.runs_dir,
            target_mode="performance",
            transition_id="swap_wedged_thread",
            state="draining_to_performance",
            pid=os.getpid(),  # live server PID!
        )
        # Immediately active under normal clock.
        self.assertTrue(_bs.is_swap_hold_active(self.runs_dir))
        # Once age >= SWAP_HOLD_MAX_AGE_S (15m), auto-reaps even though PID is alive!
        future = time.time() + _bs.SWAP_HOLD_MAX_AGE_S + 5.0
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir, now_epoch=future))
        # File was reaped so a normal acquire now succeeds.
        out = _bs.acquire_slot_detailed(self.runs_dir, "run-after-expiry", "local-basalt", cap=4)
        self.assertTrue(out["acquired"])
        out["lease"].release()


# ---------------------------------------------------------------------------
# 2. EngineSwapOrchestrator state machine, preflight, drain, VRAM, rollback
# ---------------------------------------------------------------------------


class TestEngineSwapStateMachineUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-vvg1-orch-"))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.tmp / "engine-mode-state.json"
        self.audit_path = self.tmp / "fleet-apply-audit.jsonl"
        self.assertFalse(is_under_live_home_state(self.state_path))
        self.assertFalse(is_under_live_home_state(self.audit_path))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _build_orch(self, adapters: dict, **kwargs) -> _es.EngineSwapOrchestrator:
        return _es.EngineSwapOrchestrator(
            repo_root=ROOT,
            runs_dir=self.runs_dir,
            state_path=self.state_path,
            audit_path=self.audit_path,
            adapters=adapters,
            poll_interval_s=0.05,
            drain_timeout_s=5.0,
            vram_timeout_s=5.0,
            ready_timeout_s=5.0,
            **kwargs,
        )

    def test_quality_to_performance_and_reverse_full_state_machine(self) -> None:
        observed_states: list[tuple[str, bool]] = []
        # Hold a real basalt_slots lease that finishes after 2 drain polls.
        lease, _, ok = _bs.acquire_slot(self.runs_dir, "in-flight-pup-1", "local-basalt", cap=4)
        self.assertTrue(ok and lease is not None)
        poll_count = {"n": 0}

        clk = _FakeClock()
        adapters, calls = _make_mock_adapters(
            vram_seq=[
                (4.2, 32.0, "basalt loaded"),
                (14.5, 32.0, "releasing"),
                (27.8, 32.0, "ok"),
            ],
            probe_seq_by_mode={
                _es.MODE_PERFORMANCE: [(False, 503, "loading"), (True, 200, "200 OK")],
                _es.MODE_QUALITY: [(False, 0, "conn refused"), (True, 200, "200 OK")],
            },
            clock=clk,
        )

        def _real_inspect(rdir):
            poll_count["n"] += 1
            if poll_count["n"] == 3 and lease is not None:
                lease.release()
            return _bs.inspect_active_slots(rdir, reap_stale=True)

        adapters["inspect_active_local_pups"] = _real_inspect
        adapters["on_state_change"] = lambda st, _snap: observed_states.append(
            (st, _bs.is_swap_hold_active(self.runs_dir))
        )

        orch = self._build_orch(adapters)
        res = orch.request_swap("performance", wait=True, actor="human", actor_scope="human", reason="batch run")

        self.assertTrue(res["ok"])
        self.assertTrue(res["changed"])
        self.assertEqual(res["state"], _es.STATE_PERFORMANCE)
        self.assertEqual(res["mode"], _es.MODE_PERFORMANCE)
        self.assertEqual(res["in_flight_drained"], 1)
        self.assertEqual(res["vram_free_gib"], 27.8)
        self.assertFalse(res["rolled_back"])
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))

        # Exact ordered transitions and hold lifecycle.
        self.assertEqual(
            observed_states,
            [
                (_es.STATE_DRAINING_TO_PERFORMANCE, True),
                (_es.STATE_SWAPPING_TO_PERFORMANCE, True),
                (_es.STATE_PERFORMANCE, False),
            ],
        )
        self.assertEqual(calls["check_docker"], 1)
        self.assertEqual(calls["check_vllm_preflight"], 1)
        self.assertEqual(calls["stop_basalt"], 1)
        self.assertEqual(calls["start_vllm"], 1)
        self.assertEqual(calls["vram_queries"], 3)  # 1 preflight + 2 post-stop polls
        self.assertEqual(calls["mode_changed"], [_es.MODE_PERFORMANCE])

        # Audit entry written to /api/fleet/audit JSONL.
        audits = _fp.read_fleet_audit_entries(limit=10, path=self.audit_path)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["kind"], "engine_mode_swap")
        self.assertEqual(audits[0]["from_mode"], "quality")
        self.assertEqual(audits[0]["to_mode"], "performance")
        self.assertEqual(audits[0]["outcome"], "succeeded")
        self.assertEqual(audits[0]["in_flight_drained"], 1)

        # Now reverse: performance -> draining_to_quality -> swapping_to_quality -> quality.
        observed_states.clear()
        res_back = orch.request_swap("quality", wait=True, actor="human", actor_scope="human", reason="deep coding")
        self.assertTrue(res_back["ok"])
        self.assertEqual(res_back["state"], _es.STATE_QUALITY)
        self.assertEqual(
            observed_states,
            [
                (_es.STATE_DRAINING_TO_QUALITY, True),
                (_es.STATE_SWAPPING_TO_QUALITY, True),
                (_es.STATE_QUALITY, False),
            ],
        )
        self.assertEqual(calls["stop_vllm"], 1)
        self.assertEqual(calls["start_basalt"], 1)
        self.assertEqual(len(_fp.read_fleet_audit_entries(limit=10, path=self.audit_path)), 2)

    def test_preflight_fails_fast_when_docker_offline_never_stops_basalt(self) -> None:
        adapters, calls = _make_mock_adapters(
            docker_ok=False,
            docker_msg="Docker Desktop is offline: error during connect",
        )
        orch = self._build_orch(adapters)
        with self.assertRaises(_es.EngineSwapError) as ctx:
            orch.request_swap("performance", wait=True)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "docker_offline")
        self.assertEqual(calls["stop_basalt"], 0)
        self.assertEqual(calls["start_vllm"], 0)
        self.assertEqual(calls["check_vllm_preflight"], 0)
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))
        self.assertEqual(orch.get_status(probe_live=False)["state"], _es.STATE_QUALITY)

        audits = _fp.read_fleet_audit_entries(limit=5, path=self.audit_path)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["outcome"], "preflight_failed")
        self.assertEqual(audits[0]["error_code"], "docker_offline")

    def test_drain_timeout_aborts_without_stopping_active_engine(self) -> None:
        adapters, calls = _make_mock_adapters(active_pups_seq=[2])
        orch = self._build_orch(adapters)
        with self.assertRaises(_es.EngineSwapError) as ctx:
            orch.request_swap("performance", wait=True, drain_timeout_s=0.1, poll_interval_s=0.05)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "drain_timeout")
        self.assertEqual(calls["stop_basalt"], 0)
        self.assertEqual(calls["start_vllm"], 0)
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))
        self.assertEqual(orch.get_status(probe_live=False)["state"], _es.STATE_QUALITY)
        audits = _fp.read_fleet_audit_entries(limit=5, path=self.audit_path)
        self.assertEqual(audits[0]["outcome"], "drain_timeout")

    def test_auto_rollback_on_insufficient_vram(self) -> None:
        adapters, calls = _make_mock_adapters(
            vram_seq=[(12.0, 32.0, "vram stuck")],
            probe_seq_by_mode={_es.MODE_QUALITY: [(True, 200, "200 OK")]},
        )
        orch = self._build_orch(adapters)
        with self.assertRaises(_es.EngineSwapError) as ctx:
            orch.request_swap("performance", wait=True, vram_timeout_s=0.1, poll_interval_s=0.05)
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.code, "vram_insufficient")
        self.assertTrue(ctx.exception.details["rolled_back"])
        self.assertTrue(ctx.exception.details["rollback_succeeded"])
        self.assertEqual(calls["stop_basalt"], 1)
        self.assertEqual(calls["start_vllm"], 0)
        self.assertEqual(calls["start_basalt"], 1)  # rolled back to Basalt
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))
        self.assertEqual(orch.get_status(probe_live=False)["state"], _es.STATE_QUALITY)
        audits = _fp.read_fleet_audit_entries(limit=5, path=self.audit_path)
        self.assertEqual(audits[0]["outcome"], "rolled_back")
        self.assertTrue(audits[0]["rolled_back"])
        self.assertTrue(audits[0]["rollback_succeeded"])

    def test_auto_rollback_on_vllm_startup_and_readiness_failure(self) -> None:
        # Case A: target /v1/models never returns 200 OK -> stop failed target & restart Basalt.
        adapters, calls = _make_mock_adapters(
            vram_seq=[(29.0, 32.0, "ok")],
            probe_seq_by_mode={
                _es.MODE_PERFORMANCE: [(False, 503, "OOM loading weights")],
                _es.MODE_QUALITY: [(True, 200, "200 OK")],
            },
        )
        orch = self._build_orch(adapters)
        with self.assertRaises(_es.EngineSwapError) as ctx:
            orch.request_swap("performance", wait=True, ready_timeout_s=0.1, poll_interval_s=0.05)
        self.assertEqual(ctx.exception.code, "target_ready_timeout")
        self.assertTrue(ctx.exception.details["rolled_back"])
        self.assertTrue(ctx.exception.details["rollback_succeeded"])
        self.assertEqual(calls["stop_basalt"], 1)
        self.assertEqual(calls["start_vllm"], 1)
        self.assertEqual(calls["stop_vllm"], 1)      # cleanup failed vLLM
        self.assertEqual(calls["start_basalt"], 1)   # restore Basalt
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))
        st = orch.get_status(probe_live=False)
        self.assertEqual(st["state"], _es.STATE_QUALITY)
        self.assertTrue(st["rolled_back"])

        # Case B: target start script returns False -> auto-rollback restores Basalt.
        adapters2, calls2 = _make_mock_adapters(start_vllm_ok=False)
        orch2 = self._build_orch(adapters2)
        with self.assertRaises(_es.EngineSwapError) as ctx2:
            orch2.request_swap("performance", wait=True)
        self.assertEqual(ctx2.exception.code, "target_start_failed")
        self.assertTrue(ctx2.exception.details["rolled_back"])
        self.assertTrue(ctx2.exception.details["rollback_succeeded"])
        self.assertEqual(calls2["start_basalt"], 1)

    def test_reverse_rollback_when_basalt_fails_restores_vllm(self) -> None:
        # Start persisted in performance mode.
        self.state_path.write_text(
            json.dumps({"state": "performance", "mode": "performance", "previous_mode": "quality"}) + "\n",
            encoding="utf-8",
        )
        adapters, calls = _make_mock_adapters(
            vram_seq=[(28.5, 32.0, "ok")],
            probe_seq_by_mode={
                _es.MODE_QUALITY: [(False, 0, "basalt crashed")],
                _es.MODE_PERFORMANCE: [(True, 200, "200 OK")],
            },
        )
        orch = self._build_orch(adapters)
        self.assertEqual(orch.get_status(probe_live=False)["mode"], _es.MODE_PERFORMANCE)
        with self.assertRaises(_es.EngineSwapError) as ctx:
            orch.request_swap("quality", wait=True, ready_timeout_s=0.1, poll_interval_s=0.05)
        self.assertEqual(ctx.exception.code, "target_ready_timeout")
        self.assertTrue(ctx.exception.details["rolled_back"])
        self.assertTrue(ctx.exception.details["rollback_succeeded"])
        self.assertEqual(calls["stop_vllm"], 1)
        self.assertEqual(calls["start_basalt"], 1)
        self.assertEqual(calls["stop_basalt"], 1)
        self.assertEqual(calls["start_vllm"], 1)  # restored vLLM
        self.assertEqual(orch.get_status(probe_live=False)["mode"], _es.MODE_PERFORMANCE)

    def test_dry_run_and_noop_and_dead_pid_recovery(self) -> None:
        adapters, calls = _make_mock_adapters(docker_ok=True)
        orch = self._build_orch(adapters)

        # Dry run: zero disk writes, zero stop/start calls.
        dry = orch.request_swap("performance", dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertFalse(self.state_path.exists())
        self.assertFalse(self.audit_path.exists())
        self.assertEqual(calls["stop_basalt"], 0)
        self.assertEqual(calls["start_vllm"], 0)
        self.assertIn("hold_basalt_slots", dry["planned_steps"])

        # Noop when already in quality mode.
        noop = orch.request_swap("basalt", wait=True)
        self.assertTrue(noop["ok"])
        self.assertTrue(noop["noop"])
        self.assertFalse(noop["changed"])
        self.assertEqual(calls["stop_basalt"], 0)

        # Interrupted transition left by a dead PID recovers cleanly on load.
        self.state_path.write_text(
            json.dumps({
                "state": _es.STATE_SWAPPING_TO_PERFORMANCE,
                "mode": _es.MODE_QUALITY,
                "previous_mode": _es.MODE_QUALITY,
                "target_mode": _es.MODE_PERFORMANCE,
                "transition_id": "swap_crashed",
                "pid": 999_998,
            }) + "\n",
            encoding="utf-8",
        )
        adapters["pid_checker"] = lambda p: p != 999_998
        recovered = self._build_orch(adapters)
        st = recovered.get_status(probe_live=False)
        self.assertEqual(st["state"], _es.STATE_QUALITY)
        self.assertEqual(st["last_error_code"], "interrupted_transition_recovered")


# ---------------------------------------------------------------------------
# 3. Real hermetic WolfeDen HTTP API & Governance tests
# ---------------------------------------------------------------------------


class TestEngineModeHttpApiAndGovernance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-vvg1-http-"))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.policy_path = self.tmp / "fleet-policy.json"
        self.audit_path = self.tmp / "fleet-audit.jsonl"
        self.state_path = self.tmp / "engine-mode-state.json"

        self.adapters, self.calls = _make_mock_adapters(
            docker_ok=True,
            vram_seq=[(29.2, 32.0, "ok")],
        )
        self.orch = _es.EngineSwapOrchestrator(
            repo_root=ROOT,
            runs_dir=self.runs_dir,
            state_path=self.state_path,
            audit_path=self.audit_path,
            adapters=self.adapters,
            poll_interval_s=0.02,
            drain_timeout_s=2.0,
            vram_timeout_s=2.0,
            ready_timeout_s=2.0,
        )

        self._patches = [
            mock.patch.object(_fp, "DEFAULT_FLEET_POLICY_PATH", self.policy_path),
            mock.patch.object(_fp, "DEFAULT_FLEET_AUDIT_PATH", self.audit_path),
            mock.patch.object(_es, "DEFAULT_ENGINE_MODE_STATE_PATH", self.state_path),
            mock.patch.object(_srv, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_srv, "_FLEET_PLANNER_SERVICE", None),
            mock.patch.object(_srv, "_ENGINE_SWAP_ORCHESTRATOR", self.orch),
            mock.patch.object(_srv, "DEMO_MODE", False),
            mock.patch.object(
                _srv._projects,
                "load_den_lead",
                return_value={"thread_id": "harness:vvg1-den", "alpha_handle": "sara"},
            ),
            mock.patch.dict(os.environ, {
                "WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_path),
                "WOLFEPACK_FLEET_AUDIT_FILE": str(self.audit_path),
                "WOLFEPACK_ENGINE_MODE_STATE_FILE": str(self.state_path),
            }),
        ]
        for p in self._patches:
            p.start()

        self.httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()

        # Mint authenticated Bearer thread tokens for each agent tier (H9).
        self.den_token = _srv._issue_thread_token("harness:vvg1-den", tier="den_lead", project_id="")
        self.alpha_token = _srv._issue_thread_token("harness:vvg1-alpha", tier="alpha", project_id="proj_test")
        self.beta_token = _srv._issue_thread_token("harness:vvg1-beta", tier="beta", project_id="proj_test")
        self.pup_token = _srv._issue_thread_token("harness:vvg1-pup", tier="pup", project_id="proj_test")

    def tearDown(self) -> None:
        self.orch.wait_for_background_swap(timeout_s=5.0)
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=5.0)
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _bearer(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        if headers is not None:
            hdrs = dict(headers)
        else:
            # headers=None models a Human/CEO browser request; agents pass explicit headers.
            hdrs = {_srv.HUMAN_SESSION_HEADER: _srv.get_human_session_token()}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                raw = resp.read().decode("utf-8")
                return int(resp.status), json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return int(exc.code), json.loads(raw) if raw else {}

    def test_get_engine_mode_and_dry_run_governance(self) -> None:
        status, data = self._req("GET", "/api/fleet/engine-mode?probe=0")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["state"], "quality")
        self.assertFalse(data["allow_den_lead_engine_switch"])
        self.assertIn("quality", data["presets"])
        self.assertIn("performance", data["presets"])

        # Human dry-run succeeds with authorized_for_live_swap=True and zero writes.
        st_h, dry_h = self._req("POST", "/api/fleet/engine-mode", {"mode": "performance", "dry_run": True})
        self.assertEqual(st_h, 200)
        self.assertTrue(dry_h["dry_run"])
        self.assertTrue(dry_h["authorized_for_live_swap"])
        self.assertFalse(self.state_path.exists())

        # Den Lead dry-run succeeds (read-only preflight) and reports authorized_for_live_swap=False.
        st_d, dry_d = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "performance", "dry_run": True},
            headers=self._bearer(self.den_token),
        )
        self.assertEqual(st_d, 200)
        self.assertTrue(dry_d["dry_run"])
        self.assertFalse(dry_d["authorized_for_live_swap"])

        # Unsigned/spoofed agent headers without Bearer token are rejected 401 (H9 fail-closed).
        for spoof in (
            {"X-WolfeDen-Scope": "den"},
            {"X-WolfeDen-Role": "alpha"},
            {"X-WolfeDen-Role": "beta"},
            {"X-WolfeDen-Role": "pup"},
        ):
            st_u, err_u = self._req(
                "POST", "/api/fleet/engine-mode", {"mode": "performance", "dry_run": True}, headers=spoof
            )
            self.assertEqual(st_u, 401)
            self.assertEqual(err_u["code"], "human_auth_required")

        # Authenticated Alpha/Beta/Pup cannot POST /api/fleet/engine-mode even with dry_run=True.
        for tok in (self.alpha_token, self.beta_token, self.pup_token):
            st_a, err_a = self._req(
                "POST",
                "/api/fleet/engine-mode",
                {"mode": "performance", "dry_run": True},
                headers=self._bearer(tok),
            )
            self.assertEqual(st_a, 403)
            self.assertEqual(err_a["code"], "human_approval_required")

    def test_governance_human_default_and_opt_in_den_lead_toggle(self) -> None:
        # By default allow_den_lead_engine_switch=False -> Den Lead live swap is rejected 403.
        st_den_denied, err_den = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "performance", "wait": True},
            headers=self._bearer(self.den_token),
        )
        self.assertEqual(st_den_denied, 403)
        self.assertEqual(err_den["code"], "human_approval_required")
        self.assertFalse(err_den["allow_den_lead_engine_switch"])

        # Human live swap succeeds (Tier-3) -> performance.
        st_human, res_human = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "performance", "wait": True, "reason": "CEO throughput boost"},
        )
        self.assertEqual(st_human, 200)
        self.assertTrue(res_human["ok"])
        self.assertEqual(res_human["state"], "performance")

        # Den Lead cannot mutate fleet policy to self-grant engine switching!
        st_pol_den, err_pol_den = self._req(
            "PATCH",
            "/api/fleet/policy",
            {"allow_den_lead_engine_switch": True},
            headers=self._bearer(self.den_token),
        )
        self.assertEqual(st_pol_den, 403)
        self.assertEqual(err_pol_den["code"], "human_approval_required")

        # CEO enables opt-in allow_den_lead_engine_switch=True via PATCH /api/fleet/policy.
        st_pol, res_pol = self._req(
            "PATCH", "/api/fleet/policy", {"allow_den_lead_engine_switch": True}
        )
        self.assertEqual(st_pol, 200)
        self.assertTrue(res_pol["policy"]["allow_den_lead_engine_switch"])

        # Now Den Lead live swap succeeds (Tier-2) -> quality!
        st_den_ok, res_den_ok = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "quality", "wait": True, "reason": "Den Lead long-context switch"},
            headers=self._bearer(self.den_token),
        )
        self.assertEqual(st_den_ok, 200)
        self.assertTrue(res_den_ok["ok"])
        self.assertEqual(res_den_ok["state"], "quality")
        self.assertEqual(res_den_ok["audit_entry"]["actor"], "den_lead")
        self.assertEqual(res_den_ok["audit_entry"]["governance_tier"], 2)

        # Alpha/Beta/Pup are STILL blocked 403 even when allow_den_lead_engine_switch=True!
        st_alpha, err_alpha = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "performance", "wait": True},
            headers=self._bearer(self.alpha_token),
        )
        self.assertEqual(st_alpha, 403)
        self.assertEqual(err_alpha["code"], "human_approval_required")

        # GET /api/fleet/audit returns both engine swap entries newest-first!
        st_aud, aud_data = self._req("GET", "/api/fleet/audit?limit=10")
        self.assertEqual(st_aud, 200)
        entries = aud_data["entries"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["kind"], "engine_mode_swap")
        self.assertEqual(entries[0]["actor"], "den_lead")
        self.assertEqual(entries[0]["to_mode"], "quality")
        self.assertEqual(entries[1]["actor"], "human")
        self.assertEqual(entries[1]["to_mode"], "performance")

    def test_async_202_and_validation_and_demo_mode(self) -> None:
        # Invalid mode -> 400.
        st_bad, _ = self._req("POST", "/api/fleet/engine-mode", {"mode": "warp-drive", "wait": True})
        self.assertEqual(st_bad, 400)

        # Non-bool dry_run -> 400.
        st_bad_bool, _ = self._req("POST", "/api/fleet/engine-mode", {"mode": "performance", "dry_run": "yes"})
        self.assertEqual(st_bad_bool, 400)

        # Invalid Bearer token -> 401.
        st_401, _ = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "performance"},
            headers={"Authorization": "Bearer bogus-invalid-token"},
        )
        self.assertEqual(st_401, 401)

        # Async live swap (wait=False default) returns 202 and completes in background.
        st_202, res_202 = self._req("POST", "/api/fleet/engine-mode", {"mode": "performance"})
        self.assertEqual(st_202, 202)
        self.assertTrue(res_202["accepted"])
        self.assertEqual(res_202["state"], "draining_to_performance")
        self.orch.wait_for_background_swap(timeout_s=5.0)
        st_get, data_get = self._req("GET", "/api/fleet/engine-mode?probe=0")
        self.assertEqual(st_get, 200)
        self.assertEqual(data_get["state"], "performance")

        # DEMO_MODE: GET and dry_run work, live swap is rejected 403.
        with mock.patch.object(_srv, "DEMO_MODE", True):
            st_dg, dg = self._req("GET", "/api/fleet/engine-mode")
            self.assertEqual(st_dg, 200)
            self.assertTrue(dg["demo_mode"])
            st_dd, dd = self._req("POST", "/api/fleet/engine-mode", {"mode": "quality", "dry_run": True})
            self.assertEqual(st_dd, 200)
            self.assertTrue(dd["demo_mode"])
            st_dl, dl = self._req("POST", "/api/fleet/engine-mode", {"mode": "quality", "wait": True})
            self.assertEqual(st_dl, 403)
            self.assertEqual(dl["code"], "demo_mode_readonly")

    def test_sync_preflight_fail_fast_even_when_async_and_concurrent_swap_409(self) -> None:
        # 1) Docker offline fails fast synchronously (409 docker_offline) even with wait=False.
        self.orch._adapters["check_docker_online"] = lambda: (False, "Docker Desktop is stopped")
        st_off, err_off = self._req("POST", "/api/fleet/engine-mode", {"mode": "performance", "wait": False})
        self.assertEqual(st_off, 409)
        self.assertEqual(err_off["code"], "docker_offline")
        self.assertEqual(self.calls["stop_basalt"], 0)
        self.assertEqual(self.calls["start_vllm"], 0)

        # 2) Concurrent swap rejected with 409 swap_in_progress while first swap is draining.
        self.orch._adapters["check_docker_online"] = lambda: (True, "Docker online")
        gate = threading.Event()
        entered = threading.Event()
        call_n = {"n": 0}

        def _blocking_inspect(_runs_dir):
            call_n["n"] += 1
            if call_n["n"] == 1:
                # Preflight inspection (runs synchronously before 202).
                return {"total_active": 0, "active_slots": []}
            entered.set()
            gate.wait(timeout=3.0)
            return {"total_active": 0, "active_slots": []}

        self.orch._adapters["inspect_active_local_pups"] = _blocking_inspect
        try:
            st_first, res_first = self._req("POST", "/api/fleet/engine-mode", {"mode": "performance", "wait": False})
            self.assertEqual(st_first, 202)
            self.assertEqual(res_first["state"], "draining_to_performance")
            self.assertTrue(entered.wait(timeout=2.0))
            st_dup, err_dup = self._req("POST", "/api/fleet/engine-mode", {"mode": "performance", "wait": False})
            self.assertEqual(st_dup, 409)
            self.assertEqual(err_dup["code"], "swap_in_progress")
        finally:
            gate.set()
            self.orch.wait_for_background_swap(timeout_s=5.0)
        st_final, data_final = self._req("GET", "/api/fleet/engine-mode?probe=0")
        self.assertEqual(st_final, 200)
        self.assertEqual(data_final["state"], "performance")

    def test_m3_m4_m5_m6_security_and_guardrails(self) -> None:
        # M6: min_free_vram_gib below 26.0 GiB floor is rejected with 400.
        st_low_vram, err_low = self._req(
            "POST", "/api/fleet/engine-mode", {"mode": "performance", "min_free_vram_gib": 1.0, "wait": True}
        )
        self.assertEqual(st_low_vram, 400)
        self.assertIn("26.0", err_low.get("error", ""))

        # M4: Cross-origin Origin/Referer header is blocked on live POST (403), allowed on dry_run.
        human_csrf_hdrs = {
            _srv.HUMAN_SESSION_HEADER: _srv.get_human_session_token(),
            "Origin": "https://evil.example",
        }
        st_csrf, err_csrf = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "performance", "wait": True},
            headers=human_csrf_hdrs,
        )
        self.assertEqual(st_csrf, 403)
        self.assertEqual(err_csrf["code"], "cross_origin_forbidden")

        st_same, _ = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "performance", "dry_run": True},
            headers=human_csrf_hdrs,
        )
        self.assertEqual(st_same, 200)

        # M5: Plain `force` is rejected (400); explicit `restart_active_engine` is Human-only & audited.
        st_force_bad, err_force_bad = self._req(
            "POST", "/api/fleet/engine-mode", {"mode": "quality", "force": True, "wait": True}
        )
        self.assertEqual(st_force_bad, 400)
        self.assertEqual(err_force_bad["code"], "restart_acknowledgement_required")

        # Enable Den Lead switch, confirm Den Lead STILL cannot restart_active_engine (Human-only).
        self._req("PATCH", "/api/fleet/policy", {"allow_den_lead_engine_switch": True})
        st_den_bounce, err_den_bounce = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "quality", "restart_active_engine": True, "wait": True},
            headers=self._bearer(self.den_token),
        )
        self.assertEqual(st_den_bounce, 403)
        self.assertEqual(err_den_bounce["code"], "human_approval_required")

        # Human explicit restart_active_engine=True succeeds and stamps forced=True in audit.
        st_bounce_ok, res_bounce = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"mode": "quality", "restart_active_engine": True, "wait": True, "reason": "CEO bounce"},
        )
        self.assertEqual(st_bounce_ok, 200)
        self.assertTrue(res_bounce["forced"])
        self.assertTrue(res_bounce["audit_entry"]["forced"])

        # M3: Human-only action="release_hold" clears live swap hold; Den Lead gets 403.
        _bs.set_swap_hold(self.runs_dir, target_mode="performance", transition_id="swap_stuck", state="draining_to_performance")
        st_rel_den, err_rel_den = self._req(
            "POST",
            "/api/fleet/engine-mode",
            {"action": "release_hold"},
            headers=self._bearer(self.den_token),
        )
        self.assertEqual(st_rel_den, 403)
        self.assertEqual(err_rel_den["code"], "human_approval_required")
        self.assertTrue(_bs.is_swap_hold_active(self.runs_dir))

        st_rel_ok, res_rel = self._req(
            "POST", "/api/fleet/engine-mode", {"action": "release_hold", "reason": "CEO clear"}
        )
        self.assertEqual(st_rel_ok, 200)
        self.assertTrue(res_rel["had_hold"])
        self.assertFalse(res_rel["swap_hold_active"])
        self.assertFalse(_bs.is_swap_hold_active(self.runs_dir))


if __name__ == "__main__":
    unittest.main()
