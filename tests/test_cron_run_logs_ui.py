"""wp-e3l.20 verification: per-run Cron diagnostic logs + the Run Log UI.

Two suites cover the whole acceptance surface of wp-e3l.20.

``TestCronRunLogsBackend`` drives an ephemeral hermetic WolfeDen server and pins
the backend contract:

1. A zero-token skip keeps the *full* diagnostic capture (pre-flight command,
   exit code, bounded stdout/stderr/output, elapsed ms, plain-English reason) in
   its sidecar log while ``GET /api/schedules`` stays slim -- no captured blob
   ever leaks into the list payload.
2. A triggered ``run_pup`` records the spawned Pup as ``child_run_id`` and never
   overwrites the cron run's own ``run-...`` id, substitutes ``{check_output}``
   into ``rendered_prompt`` (detail endpoint only), and a ``command`` action
   captures ``action_cmd`` / ``action_returncode`` / stdout / stderr / error.
   A ``paused_draining`` run is recorded without bumping either counter.
3. History is bounded at ``MAX_RUN_HISTORY = 25``: the 26th+ run evicts both the
   slim record and its sidecar file, a pruned run 404s, and deleting the
   schedule removes its whole log directory.
4. Malformed ids are rejected 400 (strict ``_safe_id`` / ``_safe_run_id``,
   including ``..%2F`` traversal attempts) and unknown ids 404.

``TestCronRunLogsPlaywrightDarkAndLight`` runs the same eight-run scenario in
both themes and verifies the reader-facing surfaces: 5 newest rows by default
plus a ``Show all runs (8)`` toggle, human-readable status labels
(``Clean (0 tokens)`` / ``Triggered · OK`` / ``Failed`` / ``Paused (Pulse drain)``)
instead of raw slugs, ``Manual``/``Cron`` tags and duration pills, and the Run
Log modal -- pre-flight capture, copy button, collapsible rendered prompt, and
the ``Open Thread →`` jump that closes the modal and returns to Threads.

Hermeticity: ``tests._isolation.install_test_sandbox()`` runs before any
wolfeden import; every test works inside its own ``tempfile.mkdtemp`` root with
``WOLFEPACK_SCHEDULES_FILE`` / ``WOLFEPACK_SCHEDULE_LOGS_DIR`` and
``_srv._CRON_SCHEDULER`` restored in cleanup. No live home state is touched and
no real shell command is spawned (the pre-flight call is mocked at
``scheduler._run_shell_cmd``).
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import scheduler as _sched  # noqa: E402
import server as _srv  # noqa: E402

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

_JSON_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store"}
_SSE_HEADERS = {"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}

# Blobs that must only ever appear in the per-run sidecar log, never in the
# slim ``GET /api/schedules`` payload.
_BLOB_KEYS = ("check_output", "check_stdout", "check_stderr", "output", "rendered_prompt")

_REASON_CLEAN = "Pre-flight check exited 0 (clean); skipped LLM run so 0 tokens were spent."


class TestCronRunLogsBackend(unittest.TestCase):
    """Ephemeral-server tests for the wp-e3l.20 run-log contract."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="wolfepack-cronlogs-backend-")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self.schedules_path = pathlib.Path(self._tmp) / "schedules.json"
        self.logs_dir = pathlib.Path(self._tmp) / "schedule-logs"

        env_backup = {}
        for key, value in (
            ("WOLFEPACK_SCHEDULES_FILE", str(self.schedules_path)),
            ("WOLFEPACK_SCHEDULE_LOGS_DIR", str(self.logs_dir)),
        ):
            env_backup[key] = os.environ.get(key)
            os.environ[key] = value

        def _restore_env():
            for key, old in env_backup.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

        self.addCleanup(_restore_env)
        self.addCleanup(setattr, _srv, "_CRON_SCHEDULER", getattr(_srv, "_CRON_SCHEDULER", None))
        self.addCleanup(setattr, _srv, "DEMO_MODE", getattr(_srv, "DEMO_MODE", False))
        _srv.DEMO_MODE = False
        _srv._CRON_SCHEDULER = None
        self.base_url = self._start_server()

    # -- harness ---------------------------------------------------------------

    def _start_server(self):
        httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        port = httpd.server_address[1]
        t = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()

        def _stop():
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

        self.addCleanup(_stop)
        return f"http://127.0.0.1:{port}"

    @staticmethod
    def _req(base, method, path, body=None, timeout=10.0):
        url = base + path
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = None
        return status, parsed

    def _install_scheduler(self, action_runner=None, is_draining=None):
        """Inject a CronScheduler the server getter will keep (path matches env)."""
        store = pathlib.Path(os.environ["WOLFEPACK_SCHEDULES_FILE"])
        logs_dir = pathlib.Path(os.environ["WOLFEPACK_SCHEDULE_LOGS_DIR"])
        sched = _sched.CronScheduler(
            store,
            action_runner=action_runner or (lambda s, out: {"ok": True, "summary": "default"}),
            on_event=_srv._on_schedule_event,
            is_draining=is_draining if is_draining is not None else (lambda: False),
            logs_dir=logs_dir,
        )
        _srv._CRON_SCHEDULER = sched
        return sched

    def _make_schedule(self, sched, name, **extra):
        payload = {
            "name": name,
            "cron": "*/10 * * * *",
            "prompt": "Investigate alert:\n{check_output}",
            "action_type": "run_pup",
        }
        payload.update(extra)
        return sched.create_schedule(payload)

    def _list_schedule(self, sid):
        """The slim row for ``sid`` from ``GET /api/schedules`` (raw + parsed)."""
        status, listing = self._req(self.base_url, "GET", "/api/schedules")
        self.assertEqual(status, 200)
        rows = {s.get("id"): s for s in (listing or {}).get("schedules", []) if isinstance(s, dict)}
        self.assertIn(sid, rows, f"schedule {sid} missing from the listing")
        return rows[sid], json.dumps(listing)

    def _run_dir(self, sid):
        return self.logs_dir / sid

    # -- 1. Zero-token skip keeps the full diagnostic capture -------------------

    def test_skipped_zero_token_keeps_full_diagnostics_and_stays_slim_in_list(self):
        sched = self._install_scheduler()
        sid = self._make_schedule(
            sched,
            "Zero Token Watcher",
            check_cmd="python check_alerts.py",
            trigger_on="nonzero",
            action_type="run_pup",
        )["id"]

        fake_check = {
            "ok": True,
            "returncode": 0,
            "stdout": "all 12 checks green\n",
            "stderr": "warn: cache cold",
            "output": "all 12 checks green\nwarn: cache cold",
            "elapsed_ms": 42,
            "timed_out": False,
        }
        with mock.patch.object(_sched, "_run_shell_cmd", return_value=dict(fake_check)) as fake_shell:
            res = sched.execute_schedule(sid, manual=True)
        self.assertTrue(fake_shell.called, "the zero-token pre-flight command must run")
        self.assertIs(res.get("ok"), True, res)

        run_rec = res.get("run") or {}
        run_id = str(run_rec.get("run_id") or "")
        self.assertTrue(run_id.startswith("run-"), f"unexpected run id {run_id!r}")
        self.assertEqual(run_rec.get("status"), "skipped_zero_token")

        # (a) The slim listing keeps only the summary + a pointer to the log.
        slim_schedule, listing_json = self._list_schedule(sid)
        slim_runs = slim_schedule.get("runs") or []
        self.assertEqual(len(slim_runs), 1, slim_runs)
        slim = slim_runs[0]
        self.assertEqual(slim.get("status"), "skipped_zero_token")
        self.assertIs(slim.get("has_log"), True, slim)
        self.assertIs(slim.get("manual"), True, slim)
        self.assertTrue(str(slim.get("reason") or ""), "a skip must carry a plain-English reason")
        self.assertIn("0 tokens", str(slim.get("reason")))
        for key in _BLOB_KEYS:
            self.assertNotIn(key, slim, f"{key} must not leak into the slim list payload")
        # The captured text itself must not appear anywhere in the list response.
        self.assertNotIn("all 12 checks green", listing_json)
        self.assertNotIn("warn: cache cold", listing_json)

        # (b) The run-history endpoint reports the bounded history.
        status, history = self._req(self.base_url, "GET", f"/api/schedules/{sid}/runs")
        self.assertEqual(status, 200)
        self.assertIs(history.get("ok"), True)
        self.assertEqual(history.get("total"), 1)
        self.assertEqual(history.get("max_history"), _sched.MAX_RUN_HISTORY)
        self.assertEqual(_sched.MAX_RUN_HISTORY, 25)
        self.assertEqual(len(history.get("runs") or []), 1)
        self.assertEqual((history.get("runs") or [{}])[0].get("run_id"), run_id)

        # (c) The detail endpoint serves the complete diagnostic record.
        status, detail = self._req(self.base_url, "GET", f"/api/schedules/{sid}/runs/{run_id}")
        self.assertEqual(status, 200)
        self.assertIs(detail.get("ok"), True)
        self.assertEqual(detail.get("run_id"), run_id)
        run = detail.get("run") or {}
        self.assertEqual(run.get("check_cmd"), "python check_alerts.py")
        self.assertEqual(run.get("trigger_on"), "nonzero")
        self.assertEqual(run.get("check_returncode"), 0)
        self.assertEqual(run.get("check_stdout"), "all 12 checks green\n")
        self.assertEqual(run.get("check_stderr"), "warn: cache cold")
        self.assertEqual(run.get("check_output"), "all 12 checks green\nwarn: cache cold")
        self.assertEqual(run.get("action_type"), "run_pup")
        # elapsed_ms is the run's own measured wall time (not the mocked
        # pre-flight's), so assert its shape rather than a fixed number.
        self.assertIsInstance(run.get("elapsed_ms"), int)
        self.assertGreaterEqual(run.get("elapsed_ms"), 0)
        self.assertIs(run.get("manual"), True)
        self.assertIn("0 tokens", str(run.get("reason") or ""))
        self.assertIn("Pre-flight check", str(run.get("reason") or ""))
        self.assertTrue(str(run.get("started_at") or "").endswith("Z"), run.get("started_at"))
        self.assertTrue(str(run.get("finished_at") or "").endswith("Z"), run.get("finished_at"))

    # -- 2. Triggered run_pup, command ok/error, paused_draining ----------------

    def test_triggered_run_pup_command_and_paused_draining_are_captured(self):
        # is_draining is True throughout: manual runs skip the drain check, so the
        # first two parts behave normally while part (c) exercises the pause path.
        def pup_runner(sched_rec, check_output):
            return {
                "ok": True,
                "run_id": "20261221-pup-abc",
                "session_id": "harness:20261221-pup-abc",
                "summary": "Launched Pup (deepseek)",
            }

        sched = self._install_scheduler(action_runner=pup_runner, is_draining=lambda: True)

        # (a) Triggered run_pup: the cron run id survives, the Pup lands in child_run_id.
        pup_sid = self._make_schedule(
            sched,
            "Triggered Watcher",
            check_cmd="python check_alerts.py",
            trigger_on="nonzero",
            action_type="run_pup",
        )["id"]
        check_fail = {
            "ok": False,
            "returncode": 1,
            "stdout": "FAIL: api latency 950ms\n",
            "stderr": "",
            "output": "FAIL: api latency 950ms",
            "elapsed_ms": 33,
            "timed_out": False,
        }
        with mock.patch.object(_sched, "_run_shell_cmd", return_value=dict(check_fail)):
            res = sched.execute_schedule(pup_sid, manual=True)
        run_rec = res.get("run") or {}
        pup_run_id = str(run_rec.get("run_id") or "")
        self.assertEqual(run_rec.get("status"), "ok", res)
        self.assertTrue(
            pup_run_id.startswith("run-"),
            f"the cron run id must not be overwritten by the Pup's own id: {pup_run_id!r}",
        )
        self.assertNotEqual(pup_run_id, "20261221-pup-abc")
        self.assertEqual(run_rec.get("child_run_id"), "20261221-pup-abc")
        self.assertEqual(run_rec.get("session_id"), "harness:20261221-pup-abc")

        slim_schedule, listing_json = self._list_schedule(pup_sid)
        slim = (slim_schedule.get("runs") or [{}])[0]
        self.assertEqual(slim.get("run_id"), pup_run_id)
        self.assertEqual(slim.get("child_run_id"), "20261221-pup-abc")
        self.assertNotIn("rendered_prompt", slim)
        self.assertNotIn("FAIL: api latency 950ms", listing_json)

        status, detail = self._req(self.base_url, "GET", f"/api/schedules/{pup_sid}/runs/{pup_run_id}")
        self.assertEqual(status, 200)
        run = detail.get("run") or {}
        self.assertEqual(run.get("run_id"), pup_run_id)
        self.assertEqual(run.get("child_run_id"), "20261221-pup-abc")
        self.assertEqual(run.get("session_id"), "harness:20261221-pup-abc")
        self.assertEqual(run.get("check_returncode"), 1)
        self.assertIn("FAIL: api latency 950ms", str(run.get("rendered_prompt") or ""))

        # (b) command action: ok then error, both fully captured in the sidecar.
        cmd_sid = self._make_schedule(
            sched,
            "Command Watcher",
            check_cmd="python check_alerts.py",
            trigger_on="nonzero",
            action_type="command",
            action_cmd="python build.py",
            prompt="",
        )["id"]
        cmd_check = {
            "ok": False,
            "returncode": 1,
            "stdout": "FAIL: api latency 950ms\n",
            "stderr": "",
            "output": "FAIL: api latency 950ms",
            "elapsed_ms": 12,
            "timed_out": False,
        }
        cmd_ok = {
            "ok": True,
            "returncode": 0,
            "stdout": "build ok\n",
            "stderr": "",
            "output": "build ok",
            "elapsed_ms": 8,
            "timed_out": False,
        }
        with mock.patch.object(
            _sched, "_run_shell_cmd", side_effect=[dict(cmd_check), dict(cmd_ok)]
        ):
            res = sched.execute_schedule(cmd_sid, manual=True)
        ok_rec = res.get("run") or {}
        ok_run_id = str(ok_rec.get("run_id") or "")
        self.assertEqual(ok_rec.get("status"), "ok", res)

        status, detail = self._req(self.base_url, "GET", f"/api/schedules/{cmd_sid}/runs/{ok_run_id}")
        self.assertEqual(status, 200)
        run = detail.get("run") or {}
        self.assertEqual(run.get("action_cmd"), "python build.py")
        self.assertEqual(run.get("action_returncode"), 0)
        self.assertEqual(run.get("output"), "build ok")
        self.assertEqual(run.get("action_stdout"), "build ok\n")

        cmd_err = {
            "ok": False,
            "returncode": 2,
            "stdout": "boom stdout\n",
            "stderr": "boom stderr\n",
            "output": "boom stdout\nboom stderr",
            "elapsed_ms": 14,
            "timed_out": False,
        }
        with mock.patch.object(
            _sched, "_run_shell_cmd", side_effect=[dict(cmd_check), dict(cmd_err)]
        ):
            res = sched.execute_schedule(cmd_sid, manual=True)
        err_rec = res.get("run") or {}
        err_run_id = str(err_rec.get("run_id") or "")
        self.assertEqual(err_rec.get("status"), "error", res)

        status, detail = self._req(self.base_url, "GET", f"/api/schedules/{cmd_sid}/runs/{err_run_id}")
        self.assertEqual(status, 200)
        run = detail.get("run") or {}
        self.assertEqual(run.get("action_cmd"), "python build.py")
        self.assertEqual(run.get("action_returncode"), 2)
        self.assertEqual(run.get("output"), "boom stdout\nboom stderr")
        self.assertEqual(run.get("action_stdout"), "boom stdout\n")
        self.assertEqual(run.get("action_stderr"), "boom stderr\n")

        # Neither the ok nor the error run leaks its *blobs* into the list. The
        # bounded 300-char summary is intentionally part of the slim record, so
        # assert on the blob keys only -- not on the summary's text.
        slim_schedule, _listing_json = self._list_schedule(cmd_sid)
        for slim in slim_schedule.get("runs") or []:
            for key in _BLOB_KEYS:
                self.assertNotIn(key, slim, f"{key} must not leak into the slim list payload")
            self.assertLessEqual(len(str(slim.get("summary") or "")), 300)
        cmd_slim = {r.get("run_id"): r for r in slim_schedule.get("runs") or []}
        self.assertEqual(cmd_slim[ok_run_id].get("returncode"), 0)
        self.assertEqual(cmd_slim[err_run_id].get("returncode"), 2)

        # (c) paused_draining: recorded, retrievable, and it bumps neither counter.
        pause_sid = self._make_schedule(
            sched,
            "Draining Watcher",
            check_cmd="python check_alerts.py",
            trigger_on="nonzero",
            action_type="run_pup",
        )["id"]
        res = sched.execute_schedule(pause_sid, manual=False)
        pause_rec = res.get("run") or {}
        pause_run_id = str(pause_rec.get("run_id") or "")
        self.assertEqual(res.get("status"), "paused_draining", res)
        self.assertEqual(pause_rec.get("status"), "paused_draining")
        self.assertEqual(
            pause_rec.get("reason"),
            "Paused because WolfeDen is draining for a Pulse restart.",
        )
        self.assertIs(pause_rec.get("has_log"), True)

        paused_schedule, _json = self._list_schedule(pause_sid)
        self.assertEqual(paused_schedule.get("zero_token_skips"), 0)
        self.assertEqual(paused_schedule.get("triggered_runs"), 0)

        status, detail = self._req(
            self.base_url, "GET", f"/api/schedules/{pause_sid}/runs/{pause_run_id}"
        )
        self.assertEqual(status, 200)
        self.assertIs(detail.get("ok"), True)
        run = detail.get("run") or {}
        self.assertEqual(run.get("status"), "paused_draining")
        self.assertIn("draining", str(run.get("reason") or ""))

    # -- 3. Bounded pruning at 25 + DELETE cleanup ------------------------------

    def test_history_is_pruned_at_25_and_delete_removes_the_log_dir(self):
        sched = self._install_scheduler()
        sid = self._make_schedule(
            sched,
            "Pruning Watcher",
            check_cmd="python check_alerts.py",
            trigger_on="nonzero",
            action_type="run_pup",
        )["id"]

        fast_check = {
            "ok": True,
            "returncode": 0,
            "stdout": "clean\n",
            "stderr": "",
            "output": "clean",
            "elapsed_ms": 1,
            "timed_out": False,
        }
        run_ids = []
        with mock.patch.object(_sched, "_run_shell_cmd", return_value=dict(fast_check)):
            for _ in range(28):
                res = sched.execute_schedule(sid, manual=True)
                run_ids.append(str((res.get("run") or {}).get("run_id") or ""))
        self.assertEqual(len(run_ids), 28)
        self.assertEqual(len(set(run_ids)), 28, "every run must get a distinct run id")

        status, history = self._req(self.base_url, "GET", f"/api/schedules/{sid}/runs")
        self.assertEqual(status, 200)
        self.assertEqual(history.get("total"), 25)
        self.assertEqual(len(history.get("runs") or []), 25)
        self.assertEqual(history.get("max_history"), 25)

        kept = [str(r.get("run_id")) for r in history.get("runs") or []]
        self.assertEqual(kept, list(reversed(run_ids[3:])), "the 25 newest runs survive, newest first")

        # The sidecar directory holds exactly one file per retained run.
        run_dir = self._run_dir(sid)
        self.assertTrue(run_dir.is_dir(), f"sidecar log dir missing: {run_dir}")
        files = sorted(p.stem for p in run_dir.glob("*.json"))
        self.assertEqual(len(files), 25, f"expected 25 sidecar logs, found {files}")
        self.assertEqual(set(files), set(kept))

        # A pruned run is gone from both the list and its detail endpoint.
        pruned_run_id = run_ids[0]
        self.assertNotIn(pruned_run_id, kept)
        status, _body = self._req(self.base_url, "GET", f"/api/schedules/{sid}/runs/{pruned_run_id}")
        self.assertEqual(status, 404)

        # Deleting the schedule takes its log directory with it.
        status, deleted = self._req(self.base_url, "DELETE", f"/api/schedules/{sid}")
        self.assertEqual(status, 200)
        self.assertIs(deleted.get("ok"), True)
        self.assertFalse(run_dir.exists(), f"sidecar log dir survived the delete: {run_dir}")

    # -- 4. Error handling & strict id traversal rejection ----------------------

    def test_error_handling_and_strict_traversal_rejection(self):
        sched = self._install_scheduler()
        sid = self._make_schedule(
            sched,
            "Traversal Probe",
            check_cmd="python check_alerts.py",
            trigger_on="nonzero",
            action_type="run_pup",
        )["id"]
        fake_check = {
            "ok": True,
            "returncode": 0,
            "stdout": "clean\n",
            "stderr": "",
            "output": "clean",
            "elapsed_ms": 1,
            "timed_out": False,
        }
        with mock.patch.object(_sched, "_run_shell_cmd", return_value=dict(fake_check)):
            res = sched.execute_schedule(sid, manual=True)
        run_id = str((res.get("run") or {}).get("run_id") or "")

        cases = (
            ("/api/schedules/nonexistent-sched/runs", 404),
            (f"/api/schedules/{sid}/runs/nonexistent-run", 404),
            ("/api/schedules/..%2Fetc/runs", 400),
            (f"/api/schedules/{sid}/runs/..%2Fsecret", 400),
            ("/api/schedules/bad.id/runs", 400),
            (f"/api/schedules/{sid}/runs/bad.run", 400),
        )
        for path, expected in cases:
            status, body = self._req(self.base_url, "GET", path)
            self.assertEqual(
                status, expected, f"GET {path} -> {status} (expected {expected}); body={body}"
            )
            self.assertIsInstance(body, dict, f"GET {path} must answer JSON")
            self.assertTrue(body.get("error"), f"GET {path} must explain the failure: {body}")

        # The valid pair still works, so the rejections above are about the ids.
        status, _detail = self._req(self.base_url, "GET", f"/api/schedules/{sid}/runs/{run_id}")
        self.assertEqual(status, 200)


