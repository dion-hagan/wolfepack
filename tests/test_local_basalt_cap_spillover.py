#!/usr/bin/env python3
"""Hermetic test suite for the local-Basalt Pup cap + OpenRouter spillover (wp-4yc.1).

Covers the whole Python/WolfeDen/Retro surface of the concurrent ``local-basalt``
Pup cap (default 4, clamped 1..12) and its automatic ``qwen4`` OpenRouter
spillover with structured ``meta.json`` telemetry:

1. ``basalt_slots.py`` -- the atomic on-disk slot manager (exclusive-create lock
   files, dead-PID reaping, the mid-write grace window, the legacy
   ``*.meta.json`` safeguard, ownership-checked idempotent release), the
   8-thread acquisition race, the 5-layer cap configuration precedence chain
   with clamping, and the spillover telemetry helpers.
2. ``server.py`` -- ``_enrich_harness_entry`` / ``_clone_harness_entry``
   exposing the six spillover keys, ``_compute_pack_usage_analytics`` counting
   ``spillover_runs_count`` on Pack totals and role/model slices, the
   ``_WarmWorker`` lease lifecycle, and all five ``_execute_launch`` warm-branch
   outcomes (under cap, at cap spilling over, spillover blocked, spillover
   disabled, and a failed send that must not leak the slot).
3. ``fleet_planner.py`` -- ``build_fleet_snapshot`` live vs. historical
   cap-spillover counters.
4. ``scripts/retro-audit.py`` -- ``analyze_run`` / ``summarize_runs`` carrying
   the spillover telemetry and the ``spillover`` count / ``spillover_rate``.

Hermeticity: every test runs inside ``BasaltCapIsolationCase``, which redirects
``pathlib.Path.home`` into a ``TemporaryDirectory``, clears
``WOLFE_LOCAL_BASALT_MAX_CONCURRENT`` / ``LOCAL_BASALT_MAX_CONCURRENT_PUPS`` /
``WOLFEPACK_FLEET_POLICY_FILE`` / ``WOLFEPACK_BASALT_URL``, and gives each test
its own throwaway ``runs/`` directory (patched onto ``server.RUNS_DIR``). The
launch tests mock ``resolve_execution_route``, ``_find_claude_exe``, the spend
guard and ``_WARM_POOL.send_message``; no real CLI is spawned, no port is
opened, and nothing under the live ``~/.claude`` / ``~/.wolfepack`` is read or
written.
"""
from __future__ import annotations

import contextlib
import datetime
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
RETRO_AUDIT_SCRIPT = ROOT / "scripts" / "retro-audit.py"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import basalt_slots as _bs  # noqa: E402
import fleet_planner as _fp  # noqa: E402
import providers as _providers  # noqa: E402
import server as _srv  # noqa: E402

# --- fixtures ------------------------------------------------------------------

#: Cap-config env vars every test starts from a clean slate on.
CAP_ENV_KEYS = (
    "WOLFE_LOCAL_BASALT_MAX_CONCURRENT",
    "LOCAL_BASALT_MAX_CONCURRENT_PUPS",
    "WOLFE_LOCAL_BASALT_MAX_BUILDERS",
    "WOLFE_LOCAL_BASALT_MAX_REVIEWERS",
    "WOLFEPACK_FLEET_POLICY_FILE",
    "WOLFEPACK_BASALT_URL",
)

#: The pinned cap config the ``_execute_launch`` tests resolve against.
CAP_CFG = {
    "max_concurrent": 4,
    "allow_openrouter_spillover": True,
    "spillover_model": "qwen4",
    "spillover_chain": ["qwen4", "deepseek", "glm"],
    "source": "default",
}

#: PIDs used for "definitely not us" lock ownership checks.
FOREIGN_PIDS = (999991, 999992, 999993, 999994)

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

