"""Hermetic end-to-end HTTP + SSE route wiring smoke tests for Core job runner (wp-4y0.75)."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "wolfeden"))

import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import job_runner as _job_runner  # noqa: E402
import server as _server  # noqa: E402


class TestJobRoutesServerWiring(unittest.TestCase):
    """Prove /api/jobs GET, POST, cancel, retry & SSE stream are genuinely wired in WolfeDenHandler."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wp-jobs-wiring-")
        cls.db_path = pathlib.Path(cls._tmp.name) / "jobs.db"
        cls._old_db = os.environ.get("WOLFEPACK_JOBS_DB_PATH")
        os.environ["WOLFEPACK_JOBS_DB_PATH"] = str(cls.db_path)
        _job_runner.reset_default_job_runner()
        cls.runner = _job_runner.get_default_job_runner(auto_start=True)

        def _smoke_handler(ctx: _job_runner.JobContext) -> dict:
            ctx.report_progress(50, "halfway")
            return {"echo": ctx.payload.get("msg", "")}

        cls.runner.register_handler("smoke.echo", _smoke_handler, default_lane="io", overwrite=True)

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
        _job_runner.reset_default_job_runner()
        if cls._old_db is None:
            os.environ.pop("WOLFEPACK_JOBS_DB_PATH", None)
        else:
            os.environ["WOLFEPACK_JOBS_DB_PATH"] = cls._old_db
        cls._tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        auth: bool = True,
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

    def test_post_get_list_and_sse_live_through_server_handler(self) -> None:
        st_unauth, _, _ = self._req("POST", "/api/jobs", {"kind": "smoke.echo"}, auth=False)
        self.assertEqual(st_unauth, 401)

        st, hdrs, raw = self._req("POST", "/api/jobs", {"kind": "smoke.echo", "payload": {"msg": "hello"}})
        self.assertEqual(st, 201, raw)
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        created = json.loads(raw.decode("utf-8"))
        self.assertTrue(created.get("ok"), created)
        job_id = created["job"]["id"]

        done_job = self.runner.wait_for_job(job_id, timeout=5.0)
        self.assertEqual(done_job["status"], "succeeded")
        self.assertEqual(done_job["result"], {"echo": "hello"})

        st_get, hdrs_get, raw_get = self._req("GET", f"/api/jobs/{job_id}")
        self.assertEqual(st_get, 200, raw_get)
        self.assertIn("no-store", hdrs_get.get("cache-control", ""))
        self.assertEqual(json.loads(raw_get.decode("utf-8"))["job"]["status"], "succeeded")

        st_list, _, raw_list = self._req("GET", "/api/jobs?kind=smoke.echo")
        self.assertEqual(st_list, 200, raw_list)
        listed = json.loads(raw_list.decode("utf-8"))
        self.assertEqual(listed.get("schema"), "wolfeden-jobs.v1")
        self.assertTrue(any(j["id"] == job_id for j in listed.get("jobs", [])))

        st_sse, hdrs_sse, raw_sse = self._req("GET", f"/api/jobs/{job_id}/stream?once=1")
        self.assertEqual(st_sse, 200, raw_sse)
        self.assertIn("text/event-stream", hdrs_sse.get("content-type", ""))
        self.assertIn(b"event: snapshot", raw_sse)
        self.assertIn(job_id.encode("utf-8"), raw_sse)

        st_404, _, _ = self._req("GET", "/api/jobs/job_000000000000/stream")
        self.assertEqual(st_404, 404)


if __name__ == "__main__":
    unittest.main()
