"""Hermetic regression tests for the wp-4y0.42 phase-2 production hook wiring.

Two blockers these tests pin down:

1. **Server-side ``srv`` binding.** ``server.py`` also runs as ``__main__``, so
   ``agy_lifecycle._resolve_srv(None)``'s ``sys.modules.get("server")`` fallback
   misses the live module. Without an explicit ``srv=sys.modules[__name__]``
   binding the boot reconcile, the hung-child watchdog thread and the pre-spawn
   retirement would all run with ``srv=None``: no in-flight protection, no
   ``_reconcile_harness_status`` oracle, no lock-protected meta writes and no
   runs dir for the watchdog.
2. **Failover hook data shape.** ``notify_project_failover`` receives
   ``interrupted_threads`` as the dicts produced by ``find_interrupted_pack_threads``
   (``{"id": "harness:<run_id>", ...}``). The retirement hook must extract the
   ``id`` (bare string ids are also accepted); ``str(dict)`` never starts with
   ``harness:``, so a naive ``str(_ith)`` retires nothing.

Hermeticity: ``tests._isolation.install_test_sandbox()`` is installed at module
import; every state path lives in a throwaway sandbox. The server thread tests
replace the thread targets with recorders, so no real watchdog loop, orphan
sweep or agy process is ever started, and no real host PID is inspected or
signalled. Run ids stay in the fake 900xx range used across the agy suite.
"""

from __future__ import annotations

import inspect
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT_DIR / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import agy_lifecycle as _al  # noqa: E402
import pack_failover as _pf  # noqa: E402
import server as _server  # noqa: E402


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class _Recorder:
    """Call recorder that also signals arrival (for thread joins)."""

    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []
        self.arrived = threading.Event()

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        self.arrived.set()
        return {"ok": True}


class _FakeSrv:
    """Minimal srv double: records the Lead Alpha wake call, never touches I/O."""

    def __init__(self):
        self.wake_calls: list[dict] = []

    def _wake_failover_lead_alpha(self, proj, evt, *, wake_if_offline=False,
                                  interrupted_threads=None):
        self.wake_calls.append({
            "proj": proj,
            "evt": evt,
            "wake_if_offline": wake_if_offline,
            "interrupted_threads": interrupted_threads,
        })
        return True, "woke"


class _SpawnStopped(Exception):
    """Raised by the patched model resolver to halt the spawn after the hook."""


# ---------------------------------------------------------------------------
# A. pack_failover.notify_project_failover retirement hook
# ---------------------------------------------------------------------------