_ANALYTICS_NOW = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _load_retro_audit():
    """Import ``scripts/retro-audit.py`` (a dash-named file) by path."""
    spec = importlib.util.spec_from_file_location("retro_audit_cap_mod", RETRO_AUDIT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


retro = _load_retro_audit()


# ---------------------------------------------------------------------------
# Isolation base
# ---------------------------------------------------------------------------


class BasaltCapIsolationCase(unittest.TestCase):
    """Temp home + cleared cap env vars + a per-test throwaway ``runs/`` dir."""

    def setUp(self):
        self._home_tmp = tempfile.TemporaryDirectory(prefix="basalt-cap-home-")
        self.addCleanup(self._home_tmp.cleanup)
        home = pathlib.Path(self._home_tmp.name)
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        home_patch = mock.patch.object(
            pathlib.Path, "home", staticmethod(lambda: home)
        )
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.home = home
        # ``claude_home`` in the cap resolver *is* the ``.claude`` directory.
        self.claude_home = home / ".claude"

        # An empty value is "unset" for every one of these readers, and
        # ``mock.patch.dict`` restores the real environment on the way out.
        env_patch = mock.patch.dict(
            os.environ, {key: "" for key in CAP_ENV_KEYS}, clear=False
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    # -- helpers ---------------------------------------------------------------

    def _tmp_dir(self, prefix):
        tmp = tempfile.TemporaryDirectory(prefix=f"basalt-cap-{prefix}-")
        self.addCleanup(tmp.cleanup)
        return pathlib.Path(tmp.name)

    def _runs_dir(self):
        """A temp ``runs/`` directory, patched onto ``server.RUNS_DIR``."""
        runs_dir = self._tmp_dir("runs")
        patcher = mock.patch.object(_srv, "RUNS_DIR", runs_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        cfg_path = runs_dir / "wolfeden.json"
        cfg_patch = mock.patch.object(_srv, "WOLFEDEN_CONFIG_PATH", cfg_path)
        cfg_patch.start()
        self.addCleanup(cfg_patch.stop)
        return runs_dir

    def _slots_dir(self, runs_dir):
        return runs_dir / _bs.SLOTS_DIRNAME

    def _slot_lock(self, runs_dir, index):
        return self._slots_dir(runs_dir) / f"slot-{index}.lock"

    def _hold_slots(self, runs_dir, count, prefix="held", cap=4):
        """Pre-occupy ``count`` slots with locks owned by *this* live process."""
        leases = []
        for i in range(count):
            lease, _active, acquired = _bs.acquire_slot(
                runs_dir, f"{prefix}-{i}", cap=cap
            )
            self.assertTrue(acquired, f"could not pre-hold slot {i + 1}")
            self.assertIsNotNone(lease)
            leases.append(lease)
        self.addCleanup(lambda: [lease.release() for lease in leases])
        return leases

    def _write_json(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
        return path

    def _write_yaml(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path


# ---------------------------------------------------------------------------
# Group 1a: model / PID identification
# ---------------------------------------------------------------------------


class TestModelAndPidIdentification(BasaltCapIsolationCase):

    def test_is_basalt_model_accepts_every_explicit_and_resolved_spelling(self):
        accepted = (
            "local-basalt",
            "basalt/qwen4-35b-a3b",
            "Basalt/Qwen4-35B-A3B-NVFP4",
            "qwen4-35b-a3b-nvfp4",
            "  local-basalt  ",
            "LOCAL-BASALT",
            "basalt/",
        )
        for model in accepted:
            self.assertTrue(_bs.is_basalt_model(model), repr(model))

    def test_is_basalt_model_rejects_cloud_and_non_string_models(self):
        rejected = (
            "qwen4",
            "deepseek",
            "local-vllm",
            "glm",
            "vLLM/qwen4-35b-a3b",
            "qwen4-35b-a3b",
            "basalt",
            "not-basalt/x",
            "",
            "   ",
            None,
            4,
            3.5,
            [],
            True,
        )
        for model in rejected:
            self.assertFalse(_bs.is_basalt_model(model), repr(model))

    def test_is_pid_alive_is_true_for_this_process(self):
        self.assertTrue(_bs.is_pid_alive(os.getpid()))
        # A numeric string naming a live process is accepted too.
        self.assertTrue(_bs.is_pid_alive(str(os.getpid())))

    def test_is_pid_alive_is_false_for_non_positive_and_unparseable_pids(self):
        for pid in (0, -1, -999, None, True, False, "", "abc", [], {}):
            self.assertFalse(_bs.is_pid_alive(pid), repr(pid))


# ---------------------------------------------------------------------------
# Group 1b: the atomic slot manager
# ---------------------------------------------------------------------------


class TestSlotAcquisitionAndRelease(BasaltCapIsolationCase):

    def test_four_slots_acquire_distinctly_and_the_fifth_is_refused(self):
        runs_dir = self._runs_dir()
        leases = []
        active_seen = []
        for i in range(4):
            lease, active, acquired = _bs.acquire_slot(runs_dir, f"run-{i}", cap=4)
            self.assertTrue(acquired, f"run-{i} was refused")
            self.assertIsNotNone(lease)
            active_seen.append(active)
            leases.append(lease)

        self.assertEqual([lease.slot for lease in leases], [1, 2, 3, 4])
        self.assertEqual(active_seen, [0, 1, 2, 3])
        self.assertEqual(
            sorted(p.name for p in self._slots_dir(runs_dir).iterdir()),
            ["slot-1.lock", "slot-2.lock", "slot-3.lock", "slot-4.lock"],
        )
        # Each lock file records the owner it was claimed for.
        payload = json.loads(self._slot_lock(runs_dir, 3).read_text(encoding="utf-8"))
        self.assertEqual(payload["slot"], 3)
        self.assertEqual(payload["pid"], os.getpid())
        self.assertEqual(payload["run_id"], "run-2")
        self.assertEqual(payload["model"], "local-basalt")
        self.assertTrue(str(payload["acquired_at"]).endswith("Z"))

        fifth, active_fifth, acquired_fifth = _bs.acquire_slot(runs_dir, "run-4", cap=4)
        self.assertIsNone(fifth)
        self.assertFalse(acquired_fifth)
        self.assertEqual(active_fifth, 4)
        self.assertEqual(len(list(self._slots_dir(runs_dir).iterdir())), 4)

    def test_releasing_a_slot_frees_it_and_a_second_release_is_a_no_op(self):
        runs_dir = self._runs_dir()
        leases = []
        for i in range(4):
            lease, _active, acquired = _bs.acquire_slot(runs_dir, f"run-{i}", cap=4)
            self.assertTrue(acquired)
            leases.append(lease)

        # Release the middle slot; the next Pup must land back on slot 2.
        self.assertTrue(leases[1].release())
        self.assertFalse(self._slot_lock(runs_dir, 2).exists())
        self.assertTrue(self._slot_lock(runs_dir, 1).exists())

        reclaim, active, acquired = _bs.acquire_slot(runs_dir, "run-4", cap=4)
        self.assertTrue(acquired)
        self.assertEqual(reclaim.slot, 2)
        self.assertEqual(active, 3)

        # Idempotent: a second release reports success and touches nothing.
        self.assertTrue(reclaim.release())
        self.assertTrue(reclaim.release())
        self.assertFalse(self._slot_lock(runs_dir, 2).exists())
        # The other three locks survived.
        self.assertEqual(
            sorted(p.name for p in self._slots_dir(runs_dir).iterdir()),
            ["slot-1.lock", "slot-3.lock", "slot-4.lock"],
        )

    def test_release_refuses_to_delete_a_lock_taken_over_by_another_holder(self):
        runs_dir = self._runs_dir()
        lease, _active, acquired = _bs.acquire_slot(runs_dir, "run-a", cap=4)
        self.assertTrue(acquired)

        # Somebody else rewrote the same lock file with their run_id.
        payload = json.loads(lease.path.read_text(encoding="utf-8"))
        payload["run_id"] = "run-b"
        lease.path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
        self.assertFalse(lease.release())
        self.assertTrue(lease.path.exists(), "a foreign lock must not be deleted")

        # Same story when only the owning pid changed.
        lease2, _active, acquired2 = _bs.acquire_slot(runs_dir, "run-c", cap=4)
        self.assertTrue(acquired2)
        payload2 = json.loads(lease2.path.read_text(encoding="utf-8"))
        payload2["pid"] = FOREIGN_PIDS[0]
        lease2.path.write_text(json.dumps(payload2), encoding="utf-8", newline="\n")
        self.assertFalse(lease2.release())
        self.assertTrue(lease2.path.exists())

        # An unreadable lock is never deleted either.
        lease3, _active, acquired3 = _bs.acquire_slot(runs_dir, "run-d", cap=4)
        self.assertTrue(acquired3)
        lease3.path.write_text("{ truncated json", encoding="utf-8", newline="\n")
        self.assertFalse(lease3.release())
        self.assertTrue(lease3.path.exists())

    def test_release_is_safe_once_the_lock_file_is_already_gone(self):
        runs_dir = self._runs_dir()
        lease, _active, acquired = _bs.acquire_slot(runs_dir, "run-a", cap=4)
        self.assertTrue(acquired)
        os.unlink(str(lease.path))
        # Nothing of ours is left on disk, so release still reports success.
        self.assertTrue(lease.release())
        self.assertFalse(lease.path.exists())

    def test_lease_works_as_a_context_manager(self):
        runs_dir = self._runs_dir()
        with _bs.acquire_slot(runs_dir, "run-ctx", cap=4)[0] as lease:
            self.assertTrue(self._slot_lock(runs_dir, 1).exists())
            self.assertEqual(lease.run_id, "run-ctx")
        self.assertFalse(self._slot_lock(runs_dir, 1).exists())

    def test_eight_threads_racing_for_four_slots_yield_exactly_four_winners(self):
        runs_dir = self._runs_dir()
        barrier = threading.Barrier(8)
        results = [None] * 8
        errors = []

        def racer(idx):
            try:
                barrier.wait(timeout=15)
                results[idx] = _bs.acquire_slot(runs_dir, f"race-{idx}", cap=4)
            except BaseException as exc:  # pragma: no cover - diagnostic only
                errors.append(exc)

        threads = [threading.Thread(target=racer, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(errors, [])
        self.assertTrue(all(r is not None for r in results), "a racer never returned")
        winners = [r for r in results if r[2]]
        losers = [r for r in results if not r[2]]
        self.assertEqual(len(winners), 4, "the cap must admit exactly four Pups")
        self.assertEqual(sorted(lease.slot for lease, _a, _ok in winners), [1, 2, 3, 4])
        self.assertEqual(len(losers), 4)
        for lease, active, acquired in losers:
            self.assertIsNone(lease)
            self.assertFalse(acquired)
            self.assertGreaterEqual(active, 4)
        # Exactly four lock files on disk, one per winner.
        self.assertEqual(len(list(self._slots_dir(runs_dir).iterdir())), 4)

    def test_acquire_reaps_slot_locks_owned_by_dead_pids(self):
        runs_dir = self._runs_dir()
        slots_dir = self._slots_dir(runs_dir)
        slots_dir.mkdir(parents=True, exist_ok=True)
        for index, pid in enumerate(FOREIGN_PIDS, start=1):
            self._write_json(slots_dir / f"slot-{index}.lock", {
                "slot": index,
                "pid": pid,
                "run_id": f"dead-{index}",
                "model": "local-basalt",
                "acquired_at": "2026-12-18T00:00:00.000Z",
            })

        lease, active, acquired = _bs.acquire_slot(
            runs_dir, "run-live", cap=4,
            pid_checker=lambda p: p == os.getpid(),
        )
        self.assertTrue(acquired)
        self.assertEqual(active, 0, "every stale lock must have been reaped")
        self.assertEqual(lease.slot, 1)
        self.assertEqual([p.name for p in slots_dir.iterdir()], ["slot-1.lock"])

    def test_a_pid_of_zero_or_negative_in_a_lock_is_treated_as_stale(self):
        runs_dir = self._runs_dir()
        slots_dir = self._slots_dir(runs_dir)
        slots_dir.mkdir(parents=True, exist_ok=True)
        self._write_json(slots_dir / "slot-1.lock", {
            "slot": 1, "pid": 0, "run_id": "zero", "model": "local-basalt",
        })
        self._write_json(slots_dir / "slot-2.lock", {
            "slot": 2, "pid": -5, "run_id": "negative", "model": "local-basalt",
        })
        lease, active, acquired = _bs.acquire_slot(runs_dir, "run-live", cap=4)
        self.assertTrue(acquired)
        self.assertEqual(active, 0)
        self.assertEqual(lease.slot, 1)
        self.assertEqual([p.name for p in slots_dir.iterdir()], ["slot-1.lock"])

    def test_an_empty_lock_inside_the_write_grace_window_counts_as_active(self):
        runs_dir = self._runs_dir()
        slots_dir = self._slots_dir(runs_dir)
        slots_dir.mkdir(parents=True, exist_ok=True)
        pending = slots_dir / "slot-1.lock"
        pending.write_text("", encoding="utf-8", newline="\n")

        lease, active, acquired = _bs.acquire_slot(runs_dir, "run-young", cap=1)
        self.assertIsNone(lease)
        self.assertFalse(acquired)
        self.assertEqual(active, 1, "a mid-write lock blocks instead of being reaped")
        self.assertTrue(pending.exists(), "the grace window must not delete it")

    def test_an_unparseable_lock_older_than_the_grace_window_is_reaped(self):
        runs_dir = self._runs_dir()
        slots_dir = self._slots_dir(runs_dir)
        slots_dir.mkdir(parents=True, exist_ok=True)
        stale = slots_dir / "slot-1.lock"
        stale.write_text("{ not json at all", encoding="utf-8", newline="\n")
        old = time.time() - (_bs.SLOT_WRITE_GRACE_S + 5.0)
        os.utime(str(stale), (old, old))

        lease, active, acquired = _bs.acquire_slot(runs_dir, "run-old", cap=1)
        self.assertTrue(acquired)
        self.assertEqual(active, 0)
        self.assertEqual(lease.slot, 1)
        self.assertEqual([p.name for p in slots_dir.iterdir()], ["slot-1.lock"])

    def test_inspect_active_slots_reports_locks_and_their_owners(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 2)
        self._write_json(runs_dir / "legacy-1.meta.json", {
            "run_id": "legacy-1", "model": "local-basalt", "status": "running",
            "pid": os.getpid(),
        })
        view = _bs.inspect_active_slots(runs_dir, pid_checker=lambda p: p == os.getpid())
        self.assertEqual(view["total_active"], 3)
        self.assertEqual(len(view["active_slots"]), 2)
        self.assertEqual(view["external_active_count"], 1)
        self.assertEqual({entry["slot"] for entry in view["active_slots"]}, {1, 2})
        self.assertEqual(
            {entry["run_id"] for entry in view["active_slots"]}, {"held-0", "held-1"}
        )
        # Diagnostics never delete anything by default.
        self.assertEqual(len(list(self._slots_dir(runs_dir).iterdir())), 2)

    def test_legacy_running_metas_count_without_double_counting_slot_locks(self):
        runs_dir = self._runs_dir()
        live_pid = os.getpid()
        for i in (1, 2):
            self._write_json(runs_dir / f"legacy-{i}.meta.json", {
                "run_id": f"legacy-{i}",
                "model": "local-basalt",
                "resolved_model": "basalt/qwen4-35b-a3b",
                "status": "running",
                "pid": live_pid,
            })
        # A third Pup holds a real slot lock AND has a running meta.json.
        lease, _active, acquired = _bs.acquire_slot(runs_dir, "locked-3", cap=4)
        self.assertTrue(acquired)
        self._write_json(runs_dir / "locked-3.meta.json", {
            "run_id": "locked-3", "model": "local-basalt",
            "status": "running", "pid": live_pid,
        })

        view = _bs.inspect_active_slots(runs_dir, pid_checker=lambda p: p == live_pid)
        self.assertEqual(view["total_active"], 3, "the locked run must count once")
        self.assertEqual(len(view["active_slots"]), 1)
        self.assertEqual(view["external_active_count"], 2)

        # With cap=3 the fleet is full, so a fourth Pup is refused at 3 active.
        lease4, active4, acquired4 = _bs.acquire_slot(
            runs_dir, "run-4", cap=3, pid_checker=lambda p: p == live_pid
        )
        self.assertIsNone(lease4)
        self.assertFalse(acquired4)
        self.assertEqual(active4, 3)

    def test_legacy_count_ignores_stopped_and_non_basalt_metas(self):
        runs_dir = self._runs_dir()
        live_pid = os.getpid()
        self._write_json(runs_dir / "stopped.meta.json", {
            "run_id": "stopped", "model": "local-basalt", "status": "done",
            "pid": live_pid,
        })
        self._write_json(runs_dir / "dead-pid.meta.json", {
            "run_id": "dead-pid", "model": "local-basalt", "status": "running",
            "pid": FOREIGN_PIDS[0],
        })
        self._write_json(runs_dir / "cloud.meta.json", {
            "run_id": "cloud", "model": "qwen4", "status": "running", "pid": live_pid,
        })
        self._write_json(runs_dir / "corrupt.meta.json", "{ not json")
        self._write_json(runs_dir / "vllm.meta.json", {
            "run_id": "vllm", "model": "local-vllm", "status": "running", "pid": live_pid,
        })

        view = _bs.inspect_active_slots(runs_dir, pid_checker=lambda p: p == live_pid)
        self.assertEqual(view["total_active"], 0)
        self.assertEqual(view["external_active_count"], 0)

    def test_the_run_being_launched_never_counts_itself(self):
        runs_dir = self._runs_dir()
        self._write_json(runs_dir / "self.meta.json", {
            "run_id": "self-run", "model": "local-basalt", "status": "running",
            "pid": os.getpid(),
        })
        # ``current_run_id`` excludes the meta of the Pup doing the counting.
        lease, active, acquired = _bs.acquire_slot(runs_dir, "self-run", cap=1)
        self.assertTrue(acquired)
        self.assertEqual(active, 0)
        self.assertEqual(lease.slot, 1)


# ---------------------------------------------------------------------------
# Group 1c: cap configuration precedence
# ---------------------------------------------------------------------------


class TestCapConfigPrecedence(BasaltCapIsolationCase):

    def _empty_repo(self):
        return self._tmp_dir("repo")

    def test_defaults_when_no_layer_speaks(self):
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=self._empty_repo(), env={}
        )
        self.assertEqual(cfg["max_concurrent"], _bs.DEFAULT_LOCAL_BASALT_MAX_CONCURRENT)
        self.assertEqual(cfg["max_concurrent"], 4)
        self.assertTrue(cfg["allow_openrouter_spillover"])
        self.assertEqual(cfg["spillover_model"], _bs.DEFAULT_SPILLOVER_MODEL)
        self.assertEqual(cfg["spillover_model"], "helium")
        self.assertEqual(cfg["spillover_chain"], ["helium", "qwen4", "deepseek", "glm"])
        self.assertEqual(cfg["source"], "default")
        self.assertEqual(_bs.effective_spillover_chain(cfg), ["helium", "qwen4", "deepseek", "glm"])

    def test_user_yaml_then_project_yaml_the_project_file_wins(self):
        repo = self._empty_repo()
        self._write_yaml(
            self.claude_home / "wolfepack.config.yaml",
            "# hand-edited\nlocal_basalt_max_concurrent_pups: 3  # user laptop\n",
        )
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo, env={}
        )
        self.assertEqual(cfg["max_concurrent"], 3)
        self.assertEqual(cfg["source"], "wolfepack.config.yaml")

        # The project's own file overrides the user's.
        self._write_yaml(repo / "wolfepack.config.yaml", "max_local_basalt_pups: 5\n")
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo, env={}
        )
        self.assertEqual(cfg["max_concurrent"], 5)
        self.assertEqual(cfg["source"], "wolfepack.config.yaml")

    def test_wolfeden_json_overrides_the_yaml_layers(self):
        repo = self._empty_repo()
        self._write_yaml(repo / "wolfepack.config.yaml", "max_local_basalt_pups: 5\n")
        self._write_json(self.claude_home / "wolfeden.json", {
            "local_basalt_max_concurrent_pups": 6,
        })
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo, env={}
        )
        self.assertEqual(cfg["max_concurrent"], 6)
        self.assertEqual(cfg["source"], "wolfeden.json")

    def test_fleet_policy_overrides_wolfeden_json_and_carries_spillover(self):
        repo = self._empty_repo()
        self._write_json(self.claude_home / "wolfeden.json", {
            "basalt_pup_cap": 6,
        })
        policy = {
            "basalt_pup_cap": 2,
            "allow_openrouter_spillover": False,
            "spillover_model": "deepseek",
            "spillover_chain": ["deepseek", "glm"],
        }
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo, fleet_policy_cfg=policy, env={}
        )
        self.assertEqual(cfg["max_concurrent"], 2)
        self.assertEqual(cfg["source"], "fleet_policy")
        self.assertFalse(cfg["allow_openrouter_spillover"])
        self.assertEqual(cfg["spillover_model"], "deepseek")
        self.assertEqual(cfg["spillover_chain"], ["deepseek", "glm"])
        self.assertEqual(_bs.effective_spillover_chain(cfg), ["deepseek", "glm"])

    def test_fleet_policy_file_env_points_at_a_custom_path(self):
        repo = self._empty_repo()
        policy_path = self._write_json(self._tmp_dir("policy") / "custom-policy.json", {
            "basalt_pup_cap": 3,
            "spillover_model": "glm",
        })
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo,
            env={"WOLFEPACK_FLEET_POLICY_FILE": str(policy_path)},
        )
        self.assertEqual(cfg["max_concurrent"], 3)
        self.assertEqual(cfg["source"], "fleet_policy")
        self.assertEqual(cfg["spillover_model"], "glm")
        # The chain is untouched by a policy that only names a model.
        self.assertEqual(_bs.effective_spillover_chain(cfg), ["glm", "helium", "qwen4", "deepseek"])

    def test_fleet_policy_read_from_the_default_home_path(self):
        repo = self._empty_repo()
        self._write_json(self.claude_home / "wolfeden-fleet-policy.json", {
            "basalt_pup_cap": 8,
        })
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo, env={}
        )
        self.assertEqual(cfg["max_concurrent"], 8)
        self.assertEqual(cfg["source"], "fleet_policy")

    def test_env_vars_outrank_every_file_layer(self):
        repo = self._empty_repo()
        self._write_json(self.claude_home / "wolfeden-fleet-policy.json", {
            "basalt_pup_cap": 2,
        })
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo,
            env={"WOLFE_LOCAL_BASALT_MAX_CONCURRENT": "7"},
        )
        self.assertEqual(cfg["max_concurrent"], 7)
        self.assertEqual(cfg["source"], "env")

        # The secondary env var works when the primary one is absent.
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo,
            env={"LOCAL_BASALT_MAX_CONCURRENT_PUPS": "9"},
        )
        self.assertEqual(cfg["max_concurrent"], 9)
        self.assertEqual(cfg["source"], "env")

        # The primary wins when both are set.
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo,
            env={
                "WOLFE_LOCAL_BASALT_MAX_CONCURRENT": "10",
                "LOCAL_BASALT_MAX_CONCURRENT_PUPS": "11",
            },
        )
        self.assertEqual(cfg["max_concurrent"], 10)

    def test_a_cap_above_the_ceiling_is_clamped(self):
        cfg = _bs.read_local_basalt_cap_config(env={"WOLFE_LOCAL_BASALT_MAX_CONCURRENT": "99"})
        self.assertEqual(cfg["max_concurrent"], _bs.MAX_LOCAL_BASALT_CONCURRENT)
        self.assertEqual(cfg["max_concurrent"], 12)
        self.assertEqual(cfg["source"], "env")

        cfg = _bs.read_local_basalt_cap_config(
            repo_root=self._empty_repo(), claude_home=self.claude_home,
            fleet_policy_cfg={"basalt_pup_cap": 40}, env={},
        )
        self.assertEqual(cfg["max_concurrent"], 12)

    def test_zero_and_negative_caps_fall_back_to_the_previous_layer(self):
        for value in ("0", "-3", 0, -7, "-99"):
            cfg = _bs.read_local_basalt_cap_config(
                claude_home=self.claude_home, repo_root=self._empty_repo(),
                fleet_policy_cfg={"basalt_pup_cap": 3},
                env={"WOLFE_LOCAL_BASALT_MAX_CONCURRENT": value},
            )
            self.assertEqual(cfg["max_concurrent"], 3, repr(value))
            self.assertEqual(cfg["source"], "fleet_policy", repr(value))

    def test_unparseable_env_values_fall_back_to_the_previous_layer(self):
        for value in ("abc", "", "3.5", "  ", None, [], True):
            cfg = _bs.read_local_basalt_cap_config(
                claude_home=self.claude_home, repo_root=self._empty_repo(),
                fleet_policy_cfg={"basalt_pup_cap": 3},
                env={"WOLFE_LOCAL_BASALT_MAX_CONCURRENT": value},
            )
            self.assertEqual(cfg["max_concurrent"], 3, repr(value))
            self.assertEqual(cfg["source"], "fleet_policy", repr(value))

    def test_a_corrupt_config_file_degrades_to_the_next_layer(self):
        repo = self._empty_repo()
        self._write_json(self.claude_home / "wolfeden.json", {"basalt_pup_cap": 6})
        (self.claude_home / "wolfeden-fleet-policy.json").write_text(
            "{ truncated", encoding="utf-8", newline="\n"
        )
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo, env={}
        )
        # The corrupt fleet policy is ignored, so wolfeden.json still stands.
        self.assertEqual(cfg["max_concurrent"], 6)
        self.assertEqual(cfg["source"], "wolfeden.json")

    def test_effective_spillover_chain_puts_the_model_first_and_dedupes(self):
        self.assertEqual(_bs.effective_spillover_chain(None), ["helium", "qwen4", "deepseek", "glm"])
        self.assertEqual(_bs.effective_spillover_chain({}), ["helium", "qwen4", "deepseek", "glm"])
        self.assertEqual(
            _bs.effective_spillover_chain({
                "spillover_model": "deepseek",
                "spillover_chain": ["deepseek", "glm", "glm-pro"],
            }),
            ["deepseek", "glm", "glm-pro"],
        )
        # An unusable chain falls back to the default tail.
        self.assertEqual(
            _bs.effective_spillover_chain({
                "spillover_model": "qwen4", "spillover_chain": "not-a-list",
            }),
            ["qwen4", "helium", "deepseek", "glm"],
        )

    def test_spillover_meta_fields_shape_and_defaults(self):
        fields = _bs.spillover_meta_fields(
            spillover_from="local-basalt", spillover_to="qwen4",
            active_at_launch=4, cap=4, chain_attempted=["qwen4", "deepseek"],
        )
        self.assertEqual(fields, {
            "spillover_from": "local-basalt",
            "spillover_to": "qwen4",
            "spillover_reason": _bs.SPILLOVER_REASON_CAP_REACHED,
            "local_basalt_active_at_launch": 4,
            "local_basalt_cap": 4,
            "spillover_chain_attempted": ["qwen4", "deepseek"],
        })
        self.assertEqual(_bs.SPILLOVER_REASON_CAP_REACHED, "local_basalt_cap_reached")

        # No chain supplied: the spill target alone is recorded.
        bare = _bs.spillover_meta_fields(
            spillover_from="local-basalt", spillover_to="qwen4",
            active_at_launch=4, cap=4,
        )
        self.assertEqual(bare["spillover_chain_attempted"], ["qwen4"])

        # A custom reason is honoured, and counters are coerced to int.
        custom = _bs.spillover_meta_fields(
            spillover_from="local-basalt", spillover_to="glm",
            active_at_launch="5", cap="4", reason="local_basalt_offline",
        )
        self.assertEqual(custom["spillover_reason"], "local_basalt_offline")
        self.assertEqual(custom["local_basalt_active_at_launch"], 5)
        self.assertEqual(custom["local_basalt_cap"], 4)


