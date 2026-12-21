#!/usr/bin/env python3
"""Hermetic unit & integration tests for wp-vvg.2:
Dynamic Local Slot Caps, Low-Spend Auto-vLLM Coupling & 64k Context Guardrail.

100% hermetic inside tests/_isolation.py — never touches live Basalt, Docker,
or vLLM instances.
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
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
for _p in (str(REPO_ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import basalt_slots as _bs  # noqa: E402
import engine_swap as _es  # noqa: E402
import fleet_planner as _fp  # noqa: E402
import providers as _prov  # noqa: E402
import server as _srv  # noqa: E402


def _make_mock_orchestrator(
    tmp_dir: pathlib.Path,
    *,
    docker_online: bool = True,
    initial_mode: str = _es.MODE_QUALITY,
    vram_free_gib: float = 30.0,
) -> tuple[_es.EngineSwapOrchestrator, dict]:
    """Build a 100% hermetic EngineSwapOrchestrator with injectable mock adapters."""
    state_file = tmp_dir / "engine-mode-state.json"
    audit_file = tmp_dir / "fleet-audit.jsonl"
    runs_dir = tmp_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    if initial_mode == _es.MODE_PERFORMANCE:
        state_file.write_text(
            json.dumps({"state": "performance", "mode": "performance", "previous_mode": "quality"}),
            encoding="utf-8",
        )
    calls: dict = {"stop": [], "start": [], "preflight_docker": 0, "mode_changed": []}
    clock = {"now": 1_760_000_000.0}
    running_engine = {"active": initial_mode}

    def check_docker():
        calls["preflight_docker"] += 1
        if docker_online:
            return True, "Docker engine online (mock v27.0)"
        return False, "Docker Desktop is offline (mock)"

    def stop_engine(mode_name):
        def _fn(*_args):
            calls["stop"].append(mode_name)
            if running_engine["active"] == mode_name:
                running_engine["active"] = None
            return True, f"stopped {mode_name}"
        return _fn

    def start_engine(mode_name):
        def _fn(*_args):
            calls["start"].append(mode_name)
            running_engine["active"] = mode_name
            return True, f"started {mode_name}"
        return _fn

    def probe_models(url, mode_name):
        if running_engine["active"] == mode_name:
            return True, 200, "200 OK"
        return False, 0, "connection refused"

    orch = _es.EngineSwapOrchestrator(
        repo_root=REPO_ROOT,
        runs_dir=runs_dir,
        state_path=state_file,
        audit_path=audit_file,
        drain_timeout_s=5.0,
        vram_timeout_s=5.0,
        ready_timeout_s=5.0,
        poll_interval_s=0.0,
        adapters={
            "now_fn": lambda: clock["now"],
            "sleep_fn": lambda s: clock.__setitem__("now", clock["now"] + max(0.01, float(s))),
            "check_docker_online": check_docker,
            "check_vllm_preflight": lambda c, s: (True, "packrun-vllm ready (mock)", {}),
            "check_basalt_preflight": lambda s: (True, "basalt script ready (mock)", {}),
            "query_free_vram_gib": lambda: (vram_free_gib, 32.0, "ok"),
            "stop_basalt": stop_engine(_es.MODE_QUALITY),
            "stop_vllm": stop_engine(_es.MODE_PERFORMANCE),
            "start_basalt": start_engine(_es.MODE_QUALITY),
            "start_vllm": start_engine(_es.MODE_PERFORMANCE),
            "probe_models_url": probe_models,
            "inspect_active_local_pups": lambda _r: {"total_active": 0, "active_slots": []},
            "on_mode_changed": lambda m: calls["mode_changed"].append(m),
        },
    )
    return orch, calls


class TestDynamicLocalSlotCaps(unittest.TestCase):
    """Pillar 1: Dynamic Quality (Basalt) <-> Performance (vLLM) route & slot caps."""

    def test_cap_config_flips_quality_to_performance(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_file = root / "engine-mode-state.json"

            # Default / Quality mode
            q_cfg = _bs.read_local_basalt_cap_config(
                claude_home=root,
                repo_root=root,
                wolfeden_cfg={},
                fleet_policy_cfg={"basalt_pup_cap": 4, "max_basalt_builders": 2, "max_basalt_reviewers": 2},
                env={"WOLFEPACK_ENGINE_MODE_STATE_FILE": str(state_file)},
            )
            self.assertEqual(q_cfg["engine_mode"], "quality")
            self.assertEqual(q_cfg["active_local_model"], "local-basalt")
            self.assertEqual(q_cfg["context_window"], 262144)
            self.assertIsNone(q_cfg["context_guardrail_tokens"])
            self.assertEqual(q_cfg["max_concurrent"], 4)
            self.assertEqual(q_cfg["max_builders"], 2)
            self.assertEqual(q_cfg["preset_profile"], "2B+1R")
            self.assertEqual(q_cfg["spillover_strategy"], "active_plan")

            # Flip persisted state to Performance (vLLM)
            state_file.write_text(json.dumps({"mode": "performance", "state": "performance"}), encoding="utf-8")
            p_cfg = _bs.read_local_basalt_cap_config(
                claude_home=root,
                repo_root=root,
                wolfeden_cfg={},
                # Basalt's 4-slot cap must NOT clamp vLLM down to 4!
                fleet_policy_cfg={"basalt_pup_cap": 4, "max_basalt_builders": 2, "allow_openrouter_spillover": True},
                env={"WOLFEPACK_ENGINE_MODE_STATE_FILE": str(state_file)},
            )
            self.assertEqual(p_cfg["engine_mode"], "performance")
            self.assertTrue(p_cfg["engine_mode_explicit"])
            self.assertEqual(p_cfg["active_local_model"], "local-vllm")
            self.assertEqual(p_cfg["context_window"], 65536)
            self.assertEqual(p_cfg["context_guardrail_tokens"], 48000)
            self.assertEqual(p_cfg["max_concurrent"], 6)
            self.assertEqual(p_cfg["max_builders"], 5)
            self.assertEqual(p_cfg["max_reviewers"], 2)
            self.assertEqual(p_cfg["max_num_seqs"], 8)
            self.assertEqual(p_cfg["spillover_strategy"], "optional_burst")

            # Clamped to --max-num-seqs 8 even if env asks for 20
            p_clamped = _bs.read_local_basalt_cap_config(
                claude_home=root,
                repo_root=root,
                wolfeden_cfg={},
                fleet_policy_cfg={},
                env={
                    "WOLFEPACK_ENGINE_MODE_STATE_FILE": str(state_file),
                    "WOLFE_LOCAL_VLLM_MAX_CONCURRENT": "20",
                },
            )
            self.assertEqual(p_clamped["max_concurrent"], 8)
            self.assertEqual(p_clamped["source"], "env")

    def test_shared_gpu_slot_pool_allows_six_vllm_pups_and_blocks_seventh(self):
        with tempfile.TemporaryDirectory() as td:
            runs_dir = pathlib.Path(td)
            leases = []
            try:
                for i in range(6):
                    role = "pup" if i < 5 else "reviewer"
                    out = _bs.acquire_slot_detailed(
                        runs_dir,
                        f"vllm-run-{i}",
                        "local-vllm",
                        role=role,
                        cap=6,
                        builder_cap=5,
                        reviewer_cap=2,
                        pid=os.getpid(),
                        pid_checker=lambda _p: True,
                    )
                    self.assertTrue(out["acquired"], f"slot {i+1} should be acquired: {out}")
                    leases.append(out["lease"])

                # 7th Pup must be denied at combined cap 6
                out7 = _bs.acquire_slot_detailed(
                    runs_dir,
                    "vllm-run-7",
                    "local-vllm",
                    role="reviewer",
                    cap=6,
                    builder_cap=5,
                    reviewer_cap=2,
                    pid=os.getpid(),
                    pid_checker=lambda _p: True,
                )
                self.assertFalse(out7["acquired"])
                self.assertEqual(out7["active_total"], 6)
            finally:
                for l in leases:
                    if l:
                        l.release()

    def test_resolve_active_local_model_and_provider_route_flip(self):
        with tempfile.TemporaryDirectory() as td:
            state_file = pathlib.Path(td) / "engine-mode-state.json"
            state_file.write_text(json.dumps({"mode": "performance"}), encoding="utf-8")

            eff, flipped, notice = _bs.resolve_active_local_model("local-basalt", state_path=state_file)
            self.assertEqual(eff, "local-vllm")
            self.assertTrue(flipped)
            self.assertIn("Performance (vLLM)", notice)

            # force_model bypasses flip
            eff_f, flipped_f, _ = _bs.resolve_active_local_model(
                "local-basalt", state_path=state_file, force_model=True
            )
            self.assertEqual(eff_f, "local-basalt")
            self.assertFalse(flipped_f)

            # providers.resolve_execution_route honors engine_mode="performance"
            local_status = {
                "local-basalt": {"available": True, "detail": "Basalt :8085"},
                "local-vllm": {"available": True, "detail": "vLLM :8100"},
            }
            route = _prov.resolve_execution_route(
                "local-basalt",
                local_status=local_status,
                native_status={"claude": {}, "agy": {}, "codex": {}},
                ccr_status={},
                engine_mode="performance",
            )
            self.assertEqual(route["effective_model"], "local-vllm")
            self.assertEqual(route["transport"], "local_http")
            self.assertIn("Performance (vLLM)", route["warning"])

            # Flip back to explicit quality
            state_file.write_text(json.dumps({"mode": "quality"}), encoding="utf-8")
            eff_q, flipped_q, notice_q = _bs.resolve_active_local_model("local-vllm", state_path=state_file)
            self.assertEqual(eff_q, "local-basalt")
            self.assertTrue(flipped_q)
            self.assertIn("Quality (Basalt)", notice_q)

    def test_fleet_snapshot_reflects_performance_mode_six_slot_cap(self):
        vllm_sessions = [
            {"id": f"harness:v{i}", "status": "running", "role": "pup", "model": "local-vllm"}
            for i in range(5)
        ]
        snap = _fp.build_fleet_snapshot(
            sessions=vllm_sessions,
            spend_guard={},
            projects=[],
            basalt_online=True,
            policy={"basalt_pup_cap": 4},
            engine_mode="performance",
            now_epoch=1_760_000_000.0,
        )
        self.assertEqual(snap["local_engine"]["mode"], "performance")
        self.assertEqual(snap["local_engine"]["active_local_model"], "local-vllm")
        self.assertEqual(snap["local_engine"]["slot_cap"], 6)
        self.assertEqual(snap["local_engine"]["max_num_seqs"], 8)
        self.assertEqual(snap["local_engine"]["context_window"], 65536)
        self.assertEqual(snap["local_engine"]["context_guardrail_tokens"], 48000)
        self.assertEqual(snap["local_engine"]["active_local_workers"], 5)
        self.assertEqual(snap["local_engine"]["local_slots_available"], 1)
        self.assertFalse(snap["workers"]["kv_thrash_risk"])
        warning_codes = {w["code"] for w in snap["warnings"]}
        self.assertNotIn("basalt_slots_overcommitted", warning_codes)
        self.assertNotIn("basalt_kv_thrash", warning_codes)


class TestLowSpendAutoVLLMCoupling(unittest.TestCase):
    """Pillar 2: Low-Spend Auto-vLLM swap on entry, Docker-offline fallback, restore on exit."""

    def test_low_spend_entry_swaps_to_vllm_and_exit_restores_basalt(self):
        with tempfile.TemporaryDirectory() as td:
            orch, calls = _make_mock_orchestrator(pathlib.Path(td), docker_online=True, initial_mode="quality")

            enter_res = orch.handle_low_spend_transition(True, actor="test", wait=True)
            self.assertTrue(enter_res["ok"])
            self.assertEqual(enter_res["action"], "auto_swapped_to_performance")
            self.assertTrue(enter_res["swapped"])
            self.assertEqual(enter_res["mode"], "performance")
            self.assertEqual(enter_res["prior_mode"], "quality")

            st_during = orch.get_status(probe_live=False)
            self.assertEqual(st_during["mode"], "performance")
            self.assertEqual(st_during["low_spend_prior_mode"], "quality")
            self.assertTrue(st_during["low_spend_auto_swapped"])
            self.assertFalse(st_during["low_spend_docker_offline_fallback"])

            # Exit Low-Spend restores Quality (Basalt)
            exit_res = orch.handle_low_spend_transition(False, actor="test", wait=True)
            self.assertTrue(exit_res["ok"])
            self.assertEqual(exit_res["action"], "restored_prior_mode")
            self.assertTrue(exit_res["restored"])
            self.assertEqual(exit_res["mode"], "quality")

            st_after = orch.get_status(probe_live=False)
            self.assertEqual(st_after["mode"], "quality")
            self.assertIsNone(st_after["low_spend_prior_mode"])
            self.assertFalse(st_after["low_spend_auto_swapped"])
            self.assertEqual(calls["stop"], ["quality", "performance"])
            self.assertEqual(calls["start"], ["performance", "quality"])

    def test_low_spend_docker_offline_gracefully_stays_on_basalt_with_notice(self):
        with tempfile.TemporaryDirectory() as td:
            orch, calls = _make_mock_orchestrator(pathlib.Path(td), docker_online=False, initial_mode="quality")

            enter_res = orch.handle_low_spend_transition(True, actor="test", wait=True)
            self.assertTrue(enter_res["ok"])
            self.assertEqual(enter_res["action"], "stayed_on_basalt_docker_offline")
            self.assertFalse(enter_res["swapped"])
            self.assertTrue(enter_res["docker_offline_fallback"])
            self.assertEqual(enter_res["mode"], "quality")
            self.assertIn("Quality (Basalt)", enter_res["notice"])
            # Basalt was NEVER stopped!
            self.assertEqual(calls["stop"], [])
            self.assertEqual(calls["start"], [])

            st = orch.get_status(probe_live=False)
            self.assertEqual(st["mode"], "quality")
            self.assertTrue(st["low_spend_docker_offline_fallback"])
            self.assertIn("Docker Desktop is offline", st["low_spend_notice"])

            # Exiting Low-Spend clears notice with zero swaps
            exit_res = orch.handle_low_spend_transition(False, actor="test", wait=True)
            self.assertTrue(exit_res["ok"])
            self.assertEqual(exit_res["action"], "noop_no_restore_needed")
            self.assertFalse(exit_res["restored"])
            st_after = orch.get_status(probe_live=False)
            self.assertFalse(st_after["low_spend_docker_offline_fallback"])
            self.assertIsNone(st_after["low_spend_notice"])

    def test_low_spend_already_performance_does_not_swap_back_on_exit(self):
        with tempfile.TemporaryDirectory() as td:
            orch, calls = _make_mock_orchestrator(pathlib.Path(td), docker_online=True, initial_mode="performance")

            enter_res = orch.handle_low_spend_transition(True, actor="test", wait=True)
            self.assertEqual(enter_res["action"], "noop_already_performance")
            self.assertFalse(enter_res["swapped"])

            exit_res = orch.handle_low_spend_transition(False, actor="test", wait=True)
            self.assertEqual(exit_res["action"], "noop_no_restore_needed")
            self.assertFalse(exit_res["restored"])
            self.assertEqual(orch.get_status(probe_live=False)["mode"], "performance")
            self.assertEqual(calls["stop"], [])

    def test_manual_swap_during_low_spend_overrides_auto_restore(self):
        with tempfile.TemporaryDirectory() as td:
            orch, _ = _make_mock_orchestrator(pathlib.Path(td), docker_online=True, initial_mode="quality")
            orch.handle_low_spend_transition(True, actor="test", wait=True)
            self.assertEqual(orch.get_status(probe_live=False)["mode"], "performance")

            # Human explicitly swaps back to quality while still in Low-Spend
            orch.request_swap("quality", actor="human", actor_scope="human", wait=True)
            self.assertFalse(orch.get_status(probe_live=False)["low_spend_auto_swapped"])

            # Exiting Low-Spend does nothing
            exit_res = orch.handle_low_spend_transition(False, actor="test", wait=True)
            self.assertEqual(exit_res["action"], "noop_no_restore_needed")
            self.assertEqual(orch.get_status(probe_live=False)["mode"], "quality")

    def test_http_post_config_low_spend_triggers_swap_and_restore(self):
        with tempfile.TemporaryDirectory() as td:
            orch, _calls = _make_mock_orchestrator(pathlib.Path(td), docker_online=True, initial_mode="quality")
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                with mock.patch.object(_srv, "_get_engine_swap_orchestrator", return_value=orch):
                    # Toggle Low-Spend ON via /api/config
                    human_hdrs = {
                        "Content-Type": "application/json",
                        _srv.HUMAN_SESSION_HEADER: _srv.get_human_session_token(),
                    }
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    body = json.dumps({"low_spend_mode": True, "wait_engine_swap": True}).encode("utf-8")
                    conn.request("POST", "/api/config", body=body, headers=human_hdrs)
                    resp = conn.getresponse()
                    data_on = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(data_on["engine_mode_transition"]["action"], "auto_swapped_to_performance")
                    self.assertEqual(orch.get_status(probe_live=False)["mode"], "performance")

                    # Toggle Low-Spend OFF via /api/config -> restores Quality (Basalt)
                    body_off = json.dumps({"low_spend_mode": False, "wait_engine_swap": True}).encode("utf-8")
                    conn.request("POST", "/api/config", body=body_off, headers=human_hdrs)
                    resp_off = conn.getresponse()
                    data_off = json.loads(resp_off.read().decode("utf-8"))
                    self.assertEqual(resp_off.status, 200)
                    self.assertEqual(data_off["engine_mode_transition"]["action"], "restored_prior_mode")
                    self.assertEqual(orch.get_status(probe_live=False)["mode"], "quality")
                    conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()


class TestVLLM64kContextGuardrail(unittest.TestCase):
    """Pillar 3: 64k Context Safety Net (>48k est. ctx) in Performance Mode."""

    def test_short_brief_stays_on_local_vllm(self):
        res = _bs.evaluate_vllm_context_guardrail(
            "local-vllm",
            "Fix typo in README.md and run unit tests.",
            engine_mode="performance",
            agy_available=True,
            antigravity_quota_pct=20.0,
        )
        self.assertFalse(res["triggered"])
        self.assertEqual(res["action"], "allow")
        self.assertEqual(res["target_model"], "local-vllm")
        self.assertLessEqual(res["estimated_tokens"], 48000)

    def test_oversized_prompt_routes_to_helium_spillover(self):
        huge_brief = "Implement feature details:\n" + ("x" * 200_000)  # ~50k tokens + 4k overhead
        res = _bs.evaluate_vllm_context_guardrail(
            "local-vllm",
            huge_brief,
            engine_mode="performance",
            agy_available=True,
            antigravity_quota_pct=30.0,
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["action"], "routed_to_spillover")
        self.assertEqual(res["target_model"], "helium")
        self.assertEqual(res["spillover_reason"], _bs.SPILLOVER_REASON_VLLM_CONTEXT_GUARDRAIL)
        self.assertGreater(res["estimated_tokens"], 48000)
        self.assertIn("48k", res["warning"])

    def test_oversized_prompt_falls_through_to_openrouter_when_antigravity_exhausted(self):
        huge_brief = "A" * 200_000
        res = _bs.evaluate_vllm_context_guardrail(
            "local-vllm",
            huge_brief,
            engine_mode="performance",
            agy_available=True,
            antigravity_quota_pct=96.0,
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["action"], "routed_to_spillover")
        self.assertEqual(res["target_model"], "qwen4")
        self.assertIn("helium", res["spillover_skipped"])
        self.assertEqual(res["spillover_skip_reason"], _bs.SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED)

    def test_monolith_file_reference_triggers_while_line_range_stays_local(self):
        with tempfile.TemporaryDirectory() as td:
            cwd = pathlib.Path(td)
            monolith = cwd / "monolith_index.html"
            monolith.write_text("<div>" + ("a" * 220_000) + "</div>\n", encoding="utf-8")

            # Unbounded monolith reference -> >48k est. ctx -> spills to helium
            res_full = _bs.evaluate_vllm_context_guardrail(
                "local-vllm",
                "Refactor the dashboard layout inside monolith_index.html.",
                cwd=cwd,
                engine_mode="performance",
                agy_available=True,
                antigravity_quota_pct=15.0,
            )
            self.assertTrue(res_full["triggered"])
            self.assertEqual(res_full["action"], "routed_to_spillover")
            self.assertEqual(res_full["target_model"], "helium")
            self.assertIn("monolith_index.html", res_full["estimate"]["referenced_files"])

            # Bounded line range reference -> small slice -> stays on local-vllm
            res_slice = _bs.evaluate_vllm_context_guardrail(
                "local-vllm",
                "Update button styling in monolith_index.html:10-40.",
                cwd=cwd,
                engine_mode="performance",
                agy_available=True,
                antigravity_quota_pct=15.0,
            )
            self.assertFalse(res_slice["triggered"])
            self.assertEqual(res_slice["action"], "allow")
            self.assertEqual(res_slice["target_model"], "local-vllm")

            # Path containment: absolute or ../ file outside cwd must NEVER be stat'd
            with tempfile.TemporaryDirectory() as other_td:
                outside = pathlib.Path(other_td) / "outside_monolith.py"
                outside.write_text("x" * 220_000, encoding="utf-8")
                est_outside = _bs.estimate_pup_context_tokens(
                    f"Inspect {outside} and ../outside_monolith.py", cwd=cwd
                )
                self.assertEqual(est_outside["referenced_files"], [])
                self.assertEqual(est_outside["referenced_files_tokens"], 0)

    def test_low_spend_warns_without_paid_spillover(self):
        huge_brief = "B" * 200_000
        res = _bs.evaluate_vllm_context_guardrail(
            "local-vllm",
            huge_brief,
            engine_mode="performance",
            low_spend_active=True,
            agy_available=True,
            antigravity_quota_pct=10.0,
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["action"], "warned_low_spend")
        self.assertEqual(res["target_model"], "local-vllm")
        self.assertIn("Low-Spend", res["warning"])
        self.assertIn("VLLM 64K CONTEXT GUARDRAIL", res["prompt_prefix"])

    def test_quality_mode_basalt_256k_never_triggers_64k_guardrail(self):
        huge_brief = "C" * 200_000
        res = _bs.evaluate_vllm_context_guardrail(
            "local-basalt",
            huge_brief,
            engine_mode="quality",
            agy_available=True,
            antigravity_quota_pct=10.0,
        )
        self.assertFalse(res["triggered"])
        self.assertEqual(res["action"], "allow")
        self.assertEqual(res["target_model"], "local-basalt")

    def test_launch_run_routes_oversized_vllm_brief_to_helium(self):
        with tempfile.TemporaryDirectory() as td:
            cwd = pathlib.Path(td)
            state_file = cwd / "engine-mode-state.json"
            state_file.write_text(json.dumps({"mode": "performance", "state": "performance"}), encoding="utf-8")
            captured = {}

            def fake_resolve(model, routing_policy=None, effort="", engine_mode=None, **_kw):
                if model == "helium":
                    return {
                        "effective_model": "helium",
                        "resolved_route": "gemini-helium-high",
                        "transport": "agy_cli",
                        "billing_source": "plan",
                        "billing_label": "Antigravity Plan",
                        "fallback_level": 0,
                        "blocked": False,
                        "requires_confirmation": False,
                        "warning": "",
                    }
                return {
                    "effective_model": "local-vllm" if engine_mode == "performance" else model,
                    "resolved_route": "local-vllm" if engine_mode == "performance" else model,
                    "transport": "local_http",
                    "billing_source": "local",
                    "billing_label": "Local · $0",
                    "fallback_level": 0,
                    "blocked": False,
                    "requires_confirmation": False,
                    "warning": "",
                }

            def fake_spawn_agy(**kwargs):
                captured.update(kwargs)

            with mock.patch.dict(os.environ, {"WOLFEPACK_ENGINE_MODE_STATE_FILE": str(state_file)}), \
                 mock.patch.object(_prov, "resolve_execution_route", side_effect=fake_resolve), \
                 mock.patch.object(_bs, "_find_agy_cli_available", return_value=True), \
                 mock.patch.object(_bs, "read_antigravity_quota_snapshot", return_value={"available": True, "max_pct": 25.0, "auth_expired": False}), \
                 mock.patch.object(_srv, "_spawn_agy_run_thread", side_effect=fake_spawn_agy), \
                 mock.patch.object(_srv, "_compute_spend_guard_stale", return_value={"effective_low_spend": False, "exhausted_platforms": []}):
                status, body = _srv._execute_launch({
                    "model": "local-basalt",
                    "cwd": str(cwd),
                    "permission_mode": "acceptEdits",
                    "prompt": "Refactor everything:\n" + ("z" * 200_000),
                    "inject_session_context": False,
                })
                self.assertEqual(status, 202, body)
                self.assertEqual(body["model"], "helium")
                self.assertEqual(captured["model"], "helium")
                meta = captured["meta_updates"]
                self.assertEqual(meta["engine_mode"], "performance")
                self.assertEqual(meta["context_guardrail_action"], "routed_to_spillover")
                self.assertEqual(meta["spillover_reason"], _bs.SPILLOVER_REASON_VLLM_CONTEXT_GUARDRAIL)
                self.assertGreater(meta["estimated_context_tokens"], 48000)


if __name__ == "__main__":
    unittest.main()
