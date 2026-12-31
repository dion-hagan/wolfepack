"""Hermetic loopback HTTP smoke tests for wp-3qi.18 (plugin_jobs) and wp-gwn.4 (onboarding_deps)."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import types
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

import job_runner as _job_runner  # noqa: E402
import onboarding as _onboarding  # noqa: E402
import onboarding_deps as _onboarding_deps  # noqa: E402
import plugin_jobs as _plugin_jobs  # noqa: E402
import server as _server  # noqa: E402


class TestOnboardingAndPluginJobsWiring(unittest.TestCase):
    """Prove wp-3qi.18 and wp-gwn.4 routes are genuinely wired in WolfeDenHandler."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wp-wire-gwn4-3qi18-")
        tmp_root = pathlib.Path(cls._tmp.name)

        # Isolated user plugins dir with one READY jobs.async plugin.
        cls.user_plugins = tmp_root / "plugins"
        pdir = cls.user_plugins / "local.jobs-smoke"
        (pdir / "backend").mkdir(parents=True, exist_ok=True)
        (pdir / "backend" / "worker.py").write_text("# stub\n", encoding="utf-8")
        manifest = {
            "schema": "wolfeden-plugin.v1",
            "id": "local.jobs-smoke",
            "name": "Jobs Smoke Plugin",
            "version": "1.0.0",
            "origin": "local",
            "trustTier": "local_trusted",
            "contracts": {"jobs.async": "^1.0.0"},
            "runtime": {"kind": "subprocess_rpc", "entry": "backend/worker.py"},
            "contributes": {
                "jobs": [
                    {
                        "id": "digest",
                        "action": "rpc:build_digest",
                        "lane": "io",
                        "timeoutSec": 60,
                        "maxRetries": 1,
                        "concurrency": 1,
                        "description": "Smoke test async plugin job",
                    }
                ]
            },
        }
        (pdir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        cls._old_plugins_env = os.environ.get("WOLFEPACK_USER_PLUGINS_DIR")
        os.environ["WOLFEPACK_USER_PLUGINS_DIR"] = str(cls.user_plugins)

        # Isolated onboarding state path inside tmp_root (never touch live home).
        cls.state_path = tmp_root / "onboarding-state.json"
        cls._old_resolve_path = _onboarding._resolve_onboarding_path

        def _fake_resolve(state_path=None):
            return pathlib.Path(state_path) if state_path is not None else cls.state_path

        cls._resolve_patcher = mock.patch.object(_onboarding, "_resolve_onboarding_path", side_effect=_fake_resolve)
        cls._resolve_patcher.start()

        # Reset default plugin bridge so it loads cleanly from the isolated plugin root.
        cls._saved_bridge = _plugin_jobs._default_bridge
        cls._saved_host = _plugin_jobs._default_host
        _plugin_jobs._default_bridge = None
        _plugin_jobs._default_host = None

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
        _plugin_jobs._default_bridge = cls._saved_bridge
        _plugin_jobs._default_host = cls._saved_host
        cls._resolve_patcher.stop()
        if cls._old_plugins_env is None:
            os.environ.pop("WOLFEPACK_USER_PLUGINS_DIR", None)
        else:
            os.environ["WOLFEPACK_USER_PLUGINS_DIR"] = cls._old_plugins_env
        cls._tmp.cleanup()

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

    def test_get_plugin_jobs_live_through_server_handler(self) -> None:
        st, hdrs, raw = self._req("GET", "/api/plugins/jobs")
        self.assertEqual(st, 200, raw)
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data.get("ok"), data)
        self.assertEqual(data.get("schema"), _plugin_jobs.JOBS_SCHEMA)
        self.assertIsInstance(data.get("jobs"), list)
        self.assertIsInstance(data.get("errors"), list)
        self.assertTrue(
            any(j.get("key") == "plugin:local.jobs-smoke:digest" for j in data["jobs"]),
            data,
        )

    def test_get_onboarding_dependencies_live_through_server_handler(self) -> None:
        st, hdrs, raw = self._req("GET", "/api/onboarding/dependencies")
        self.assertEqual(st, 200, raw)
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data.get("ok"), data)
        self.assertEqual(data.get("schema"), _onboarding_deps.DEPS_SCHEMA)
        deps = data.get("dependencies")
        self.assertIsInstance(deps, list)
        self.assertGreaterEqual(len(deps), len(_onboarding_deps.DEPENDENCY_CATALOG))
        summary = data.get("summary")
        self.assertIsInstance(summary, dict)
        for key in ("installed", "missing", "skipped", "total"):
            self.assertIn(key, summary)
        self.assertEqual(summary["total"], len(deps))

    def test_post_and_patch_onboarding_dependencies_skip_auth_and_persistence(self) -> None:
        for method in ("POST", "PATCH"):
            with self.subTest(method=method):
                if self.state_path.exists():
                    self.state_path.unlink()

                # Unauthenticated must be rejected with 401.
                st_unauth, _, _ = self._req(
                    method,
                    "/api/onboarding/dependencies/skip",
                    {"dependency_id": "docker", "acknowledged_consequence": True},
                    auth=False,
                )
                self.assertEqual(st_unauth, 401)
                self.assertFalse(self.state_path.exists())

                # Authenticated with consequence ack persists cleanly in sandbox.
                st_ok, hdrs_ok, raw_ok = self._req(
                    method,
                    "/api/onboarding/dependencies/skip",
                    {"dependency_id": "docker", "acknowledged_consequence": True},
                    auth=True,
                )
                self.assertEqual(st_ok, 200, raw_ok)
                self.assertIn("no-store", hdrs_ok.get("cache-control", ""))
                body = json.loads(raw_ok.decode("utf-8"))
                self.assertTrue(body.get("ok"), body)
                self.assertIn("docker", body.get("skipped_dependencies", {}))
                self.assertTrue(self.state_path.exists())
                persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.assertIn("docker", persisted.get("skipped_dependencies", {}))

                # Clear skip via the same authenticated route.
                st_clr, _, raw_clr = self._req(
                    method,
                    "/api/onboarding/dependencies/skip",
                    {"dependency_id": "docker", "clear": True},
                    auth=True,
                )
                self.assertEqual(st_clr, 200, raw_clr)
                cleared = json.loads(raw_clr.decode("utf-8"))
                self.assertNotIn("docker", cleared.get("skipped_dependencies", {}))

    def test_default_bridge_enforces_standby_degraded_via_default_plugin_host(self) -> None:
        states = {"local.jobs-smoke": _plugin_jobs.HEALTH_STANDBY_DEGRADED}
        rpc_calls: list[tuple] = []

        class _FakeHost:
            def health(self, plugin_id: str):
                if plugin_id not in states:
                    raise KeyError(plugin_id)
                return types.SimpleNamespace(plugin_id=plugin_id, state=states[plugin_id])

            def call(self, plugin_id: str, method: str, params: dict, *, timeout_ms: int):
                rpc_calls.append((plugin_id, method, params, timeout_ms))
                return {"ok": True}

        saved_bridge = _plugin_jobs._default_bridge
        saved_host = _plugin_jobs._default_host
        _plugin_jobs._default_bridge = None
        _plugin_jobs.set_default_plugin_host(_FakeHost())
        try:
            with tempfile.TemporaryDirectory(prefix="wp-3qi-18-bridge-health-") as tmp:
                runner = _job_runner.JobRunner(pathlib.Path(tmp) / "jobs.db", poll_interval_s=0.01)
                try:
                    bridge = _plugin_jobs.wire_default_plugin_jobs(runner)
                    # Calling wire_default_plugin_jobs twice is idempotent.
                    bridge_again = _plugin_jobs.wire_default_plugin_jobs(runner)
                    self.assertIs(bridge, bridge_again)
                    self.assertTrue(runner.has_handler("plugin:local.jobs-smoke:digest"))

                    # Unknown plugin fails open to ok.
                    self.assertEqual(bridge.plugin_health("local.unknown"), _plugin_jobs.HEALTH_OK)
                    # Degraded plugin reported by default_plugin_host is enforced on enqueue.
                    self.assertEqual(
                        bridge.plugin_health("local.jobs-smoke"),
                        _plugin_jobs.HEALTH_STANDBY_DEGRADED,
                    )
                    with self.assertRaises(_job_runner.JobConflict) as ctx:
                        bridge.enqueue_plugin_job(runner, "local.jobs-smoke", "digest")
                    self.assertEqual(ctx.exception.code, "plugin_standby_degraded")

                    # Enqueue while healthy, degrade before dispatch -> fails fast, zero RPC calls.
                    states["local.jobs-smoke"] = _plugin_jobs.HEALTH_OK
                    rec = bridge.enqueue_plugin_job(runner, "local.jobs-smoke", "digest")
                    states["local.jobs-smoke"] = _plugin_jobs.HEALTH_STANDBY_DEGRADED
                    runner.start()
                    final = runner.wait_for_job(rec["id"], timeout=5.0)
                    self.assertEqual(final["status"], "failed")
                    self.assertIn("standby_degraded", final["error"])
                    self.assertEqual(rpc_calls, [])
                finally:
                    runner.stop(3.0)
        finally:
            _plugin_jobs._default_bridge = saved_bridge
            _plugin_jobs._default_host = saved_host


if __name__ == "__main__":
    unittest.main()