# ---------------------------------------------------------------------------
# Group 2a: session telemetry surfaces
# ---------------------------------------------------------------------------


class TestHarnessEntrySpilloverTelemetry(BasaltCapIsolationCase):

    SPILL_KEYS = (
        "spillover_from",
        "spillover_to",
        "spillover_reason",
        "local_basalt_active_at_launch",
        "local_basalt_cap",
        "spillover_chain_attempted",
    )

    def _enrich(self, runs_dir, meta, run_id):
        events_path = runs_dir / f"{run_id}.events.jsonl"
        with mock.patch.object(_srv._WARM_POOL, "info", return_value=None):
            return _srv._enrich_harness_entry(meta, run_id, events_path=events_path)

    def test_enrich_exposes_every_spillover_key_from_meta(self):
        runs_dir = self._runs_dir()
        meta = {
            "run_id": "spill-run",
            "label": "basalt pup",
            "role": "pup",
            "model": "qwen4",
            "resolved_model": "OpenRouter/qwen/qwen4-35b-a3b",
            "status": "done",
            "started_at": "2026-12-19T10:00:00Z",
            "finished_at": "2026-12-19T10:05:00Z",
            "spillover_from": "local-basalt",
            "spillover_to": "qwen4",
            "spillover_reason": "local_basalt_cap_reached",
            "local_basalt_active_at_launch": 4,
            "local_basalt_cap": 4,
            "spillover_chain_attempted": ["qwen4", "deepseek", "glm"],
        }
        entry = self._enrich(runs_dir, meta, "spill-run")
        self.assertEqual(entry["spillover_from"], "local-basalt")
        self.assertEqual(entry["spillover_to"], "qwen4")
        self.assertEqual(entry["spillover_reason"], "local_basalt_cap_reached")
        self.assertEqual(entry["local_basalt_active_at_launch"], 4)
        self.assertEqual(entry["local_basalt_cap"], 4)
        self.assertEqual(entry["spillover_chain_attempted"], ["qwen4", "deepseek", "glm"])
        for key in self.SPILL_KEYS:
            self.assertIn(key, entry)

    def test_enrich_normalizes_absent_spillover_telemetry_to_none(self):
        runs_dir = self._runs_dir()
        meta = {
            "run_id": "plain-run",
            "label": "basalt pup",
            "model": "local-basalt",
            "resolved_model": "basalt/qwen4-35b-a3b",
            "status": "done",
        }
        entry = self._enrich(runs_dir, meta, "plain-run")
        self.assertIsNone(entry["spillover_from"])
        self.assertIsNone(entry["spillover_to"])
        self.assertIsNone(entry["spillover_reason"])
        self.assertIsNone(entry["local_basalt_active_at_launch"])
        self.assertIsNone(entry["local_basalt_cap"])
        self.assertEqual(entry["spillover_chain_attempted"], [])

    def test_clone_harness_entry_copies_the_spillover_chain_defensively(self):
        entry = {
            "id": "harness:spill-run",
            "spillover_from": "local-basalt",
            "spillover_to": "qwen4",
            "spillover_reason": "local_basalt_cap_reached",
            "local_basalt_active_at_launch": 4,
            "local_basalt_cap": 4,
            "spillover_chain_attempted": ["qwen4", "deepseek", "glm"],
            "stats": {"input_tokens": 10},
            "usage": {"usage": {"input_tokens": 10}},
        }
        clone = _srv._clone_harness_entry(entry)
        self.assertEqual(clone["spillover_chain_attempted"], entry["spillover_chain_attempted"])
        self.assertIsNot(clone["spillover_chain_attempted"], entry["spillover_chain_attempted"])
        clone["spillover_chain_attempted"].append("glm-pro")
        self.assertEqual(entry["spillover_chain_attempted"], ["qwen4", "deepseek", "glm"])
        # Scalars travel by value.
        self.assertEqual(clone["spillover_from"], "local-basalt")
        self.assertEqual(clone["local_basalt_cap"], 4)


