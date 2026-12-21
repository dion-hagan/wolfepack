"""Hermetic CI latency budget gate & observability suite for wp-fat.8.

Verifies:
1. ``packages/wolfeden/perf_metrics.py``:
   - Low-cardinality route normalization (session/bead/project/nested IDs, static sub-actions,
     hard ``max_routes`` overflow bucket).
   - Rolling window p50/p95/max, ``slow_count`` (>500ms), ``slow_1000_count`` (>1000ms),
     and ISO-8601 UTC ``Z`` ``last_slow_at``.
   - RFC/W3C ``Server-Timing`` formatting + header-injection sanitization.
   - SSE streaming route exclusion from Class A slow-route warnings & distributions.
   - Thread safety under concurrent writers and snapshot readers.
2. Thin HTTP instrumentation & bounded ``ThreadPoolExecutor`` in ``packages/wolfeden/server.py``:
   - ``Server-Timing`` header emitted on all ``/api/*`` responses (GET/POST/PATCH/DELETE/304/404/SSE).
   - Default ``GET /api/health`` body preserved strictly as ``{"ok": True}``.
   - ``GET /api/health?metrics=1`` exposes accurate rolling latency metrics and server pool stats.
   - Structured slow-route warning logged on ``wolfeden.perf`` when a Class A route exceeds 1000ms.
   - SSE streams emit initial ``Server-Timing``, clear socket timeout so they never time out
     prematurely, never log slow-route warnings, and enforce ``max_sse_connections`` cap so
     long-lived streams cannot starve Class A HTTP workers.
   - Half-open dead TCP sockets time out cleanly within ``socket_timeout`` without leaking threads.
   - Bounded ``ThreadPoolExecutor`` caps concurrent workers during bursts and shuts down cleanly.
3. Deterministic hermetic CI latency budget gate:
   - Realistic synthetic fixture (240 sessions + 300 beads + 500 scaling telemetry samples +
     usage JSONL + projects + fleet snapshot) verifying all 11 major Class A GET routes stay
     well under ``<500ms`` p95 with zero slow-route warnings.
"""

from __future__ import annotations

from tests._isolation import install_test_sandbox, reset_server_caches

install_test_sandbox()

import concurrent.futures
import datetime
import http.client
import json
import logging
import os
import pathlib
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import antigravity_store as _agy_store  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import perf_metrics as _perf_metrics  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import pulse as _pulse  # noqa: E402
import scaling_telemetry as _scaling_telemetry  # noqa: E402
import server as _server  # noqa: E402


_SERVER_TIMING_RE = re.compile(r"^total;dur=(\d+\.\d{2})(?:,|$)")


class _QuietHandler(_server.WolfeDenHandler):
    def log_message(self, format, *args):  # noqa: A002
        return


def _utc_iso(delta_seconds: float = 0.0) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=delta_seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _clear_all_caches() -> None:
    reset_server_caches()
    with _server._HARNESS_ENTRY_CACHE_LOCK:
        _server._HARNESS_ENTRY_CACHE.clear()
    with _server._HARNESS_FILE_CACHE_LOCK:
        _server._harness_context_cache.clear()
        _server._harness_actual_model_cache.clear()
        _server._harness_snippet_cache.clear()
    with _server._HARNESS_USAGE_LOCK:
        _server._harness_usage_cache.clear()
        _server._harness_usage_inc_cache.clear()
    with _server._SESSION_ITEMS_CACHE_LOCK:
        _server._SESSION_ITEMS_CACHE.clear()
    with _server._FLEET_ADAPTER_CACHE_LOCK:
        _server._FLEET_BEADS_INFLIGHT.clear()
    with _server._CLAUDE_QUOTA_LOCK:
        _server._CLAUDE_QUOTA_CACHE["oauth_attempt_ts"] = 0.0
        _server._CLAUDE_QUOTA_REFRESH_INFLIGHT = False
    with _server._ANTIGRAVITY_QUOTA_LOCK:
        _server._ANTIGRAVITY_QUOTA_CACHE["attempt_ts"] = 0.0
        _server._ANTIGRAVITY_QUOTA_CACHE["backoff_until"] = 0.0
        _server._ANTIGRAVITY_QUOTA_REFRESH_INFLIGHT = False
    with _server._CODEX_QUOTA_LOCK:
        _server._CODEX_QUOTA_CACHE["oauth_attempt_ts"] = 0.0
        _server._CODEX_QUOTA_CACHE["backoff_until"] = 0.0
        _server._CODEX_QUOTA_REFRESH_INFLIGHT = False
    with _server._SPEND_GUARD_LOCK:
        _server._SPEND_GUARD_REFRESH_INFLIGHT = False
    with _server._SESSIONS_CACHE_LOCK:
        _server._SESSIONS_REFRESH_INFLIGHT = False
    with _server._APPROVALS._lock:
        _server._APPROVALS._by_session.clear()
        _server._APPROVALS._version += 1
    _agy_store._SUMMARY_CACHE.clear()
    _agy_store._ITEMS_CACHE.clear()
    _perf_metrics.reset()


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        if headers is not None:
            req_headers = dict(headers)
        else:
            req_headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, raw
    finally:
        conn.close()


