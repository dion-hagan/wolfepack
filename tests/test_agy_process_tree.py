"""Hermetic unit tests for wp-4y0.42 phase 1: process-tree-aware agy termination.

Covers:
1. Descendant snapshot (BFS over pid/ppid rows): cycle-safe, depth-capped,
   protected (sentinels, self, root ancestors, the root itself) always excluded.
2. PID-reuse identity tokens: Linux ``/proc`` starttime parsing, Windows
   creation-time token, and the "never signal an unverified PID" policy.
3. ``terminate_process_tree`` sequencer: snapshot BEFORE the root is signalled,
   graceful POSIX SIGTERM (root/group/descendants), bounded grace, and the
   force phase that runs even when the root exited cleanly.
4. Windows helpers: CTRL_BREAK_EVENT only with a provably-owned process group
   (never group 0), identity-safe ``TerminateProcess`` with ``taskkill /F``
   (no ``/T``) fallback, Job Object create/assign/close with KILL_ON_JOB_CLOSE.
5. Lifecycle wiring: job binding at ``register_agy_proc`` (real Popen only),
   job close at finalize/terminate/reap, tree-vs-legacy gating in
   ``terminate_agy_proc``/``finalize_agy_proc``.

Hermeticity: ``tests._isolation.install_test_sandbox()`` is installed at module
import. Every PID used here is a fake (91xxxx range) and every OS-facing
operation — enumeration, liveness, identity, signalling, force, group signals,
Win32 API — is injected or mocked. No real host PID is ever inspected,
signalled or terminated, and no live home state is touched.
"""

from __future__ import annotations

import ctypes
import os
import pathlib
import signal
import subprocess
import sys
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT_DIR / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import agy_reaper as _agy_reaper  # noqa: E402

# Fake PIDs only — never real host PIDs. All OS-facing calls are injected/mocked.
ROOT_PID = 910001
CHILD_PID = 910002
GRANDCHILD_PID = 910003
CHILD2_PID = 910004
# Match the values agy_reaper computes via getattr(signal, ..., default) on this
# host (Windows has no SIGKILL; both hosts agree on the effective numbers).
SIGTERM_K = getattr(signal, "SIGTERM", 15)
SIGKILL_K = getattr(signal, "SIGKILL", 9)


# ---------------------------------------------------------------------------
# Test doubles (zero real OS processes)
# ---------------------------------------------------------------------------