class TestPackUsageSpilloverAnalytics(BasaltCapIsolationCase):

    def _session(self, sid, *, stack, role="pup", model="local-basalt",
                 resolved_model=None, spillover_from=None, spillover_reason=None,
                 out=120, cost=0.0):
        stats = {
            "input_tokens": 40,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": out,
            "total_tokens": 40 + out,
            "est_cost_usd": cost,
        }
        row = {
            "id": sid,
            "status": "done",
            "role": role,
            "model": model,
            "resolved_model": resolved_model or model,
            "model_stack_id": stack,
            "stats": stats,
            "usage": None,
            "updated_at": _ANALYTICS_NOW.isoformat(),
        }
        if spillover_from is not None:
            row["spillover_from"] = spillover_from
        if spillover_reason is not None:
            row["spillover_reason"] = spillover_reason
        return row

    def _analytics(self, sessions):
        self._runs_dir()
        with mock.patch.object(
            _providers, "load_profiles_state",
            return_value={"profiles": [], "active_profile_id": None},
        ):
            return _srv._compute_pack_usage_analytics(
                "all", None,
                sessions=sessions,
                projects_state={"projects": [], "thread_projects": {}},
                beads_by_project={},
                links_by_project={},
                now=_ANALYTICS_NOW,
            )

    def test_spillover_runs_are_counted_on_pack_totals_and_slices(self):
        sessions = [
            self._session("pup-clean-1", stack="hybrid"),
            self._session("pup-clean-2", stack="hybrid", role="reviewer"),
            self._session(
                "pup-spill-1", stack="neon", model="qwen4",
                resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
                spillover_from="local-basalt",
                spillover_reason="local_basalt_cap_reached", cost=0.02, out=200,
            ),
            self._session(
                "pup-spill-2", stack="neon", model="qwen4",
                resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
                spillover_reason="local_basalt_cap_reached", cost=0.03, out=210,
            ),
        ]
        out = self._analytics(sessions)
        packs = {p["pack_id"]: p for p in out["packs"]}

        self.assertEqual(sum(p["run_count"] for p in out["packs"]), 4)
        self.assertEqual(packs["pack_hybrid"]["spillover_runs_count"], 0)
        self.assertEqual(packs["pack_neon"]["spillover_runs_count"], 2)
        self.assertEqual(packs["pack_neon"]["run_count"], 2)

        slices = {(b["role"], b["resolved_model"]): b for b in packs["pack_neon"]["breakdown"]}
        self.assertEqual(
            slices[("pup", "OpenRouter/qwen/qwen4-35b-a3b")]["spillover_runs_count"], 2
        )
        hybrid_slices = {
            (b["role"], b["resolved_model"]): b for b in packs["pack_hybrid"]["breakdown"]
        }
        self.assertEqual(hybrid_slices[("pup", "basalt/qwen4-35b-a3b")]["spillover_runs_count"], 0)
        self.assertEqual(hybrid_slices[("reviewer", "basalt/qwen4-35b-a3b")]["spillover_runs_count"], 0)

    def test_a_reason_without_a_from_model_still_counts_as_a_spillover(self):
        sessions = [
            self._session(
                "pup-reason-only", stack="neon", model="qwen4",
                resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
                spillover_reason="local_basalt_cap_reached",
            ),
            self._session("pup-unrelated", stack="neon", model="qwen4",
                          resolved_model="OpenRouter/qwen/qwen4-35b-a3b"),
        ]
        out = self._analytics(sessions)
        pack = out["packs"][0]
        self.assertEqual(pack["run_count"], 2)
        self.assertEqual(pack["spillover_runs_count"], 1)

    def test_no_spillover_runs_leave_the_counter_at_zero(self):
        sessions = [
            self._session("pup-a", stack="hybrid"),
            self._session("pup-b", stack="hybrid", role="reviewer"),
        ]
        out = self._analytics(sessions)
        for pack in out["packs"]:
            self.assertEqual(pack["spillover_runs_count"], 0)
            for b in pack["breakdown"]:
                self.assertEqual(b["spillover_runs_count"], 0)