# ---------------------------------------------------------------------------
# Playwright fixtures: one schedule card with 8 runs covering all 4 statuses.
# ---------------------------------------------------------------------------

_SCHEDULE_ID = "sched-cron-1"
_SCHEDULE_NAME = "Nightly Alert Watcher"
_PUP_SESSION_ID = "harness:cron-pup-99"


def _slim(run_id, status, *, manual=False, elapsed_ms=0, summary="", reason="", **extra):
    rec = {
        "run_id": run_id,
        "started_at": "2026-12-21T10:00:00Z",
        "finished_at": "2026-12-21T10:00:02Z",
        "manual": manual,
        "status": status,
        "summary": summary,
        "reason": reason,
        "elapsed_ms": elapsed_ms,
        "has_log": True,
    }
    rec.update(extra)
    return rec


_RUNS = [
    # run-01..run-05 are the newest five, so all four statuses are visible at rest.
    _slim(
        "run-01",
        "skipped_zero_token",
        elapsed_ms=42,
        summary="Pre-flight check passed (0 LLM tokens used).",
        reason=_REASON_CLEAN,
        check_returncode=0,
    ),
    _slim(
        "run-02",
        "ok",
        manual=True,
        elapsed_ms=1450,
        summary="Launched Pup (deepseek)",
        reason="Pre-flight check exited 1; triggered action completed successfully.",
        check_returncode=1,
        session_id=_PUP_SESSION_ID,
        child_run_id="cron-pup-99",
    ),
    _slim(
        "run-03",
        "error",
        elapsed_ms=310,
        summary="Command exited 2",
        reason="Schedule run failed: Command exited 2",
        check_returncode=1,
        error="Command exited 2",
    ),
    _slim(
        "run-04",
        "paused_draining",
        elapsed_ms=0,
        summary="Paused while WolfeDen drains for a restart.",
        reason="Paused because WolfeDen is draining for a Pulse restart.",
    ),
    _slim(
        "run-05",
        "skipped_zero_token",
        elapsed_ms=5,
        summary="Pre-flight check passed (0 LLM tokens used).",
        reason=_REASON_CLEAN,
        check_returncode=0,
    ),
    _slim(
        "run-06",
        "skipped_zero_token",
        elapsed_ms=7,
        summary="Pre-flight check passed (0 LLM tokens used).",
        reason=_REASON_CLEAN,
        check_returncode=0,
    ),
    _slim(
        "run-07",
        "skipped_zero_token",
        elapsed_ms=9,
        summary="Pre-flight check passed (0 LLM tokens used).",
        reason=_REASON_CLEAN,
        check_returncode=0,
    ),
    _slim(
        "run-08",
        "skipped_zero_token",
        elapsed_ms=11,
        summary="Pre-flight check passed (0 LLM tokens used).",
        reason=_REASON_CLEAN,
        check_returncode=0,
    ),
]