class TestFailoverHookThreadShape(unittest.TestCase):
    def _proj_evt_sessions(self):
        """Project/event/session fixtures; the real attribution inputs."""
        proj = {
            "id": "proj-1",
            "name": "Proj",
            "packs": [
                {"id": "pack_from", "slug": "old"},
                {"id": "pack_to", "slug": "new"},
            ],
            "thread_packs": {
                "harness:run90001": "pack_from",
                "harness:run90005": "pack_to",
            },
        }
        evt = {
            "id": "evt-1",
            "project_id": "proj-1",
            "from_pack_id": "pack_from",
            "to_pack_id": "pack_to",
            "reason": "5h cap",
        }
        sessions = [
            {"id": "harness:run90001", "title": "Pup one", "status": "running", "tier": "pup"},
            # Attributed to the *new* pack: not interrupted, must stay untouched.
            {"id": "harness:run90005", "title": "Pup two", "status": "running", "tier": "pup"},
            # Archived: excluded from the interrupted list.
            {"id": "harness:run90002", "title": "Gone", "status": "running",
             "tier": "pup", "archived": True},
        ]
        return proj, evt, sessions

    def test_discovery_yields_dict_shape_with_id_key(self):
        proj, evt, sessions = self._proj_evt_sessions()
        found = _pf.find_interrupted_pack_threads(
            "proj-1", "pack_from", sessions=sessions, proj=proj
        )
        # The real hook data shape: a list of dicts, ids under the "id" key.
        self.assertEqual([t["id"] for t in found], ["harness:run90001"])
        self.assertTrue(all(isinstance(t, dict) for t in found))

    def test_hook_retires_dict_shaped_interrupted_threads(self):
        proj, evt, sessions = self._proj_evt_sessions()
        srv = _FakeSrv()
        rec = _Recorder()
        with mock.patch.object(_al, "retire_prior_run_tree", side_effect=rec), \
             mock.patch.object(_pf, "post_failover_ops_pulse_event", return_value=None):
            res = _pf.notify_project_failover(proj, evt, srv=srv, sessions=sessions)
        # Discovered dicts must be retired by their extracted id — str(dict)
        # alone never starts with "harness:" and would retire nothing.
        self.assertEqual([c[0] for c in rec.calls], [("harness:run90001",)])
        self.assertEqual(rec.calls[0][1]["context"], "failover")
        self.assertIs(rec.calls[0][1]["srv"], srv)
        # The wake path still receives the original dicts untouched.
        self.assertEqual(srv.wake_calls[0]["interrupted_threads"],
                         [t for t in res["interrupted"]])
        self.assertEqual(res["wake_status"], "woke")

    def test_hook_accepts_bare_string_ids(self):
        proj, evt, _sessions = self._proj_evt_sessions()
        srv = _FakeSrv()
        rec = _Recorder()
        with mock.patch.object(_al, "retire_prior_run_tree", side_effect=rec), \
             mock.patch.object(_pf, "post_failover_ops_pulse_event", return_value=None):
            _pf.notify_project_failover(
                proj, evt, srv=srv,
                interrupted_threads=["harness:run90007", "  harness:run90008  "],
            )
        self.assertEqual([c[0] for c in rec.calls],
                         [("harness:run90007",), ("harness:run90008",)])

    def test_hook_skips_non_harness_and_malformed_entries(self):
        proj, evt, _sessions = self._proj_evt_sessions()
        srv = _FakeSrv()
        rec = _Recorder()
        entries = [
            {"id": "claude-cli-1", "title": "not an agy run"},
            {"title": "no id key"},
            {"id": "   "},
            None,
            "plain-thread",
            42,
        ]
        with mock.patch.object(_al, "retire_prior_run_tree", side_effect=rec), \
             mock.patch.object(_pf, "post_failover_ops_pulse_event", return_value=None):
            _pf.notify_project_failover(
                proj, evt, srv=srv, interrupted_threads=entries
            )
        self.assertEqual(rec.calls, [])

    def test_hook_swallows_retirement_errors_without_breaking_wake(self):
        proj, evt, _sessions = self._proj_evt_sessions()
        srv = _FakeSrv()

        def _boom(*_a, **_kw):
            raise RuntimeError("retire exploded")

        with mock.patch.object(_al, "retire_prior_run_tree", side_effect=_boom), \
             mock.patch.object(_pf, "post_failover_ops_pulse_event", return_value=None):
            res = _pf.notify_project_failover(
                proj, evt, srv=srv, interrupted_threads=["harness:run90009"]
            )
        self.assertEqual(res["wake_status"], "woke")


# ---------------------------------------------------------------------------
# B. server.py argument wiring (boot sweep, watchdog thread, pre-spawn retire)
# ---------------------------------------------------------------------------