# ---------------------------------------------------------------------------
# Group 2b: warm-pool lease lifecycle
# ---------------------------------------------------------------------------


class TestWarmWorkerLeaseLifecycle(BasaltCapIsolationCase):

    def _worker(self, runs_dir, run_id):
        return _srv._WarmWorker(
            session_key=f"harness:{run_id}",
            source="harness",
            session_id="sid-1",
            cwd=str(runs_dir),
            model="local-basalt",
            run_id=run_id,
            add_dirs=(),
            permissions_fingerprint="fp-1",
        )

    def test_setting_a_lease_releases_the_previous_one(self):
        runs_dir = self._runs_dir()
        lease_a, _a, ok_a = _bs.acquire_slot(runs_dir, "run-a", cap=4)
        lease_b, _b, ok_b = _bs.acquire_slot(runs_dir, "run-b", cap=4)
        self.assertTrue(ok_a and ok_b)
        worker = self._worker(runs_dir, "run-a")

        worker.set_basalt_slot_lease(lease_a)
        self.assertTrue(lease_a.path.exists())
        self.assertTrue(self._slot_lock(runs_dir, 2).exists())

        # Re-handing the *same* lease is a no-op, not a release.
        worker.set_basalt_slot_lease(lease_a)
        self.assertTrue(lease_a.path.exists())

        # A different lease replaces it, and the old one is released.
        worker.set_basalt_slot_lease(lease_b)
        self.assertFalse(lease_a.path.exists(), "the replaced lease must be released")
        self.assertTrue(lease_b.path.exists())
        self.assertEqual(
            [p.name for p in self._slots_dir(runs_dir).iterdir()], ["slot-2.lock"]
        )

    def test_setting_a_none_lease_releases_what_is_held(self):
        runs_dir = self._runs_dir()
        lease, _active, acquired = _bs.acquire_slot(runs_dir, "run-a", cap=4)
        self.assertTrue(acquired)
        worker = self._worker(runs_dir, "run-a")
        worker.set_basalt_slot_lease(lease)
        worker.set_basalt_slot_lease(None)
        self.assertFalse(lease.path.exists())
        self.assertIsNone(worker._basalt_slot_lease)
        # Setting None again is harmless.
        worker.set_basalt_slot_lease(None)
        self.assertEqual(list(self._slots_dir(runs_dir).iterdir()), [])

    def test_stop_releases_the_held_lease_and_removes_the_lock_file(self):
        runs_dir = self._runs_dir()
        lease, _active, acquired = _bs.acquire_slot(runs_dir, "run-a", cap=4)
        self.assertTrue(acquired)
        worker = self._worker(runs_dir, "run-a")
        worker.set_basalt_slot_lease(lease)

        worker.stop()
        self.assertFalse(lease.path.exists(), "stop() must free the slot")
        self.assertIsNone(worker._basalt_slot_lease)
        self.assertEqual(list(self._slots_dir(runs_dir).iterdir()), [])
        # Stopping twice is safe.
        worker.stop()

    def test_a_worker_without_a_lease_stops_cleanly(self):
        runs_dir = self._runs_dir()
        worker = self._worker(runs_dir, "run-a")
        worker.stop()
        self.assertIsNone(worker._basalt_slot_lease)