_SCHEDULE = {
    "id": _SCHEDULE_ID,
    "name": _SCHEDULE_NAME,
    "cron": "*/10 * * * *",
    "enabled": True,
    "builtin": False,
    "running": False,
    "action_type": "run_pup",
    "model": "deepseek",
    "prompt": "Investigate alert:\n{check_output}",
    "check_cmd": "python check_alerts.py",
    "trigger_on": "nonzero",
    "has_zero_token_check": True,
    "next_run_at": None,
    "zero_token_skips": 6,
    "triggered_runs": 1,
    "runs": _RUNS,
}

# Full diagnostic records, exactly as the sidecar log + detail endpoint serve them.
_RUN_DETAILS = {
    "run-01": {
        "run_id": "run-01",
        "schedule_id": _SCHEDULE_ID,
        "schedule_name": _SCHEDULE_NAME,
        "started_at": "2026-12-21T10:00:00Z",
        "finished_at": "2026-12-21T10:00:02Z",
        "manual": False,
        "status": "skipped_zero_token",
        "summary": "Pre-flight check passed (0 LLM tokens used).",
        "reason": _REASON_CLEAN,
        "check_cmd": "python check_alerts.py",
        "trigger_on": "nonzero",
        "check_returncode": 0,
        "check_stdout": "All 12 health checks passed",
        "check_stderr": "",
        "check_output": "All 12 health checks passed",
        "check_timed_out": False,
        "action_type": "run_pup",
        "action_cmd": "",
        "action_returncode": None,
        "output": "",
        "action_stdout": "",
        "action_stderr": "",
        "error": "",
        "rendered_prompt": "",
        "session_id": None,
        "child_run_id": None,
        "elapsed_ms": 42,
        "has_log": True,
    },
    "run-02": {
        "run_id": "run-02",
        "schedule_id": _SCHEDULE_ID,
        "schedule_name": _SCHEDULE_NAME,
        "started_at": "2026-12-21T10:00:00Z",
        "finished_at": "2026-12-21T10:00:02Z",
        "manual": True,
        "status": "ok",
        "summary": "Launched Pup (deepseek)",
        "reason": "Pre-flight check exited 1; triggered action completed successfully.",
        "check_cmd": "python check_alerts.py",
        "trigger_on": "nonzero",
        "check_returncode": 1,
        "check_stdout": "",
        "check_stderr": "",
        "check_output": "FAIL: api latency 950ms",
        "check_timed_out": False,
        "action_type": "run_pup",
        "action_cmd": "",
        "action_returncode": None,
        "output": "",
        "action_stdout": "",
        "action_stderr": "",
        "error": "",
        "rendered_prompt": "Investigate alert:\nFAIL: api latency 950ms",
        "session_id": _PUP_SESSION_ID,
        "child_run_id": "cron-pup-99",
        "elapsed_ms": 1450,
        "has_log": True,
    },
    "run-03": {
        "run_id": "run-03",
        "schedule_id": _SCHEDULE_ID,
        "schedule_name": _SCHEDULE_NAME,
        "started_at": "2026-12-21T10:00:00Z",
        "finished_at": "2026-12-21T10:00:02Z",
        "manual": False,
        "status": "error",
        "summary": "Command exited 2",
        "reason": "Schedule run failed: Command exited 2",
        "check_cmd": "python check_alerts.py",
        "trigger_on": "nonzero",
        "check_returncode": 1,
        "check_stdout": "",
        "check_stderr": "",
        "check_output": "FAIL: api latency 950ms",
        "check_timed_out": False,
        "action_type": "run_pup",
        "action_cmd": "",
        "action_returncode": None,
        "output": "",
        "action_stdout": "",
        "action_stderr": "",
        "error": "Command exited 2",
        "rendered_prompt": "",
        "session_id": None,
        "child_run_id": None,
        "elapsed_ms": 310,
        "has_log": True,
    },
    "run-04": {
        "run_id": "run-04",
        "schedule_id": _SCHEDULE_ID,
        "schedule_name": _SCHEDULE_NAME,
        "started_at": "2026-12-21T10:00:00Z",
        "finished_at": "2026-12-21T10:00:02Z",
        "manual": False,
        "status": "paused_draining",
        "summary": "Paused while WolfeDen drains for a restart.",
        "reason": "Paused because WolfeDen is draining for a Pulse restart.",
        "check_cmd": "python check_alerts.py",
        "trigger_on": "nonzero",
        "check_returncode": None,
        "check_stdout": "",
        "check_stderr": "",
        "check_output": "",
        "check_timed_out": False,
        "action_type": "run_pup",
        "action_cmd": "",
        "action_returncode": None,
        "output": "",
        "action_stdout": "",
        "action_stderr": "",
        "error": "",
        "rendered_prompt": "",
        "session_id": None,
        "child_run_id": None,
        "elapsed_ms": 0,
        "has_log": True,
    },
}