class _FakeClock:
    """Monotonic clock + sleep that advance in lockstep (no real waiting)."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += float(seconds)


class _FakeWorld:
    """Recorded stand-in for the OS side of ``terminate_process_tree``.

    Enumeration, liveness, identity, group signals, per-PID signals and force
    kills are all injected closures operating on this in-memory state — no real
    PID is ever touched.
    """

    def __init__(self, *, alive, descendants, stubborn=frozenset(),
                 reuse_pids=frozenset(), descendant_rows=None):
        self.alive = set(alive)
        self.descendants = list(descendants)
        self.stubborn = set(stubborn)
        self.reuse_pids = set(reuse_pids)
        self.descendant_rows = descendant_rows
        self.events: list[tuple] = []
        pids = sorted(set(alive) | set(descendants))
        self._tokens = {p: 1000 + i for i, p in enumerate(pids)}
        self._captures: dict[int, int] = {}

    def snapshot(self, root_pid: int):
        self.events.append(("snapshot", root_pid))
        if self.descendant_rows is not None:
            return [dict(r) if isinstance(r, dict) else r for r in self.descendant_rows]
        return [{"pid": p, "ppid": root_pid, "depth": 1} for p in self.descendants]

    def identity(self, pid: int):
        self.events.append(("capture", pid))
        self._captures[pid] = self._captures.get(pid, 0) + 1
        token = self._tokens.get(pid)
        if token is None:
            return None
        if pid in self.reuse_pids and self._captures[pid] > 1:
            return token + 777  # PID was reused: a different process now.
        return token

    def alive_fn(self, pid: int) -> bool:
        return pid in self.alive

    def signal_fn(self, pid: int, sig: int) -> bool:
        self.events.append(("signal", pid, sig))
        if pid not in self.stubborn:
            self.alive.discard(pid)
        return True

    def force_fn(self, pid: int) -> bool:
        self.events.append(("force", pid))
        self.alive.discard(pid)
        return True

    def group_fn(self, pid: int, force: bool, proc=None) -> bool:
        self.events.append(("group", force))
        return True

    # Convenience views ------------------------------------------------------
    def signals(self):
        return [(e[1], e[2]) for e in self.events if e[0] == "signal"]

    def forces(self):
        return [e[1] for e in self.events if e[0] == "force"]

    def groups(self):
        return [e[1] for e in self.events if e[0] == "group"]

    def kinds(self):
        return [e[0] for e in self.events]


class _ShimPopen(subprocess.Popen):
    """Popen subclass instance that never spawned an OS process.

    Passes the real-``Popen`` isinstance gates (job binding, tree logic) while
    every lifecycle method stays under test control — no real process exists.
    """

    def __init__(self, pid: int, *, returncode=None, creationflags=0, handle=None):
        self.pid = pid
        self._rc = returncode
        self.creationflags = creationflags
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls = 0
        if handle is not None:
            self._handle = handle

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self._rc is None:
            if timeout is None:
                self._rc = 0
            else:
                raise subprocess.TimeoutExpired(cmd="agy", timeout=timeout)
        return self._rc

    def terminate(self):
        self.terminate_calls += 1
        if self._rc is None:
            self._rc = -SIGTERM_K

    def kill(self):
        self.kill_calls += 1
        self._rc = -SIGKILL_K


class _DuckFakeProc:
    """Duck-typed fake (NOT a Popen): must always take the legacy path."""

    def __init__(self, pid: int, *, exits_on_terminate=True):
        self.pid = pid
        self._rc = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self._exits_on_terminate = exits_on_terminate

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        return self._rc

    def terminate(self):
        self.terminate_calls += 1
        if self._exits_on_terminate:
            self._rc = 0

    def kill(self):
        self.kill_calls += 1
        self._rc = -SIGKILL_K


def _fake_win_api(handlers):
    """Build a ``(fn, calls)`` pair mimicking ``_agy_reaper._win_api``."""
    calls: list[tuple[str, tuple]] = []

    def fake(name: str):
        handler = handlers.get(name)
        if handler is None:
            return None

        def invoke(*args):
            calls.append((name, args))
            return handler(*args)

        return invoke

    return fake, calls


class _TreeTestBase(unittest.TestCase):
    """Shared cleanup: registry + Job-handle bookkeeping (no syscalls)."""

    def setUp(self):
        _agy_reaper.reset_tracked_agy_procs()
        with _agy_reaper._JOB_LOCK:
            _agy_reaper._OPEN_JOB_HANDLES.clear()
            _agy_reaper._JOB_HANDLES_BY_PID.clear()

    def tearDown(self):
        _agy_reaper.reset_tracked_agy_procs()
        with _agy_reaper._JOB_LOCK:
            _agy_reaper._OPEN_JOB_HANDLES.clear()
            _agy_reaper._JOB_HANDLES_BY_PID.clear()


def _run_tree(world, root_pid=ROOT_PID, *, grace_sec=0.3, clock=None, proc=None):
    """Run the sequencer with every OS-facing step injected from ``world``."""
    clock = clock or _FakeClock()
    with mock.patch.object(os, "name", "posix"):
        result = _agy_reaper.terminate_process_tree(
            root_pid,
            proc=proc,
            grace_sec=grace_sec,
            _descendants_fn=world.snapshot,
            _identity_fn=world.identity,
            _alive_fn=world.alive_fn,
            _signal_fn=world.signal_fn,
            _force_fn=world.force_fn,
            _group_signal_fn=world.group_fn,
            _sleep_fn=clock.sleep,
            _monotonic_fn=clock.monotonic,
        )
    return result, clock


def _stat_line(starttime: int, comm: str = "worker") -> str:
    """A plausible ``/proc/<pid>/stat`` line: 22 fields, comm after the PID."""
    middle = ["S", "1", "1", "1", "0", "-1", "1077936128",
              "0", "0", "0", "0", "0", "0", "0", "0", "20", "0", "5", "0"]
    assert len(middle) == 19  # fields 3..21; starttime (field 22) is appended
    return "910001 (%s) %s %s 123456789" % (comm, " ".join(middle), starttime)


# ---------------------------------------------------------------------------
# 1. /proc starttime parsing (Linux identity token)
# ---------------------------------------------------------------------------

class TestProcStatStartToken(unittest.TestCase):

    def test_parses_starttime_field(self):
        with mock.patch("builtins.open",
                        mock.mock_open(read_data=_stat_line(987654).encode())) as m_open:
            self.assertEqual(_agy_reaper._proc_stat_start_token(910001), 987654)
        m_open.assert_called_once_with("/proc/910001/stat", "rb")

    def test_comm_with_parens_is_handled(self):
        # The standard /proc idiom: split after the LAST ')'.
        line = _stat_line(424242, comm="a ) b")
        with mock.patch("builtins.open", mock.mock_open(read_data=line.encode())):
            self.assertEqual(_agy_reaper._proc_stat_start_token(910001), 424242)

    def test_missing_proc_file_returns_none(self):
        with mock.patch("builtins.open", side_effect=OSError(2, "no such file")):
            self.assertIsNone(_agy_reaper._proc_stat_start_token(910001))

    def test_truncated_stat_returns_none(self):
        with mock.patch("builtins.open",
                        mock.mock_open(read_data=b"910001 (x) S 1\n")):
            self.assertIsNone(_agy_reaper._proc_stat_start_token(910001))

    def test_non_numeric_starttime_returns_none(self):
        # Field 22 (starttime) itself is the unparseable token.
        with mock.patch("builtins.open",
                        mock.mock_open(read_data=_stat_line("notanumber").encode())):
            self.assertIsNone(_agy_reaper._proc_stat_start_token(910001))


# ---------------------------------------------------------------------------
# 2. Identity-token dispatch & match policy
# ---------------------------------------------------------------------------

class TestPidIdentityToken(unittest.TestCase):

    def test_invalid_pids_return_none(self):
        for bad in (None, 0, -1, "x", True):
            self.assertIsNone(_agy_reaper._pid_identity_token(bad))

    def test_linux_uses_proc_starttime(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(sys, "platform", "linux"), \
             mock.patch.object(_agy_reaper, "_proc_stat_start_token", return_value=555):
            self.assertEqual(_agy_reaper._pid_identity_token(910001), 555)

    def test_windows_uses_creation_time(self):
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_process_creation_token", return_value=777):
            self.assertEqual(_agy_reaper._pid_identity_token(910001), 777)

    def test_macos_returns_none_best_effort(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(sys, "platform", "darwin"):
            self.assertIsNone(_agy_reaper._pid_identity_token(910001))


class TestIdentityMatches(unittest.TestCase):

    def test_unknown_token_is_best_effort_true(self):
        boom = mock.Mock(side_effect=AssertionError("must not be called"))
        self.assertTrue(_agy_reaper._identity_matches(910001, None, boom))

    def test_matching_token(self):
        self.assertTrue(_agy_reaper._identity_matches(910001, 123, lambda p: 123))

    def test_reused_pid_mismatch(self):
        self.assertFalse(_agy_reaper._identity_matches(910001, 123, lambda p: 456))

    def test_unreadable_now_is_conservative_false(self):
        self.assertFalse(_agy_reaper._identity_matches(910001, 123, lambda p: None))

    def test_identity_fn_error_is_false(self):
        def boom(pid):
            raise RuntimeError("boom")
        self.assertFalse(_agy_reaper._identity_matches(910001, 123, boom))


# ---------------------------------------------------------------------------
# 3. Descendant snapshot
# ---------------------------------------------------------------------------

class TestSnapshotDescendants(unittest.TestCase):

    def _rows(self):
        return [
            {"pid": 100, "ppid": 1},          # server-ish ancestor
            {"pid": ROOT_PID, "ppid": 100},   # the run root
            {"pid": CHILD_PID, "ppid": ROOT_PID},
            {"pid": GRANDCHILD_PID, "ppid": CHILD_PID},
            {"pid": CHILD2_PID, "ppid": ROOT_PID},
        ]

    def test_bfs_finds_all_descendants_with_depths(self):
        snaps = _agy_reaper.snapshot_descendants(ROOT_PID, _snapshot_fn=self._rows)
        by_pid = {row["pid"]: row["depth"] for row in snaps}
        self.assertEqual(by_pid, {CHILD_PID: 1, CHILD2_PID: 1, GRANDCHILD_PID: 2})

    def test_root_and_ancestors_are_never_included(self):
        snaps = _agy_reaper.snapshot_descendants(ROOT_PID, _snapshot_fn=self._rows)
        pids = {row["pid"] for row in snaps}
        self.assertNotIn(ROOT_PID, pids)
        self.assertNotIn(100, pids)

    def test_protected_pids_excluded(self):
        rows = self._rows() + [
            {"pid": os.getpid(), "ppid": ROOT_PID},
            {"pid": 1, "ppid": ROOT_PID},
            {"pid": 4, "ppid": ROOT_PID},
        ]
        snaps = _agy_reaper.snapshot_descendants(ROOT_PID, _snapshot_fn=lambda: rows)
        pids = {row["pid"] for row in snaps}
        self.assertNotIn(os.getpid(), pids)
        self.assertNotIn(1, pids)
        self.assertNotIn(4, pids)
        self.assertIn(CHILD_PID, pids)

    def test_ancestor_of_root_excluded_even_if_listed_under_root(self):
        # Stale/looped data: ROOT's parent is CYC and CYC is listed as ROOT's child.
        cyc = 910050
        rows = [
            {"pid": ROOT_PID, "ppid": cyc},
            {"pid": cyc, "ppid": ROOT_PID},
        ]
        snaps = _agy_reaper.snapshot_descendants(ROOT_PID, _snapshot_fn=rows)
        self.assertEqual(snaps, [])  # cycle-safe, ancestor protected

    def test_depth_cap_bounds_the_walk(self):
        rows = [{"pid": ROOT_PID, "ppid": 1}]
        prev = ROOT_PID
        for pid in range(910101, 910106):  # chain of exactly depth 5
            rows.append({"pid": pid, "ppid": prev})
            prev = pid
        snaps = _agy_reaper.snapshot_descendants(
            ROOT_PID, _snapshot_fn=lambda: rows, max_depth=5)
        self.assertEqual(len(snaps), 5)
        self.assertEqual({row["depth"] for row in snaps}, {1, 2, 3, 4, 5})

    def test_snapshot_failure_returns_empty(self):
        def boom():
            raise RuntimeError("snapshot failed")
        self.assertEqual(_agy_reaper.snapshot_descendants(ROOT_PID, _snapshot_fn=boom), [])

    def test_non_list_snapshot_returns_empty(self):
        self.assertEqual(
            _agy_reaper.snapshot_descendants(ROOT_PID, _snapshot_fn=lambda: {"pid": 1}), [])

    def test_invalid_root_returns_empty(self):
        for bad in (None, 0, -1, "x"):
            self.assertEqual(_agy_reaper.snapshot_descendants(bad, _snapshot_fn=self._rows), [])

    def test_duplicate_rows_yield_one_entry(self):
        rows = self._rows() + [{"pid": CHILD_PID, "ppid": ROOT_PID}]
        snaps = _agy_reaper.snapshot_descendants(ROOT_PID, _snapshot_fn=lambda: rows)
        self.assertEqual([row["pid"] for row in snaps].count(CHILD_PID), 1)


# ---------------------------------------------------------------------------
# 4. terminate_process_tree sequencer (fully injected)
# ---------------------------------------------------------------------------

class TestTerminateProcessTree(_TreeTestBase):

    def test_snapshot_and_identities_precede_every_signal(self):
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID}, descendants=[CHILD_PID])
        result, _clock = _run_tree(world, grace_sec=0.3)
        kinds = world.kinds()
        first_snap = kinds.index("snapshot")
        first_capture = kinds.index("capture")
        first_signal = min(i for i, k in enumerate(kinds) if k in ("signal", "group"))
        self.assertLess(first_snap, first_capture)
        self.assertLess(first_capture, first_signal)
        self.assertTrue(result["ok"])

    def test_posix_graceful_then_force_for_stubborn_descendant(self):
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID}, descendants=[CHILD_PID],
                           stubborn={CHILD_PID})
        result, _clock = _run_tree(world, grace_sec=0.3)
        self.assertEqual(world.signals(),
                         [(ROOT_PID, SIGTERM_K), (CHILD_PID, SIGTERM_K)])
        self.assertEqual(world.forces(), [CHILD_PID])
        self.assertEqual(world.groups(), [False, True])
        self.assertTrue(result["root_exited"])
        self.assertEqual(result["descendants_reaped"], 1)
        self.assertEqual(result["stragglers"], [])
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["ok"])

    def test_root_clean_exit_still_force_reaps_descendants(self):
        # The spec requirement: descendants are reaped even when the root
        # exited cleanly on its own.
        world = _FakeWorld(alive={CHILD_PID}, descendants=[CHILD_PID],
                           stubborn={CHILD_PID})
        result, _clock = _run_tree(world, grace_sec=0.3)
        self.assertTrue(result["root_exited"])
        self.assertNotIn((ROOT_PID, SIGTERM_K), world.signals())  # root already dead
        self.assertEqual(world.forces(), [CHILD_PID])
        self.assertEqual(result["descendants_reaped"], 1)
        self.assertTrue(result["ok"])

    def test_descendants_exiting_during_grace_are_counted_not_forced(self):
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID, GRANDCHILD_PID},
                           descendants=[CHILD_PID, GRANDCHILD_PID])
        result, _clock = _run_tree(world, grace_sec=0.5)
        self.assertEqual(world.forces(), [])  # all died from the graceful signal
        self.assertEqual(result["descendants_reaped"], 2)
        self.assertTrue(result["ok"])

    def test_bounded_grace_with_stubborn_survivors(self):
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID, GRANDCHILD_PID},
                           descendants=[CHILD_PID, GRANDCHILD_PID],
                           stubborn={ROOT_PID, CHILD_PID, GRANDCHILD_PID})
        clock = _FakeClock()
        result, _ = _run_tree(world, grace_sec=0.3, clock=clock)
        self.assertEqual(world.forces(), [ROOT_PID, CHILD_PID, GRANDCHILD_PID])
        self.assertLessEqual(clock.now - 1000.0, 0.3 + 2 * 0.05)  # grace-bounded
        self.assertTrue(result["root_exited"])  # everything died in the force phase
        self.assertTrue(result["ok"])

    def test_fast_exit_never_sleeps_even_with_large_grace(self):
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID}, descendants=[CHILD_PID])
        clock = _FakeClock()
        result, _ = _run_tree(world, grace_sec=60.0, clock=clock)
        self.assertEqual(clock.sleeps, 0)
        self.assertEqual(clock.now, 1000.0)
        self.assertTrue(result["ok"])

    def test_pid_reuse_skips_root_signals(self):
        world = _FakeWorld(alive={ROOT_PID}, descendants=[], reuse_pids={ROOT_PID})
        result, _clock = _run_tree(world, grace_sec=0.1)
        self.assertEqual(world.signals(), [])
        self.assertEqual(world.forces(), [])
        # Group signals are identity-gated too: a reused root PID must never
        # drag an unrelated process group into the signal.
        self.assertEqual(world.groups(), [])
        self.assertGreaterEqual(result["skipped_pid_reuse"], 1)
        self.assertEqual(result["stragglers"], [ROOT_PID])  # left alone BY DESIGN
        self.assertFalse(result["ok"])

    def test_pid_reuse_skips_descendant_signals(self):
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID}, descendants=[CHILD_PID],
                           reuse_pids={CHILD_PID})
        result, _clock = _run_tree(world, grace_sec=0.1)
        self.assertNotIn((CHILD_PID, SIGTERM_K), world.signals())
        self.assertNotIn(CHILD_PID, world.forces())
        self.assertEqual(result["skipped_pid_reuse"], 1)
        # The reused PID is not our responsibility: not a straggler, not an error.
        self.assertNotIn(CHILD_PID, result["stragglers"])
        self.assertEqual(result["errors"], [])

    def test_unknown_identity_is_best_effort_posix(self):
        # macOS-style: identity token unavailable -> liveness-only signaling.
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID}, descendants=[CHILD_PID],
                           stubborn={CHILD_PID})
        world._tokens = {}  # every token is None
        result, _clock = _run_tree(world, grace_sec=0.1)
        self.assertIn((ROOT_PID, SIGTERM_K), world.signals())
        self.assertIn((CHILD_PID, SIGTERM_K), world.signals())
        self.assertEqual(world.forces(), [CHILD_PID])
        self.assertTrue(result["ok"])

    def test_protected_pids_never_signalled(self):
        forbidden = {os.getpid(), 1, 4}
        rows = [
            {"pid": os.getpid(), "ppid": ROOT_PID},
            {"pid": 1, "ppid": ROOT_PID},
            {"pid": 4, "ppid": ROOT_PID},
            {"pid": ROOT_PID, "ppid": ROOT_PID},
            {"pid": None, "ppid": ROOT_PID},
            "not-a-dict",
            {"pid": CHILD_PID, "ppid": ROOT_PID},
        ]
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID}, descendants=[CHILD_PID],
                           descendant_rows=rows)
        result, _clock = _run_tree(world, grace_sec=0.1)
        self.assertEqual(result["skipped_protected"], 6)
        touched = [p for p, _sig in world.signals()] + world.forces()
        for bad in forbidden:
            self.assertNotIn(bad, touched)
        self.assertIn(CHILD_PID, [p for p, _sig in world.signals()])

    def test_invalid_root_pid_fails_safe(self):
        for bad in (0, None, "x", -5):
            world = _FakeWorld(alive=set(), descendants=[])
            with mock.patch.object(os, "name", "posix"):
                result = _agy_reaper.terminate_process_tree(
                    bad, _descendants_fn=world.snapshot, _identity_fn=world.identity,
                    _alive_fn=world.alive_fn, _signal_fn=world.signal_fn,
                    _force_fn=world.force_fn, _group_signal_fn=world.group_fn,
                    _sleep_fn=lambda s: None, _monotonic_fn=lambda: 0.0)
            self.assertFalse(result["ok"])
            self.assertIn("invalid_root_pid", result["errors"])
            self.assertEqual(world.events, [])

    def test_descendant_snapshot_failure_degrades_to_root_only(self):
        def boom(root_pid):
            raise RuntimeError("enum failed")
        world = _FakeWorld(alive={ROOT_PID}, descendants=[])
        clock = _FakeClock()
        with mock.patch.object(os, "name", "posix"):
            result = _agy_reaper.terminate_process_tree(
                ROOT_PID, grace_sec=0.1,
                _descendants_fn=boom, _identity_fn=world.identity,
                _alive_fn=world.alive_fn, _signal_fn=world.signal_fn,
                _force_fn=world.force_fn, _group_signal_fn=world.group_fn,
                _sleep_fn=clock.sleep, _monotonic_fn=clock.monotonic)
        self.assertTrue(any(e.startswith("descendants_failed") for e in result["errors"]))
        self.assertIn((ROOT_PID, SIGTERM_K), world.signals())
        self.assertFalse(result["ok"])  # root handled, but the walk was incomplete

    def test_force_failure_is_reported_as_straggler(self):
        world = _FakeWorld(alive={ROOT_PID, CHILD_PID}, descendants=[CHILD_PID],
                           stubborn={CHILD_PID})
        world.force_fn = lambda pid: (world.events.append(("force-fail", pid)), False)[1]
        result, _clock = _run_tree(world, grace_sec=0.1)
        self.assertIn(CHILD_PID, result["stragglers"])
        self.assertFalse(result["ok"])


# ---------------------------------------------------------------------------
# 5. Default signal/group/force helpers (POSIX + Windows branches)
# ---------------------------------------------------------------------------

class TestDefaultSignalHelpers(unittest.TestCase):

    def test_posix_signal_pid(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "kill") as m_kill:
            self.assertTrue(_agy_reaper._default_signal_pid(CHILD_PID, SIGTERM_K))
        m_kill.assert_called_once_with(CHILD_PID, SIGTERM_K)

    def test_posix_signal_missing_process_is_true(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertTrue(_agy_reaper._default_signal_pid(CHILD_PID, SIGTERM_K))

    def test_nt_signal_is_noop(self):
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(os, "kill") as m_kill:
            self.assertFalse(_agy_reaper._default_signal_pid(CHILD_PID, SIGTERM_K))
        m_kill.assert_not_called()

    # os.getpgid/os.killpg do not exist on a Windows host: create=True lets the
    # patch stand in for them exactly as a POSIX interpreter would have them.
    def test_posix_group_signal_sigterm_and_sigkill(self):
        for force, expected in ((False, SIGTERM_K), (True, SIGKILL_K)):
            with mock.patch.object(os, "name", "posix"), \
                 mock.patch.object(os, "getpgid", create=True,
                                   side_effect=lambda p: ROOT_PID if p == ROOT_PID else 555), \
                 mock.patch.object(os, "killpg", create=True) as m_killpg:
                self.assertTrue(_agy_reaper._default_group_signal(ROOT_PID, force))
            m_killpg.assert_called_once_with(ROOT_PID, expected)

    def test_posix_group_signal_never_own_group(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True, return_value=555), \
             mock.patch.object(os, "killpg", create=True) as m_killpg:
            self.assertFalse(_agy_reaper._default_group_signal(ROOT_PID, False))
        m_killpg.assert_not_called()

    def test_posix_group_signal_skips_when_root_not_leader(self):
        # pgid != pid means the group may hold unrelated processes: skip.
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True,
                               side_effect=lambda p: CHILD_PID if p == ROOT_PID else 555), \
             mock.patch.object(os, "killpg", create=True) as m_killpg:
            self.assertFalse(_agy_reaper._default_group_signal(ROOT_PID, False))
        m_killpg.assert_not_called()

    def test_posix_group_signal_getpgid_error(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True, side_effect=OSError), \
             mock.patch.object(os, "killpg", create=True) as m_killpg:
            self.assertFalse(_agy_reaper._default_group_signal(ROOT_PID, False))
        m_killpg.assert_not_called()

    def test_nt_ctrl_break_only_with_new_process_group(self):
        shim = _ShimPopen(ROOT_PID, creationflags=_agy_reaper.CREATE_NEW_PROCESS_GROUP)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_ctrl_break_group",
                               return_value=True) as m_break:
            self.assertTrue(_agy_reaper._default_group_signal(ROOT_PID, False, shim))
        m_break.assert_called_once_with(ROOT_PID)

    def test_nt_ctrl_break_force_phase_is_noop(self):
        shim = _ShimPopen(ROOT_PID, creationflags=_agy_reaper.CREATE_NEW_PROCESS_GROUP)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_ctrl_break_group") as m_break:
            self.assertFalse(_agy_reaper._default_group_signal(ROOT_PID, True, shim))
        m_break.assert_not_called()

    def test_nt_no_ctrl_break_without_group_flag(self):
        shim = _ShimPopen(ROOT_PID, creationflags=_agy_reaper.CREATE_NO_WINDOW)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_ctrl_break_group") as m_break:
            self.assertFalse(_agy_reaper._default_group_signal(ROOT_PID, False, shim))
        m_break.assert_not_called()

    def test_nt_no_ctrl_break_without_proc(self):
        # Without the Popen we cannot prove the child leads its own group.
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_ctrl_break_group") as m_break:
            self.assertFalse(_agy_reaper._default_group_signal(ROOT_PID, False, None))
        m_break.assert_not_called()

    def test_posix_force_pid_sigkill(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "kill") as m_kill:
            self.assertTrue(_agy_reaper._default_force_pid(CHILD_PID))
        m_kill.assert_called_once_with(CHILD_PID, SIGKILL_K)

    def test_nt_force_pid_delegates_to_win_terminate(self):
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_terminate_process",
                               return_value=True) as m_term:
            self.assertTrue(_agy_reaper._default_force_pid(CHILD_PID))
        m_term.assert_called_once_with(CHILD_PID)

    def test_group_probe_members_present(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True,
                               side_effect=lambda p: ROOT_PID if p == ROOT_PID else 555), \
             mock.patch.object(os, "killpg", create=True) as m_killpg:
            self.assertTrue(_agy_reaper._default_posix_group_probe(ROOT_PID))
        m_killpg.assert_called_once_with(ROOT_PID, 0)  # signal 0 kills nothing

    def test_group_probe_empty_group(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True,
                               side_effect=lambda p: ROOT_PID if p == ROOT_PID else 555), \
             mock.patch.object(os, "killpg", create=True,
                               side_effect=ProcessLookupError):
            self.assertFalse(_agy_reaper._default_posix_group_probe(ROOT_PID))

    def test_group_probe_own_group_is_false(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True, return_value=555), \
             mock.patch.object(os, "killpg", create=True) as m_killpg:
            self.assertFalse(_agy_reaper._default_posix_group_probe(ROOT_PID))
        m_killpg.assert_not_called()

    def test_group_probe_nt_is_false(self):
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(os, "killpg", create=True) as m_killpg:
            self.assertFalse(_agy_reaper._default_posix_group_probe(ROOT_PID))
        m_killpg.assert_not_called()


# ---------------------------------------------------------------------------
# 6. Windows API helpers (fake kernel32)
# ---------------------------------------------------------------------------

class TestWinHelpers(unittest.TestCase):

    def test_ctrl_break_event_uses_group_pid_not_zero(self):
        fake, calls = _fake_win_api({"GenerateConsoleCtrlEvent": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertTrue(_agy_reaper._win_ctrl_break_group(ROOT_PID))
        self.assertEqual(calls, [("GenerateConsoleCtrlEvent",
                                  (_agy_reaper.CTRL_BREAK_EVENT, ROOT_PID))])

    def test_ctrl_break_group_zero_never_sent(self):
        fake, calls = _fake_win_api({"GenerateConsoleCtrlEvent": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertFalse(_agy_reaper._win_ctrl_break_group(0))
            self.assertFalse(_agy_reaper._win_ctrl_break_group(-1))
        self.assertEqual(calls, [])

    def test_terminate_process_success_closes_handle(self):
        fake, calls = _fake_win_api({
            "OpenProcess": lambda *a: 0x55,
            "TerminateProcess": lambda *a: 1,
            "CloseHandle": lambda *a: 1,
        })
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertTrue(_agy_reaper._win_terminate_process(CHILD_PID))
        self.assertIn(("TerminateProcess", (0x55, 1)), calls)
        self.assertIn(("CloseHandle", (0x55,)), calls)

    def test_terminate_process_falls_back_to_single_pid_taskkill(self):
        fake, calls = _fake_win_api({"OpenProcess": lambda *a: None})
        proc_mock = mock.Mock(returncode=0)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake), \
             mock.patch.object(_agy_reaper.subprocess, "run", return_value=proc_mock) as m_run:
            self.assertTrue(_agy_reaper._win_terminate_process(CHILD_PID))
        args, kwargs = m_run.call_args
        cmd = args[0]
        self.assertEqual(cmd, ["taskkill", "/PID", str(CHILD_PID), "/F"])
        self.assertNotIn("/T", cmd)  # identity-safe: no blind tree walk
        self.assertEqual(kwargs.get("creationflags"), _agy_reaper.CREATE_NO_WINDOW)

    def test_terminate_process_taskkill_128_means_already_gone(self):
        fake, _calls = _fake_win_api({"OpenProcess": lambda *a: None})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake), \
             mock.patch.object(_agy_reaper.subprocess, "run",
                               return_value=mock.Mock(returncode=128)):
            self.assertTrue(_agy_reaper._win_terminate_process(CHILD_PID))

    def test_terminate_process_taskkill_failure(self):
        fake, _calls = _fake_win_api({"OpenProcess": lambda *a: None})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake), \
             mock.patch.object(_agy_reaper.subprocess, "run",
                               return_value=mock.Mock(returncode=1)):
            self.assertFalse(_agy_reaper._win_terminate_process(CHILD_PID))

    def test_terminate_process_open_failure_and_taskkill_error(self):
        fake, _calls = _fake_win_api({"OpenProcess": lambda *a: None})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake), \
             mock.patch.object(_agy_reaper.subprocess, "run", side_effect=OSError):
            self.assertFalse(_agy_reaper._win_terminate_process(CHILD_PID))

    def test_terminate_process_zero_return_falls_back_to_taskkill(self):
        # Reviewer must-fix: TerminateProcess returning 0 (access denied,
        # protected process, ...) is NOT a final verdict — the safe taskkill
        # /F fallback must still run instead of reporting failure.
        fake, calls = _fake_win_api({
            "OpenProcess": lambda *a: 0x55,
            "TerminateProcess": lambda *a: 0,
            "CloseHandle": lambda *a: 1,
        })
        proc_mock = mock.Mock(returncode=0)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake), \
             mock.patch.object(_agy_reaper.subprocess, "run", return_value=proc_mock) as m_run:
            self.assertTrue(_agy_reaper._win_terminate_process(CHILD_PID))
        self.assertIn(("TerminateProcess", (0x55, 1)), calls)
        self.assertIn(("CloseHandle", (0x55,)), calls)  # handle closed either way
        args, _kwargs = m_run.call_args
        cmd = args[0]
        self.assertEqual(cmd, ["taskkill", "/PID", str(CHILD_PID), "/F"])
        self.assertNotIn("/T", cmd)  # identity-safe: no blind tree walk

    def test_terminate_process_zero_return_taskkill_also_fails(self):
        # Both routes fail -> honest False (taskkill rc=1, not 128/0).
        fake, _calls = _fake_win_api({
            "OpenProcess": lambda *a: 0x55,
            "TerminateProcess": lambda *a: 0,
            "CloseHandle": lambda *a: 1,
        })
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake), \
             mock.patch.object(_agy_reaper.subprocess, "run",
                               return_value=mock.Mock(returncode=1)):
            self.assertFalse(_agy_reaper._win_terminate_process(CHILD_PID))

    def _nt_is_pid_alive(self, *, open_result, last_error=5,
                         exit_code=None, get_exit_ok=True):
        """Run ``_is_pid_alive`` on nt with a fake kernel32; returns ``(result, calls)``.

        ``ctypes.byref`` is captured so the fake ``GetExitCodeProcess`` can
        write the value the real API would have written through the pointer.
        """
        captured = {}

        def fake_byref(obj):
            captured["exit_code"] = obj
            return object()  # opaque stand-in; the fake ignores it

        def get_exit(handle, _arg):
            if exit_code is not None:
                captured["exit_code"].value = exit_code
            return 1 if get_exit_ok else 0

        fake, calls = _fake_win_api({
            "OpenProcess": lambda *a: open_result,
            "GetExitCodeProcess": get_exit,
            "CloseHandle": lambda *a: 1,
            "GetLastError": lambda: last_error,
        })
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake), \
             mock.patch.object(ctypes, "byref", fake_byref):
            result = _agy_reaper._is_pid_alive(CHILD_PID)
        return result, calls

    def test_is_pid_alive_nt_still_active(self):
        # Typed OpenProcess (c_void_p restype — no 64-bit handle truncation);
        # exit code 259 = STILL_ACTIVE means the PID is alive.
        result, calls = self._nt_is_pid_alive(open_result=0x77, exit_code=259)
        self.assertTrue(result)
        self.assertIn(("OpenProcess",
                       (_agy_reaper._PROCESS_QUERY_LIMITED_INFORMATION, 0, CHILD_PID)),
                      calls)
        self.assertIn(("CloseHandle", (0x77,)), calls)

    def test_is_pid_alive_nt_exited(self):
        result, _calls = self._nt_is_pid_alive(open_result=0x77, exit_code=0)
        self.assertFalse(result)

    def test_is_pid_alive_nt_access_denied_means_alive(self):
        # OpenProcess fails with ERROR_ACCESS_DENIED (5): the PID exists but
        # belongs to another user/elevated token — liveness-only verdict.
        result, calls = self._nt_is_pid_alive(open_result=0, last_error=5)
        self.assertTrue(result)
        self.assertIn(("GetLastError", ()), calls)

    def test_is_pid_alive_nt_other_error_means_dead(self):
        result, _calls = self._nt_is_pid_alive(open_result=0, last_error=2)
        self.assertFalse(result)

    def test_is_pid_alive_nt_get_exit_failure_is_conservatively_alive(self):
        # Cannot determine the exit code: assume alive rather than orphan-blind.
        result, _calls = self._nt_is_pid_alive(open_result=0x77, get_exit_ok=False)
        self.assertTrue(result)

    def test_creation_token_from_get_process_times(self):
        def _get_times(handle, creation, exit_t, kernel_t, user_t):
            creation.dwLowDateTime = 0x1111
            creation.dwHighDateTime = 0x2222
            return 1

        fake, calls = _fake_win_api({
            "OpenProcess": lambda *a: 0x66,
            "GetProcessTimes": _get_times,
            "CloseHandle": lambda *a: 1,
        })
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            token = _agy_reaper._win_process_creation_token(CHILD_PID)
        self.assertEqual(token, 0x1111 | (0x2222 << 32))
        self.assertIn(("CloseHandle", (0x66,)), calls)

    def test_creation_token_get_times_failure(self):
        fake, _calls = _fake_win_api({
            "OpenProcess": lambda *a: 0x66,
            "GetProcessTimes": lambda *a: 0,
            "CloseHandle": lambda *a: 1,
        })
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._win_process_creation_token(CHILD_PID))

    def test_creation_token_open_process_failure(self):
        fake, _calls = _fake_win_api({"OpenProcess": lambda *a: None})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._win_process_creation_token(CHILD_PID))


class TestProcWaitBounded(unittest.TestCase):

    def test_real_popen_typeerror_never_waits_unbounded(self):
        # Reviewer must-fix: a real Popen.wait() raising TypeError on the
        # timeout kwarg must NOT fall through to an unbounded wait() — that
        # could block the caller forever (the whole point is a bounded wait).
        # Report "not exited yet" from a poll instead.
        shim = _ShimPopen(910320)
        unbounded = mock.Mock(side_effect=AssertionError("unbounded wait called"))

        def wait_fn(timeout=None):
            if timeout is not None:
                raise TypeError("unexpected keyword argument")
            return unbounded()

        shim.wait = wait_fn
        exited, rc = _agy_reaper._proc_wait(shim, 0.5)
        self.assertFalse(exited)
        self.assertIsNone(rc)
        unbounded.assert_not_called()

    def test_duck_fake_typeerror_still_uses_untimed_wait(self):
        # The compat fallback stays for minimal duck-typed fakes whose wait()
        # takes no timeout argument.
        class _NoTimeoutWait:
            def __init__(self):
                self.untimed_calls = 0

            def poll(self):
                return None

            def wait(self, timeout=None):
                if timeout is not None:
                    raise TypeError("wait() takes no timeout argument")
                self.untimed_calls += 1
                return 0

        fake = _NoTimeoutWait()
        exited, rc = _agy_reaper._proc_wait(fake, 0.5)
        self.assertTrue(exited)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.untimed_calls, 1)


# ---------------------------------------------------------------------------
# 7. Windows Job Objects (create / bind / close lifecycle)
# ---------------------------------------------------------------------------

class TestJobObjects(_TreeTestBase):

    def _ok_handlers(self, job=0x100, assign=1):
        return {
            "CreateJobObjectW": lambda *a: job,
            "SetInformationJobObject": lambda *a: 1,
            "AssignProcessToJobObject": lambda *a: assign,
            "CloseHandle": lambda *a: 1,
        }

    def test_create_kill_on_close_job_success(self):
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            job = _agy_reaper.create_kill_on_close_job()
        self.assertEqual(job, 0x100)
        self.assertEqual(calls[0][0], "CreateJobObjectW")
        setinfo = [c for c in calls if c[0] == "SetInformationJobObject"]
        self.assertEqual(len(setinfo), 1)
        self.assertEqual(setinfo[0][1][:2], (0x100,
                                             _agy_reaper._JOBOBJECT_BASIC_LIMIT_INFORMATION_CLASS))

    def test_create_job_setinfo_failure_closes_handle(self):
        handlers = self._ok_handlers()
        handlers["SetInformationJobObject"] = lambda *a: 0
        fake, calls = _fake_win_api(handlers)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper.create_kill_on_close_job())
        self.assertIn(("CloseHandle", (0x100,)), calls)

    def test_create_job_setinfo_exception_closes_handle(self):
        # Reviewer must-fix: an exception AFTER the handle exists must close
        # it — a half-configured KILL_ON_JOB_CLOSE job left open would pin the
        # job (and its future members) until atexit.
        handlers = self._ok_handlers()

        def boom(*a):
            raise RuntimeError("setinfo exploded")

        handlers["SetInformationJobObject"] = boom
        fake, calls = _fake_win_api(handlers)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper.create_kill_on_close_job())
        self.assertIn(("CloseHandle", (0x100,)), calls)

    def test_create_job_create_exception_returns_none(self):
        # Exception before any handle exists: nothing to close, still None.
        handlers = self._ok_handlers()

        def boom(*a):
            raise OSError("create failed")

        handlers["CreateJobObjectW"] = boom
        fake, calls = _fake_win_api(handlers)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper.create_kill_on_close_job())
        self.assertNotIn("CloseHandle", [name for name, _ in calls])

    def test_create_job_api_missing_returns_none(self):
        fake, _calls = _fake_win_api({})  # nothing available
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper.create_kill_on_close_job())

    def test_create_job_posix_returns_none(self):
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper.create_kill_on_close_job())
        self.assertEqual(calls, [])

    def test_create_job_env_disable(self):
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_JOB_BIND": "1"}), \
             mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertTrue(_agy_reaper.is_job_bind_disabled_by_env())
            self.assertIsNone(_agy_reaper.create_kill_on_close_job())
        self.assertEqual(calls, [])

    def test_bind_skips_duck_typed_fakes(self):
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._bind_job_object(object(), 910101))
        self.assertEqual(calls, [])

    def test_bind_skips_without_pid(self):
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._bind_job_object(_ShimPopen(910101), None))
        self.assertEqual(calls, [])

    def test_bind_skips_on_posix(self):
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._bind_job_object(_ShimPopen(910101), 910101))
        self.assertEqual(calls, [])

    def test_bind_success_with_popen_handle(self):
        shim = _ShimPopen(910101, handle=0x200)
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            job = _agy_reaper._bind_job_object(shim, 910101)
            # register_agy_proc records the pid->job mapping right after binding.
            _agy_reaper._remember_job_handle(910101, job)
        self.assertEqual(job, 0x100)
        self.assertIn(("AssignProcessToJobObject", (0x100, 0x200)), calls)
        # The Popen-owned handle must NOT be closed by us.
        self.assertNotIn(("CloseHandle", (0x200,)), calls)
        # Lifecycle close kills the tree and removes the bookkeeping.
        with mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertTrue(_agy_reaper._close_job_for_pid(910101))
        self.assertIn(("CloseHandle", (0x100,)), calls)
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_bind_success_opens_process_when_handle_missing(self):
        shim = _ShimPopen(910102)  # no _handle
        handlers = self._ok_handlers()
        handlers["OpenProcess"] = lambda *a: 0x300
        fake, calls = _fake_win_api(handlers)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            job = _agy_reaper._bind_job_object(shim, 910102)
        self.assertEqual(job, 0x100)
        self.assertIn(("OpenProcess", (0x100, 0, 910102)), calls)  # PROCESS_SET_QUOTA
        self.assertIn(("AssignProcessToJobObject", (0x100, 0x300)), calls)
        self.assertIn(("CloseHandle", (0x300,)), calls)  # handle WE opened is closed
        with mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._close_job_for_pid(910102)

    def test_bind_assign_failure_closes_job_no_leak(self):
        shim = _ShimPopen(910103, handle=0x200)
        fake, calls = _fake_win_api(self._ok_handlers(assign=0))
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._bind_job_object(shim, 910103))
        self.assertIn(("CloseHandle", (0x100,)), calls)  # job closed, not leaked
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_bind_open_process_failure_closes_job(self):
        shim = _ShimPopen(910104)  # no _handle
        handlers = self._ok_handlers()
        handlers["OpenProcess"] = lambda *a: None
        fake, calls = _fake_win_api(handlers)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._bind_job_object(shim, 910104))
        self.assertIn(("CloseHandle", (0x100,)), calls)
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_bind_env_disable_leaves_run_unbound(self):
        shim = _ShimPopen(910105, handle=0x200)
        fake, calls = _fake_win_api(self._ok_handlers())
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_JOB_BIND": "1"}), \
             mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertIsNone(_agy_reaper._bind_job_object(shim, 910105))
        self.assertEqual(calls, [])

    def test_remember_pid_reuse_closes_stale_job(self):
        fake, calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._remember_job_handle(910106, 0x400)
            _agy_reaper._remember_job_handle(910106, 0x401)
        self.assertIn(("CloseHandle", (0x400,)), calls)  # stale run's stragglers die
        self.assertEqual(_agy_reaper._JOB_HANDLES_BY_PID.get(910106), 0x401)
        self.assertEqual(_agy_reaper.open_job_handles(), [0x401])

    def test_close_all_handles(self):
        fake, calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._remember_job_handle(910107, 0x500)
            _agy_reaper._remember_job_handle(910108, 0x501)
            closed = _agy_reaper._close_all_job_handles()
        self.assertEqual(closed, 2)
        self.assertIn(("CloseHandle", (0x500,)), calls)
        self.assertIn(("CloseHandle", (0x501,)), calls)
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_close_job_handle_idempotent_and_safe(self):
        fake, _calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            self.assertTrue(_agy_reaper.close_job_handle(0x600))
            self.assertFalse(_agy_reaper.close_job_handle(None))
            self.assertFalse(_agy_reaper.close_job_handle(0))
            self.assertFalse(_agy_reaper.close_job_handle("x"))
            self.assertFalse(_agy_reaper._close_job_for_pid(None))
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_atexit_hook_closes_all_on_interpreter_exit(self):
        # The module registers _close_all_job_handles at import; verify the
        # hook is live and a second call is a harmless no-op.
        self.assertTrue(callable(_agy_reaper._close_all_job_handles))
        fake, calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._remember_job_handle(910109, 0x700)
            self.assertEqual(_agy_reaper._close_all_job_handles(), 1)
            self.assertEqual(_agy_reaper._close_all_job_handles(), 0)
        self.assertIn(("CloseHandle", (0x700,)), calls)


# ---------------------------------------------------------------------------
# 8. register_agy_proc binding (real Popen only)
# ---------------------------------------------------------------------------

class TestRegisterBinding(_TreeTestBase):

    def test_register_binds_real_popen_and_keeps_job_past_unregister(self):
        shim = _ShimPopen(910201, handle=0x200)
        fake, calls = _fake_win_api({
            "CreateJobObjectW": lambda *a: 0x100,
            "SetInformationJobObject": lambda *a: 1,
            "AssignProcessToJobObject": lambda *a: 1,
            "CloseHandle": lambda *a: 1,
        })
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            pid = _agy_reaper.register_agy_proc("run-bind", shim)
            entry = _agy_reaper._ACTIVE_AGY_PROCS[id(shim)]
            self.assertEqual(pid, 910201)
            self.assertEqual(entry["job"], 0x100)
            self.assertEqual(_agy_reaper._JOB_HANDLES_BY_PID.get(910201), 0x100)
            # Unregister must NOT close the job: server.py unregisters runs it
            # is about to terminate on purpose.
            self.assertTrue(_agy_reaper.unregister_agy_proc("run-bind", shim))
            self.assertNotIn(("CloseHandle", (0x100,)), calls)
            self.assertEqual(_agy_reaper._JOB_HANDLES_BY_PID.get(910201), 0x100)
            # The lifecycle exit closes it.
            _agy_reaper._close_job_for_pid(910201)
        self.assertIn(("CloseHandle", (0x100,)), calls)

    def test_register_duck_fake_never_binds(self):
        duck = _DuckFakeProc(910202)
        fake, calls = _fake_win_api({
            "CreateJobObjectW": lambda *a: 0x100,
            "SetInformationJobObject": lambda *a: 1,
            "AssignProcessToJobObject": lambda *a: 1,
        })
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            pid = _agy_reaper.register_agy_proc("run-fake", duck)
        self.assertEqual(pid, 910202)
        self.assertIsNone(_agy_reaper._ACTIVE_AGY_PROCS[id(duck)]["job"])
        self.assertEqual(calls, [])
        self.assertEqual(_agy_reaper.open_job_handles(), [])


# ---------------------------------------------------------------------------
# 9. terminate_agy_proc / finalize_agy_proc / reap wiring
# ---------------------------------------------------------------------------

class TestTreeIntegration(_TreeTestBase):

    def test_tree_gate_env_overrides_real_popen(self):
        # Sandbox sets WOLFEDEN_DISABLE_AGY_HOST_SWEEP: even a real-Popen shim
        # must take the legacy path (graceful terminate only).
        shim = _ShimPopen(910301)
        ok = _agy_reaper.terminate_agy_proc(shim, grace_sec=0.05)
        self.assertTrue(ok)
        self.assertEqual(shim.terminate_calls, 1)
        self.assertEqual(shim.kill_calls, 0)

    def test_terminate_none_is_true(self):
        self.assertTrue(_agy_reaper.terminate_agy_proc(None))

    def test_tree_mode_delegates_to_sequencer(self):
        shim = _ShimPopen(910302)
        recorded = []

        def fake_tree(root_pid, *, proc=None, grace_sec=None, **kwargs):
            recorded.append({"root_pid": root_pid, "proc": proc, "grace_sec": grace_sec})
            if proc is not None:
                proc._rc = 0
            return {"ok": True, "root_exited": True, "stragglers": [], "errors": []}

        with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "terminate_process_tree",
                               side_effect=fake_tree):
            ok = _agy_reaper.terminate_agy_proc(shim, grace_sec=0.7)
        self.assertTrue(ok)
        self.assertEqual(recorded, [{"root_pid": 910302, "proc": shim, "grace_sec": 0.7}])

    def test_tree_mode_backstop_when_root_survives(self):
        shim = _ShimPopen(910303)  # poll stays None; kill() sets rc
        outcome = {"ok": False, "root_exited": False, "stragglers": [], "errors": []}
        with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "terminate_process_tree",
                               return_value=outcome), \
             mock.patch.object(_agy_reaper, "_kill_pid_tree_windows",
                               return_value=True) as m_taskkill, \
             mock.patch.object(os, "name", "nt"):
            ok = _agy_reaper.terminate_agy_proc(shim, grace_sec=0.05)
        m_taskkill.assert_called_once_with(910303)
        self.assertEqual(shim.kill_calls, 1)
        self.assertTrue(ok)

    def test_tree_mode_closes_job_handle(self):
        shim = _ShimPopen(910304)
        fake, calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._remember_job_handle(910304, 0x800)
            outcome = {"ok": True, "root_exited": True, "stragglers": [], "errors": []}

            def fake_tree(root_pid, *, proc=None, grace_sec=None, **kwargs):
                if proc is not None:
                    proc._rc = 0
                return outcome

            with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                                   return_value=True), \
                 mock.patch.object(_agy_reaper, "terminate_process_tree",
                                   side_effect=fake_tree):
                ok = _agy_reaper.terminate_agy_proc(shim, grace_sec=0.05)
        self.assertTrue(ok)
        self.assertIn(("CloseHandle", (0x800,)), calls)
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_clean_parent_exit_still_surfaces_stragglers(self):
        # Reviewer must-fix: the tree wrapper used to drop the sequencer's
        # outcome when the root exited cleanly — stragglers (descendants that
        # outlived the run) must still be surfaced to the operator. The return
        # contract is unchanged: clean root exit -> True.
        shim = _ShimPopen(910321, returncode=0)  # root exited cleanly
        outcome = {"ok": False, "root_exited": True,
                   "stragglers": [910322], "errors": ["force_failed pid=910322"]}
        with mock.patch.object(_agy_reaper, "_tree_logic_enabled", return_value=True), \
             mock.patch.object(_agy_reaper, "terminate_process_tree",
                               return_value=outcome), \
             mock.patch.object(_agy_reaper, "_log_warning") as m_warn:
            ok = _agy_reaper.terminate_agy_proc(shim, grace_sec=0.05)
        self.assertTrue(ok)
        m_warn.assert_called_once()
        msg = m_warn.call_args[0][0]
        self.assertIn("910321", msg)  # the run's pid
        self.assertIn("910322", msg)  # the straggler

    def test_clean_tree_outcome_logs_no_warning(self):
        shim = _ShimPopen(910323, returncode=0)
        outcome = {"ok": True, "root_exited": True, "stragglers": [], "errors": []}
        with mock.patch.object(_agy_reaper, "_tree_logic_enabled", return_value=True), \
             mock.patch.object(_agy_reaper, "terminate_process_tree",
                               return_value=outcome), \
             mock.patch.object(_agy_reaper, "_log_warning") as m_warn:
            ok = _agy_reaper.terminate_agy_proc(shim, grace_sec=0.05)
        self.assertTrue(ok)
        m_warn.assert_not_called()

    def test_surface_tree_stragglers_non_dict_is_noop(self):
        with mock.patch.object(_agy_reaper, "_log_warning") as m_warn:
            self.assertEqual(_agy_reaper._surface_tree_stragglers(910326, None), [])
            self.assertEqual(_agy_reaper._surface_tree_stragglers(910326, "junk"), [])
        m_warn.assert_not_called()

    def test_legacy_path_still_works_for_duck_fakes(self):
        duck = _DuckFakeProc(910305)  # exits on terminate
        ok = _agy_reaper.terminate_agy_proc(duck, grace_sec=0.05)
        self.assertTrue(ok)
        self.assertEqual(duck.terminate_calls, 1)
        self.assertEqual(duck.kill_calls, 0)

    def test_finalize_clean_exit_runs_group_probe_and_reap(self):
        duck = _DuckFakeProc(910306)
        duck._rc = 0  # already exited cleanly
        recorded = []

        def fake_tree(root_pid, *, proc=None, grace_sec=None, **kwargs):
            recorded.append({"root_pid": root_pid, "proc": proc, "grace_sec": grace_sec})
            return {"ok": True, "root_exited": True, "stragglers": [], "errors": []}

        with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "_default_posix_group_probe",
                               return_value=True) as m_probe, \
             mock.patch.object(_agy_reaper, "terminate_process_tree",
                               side_effect=fake_tree):
            rc = _agy_reaper.finalize_agy_proc(
                duck, got_result=True, post_result_grace_sec=0.01,
                terminate_grace_sec=0.05)
        self.assertEqual(rc, 0)
        m_probe.assert_called_once_with(910306)
        self.assertEqual(recorded, [{"root_pid": 910306, "proc": None, "grace_sec": 0.05}])

    def test_finalize_clean_exit_empty_group_skips_reap(self):
        duck = _DuckFakeProc(910307)
        duck._rc = 0
        with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "_default_posix_group_probe",
                               return_value=False), \
             mock.patch.object(_agy_reaper, "terminate_process_tree") as m_tree:
            rc = _agy_reaper.finalize_agy_proc(
                duck, got_result=True, post_result_grace_sec=0.01,
                terminate_grace_sec=0.05)
        self.assertEqual(rc, 0)
        m_tree.assert_not_called()

    def test_finalize_clean_exit_sandbox_gate_no_probe(self):
        # Sandbox env + duck fake: no host probing at all.
        duck = _DuckFakeProc(910308)
        duck._rc = 0
        with mock.patch.object(_agy_reaper, "_default_posix_group_probe") as m_probe, \
             mock.patch.object(_agy_reaper, "terminate_process_tree") as m_tree:
            rc = _agy_reaper.finalize_agy_proc(
                duck, got_result=True, post_result_grace_sec=0.01,
                terminate_grace_sec=0.05)
        self.assertEqual(rc, 0)
        m_probe.assert_not_called()
        m_tree.assert_not_called()

    def test_finalize_lingering_goes_through_tree_terminate(self):
        shim = _ShimPopen(910309)  # stays alive until the sequencer flips rc

        def fake_tree(root_pid, *, proc=None, grace_sec=None, **kwargs):
            if proc is not None:
                proc._rc = 0
            return {"ok": True, "root_exited": True, "stragglers": [], "errors": []}

        with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "terminate_process_tree",
                               side_effect=fake_tree):
            rc = _agy_reaper.finalize_agy_proc(
                shim, got_result=False, post_result_grace_sec=0.01,
                terminate_grace_sec=0.05)
        self.assertEqual(rc, 0)
        self.assertEqual(shim.terminate_calls, 0)  # graceful phase is the sequencer's

    def test_post_exit_reap_closes_job_even_when_gate_off(self):
        duck = _DuckFakeProc(910310)
        fake, calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._remember_job_handle(910310, 0x900)
            _agy_reaper._post_exit_tree_reap(duck, 910310, 0.05)
        self.assertIn(("CloseHandle", (0x900,)), calls)
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_post_exit_reap_probe_injected(self):
        duck = _DuckFakeProc(910311)
        probe_calls = []
        reap_calls = []
        with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "_default_posix_group_probe",
                               side_effect=lambda pid: probe_calls.append(pid) or True):
            _agy_reaper._post_exit_tree_reap(
                duck, 910311, 0.05,
                _reap_fn=lambda g: reap_calls.append(g))
        self.assertEqual(probe_calls, [910311])
        self.assertEqual(reap_calls, [0.05])

    def test_post_exit_reap_survives_probe_failure(self):
        duck = _DuckFakeProc(910312)
        with mock.patch.object(_agy_reaper, "_tree_logic_enabled",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "_default_posix_group_probe",
                               side_effect=RuntimeError("boom")), \
             mock.patch.object(_agy_reaper, "terminate_process_tree") as m_tree:
            _agy_reaper._post_exit_tree_reap(duck, 910312, 0.05)
        m_tree.assert_not_called()  # never escalate on an enumeration error

    def test_post_exit_reap_surfaces_stragglers(self):
        # Reviewer must-fix: the clean-parent-exit path used to drop the reap
        # outcome — stragglers the bounded reap could not finish must still be
        # surfaced (warning only; _post_exit_tree_reap returns None either way).
        duck = _DuckFakeProc(910324)
        outcome = {"ok": False, "root_exited": True,
                   "stragglers": [910325], "errors": []}
        with mock.patch.object(_agy_reaper, "_tree_logic_enabled", return_value=True), \
             mock.patch.object(_agy_reaper, "_default_posix_group_probe",
                               return_value=True), \
             mock.patch.object(_agy_reaper, "_log_warning") as m_warn:
            _agy_reaper._post_exit_tree_reap(
                duck, 910324, 0.05, _reap_fn=lambda g: outcome)
        m_warn.assert_called_once()
        self.assertIn("910325", m_warn.call_args[0][0])

    def test_reap_tracked_closes_jobs_for_exited_entries(self):
        shim = _ShimPopen(910313, returncode=0)  # already exited
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_JOB_BIND": "1"}):
            pid = _agy_reaper.register_agy_proc("run-reap", shim)
        self.assertEqual(pid, 910313)
        fake, calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._remember_job_handle(910313, 0xA00)
            out = _agy_reaper.reap_tracked_agy_procs(0.05)
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["already_exited"], 1)
        self.assertIn(("CloseHandle", (0xA00,)), calls)
        self.assertEqual(_agy_reaper.open_job_handles(), [])

    def test_reap_tracked_live_entry_uses_terminate_and_closes_job(self):
        shim = _ShimPopen(910314)
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_JOB_BIND": "1"}):
            pid = _agy_reaper.register_agy_proc("run-live", shim)
        fake, calls = _fake_win_api({"CloseHandle": lambda *a: 1})
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(_agy_reaper, "_win_api", fake):
            _agy_reaper._remember_job_handle(910314, 0xB00)
            out = _agy_reaper.reap_tracked_agy_procs(0.05)
        self.assertEqual(out["reaped"], 1)
        self.assertEqual(shim.terminate_calls, 1)  # legacy path under the sandbox gate
        self.assertIn(("CloseHandle", (0xB00,)), calls)


if __name__ == "__main__":
    unittest.main()