# ---------------------------------------------------------------------------
# Group 2c: _execute_launch warm branch
# ---------------------------------------------------------------------------


class TestExecuteLaunchWarmBranch(BasaltCapIsolationCase):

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

    def _launch(self, runs_dir, *, cap_cfg=None, routes, send_side_effect=None):
        """Run ``_execute_launch`` with every external dependency mocked out."""
        send_mock = mock.Mock(side_effect=send_side_effect) if send_side_effect else mock.Mock()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                _srv, "_find_claude_exe", return_value="C:/fake/claude.exe"
            ))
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
                _srv, "_capture_turn_checkpoint_safe", return_value=None
            ))
            stack.enter_context(mock.patch.object(_srv, "_record_launch_event", return_value=None))
            stack.enter_context(mock.patch.object(_srv, "_OBSERVED_RUNNING_CHILDREN", set()))
            stack.enter_context(mock.patch.object(
                _srv._thread_rotation, "inject_session_start_context",
                side_effect=lambda text, **kwargs: text,
            ))
            stack.enter_context(mock.patch.object(
                _providers, "resolve_execution_route", side_effect=list(routes)
            ))
            stack.enter_context(mock.patch.object(
                _bs, "read_local_basalt_cap_config",
                return_value=dict(cap_cfg if cap_cfg is not None else CAP_CFG),
            ))
            stack.enter_context(mock.patch.object(
                _srv._WARM_POOL, "send_message", send_mock
            ))
            status, body = _srv._execute_launch(self._payload(runs_dir))
        return status, body, send_mock

    def _read_meta(self, runs_dir, run_id):
        path = runs_dir / f"{run_id}.meta.json"
        self.assertTrue(path.is_file(), f"{path} was never written")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_under_the_cap_the_pup_holds_a_real_slot_and_stays_on_basalt(self):
        runs_dir = self._runs_dir()
        status, body, send_mock = self._launch(runs_dir, routes=[_BASALT_ROUTE])

        self.assertEqual(status, 202, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["model"], "local-basalt")
        run_id = body["run_id"]

        # A real slot lock was claimed on disk for this run.
        lock = self._slot_lock(runs_dir, 1)
        self.assertTrue(lock.exists())
        payload = json.loads(lock.read_text(encoding="utf-8"))
        self.assertEqual(payload["run_id"], run_id)
        self.assertEqual(payload["model"], "local-basalt")
        self.assertEqual(payload["pid"], os.getpid())

        # The warm pool got the lease, not None.
        send_mock.assert_called_once()
        lease = send_mock.call_args.kwargs["basalt_slot_lease"]
        self.assertIsInstance(lease, _bs.BasaltSlotLease)
        self.assertEqual(lease.run_id, run_id)
        self.assertEqual(send_mock.call_args.kwargs["model"], "local-basalt")

        meta = self._read_meta(runs_dir, run_id)
        self.assertEqual(meta["model"], "local-basalt")
        self.assertEqual(meta["resolved_model"], "basalt/qwen4-35b-a3b")
        self.assertNotIn("spillover_from", meta)
        self.assertNotIn("spillover_to", meta)
        self.assertNotIn("spillover_reason", meta)
        self.assertNotIn("local_basalt_active_at_launch", meta)
        self.assertNotIn("spillover_chain_attempted", meta)

    def test_at_the_cap_the_pup_spills_over_to_qwen4_with_full_telemetry(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)

        status, body, send_mock = self._launch(
            runs_dir, routes=[_BASALT_ROUTE, _QWEN_ROUTE]
        )

        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "qwen4")
        run_id = body["run_id"]

        meta = self._read_meta(runs_dir, run_id)
        self.assertEqual(meta["model"], "qwen4")
        self.assertEqual(meta["resolved_model"], "OpenRouter/qwen/qwen4-35b-a3b")
        self.assertEqual(meta["transport"], "openrouter_ccr")
        self.assertEqual(meta["spillover_from"], "local-basalt")
        self.assertEqual(meta["spillover_to"], "qwen4")
        self.assertEqual(meta["spillover_reason"], "local_basalt_cap_reached")
        self.assertEqual(meta["local_basalt_active_at_launch"], 4)
        self.assertEqual(meta["local_basalt_cap"], 4)
        self.assertEqual(
            meta["spillover_chain_attempted"], ["qwen4", "deepseek", "glm"]
        )
        self.assertIn("[local-basalt-cap]", meta["fallback_notice"])
        self.assertIn("4/4", meta["fallback_notice"])

        # No slot was leaked or oversubscribed: still exactly four locks.
        self.assertEqual(
            sorted(p.name for p in self._slots_dir(runs_dir).iterdir()),
            ["slot-1.lock", "slot-2.lock", "slot-3.lock", "slot-4.lock"],
        )
        self.assertFalse(self._slot_lock(runs_dir, 5).exists())

        # The warm pool got no lease at all.
        send_mock.assert_called_once()
        self.assertIsNone(send_mock.call_args.kwargs["basalt_slot_lease"])
        self.assertEqual(send_mock.call_args.kwargs["model"], "qwen4")

    def test_at_the_cap_with_openrouter_down_it_returns_409_spillover_unavailable(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)

        status, body, send_mock = self._launch(
            runs_dir, routes=[_BASALT_ROUTE, _BLOCKED_QWEN_ROUTE]
        )

        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "local_basalt_spillover_unavailable")
        self.assertEqual(body["spillover_from"], "local-basalt")
        self.assertEqual(body["spillover_reason"], "local_basalt_cap_reached")
        self.assertEqual(body["local_basalt_active_at_launch"], 4)
        self.assertEqual(body["local_basalt_cap"], 4)
        self.assertIn("OpenRouter", body["error"])
        send_mock.assert_not_called()
        # Nothing was written for a run that never started.
        self.assertEqual(list(runs_dir.glob("*.meta.json")), [])

    def test_at_the_cap_with_spillover_disabled_it_returns_409_cap_reached(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 4)
        cap_cfg = dict(CAP_CFG, allow_openrouter_spillover=False)

        status, body, send_mock = self._launch(
            runs_dir, cap_cfg=cap_cfg, routes=[_BASALT_ROUTE]
        )

        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "local_basalt_cap_reached")
        self.assertEqual(body["local_basalt_active_at_launch"], 4)
        self.assertEqual(body["local_basalt_cap"], 4)
        self.assertNotIn("spillover_to", body)
        send_mock.assert_not_called()
        # resolve_execution_route was only ever asked about local-basalt.
        self.assertEqual(list(runs_dir.glob("*.meta.json")), [])

    def test_a_disabled_spillover_still_launches_while_slots_are_free(self):
        runs_dir = self._runs_dir()
        cap_cfg = dict(CAP_CFG, allow_openrouter_spillover=False)
        status, body, send_mock = self._launch(runs_dir, cap_cfg=cap_cfg, routes=[_BASALT_ROUTE])
        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "local-basalt")
        self.assertIsInstance(
            send_mock.call_args.kwargs["basalt_slot_lease"], _bs.BasaltSlotLease
        )

    def test_a_cap_of_one_spills_on_the_second_concurrent_pup(self):
        runs_dir = self._runs_dir()
        self._hold_slots(runs_dir, 1, cap=1)
        cap_cfg = dict(CAP_CFG, max_concurrent=1)

        status, body, _send = self._launch(runs_dir, cap_cfg=cap_cfg, routes=[_BASALT_ROUTE, _QWEN_ROUTE])
        self.assertEqual(status, 202, body)
        meta = self._read_meta(runs_dir, body["run_id"])
        self.assertEqual(meta["local_basalt_active_at_launch"], 1)
        self.assertEqual(meta["local_basalt_cap"], 1)
        self.assertEqual(meta["spillover_to"], "qwen4")

    def test_a_failed_warm_send_releases_the_acquired_slot(self):
        runs_dir = self._runs_dir()
        boom = RuntimeError("warm pool refused the turn")

        with self.assertRaises(RuntimeError) as caught:
            self._launch(runs_dir, routes=[_BASALT_ROUTE], send_side_effect=boom)
        self.assertIs(caught.exception, boom)

        # Zero leak: the slot file is gone and the slots dir is empty.
        self.assertFalse(self._slot_lock(runs_dir, 1).exists())
        self.assertEqual(list(self._slots_dir(runs_dir).iterdir()), [])
        # A later Pup can still take slot 1.
        lease, active, acquired = _bs.acquire_slot(runs_dir, "run-after", cap=4)
        self.assertTrue(acquired)
        self.assertEqual(lease.slot, 1)
        self.assertEqual(active, 0)

    def test_a_non_basalt_model_never_touches_the_slot_manager(self):
        runs_dir = self._runs_dir()
        vllm_route = dict(_BASALT_ROUTE, effective_model="local-vllm",
                          resolved_route="vLLM/qwen4-35b-a3b",
                          transport="local_http")
        with mock.patch.object(
            _bs, "read_local_basalt_cap_config",
            side_effect=AssertionError("the cap must not be read for a cloud model"),
        ), mock.patch.object(
            _bs, "acquire_slot",
            side_effect=AssertionError("no slot may be leased for a cloud model"),
        ):
            status, body, send_mock = self._launch(
                runs_dir, routes=[vllm_route], cap_cfg=dict(CAP_CFG)
            )
        self.assertEqual(status, 202, body)
        self.assertEqual(body["model"], "local-vllm")
        self.assertIsNone(send_mock.call_args.kwargs["basalt_slot_lease"])
        self.assertFalse(self._slots_dir(runs_dir).exists())