def _default_detail(run_id):
    """Detail for the filler runs, built from their slim record."""
    rec = next((r for r in _RUNS if r["run_id"] == run_id), None) or {}
    return {
        "run_id": run_id,
        "schedule_id": _SCHEDULE_ID,
        "schedule_name": _SCHEDULE_NAME,
        "started_at": rec.get("started_at"),
        "finished_at": rec.get("finished_at"),
        "manual": bool(rec.get("manual")),
        "status": rec.get("status") or "ok",
        "summary": rec.get("summary") or "",
        "reason": rec.get("reason") or "",
        "check_cmd": "python check_alerts.py",
        "trigger_on": "nonzero",
        "check_returncode": rec.get("check_returncode", 0),
        "check_stdout": "All 12 health checks passed",
        "check_stderr": "",
        "check_output": "All 12 health checks passed",
        "check_timed_out": False,
        "action_type": "run_pup",
        "action_cmd": "",
        "action_returncode": None,
        "output": "",
        "action_stdout": "",
        "action_stderr": "",
        "error": str(rec.get("error") or ""),
        "rendered_prompt": "",
        "session_id": rec.get("session_id"),
        "child_run_id": rec.get("child_run_id"),
        "elapsed_ms": rec.get("elapsed_ms"),
        "has_log": True,
    }