class TestServerSrvBinding(unittest.TestCase):
    def test_boot_sweep_binds_server_module_to_reconcile(self):
        rec = _Recorder()

        def _fake_sweep(**_kw):
            return {"ok": True, "dry_run": False, "scanned": 0, "orphans_found": 0,
                    "orphans_reaped": 0, "errors": []}

        with mock.patch.dict(os.environ, {
                 "WOLFEDEN_DISABLE_AGY_BOOT_SWEEP": "0",
                 "WOLFEDEN_DISABLE_AGY_HOST_SWEEP": "0"}), \
             mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_server._agy_reaper, "sweep_dead_parent_agy_orphans",
                               side_effect=_fake_sweep), \
             mock.patch.object(_server._agy_lifecycle, "reconcile_boot_stale_runs",
                               side_effect=rec):
            t = _server._start_agy_boot_sweep_thread()
            self.assertIsNotNone(t)
            t.join(timeout=5.0)
        self.assertTrue(rec.arrived.is_set())
        self.assertEqual(len(rec.calls), 1)
        args, kwargs = rec.calls[0]
        self.assertEqual(pathlib.Path(str(args[0])), pathlib.Path(str(_server.RUNS_DIR)))
        # The live server module must be bound — not None, not a stale copy.
        self.assertIs(kwargs.get("srv"), _server)

    def test_watchdog_thread_binds_server_module(self):
        rec = _Recorder()
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_HOST_SWEEP": "0"}), \
             mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_server._agy_lifecycle, "start_watchdog_loop",
                               side_effect=rec):
            t = _server._start_agy_hung_child_watchdog_thread()
            self.assertIsNotNone(t)
            t.join(timeout=5.0)
        self.assertTrue(rec.arrived.is_set())
        self.assertEqual(len(rec.calls), 1)
        args, kwargs = rec.calls[0]
        self.assertEqual(args, (_server._LOOPS_STOP_EVENT,))
        self.assertIs(kwargs.get("srv"), _server)

    def test_pre_spawn_retire_binds_server_module(self):
        rec = _Recorder()
        with mock.patch.object(_server._providers, "_find_agy_bin",
                               return_value="C:/fake/agy.exe"), \
             mock.patch.object(_server._agy_lifecycle, "retire_prior_run_tree",
                               side_effect=rec), \
             mock.patch.object(_server._providers, "resolve_agy_model",
                               side_effect=_SpawnStopped("halt after the hook")):
            try:
                _server._spawn_agy_run_thread(
                    "run90004", "model-x", tempfile.gettempdir(), "hello"
                )
            except _SpawnStopped:
                pass
            else:
                self.fail("expected the spawn to halt after the retirement hook")
        self.assertEqual(len(rec.calls), 1)
        args, kwargs = rec.calls[0]
        self.assertEqual(args, ("run90004",))
        self.assertEqual(kwargs.get("context"), "pre_spawn")
        self.assertIs(kwargs.get("srv"), _server)
        self.assertEqual(
            pathlib.Path(str(kwargs.get("meta_path"))),
            pathlib.Path(str(_server.RUNS_DIR)) / "run90004.meta.json",
        )
        self.assertEqual(
            pathlib.Path(str(kwargs.get("events_path"))),
            pathlib.Path(str(_server.RUNS_DIR)) / "run90004.events.jsonl",
        )

    def test_starters_bind_via_sys_modules_name_not_a_hardcoded_name(self):
        # Running as __main__ makes sys.modules.get("server") unreliable; the
        # wiring must use the name-agnostic sys.modules[__name__] idiom so the
        # bound module is the live one in every launch mode.
        for fn in (_server._start_agy_boot_sweep_thread,
                   _server._start_agy_hung_child_watchdog_thread,
                   _server._spawn_agy_run_thread):
            with self.subTest(fn=fn.__name__):
                self.assertIn("sys.modules[__name__]", inspect.getsource(fn))

    def test_watchdog_loop_forwards_srv_kwarg_to_watchdog(self):
        # The thread passes kwargs={"srv": ...}: prove the loop consumes it and
        # hands it to the watchdog constructor. The pre-set stop event makes
        # the loop exit on its first check — no scan, no sleep, no real I/O.
        sentinel_srv = object()
        created: list = []

        class _SpyWatchdog:
            def __init__(self, srv, **_kw):
                created.append(srv)
                self.config = {"scan_interval_sec": 0.01}

            def scan_once(self):
                return {"ok": True}

        ev = threading.Event()
        ev.set()
        with mock.patch.object(_al, "HungChildWatchdog", _SpyWatchdog):
            _al.start_watchdog_loop(ev, srv=sentinel_srv)
        self.assertEqual(created, [sentinel_srv])

    def test_resolve_srv_fallback_cannot_see_a_main_launched_server(self):
        # Documents the failure mode the explicit binding fixes: with the server
        # loaded as __main__ (no "server" entry), the fallback resolves None —
        # only an injected srv survives.
        missing = object()
        saved = sys.modules.get("server", missing)
        try:
            if saved is not missing:
                sys.modules.pop("server", None)
            self.assertIsNone(_al._resolve_srv(None))
            sentinel = object()
            self.assertIs(_al._resolve_srv(sentinel), sentinel)
        finally:
            if saved is not missing:
                sys.modules["server"] = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)