# ---------------------------------------------------------------------------
# Group 3: fleet planner + retro audit telemetry surfaces
# ---------------------------------------------------------------------------


class TestFleetSnapshotSpilloverCounters(BasaltCapIsolationCase):

    def _pup(self, sid, *, model, resolved_model=None, status="running", **extra):
        row = {
            "id": sid,
            "role": "pup",
            "status": status,
            "model": model,
            "resolved_model": resolved_model or model,
        }
        if status != "running":
            row["finished_at"] = _ANALYTICS_NOW.isoformat()
        row.update(extra)
        return row

    def test_snapshot_separates_live_cap_spillovers_from_history(self):
        sessions = [
            self._pup(f"basalt-{i}", model="local-basalt",
                      resolved_model="basalt/qwen4-35b-a3b")
            for i in range(4)
        ]
        sessions.append(self._pup(
            "spilled-live", model="qwen4",
            resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
            spillover_from="local-basalt",
            spillover_reason="local_basalt_cap_reached",
        ))
        for i in range(2):
            sessions.append(self._pup(
                f"spilled-done-{i}", model="qwen4", status="done",
                resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
                spillover_from="local-basalt",
                spillover_reason="local_basalt_cap_reached",
            ))

        snap = _fp.build_fleet_snapshot(
            sessions=sessions, spend_guard={}, projects=[], beads_by_project={},
            now_epoch=1_760_000_000.0,
        )
        workers = snap["workers"]
        self.assertEqual(workers["active_basalt_pups"], 4)
        self.assertEqual(workers["active_cap_spillover_pups"], 1)
        self.assertEqual(workers["total_spillover_runs"], 3)
        # The live spilled Pup is an OpenRouter worker, not a Basalt seat.
        self.assertEqual(workers["active_spillover_pups"], 1)
        # Seats count *running* sessions only: 4 Basalt Pups + the 1 spilled Pup.
        self.assertEqual(workers["active_pups"], 5)
        self.assertEqual(workers["basalt_slot_cap"], _fp.SAFE_BASALT_PUP_CAP)
        self.assertEqual(workers["basalt_slots_available"], 0)
        self.assertIn("Full: 4 of 4", workers["basalt_slot_label"])

    def test_snapshot_reports_zero_spillovers_for_a_healthy_fleet(self):
        sessions = [
            self._pup(f"basalt-{i}", model="local-basalt",
                      resolved_model="basalt/qwen4-35b-a3b")
            for i in range(2)
        ]
        snap = _fp.build_fleet_snapshot(
            sessions=sessions, spend_guard={}, projects=[], beads_by_project={},
            now_epoch=1_760_000_000.0,
        )
        workers = snap["workers"]
        self.assertEqual(workers["active_basalt_pups"], 2)
        self.assertEqual(workers["active_cap_spillover_pups"], 0)
        self.assertEqual(workers["total_spillover_runs"], 0)
        self.assertEqual(workers["basalt_slots_available"], 2)

    def test_snapshot_flags_an_overcommitted_basalt_fleet(self):
        sessions = [
            self._pup(f"basalt-{i}", model="local-basalt",
                      resolved_model="basalt/qwen4-35b-a3b")
            for i in range(6)
        ]
        snap = _fp.build_fleet_snapshot(
            sessions=sessions, spend_guard={}, projects=[], beads_by_project={},
            now_epoch=1_760_000_000.0,
        )
        workers = snap["workers"]
        self.assertEqual(workers["active_basalt_pups"], 6)
        self.assertEqual(workers["basalt_slots_available"], 0)
        codes = [w["code"] for w in snap["warnings"]]
        self.assertIn("basalt_slots_overcommitted", codes)