def _detail_for(run_id):
    return _RUN_DETAILS.get(run_id) or _default_detail(run_id)


# The Pup session the "Open Thread →" jump lands on, in the shape both the
# sidebar list and the single-session poll can consume.
_PUP_SESSION = {
    "id": _PUP_SESSION_ID,
    "title": "Cron Pup 99",
    "agent_title": "Cron Pup 99",
    "role": "pup",
    "status": "done",
    "source": "harness",
    "model": "deepseek",
    "cwd": "",
    "started_at": "2026-12-21T10:00:00Z",
    "updated_at": "2026-12-21T10:05:00Z",
    "ended_at": "2026-12-21T10:05:00Z",
    "items": 0,
    "unread": 0,
}

_JANITOR_STATUS = {
    "enabled": False,
    "running": False,
    "active_run_id": None,
    "config": {
        "cron": "15 */6 * * *",
        "dry_run_default": True,
        "min_idle_hours": 24,
        "min_closed_bead_days": 7,
        "max_items_per_tick": 25,
        "prune_merged_worktrees": False,
    },
    "schedule": None,
    "next_run_at": "paused",
    "last_run": None,
    "recent_audit": [],
}


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestCronRunLogsPlaywrightDarkAndLight(_HermeticE2EServerMixin, unittest.TestCase):
    """Dark + light Chromium verification of the wp-e3l.20 Run Log UI."""

    def test_dark_theme_cron_run_logs_ui(self):
        self._run_theme_suite("dark")

    def test_light_theme_cron_run_logs_ui(self):
        self._run_theme_suite("light")

    def _run_theme_suite(self, theme):
        page_errors = []
        console_errors = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            try:
                if theme == "light":
                    context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                page = context.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))

                def _on_console(msg):
                    if msg.type == "error" and "Failed to load resource" not in msg.text:
                        console_errors.append(msg.text)

                page.on("console", _on_console)

                # -- routes -------------------------------------------------
                def _route_schedules(route):
                    if route.request.method != "GET":
                        route.fulfill(
                            status=405,
                            headers=_JSON_HEADERS,
                            body=json.dumps({"error": "method not allowed"}),
                        )
                        return
                    route.fulfill(
                        status=200,
                        headers=_JSON_HEADERS,
                        body=json.dumps(
                            {"schedules": [dict(_SCHEDULE)], "presets": []}
                        ),
                    )

                def _route_run_detail(route):
                    run_id = urllib.parse.unquote(
                        route.request.url.split("?")[0].rsplit("/", 1)[-1]
                    )
                    detail = _RUN_DETAILS.get(run_id)
                    if detail is None:
                        if not any(r["run_id"] == run_id for r in _RUNS):
                            route.fulfill(
                                status=404,
                                headers=_JSON_HEADERS,
                                body=json.dumps({"error": f"run {run_id} not found"}),
                            )
                            return
                        detail = _default_detail(run_id)
                    route.fulfill(
                        status=200,
                        headers=_JSON_HEADERS,
                        body=json.dumps(
                            {
                                "ok": True,
                                "schedule_id": _SCHEDULE_ID,
                                "run_id": run_id,
                                "run": detail,
                            }
                        ),
                    )

                def _route_sessions(route):
                    # The per-thread SSE stream must stay a stream, everything else
                    # is JSON -- one handler keeps route precedence unambiguous.
                    if route.request.url.split("?")[0].endswith("/stream"):
                        route.fulfill(status=200, headers=_SSE_HEADERS, body=": connected\n\n")
                        return
                    route.fulfill(
                        status=200,
                        headers=_JSON_HEADERS,
                        body=json.dumps(
                            {
                                "ok": True,
                                "sessions": [dict(_PUP_SESSION)],
                                "items": [],
                                "meta": dict(_PUP_SESSION),
                                "total": 0,
                            }
                        ),
                    )

                def _route_janitor_status(route):
                    route.fulfill(
                        status=200, headers=_JSON_HEADERS, body=json.dumps(_JANITOR_STATUS)
                    )

                def _route_events(route):
                    route.fulfill(status=200, headers=_SSE_HEADERS, body=": connected\n\n")

                page.route("**/api/events", _route_events)
                page.route("**/api/schedules", _route_schedules)
                page.route("**/api/schedules/*/runs/*", _route_run_detail)
                page.route("**/api/sessions*", _route_sessions)
                page.route("**/api/janitor/status*", _route_janitor_status)

                page.goto(self.base_url, wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => Boolean(window._fetchSchedules)"
                    " && Boolean(document.getElementById('schedulesView'))",
                    timeout=20000,
                )

                # wp-06a.22: Power User expands the Agent Ops nav group, and the
                # "Scheduled tasks" disclosure must be open before the run rows
                # inside #schedulesList become visible.
                page.evaluate(
                    """() => {
                        if (!window.WolfeDenUiMode) return;
                        window.WolfeDenUiMode.setUiMode('power');
                        window.WolfeDenUiMode.setSchedTasksOpen(true);
                    }"""
                )

                # -- 1. Navigate to the Cron view ---------------------------
                page.click('#navTabs [data-view="command"]')
                page.click('#commandSidebar [data-view="schedules"]')
                page.wait_for_selector("#schedulesView.open", state="visible", timeout=10000)
                page.wait_for_selector("button.sched-run-row", state="visible", timeout=10000)

                card = f'[data-sched-id="{_SCHEDULE_ID}"].hermes-card'

                # -- 2. Five newest rows + the expand toggle ----------------
                self.assertEqual(
                    len(page.query_selector_all("button.sched-run-row")),
                    5,
                    f"{theme}: only the newest 5 runs may render by default",
                )
                self.assertEqual(
                    page.eval_on_selector(
                        ".sched-show-all-btn", "el => el.textContent.trim()"
                    ),
                    "Show all runs (8)",
                )

                # -- 3. Human-readable badges, tags and duration pills ------
                badges = page.eval_on_selector_all(
                    "button.sched-run-row .hermes-pill",
                    """els => els.map(e => ({
                        text: e.textContent.trim(),
                        raw: e.getAttribute('data-raw-status') || '',
                        title: e.getAttribute('title') || '',
                    }))""",
                )
                texts = [b["text"] for b in badges]
                self.assertIn("Clean (0 tokens)", texts)
                self.assertIn("Triggered · OK", texts)
                self.assertIn("Failed", texts)
                self.assertIn("Paused (Pulse drain)", texts)
                self.assertNotIn(
                    "skipped_zero_token", texts, f"{theme}: raw slugs must never be the badge text"
                )

                clean_pill = next(b for b in badges if b["raw"] == "skipped_zero_token")
                self.assertEqual(clean_pill["text"], "Clean (0 tokens)")
                self.assertIn("0 tokens", clean_pill["title"])

                tags = page.eval_on_selector_all(
                    "button.sched-run-row .sched-run-tag", "els => els.map(e => e.textContent.trim())"
                )
                self.assertIn("Manual", tags)
                self.assertIn("Cron", tags)

                durations = page.eval_on_selector_all(
                    "button.sched-run-row .sched-run-dur", "els => els.map(e => e.textContent.trim())"
                )
                self.assertIn("42ms", durations)
                # 1450 ms renders as "1.4s" (JS toFixed(1) on 1.45 rounds down in
                # IEEE-754); accept the neighbouring value so this stays a
                # formatting assertion rather than a float-rounding one.
                self.assertTrue(
                    any(d.startswith("1.") and d.endswith("s") for d in durations),
                    f"{theme}: expected a seconds-precision duration pill, got {durations}",
                )
                self.assertIn("310ms", durations)

                # -- 4. Show all (8) -> 8 rows, then collapse back to 5 -----
                page.click(".sched-show-all-btn")
                page.wait_for_function(
                    "() => document.querySelectorAll('button.sched-run-row').length === 8",
                    timeout=5000,
                )
                page.wait_for_function(
                    "() => { const b = document.querySelector('.sched-show-all-btn');"
                    " return Boolean(b) && b.textContent.trim() === 'Show fewer runs'; }",
                    timeout=5000,
                )
                page.click(".sched-show-all-btn")
                page.wait_for_function(
                    "() => document.querySelectorAll('button.sched-run-row').length === 5",
                    timeout=5000,
                )

                # -- 5. run-01 (skipped_zero_token): full pre-flight capture -
                page.click('button.sched-run-row[data-run-id="run-01"]')
                page.wait_for_selector("#schedRunLogModal.open", state="visible", timeout=5000)
                page.wait_for_function(
                    "() => { const b = document.getElementById('schedRunLogBody');"
                    " return Boolean(b) && b.textContent.indexOf('Clean (0 tokens)') >= 0; }",
                    timeout=5000,
                )
                body_text = page.eval_on_selector(
                    "#schedRunLogBody", "el => el.textContent"
                )
                self.assertIn("Clean (0 tokens)", body_text)
                self.assertIn("0 tokens were spent", body_text)
                self.assertIn("python check_alerts.py", body_text)
                self.assertIn("Exit 0", body_text)
                self.assertIn("All 12 health checks passed", body_text)
                self.assertEqual(
                    page.eval_on_selector(
                        "#schedRunLogBody .sched-log-raw-code", "el => el.textContent.trim()"
                    ),
                    "skipped_zero_token",
                )

                # The Copy button is present and clicking it raises nothing.
                self.assertIsNotNone(
                    page.query_selector("#schedRunLogBody .sched-log-copy-btn"),
                    f"{theme}: the run log needs a Copy button",
                )
                page.click("#schedRunLogBody .sched-log-copy-btn")
                page.wait_for_timeout(150)
                self.assertIsNone(
                    page.query_selector("#schedRunLogBody .error-banner"),
                    f"{theme}: Copy must not surface an error banner",
                )

                # No thread to jump to on a zero-token skip.
                self.assertEqual(
                    page.eval_on_selector(
                        "#schedRunLogOpenThreadBtn", "el => getComputedStyle(el).display"
                    ),
                    "none",
                    f"{theme}: Open Thread must stay hidden without a session_id",
                )

                # Escape closes the modal (click the title first so focus is in-document).
                page.click("#schedRunLogTitle")
                page.keyboard.press("Escape")
                page.wait_for_function(
                    "() => !document.getElementById('schedRunLogModal').classList.contains('open')",
                    timeout=5000,
                )

                # -- 6. run-02 (ok): output, rendered prompt, Open Thread ----
                page.click('button.sched-run-row[data-run-id="run-02"]')
                page.wait_for_selector("#schedRunLogModal.open", state="visible", timeout=5000)
                page.wait_for_function(
                    "() => { const b = document.getElementById('schedRunLogBody');"
                    " return Boolean(b) && b.textContent.indexOf('Triggered') >= 0; }",
                    timeout=5000,
                )
                body_text = page.eval_on_selector("#schedRunLogBody", "el => el.textContent")
                self.assertIn("Triggered · OK", body_text)
                self.assertIn("FAIL: api latency 950ms", body_text)
                self.assertIn("Rendered Prompt", body_text)
                self.assertEqual(
                    page.eval_on_selector(
                        "#schedRunLogBody .sched-log-raw-code", "el => el.textContent.trim()"
                    ),
                    "ok",
                )

                details = page.query_selector(".sched-log-details")
                self.assertIsNotNone(details, f"{theme}: the rendered prompt must be collapsible")
                self.assertFalse(details.evaluate("el => el.open"))
                page.click(".sched-log-details > summary")
                page.wait_for_function(
                    "() => { const d = document.querySelector('.sched-log-details');"
                    " return Boolean(d) && d.open === true; }",
                    timeout=5000,
                )
                prompt_text = page.eval_on_selector(
                    ".sched-log-details .sched-log-pre", "el => el.textContent"
                )
                self.assertIn("Investigate alert:", prompt_text)
                self.assertIn("FAIL: api latency 950ms", prompt_text)

                self.assertNotEqual(
                    page.eval_on_selector(
                        "#schedRunLogOpenThreadBtn", "el => getComputedStyle(el).display"
                    ),
                    "none",
                    f"{theme}: Open Thread must show for a run that landed on a thread",
                )
                self.assertEqual(
                    page.eval_on_selector(
                        "#schedRunLogOpenThreadBtn", "el => el.textContent.trim()"
                    ),
                    "Open Thread →",
                )

                # -- 7. Open Thread -> modal closes, back to Threads --------
                page.click("#schedRunLogOpenThreadBtn")
                page.wait_for_function(
                    "() => !document.getElementById('schedRunLogModal').classList.contains('open')",
                    timeout=5000,
                )
                page.wait_for_function(
                    "() => !document.getElementById('schedulesView').classList.contains('open')",
                    timeout=10000,
                )
                page.wait_for_function(
                    "() => { const t = document.querySelector('#navTabs .nav-tab[data-page=\"threads\"]');"
                    " return Boolean(t) && t.classList.contains('active'); }",
                    timeout=10000,
                )

                # -- 8. Zero page errors, zero unexpected console errors ----
                self.assertEqual(page_errors, [], f"page errors in {theme} theme: {page_errors}")
                self.assertEqual(
                    console_errors, [], f"console errors in {theme} theme: {console_errors}"
                )
            finally:
                context.close()
                browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