class TestPerfMetricsUnit(unittest.TestCase):
    """Unit tests for packages/wolfeden/perf_metrics.py."""

    def test_route_normalization_prevents_cardinality_explosion(self) -> None:
        cases = {
            "/api/health?metrics=1": "/api/health",
            "/api/sessions?include_archived=0": "/api/sessions",
            "/api/sessions/search?q=hello": "/api/sessions/search",
            "/api/sessions/archive": "/api/sessions/archive",
            "/api/sessions/harness%3A20261221-123456-abcdef": "/api/sessions/:id",
            "/api/sessions/harness%3A20261221-123456-abcdef/reply": "/api/sessions/:id/reply",
            "/api/sessions/harness%3Aabc/approvals/req_9911": "/api/sessions/:id/approvals/:id",
            "/api/sessions/harness%3Aabc/stream?after=5": "/api/sessions/:id/stream",
            "/api/beads?enriched=1": "/api/beads",
            "/api/beads/batch?ids=wp-fat.8": "/api/beads/batch",
            "/api/beads/status": "/api/beads/status",
            "/api/beads/views": "/api/beads/views",
            "/api/beads/views/view_123": "/api/beads/views/:id",
            "/api/beads/wp-fat.8?view=preview": "/api/beads/:id",
            "/api/beads/wp-fat.8/links/lnk_42": "/api/beads/:id/links/:id",
            "/api/projects/directory": "/api/projects/directory",
            "/api/projects/wolfepack/bridge/inbox?status=unread": "/api/projects/:id/bridge/inbox",
            "/api/projects/wolfepack/bridge/inbox/brg_1234": "/api/projects/:id/bridge/inbox/:id",
            "/api/projects/wolfepack/packs/neon": "/api/projects/:id/packs/:id",
            "/api/tasks/tsk_001/stream": "/api/tasks/:id/stream",
            "/api/schedules/sch_daily/run": "/api/schedules/:id/run",
            "/api/usage/packs?window=7d": "/api/usage/packs",
            "/api/usage/scaling": "/api/usage/scaling",
            "/api/fleet/snapshot": "/api/fleet/snapshot",
            "/api/pulse/status": "/api/pulse/status",
            "/api/zzz-scan-1": "/api/:unknown",
            "/api/unknown-probe/foo/bar": "/api/:unknown",
            "//[::1": "/static",
            "/": "/",
            "/assets/logo.svg": "/assets/:file",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(_perf_metrics.normalize_route(raw), expected)
        self.assertFalse(_perf_metrics.is_api_path("//[::1"))

    def test_max_routes_overflow_cap_and_rolling_window_percentiles(self) -> None:
        fixed_ts = "2026-12-21T12:30:00Z"
        tracker = _perf_metrics.RouteLatencyTracker(
            window_size=10,
            max_routes=4,
            elevated_threshold_ms=500.0,
            warn_threshold_ms=1000.0,
            now_iso_fn=lambda: fixed_ts,
        )

        # Record 12 samples on one route (evicts oldest 2 from window_size=10)
        durations = [900.0, 1200.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
        for d in durations:
            tracker.record("GET", "/api/sessions/harness%3A1", d, status=200)

        snap = tracker.snapshot()
        entry = snap["routes"]["GET /api/sessions/:id"]
        self.assertEqual(entry["count"], 12)
        self.assertEqual(entry["window_count"], 10)
        # Window holds [10, 20, ..., 100]: p50=55.0, p95=95.5, max=100.0
        self.assertEqual(entry["p50_ms"], 55.0)
        self.assertEqual(entry["p95_ms"], 95.5)
        self.assertEqual(entry["max_ms"], 100.0)
        self.assertEqual(entry["slow_count"], 2)  # 900ms + 1200ms > 500ms
        self.assertEqual(entry["slow_1000_count"], 1)  # 1200ms > 1000ms
        self.assertEqual(entry["last_slow_at"], fixed_ts)

        # Flood 300 junk 404 paths (unknown top-level AND unknown subpaths) ->
        # all collapse into a single GET /api/:unknown bucket and NEVER starve real routes!
        for idx in range(300):
            tracker.record("GET", f"/api/zzz-scan-{idx}", 5.0, status=404)
            tracker.record("GET", f"/api/health/scan-{idx}", 5.0, status=404)
        tracker.record("GET", "/api/health", 2.0, status=200)
        snap_scan = tracker.snapshot()
        self.assertIn("GET /api/health", snap_scan["routes"])
        self.assertEqual(snap_scan["routes"]["GET /api/:unknown"]["count"], 600)
        self.assertNotIn("* /api/:other", snap_scan["routes"])

        # Flood 20 distinct valid 200 routes -> bounded at max_routes (4) + 1 overflow bucket
        for idx in range(20):
            tracker.record("GET", f"/api/config/sub{idx}", 5.0, status=200)
        snap2 = tracker.snapshot()
        self.assertLessEqual(snap2["route_count"], 5)
        self.assertIn("* /api/:other", snap2["routes"])
        self.assertEqual(snap2["routes"]["* /api/:other"]["count"], 19)

    def test_format_server_timing_and_sanitization(self) -> None:
        self.assertEqual(_perf_metrics.format_server_timing(12.345), "total;dur=12.35")
        self.assertEqual(_perf_metrics.format_server_timing(-5.0), "total;dur=0.00")
        self.assertEqual(_perf_metrics.format_server_timing(float("nan")), "total;dur=0.00")
        hdr = _perf_metrics.format_server_timing(
            42.5,
            extra={
                "db": 3.2,
                "cache\r\nEvil": (1.5, 'hit "warm"\r\nX-Injected: 1'),
                "note": "swr-fresh",
            },
        )
        self.assertNotIn("\r", hdr)
        self.assertNotIn("\n", hdr)
        self.assertTrue(hdr.startswith("total;dur=42.50, db;dur=3.20, cacheEvil;dur=1.50;desc="))
        self.assertIn('note;desc="swr-fresh"', hdr)

    def test_sse_routes_excluded_from_slow_warnings_and_stats(self) -> None:
        tracker = _perf_metrics.RouteLatencyTracker()
        for path in ("/api/events", "/api/sessions/harness%3A1/stream", "/api/tasks/tsk_1/stream"):
            rec = tracker.record("GET", path, 65000.0, status=200)
            self.assertFalse(rec["recorded"])
            self.assertTrue(rec["excluded_sse"])
            self.assertFalse(rec["is_slow_warn"])
        # Explicit is_sse flag also excludes any custom route
        rec_flag = tracker.record("GET", "/api/custom", 65000.0, status=200, is_sse=True)
        self.assertFalse(rec_flag["recorded"])
        self.assertFalse(rec_flag["is_slow_warn"])
        self.assertEqual(tracker.snapshot()["total_requests"], 0)

    def test_concurrent_recording_and_snapshots_thread_safe(self) -> None:
        tracker = _perf_metrics.RouteLatencyTracker(window_size=64)

        def writer(worker_id: int) -> None:
            for i in range(50):
                tracker.record("GET", f"/api/beads/wp-{worker_id}.{i}", float(i + 1))

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(writer, w) for w in range(8)]
            for _ in range(20):
                snap = tracker.snapshot()
                self.assertIn("routes", snap)
            for f in futs:
                f.result(timeout=5.0)

        final = tracker.snapshot()
        self.assertEqual(final["routes"]["GET /api/beads/:id"]["count"], 400)


class TestServerTimingAndBoundedPool(unittest.TestCase):
    """End-to-end HTTP tests for Server-Timing, /api/health?metrics=1, slow warnings, SSE & pool."""

    def setUp(self) -> None:
        _clear_all_caches()
        _server._SHUTDOWN_EVENT.clear()
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-perf-fat8-http-")
        self.tmp = pathlib.Path(self._tmp.name)
        self._saved = {
            "WOLFEDEN_CONFIG_PATH": _server.WOLFEDEN_CONFIG_PATH,
            "RUNS_DIR": _server.RUNS_DIR,
            "EXTRA_RUNS_DIRS": list(_server.EXTRA_RUNS_DIRS),
            "DEMO_MODE": _server.DEMO_MODE,
        }
        _server.WOLFEDEN_CONFIG_PATH = self.tmp / "wolfeden.json"
        _server.RUNS_DIR = self.tmp / "runs"
        _server.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        _server.EXTRA_RUNS_DIRS = []
        _server.DEMO_MODE = False
        self._servers: list[_server.WolfeDenServer] = []

    def tearDown(self) -> None:
        _server._SHUTDOWN_EVENT.set()
        _server._SIDEBAR_SSE_HUB.shutdown()
        for srv in self._servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        _server._SHUTDOWN_EVENT.clear()
        for k, v in self._saved.items():
            setattr(_server, k, v)
        _clear_all_caches()
        self._tmp.cleanup()

    def _start_server(
        self,
        *,
        max_workers: int = 8,
        socket_timeout: float = 5.0,
        max_sse_connections: int | None = None,
        handler_cls: type = _QuietHandler,
    ) -> tuple[_server.WolfeDenServer, int]:
        srv = _server.WolfeDenServer(
            ("127.0.0.1", 0),
            handler_cls,
            max_workers=max_workers,
            socket_timeout=socket_timeout,
            max_sse_connections=max_sse_connections,
        )
        self._servers.append(srv)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        return srv, port

    def test_server_timing_emitted_and_health_contract_preserved(self) -> None:
        _srv, port = self._start_server()

        # Default /api/health keeps exact {"ok": True} body + Server-Timing header
        st, hdrs, raw = _http_request(port, "GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw), {"ok": True})
        self.assertRegex(hdrs.get("server-timing", ""), _SERVER_TIMING_RE)

        # 404 on unknown /api/* route also gets Server-Timing
        st404, hdrs404, _ = _http_request(port, "GET", "/api/does-not-exist-999")
        self.assertEqual(st404, 404)
        self.assertRegex(hdrs404.get("server-timing", ""), _SERVER_TIMING_RE)

        # 304 Not Modified on /api/sessions also gets Server-Timing
        st_s, hdrs_s, _ = _http_request(port, "GET", "/api/sessions?include_archived=0")
        self.assertEqual(st_s, 200)
        self.assertRegex(hdrs_s.get("server-timing", ""), _SERVER_TIMING_RE)
        etag = hdrs_s.get("etag")
        self.assertTrue(etag)
        st_304, hdrs_304, _ = _http_request(
            port, "GET", "/api/sessions?include_archived=0", headers={"If-None-Match": etag}
        )
        self.assertEqual(st_304, 304)
        self.assertRegex(hdrs_304.get("server-timing", ""), _SERVER_TIMING_RE)

        # Non-GET /api/* mutation (PATCH invalid JSON -> 400) gets Server-Timing
        st_p, hdrs_p, _ = _http_request(port, "PATCH", "/api/config")
        self.assertEqual(st_p, 400)
        self.assertRegex(hdrs_p.get("server-timing", ""), _SERVER_TIMING_RE)

        # GET /api/health?metrics=1 exposes accurate metrics + server pool stats
        st_m, hdrs_m, raw_m = _http_request(port, "GET", "/api/health?metrics=1")
        self.assertEqual(st_m, 200)
        self.assertRegex(hdrs_m.get("server-timing", ""), _SERVER_TIMING_RE)
        body_m = json.loads(raw_m)
        self.assertTrue(body_m["ok"])
        self.assertIn("metrics", body_m)
        self.assertIn("server", body_m)
        self.assertEqual(body_m["server"]["max_workers"], 8)
        routes = body_m["metrics"]["routes"]
        self.assertIn("GET /api/health", routes)
        self.assertIn("GET /api/sessions", routes)
        self.assertEqual(routes["GET /api/sessions"]["count"], 2)
        self.assertGreaterEqual(routes["GET /api/sessions"]["max_ms"], routes["GET /api/sessions"]["p50_ms"])
        self.assertGreaterEqual(routes["GET /api/sessions"]["p95_ms"], routes["GET /api/sessions"]["p50_ms"])

    def test_slow_route_warning_logged_above_1000ms(self) -> None:
        class _SimulatedSlowHandler(_QuietHandler):
            def _handle_get(self):
                path, _parts, _query = self._route()
                if path == "/api/server/simulated-slow":
                    # Deterministically simulate a 1250ms Class A route without real sleeping
                    self._req_start_mono = time.perf_counter() - 1.25
                    self._json(200, {"ok": True, "slow": True})
                    return
                super()._handle_get()

        _srv, port = self._start_server(handler_cls=_SimulatedSlowHandler)

        captured: list[str] = []

        class _ListHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(self.format(record))

        perf_logger = logging.getLogger("wolfeden.perf")
        list_handler = _ListHandler(level=logging.WARNING)
        perf_logger.addHandler(list_handler)
        try:
            st, hdrs, raw = _http_request(port, "GET", "/api/server/simulated-slow")
        finally:
            perf_logger.removeHandler(list_handler)

        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["slow"])
        # Server-Timing reflects >= 1000ms duration
        m = _SERVER_TIMING_RE.match(hdrs.get("server-timing", ""))
        self.assertIsNotNone(m)
        self.assertGreaterEqual(float(m.group(1)), 1200.0)

        # Structured warning logged
        self.assertTrue(any("slow_route" in line and "/api/server/simulated-slow" in line for line in captured))

        # Reflected in /api/health?metrics=1 with ISO-8601 UTC Z last_slow_at
        _, _, raw_m = _http_request(port, "GET", "/api/health?metrics=1")
        entry = json.loads(raw_m)["metrics"]["routes"]["GET /api/server/simulated-slow"]
        self.assertEqual(entry["count"], 1)
        self.assertEqual(entry["slow_count"], 1)
        self.assertEqual(entry["slow_1000_count"], 1)
        self.assertGreaterEqual(entry["p95_ms"], 1200.0)
        self.assertIsNotNone(entry["last_slow_at"])
        self.assertTrue(entry["last_slow_at"].endswith("Z"))

    def test_health_metrics_requires_auth_for_non_loopback_or_forwarded_callers(self) -> None:
        import lan_hub as _lan_hub

        srv, port = self._start_server()
        # Generate one metric sample so metrics snapshot is non-empty
        st0, _, _ = _http_request(port, "GET", "/api/health")
        self.assertEqual(st0, 200)

        # 1. Direct loopback caller gets metrics & server telemetry
        st_lo, _, raw_lo = _http_request(port, "GET", "/api/health?metrics=1")
        self.assertEqual(st_lo, 200)
        body_lo = json.loads(raw_lo)
        self.assertIn("metrics", body_lo)
        self.assertIn("server", body_lo)

        # 2. Unauthenticated ngrok/proxy-forwarded non-loopback caller gets bare {"ok": True}
        st_xff, _, raw_xff = _http_request(
            port,
            "GET",
            "/api/health?metrics=1",
            headers={"X-Forwarded-For": "203.0.113.42"},
        )
        self.assertEqual(st_xff, 200)
        body_xff = json.loads(raw_xff)
        self.assertEqual(body_xff, {"ok": True})

        # 3. Authenticated Bearer token on forwarded non-loopback caller gets metrics & server
        token, _ = _lan_hub.ensure_lan_token(cfg=_server._read_wolfeden_config())
        st_auth, _, raw_auth = _http_request(
            port,
            "GET",
            "/api/health?metrics=1",
            headers={
                "X-Forwarded-For": "203.0.113.42",
                "Authorization": f"Bearer {token}",
            },
        )
        self.assertEqual(st_auth, 200)
        body_auth = json.loads(raw_auth)
        self.assertIn("metrics", body_auth)
        self.assertIn("server", body_auth)

        # 4. Direct non-loopback LAN client when LAN gate is active gets bare {"ok": True}
        with (
            mock.patch.object(_QuietHandler, "_lan_hub_remote_addr", return_value="192.168.1.50"),
            mock.patch.object(_QuietHandler, "_lan_hub_bound_host", return_value="0.0.0.0"),
        ):
            st_lan, _, raw_lan = _http_request(port, "GET", "/api/health?metrics=1")
            self.assertEqual(st_lan, 200)
            self.assertEqual(json.loads(raw_lan), {"ok": True})

    def test_pool_worker_threads_are_daemon_and_never_block_exit(self) -> None:
        import concurrent.futures.thread as _cf_thread

        srv, port = self._start_server(max_workers=4, socket_timeout=5.0)
        st, _, _ = _http_request(port, "GET", "/api/health")
        self.assertEqual(st, 200)
        threads = list(srv._executor._threads)
        self.assertGreaterEqual(len(threads), 1)
        for t in threads:
            self.assertTrue(t.daemon, f"pool thread {t.name} must be daemon=True")
            self.assertNotIn(
                t,
                _cf_thread._threads_queues,
                f"pool thread {t.name} must not block concurrent.futures _python_exit",
            )

    def test_max_sse_connections_env_var_configures_cap(self) -> None:
        with mock.patch.dict(os.environ, {"WOLFEDEN_MAX_SSE_CONNECTIONS": "12"}, clear=False):
            srv, _port = self._start_server(max_workers=32)
            self.assertEqual(srv.max_sse_connections, 12)
            self.assertEqual(srv.pool_stats()["max_sse_connections"], 12)

    def test_sse_survives_socket_timeout_no_slow_log_and_never_starves_pool(self) -> None:
        # Tight 0.25s socket timeout + max_workers=4 -> max_sse_connections=2
        srv, port = self._start_server(max_workers=4, socket_timeout=0.25, max_sse_connections=2)

        conns: list[http.client.HTTPConnection] = []
        try:
            # Open 2 long-lived SSE streams (/api/events)
            for _ in range(2):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                c.request("GET", "/api/events")
                resp = c.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
                self.assertRegex(resp.getheader("Server-Timing", ""), _SERVER_TIMING_RE)
                # Read initial ": connected\n\n"
                line = resp.readline()
                self.assertIn(b"connected", line)
                conns.append(c)

            # Wait longer than socket_timeout (0.25s): SSE streams MUST remain open
            time.sleep(0.4)
            self.assertEqual(srv.pool_stats()["active_sse"], 2)

            # A 3rd SSE stream hits max_sse_connections cap (503 + Retry-After + no-store)
            st3, hdrs3, raw3 = _http_request(port, "GET", "/api/events")
            self.assertEqual(st3, 503)
            self.assertRegex(hdrs3.get("server-timing", ""), _SERVER_TIMING_RE)
            self.assertEqual(hdrs3.get("retry-after"), "5")
            self.assertEqual(hdrs3.get("cache-control"), "no-store")
            self.assertEqual(json.loads(raw3).get("retry_after"), 5)

            # Normal Class A requests still succeed instantaneously while 2 SSE streams are open!
            for _ in range(5):
                st_h, _, raw_h = _http_request(port, "GET", "/api/health")
                self.assertEqual(st_h, 200)
                self.assertEqual(json.loads(raw_h), {"ok": True})

            # /api/events must NOT appear in Class A latency metrics
            _, _, raw_m = _http_request(port, "GET", "/api/health?metrics=1")
            routes = json.loads(raw_m)["metrics"]["routes"]
            self.assertNotIn("GET /api/events", routes)
        finally:
            for c in conns:
                try:
                    c.close()
                except Exception:
                    pass
            _server._SIDEBAR_SSE_HUB.shutdown()

        # Wait briefly for SSE handlers to exit and verify clean shutdown doesn't hang
        t0 = time.monotonic()
        srv.shutdown()
        srv.server_close()
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_dead_half_open_socket_times_out_and_releases_worker(self) -> None:
        srv, port = self._start_server(max_workers=2, socket_timeout=0.2)

        # Open 2 silent half-open TCP sockets that never send HTTP bytes
        dead_socks = [socket.create_connection(("127.0.0.1", port), timeout=2.0) for _ in range(2)]
        try:
            # Give pool a moment to accept both, then let socket_timeout (0.2s) reclaim them
            time.sleep(0.45)
            st, _, raw = _http_request(port, "GET", "/api/health", timeout=2.0)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw), {"ok": True})
            deadline = time.monotonic() + 1.0
            while srv.pool_stats()["active_requests"] > 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(srv.pool_stats()["active_requests"], 0)
        finally:
            for s in dead_socks:
                try:
                    s.close()
                except Exception:
                    pass

    def test_bounded_threadpool_handles_concurrent_burst_and_clean_shutdown(self) -> None:
        srv, port = self._start_server(max_workers=6, socket_timeout=5.0)

        def call_health(_i: int) -> tuple[int, str]:
            st, hdrs, _ = _http_request(port, "GET", "/api/health")
            return st, hdrs.get("server-timing", "")

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as client_pool:
            results = list(client_pool.map(call_health, range(40)))

        self.assertEqual(len(results), 40)
        self.assertTrue(all(st == 200 and bool(_SERVER_TIMING_RE.match(hdr)) for st, hdr in results))
        stats = srv.pool_stats()
        self.assertLessEqual(stats["peak_active_requests"], 6)
        self.assertEqual(stats["rejected_requests"], 0)

        t0 = time.monotonic()
        srv.shutdown()
        srv.server_close()
        self.assertLess(time.monotonic() - t0, 2.0)


