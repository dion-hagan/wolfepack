"""Hermetic tests for the Core SQLite WAL async job runner and its HTTP/SSE routes.

Covers wp-4y0.75: WAL setup, lane concurrency caps, retries and dead-lettering,
permanent failures, crash recovery on startup, cancellation, retry, idempotency,
the plugin prefix hook, subscriber bounds, and the whole ``/api/jobs`` surface over
a real socket on an ephemeral port.

Every test runs against a throwaway database in a ``TemporaryDirectory`` and stops
its runner in cleanup so the SQLite handles are released before Windows tries to
delete the directory.
"""
from __future__ import annotations

import json
import pathlib
import queue
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "wolfeden"))

import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import job_runner  # noqa: E402
import job_routes  # noqa: E402

_POLL_S = 0.02
_WAIT_TIMEOUT_S = 8.0
_TERMINAL_EVENTS = frozenset(
    ("job.succeeded", "job.failed", "job.cancelled", "job.dead_letter")
)


def _wait_until(predicate, *, timeout: float = _WAIT_TIMEOUT_S, message: str = "condition") -> None:
    """Poll ``predicate`` until true; fail with ``message`` if it never becomes true."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(_POLL_S)
    raise AssertionError("timed out waiting for %s" % message)


def _drain(q) -> list:
    """Empty everything already queued into ``[(event_name, payload), ...]``."""
    events: list = []
    while True:
        try:
            item = q.get_nowait()
        except queue.Empty:
            return events
        if item is None:  # sentinel: the runner stopped or this subscriber went away
            return events
        events.append((str(item.get("type") or ""), item))


def _drain_until(q, event_name: str, *, timeout: float = 3.0) -> list:
    """Drain until ``event_name`` arrives.

    ``_finalize`` commits the terminal status to SQLite *before* it publishes, so
    ``wait_for_job`` can come back a frame or two early. Polling for the event
    closes that race without a fixed sleep.
    """
    collected: list = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        collected.extend(_drain(q))
        if any(name == event_name for name, _ in collected):
            return collected
        time.sleep(_POLL_S)
    return collected


class JobRunnerTestCase(unittest.TestCase):
    """Base case: one runner per test on a private database."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-4y0-75-jobs-")
        self.addCleanup(self._tmp.cleanup)
        self.db_path = pathlib.Path(self._tmp.name) / "jobs.db"
        self.runner = job_runner.JobRunner(self.db_path, poll_interval_s=_POLL_S)
        self.addCleanup(self.runner.stop, 3.0)
        self.runner.start()
        self._counter_lock = threading.Lock()
        self._in_flight = 0
        self._max_in_flight = 0

    # -- helpers ---------------------------------------------------------------

    def _track(self, ctx: "job_runner.JobContext", *, sleep_s: float = 0.12) -> dict:
        """Handler that records how many jobs run at once."""
        with self._counter_lock:
            self._in_flight += 1
            self._max_in_flight = max(self._max_in_flight, self._in_flight)
        try:
            time.sleep(sleep_s)
        finally:
            with self._counter_lock:
                self._in_flight -= 1
        return {"kind": ctx.kind, "lane": ctx.lane, "attempt": ctx.attempt}

    def _reset_counters(self) -> None:
        with self._counter_lock:
            self._in_flight = 0
            self._max_in_flight = 0

    @property
    def max_in_flight(self) -> int:
        with self._counter_lock:
            return int(self._max_in_flight)

    def _seed_running_rows(self, rows: list[dict]) -> None:
        """Write ``running`` rows straight into SQLite, as an unclean exit leaves them."""
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            now = job_runner._utc_now_iso()
            for row in rows:
                conn.execute(
                    "INSERT INTO jobs (id, kind, lane, payload_json, status, priority, attempt, "
                    "max_retries, backoff_base_s, backoff_max_s, timeout_s, idempotency_key, "
                    "owner_kind, plugin_id, progress_pct, progress_msg, result_json, error, "
                    "cancel_requested, created_at, started_at, next_run_at, finished_at) "
                    "VALUES (?, ?, ?, '{}', 'running', 100, ?, ?, 0.5, 60.0, NULL, NULL, "
                    "'core', NULL, 0, '', NULL, NULL, ?, ?, ?, NULL, NULL)",
                    (
                        row["id"],
                        row.get("kind", "test.seeded"),
                        row.get("lane", "seeded"),
                        int(row.get("attempt", 1)),
                        int(row.get("max_retries", 3)),
                        int(row.get("cancel_requested", 0)),
                        now,
                        now,
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def _wait_terminal(self, expected: int, *, timeout: float = _WAIT_TIMEOUT_S) -> None:
        def _reached() -> bool:
            listing = self.runner.list_jobs(limit=500)
            done = sum(
                1
                for job in listing["jobs"]
                if str(job["status"]) in job_runner.TERMINAL_JOB_STATUSES
            )
            return done >= expected

        _wait_until(_reached, timeout=timeout, message="%d terminal jobs" % expected)

    def _wait_status(self, job_id: str, status: str, *, timeout: float = _WAIT_TIMEOUT_S) -> None:
        _wait_until(
            lambda: str(self.runner.get_job(job_id)["status"]) == status,
            timeout=timeout,
            message="job %s to reach %s" % (job_id, status),
        )


# --- storage -------------------------------------------------------------------


class TestJobRunnerStorage(JobRunnerTestCase):
    def test_database_is_wal_and_parent_dir_is_created(self) -> None:
        self.assertEqual(self.runner.journal_mode(), "wal")
        self.assertTrue(self.db_path.exists())

        nested = pathlib.Path(self._tmp.name) / "deep" / "nested" / "jobs.db"
        runner = job_runner.JobRunner(nested, poll_interval_s=_POLL_S)
        self.addCleanup(runner.stop, 3.0)
        self.assertTrue(nested.parent.is_dir())
        self.assertEqual(runner.journal_mode(), "wal")

    def test_default_db_path_honours_env_override(self) -> None:
        override = str(pathlib.Path(self._tmp.name) / "custom" / "jobs.db")
        previous = job_runner.os.environ.get("WOLFEPACK_JOBS_DB_PATH")
        job_runner.os.environ["WOLFEPACK_JOBS_DB_PATH"] = override
        try:
            self.assertEqual(job_runner.default_jobs_db_path(), pathlib.Path(override))
        finally:
            if previous is None:
                job_runner.os.environ.pop("WOLFEPACK_JOBS_DB_PATH", None)
            else:
                job_runner.os.environ["WOLFEPACK_JOBS_DB_PATH"] = previous
        self.assertEqual(
            job_runner.default_jobs_db_path().parts[-3:],
            (".wolfepack", "local", "jobs.db"),
        )

    def test_default_runner_singleton_is_reusable_and_resettable(self) -> None:
        previous = job_runner.os.environ.get("WOLFEPACK_JOBS_DB_PATH")
        job_runner.os.environ["WOLFEPACK_JOBS_DB_PATH"] = str(
            pathlib.Path(self._tmp.name) / "default.db"
        )
        try:
            job_runner.reset_default_job_runner()
            first = job_runner.get_default_job_runner()
            self.assertIs(first, job_runner.get_default_job_runner())
            self.assertTrue(first.is_running)
            job_runner.reset_default_job_runner()
            self.assertTrue(first.is_stopped)
            self.assertIsNot(first, job_runner.get_default_job_runner())
        finally:
            job_runner.reset_default_job_runner()
            if previous is None:
                job_runner.os.environ.pop("WOLFEPACK_JOBS_DB_PATH", None)
            else:
                job_runner.os.environ["WOLFEPACK_JOBS_DB_PATH"] = previous

    def test_first_default_runner_with_auto_start_is_live_immediately(self) -> None:
        previous = job_runner.os.environ.get("WOLFEPACK_JOBS_DB_PATH")
        job_runner.os.environ["WOLFEPACK_JOBS_DB_PATH"] = str(
            pathlib.Path(self._tmp.name) / "auto-start.db"
        )
        try:
            job_runner.reset_default_job_runner()
            first = job_runner.get_default_job_runner(auto_start=True)
            self.assertTrue(
                first.is_running,
                "the very first get_default_job_runner(auto_start=True) call must "
                "start the dispatcher, not only a later resume call",
            )
            # It really dispatches: a queued job runs without any further nudge.
            first.register_handler("test.autostart", lambda ctx: {"ok": True})
            job = first.enqueue("test.autostart")
            final = first.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
            self.assertEqual(final["status"], "succeeded")
        finally:
            job_runner.reset_default_job_runner()
            if previous is None:
                job_runner.os.environ.pop("WOLFEPACK_JOBS_DB_PATH", None)
            else:
                job_runner.os.environ["WOLFEPACK_JOBS_DB_PATH"] = previous

    def test_enqueue_validation_rejects_bad_input(self) -> None:
        self.runner.register_handler("test.ok", lambda ctx: {"ok": True})
        cases = [
            ("BAD KIND", None, {}, "invalid_kind"),
            ("test.unknown", None, {}, "unknown_job_kind"),
            ("test.ok", None, {"lane": "Not A Lane"}, "invalid_lane"),
            ("test.ok", None, {"priority": True}, "invalid_priority"),
            ("test.ok", None, {"priority": 1.5}, "invalid_priority"),
            ("test.ok", None, {"max_retries": -1}, "invalid_max_retries"),
            ("test.ok", None, {"timeout_s": 0}, "invalid_timeout_s"),
            ("test.ok", ["not", "a", "dict"], {}, "invalid_payload"),
            ("test.ok", {"bad": object()}, {}, "invalid_payload"),
            ("test.ok", None, {"idempotency_key": "has spaces"}, "invalid_idempotency_key"),
            ("test.ok", None, {"owner_kind": "Not Valid"}, "invalid_owner_kind"),
        ]
        for kind, payload, kwargs, code in cases:
            with self.subTest(kind=kind, payload=payload, kwargs=kwargs):
                with self.assertRaises(job_runner.JobBadRequest) as caught:
                    self.runner.enqueue(kind, payload, **kwargs)
                self.assertEqual(caught.exception.code, code)

    def test_enqueue_rejects_oversized_payload(self) -> None:
        self.runner.register_handler("test.ok", lambda ctx: {"ok": True})
        huge = {"blob": "x" * (job_runner.MAX_PAYLOAD_BYTES + 1)}
        with self.assertRaises(job_runner.JobBadRequest) as caught:
            self.runner.enqueue("test.ok", huge)
        self.assertEqual(caught.exception.code, "payload_too_large")

    def test_get_job_rejects_malformed_and_missing_ids(self) -> None:
        with self.assertRaises(job_runner.JobBadRequest) as caught:
            self.runner.get_job("not-a-job-id")
        self.assertEqual(caught.exception.code, "invalid_job_id")
        with self.assertRaises(job_runner.JobNotFound):
            self.runner.get_job("job_000000000000")

    def test_lane_limit_validation_and_unknown_lane_default(self) -> None:
        self.assertEqual(self.runner.lane_limit("nobody"), job_runner.DEFAULT_LANE_LIMIT)
        self.assertEqual(self.runner.lane_limit("gpu"), 1)
        for bad in (0, -3, True, 2.5, "4"):
            with self.subTest(bad=bad):
                with self.assertRaises(job_runner.JobBadRequest):
                    self.runner.set_lane_limit("scratch", bad)
        self.runner.set_lane_limit("scratch", 3)
        self.assertEqual(self.runner.lane_limit("scratch"), 3)
        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.set_lane_limit("Bad Lane", 2)

    def test_list_jobs_filters_counts_and_bounds(self) -> None:
        self.runner.register_handler("test.a", lambda ctx: {"ok": True})
        self.runner.register_handler("test.b", lambda ctx: {"ok": True})
        self.runner.enqueue("test.a", lane="alpha")
        self.runner.enqueue("test.b", lane="beta")
        self._wait_terminal(2)

        listing = self.runner.list_jobs()
        self.assertEqual(listing["total"], 2)
        self.assertEqual(listing["counts"]["succeeded"], 2)
        self.assertEqual(
            sorted(listing["lane_limits"]), sorted(job_runner.DEFAULT_LANE_LIMITS)
        )

        by_lane = self.runner.list_jobs(lane="alpha")
        self.assertEqual(by_lane["total"], 1)
        self.assertEqual(by_lane["jobs"][0]["lane"], "alpha")

        by_kind = self.runner.list_jobs(kind="test.b", status="succeeded")
        self.assertEqual(by_kind["total"], 1)

        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.list_jobs(status="nonsense")
        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.list_jobs(limit=0)
        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.list_jobs(lane="Bad Lane")


# --- execution -----------------------------------------------------------------


class TestJobRunnerExecution(JobRunnerTestCase):
    def test_job_runs_reports_progress_and_persists_across_restart(self) -> None:
        seen: list[tuple[int, str]] = []

        def handler(ctx: "job_runner.JobContext") -> dict:
            seen.append((ctx.attempt, ctx.lane))
            ctx.report_progress(25, "quarter")
            ctx.report_progress(150, "clamped high")
            ctx.report_progress(-5, "clamped low")
            return {"answer": 42}

        self.runner.register_handler("test.progress", handler, default_lane="media")
        sub_id, q = self.runner.subscribe()
        try:
            job = self.runner.enqueue("test.progress", {"n": 1})
            self.assertEqual(job["status"], "queued")
            self.assertEqual(job["lane"], "media")
            final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
            events = _drain_until(q, "job.succeeded")
        finally:
            self.runner.unsubscribe(sub_id)

        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["result"], {"answer": 42})
        self.assertEqual(final["progress_pct"], 100)
        self.assertEqual(seen, [(1, "media")])
        self.assertEqual([name for name, _ in events][0], "job.queued")
        self.assertEqual(
            [int(p["progress_pct"]) for name, p in events if name == "job.progress"],
            [25, 100, 0],
        )
        # Terminal frames carry the job record rather than a bare progress field.
        self.assertEqual(
            [int(p["job"]["progress_pct"]) for name, p in events if name == "job.succeeded"],
            [100],
        )

        # A fresh runner on the same file sees the finished job unchanged.
        self.runner.stop(timeout=3.0)
        revived = job_runner.JobRunner(self.db_path, poll_interval_s=_POLL_S)
        self.addCleanup(revived.stop, 3.0)
        again = revived.get_job(job["id"])
        self.assertEqual(again["status"], "succeeded")
        self.assertEqual(again["result"], {"answer": 42})
        self.assertEqual(
            revived.recover_crashed_jobs(),
            {"requeued": 0, "dead_letter": 0, "cancelled": 0},
        )

    def test_gpu_lane_serialises_while_io_lane_runs_in_parallel(self) -> None:
        self.runner.register_handler("test.track", self._track)
        self.runner.set_lane_limit("gpu", 1)

        for _ in range(3):
            self.runner.enqueue("test.track", lane="gpu", timeout_s=30.0)
        self._wait_terminal(3)
        self.assertEqual(self.max_in_flight, 1, "the gpu lane must never overlap")

        self._reset_counters()
        self.assertEqual(self.runner.lane_limit("io"), 4, "io ships with a 4-job default cap")
        for _ in range(4):
            self.runner.enqueue("test.track", lane="io", timeout_s=30.0)
        self._wait_terminal(7)
        self.assertGreaterEqual(
            self.max_in_flight, 2, "the io lane should run jobs in parallel"
        )

    def test_handler_default_lane_is_used_when_none_given(self) -> None:
        lanes: list[str] = []

        def handler(ctx: "job_runner.JobContext") -> str:
            lanes.append(ctx.lane)
            return ctx.lane

        self.runner.register_handler("test.laned", handler, default_lane="media")
        job = self.runner.enqueue("test.laned")
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["result"], "media")
        self.assertEqual(lanes, ["media"])

    def test_transient_failure_retries_then_succeeds(self) -> None:
        attempts: list[int] = []

        def handler(ctx: "job_runner.JobContext") -> dict:
            attempts.append(ctx.attempt)
            if ctx.attempt < 3:
                raise RuntimeError("transient boom %d" % ctx.attempt)
            return {"attempt": ctx.attempt}

        self.runner.register_handler("test.flaky", handler)
        sub_id, q = self.runner.subscribe()
        try:
            job = self.runner.enqueue(
                "test.flaky",
                max_retries=5,
                backoff_base_s=0.01,
                backoff_max_s=0.05,
                timeout_s=30.0,
            )
            final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
            events = [name for name, _ in _drain_until(q, "job.succeeded")]
        finally:
            self.runner.unsubscribe(sub_id)

        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(attempts, [1, 2, 3])
        self.assertEqual(final["attempt"], 3)
        self.assertEqual(final["result"], {"attempt": 3})
        self.assertIn("job.retry_scheduled", events)
        self.assertIn("job.succeeded", events)

    def test_backoff_doubles_and_a_zero_cap_means_an_immediate_retry(self) -> None:
        calls: list[int] = []

        def flaky(ctx: "job_runner.JobContext") -> dict:
            calls.append(ctx.attempt)
            if ctx.attempt < 4:
                raise RuntimeError("transient %d" % ctx.attempt)
            return {"done": ctx.attempt}

        self.runner.register_handler("test.backoff", flaky)
        sub_id, q = self.runner.subscribe()
        try:
            job = self.runner.enqueue(
                "test.backoff",
                max_retries=5,
                backoff_base_s=0.25,
                backoff_max_s=60.0,
                timeout_s=30.0,
            )
            final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
            delays = [
                payload["retry_in_s"]
                for name, payload in _drain_until(q, "job.succeeded")
                if name == "job.retry_scheduled"
            ]
        finally:
            self.runner.unsubscribe(sub_id)

        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(calls, [1, 2, 3, 4])
        # base * 2**(attempt-1): 0.25, 0.5, 1.0 -- exact in binary floating point.
        self.assertEqual(delays, [0.25, 0.5, 1.0])

        # backoff_max_s=0.0 is a real cap, not "unset": the retry is immediate.
        zero_calls: list[int] = []

        def once_only(ctx: "job_runner.JobContext") -> dict:
            zero_calls.append(ctx.attempt)
            if ctx.attempt < 2:
                raise RuntimeError("one failure")
            return {"ok": True}

        self.runner.register_handler("test.zero-cap", once_only)
        sub_id2, q2 = self.runner.subscribe()
        try:
            job2 = self.runner.enqueue(
                "test.zero-cap",
                max_retries=3,
                backoff_base_s=5.0,
                backoff_max_s=0.0,
                timeout_s=30.0,
            )
            final2 = self.runner.wait_for_job(job2["id"], timeout=_WAIT_TIMEOUT_S)
            delays2 = [
                payload["retry_in_s"]
                for name, payload in _drain_until(q2, "job.succeeded")
                if name == "job.retry_scheduled"
            ]
        finally:
            self.runner.unsubscribe(sub_id2)

        self.assertEqual(final2["status"], "succeeded")
        self.assertEqual(zero_calls, [1, 2])
        self.assertEqual(delays2, [0.0], "a 0.0 cap must clamp the 5.0s delay to 0.0")

    def test_huge_attempt_count_never_overflows_the_backoff(self) -> None:
        # A row seeded with an attempt count far beyond any API-accepted value
        # must still schedule a retry instead of raising OverflowError while
        # computing 2 ** attempt or formatting the next-run timestamp.
        self.runner.register_handler("test.never", lambda ctx: None)
        self._seed_running_rows([
            {"id": "job_cccccccc0001", "attempt": 5000, "max_retries": 5000},
        ])
        spec = dict(self.runner.get_job("job_cccccccc0001"))
        sub_id, q = self.runner.subscribe()
        try:
            self.runner._handle_failure(
                "job_cccccccc0001", spec, RuntimeError("late boom")
            )
            events = _drain_until(q, "job.retry_scheduled", timeout=3.0)
        finally:
            self.runner.unsubscribe(sub_id)

        delays = [
            payload["retry_in_s"] for name, payload in events
            if name == "job.retry_scheduled"
        ]
        # The clamped delay is the row's backoff_max_s (60.0), not 0.5 * 2**4999.
        self.assertEqual(delays, [60.0])
        row = self.runner.get_job("job_cccccccc0001")
        self.assertEqual(row["status"], "queued")
        self.assertIn("RuntimeError", str(row["error"]))
        self.assertIsNotNone(row["next_run_at"])

    def test_exhausted_retries_dead_letter_and_zero_retries_fails(self) -> None:
        calls: list[str] = []

        def handler(ctx: "job_runner.JobContext") -> None:
            calls.append(ctx.job_id)
            raise ValueError("always fails")

        self.runner.register_handler("test.dead", handler)
        job = self.runner.enqueue(
            "test.dead", max_retries=2, backoff_base_s=0.01, timeout_s=30.0
        )
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "dead_letter")
        self.assertEqual(final["attempt"], 3, "one initial run plus two retries")
        self.assertIn("ValueError", str(final["error"]))
        self.assertEqual(len(calls), 3)

        once = self.runner.enqueue(
            "test.dead", max_retries=0, backoff_base_s=0.01, timeout_s=30.0
        )
        final2 = self.runner.wait_for_job(once["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final2["status"], "failed")
        self.assertEqual(final2["attempt"], 1)

    def test_permanent_error_fails_without_retrying(self) -> None:
        calls: list[int] = []

        def handler(ctx: "job_runner.JobContext") -> None:
            calls.append(ctx.attempt)
            raise job_runner.PermanentJobError("refused by policy")

        self.runner.register_handler("test.permanent", handler)
        job = self.runner.enqueue("test.permanent", max_retries=5, backoff_base_s=0.01)
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["attempt"], 1)
        self.assertEqual(calls, [1])
        self.assertIn("refused by policy", str(final["error"]))

    def test_error_text_is_redacted_before_it_is_stored(self) -> None:
        def leaky(ctx: "job_runner.JobContext") -> None:
            raise RuntimeError(
                "upstream 401: sk-live-AbCdEfGhIjKlMnOpQRS and "
                "Bearer abcdefgh.ijklmnop.qrstuv and C:\\Users\\testuser\\appdata"
            )

        self.runner.register_handler("test.leaky", leaky)
        job = self.runner.enqueue("test.leaky", max_retries=0, timeout_s=30.0)
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "failed")
        error = str(final["error"])
        self.assertNotIn("sk-live-AbCdEfGhIjKlMnOpQRS", error)
        self.assertNotIn("abcdefgh.ijklmnop.qrstuv", error)
        self.assertNotIn("testuser", error)
        self.assertIn("[redacted]", error)
        # The non-secret context survives so the failure stays diagnosable.
        self.assertIn("RuntimeError", error)
        self.assertIn("upstream 401", error)

        # PermanentJobError messages are redacted on the way to the record too.
        def refuse(ctx: "job_runner.JobContext") -> None:
            raise job_runner.PermanentJobError(
                "policy denied the key sk-proj-ZzYyXxWwVvUuTtSs"
            )

        self.runner.register_handler("test.refuse", refuse)
        job2 = self.runner.enqueue("test.refuse", max_retries=2, timeout_s=30.0)
        final2 = self.runner.wait_for_job(job2["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final2["status"], "failed")
        self.assertNotIn("sk-proj-ZzYyXxWwVvUuTtSs", str(final2["error"]))
        self.assertIn("policy denied", str(final2["error"]))

    def test_stored_error_text_is_length_capped(self) -> None:
        def verbose(ctx: "job_runner.JobContext") -> None:
            raise RuntimeError("word " * 400)  # ~2000 chars, no secrets

        self.runner.register_handler("test.verbose", verbose)
        job = self.runner.enqueue("test.verbose", max_retries=0, timeout_s=30.0)
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        error = str(final["error"])
        self.assertLessEqual(len(error), 515)  # 512 chars + the ellipsis
        self.assertTrue(error.endswith("..."))

    def test_cancelled_exception_ends_the_job_without_a_retry(self) -> None:
        def handler(ctx: "job_runner.JobContext") -> str:
            raise job_runner.JobCancelledError("stopped upstream")

        self.runner.register_handler("test.cancelled", handler)
        job = self.runner.enqueue("test.cancelled", max_retries=5)
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["attempt"], 1, "cancellation must not consume a retry")

    def test_timeout_fails_a_stuck_job(self) -> None:
        def handler(ctx: "job_runner.JobContext") -> str:
            time.sleep(1.5)
            return "too late"

        self.runner.register_handler("test.slow", handler)
        job = self.runner.enqueue("test.slow", timeout_s=0.2)
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "failed")
        self.assertIn("timeout", str(final["error"]))

    def test_timed_out_gpu_worker_blocks_the_lane_until_its_thread_exits(self) -> None:
        release = threading.Event()

        def unresponsive(ctx: "job_runner.JobContext") -> str:
            # Deliberately ignores cancellation: only the thread exiting frees
            # the lane, exactly like a stuck CUDA call would.
            release.wait(5.0)
            return "late"

        self.runner.register_handler("test.unresponsive", unresponsive)
        first = self.runner.enqueue("test.unresponsive", lane="gpu", timeout_s=0.2)
        self._wait_status(first["id"], "failed")
        # The first worker thread is still inside its handler at this point.
        second = self.runner.enqueue("test.unresponsive", lane="gpu")
        time.sleep(0.3)
        self.assertEqual(
            self.runner.get_job(second["id"])["status"],
            "queued",
            "the timed-out worker thread must keep the gpu lane occupied",
        )
        release.set()
        final = self.runner.wait_for_job(second["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")

    def test_handler_registry_rules(self) -> None:
        self.runner.register_handler("test.one", lambda ctx: 1)
        self.assertTrue(self.runner.has_handler("test.one"))
        self.assertFalse(self.runner.has_handler("test.two"))
        with self.assertRaises(job_runner.JobConflict):
            self.runner.register_handler("test.one", lambda ctx: 2)
        self.runner.register_handler("test.one", lambda ctx: 2, overwrite=True)
        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.register_handler("test.three", "not callable")
        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.register_handler("Bad_Kind", lambda ctx: 1)
        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.register_handler("test.four", lambda ctx: 1, default_lane="Bad Lane")
        self.assertIn("test.one", self.runner.registered_kinds())

    def test_prefix_handler_serves_plugin_kinds(self) -> None:
        seen: list[tuple[str, dict]] = []

        def plugin_handler(ctx: "job_runner.JobContext") -> dict:
            seen.append((ctx.kind, ctx.payload))
            return {"handled": ctx.kind}

        self.runner.register_prefix_handler("plugin:", plugin_handler)
        self.assertTrue(self.runner.has_handler("plugin:demo.run"))
        self.assertFalse(self.runner.has_handler("core.run"))

        job = self.runner.enqueue("plugin:demo.run", {"step": 1})
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["result"], {"handled": "plugin:demo.run"})
        self.assertEqual(seen, [("plugin:demo.run", {"step": 1})])

        # An exact registration always wins over the prefix hook.
        self.runner.register_handler("plugin:demo.run", lambda ctx: {"exact": True})
        job2 = self.runner.enqueue("plugin:demo.run")
        final2 = self.runner.wait_for_job(job2["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final2["result"], {"exact": True})

        with self.assertRaises(job_runner.JobConflict):
            self.runner.register_prefix_handler("plugin:", plugin_handler)
        self.runner.register_prefix_handler("plugin:", plugin_handler, overwrite=True)
        with self.assertRaises(job_runner.JobBadRequest):
            self.runner.register_prefix_handler("Not A Prefix", plugin_handler)

    def test_idempotency_key_reuses_active_job_then_allows_a_new_one(self) -> None:
        gate = threading.Event()
        self.runner.register_handler("test.gated", lambda ctx: bool(gate.wait(5.0)))
        first = self.runner.enqueue("test.gated", idempotency_key="dedup-demo")
        second = self.runner.enqueue("test.gated", idempotency_key="dedup-demo")
        self.assertEqual(first["id"], second["id"])

        gate.set()
        final = self.runner.wait_for_job(first["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")

        third = self.runner.enqueue("test.gated", idempotency_key="dedup-demo")
        self.assertNotEqual(first["id"], third["id"])
        self.runner.wait_for_job(third["id"], timeout=_WAIT_TIMEOUT_S)

    def test_retry_conflicts_when_another_active_job_holds_the_key(self) -> None:
        gate = threading.Event()
        attempts = {"n": 0}

        def handler(ctx: "job_runner.JobContext") -> bool:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("first attempt fails")
            return bool(gate.wait(5.0))

        self.runner.register_handler("test.keyed", handler)
        first = self.runner.enqueue(
            "test.keyed",
            idempotency_key="dup-key",
            max_retries=0,
            backoff_base_s=0.01,
            timeout_s=30.0,
        )
        final = self.runner.wait_for_job(first["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "failed")

        # A second job with the same key is now active and holds the unique slot.
        second = self.runner.enqueue(
            "test.keyed", idempotency_key="dup-key", timeout_s=30.0
        )
        self.assertNotEqual(first["id"], second["id"])

        # Retrying the failed job would collide with the active job's key: a
        # 409 from the runner, not a leaked sqlite3.IntegrityError.
        with self.assertRaises(job_runner.JobConflict) as caught:
            self.runner.retry_job(first["id"])
        self.assertEqual(caught.exception.code, "idempotency_key_active")

        gate.set()
        self.runner.wait_for_job(second["id"], timeout=_WAIT_TIMEOUT_S)

    def test_subscriber_bounds_drop_oldest_and_cap_count(self) -> None:
        def handler(ctx: "job_runner.JobContext") -> str:
            for i in range(job_runner.MAX_SUBSCRIBER_QUEUE + 40):
                ctx.report_progress(i % 101, "tick %d" % i)
            return "done"

        self.runner.register_handler("test.spam", handler)
        sub_id, q = self.runner.subscribe()
        try:
            job = self.runner.enqueue("test.spam", timeout_s=30.0)
            self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
            self.assertLessEqual(q.qsize(), job_runner.MAX_SUBSCRIBER_QUEUE)
            self.assertEqual(_drain_until(q, "job.succeeded")[-1][0], "job.succeeded")
        finally:
            self.runner.unsubscribe(sub_id)

        ids = [self.runner.subscribe()[0] for _ in range(job_runner.MAX_SUBSCRIBERS + 6)]
        self.assertEqual(self.runner.subscriber_count(), job_runner.MAX_SUBSCRIBERS)
        for sub_id in ids:
            self.runner.unsubscribe(sub_id)
        self.assertEqual(self.runner.subscriber_count(), 0)

    def test_evicted_subscriber_is_woken_with_the_stop_sentinel(self) -> None:
        oldest_id, oldest_q = self.runner.subscribe()
        for _ in range(job_runner.MAX_SUBSCRIBERS - 1):
            self.runner.subscribe()
        # One subscription past the cap evicts the oldest subscriber.
        self.runner.subscribe()
        self.assertEqual(self.runner.subscriber_count(), job_runner.MAX_SUBSCRIBERS)
        try:
            sentinel = oldest_q.get(timeout=3.0)
        except queue.Empty:
            self.fail("the evicted subscriber was never woken with a sentinel")
        self.assertIsNone(sentinel)
        # The registry no longer knows the evicted id; unsubscribing is a no-op.
        self.runner.unsubscribe(oldest_id)

    def test_subscribe_is_rejected_once_the_runner_stopped(self) -> None:
        self.runner.stop(timeout=3.0)
        with self.assertRaises(job_runner.JobConflict) as caught:
            self.runner.subscribe()
        self.assertEqual(caught.exception.code, "runner_stopped")

    def test_stop_is_idempotent_and_releases_the_database(self) -> None:
        self.runner.register_handler("test.noop", lambda ctx: "ok")
        job = self.runner.enqueue("test.noop")
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded", "the job must really run before stop()")
        self.runner.stop(timeout=3.0)
        self.runner.stop(timeout=3.0)
        self.assertTrue(self.runner.is_stopped)
        with self.assertRaises(job_runner.JobConflict):
            self.runner.start()
        with self.assertRaises(job_runner.JobError):
            self.runner.list_jobs()


# --- crash recovery / cancellation ---------------------------------------------


class TestJobRunnerRecovery(JobRunnerTestCase):
    def test_startup_recovery_requeues_deadletters_and_cancels(self) -> None:
        # __init__ runs recovery itself, so build the successor against a clean
        # database first and seed the crashed rows afterwards.
        revived = job_runner.JobRunner(self.db_path, poll_interval_s=_POLL_S)
        self.addCleanup(revived.stop, 3.0)
        revived.register_handler("test.seeded", self._track)
        self.assertEqual(
            revived.recover_crashed_jobs(),
            {"requeued": 0, "dead_letter": 0, "cancelled": 0},
            "a database with no running rows recovers nothing",
        )

        self.runner.stop(timeout=3.0)
        self._seed_running_rows([
            {"id": "job_aaaaaaaa0001", "attempt": 1, "max_retries": 3},
            {"id": "job_aaaaaaaa0002", "attempt": 5, "max_retries": 3},
            {"id": "job_aaaaaaaa0003", "attempt": 1, "max_retries": 3, "cancel_requested": 1},
        ])

        counts = revived.recover_crashed_jobs()
        self.assertEqual(counts, {"requeued": 1, "dead_letter": 1, "cancelled": 1})

        requeued = revived.get_job("job_aaaaaaaa0001")
        self.assertEqual(requeued["status"], "queued")
        self.assertEqual(requeued["error"], "recovered_after_crash")
        self.assertIsNone(requeued["finished_at"])

        dead = revived.get_job("job_aaaaaaaa0002")
        self.assertEqual(dead["status"], "dead_letter")
        self.assertEqual(dead["error"], "recovered_after_crash_exhausted")
        self.assertTrue(dead["finished_at"])

        cancelled = revived.get_job("job_aaaaaaaa0003")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(cancelled["finished_at"])

        # The requeued job really runs again once the dispatcher is live.
        revived.start()
        final = revived.wait_for_job("job_aaaaaaaa0001", timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["attempt"], 2, "recovery keeps the attempt counter honest")

    def test_init_auto_recovers_running_rows_without_a_manual_call(self) -> None:
        # __init__ must run recovery itself: stop the base runner, seed crashed
        # rows behind its back, then build a successor and check the result.
        self.runner.stop(timeout=3.0)
        self._seed_running_rows([
            {"id": "job_dddddddd0001", "attempt": 1, "max_retries": 3},
        ])
        revived = job_runner.JobRunner(self.db_path, poll_interval_s=_POLL_S)
        self.addCleanup(revived.stop, 3.0)

        recovered = revived.get_job("job_dddddddd0001")
        self.assertEqual(recovered["status"], "queued", "__init__ must recover on its own")
        self.assertEqual(recovered["error"], "recovered_after_crash")
        self.assertEqual(
            revived.recover_crashed_jobs(),
            {"requeued": 0, "dead_letter": 0, "cancelled": 0},
            "nothing may be left to recover after construction",
        )

    def test_cancel_running_job_observes_the_flag(self) -> None:
        observed: list[bool] = []

        def handler(ctx: "job_runner.JobContext") -> str:
            for _ in range(400):
                if ctx.is_cancelled():
                    observed.append(True)
                    break
                time.sleep(0.01)
            ctx.check_cancelled()
            return "never reached"

        self.runner.register_handler("test.cooperative", handler)
        job = self.runner.enqueue("test.cooperative", timeout_s=30.0)
        self._wait_status(job["id"], "running")

        sub_id, q = self.runner.subscribe(job_id=job["id"])
        try:
            requested = self.runner.cancel_job(job["id"])
            self.assertTrue(requested["cancel_requested"])
            final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
            events = [name for name, _ in _drain_until(q, "job.cancelled")]
        finally:
            self.runner.unsubscribe(sub_id)

        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(observed, [True])
        self.assertIn("job.cancel_requested", events)
        self.assertIn("job.cancelled", events)

    def test_cancel_queued_job_finishes_immediately(self) -> None:
        gate = threading.Event()
        self.runner.register_handler("test.blocking", lambda ctx: bool(gate.wait(5.0)))
        self.runner.set_lane_limit("serial", 1)

        first = self.runner.enqueue("test.blocking", lane="serial", timeout_s=30.0)
        second = self.runner.enqueue("test.blocking", lane="serial", timeout_s=30.0)
        self._wait_status(first["id"], "running")

        cancelled = self.runner.cancel_job(second["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(cancelled["finished_at"])

        gate.set()
        self.runner.wait_for_job(first["id"], timeout=_WAIT_TIMEOUT_S)

    def test_cancel_terminal_conflicts_and_retry_requeues(self) -> None:
        gate = threading.Event()
        self.runner.register_handler("test.retryable", lambda ctx: bool(gate.wait(5.0)))
        self.runner.set_lane_limit("serial2", 1)
        first = self.runner.enqueue("test.retryable", lane="serial2", timeout_s=30.0)
        second = self.runner.enqueue("test.retryable", lane="serial2", timeout_s=30.0)
        self._wait_status(first["id"], "running")
        self.runner.cancel_job(second["id"])

        with self.assertRaises(job_runner.JobConflict) as caught:
            self.runner.cancel_job(second["id"])
        self.assertEqual(caught.exception.code, "job_already_terminal")

        gate.set()
        self.runner.wait_for_job(first["id"], timeout=_WAIT_TIMEOUT_S)

        retried = self.runner.retry_job(second["id"])
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(retried["attempt"], 0)
        self.assertFalse(retried["cancel_requested"])
        self.assertIsNone(retried["finished_at"])

        final = self.runner.wait_for_job(second["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")

        with self.assertRaises(job_runner.JobConflict) as caught:
            self.runner.retry_job(second["id"])
        self.assertEqual(caught.exception.code, "job_not_retryable")

    def test_retry_rejects_active_and_succeeded_jobs(self) -> None:
        gate = threading.Event()
        self.runner.register_handler("test.hold", lambda ctx: bool(gate.wait(5.0)))
        job = self.runner.enqueue("test.hold", timeout_s=30.0)
        self._wait_status(job["id"], "running")
        with self.assertRaises(job_runner.JobConflict) as caught:
            self.runner.retry_job(job["id"])
        self.assertEqual(caught.exception.code, "job_not_retryable")

        gate.set()
        self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        with self.assertRaises(job_runner.JobConflict):
            self.runner.retry_job(job["id"])  # succeeded
        with self.assertRaises(job_runner.JobNotFound):
            self.runner.retry_job("job_000000000000")

    def test_dead_letter_job_can_be_retried_to_success(self) -> None:
        state = {"fail": True}

        def handler(ctx: "job_runner.JobContext") -> dict:
            if state["fail"]:
                raise RuntimeError("boom")
            return {"recovered": True}

        self.runner.register_handler("test.recoverable", handler)
        job = self.runner.enqueue(
            "test.recoverable", max_retries=1, backoff_base_s=0.01, timeout_s=30.0
        )
        final = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "dead_letter")

        state["fail"] = False
        self.runner.retry_job(job["id"])
        again = self.runner.wait_for_job(job["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(again["status"], "succeeded")
        self.assertEqual(again["result"], {"recovered": True})


# --- HTTP + SSE ----------------------------------------------------------------


class _JobsRouteHandler(BaseHTTPRequestHandler):
    """Minimal stand-in for ``WolfeDenHandler``: same helper names, no server.py."""

    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args) -> None:
        return

    # -- handler API the routes expect ----------------------------------------

    def _json(self, status, payload, extra_headers=None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra_headers or {}).items():
            self.send_header(str(key), str(value))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _require_authenticated_caller(self, *, drain_body: bool = False):
        if drain_body:
            self._drain_unread_body()
        return {"kind": "human", "authenticated": True, "tier": "human", "thread_id": "test"}

    def _drain_unread_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > 0:
            try:
                self.rfile.read(min(length, 100_000))
            except OSError:
                pass

    def _read_json_body(self, max_bytes: int = 1_000_000):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0 or length > max_bytes:
            raise ValueError("missing or oversized body")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        return payload

    # -- dispatch --------------------------------------------------------------

    def _route(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        return path, [seg for seg in path.split("/") if seg], urllib.parse.parse_qs(parsed.query)

    def do_GET(self) -> None:
        path, parts, query = self._route()
        if job_routes.handle_get_jobs(self, path, query, runner=self.server.job_runner, parts=parts):
            return
        self._json(404, {"ok": False, "error": "not found: %s" % path, "code": "not_found"})

    def do_POST(self) -> None:
        path, parts, query = self._route()
        if job_routes.handle_post_jobs(self, path, None, runner=self.server.job_runner, parts=parts):
            return
        self._json(404, {"ok": False, "error": "not found: %s" % path, "code": "not_found"})


class TestJobRoutesHttp(unittest.TestCase):
    """End-to-end HTTP/SSE coverage on an ephemeral 127.0.0.1 port."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wp-4y0-75-jobs-http-")
        cls.db_path = pathlib.Path(cls._tmp.name) / "jobs.db"
        cls.runner = job_runner.JobRunner(cls.db_path, poll_interval_s=_POLL_S)
        cls.runner.start()
        cls.gate = threading.Event()
        cls.progress_gate = threading.Event()

        def blocking(ctx: "job_runner.JobContext") -> str:
            ctx.check_cancelled()
            cls.gate.wait(10.0)
            ctx.check_cancelled()
            return "released"

        def progressive(ctx: "job_runner.JobContext") -> dict:
            # Hold until the test has attached its SSE reader, so the snapshot frame
            # is guaranteed to precede every progress frame.
            cls.progress_gate.wait(10.0)
            ctx.check_cancelled()
            ctx.report_progress(40, "halfway")
            time.sleep(0.05)
            ctx.report_progress(90, "nearly")
            return {"done": True}

        cls.runner.register_handler("test.echo", lambda ctx: {"echo": ctx.payload})
        cls.runner.register_handler("test.blocking", blocking)
        cls.runner.register_handler("test.progressive", progressive)

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _JobsRouteHandler)
        cls.httpd.job_runner = cls.runner
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.gate.set()
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        try:
            cls.runner.stop(timeout=3.0)
        except Exception:
            pass
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self.gate.clear()
        self.progress_gate.clear()
        self.runner.set_lane_limit("serialhttp", 1)

    # -- request helpers -------------------------------------------------------

    def _url(self, path: str) -> str:
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def _request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self._url(path), data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(
                    resp.read().decode("utf-8")
                )
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, json.loads(
                exc.read().decode("utf-8")
            )

    def _get(self, path: str):
        return self._request("GET", path)

    def _post(self, path: str, body: dict | None = None):
        return self._request("POST", path, body if body is not None else {})

    def _get_raw(self, path: str) -> tuple[int, dict, str]:
        try:
            with urllib.request.urlopen(self._url(path), timeout=10) as resp:
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, headers, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            headers = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, headers, exc.read().decode("utf-8")

    def _stream_frames(self, path: str, collected: list, stop: threading.Event) -> None:
        """Read SSE frames into ``collected`` until a terminal job event arrives."""
        try:
            with urllib.request.urlopen(self._url(path), timeout=12) as resp:
                self.sse_headers = {k.lower(): v for k, v in resp.headers.items()}
                current = ""
                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline and not stop.is_set():
                    line = resp.readline()
                    if not line:
                        break
                    text = line.decode("utf-8").rstrip("\r\n")
                    if text.startswith("event: "):
                        current = text[len("event: "):].strip()
                    elif text.startswith("data: ") and current:
                        collected.append((current, json.loads(text[len("data: "):])))
                        if current in _TERMINAL_EVENTS:
                            stop.set()
                            break
                        current = ""
        except Exception as exc:  # surfaced by the asserting test
            self.sse_error = exc

    def _wait_terminal(self, job_id: str, *, timeout: float = _WAIT_TIMEOUT_S) -> dict:
        _wait_until(
            lambda: str(self.runner.get_job(job_id)["status"]) in job_runner.TERMINAL_JOB_STATUSES,
            timeout=timeout,
            message="job %s to finish" % job_id,
        )
        return self.runner.get_job(job_id)

    # -- tests -----------------------------------------------------------------

    def test_unrelated_paths_fall_through_to_404(self) -> None:
        for path in ("/api/channels", "/api/jobs-admin", "/health"):
            with self.subTest(path=path):
                status, _, body = self._get(path)
                self.assertEqual(status, 404)
                self.assertEqual(body.get("code"), "not_found")

    def test_post_enqueue_get_list_and_get_one(self) -> None:
        status, hdrs, body = self._post(
            "/api/jobs", {"kind": "test.echo", "payload": {"hello": "world"}, "lane": "io"}
        )
        self.assertEqual(status, 201, body)
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        self.assertTrue(body["ok"])
        self.assertEqual(body["schema"], job_routes.JOBS_SCHEMA)
        job = body["job"]
        self.assertEqual(job["kind"], "test.echo")
        self.assertEqual(job["lane"], "io")

        self._wait_terminal(job["id"])

        status, _, listing = self._get("/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(listing["schema"], job_routes.JOBS_SCHEMA)
        self.assertTrue(listing["ok"])
        self.assertGreaterEqual(listing["total"], 1)
        self.assertIn("gpu", listing["lane_limits"])
        self.assertTrue(any(str(item["id"]) == job["id"] for item in listing["jobs"]))

        status, _, one = self._get("/api/jobs/%s" % job["id"])
        self.assertEqual(status, 200)
        self.assertEqual(one["job"]["id"], job["id"])
        self.assertEqual(one["job"]["result"], {"echo": {"hello": "world"}})

    def test_post_validation_maps_to_400_and_404(self) -> None:
        status, _, body = self._post("/api/jobs", {"kind": "test.nope"})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "unknown_job_kind")

        status, _, body = self._post("/api/jobs", {})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_kind")

        status, _, body = self._post("/api/jobs", {"kind": "test.echo", "priority": True})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_priority")

        status, _, body = self._get("/api/jobs/zzz")
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_job_id")

        status, _, body = self._get("/api/jobs/job_000000000000")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "job_not_found")

        status, _, body = self._post("/api/jobs/job_000000000000/cancel")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "job_not_found")

    def test_cancel_and_retry_over_http(self) -> None:
        first = self._post("/api/jobs", {"kind": "test.blocking", "lane": "serialhttp"})[2]["job"]
        _wait_until(
            lambda: str(self.runner.get_job(first["id"])["status"]) == "running",
            message="blocking job to start",
        )
        second = self._post("/api/jobs", {"kind": "test.blocking", "lane": "serialhttp"})[2]["job"]

        status, _, body = self._post("/api/jobs/%s/cancel" % second["id"])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["status"], "cancelled")

        status, _, body = self._post("/api/jobs/%s/cancel" % second["id"])
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "job_already_terminal")

        self.gate.set()
        self._wait_terminal(first["id"])

        status, _, body = self._post("/api/jobs/%s/retry" % second["id"])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["status"], "queued")
        final = self._wait_terminal(second["id"])
        self.assertEqual(final["status"], "succeeded")

        status, _, body = self._post("/api/jobs/%s/retry" % first["id"])
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "job_not_retryable")

    def test_list_query_filters_and_bad_parameters(self) -> None:
        status, _, body = self._get("/api/jobs?status=succeeded&limit=1")
        self.assertEqual(status, 200, body)
        self.assertLessEqual(len(body["jobs"]), 1)

        status, _, body = self._get("/api/jobs?status=bogus")
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_status")

        status, _, body = self._get("/api/jobs?limit=lots")
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_limit")

    def test_sse_once_snapshot_on_the_global_stream(self) -> None:
        status, hdrs, raw = self._get_raw("/api/jobs/stream?once=1")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "text/event-stream; charset=utf-8")
        self.assertIn("no-cache", hdrs.get("cache-control", ""))
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        self.assertEqual(hdrs.get("x-accel-buffering"), "no")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn("event: snapshot", raw)
        self.assertIn(job_routes.JOBS_SCHEMA, raw)
        self.assertIn('"scope": "all"', raw)

    def test_sse_streams_progress_then_success_for_one_job(self) -> None:
        job = self._post("/api/jobs", {"kind": "test.progressive"})[2]["job"]
        collected: list = []
        stop = threading.Event()
        self.sse_headers = {}
        self.sse_error = None
        thread = threading.Thread(
            target=self._stream_frames,
            args=("/api/jobs/%s/stream?until_done=1" % job["id"], collected, stop),
            daemon=True,
        )
        thread.start()

        _wait_until(
            lambda: any(name == "snapshot" for name, _ in collected),
            message="the SSE snapshot frame",
        )
        self.progress_gate.set()  # let the handler run now that the reader is attached
        thread.join(12.0)
        self.assertFalse(thread.is_alive(), "the SSE reader did not finish")

        self.assertIsNone(getattr(self, "sse_error", None))
        self.assertEqual(self.sse_headers.get("content-type"), "text/event-stream; charset=utf-8")
        names = [name for name, _ in collected]
        self.assertEqual(names[0], "snapshot")
        self.assertIn("job.progress", names)
        self.assertIn("job.succeeded", names)
        progress = [payload for name, payload in collected if name == "job.progress"]
        self.assertEqual([int(p["progress_pct"]) for p in progress], [40, 90])
        snapshot = collected[0][1]
        self.assertEqual(snapshot["scope"], "job")
        self.assertEqual(snapshot["job"]["id"], job["id"])

    def test_sse_bad_job_id_is_rejected_before_headers(self) -> None:
        status, _, body = self._get("/api/jobs/not-a-valid-id/stream")
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_job_id")

    def test_sse_missing_job_answers_404_before_any_sse_headers(self) -> None:
        status, hdrs, body = self._get("/api/jobs/job_000000000000/stream")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "job_not_found")
        self.assertIn("application/json", hdrs.get("content-type", ""))
        self.assertNotIn("text/event-stream", hdrs.get("content-type", ""))


if __name__ == "__main__":
    unittest.main()