class TestRetroAuditSpilloverTelemetry(BasaltCapIsolationCase):

    _UTC = datetime.timezone.utc

    def _write_run(self, runs_dir, run_id, meta):
        runs_dir.mkdir(parents=True, exist_ok=True)
        path = runs_dir / f"{run_id}.meta.json"
        path.write_text(json.dumps(meta), encoding="utf-8", newline="\n")
        return path

    def _meta(self, run_id, **overrides):
        now = datetime.datetime.now(self._UTC)
        base = {
            "run_id": run_id,
            "label": f"label-{run_id}",
            "auto_title": f"title-{run_id}",
            "model": "local-basalt",
            "resolved_model": "basalt/qwen4-35b-a3b",
            "cwd": "C:/code/example",
            "role": "pup",
            "effort": "medium",
            "parent_session_id": "harness:beta-lead-1",
            "status": "done",
            "started_at": (now - datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
            "updated_at": (now - datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "finished_at": (now - datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "duration_s": 200.0,
            "usage": None,
        }
        base.update(overrides)
        return base

    def _audit(self, runs_dir):
        return retro.audit_runs(
            runs_dir=runs_dir, since="24h", role="pup",
            now=datetime.datetime.now(self._UTC),
        )

    def test_analyzed_runs_carry_the_spillover_telemetry_and_rate(self):
        runs_dir = self._tmp_dir("retro") / "runs"
        self._write_run(runs_dir, "run-clean-1", self._meta("run-clean-1"))
        self._write_run(runs_dir, "run-clean-2", self._meta("run-clean-2"))
        self._write_run(runs_dir, "run-spill", self._meta(
            "run-spill",
            model="qwen4",
            resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
            spillover_from="local-basalt",
            spillover_to="qwen4",
            spillover_reason="local_basalt_cap_reached",
            local_basalt_active_at_launch=4,
            local_basalt_cap=4,
            spillover_chain_attempted=["qwen4", "deepseek", "glm"],
        ))

        report = self._audit(runs_dir)
        self.assertEqual(report["warnings"], [])
        by_id = {run["run_id"]: run for run in report["runs"]}
        self.assertEqual(sorted(by_id), ["run-clean-1", "run-clean-2", "run-spill"])

        spilled = by_id["run-spill"]
        self.assertEqual(spilled["spillover_from"], "local-basalt")
        self.assertEqual(spilled["spillover_to"], "qwen4")
        self.assertEqual(spilled["spillover_reason"], "local_basalt_cap_reached")
        self.assertEqual(spilled["local_basalt_active_at_launch"], 4)
        self.assertEqual(spilled["local_basalt_cap"], 4)
        self.assertTrue(spilled["spilled_over"])

        for clean_id in ("run-clean-1", "run-clean-2"):
            clean = by_id[clean_id]
            self.assertEqual(clean["spillover_from"], "")
            self.assertEqual(clean["spillover_to"], "")
            self.assertEqual(clean["spillover_reason"], "")
            self.assertIsNone(clean["local_basalt_active_at_launch"])
            self.assertIsNone(clean["local_basalt_cap"])
            self.assertFalse(clean["spilled_over"])

        overall = report["overall"]
        self.assertEqual(overall["counts"]["total"], 3)
        self.assertEqual(overall["counts"]["spillover"], 1)
        self.assertEqual(overall["spillover_rate"], 0.333)
        self.assertEqual(overall["counts"]["done"], 3)

    def test_a_reason_without_a_from_model_still_flags_the_run(self):
        runs_dir = self._tmp_dir("retro") / "runs"
        self._write_run(runs_dir, "run-reason", self._meta(
            "run-reason",
            model="qwen4",
            resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
            spillover_reason="local_basalt_cap_reached",
            local_basalt_active_at_launch=5,
            local_basalt_cap=4,
        ))
        report = self._audit(runs_dir)
        run = report["runs"][0]
        self.assertTrue(run["spilled_over"])
        self.assertEqual(run["spillover_from"], "")
        self.assertEqual(report["overall"]["counts"]["spillover"], 1)
        self.assertEqual(report["overall"]["spillover_rate"], 1.0)

    def test_a_clean_fleet_reports_a_zero_spillover_rate(self):
        runs_dir = self._tmp_dir("retro") / "runs"
        for i in range(3):
            self._write_run(runs_dir, f"run-clean-{i}", self._meta(f"run-clean-{i}"))
        report = self._audit(runs_dir)
        self.assertEqual(report["overall"]["counts"]["total"], 3)
        self.assertEqual(report["overall"]["counts"]["spillover"], 0)
        self.assertEqual(report["overall"]["spillover_rate"], 0.0)
        for run in report["runs"]:
            self.assertFalse(run["spilled_over"])

    def test_spillover_metrics_are_rendered_into_the_markdown_report(self):
        runs_dir = self._tmp_dir("retro") / "runs"
        self._write_run(runs_dir, "run-clean", self._meta("run-clean"))
        self._write_run(runs_dir, "run-spill", self._meta(
            "run-spill",
            model="qwen4",
            resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
            spillover_from="local-basalt",
            spillover_to="qwen4",
            spillover_reason="local_basalt_cap_reached",
            local_basalt_active_at_launch=4,
            local_basalt_cap=4,
        ))
        report = self._audit(runs_dir)
        markdown = retro.render_markdown(report)
        self.assertIsInstance(markdown, str)
        self.assertTrue(markdown.strip())
        self.assertIn("spill", markdown.lower())


class TestRoleAwareBasaltSlotsAndQueueing(BasaltCapIsolationCase):
    """Role-aware 2B/2R slot acquisition, queueing, and config parity (wp-4yc.5)."""

    def test_role_aware_2b_2r_caps_and_denial_reasons(self):
        runs_dir = self._runs_dir()

        b1 = _bs.acquire_slot_detailed(runs_dir, "b-1", role="pup", cap=4, builder_cap=2, reviewer_cap=2)
        b2 = _bs.acquire_slot_detailed(runs_dir, "b-2", role="worker", cap=4, builder_cap=2, reviewer_cap=2)
        self.assertTrue(b1["acquired"] and b2["acquired"])
        self.addCleanup(b1["lease"].release)
        self.addCleanup(b2["lease"].release)

        # 3rd builder is denied even while 2 total slots remain free for reviewers.
        b3 = _bs.acquire_slot_detailed(runs_dir, "b-3", role="pup", cap=4, builder_cap=2, reviewer_cap=2)
        self.assertFalse(b3["acquired"])
        self.assertEqual(b3["denied_reason"], _bs.SPILLOVER_REASON_BUILDER_CAP_REACHED)
        self.assertEqual(b3["active_role"], 2)
        self.assertEqual(b3["active_total"], 2)

        # Reviewers still have 2 free slots.
        self.assertTrue(_bs.has_free_reviewer_slot(runs_dir, cap=4, reviewer_cap=2))
        r1 = _bs.acquire_slot_detailed(runs_dir, "r-1", role="reviewer", cap=4, builder_cap=2, reviewer_cap=2)
        r2 = _bs.acquire_slot_detailed(runs_dir, "r-2", role="reviewer", cap=4, builder_cap=2, reviewer_cap=2)
        self.assertTrue(r1["acquired"] and r2["acquired"])
        self.addCleanup(r1["lease"].release)
        self.addCleanup(r2["lease"].release)

        self.assertFalse(_bs.has_free_reviewer_slot(runs_dir, cap=4, reviewer_cap=2))
        r3 = _bs.acquire_slot_detailed(runs_dir, "r-3", role="reviewer", cap=4, builder_cap=2, reviewer_cap=2)
        self.assertFalse(r3["acquired"])
        self.assertEqual(r3["denied_reason"], _bs.SPILLOVER_REASON_REVIEWER_CAP_REACHED)

        view = _bs.inspect_active_slots(runs_dir)
        self.assertEqual(view["total_active"], 4)
        self.assertEqual(view["active_builders"], 2)
        self.assertEqual(view["active_reviewers"], 2)
        self.assertEqual(
            sorted(p.name for p in self._slots_dir(runs_dir).iterdir()),
            ["slot-1.lock", "slot-2.lock", "slot-3.lock", "slot-4.lock"],
        )

    def test_eight_threads_4b_4r_race_yields_exact_2b_2r(self):
        runs_dir = self._runs_dir()
        barrier = threading.Barrier(8)
        outcomes = [None] * 8

        def racer(idx, role):
            barrier.wait(timeout=15)
            outcomes[idx] = _bs.acquire_slot_detailed(
                runs_dir, f"race-{role}-{idx}", role=role, cap=4, builder_cap=2, reviewer_cap=2
            )

        threads = [
            threading.Thread(target=racer, args=(i, "pup" if i < 4 else "reviewer"))
            for i in range(8)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)

        b_wins = [o for o in outcomes[:4] if o["acquired"]]
        r_wins = [o for o in outcomes[4:] if o["acquired"]]
        for o in b_wins + r_wins:
            self.addCleanup(o["lease"].release)
        self.assertEqual(len(b_wins), 2)
        self.assertEqual(len(r_wins), 2)

    def test_wait_timeout_queues_cleanly_until_slot_releases(self):
        runs_dir = self._runs_dir()
        b1 = _bs.acquire_slot_detailed(runs_dir, "qb-1", role="pup", cap=4, builder_cap=2, reviewer_cap=2)
        b2 = _bs.acquire_slot_detailed(runs_dir, "qb-2", role="pup", cap=4, builder_cap=2, reviewer_cap=2)
        self.addCleanup(b2["lease"].release)

        def release_soon():
            time.sleep(0.08)
            b1["lease"].release()

        t = threading.Thread(target=release_soon)
        t.start()
        b3 = _bs.acquire_slot_detailed(
            runs_dir, "qb-3", role="pup", cap=4, builder_cap=2, reviewer_cap=2,
            wait_timeout_s=1.0, poll_interval_s=0.02,
        )
        t.join(timeout=5)
        self.assertTrue(b3["acquired"])
        self.addCleanup(b3["lease"].release)
        self.assertGreaterEqual(b3["waited_s"], 0.05)

    def test_role_cap_config_defaults_and_overrides(self):
        repo = self._tmp_dir("role-repo")
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home, repo_root=repo, env={}
        )
        self.assertEqual(cfg["max_builders"], 2)
        self.assertEqual(cfg["max_reviewers"], 2)
        self.assertEqual(cfg["builder_spillover_policy"], "queue")

        cfg_env = _bs.read_local_basalt_cap_config(
            claude_home=self.claude_home,
            repo_root=repo,
            fleet_policy_cfg={"max_basalt_builders": 3, "max_basalt_reviewers": 1, "builder_spillover_policy": "spillover"},
            env={"WOLFE_LOCAL_BASALT_MAX_BUILDERS": "1"},
        )
        self.assertEqual(cfg_env["max_builders"], 1)
        self.assertEqual(cfg_env["max_reviewers"], 1)
        self.assertEqual(cfg_env["builder_spillover_policy"], "spillover")


if __name__ == "__main__":
    unittest.main(verbosity=2)
