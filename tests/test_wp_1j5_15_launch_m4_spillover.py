"""Hermetic tests for P1 Bead wp-1j5.15: M4 Pro LAN Compute spillover wiring.

Covers the ``/api/runs/launch`` -> ``lan_spillover_launch`` -> ``_WarmWorker``
chain plus the fleet telemetry surfaces:

1. ``lan_spillover_launch.count_active_lan_slots`` -- live busy warm workers
   and ``*.meta.json`` records deduped by ``run_id``, dead-PID entries skipped.
2. ``lan_spillover_launch.try_select_lan_spillover`` -- sanitized selection
   (never a raw bearer token), the <= 2 slot cap, workload blocking, the
   circuit breaker and registry-path resolution.
3. ``build_lan_m4_worker_env`` / ``build_lan_spillover_seed_meta`` -- strict
   post-scrub env injection, fail-closed URL re-validation and zero-secret
   meta/settings payloads.
4. ``server._execute_launch`` warm branch -- cap full + healthy M4 routes the
   Pup to ``lan-m4`` with full telemetry; a second Pup sees 1/2; a third
   spills to helium; blocked workloads and unreachable nodes bypass the M4;
   drain + disabled spillover keeps the legacy 409.
5. ``_WarmWorker.start()`` -- the LAN node spawns the CLI directly (no CCR
   wrapper), the subprocess env carries the bearer only in memory, and the
   Gate0 settings file on disk holds exactly the two safe keys.
6. ``remote_nodes_routes`` -- ``/api/remote-nodes`` node payloads and
   ``build_fleet_lan_summary`` report exact ``active_slots`` /
   ``available_slots``, degrading gracefully without a server handle.
7. ``js/lan-compute-nodes.js`` -- ``node --check`` plus a DOM-shim render test
   for the live ``N/M slots · active/idle · LAN`` fleet pills.

Hermeticity: ``tests/_isolation.py`` sandbox + per-test temp dirs, an explicit
temp registry for every selection, injected probe fns (zero live network), and
``WOLFEPACK_LAN_M4_TOKEN`` popped from ``os.environ`` by default. The bearer
secret value is asserted absent from every meta file, settings file, response
body and sanitized dict.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import basalt_slots as _bs  # noqa: E402
import lan_spillover_launch as _lsl  # noqa: E402
import providers as _providers  # noqa: E402
import remote_basalt_adapter as rba  # noqa: E402
import remote_node_registry as rnr  # noqa: E402
import remote_nodes_routes as routes  # noqa: E402
import server as _srv  # noqa: E402

# --- fixtures ------------------------------------------------------------------

#: The bearer secret value: asserted ABSENT from every persisted/serialized surface.
SECRET = "wp1j515-lan-m4-super-secret-token-VALUE"

M4_NODE_ID = "m4-pro-48g"
M4_LABEL = "MacBook Pro M4 Pro 48GB"
M4_BASE_URL = "http://100.88.12.34:8086"
TOKEN_ENV_NAME = "WOLFEPACK_LAN_M4_TOKEN"

CAP_ENV_KEYS = (
    "WOLFE_LOCAL_BASALT_MAX_CONCURRENT",
    "LOCAL_BASALT_MAX_CONCURRENT_PUPS",
    "WOLFE_LOCAL_BASALT_MAX_BUILDERS",
    "WOLFE_LOCAL_BASALT_MAX_REVIEWERS",
    "WOLFEPACK_FLEET_POLICY_FILE",
    "WOLFEPACK_BASALT_URL",
)

CAP_CFG = {
    "max_concurrent": 4,
    "allow_openrouter_spillover": True,
    "spillover_model": "qwen4",
    "spillover_chain": ["qwen4", "deepseek", "glm"],
    "source": "default",
}

_BASALT_ROUTE = {
    "blocked": False,
    "requires_confirmation": False,
    "effective_model": "local-basalt",
    "resolved_route": "basalt/qwen4-35b-a3b",
    "transport": "local_http",
    "billing_source": "local",
    "billing_label": "Local Basalt",
    "fallback_level": 0,
    "warning": "",
}
_QWEN_ROUTE = {
    "blocked": False,
    "requires_confirmation": False,
    "effective_model": "qwen4",
    "resolved_route": "OpenRouter/qwen/qwen4-35b-a3b",
    "transport": "openrouter_ccr",
    "billing_source": "openrouter",
    "billing_label": "OpenRouter",
    "fallback_level": 1,
    "warning": "",
}
_BLOCKED_QWEN_ROUTE = {
    "blocked": True,
    "reason": "OpenRouter gateway is down and no qwen4 route is configured.",
    "effective_model": "qwen4",
    "resolved_route": None,
    "transport": None,
}

FOREIGN_PIDS = (999991, 999992, 999993)


def _write_registry(tmp_dir, nodes):
    directory = pathlib.Path(tmp_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "remote-nodes.json"
    path.write_text(json.dumps({"version": 1, "nodes": nodes}), encoding="utf-8", newline="\n")
    return path


def _m4_node(**overrides):
    node = {
        "node_id": M4_NODE_ID,
        "label": M4_LABEL,
        "node_class": "lan_compute",
        "base_url": M4_BASE_URL,
        "engine": "llama-cpp",
        "max_slots": 2,
        "context_ceiling": 65536,
        "credential_env_ref": TOKEN_ENV_NAME,
        "enabled": True,
    }
    node.update(overrides)
    return node


def _sanitized_lan_target(**overrides):
    """The exact sanitized shape ``try_select_lan_spillover`` returns when selected."""
    target = {
        "selected": True,
        "node_id": M4_NODE_ID,
        "label": M4_LABEL,
        "base_url": M4_BASE_URL,
        "model": _lsl.LAN_M4_MODEL_ALIAS,
        "auth_token_env": TOKEN_ENV_NAME,
        "max_slots": 2,
        "active_slots": 0,
        "reason": "lan_compute_selected",
        "detail": "selected m4-pro-48g (0/2 slots)",
        "fallback": None,
    }
    target.update(overrides)
    return target


def _ok_probe(*args, **kwargs):
    return True, ""


class _FakeWorker:
    def __init__(self, *, alive=True, busy=True, model=_lsl.LAN_M4_MODEL_ALIAS,
                 run_id="", node_id=""):
        self._alive = alive
        self.busy = busy
        self.model = model
        self.run_id = run_id
        self.lan_node_id = node_id

    def is_alive(self):
        return self._alive


class _BrokenWorker:
    def is_alive(self):
        raise RuntimeError("worker attrs are gone")


class _BrokenPool:
    @property
    def _workers(self):
        raise RuntimeError("boom")


# ---------------------------------------------------------------------------
# Isolation base
# ---------------------------------------------------------------------------


class LanSpilloverIsolationCase(unittest.TestCase):
    """Temp home + cleared cap env + LAN token popped + per-test temp registry."""

    def setUp(self):
        rba.reset_lan_circuit_breaker()
        self.addCleanup(rba.reset_lan_circuit_breaker)

        self._home_tmp = tempfile.TemporaryDirectory(prefix="lan-spill-home-")
        self.addCleanup(self._home_tmp.cleanup)
        home = pathlib.Path(self._home_tmp.name)
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        home_patch = mock.patch.object(pathlib.Path, "home", staticmethod(lambda: home))
        home_patch.start()
        self.addCleanup(home_patch.stop)

        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(TOKEN_ENV_NAME, None)
        for key in CAP_ENV_KEYS:
            os.environ[key] = ""

        self._tmp = tempfile.TemporaryDirectory(prefix="lan-spill-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = pathlib.Path(self._tmp.name)
        self.registry_path = _write_registry(self.tmp_dir / "reg", [_m4_node()])
        self.empty_registry_path = _write_registry(self.tmp_dir / "reg-empty", [])

    def _tmp_subdir(self, name):
        path = self.tmp_dir / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _runs_dir(self):
        runs_dir = self._tmp_subdir("runs")
        patcher = mock.patch.object(_srv, "RUNS_DIR", runs_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        return runs_dir

    def _slots_dir(self, runs_dir):
        return runs_dir / _bs.SLOTS_DIRNAME

    def _hold_slots(self, runs_dir, count, prefix="held", cap=4):
        leases = []
        for i in range(count):
            lease, _active, acquired = _bs.acquire_slot(runs_dir, f"{prefix}-{i}", cap=cap)
            self.assertTrue(acquired, f"could not pre-hold slot {i + 1}")
            self.assertIsNotNone(lease)
            leases.append(lease)
        self.addCleanup(lambda: [lease.release() for lease in leases])
        return leases

    def _write_meta(self, runs_dir, run_id, **fields):
        meta = {"run_id": run_id, "status": "running", "pid": None}
        meta.update(fields)
        path = runs_dir / f"{run_id}.meta.json"
        path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
        return path

    def _read_meta(self, runs_dir, run_id):
        path = runs_dir / f"{run_id}.meta.json"
        self.assertTrue(path.is_file(), f"{path} was never written")
        return json.loads(path.read_text(encoding="utf-8"))

    def _with_lan_token(self, value=SECRET):
        patcher = mock.patch.dict(os.environ, {TOKEN_ENV_NAME: value})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_no_secret_under(self, directory):
        for path in sorted(pathlib.Path(directory).rglob("*")):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            self.assertNotIn(SECRET, text, f"{path} leaked the bearer token")


# ---------------------------------------------------------------------------
# Group 1: counting live lan-m4 slots
# ---------------------------------------------------------------------------


class TestCountActiveLanSlots(LanSpilloverIsolationCase):

    def test_empty_inputs_report_zero(self):
        self.assertEqual(_lsl.count_active_lan_slots(), {"__total__": 0})
        self.assertEqual(_lsl.count_active_lan_slots(None, warm_workers=None), {"__total__": 0})

    def test_warm_workers_are_filtered_and_deduped_by_run_id(self):
        pool = types.SimpleNamespace(_workers={
            "w1": _FakeWorker(run_id="run-1", node_id="M4-PRO-48G"),  # uppercase -> lowered
            "w2": _FakeWorker(model="qwen4", run_id="run-2", node_id="other"),
            "w3": _FakeWorker(busy=False, run_id="run-3", node_id="other"),
            "w4": _FakeWorker(alive=False, run_id="run-4", node_id="other"),
            "w5": _FakeWorker(model="lan-m4/qwen4-35b-a3b", run_id="run-1", node_id="other"),
            "w6": _FakeWorker(run_id="", node_id=""),  # no node attribution, counts total
        })
        counts = _lsl.count_active_lan_slots(None, warm_workers=pool)
        self.assertEqual(counts, {"__total__": 2, "m4-pro-48g": 1})

    def test_meta_scan_skips_stopped_dead_pid_and_foreign_models(self):
        runs_dir = self._runs_dir()
        live_pid = os.getpid()
        self._write_meta(runs_dir, "run-a", model="lan-m4", lan_node_id="n1")
        self._write_meta(runs_dir, "run-b", model="", resolved_model="lan-m4/qwen4-35b-a3b",
                         lan_node_id="n1")
        self._write_meta(runs_dir, "run-c", model="lan-m4", status="done", lan_node_id="n1")
        self._write_meta(runs_dir, "run-d", model="lan-m4", pid=FOREIGN_PIDS[0], lan_node_id="n1")
        self._write_meta(runs_dir, "run-e", model="lan-m4", pid=live_pid, lan_node_id="n2")
        self._write_meta(runs_dir, "run-g", model="qwen4", lan_node_id="n1")
        (runs_dir / "run-f.meta.json").write_text("{ not json", encoding="utf-8", newline="\n")
        counts = _lsl.count_active_lan_slots(runs_dir, warm_workers=None)
        self.assertEqual(counts, {"__total__": 3, "n1": 2, "n2": 1})

    def test_warm_worker_dedupes_against_the_meta_of_the_same_run(self):
        runs_dir = self._runs_dir()
        self._write_meta(runs_dir, "run-x", model="lan-m4", lan_node_id="n1")
        pool = types.SimpleNamespace(_workers={"w1": _FakeWorker(run_id="run-x", node_id="n9")})
        counts = _lsl.count_active_lan_slots(runs_dir, warm_workers=pool)
        self.assertEqual(counts, {"__total__": 1, "n9": 1})

    def test_broken_workers_and_pools_never_raise(self):
        pool = types.SimpleNamespace(_workers={"bad": _BrokenWorker()})
        self.assertEqual(_lsl.count_active_lan_slots(None, warm_workers=pool), {"__total__": 0})
        self.assertEqual(_lsl.count_active_lan_slots(None, warm_workers=types.SimpleNamespace(_workers=5)),
                         {"__total__": 0})
        self.assertEqual(_lsl.count_active_lan_slots(None, warm_workers="not-a-pool"),
                         {"__total__": 0})


# ---------------------------------------------------------------------------
# Group 2: sanitized selection
# ---------------------------------------------------------------------------


class TestTrySelectLanSpillover(LanSpilloverIsolationCase):

    def test_selected_result_is_sanitized_and_never_carries_the_token(self):
        self._with_lan_token()
        probe_calls = []

        def probe(url, **kwargs):
            probe_calls.append((url, kwargs.get("auth_token"), kwargs.get("timeout_s")))
            return True, ""

        res = _lsl.try_select_lan_spillover(
            role="pup", label="docs-helper", registry_path=self.registry_path, probe_fn=probe,
        )
        self.assertTrue(res["selected"])
        self.assertEqual(res["reason"], "lan_compute_selected")
        self.assertEqual(res["node_id"], M4_NODE_ID)
        self.assertEqual(res["label"], M4_LABEL)
        self.assertEqual(res["base_url"], M4_BASE_URL)
        self.assertEqual(res["model"], "lan-m4")
        self.assertEqual(res["auth_token_env"], TOKEN_ENV_NAME)
        self.assertEqual(res["max_slots"], 2)
        self.assertEqual(res["active_slots"], 0)
        self.assertIsNone(res["fallback"])
        # Sanitization: no raw bearer anywhere in the returned dict.
        self.assertNotIn("bearer_token", res)
        self.assertNotIn("token_fingerprint", res)
        self.assertNotIn(SECRET, json.dumps(res))
        # The probe did receive the token (in memory) with the <= 2s timeout.
        self.assertEqual(probe_calls, [(M4_BASE_URL, SECRET, probe_calls[0][2])])
        self.assertLessEqual(probe_calls[0][2], 2.0)

    def test_selection_without_a_token_env_still_succeeds(self):
        res = _lsl.try_select_lan_spillover(
            role="pup", label="ui-polish", registry_path=self.registry_path, probe_fn=_ok_probe,
        )
        self.assertTrue(res["selected"])
        self.assertEqual(res["auth_token_env"], TOKEN_ENV_NAME)
        self.assertNotIn(SECRET, json.dumps(res))

    def test_slot_cap_two_counts_metas_from_runs_dir(self):
        runs_dir = self._runs_dir()
        self._write_meta(runs_dir, "lan-1", model="lan-m4", lan_node_id=M4_NODE_ID)
        res = _lsl.try_select_lan_spillover(
            runs_dir=runs_dir, label="ui-polish", registry_path=self.registry_path,
            probe_fn=_ok_probe,
        )
        self.assertTrue(res["selected"])
        self.assertEqual(res["active_slots"], 1)

        self._write_meta(runs_dir, "lan-2", model="lan-m4", lan_node_id=M4_NODE_ID)
        res_full = _lsl.try_select_lan_spillover(
            runs_dir=runs_dir, label="ui-polish", registry_path=self.registry_path,
            probe_fn=_ok_probe,
        )
        self.assertFalse(res_full["selected"])
        self.assertEqual(res_full["reason"], "lan_slots_full")
        self.assertEqual(res_full["fallback"], "helium")

    def test_blocked_workloads_never_reach_the_probe(self):
        def screaming_probe(*a, **kw):
            raise AssertionError("probe must not run for a blocked workload")

        for kwargs in (
            {"priority": "P0"},
            {"label": "security-audit"},
            {"label": "billing-webhook"},
            {"workload_class": "security"},
        ):
            with self.subTest(kwargs=kwargs):
                res = _lsl.try_select_lan_spillover(
                    role="pup", registry_path=self.registry_path, probe_fn=screaming_probe,
                    **kwargs,
                )
                self.assertFalse(res["selected"])
                self.assertEqual(res["reason"], "workload_blocked")
                self.assertEqual(res["fallback"], "helium")

    def test_circuit_opens_after_two_probe_failures(self):
        calls = []

        def failing(*a, **kw):
            calls.append(1)
            return False, "connection timed out"

        first = _lsl.try_select_lan_spillover(
            label="docs", registry_path=self.registry_path, probe_fn=failing)
        second = _lsl.try_select_lan_spillover(
            label="docs", registry_path=self.registry_path, probe_fn=failing)
        self.assertFalse(first["selected"])
        self.assertEqual(first["reason"], "lan_unreachable")
        self.assertFalse(second["selected"])
        self.assertEqual(second["reason"], "lan_circuit_open")
        self.assertEqual(second["fallback"], "helium")
        self.assertEqual(len(calls), 2)

    def test_registry_path_resolution_precedence(self):
        # Explicit path beats the env var.
        with mock.patch.dict(os.environ, {"WOLFEPACK_REMOTE_NODES_PATH": str(self.empty_registry_path)}):
            res = _lsl.try_select_lan_spillover(
                label="docs", registry_path=self.registry_path, probe_fn=_ok_probe)
            self.assertTrue(res["selected"])
            # No explicit path: the env var is used.
            res_env = _lsl.try_select_lan_spillover(label="docs", probe_fn=_ok_probe)
            self.assertFalse(res_env["selected"])
            self.assertEqual(res_env["reason"], "no_enabled_lan_node")

    def test_missing_registry_is_a_clean_no_node_fallthrough(self):
        res = _lsl.try_select_lan_spillover(
            label="docs", registry_path=self.tmp_dir / "does-not-exist.json", probe_fn=_ok_probe)
        self.assertFalse(res["selected"])
        self.assertEqual(res["fallback"], "helium")
        self.assertIn(res["reason"], ("no_enabled_lan_node", "lan_spillover_error"))

    def test_resolver_exception_is_caught_and_sanitized(self):
        with mock.patch.object(
            _providers, "resolve_lan_compute_spillover",
            side_effect=RuntimeError("boom"),
        ):
            res = _lsl.try_select_lan_spillover(
                label="docs", registry_path=self.registry_path, probe_fn=_ok_probe)
        self.assertFalse(res["selected"])
        self.assertEqual(res["reason"], "lan_spillover_error")
        self.assertEqual(res["detail"], "boom")
        self.assertEqual(res["fallback"], "helium")
        self.assertEqual(res["model"], "lan-m4")


# ---------------------------------------------------------------------------
# Group 3: env injection + seed meta builders
# ---------------------------------------------------------------------------


class TestBuilderHelpers(LanSpilloverIsolationCase):

    def test_build_env_is_strictly_post_scrub_and_never_mutates_input(self):
        env = {
            "PATH": "x",
            "anthropic_base_url": "https://api.anthropic.com",  # hostile casing
            "ANTHROPIC_AUTH_TOKEN": "host-token",
            "ANTHROPIC_API_KEY": "host-key",
            "CCR_CLAUDE_CODE_MODEL": "host-model",
            "CODEXL_CLAUDE_CODE_MODEL": "host-model2",
        }
        snapshot = dict(env)
        worker_env, settings_env = _lsl.build_lan_m4_worker_env(
            env, _sanitized_lan_target(), host_environ={},
        )
        self.assertEqual(env, snapshot, "the caller's env must never be mutated")
        # Every casing of the replaced keys is gone; the LAN values are in.
        self.assertNotIn("anthropic_base_url", worker_env)
        self.assertEqual(worker_env["ANTHROPIC_BASE_URL"], M4_BASE_URL)
        self.assertEqual(worker_env["ANTHROPIC_AUTH_TOKEN"], _lsl.LAN_TOKEN_FALLBACK)
        self.assertEqual(worker_env["ANTHROPIC_API_KEY"], _lsl.LAN_TOKEN_FALLBACK)
        self.assertEqual(worker_env["ANTHROPIC_MODEL"], "lan-m4")
        self.assertEqual(worker_env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "lan-m4")
        self.assertEqual(worker_env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "lan-m4")
        self.assertEqual(worker_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "lan-m4")
        self.assertNotIn("CCR_CLAUDE_CODE_MODEL", worker_env)
        self.assertNotIn("CODEXL_CLAUDE_CODE_MODEL", worker_env)
        # Settings-safe env: exactly the two disk-safe keys, zero secrets.
        self.assertEqual(
            settings_env,
            {"ANTHROPIC_MODEL": "lan-m4", "ANTHROPIC_BASE_URL": M4_BASE_URL},
        )

    def test_build_env_reads_the_token_only_by_validated_env_name(self):
        worker_env, _ = _lsl.build_lan_m4_worker_env(
            {}, _sanitized_lan_target(), host_environ={TOKEN_ENV_NAME: SECRET})
        self.assertEqual(worker_env["ANTHROPIC_AUTH_TOKEN"], SECRET)
        self.assertEqual(worker_env["ANTHROPIC_API_KEY"], SECRET)
        # An invalid env-var name never indexes the host env: local fallback.
        worker_env2, _ = _lsl.build_lan_m4_worker_env(
            {}, _sanitized_lan_target(auth_token_env="bad name!"),
            host_environ={TOKEN_ENV_NAME: SECRET, "bad name!": SECRET})
        self.assertEqual(worker_env2["ANTHROPIC_AUTH_TOKEN"], _lsl.LAN_TOKEN_FALLBACK)
        # A missing token also falls back.
        worker_env3, _ = _lsl.build_lan_m4_worker_env(
            {}, _sanitized_lan_target(), host_environ={})
        self.assertEqual(worker_env3["ANTHROPIC_AUTH_TOKEN"], _lsl.LAN_TOKEN_FALLBACK)

    def test_build_env_fails_closed_on_a_public_url(self):
        with self.assertRaises(rnr.RemoteNodeUrlError):
            _lsl.build_lan_m4_worker_env(
                {}, _sanitized_lan_target(base_url="http://8.8.8.8:8086"))
        with self.assertRaises(rnr.RemoteNodeUrlError):
            _lsl.build_lan_m4_worker_env({}, _sanitized_lan_target(base_url=""))

    def test_seed_meta_shape_is_secret_free(self):
        fields = _lsl.build_lan_spillover_seed_meta(
            lan_target=_sanitized_lan_target(),
            spillover_from="local-basalt",
            active_at_launch=4,
            cap=4,
            reason="local_basalt_offline",
        )
        self.assertEqual(fields["model"], "lan-m4")
        self.assertEqual(fields["resolved_model"], _lsl.LAN_M4_RESOLVED_MODEL)
        self.assertEqual(fields["transport"], "lan_http")
        self.assertEqual(fields["billing_source"], "local")
        self.assertEqual(fields["billing_label"], "LAN Compute (%s)" % M4_LABEL)
        self.assertEqual(fields["fallback_level"], 1)
        self.assertEqual(fields["lan_node_id"], M4_NODE_ID)
        self.assertEqual(fields["lan_node_label"], M4_LABEL)
        self.assertEqual(fields["lan_node_base_url"], M4_BASE_URL)
        self.assertIn(
            "[lan-m4-spillover] 4/4 local slots in use; spilled over local-basalt -> lan-m4",
            fields["fallback_notice"])
        self.assertEqual(fields["spillover_from"], "local-basalt")
        self.assertEqual(fields["spillover_to"], "lan-m4")
        self.assertEqual(fields["spillover_reason"], "local_basalt_offline")
        self.assertEqual(fields["local_basalt_active_at_launch"], 4)
        self.assertEqual(fields["local_basalt_cap"], 4)
        self.assertEqual(fields["spillover_chain_attempted"], ["lan-m4"])
        self.assertNotIn(SECRET, json.dumps(fields))

        # Defaults: cap-reached reason and the lan-m4 leg as the attempted chain.
        defaults = _lsl.build_lan_spillover_seed_meta(lan_target=_sanitized_lan_target())
        self.assertEqual(defaults["spillover_reason"], _bs.SPILLOVER_REASON_CAP_REACHED)
        self.assertEqual(defaults["spillover_chain_attempted"], ["lan-m4"])

        custom_chain = _lsl.build_lan_spillover_seed_meta(
            lan_target=_sanitized_lan_target(), chain_attempted=["lan-m4", "helium"])
        self.assertEqual(custom_chain["spillover_chain_attempted"], ["lan-m4", "helium"])


# ---------------------------------------------------------------------------
# Group 4: _execute_launch warm branch wiring
# ---------------------------------------------------------------------------


class TestExecuteLaunchLanM4Spillover(LanSpilloverIsolationCase):

    def _payload(self, cwd, **overrides):
        payload = {
            "model": "local-basalt",
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "effort": "medium",
            "label": "basalt cap pup",
            "prompt": "Do the bounded thing.",
            "tier": "pup",
            "role": "pup",
            "notify_parent_on_done": False,
            "inject_session_context": False,
        }
        payload.update(overrides)
        return payload

    def _launch(self, runs_dir, *, cap_cfg=None, routes, registry_path=None,
                probe_fn=None, payload_overrides=None, pool=None,
                acquire_detailed=None, try_select=None):
        """Run ``_execute_launch`` with every external dependency mocked out."""
        if pool is None:
            pool = mock.Mock(_workers={})
        reg_path = str(registry_path if registry_path is not None else self.registry_path)
        probe = probe_fn if probe_fn is not None else _ok_probe
        route_mock = mock.Mock(side_effect=list(routes))
        send_mock = pool.send_message
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                _srv, "_find_claude_exe", return_value="C:/fake/claude.exe"))
            stack.enter_context(mock.patch.object(_srv, "_compute_spend_guard", return_value={
                "failover_policy": {},
                "effective_low_spend": False,
                "maintenance_mode": False,
            }))
            stack.enter_context(mock.patch.object(_srv, "_read_wolfeden_config", return_value={
                "warm_sessions_enabled": True,
                "routing_policy": None,
            }))
            stack.enter_context(mock.patch.object(
                _srv, "_capture_turn_checkpoint_safe", return_value=None))
            stack.enter_context(mock.patch.object(_srv, "_record_launch_event", return_value=None))
            stack.enter_context(mock.patch.object(_srv, "_OBSERVED_RUNNING_CHILDREN", set()))
            stack.enter_context(mock.patch.object(
                _srv._thread_rotation, "inject_session_start_context",
                side_effect=lambda text, **kwargs: text,
            ))
            stack.enter_context(mock.patch.object(
                _providers, "resolve_execution_route", route_mock))
            stack.enter_context(mock.patch.object(
                _bs, "read_local_basalt_cap_config",
                return_value=dict(cap_cfg if cap_cfg is not None else CAP_CFG),
            ))
            if acquire_detailed is not None:
                stack.enter_context(mock.patch.object(
                    _bs, "acquire_slot_detailed", side_effect=acquire_detailed))
            if try_select is not None:
                stack.enter_context(mock.patch.object(
                    _lsl, "try_select_lan_spillover", try_select))
            stack.enter_context(mock.patch.object(_srv, "_WARM_POOL", pool))
            stack.enter_context(mock.patch.object(
                _srv, "_lan_spillover_registry_path", reg_path))
            stack.enter_context(mock.patch.object(
                _srv, "_lan_spillover_probe_fn", probe))
            status, body = _srv._execute_launch(
                self._payload(runs_dir, **(payload_overrides or {})))
        return status, body, send_mock, route_mock

    def test_under_cap_no_m4_attempt_and_no_lan_target(self):
        runs_dir = self._runs_dir()
        spy = mock.Mock(return_value=_sanitized_lan_target())
        status, body, send, _routes = self._launch(
            runs_dir, routes=[_BASALT_ROUTE], try_select=spy)
        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "local-basalt")
        spy.assert_not_called()
        self.assertIsNone(send.call_args.kwargs["lan_target"])

    def test_cap_full_routes_to_lan_m4_with_full_telemetry_and_zero_token_on_disk(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)
        self._with_lan_token()

        status, body, send, route_mock = self._launch(runs_dir, routes=[_BASALT_ROUTE])

        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "lan-m4")
        self.assertEqual(body["preflight"]["transport"], "lan_http")
        self.assertEqual(body["preflight"]["billing_source"], "local")
        self.assertEqual(body["preflight"]["fallback_level"], 1)
        self.assertNotIn(SECRET, json.dumps(body))
        # Exactly one route resolution: the M4 leg replaced the OpenRouter spill.
        self.assertEqual(route_mock.call_count, 1)

        run_id = body["run_id"]
        send.assert_called_once()
        kwargs = send.call_args.kwargs
        self.assertEqual(kwargs["model"], "lan-m4")
        self.assertIsNone(kwargs["basalt_slot_lease"])
        lan_target = kwargs["lan_target"]
        self.assertIsInstance(lan_target, dict)
        self.assertEqual(lan_target["node_id"], M4_NODE_ID)
        self.assertNotIn("bearer_token", lan_target)
        self.assertNotIn(SECRET, json.dumps(lan_target))

        meta = self._read_meta(runs_dir, run_id)
        self.assertEqual(meta["model"], "lan-m4")
        self.assertEqual(meta["resolved_model"], _lsl.LAN_M4_RESOLVED_MODEL)
        self.assertEqual(meta["transport"], "lan_http")
        self.assertEqual(meta["billing_source"], "local")
        self.assertEqual(meta["billing_label"], "LAN Compute (%s)" % M4_LABEL)
        self.assertEqual(meta["fallback_level"], 1)
        self.assertEqual(meta["lan_node_id"], M4_NODE_ID)
        self.assertEqual(meta["lan_node_label"], M4_LABEL)
        self.assertEqual(meta["lan_node_base_url"], M4_BASE_URL)
        self.assertIn("[lan-m4-spillover]", meta["fallback_notice"])
        self.assertIn("4/4", meta["fallback_notice"])
        self.assertIn("local-basalt -> lan-m4", meta["fallback_notice"])
        self.assertEqual(meta["spillover_from"], "local-basalt")
        self.assertEqual(meta["spillover_to"], "lan-m4")
        self.assertEqual(meta["spillover_reason"], _bs.SPILLOVER_REASON_CAP_REACHED)
        self.assertEqual(meta["local_basalt_active_at_launch"], 4)
        self.assertEqual(meta["local_basalt_cap"], 4)
        self.assertEqual(meta["spillover_chain_attempted"], ["lan-m4"])
        self.assertEqual(meta["status"], "running")

        # Zero token on disk anywhere under runs_dir, and no oversubscribed slot.
        self._assert_no_secret_under(runs_dir)
        locks = list(self._slots_dir(runs_dir).glob("slot-*.lock"))
        self.assertEqual(len(locks), 4, "the M4 spillover must not oversubscribe the local cap")

    def test_second_pup_sees_one_of_two_active_slots_and_still_lands_on_m4(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)

        s1, b1, _send1, _r1 = self._launch(runs_dir, routes=[_BASALT_ROUTE])
        self.assertEqual(s1, 202, b1)
        counts = _lsl.count_active_lan_slots(runs_dir, warm_workers=None)
        self.assertEqual(counts, {"__total__": 1, M4_NODE_ID: 1})

        s2, b2, _send2, _r2 = self._launch(runs_dir, routes=[_BASALT_ROUTE])
        self.assertEqual(s2, 202, b2)
        self.assertEqual(b2["model"], "lan-m4")
        counts = _lsl.count_active_lan_slots(runs_dir, warm_workers=None)
        self.assertEqual(counts, {"__total__": 2, M4_NODE_ID: 2})
        self.assertEqual(self._read_meta(runs_dir, b2["run_id"])["lan_node_id"], M4_NODE_ID)

    def test_third_pup_spills_to_helium_when_m4_slots_are_full(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)
        for _ in range(2):
            status, body, _send, _routes = self._launch(runs_dir, routes=[_BASALT_ROUTE])
            self.assertEqual(status, 202, body)
            self.assertEqual(body["model"], "lan-m4")

        status, body, send, route_mock = self._launch(
            runs_dir, routes=[_BASALT_ROUTE, _QWEN_ROUTE])
        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "qwen4")
        self.assertEqual(route_mock.call_count, 2)
        meta = self._read_meta(runs_dir, body["run_id"])
        self.assertEqual(meta["spillover_to"], "qwen4")
        self.assertEqual(meta["transport"], "openrouter_ccr")
        self.assertNotIn("lan_node_id", meta)
        self.assertIn("[local-basalt-cap]", meta["fallback_notice"])
        self.assertIsNone(send.call_args.kwargs["lan_target"])

    def test_blocked_workload_bypasses_m4_and_spills_to_helium(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)

        def screaming_probe(*a, **kw):
            raise AssertionError("probe must not run for a blocked workload")

        for overrides in ({"label": "security-audit"},
                          {"priority": "P0"},
                          {"workload_class": "security"}):
            with self.subTest(overrides=overrides):
                status, body, _send, route_mock = self._launch(
                    runs_dir, routes=[_BASALT_ROUTE, _QWEN_ROUTE],
                    probe_fn=screaming_probe, payload_overrides=overrides)
                self.assertEqual(status, 202, body)
                self.assertEqual(body["model"], "qwen4")
                meta = self._read_meta(runs_dir, body["run_id"])
                self.assertEqual(meta["spillover_to"], "qwen4")
                self.assertNotIn("lan_node_id", meta)

    def test_unreachable_m4_skips_to_helium_then_the_circuit_opens(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)
        calls = []

        def failing(*a, **kw):
            calls.append(1)
            return False, "connection timed out"

        s1, b1, _send1, _r1 = self._launch(
            runs_dir, routes=[_BASALT_ROUTE, _QWEN_ROUTE], probe_fn=failing)
        self.assertEqual(s1, 202, b1)
        self.assertEqual(b1["model"], "qwen4")
        s2, b2, _send2, _r2 = self._launch(
            runs_dir, routes=[_BASALT_ROUTE, _QWEN_ROUTE], probe_fn=failing)
        self.assertEqual(s2, 202, b2)
        self.assertEqual(b2["model"], "qwen4")
        # One probe per launch; the second failure opened the circuit for the
        # *next* Pup (asserted directly at module level in TestTrySelect...).
        self.assertEqual(len(calls), 2)
        self.assertNotIn("lan_node_id", self._read_meta(runs_dir, b2["run_id"]))

    def test_draining_with_spillover_disabled_keeps_the_legacy_409(self):
        runs_dir = self._runs_dir()
        cap_cfg = dict(CAP_CFG, allow_openrouter_spillover=False)

        def drain_denied(*a, **kw):
            return {
                "lease": None,
                "active_total": 4,
                "acquired": False,
                "denied_reason": _bs.SPILLOVER_REASON_ENGINE_SWAP_DRAINING,
                "swap_hold": None,
            }

        banned = mock.Mock(side_effect=AssertionError("M4 must not be attempted while draining"))
        status, body, send, route_mock = self._launch(
            runs_dir, cap_cfg=cap_cfg, routes=[_BASALT_ROUTE],
            acquire_detailed=drain_denied, try_select=banned)
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], _bs.SPILLOVER_REASON_ENGINE_SWAP_DRAINING)
        self.assertEqual(body["local_basalt_active_at_launch"], 4)
        send.assert_not_called()
        self.assertEqual(route_mock.call_count, 1)
        self.assertEqual(list(runs_dir.glob("*.meta.json")), [])

    def test_draining_with_spillover_enabled_still_offers_m4(self):
        runs_dir = self._runs_dir()

        def drain_denied(*a, **kw):
            return {
                "lease": None,
                "active_total": 4,
                "acquired": False,
                "denied_reason": _bs.SPILLOVER_REASON_ENGINE_SWAP_DRAINING,
                "swap_hold": None,
            }

        spy = mock.Mock(return_value=_sanitized_lan_target())
        status, body, send, _routes = self._launch(
            runs_dir, routes=[_BASALT_ROUTE],
            acquire_detailed=drain_denied, try_select=spy)
        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "lan-m4")
        spy.assert_called_once()
        meta = self._read_meta(runs_dir, body["run_id"])
        self.assertEqual(meta["spillover_reason"], _bs.SPILLOVER_REASON_ENGINE_SWAP_DRAINING)
        self.assertEqual(send.call_args.kwargs["lan_target"]["node_id"], M4_NODE_ID)

    def test_cap_full_with_openrouter_disabled_routes_to_a_healthy_m4(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)
        cap_cfg = dict(CAP_CFG, allow_openrouter_spillover=False)

        status, body, _send, route_mock = self._launch(
            runs_dir, cap_cfg=cap_cfg, routes=[_BASALT_ROUTE])
        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "lan-m4")
        self.assertEqual(route_mock.call_count, 1)
        meta = self._read_meta(runs_dir, body["run_id"])
        self.assertEqual(meta["spillover_reason"], _bs.SPILLOVER_REASON_CAP_REACHED)
        self.assertEqual(meta["billing_source"], "local")

    def test_without_a_lan_node_the_legacy_409_paths_are_unchanged(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)
        missing = self.tmp_dir / "no-registry.json"

        # Blocked OpenRouter spill -> legacy 409.
        status, body, send, _routes = self._launch(
            runs_dir, routes=[_BASALT_ROUTE, _BLOCKED_QWEN_ROUTE], registry_path=missing)
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "local_basalt_spillover_unavailable")
        send.assert_not_called()

        # Disabled spill -> legacy cap 409.
        cap_cfg = dict(CAP_CFG, allow_openrouter_spillover=False)
        status2, body2, send2, _routes2 = self._launch(
            runs_dir, cap_cfg=cap_cfg, routes=[_BASALT_ROUTE], registry_path=missing)
        self.assertEqual(status2, 409)
        self.assertEqual(body2["code"], _bs.SPILLOVER_REASON_CAP_REACHED)
        self.assertNotIn("spillover_to", body2)
        send2.assert_not_called()
        self.assertEqual(list(runs_dir.glob("*.meta.json")), [])


# ---------------------------------------------------------------------------
# Group 5: _WarmWorker LAN spawn
# ---------------------------------------------------------------------------


HOSTILE_ENV = {
    "WOLFEDEN_TIER": "pup",
    "WOLFEDEN_PROJECT_ID": "proj-1",
    "PATH": "C:/Windows/System32",
    "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
    "ANTHROPIC_AUTH_TOKEN": "host-anthropic-secret",
    "ANTHROPIC_API_KEY": "host-api-secret",
    "OPENROUTER_API_KEY": "host-or-secret",
    "CCR_CLAUDE_CODE_MODEL": "host-model",
    "CODEXL_CLAUDE_CODE_MODEL": "host-model2",
}
HOSTILE_SECRETS = ("host-anthropic-secret", "host-api-secret", "host-or-secret")


class TestWarmWorkerLanStart(LanSpilloverIsolationCase):

    def _worker(self, cwd, *, model="lan-m4", lan_target=None):
        return _srv._WarmWorker(
            session_key="harness:lan-run-1",
            source="harness",
            session_id=str(uuid.uuid4()),
            cwd=str(cwd),
            model=model,
            run_id="lan-run-1",
            label="lan pup",
            add_dirs=(),
            permissions_fingerprint="fp-1",
            lan_target=lan_target,
        )

    def _start_patches(self, stack, worker, *, ccr_wrapper=None):
        stack.enter_context(mock.patch.object(
            _srv, "_find_claude_exe", return_value="C:/fake/claude.exe"))
        stack.enter_context(mock.patch.object(
            _srv, "_thread_env",
            side_effect=lambda session_key, **kwargs: dict(HOSTILE_ENV)))
        stack.enter_context(mock.patch.object(
            _srv._providers, "create_pup_sandbox_home",
            return_value=str(self._tmp_subdir("pup-sandbox"))))
        stack.enter_context(mock.patch.object(
            _srv._providers, "ensure_gate0_host_paths_before_sandbox",
            side_effect=lambda env: env))
        stack.enter_context(mock.patch.object(
            _srv, "_find_ccr_wrapper",
            side_effect=AssertionError("CCR wrapper must not be resolved")
            if ccr_wrapper is None
            else mock.Mock(return_value=ccr_wrapper)))
        worker._reader_loop = lambda: None
        popen = mock.MagicMock()
        stack.enter_context(mock.patch.object(subprocess, "Popen", popen))
        return popen

    def test_lan_m4_worker_spawns_directly_with_post_scrub_env_and_clean_settings(self):
        cwd = self._tmp_subdir("cwd")
        worker = self._worker(cwd, lan_target=_sanitized_lan_target())
        self._with_lan_token()
        popen = None
        with contextlib.ExitStack() as stack:
            popen = self._start_patches(stack, worker)
            worker.start()
            self.addCleanup(worker._cleanup_settings_override)

            popen.assert_called_once()
            cmd = popen.call_args.args[0]
            env = popen.call_args.kwargs["env"]
            self.assertEqual(cmd[:3], ["C:/fake/claude.exe", "--model", "lan-m4"])
            self.assertIn("--settings", cmd)

            # Post-scrub LAN env: the M4 bearer in memory, host secrets gone.
            self.assertEqual(env["ANTHROPIC_BASE_URL"], M4_BASE_URL)
            self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], SECRET)
            self.assertEqual(env["ANTHROPIC_API_KEY"], SECRET)
            self.assertEqual(env["ANTHROPIC_MODEL"], "lan-m4")
            self.assertNotIn("CCR_CLAUDE_CODE_MODEL", env)
            self.assertNotIn("CODEXL_CLAUDE_CODE_MODEL", env)
            for hostile in HOSTILE_SECRETS:
                self.assertNotIn(hostile, env.values())
            self.assertNotIn(SECRET, env.get("PATH", ""))

            # The Gate0 settings file on disk holds exactly the two safe keys.
            settings_path = worker._settings_override_path
            self.assertTrue(pathlib.Path(settings_path).is_file())
            settings_text = pathlib.Path(settings_path).read_text(encoding="utf-8")
            self.assertNotIn(SECRET, settings_text)
            for hostile in HOSTILE_SECRETS:
                self.assertNotIn(hostile, settings_text)
            payload = json.loads(settings_text)
            self.assertEqual(payload["env"], {
                "ANTHROPIC_MODEL": "lan-m4",
                "ANTHROPIC_BASE_URL": M4_BASE_URL,
            })
        self.assertEqual(worker.lan_node_id, M4_NODE_ID)

    def test_lan_m4_worker_fails_closed_on_a_public_url(self):
        cwd = self._tmp_subdir("cwd")
        worker = self._worker(cwd, lan_target=_sanitized_lan_target(base_url="http://8.8.8.8:8086"))
        self._with_lan_token()
        with contextlib.ExitStack() as stack:
            popen = self._start_patches(stack, worker)
            with self.assertRaises(rnr.RemoteNodeUrlError):
                worker.start()
            popen.assert_not_called()
        self.assertIsNone(worker._settings_override_path)

    def test_non_lan_worker_still_uses_the_ccr_wrapper_and_no_lan_env(self):
        cwd = self._tmp_subdir("cwd")
        worker = self._worker(cwd, model="qwen4", lan_target=None)
        self._with_lan_token()
        with contextlib.ExitStack() as stack:
            popen = self._start_patches(stack, worker, ccr_wrapper="C:/fake/ccr.cmd")
            worker.start()
            self.addCleanup(worker._cleanup_settings_override)
            popen.assert_called_once()
            cmd = popen.call_args.args[0]
            env = popen.call_args.kwargs["env"]
            self.assertIn("C:/fake/ccr.cmd", cmd)
            # The hostile base URL survives untouched: no LAN injection happened.
            self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://api.anthropic.com")
            self.assertNotEqual(env.get("ANTHROPIC_AUTH_TOKEN"), SECRET)
            for hostile in HOSTILE_SECRETS:
                if hostile == "host-anthropic-secret":
                    continue  # the local-CCR allowance may keep this one; scrub decides
                self.assertNotIn(hostile, env.values())
            self.assertNotIn(SECRET, env.values())


# ---------------------------------------------------------------------------
# Group 6: fleet telemetry surfaces
# ---------------------------------------------------------------------------


class _FakeHandler:
    """Minimal fake handler for direct ``remote_nodes_routes`` testing."""

    def __init__(self, body=None, caller=None):
        self._body = dict(body or {})
        self.caller = caller if caller is not None else {"kind": "human"}
        self.status = None
        self.payload = None
        raw = json.dumps(self._body).encode("utf-8")
        self.headers = {"Content-Length": str(len(raw))}

    def _require_authenticated_caller(self):
        return self.caller

    def _require_human_caller(self, **kwargs):
        return self.caller

    def _drain_unread_body(self):
        return None

    def _read_json_body(self, max_bytes=None):
        return self._body

    def _json(self, code, payload):
        self.status = code
        self.payload = payload


class TestFleetLanSlotTelemetry(LanSpilloverIsolationCase):

    def _namespace(self, router, *, runs_dir=None, pool=None, with_paths=True):
        ns = {
            "DEMO_MODE": False,
            "_remote_nodes_router": router,
            "_remote_nodes_environ": {TOKEN_ENV_NAME: SECRET},
            "_remote_node_probe_transport": None,
        }
        if with_paths:
            ns["RUNS_DIR"] = runs_dir
            ns["_WARM_POOL"] = pool if pool is not None else types.SimpleNamespace(_workers={})
        return types.SimpleNamespace(**ns)

    def _router_with_m4_and_rented(self):
        router = rnr.RemoteNodeRouter(registry_path=self.registry_path, load_from_disk=False)
        h = _FakeHandler({
            "node_id": M4_NODE_ID,
            "label": M4_LABEL,
            "node_kind": "lan_compute",
            "base_url": M4_BASE_URL,
            "engine": "llama-cpp",
            "max_slots": 2,
            "context_length": 65536,
            "auth_token_env": TOKEN_ENV_NAME,
            "enabled": True,
        })
        handled = routes.handle_post_remote_nodes(
            h, "/api/remote-nodes", ["api", "remote-nodes"], {},
            srv=self._namespace(router))
        self.assertTrue(handled)
        self.assertEqual(h.status, 200, h.payload)
        router.register_node(rnr.RemoteNodeSpec(
            node_id="runpod-5090",
            label="RunPod 5090",
            node_class="rented_gpu",
            base_url="https://pod.example.com",
            enabled=False,
        ))
        return router

    def _srv_stub(self, runs_dir, pool=None, *, with_paths=True):
        return self._namespace(
            self._router_with_m4_and_rented(),
            runs_dir=runs_dir, pool=pool, with_paths=with_paths,
        )

    def test_get_remote_nodes_reports_exact_active_and_available_slots(self):
        runs_dir = self._runs_dir()
        self._write_meta(runs_dir, "lan-run-1", model="lan-m4",
                         resolved_model="lan-m4/qwen4-35b-a3b", lan_node_id=M4_NODE_ID)
        srv = self._srv_stub(runs_dir)

        h = _FakeHandler()
        handled = routes.handle_get_remote_nodes(
            h, "/api/remote-nodes", ["api", "remote-nodes"], {}, srv=srv)
        self.assertTrue(handled)
        self.assertEqual(h.status, 200, h.payload)
        nodes = {n["node_id"]: n for n in h.payload["nodes"]}
        lan = nodes[M4_NODE_ID]
        self.assertEqual(lan["active_slots"], 1)
        self.assertEqual(lan["available_slots"], 1)
        self.assertEqual(lan["max_slots"], 2)
        # The rented node is never given live slot counts.
        self.assertNotIn("active_slots", nodes["runpod-5090"])
        self.assertEqual(h.payload["summary"]["lan_slots_total"], 2)
        self.assertNotIn(SECRET, json.dumps(h.payload))

    def test_fleet_summary_counts_active_slots_per_node(self):
        runs_dir = self._runs_dir()
        self._write_meta(runs_dir, "lan-run-1", model="lan-m4", lan_node_id=M4_NODE_ID)
        self._write_meta(runs_dir, "lan-run-2", model="lan-m4", lan_node_id=M4_NODE_ID)
        srv = self._srv_stub(runs_dir)
        summary = routes.build_fleet_lan_summary(srv)
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["node_id"], M4_NODE_ID)
        self.assertEqual(summary[0]["active_slots"], 2)
        self.assertEqual(summary[0]["available_slots"], 0)

    def test_summary_without_a_server_or_paths_degrades_to_zero_active(self):
        # srv=None with a registry reachable through the env var.
        with mock.patch.dict(os.environ, {"WOLFEPACK_REMOTE_NODES_PATH": str(self.registry_path)}):
            summary = routes.build_fleet_lan_summary(None)
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["active_slots"], 0)
        self.assertEqual(summary[0]["available_slots"], 2)
        # A srv stub without RUNS_DIR/_WARM_POOL still answers gracefully.
        srv = self._srv_stub(None, with_paths=False)
        self.assertEqual(routes._lan_active_slot_counts(srv), {"__total__": 0})
        self.assertEqual(routes._lan_active_slot_counts(None), {})

    def test_broken_warm_pool_never_breaks_the_get_endpoint(self):
        runs_dir = self._runs_dir()
        srv = self._srv_stub(runs_dir, pool=_BrokenPool())
        h = _FakeHandler()
        handled = routes.handle_get_remote_nodes(
            h, "/api/remote-nodes", ["api", "remote-nodes"], {}, srv=srv)
        self.assertTrue(handled)
        self.assertEqual(h.status, 200, h.payload)
        lan = {n["node_id"]: n for n in h.payload["nodes"]}[M4_NODE_ID]
        self.assertEqual(lan["active_slots"], 0)
        self.assertEqual(lan["available_slots"], 2)


# ---------------------------------------------------------------------------
# Group 7: fleet pill rendering (js/lan-compute-nodes.js)
# ---------------------------------------------------------------------------

_HARNESS_JS = r"""
"use strict";
const fs = require("fs");
const jsPath = process.argv[2];
const nodesPayload = JSON.parse(fs.readFileSync(process.argv[3], "utf-8"));

