"""Hermetic loopback HTTP smoke tests for wp-gwn.2 (onboarding_shift1) and boot-time avatar_jobs wiring."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "wolfeden"))

import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import avatar_jobs as _avatar_jobs  # noqa: E402
import job_runner as _job_runner  # noqa: E402
import onboarding as _onboarding  # noqa: E402
import onboarding_shift1 as _onboarding_shift1  # noqa: E402
import server as _server  # noqa: E402


class TestShift1AndAvatarJobsWiring(unittest.TestCase):
    """Prove wp-gwn.2 routes and boot-time avatar_jobs registration are wired in server.py."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wp-wire-gwn2-avatar-")
        tmp_root = pathlib.Path(cls._tmp.name)

        cls.state_path = tmp_root / "onboarding-state.json"

        def _fake_resolve(state_path=None):
            return pathlib.Path(state_path) if state_path is not None else cls.state_path

        cls._resolve_patcher = mock.patch.object(
            _onboarding, "_resolve_onboarding_path", side_effect=_fake_resolve
        )
        cls._resolve_patcher.start()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        cls._resolve_patcher.stop()
        cls._tmp.cleanup()

    def setUp(self) -> None:
        if self.state_path.exists():
            self.state_path.unlink()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        auth: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers: dict[str, str] = {}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers[_server.HUMAN_SESSION_HEADER] = _server.get_human_session_token()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.read()
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, hdrs, exc.read()

    def test_get_shift1_live_through_server_handler(self) -> None:
        st, hdrs, raw = self._req("GET", "/api/onboarding/shift1")
        self.assertEqual(st, 200, raw)
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data.get("ok"), data)
        self.assertEqual(data.get("schema"), _onboarding_shift1.SHIFT1_SCHEMA)
        shift1 = data.get("shift1")
        self.assertIsInstance(shift1, dict)
        self.assertEqual(shift1.get("shift_number"), 1)
        self.assertEqual(shift1.get("current_stage"), _onboarding_shift1.SHIFT1_STAGE_IDS[0])
        self.assertIsInstance(shift1.get("stages"), dict)
        stages = data.get("stages")
        self.assertIsInstance(stages, list)
        self.assertEqual(
            [s.get("id") for s in stages],
            list(_onboarding_shift1.SHIFT1_STAGE_IDS),
        )
        self.assertIsInstance(data.get("prompt_preview"), str)
        self.assertIn(_onboarding_shift1.SHIFT1_PROMPT_MARKER, data["prompt_preview"])

    def test_post_shift1_command_auth_and_skip_one_persistence(self) -> None:
        # Unauthenticated request must be rejected with 401 and leave state untouched.
        st_unauth, _, _ = self._req(
            "POST",
            "/api/onboarding/shift1/command",
            {"message": "/skip-one"},
            auth=False,
        )
        self.assertEqual(st_unauth, 401)
        self.assertFalse(self.state_path.exists())

        # Authenticated /skip-one skips the first stage and persists to sandbox state.
        st_ok, hdrs_ok, raw_ok = self._req(
            "POST",
            "/api/onboarding/shift1/command",
            {"message": "/skip-one"},
            auth=True,
        )
        self.assertEqual(st_ok, 200, raw_ok)
        self.assertIn("no-store", hdrs_ok.get("cache-control", ""))
        body = json.loads(raw_ok.decode("utf-8"))
        self.assertTrue(body.get("ok"), body)
        self.assertTrue(self.state_path.exists())
        first_stage = _onboarding_shift1.SHIFT1_STAGE_IDS[0]
        second_stage = _onboarding_shift1.SHIFT1_STAGE_IDS[1]
        shift1 = body.get("shift1", {})
        self.assertIn(first_stage, shift1.get("skipped_stages", []))
        self.assertEqual(shift1.get("stages", {}).get(first_stage, {}).get("status"), "skipped")
        self.assertEqual(shift1.get("current_stage"), second_stage)

    def test_avatar_jobs_boot_registration_recovers_queued_pfp_generate(self) -> None:
        self.assertIs(getattr(_server, "_avatar_jobs", None), _avatar_jobs)
        with tempfile.TemporaryDirectory(prefix="wp-pfp-recover-") as tmp:
            db_path = pathlib.Path(tmp) / "jobs.db"

            # Phase 1: enqueue a pfp.generate job before restart without starting dispatcher.
            writer = _job_runner.JobRunner(db_path, auto_start=False, poll_interval_s=0.01)
            try:
                _avatar_jobs.register_pfp_job_handlers(writer, generator_fn=lambda *a, **kw: {"ok": True})
                rec = writer.enqueue(
                    _avatar_jobs.PFP_GENERATE_KIND,
                    {"handle": "smokealpha"},
                    lane=_avatar_jobs.PFP_JOB_LANE,
                    idempotency_key="pfp:gen:smokealpha",
                )
                job_id = rec["id"]
            finally:
                writer.stop(3.0)

            # Phase 2: restart runner, register handlers before starting (matching server.py boot).
            def _stub_generate(handle, *, prompt=None, style_words=None, **_kwargs):
                return {"ok": True, "path": str(pathlib.Path(tmp) / f"{handle}.webp"), "bytes": 0}

            runner = _job_runner.JobRunner(db_path, auto_start=False, poll_interval_s=0.01)
            try:
                _avatar_jobs.register_pfp_job_handlers(runner, generator_fn=_stub_generate)
                # Idempotent second registration is a no-op.
                _avatar_jobs.register_pfp_job_handlers(runner, generator_fn=_stub_generate)
                self.assertTrue(runner.has_handler(_avatar_jobs.PFP_GENERATE_KIND))
                self.assertTrue(runner.has_handler(_avatar_jobs.PFP_BACKFILL_KIND))

                runner.start()
                final = runner.wait_for_job(job_id, timeout=5.0)
                err = str(final.get("error") or "")
                self.assertNotIn("no handler registered", err.lower())
                self.assertIn(final.get("status"), ("succeeded", "failed"))
            finally:
                runner.stop(3.0)

    def test_activate_background_services_registers_pfp_handlers_before_start(self) -> None:
        calls: list[str] = []

        with tempfile.TemporaryDirectory(prefix="wp-pfp-boot-") as tmp:
            runner = _job_runner.JobRunner(
                pathlib.Path(tmp) / "jobs.db", auto_start=False, poll_interval_s=0.01
            )
            orig_start = runner.start

            def _tracked_start():
                calls.append("start")
                return orig_start()

            def _fake_get_default(*, auto_start: bool = True):
                calls.append(f"get_default:{auto_start}")
                if auto_start and not runner.is_running and not runner.is_stopped:
                    runner.start()
                return runner

            try:
                with (
                    mock.patch.object(runner, "start", side_effect=_tracked_start),
                    mock.patch.object(_server._job_runner, "get_default_job_runner", side_effect=_fake_get_default),
                    mock.patch.object(_server._avatar_jobs, "register_pfp_job_handlers", wraps=_avatar_jobs.register_pfp_job_handlers) as reg_spy,
                    mock.patch.object(_server, "DEMO_MODE", False),
                    mock.patch.object(_server, "_BACKEND_ACTIVATED_ONCE", True),
                    mock.patch.object(_server, "_has_live_background_thread", return_value=True),
                    mock.patch.object(_server, "_get_cron_scheduler", return_value=mock.Mock(start=mock.Mock())),
                    mock.patch.object(_server, "_get_pr_monitor", return_value=mock.Mock(start=mock.Mock())),
                    mock.patch.object(_server, "_get_pulse_service", return_value=mock.Mock(start=mock.Mock())),
                    mock.patch.object(_server._pulse, "is_pulse_disabled_by_env", return_value=True),
                    mock.patch.object(_server._scaling_telemetry, "is_scaling_poll_disabled_by_env", return_value=True),
                    mock.patch.object(_server._ready_queue_watcher, "is_watcher_disabled_by_env", return_value=True),
                ):
                    _server._activate_background_services(init_cfg={})

                reg_spy.assert_called_once_with(runner)
                self.assertTrue(runner.has_handler(_avatar_jobs.PFP_GENERATE_KIND))
                self.assertTrue(runner.has_handler(_avatar_jobs.PFP_BACKFILL_KIND))
                self.assertEqual(calls[:2], ["get_default:False", "get_default:True"])
                self.assertIn("start", calls)
            finally:
                runner.stop(3.0)


if __name__ == "__main__":
    unittest.main()