class TestCILatencyBudgetGate(unittest.TestCase):
    """Deterministic hermetic CI latency budget gate across all 11 major Class A GET routes.

    Populates a realistic synthetic fixture (240 sessions + 300 beads + 500 scaling telemetry
    samples + synthetic usage JSONL + registered projects) and asserts every major Class A
    GET endpoint stays well under <500ms p95 with zero >1000ms warnings.
    """

    BUDGET_P95_MS = 500.0
    CLIENT_BUDGET_P95_MS = 1000.0
    ITERATIONS_PER_ROUTE = 12

    def setUp(self) -> None:
        _clear_all_caches()
        _server._SHUTDOWN_EVENT.clear()
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-perf-fat8-budget-")
        self.tmp = pathlib.Path(self._tmp.name)

        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_projects_dir = self.tmp / "claude-projects"
        self.claude_projects_dir.mkdir(parents=True, exist_ok=True)
        self.brain_dir = self.tmp / "agy-brain"
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        self.codex_dir = self.tmp / "codex-sessions"
        self.codex_dir.mkdir(parents=True, exist_ok=True)
        self.projects_state_dir = self.tmp / "projects-state"
        self.projects_state_dir.mkdir(parents=True, exist_ok=True)
        self.project_repo_dir = self.tmp / "sample-repo"
        self.project_repo_dir.mkdir(parents=True, exist_ok=True)

        self._saved_server = {
            "RUNS_DIR": _server.RUNS_DIR,
            "EXTRA_RUNS_DIRS": list(_server.EXTRA_RUNS_DIRS),
            "PROJECTS_DIR": _server.PROJECTS_DIR,
            "WOLFEDEN_CONFIG_PATH": _server.WOLFEDEN_CONFIG_PATH,
            "WOLFEDEN_CLAUDE_QUOTA_PATH": _server.WOLFEDEN_CLAUDE_QUOTA_PATH,
            "WOLFEDEN_ANTIGRAVITY_QUOTA_PATH": _server.WOLFEDEN_ANTIGRAVITY_QUOTA_PATH,
            "WOLFEDEN_CODEX_QUOTA_PATH": _server.WOLFEDEN_CODEX_QUOTA_PATH,
            "CLAUDE_CREDENTIALS_PATH": _server.CLAUDE_CREDENTIALS_PATH,
            "CODEX_AUTH_PATH": _server.CODEX_AUTH_PATH,
            "CODEX_SESSIONS_DIR": _server.CODEX_SESSIONS_DIR,
            "_AGY_USAGE_SUBPROCESS_ENABLED": _server._AGY_USAGE_SUBPROCESS_ENABLED,
            "_ROUTER_PROFILES_SCAN_ENABLED": _server._ROUTER_PROFILES_SCAN_ENABLED,
            "DEMO_MODE": _server.DEMO_MODE,
        }
        self._saved_projects = {
            "PROJECTS_PATH": _projects.PROJECTS_PATH,
            "PROJECTS_DIR": _projects.PROJECTS_DIR,
        }
        self._saved_providers = {"PROFILES_PATH": _providers.PROFILES_PATH}
        self._saved_agy = {
            "ANTIGRAVITY_BRAIN_DIR": _agy_store.ANTIGRAVITY_BRAIN_DIR,
            "ANTIGRAVITY_CLI_BRAIN_DIR": _agy_store.ANTIGRAVITY_CLI_BRAIN_DIR,
        }
        self._saved_scaling = {
            "DEFAULT_TELEMETRY_PATH": _scaling_telemetry.DEFAULT_TELEMETRY_PATH,
            "_LIVE_BASALT_POLL_ENABLED": _scaling_telemetry._LIVE_BASALT_POLL_ENABLED,
        }
        self._saved_fleet = {
            "DEFAULT_FLEET_POLICY_PATH": _fleet_planner.DEFAULT_FLEET_POLICY_PATH,
            "DEFAULT_FLEET_AUDIT_PATH": _fleet_planner.DEFAULT_FLEET_AUDIT_PATH,
        }

        _server.RUNS_DIR = self.runs_dir
        _server.EXTRA_RUNS_DIRS = []
        _server.PROJECTS_DIR = self.claude_projects_dir
        _server.WOLFEDEN_CONFIG_PATH = self.tmp / "wolfeden.json"
        _server.WOLFEDEN_CLAUDE_QUOTA_PATH = self.tmp / "claude-quota.json"
        _server.WOLFEDEN_ANTIGRAVITY_QUOTA_PATH = self.tmp / "agy-quota.json"
        _server.WOLFEDEN_CODEX_QUOTA_PATH = self.tmp / "codex-quota.json"
        _server.CLAUDE_CREDENTIALS_PATH = self.tmp / "missing-creds.json"
        _server.CODEX_AUTH_PATH = self.tmp / "missing-codex-auth.json"
        _server.CODEX_SESSIONS_DIR = self.codex_dir
        _server._AGY_USAGE_SUBPROCESS_ENABLED = False
        _server._ROUTER_PROFILES_SCAN_ENABLED = False
        _server.DEMO_MODE = False

        _projects.PROJECTS_PATH = self.tmp / "wolfeden-projects.json"
        _projects.PROJECTS_DIR = self.projects_state_dir
        _providers.PROFILES_PATH = self.tmp / "wolfeden-profiles.json"
        _agy_store.ANTIGRAVITY_BRAIN_DIR = self.brain_dir
        _agy_store.ANTIGRAVITY_CLI_BRAIN_DIR = self.brain_dir
        _scaling_telemetry.DEFAULT_TELEMETRY_PATH = self.tmp / "scaling-telemetry.jsonl"
        _scaling_telemetry._LIVE_BASALT_POLL_ENABLED = False
        _fleet_planner.DEFAULT_FLEET_POLICY_PATH = self.tmp / "fleet-policy.json"
        _fleet_planner.DEFAULT_FLEET_AUDIT_PATH = self.tmp / "fleet-audit.jsonl"

        self._seed_synthetic_fixture()

        self.srv = _server.WolfeDenServer(
            ("127.0.0.1", 0),
            _QuietHandler,
            max_workers=32,
            socket_timeout=10.0,
        )
        self.port = self.srv.server_address[1]
        self._srv_thread = threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._srv_thread.start()

    def tearDown(self) -> None:
        _server._SHUTDOWN_EVENT.set()
        try:
            self.srv.shutdown()
        except Exception:
            pass
        try:
            self.srv.server_close()
        except Exception:
            pass
        _server._SHUTDOWN_EVENT.clear()

        for k, v in self._saved_server.items():
            setattr(_server, k, v)
        for k, v in self._saved_projects.items():
            setattr(_projects, k, v)
        for k, v in self._saved_providers.items():
            setattr(_providers, k, v)
        for k, v in self._saved_agy.items():
            setattr(_agy_store, k, v)
        for k, v in self._saved_scaling.items():
            setattr(_scaling_telemetry, k, v)
        for k, v in self._saved_fleet.items():
            setattr(_fleet_planner, k, v)
        _clear_all_caches()
        self._tmp.cleanup()

    def _seed_synthetic_fixture(self) -> None:
        # 1. Register a synthetic project
        proj_cwd = str(self.project_repo_dir)
        self.project_id = "sample-repo"
        proj_doc = {
            "version": 1,
            "projects": [
                {
                    "id": self.project_id,
                    "slug": self.project_id,
                    "name": "Sample Repo",
                    "cwd": proj_cwd,
                    "root_cwd": proj_cwd,
                    "created_at": _utc_iso(-3600),
                }
            ],
        }
        _projects.PROJECTS_PATH.write_text(json.dumps(proj_doc), encoding="utf-8")

        # 2. Seed 240 synthetic sessions (200 archived + 40 active) with usage payloads
        archived_ids: list[str] = []
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        for i in range(240):
            run_id = f"20261221-{i:06d}-fat8"
            ts_start = (now_dt - datetime.timedelta(minutes=240 - i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            ts_end = (now_dt - datetime.timedelta(minutes=239 - i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            is_archived = i < 200
            if is_archived:
                archived_ids.append(f"harness:{run_id}")
            meta = {
                "run_id": run_id,
                "label": f"Synthetic Session #{i}",
                "role": "pup" if i % 4 else "beta",
                "tier": "pup" if i % 4 else "beta",
                "model": "local-basalt" if i % 3 else "glm-pro",
                "status": "done",
                "cwd": proj_cwd,
                "started_at": ts_start,
                "finished_at": ts_end,
                "duration_s": 12.5,
                "cost_usd": 0.0 if i % 3 else 0.04,
                "stats": {
                    "input_tokens": 1200 + i * 5,
                    "output_tokens": 350 + (i % 50),
                    "cache_read_tokens": 800,
                },
            }
            (self.runs_dir / f"{run_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
            # Write small JSONL output for every 4th session to exercise usage readers
            if i % 4 == 0:
                jsonl_row = {
                    "type": "result",
                    "subtype": "success",
                    "total_cost_usd": meta["cost_usd"],
                    "usage": {
                        "input_tokens": meta["stats"]["input_tokens"],
                        "output_tokens": meta["stats"]["output_tokens"],
                        "cache_read_input_tokens": 800,
                    },
                    "modelUsage": {
                        meta["model"]: {
                            "inputTokens": meta["stats"]["input_tokens"],
                            "outputTokens": meta["stats"]["output_tokens"],
                            "costUSD": meta["cost_usd"],
                        }
                    },
                }
                (self.runs_dir / f"{run_id}.jsonl").write_text(
                    json.dumps(jsonl_row) + "\n", encoding="utf-8"
                )

        # 3. Write wolfeden.json with default_cwd & 200 archived IDs
        cfg = {
            "default_cwd": proj_cwd,
            "recent_cwds": [proj_cwd],
            "archived_ids": archived_ids,
            "pinned_ids": [f"harness:20261221-{239:06d}-fat8"],
        }
        _server.WOLFEDEN_CONFIG_PATH.write_text(json.dumps(cfg), encoding="utf-8")

        # 4. Seed 500 synthetic scaling telemetry samples
        lines = []
        for i in range(500):
            ts = (now_dt - datetime.timedelta(seconds=30 * (499 - i))).strftime("%Y-%m-%dT%H:%M:%SZ")
            lines.append(json.dumps({
                "ts": ts,
                "basalt_online": True,
                "basalt_error": None,
                "kv_hit_rate_pct": 88.5,
                "evictions_delta": 1 if i == 250 else 0,
                "evictions_total": 1 if i >= 250 else 0,
                "cpu_offload_delta": 0,
                "cpu_offload_total": 0,
                "queued_or_preempted": 0,
                "decode_tok_s": 55.2,
                "vram_used_mib": 22100.0,
                "vram_total_mib": 32607.0,
                "ram_used_gib": 38.4,
                "ram_total_gib": 64.0,
                "active_local_slots": 2,
            }))
        _scaling_telemetry.DEFAULT_TELEMETRY_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # 5. Build 300 synthetic beads payload for deterministic in-process fake bd runner
        beads_rows: list[dict] = [
            {
                "id": "wp-epic",
                "title": "Initiative: Synthetic Performance Gate",
                "status": "in_progress",
                "priority": 1,
                "issue_type": "epic",
                "labels": ["initiative", "performance"],
                "created_at": _utc_iso(-86400),
                "updated_at": _utc_iso(-600),
            }
        ]
        for i in range(1, 300):
            status = "closed" if i <= 180 else ("in_progress" if i <= 210 else "open")
            beads_rows.append({
                "id": f"wp-epic.{i}",
                "title": f"Synthetic Bead Task #{i}",
                "description": f"Deterministic benchmark bead {i}",
                "status": status,
                "priority": i % 4,
                "issue_type": "task",
                "parent": "wp-epic",
                "labels": ["backend", "performance"],
                "created_at": _utc_iso(-86400 + i * 60),
                "updated_at": _utc_iso(-3600 + i * 5),
            })
        self._synthetic_beads_json = json.dumps(beads_rows)

        # 6. Pre-seed Pulse drift cache so git subprocess never runs during test
        svc = _server._get_pulse_service()
        with svc._lock:
            svc._cached_drift = 0
            svc._cached_head_sha = "deadbeef"
            svc._drift_checked_mono = time.monotonic()

    def test_all_major_class_a_get_routes_under_500ms_p95(self) -> None:
        routes = [
            "/api/health",
            "/api/sessions?include_archived=0",
            "/api/config",
            "/api/pulse/status",
            "/api/approvals",
            "/api/projects",
            f"/api/beads?project_id={self.project_id}",
            "/api/usage",
            "/api/usage/packs",
            "/api/usage/scaling",
            "/api/fleet/snapshot",
        ]

        beads_payload = self._synthetic_beads_json

        def fake_bd_runner(argv, cwd, timeout):
            if "list" in argv:
                return 0, beads_payload, ""
            if "version" in argv or "--version" in argv:
                return 0, "bd version 1.5.0-synthetic", ""
            return 0, "[]", ""

        # Mock external CLI/probe boundaries (bd subprocess, live Basalt HTTP, live git drift)
        # while running 100% of real HTTP routing, SWR caches, JSON serialization & Server-Timing.
        with (
            mock.patch.object(_beads_store, "resolve_bd_command", return_value=(["fake-bd"], "fake-bd")),
            mock.patch.object(_beads_store, "_default_runner", side_effect=fake_bd_runner),
            mock.patch.object(_server, "_is_basalt_online_for_fleet", return_value=False),
            mock.patch.object(_pulse, "detect_git_head", return_value="deadbeef"),
            mock.patch.object(_pulse, "count_git_drift", return_value=0),
        ):
            # Single warm-up pass (populates SWR caches as in live running WolfeDen)
            for route in routes:
                st, hdrs, _raw = _http_request(self.port, "GET", route, timeout=10.0)
                self.assertEqual(st, 200, f"warm-up failed for {route} (status={st})")
                self.assertRegex(
                    hdrs.get("server-timing", ""),
                    _SERVER_TIMING_RE,
                    f"missing Server-Timing on warm-up {route}",
                )

            # Reset metrics after warm-up so the measured gate tests steady-state Class A SLA
            _perf_metrics.reset()

            # Measure ITERATIONS_PER_ROUTE requests per route (sequential + parallel burst)
            client_timings: dict[str, list[float]] = {r: [] for r in routes}
            for _ in range(self.ITERATIONS_PER_ROUTE):
                for route in routes:
                    t0 = time.perf_counter()
                    st, hdrs, _raw = _http_request(self.port, "GET", route, timeout=10.0)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertEqual(st, 200, f"failed {route} with status {st}")
                    self.assertRegex(
                        hdrs.get("server-timing", ""),
                        _SERVER_TIMING_RE,
                        f"missing Server-Timing on {route}",
                    )
                    client_timings[route].append(elapsed_ms)

            # Verify /api/health?metrics=1 reports every Class A route well under <500ms p95
            st_m, hdrs_m, raw_m = _http_request(self.port, "GET", "/api/health?metrics=1")
            self.assertEqual(st_m, 200)
            self.assertRegex(hdrs_m.get("server-timing", ""), _SERVER_TIMING_RE)
            metrics = json.loads(raw_m)["metrics"]
            tracked = metrics["routes"]

            expected_keys = [
                "GET /api/health",
                "GET /api/sessions",
                "GET /api/config",
                "GET /api/pulse/status",
                "GET /api/approvals",
                "GET /api/projects",
                "GET /api/beads",
                "GET /api/usage",
                "GET /api/usage/packs",
                "GET /api/usage/scaling",
                "GET /api/fleet/snapshot",
            ]
            for key in expected_keys:
                self.assertIn(key, tracked, f"missing route metric {key}")
                rec = tracked[key]
                self.assertEqual(rec["count"], self.ITERATIONS_PER_ROUTE)
                self.assertLess(
                    rec["p95_ms"],
                    self.BUDGET_P95_MS,
                    f"Class A latency budget exceeded for {key}: p95={rec['p95_ms']}ms "
                    f"(max={rec['max_ms']}ms, budget={self.BUDGET_P95_MS}ms)",
                )
                self.assertEqual(
                    rec["slow_1000_count"],
                    0,
                    f"unexpected >1000ms slow request on {key}: {rec}",
                )

            # Also verify client-side wall-clock p95 stays under 1000ms (includes loopback connect overhead)
            for route, samples in client_timings.items():
                ordered = sorted(samples)
                p95 = _perf_metrics._percentile(ordered, 0.95)
                self.assertLess(
                    p95,
                    self.CLIENT_BUDGET_P95_MS,
                    f"Client wall-clock p95 exceeded for {route}: {p95:.1f}ms",
                )


if __name__ == "__main__":
    unittest.main()