function mkEl(tag) {
  return {
    tagName: String(tag),
    className: "",
    textContent: "",
    id: "",
    children: [],
    parentNode: null,
    appendChild: function (child) { this.children.push(child); child.parentNode = this; return child; },
    removeChild: function (child) {
      this.children = this.children.filter(function (c) { return c !== child; });
      child.parentNode = null;
      return child;
    },
    setAttribute: function () {},
    addEventListener: function () {},
    querySelector: function () { return null; },
  };
}

const usagePill = mkEl("span");
usagePill.id = "usageFleetStatusPill";
const usageParent = mkEl("div");
usageParent.appendChild(usagePill);

function findPillsById(id) {
  for (const c of usageParent.children) {
    if ((c.className || "").indexOf("lan-fleet-pills") !== -1 && c.id === id) return c;
  }
  return null;
}

globalThis.document = {
  readyState: "complete",
  getElementById: function (id) {
    if (id === "usageFleetStatusPill") return usagePill;
    if (id === "lanComputeUsagePills" || id === "lanComputeBeadsPills") return findPillsById(id);
    return null;
  },
  createElement: mkEl,
  querySelector: function () { return null; },
  addEventListener: function () {},
};

globalThis.fetch = function (url) {
  if (String(url).indexOf("/api/remote-nodes") === -1) {
    return Promise.reject(new Error("unexpected fetch " + url));
  }
  return Promise.resolve({
    ok: true,
    status: 200,
    json: function () { return Promise.resolve(nodesPayload); },
  });
};

(0, eval)(fs.readFileSync(jsPath, "utf-8"));

const api = globalThis.WolfeDenLanComputeNodes;
api.refresh().then(function () {
  api.renderFleetPills();
  const wrap = findPillsById("lanComputeUsagePills");
  const pills = wrap ? wrap.children.map(function (c) {
    return { cls: c.className, text: c.textContent };
  }) : [];
  process.stdout.write(JSON.stringify({ pills: pills }));
}).catch(function (err) {
  process.stdout.write(JSON.stringify({ error: String((err && err.stack) || err) }));
  process.exitCode = 1;
});
"""


def _js_node(label, active_slots=None, enabled=True, node_id=None, kind="lan_compute"):
    node = {
        "node_id": node_id or ("m4-" + label.lower().replace(" ", "-")),
        "label": label,
        "node_kind": kind,
        "node_class": kind,
        "base_url": M4_BASE_URL if kind == "lan_compute" else "https://pod.example.com",
        "engine": "llama-cpp",
        "max_slots": 2 if kind == "lan_compute" else 4,
        "context_length": 65536,
        "auth_token_env": TOKEN_ENV_NAME,
        "token_env_present": True,
        "enabled": enabled,
    }
    if active_slots is not None:
        node["active_slots"] = active_slots
    return node


class TestLanComputeNodesJsPills(unittest.TestCase):
    JS_PATH = WOLFEDEN_DIR / "js" / "lan-compute-nodes.js"

    def _node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        return node

    def test_js_passes_node_check(self):
        node = self._node()
        proc = subprocess.run(
            [node, "--check", str(self.JS_PATH)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_fleet_pills_render_live_slot_counts(self):
        node = self._node()
        nodes = [
            _js_node("M4 Busy", active_slots=1),
            _js_node("M4 Idle", active_slots=0),
            _js_node("M4 Legacy"),  # no active_slots -> pre-wp-1j5.15 rendering
            _js_node("M4 Off", active_slots=0, enabled=False),
            _js_node("RunPod 5090", active_slots=3, kind="rented_gpu"),  # filtered out
        ]
        payload = {
            "ok": True,
            "demo_mode": False,
            "rented_gpu_spend_locked": True,
            "default_profile": {},
            "nodes": nodes,
        }
        with tempfile.TemporaryDirectory(prefix="lan-pills-") as tmp:
            harness = pathlib.Path(tmp) / "harness.js"
            harness.write_text(_HARNESS_JS, encoding="utf-8", newline="\n")
            payload_file = pathlib.Path(tmp) / "nodes.json"
            payload_file.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(harness), str(self.JS_PATH), str(payload_file)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout)
        self.assertNotIn("error", out)
        pills = out["pills"]
        self.assertEqual([p["text"] for p in pills], [
            "M4 Busy · 1/2 slots · active · LAN",
            "M4 Idle · 0/2 slots · idle · LAN",
            "M4 Legacy · 2 slots · ready",
            "M4 Off · 2 slots · off",
        ])
        self.assertIn("lan-pill-ok", pills[0]["cls"])
        self.assertIn("lan-pill-accent", pills[1]["cls"])
        self.assertIn("lan-pill-accent", pills[2]["cls"])
        self.assertIn("lan-pill-muted", pills[3]["cls"])
        # Live counts never leak into a rented node's pill.
        self.assertNotIn("RunPod", "".join(p["text"] for p in pills))


# ---------------------------------------------------------------------------
# Group 8: standing invariants
# ---------------------------------------------------------------------------


class TestStandingInvariants(LanSpilloverIsolationCase):

    def test_rented_gpu_spend_lock_untouched(self):
        self.assertTrue(rnr.RENTED_GPU_SPEND_LOCKED)

    def test_go_parity_constants(self):
        self.assertEqual(_lsl.LAN_M4_MODEL_ALIAS, "lan-m4")
        self.assertEqual(_lsl.LAN_M4_RESOLVED_MODEL, "lan-m4/qwen4-35b-a3b")
        self.assertEqual(_lsl.LAN_TOKEN_FALLBACK, "lan-m4-local")
        self.assertTrue(_providers.is_lan_m4_model("lan-m4"))
        self.assertTrue(_providers.is_lan_m4_model("lan-m4/qwen4-35b-a3b"))
        self.assertFalse(_providers.is_lan_m4_model("local-basalt"))


if __name__ == "__main__":
    unittest.main(verbosity=2)