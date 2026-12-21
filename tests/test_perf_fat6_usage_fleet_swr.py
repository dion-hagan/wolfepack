"""Hermetic tests for wp-fat.6: SWR caching for /api/usage, /api/usage/packs,
/api/usage/scaling (trim 570KB -> <100KB), /api/fleet/snapshot, quota enrichment,
and Usage tab AbortController / loading skeleton polish.
"""
from __future__ import annotations

from tests._isolation import install_test_sandbox, reset_server_caches

install_test_sandbox()

import concurrent.futures
import datetime
import http.client
import json
import os
import pathlib
import shutil
import subprocess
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

import fleet_planner as _fleet_planner  # noqa: E402
import scaling_telemetry as _scaling_telemetry  # noqa: E402
import server as _server  # noqa: E402
import swr_cache as _swr_cache  # noqa: E402


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self._now = float(start)

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, delta: float) -> float:
        with self._lock:
            self._now += float(delta)
            return self._now


class TestSingleflightSWRCache(unittest.TestCase):
    """Unit tests for packages/wolfeden/swr_cache.py."""

    def test_fresh_hit_stale_bg_refresh_and_expiry(self) -> None:
        clock = _FakeClock(100.0)
        cache = _swr_cache.SingleflightSWRCache(
            fresh_ttl_s=30.0,
            stale_ttl_s=300.0,
            max_entries=8,
            name="test-swr",
            clock=clock,
        )
        calls = 0
        bg_started = threading.Event()
        bg_release = threading.Event()

        def compute() -> dict:
            nonlocal calls
            calls += 1
            n = calls
            if n == 2:
                bg_started.set()
                bg_release.wait(timeout=3.0)
            return {"version": n, "items": [n]}

        # Cold miss -> computes v1
        v1 = cache.get_or_compute("k", compute)
        self.assertEqual(v1["version"], 1)
        self.assertEqual(calls, 1)
        # Mutating returned object does not corrupt cached entry
        v1["items"].append(999)

        # Fresh hit (<30s) -> zero compute, isolated copy
        clock.advance(10.0)
        v1_cached = cache.get_or_compute("k", compute)
        self.assertEqual(v1_cached, {"version": 1, "items": [1]})
        self.assertEqual(calls, 1)

        # Enter stale window (30s..300s) -> returns stale v1 immediately and
        # spawns at most ONE background refresh across concurrent callers.
        clock.advance(25.0)  # age = 35s
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: cache.get_or_compute("k", compute), range(6)))
        self.assertTrue(all(r["version"] == 1 for r in results))
        self.assertTrue(bg_started.wait(timeout=2.0))
        self.assertEqual(calls, 2)
        self.assertEqual(cache.stats()["bg_refreshes"], 1)

        # Finish bg refresh -> subsequent lookup serves fresh v2
        bg_release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            state, peeked = cache.peek("k")
            if state == "fresh" and peeked and peeked["version"] == 2:
                break
            time.sleep(0.01)
        v2 = cache.get_or_compute("k", compute)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(calls, 2)

        # Past stale_ttl_s -> expires and recomputes synchronously
        clock.advance(305.0)
        v3 = cache.get_or_compute("k", compute)
        self.assertEqual(v3["version"], 3)
        self.assertEqual(calls, 3)

    def test_singleflight_coalesces_concurrent_cold_callers(self) -> None:
        clock = _FakeClock(50.0)
        cache = _swr_cache.SingleflightSWRCache(
            fresh_ttl_s=30.0,
            stale_ttl_s=300.0,
            name="test-sf",
            clock=clock,
        )
        calls = 0
        calls_lock = threading.Lock()
        started = threading.Event()
        release = threading.Event()

        def compute() -> dict:
            nonlocal calls
            with calls_lock:
                calls += 1
            started.set()
            release.wait(timeout=3.0)
            return {"ok": True, "seq": calls}

        def release_later() -> None:
            started.wait(timeout=2.0)
            time.sleep(0.05)
            release.set()

        t = threading.Thread(target=release_later, daemon=True)
        t.start()
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(lambda _: cache.get_or_compute("cold", compute), range(10)))
        t.join(timeout=2.0)

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 10)
        self.assertTrue(all(r == {"ok": True, "seq": 1} for r in results))
        self.assertEqual(cache.stats()["coalesced"], 9)

    def test_invalidate_fences_inflight_and_lru_evicts(self) -> None:
        clock = _FakeClock(10.0)
        cache = _swr_cache.SingleflightSWRCache(
            fresh_ttl_s=30.0,
            stale_ttl_s=300.0,
            max_entries=2,
            name="test-fence",
            clock=clock,
        )
        started = threading.Event()
        release = threading.Event()

        def slow_v1() -> dict:
            started.set()
            release.wait(timeout=2.0)
            return {"v": 1}

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut = pool.submit(cache.get_or_compute, "k", slow_v1)
            self.assertTrue(started.wait(timeout=2.0))
            cache.invalidate()
            release.set()
            self.assertEqual(fut.result(timeout=2.0), {"v": 1})

        # Post-invalidation cache must NOT store fenced slow_v1 result
        self.assertEqual(cache.peek("k"), ("miss", None))

        # LRU eviction with max_entries=2
        cache.seed("a", {"v": "a"})
        cache.seed("b", {"v": "b"})
        cache.seed("c", {"v": "c"})
        self.assertEqual(cache.peek("a"), ("miss", None))
        self.assertEqual(cache.peek("b")[0], "fresh")
        self.assertEqual(cache.peek("c")[0], "fresh")

    def test_force_bypasses_inflight_and_fences_pre_mutation_writer(self) -> None:
        clock = _FakeClock(200.0)
        cache = _swr_cache.SingleflightSWRCache(
            fresh_ttl_s=30.0,
            stale_ttl_s=300.0,
            name="test-force",
            clock=clock,
        )
        old_started = threading.Event()
        old_release = threading.Event()

        def slow_old() -> dict:
            old_started.set()
            old_release.wait(timeout=3.0)
            return {"v": "pre_mutation"}

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            old_fut = pool.submit(cache.get_or_compute, "k", slow_old)
            self.assertTrue(old_started.wait(timeout=2.0))

            # Forced caller must NOT block on slow_old or return pre_mutation
            forced_val = cache.get_or_compute("k", lambda: {"v": "post_mutation"}, force=True)
            self.assertEqual(forced_val, {"v": "post_mutation"})

            # Now let slow_old finish; it must NOT overwrite post_mutation in cache
            old_release.set()
            self.assertEqual(old_fut.result(timeout=2.0), {"v": "pre_mutation"})

        state, peeked = cache.peek("k")
        self.assertEqual(state, "fresh")
        self.assertEqual(peeked, {"v": "post_mutation"})

    def test_failing_bg_refresh_backs_off_instead_of_spawning_every_lookup(self) -> None:
        clock = _FakeClock(300.0)
        cache = _swr_cache.SingleflightSWRCache(
            fresh_ttl_s=10.0,
            stale_ttl_s=120.0,
            bg_error_backoff_s=15.0,
            name="test-bg-backoff",
            clock=clock,
        )
        cache.seed("k", {"v": 1})
        clock.advance(15.0)  # now stale

        fail_done = threading.Event()
        attempts = 0
        lock = threading.Lock()

        def failing_compute() -> dict:
            nonlocal attempts
            with lock:
                attempts += 1
            try:
                raise RuntimeError("upstream down")
            finally:
                fail_done.set()

        # First stale lookup spawns 1 bg refresh which fails
        self.assertEqual(cache.get_or_compute("k", failing_compute), {"v": 1})
        self.assertTrue(fail_done.wait(timeout=2.0))
        deadline = time.monotonic() + 2.0
        while cache.stats()["bg_inflight"] > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(attempts, 1)
        self.assertEqual(cache.stats()["bg_refreshes"], 1)

        # Within 15s backoff window, repeated stale lookups must NOT spawn new threads
        clock.advance(5.0)
        for _ in range(5):
            self.assertEqual(cache.get_or_compute("k", failing_compute), {"v": 1})
        time.sleep(0.05)
        self.assertEqual(attempts, 1)
        self.assertEqual(cache.stats()["bg_refreshes"], 1)

        # After backoff window elapses, next stale lookup retries and succeeds
        clock.advance(12.0)
        ok_done = threading.Event()

        def recovered_compute() -> dict:
            ok_done.set()
            return {"v": 2}

        self.assertEqual(cache.get_or_compute("k", recovered_compute), {"v": 1})
        self.assertTrue(ok_done.wait(timeout=2.0))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            st, val = cache.peek("k")
            if st == "fresh" and val == {"v": 2}:
                break
            time.sleep(0.01)
        self.assertEqual(cache.get_or_compute("k", recovered_compute), {"v": 2})


class TestScalingPayloadTrimming(unittest.TestCase):
    """Verify /api/usage/scaling trims a 2,000-sample (~570KB) ring buffer to <100KB."""

    def test_2000_samples_trimmed_under_100kb_with_spikes_and_schema_preserved(self) -> None:
        now_dt = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        rows = []
        ev_total = 0
        off_total = 0
        for i in range(2000):
            ts = now_dt - datetime.timedelta(seconds=30 * (1999 - i))
            ev = 7 if i == 777 else (4 if i == 1500 else 0)
            off = 5 if i == 1200 else 0
            ev_total += ev
            off_total += off
            rows.append({
                "ts": _scaling_telemetry.format_iso_utc(ts),
                "basalt_online": True,
                "basalt_error": None,
                "kv_hit_rate_pct": 85.0 if ev == 0 else 42.5,
                "evictions_delta": ev,
                "evictions_total": ev_total,
                "cpu_offload_delta": off,
                "cpu_offload_total": off_total,
                "queued_or_preempted": 3 if ev > 0 else 0,
                "decode_tok_s": 54.0 if ev == 0 else 21.0,
                "vram_used_mib": 24100.0,
                "vram_total_mib": 32607.0,
                "ram_used_gib": 44.2,
                "ram_total_gib": 128.0,
                "active_basalt_agents": 4 if ev > 0 else 2,
                "active_cloud_helium_agents": 3,
                "active_total_agents": 7 if ev > 0 else 5,
            })

        raw_bytes = len(json.dumps({"timeline": rows}, separators=(",", ":")).encode("utf-8"))
        self.assertGreater(raw_bytes, 400_000)  # confirms unpaginated baseline was ~570KB

        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td) / "scaling-telemetry.jsonl"
            _scaling_telemetry._atomic_write_jsonl(tpath, rows)

            def fake_http(_url: str, _timeout: float) -> tuple[int, str]:
                return 200, json.dumps({"status": "ok", "kv_hit_rate": 0.88, "decode_tok_s": 56.0})

            report = _scaling_telemetry.build_scaling_report(
                window="7d",
                runs_dirs=(),
                sessions=[],
                telemetry_path=tpath,
                http_get=fake_http,
                now=now_dt,
            )

        encoded = json.dumps(report, separators=(",", ":")).encode("utf-8")
        self.assertLess(len(encoded), 100 * 1024, f"payload too large: {len(encoded)} bytes")

        # Required legacy keys preserved 100%
        for key in (
            "ok",
            "window",
            "generated_at",
            "basalt_online",
            "basalt_url",
            "basalt_error",
            "latest",
            "timeline",
            "timeline_count",
            "ring_buffer_max",
            "concurrency_buckets",
            "timeline_total",
            "timeline_limit",
            "timeline_downsampled",
            "summary",
        ):
            self.assertIn(key, report)

        self.assertTrue(report["ok"])
        self.assertTrue(report["timeline_downsampled"])
        self.assertEqual(report["timeline_limit"], _scaling_telemetry.DEFAULT_TIMELINE_LIMIT)
        self.assertEqual(report["timeline_count"], len(report["timeline"]))
        self.assertLessEqual(report["timeline_count"], _scaling_telemetry.DEFAULT_TIMELINE_LIMIT)
        self.assertEqual(report["timeline_total"], 2000)

        # Endpoints and rolled-up KV-thrash spikes are never dropped
        self.assertEqual(report["timeline"][0]["ts"], rows[1]["ts"])  # 1 sample rotated by collect_sample
        self.assertEqual(sum(r["evictions_delta"] for r in report["timeline"]), 11)
        self.assertEqual(sum(r["cpu_offload_delta"] for r in report["timeline"]), 5)
        self.assertEqual(report["summary"]["total_evictions_delta"], 11)
        self.assertEqual(report["summary"]["total_cpu_offload_delta"], 5)
        self.assertEqual(report["summary"]["peak_basalt_agents"], 4)


class TestServerUsageAndFleetSWR(unittest.TestCase):
    """Real ephemeral-port HTTP + server SWR verification."""

    @classmethod
    def setUpClass(cls) -> None:
        reset_server_caches()
        cls.httpd = _server._bind_wolfeden_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=3.0)
        reset_server_caches()

    def setUp(self) -> None:
        reset_server_caches()

    def _get_json(self, path: str) -> tuple[int, dict, float]:
        t0 = time.monotonic()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10.0)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            elapsed = time.monotonic() - t0
            return resp.status, json.loads(body.decode("utf-8")), elapsed
        finally:
            conn.close()

    def test_boot_prewarm_disabled_in_sandbox_and_isolation_resets_caches(self) -> None:
        self.assertTrue(_server._is_boot_prewarm_disabled())
        _server._USAGE_REPORT_SWR.seed("dummy", {"ok": True})
        _server._PACK_USAGE_SWR.seed("dummy", {"ok": True})
        _server._SCALING_REPORT_SWR.seed("dummy", {"ok": True})
        _server._PROJECTS_QUOTA_ENRICH_SWR.seed("dummy", [])
        reset_server_caches()
        self.assertEqual(_server._USAGE_REPORT_SWR.peek("dummy"), ("miss", None))
        self.assertEqual(_server._PACK_USAGE_SWR.peek("dummy"), ("miss", None))
        self.assertEqual(_server._SCALING_REPORT_SWR.peek("dummy"), ("miss", None))
        self.assertEqual(_server._PROJECTS_QUOTA_ENRICH_SWR.peek("dummy"), ("miss", None))

    def test_usage_and_packs_singleflight_eliminates_duplicate_pack_compute(self) -> None:
        usage_calls = 0
        pack_calls = 0
        calls_lock = threading.Lock()
        pack_barrier = threading.Event()

        def fake_usage(window="7d", harness_sessions=None, *, provider_quotas=None):
            nonlocal usage_calls
            with calls_lock:
                usage_calls += 1
            time.sleep(0.04)
            return {
                "window": window,
                "summary": {"api_cost_usd": 1.25, "total_tokens": 1000, "active_threads": 1, "total_threads": 2},
                "by_model": [],
                "daily_trend": [],
                "provider_quotas": {},
            }

        def fake_packs(window="7d", project_id=None, **kwargs):
            nonlocal pack_calls
            with calls_lock:
                pack_calls += 1
            pack_barrier.set()
            time.sleep(0.06)
            return {
                "window": window,
                "project_id": project_id,
                "packs": [],
                "projects": [],
                "summary": {"run_count": 3, "api_cost_usd": 0.42},
            }

        with (
            mock.patch.object(_server, "_compute_usage_report", side_effect=fake_usage),
            mock.patch.object(_server, "_compute_pack_usage_analytics", side_effect=fake_packs),
            mock.patch.object(_server, "_compute_spend_guard_stale", return_value={"ok": True, "cloud_usage": {}}),
        ):
            # Fire 4 parallel /api/usage?window=7d + 4 parallel /api/usage/packs?window=7d
            # simulating a simultaneous Usage tab load under burst concurrency.
            paths = ["/api/usage?window=7d"] * 4 + ["/api/usage/packs?window=7d"] * 4
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(self._get_json, paths))

            for status, payload, _dt in results:
                self.assertEqual(status, 200)
                self.assertEqual(payload["window"], "7d")

            self.assertEqual(usage_calls, 1, "concurrent /api/usage calls must singleflight to 1 compute")
            self.assertEqual(
                pack_calls,
                1,
                "parallel /api/usage + /api/usage/packs must share SWR cache and compute once",
            )

            # Warm follow-up hits must stay well under 250ms and do zero compute
            st1, _p1, dt1 = self._get_json("/api/usage?window=7d")
            st2, _p2, dt2 = self._get_json("/api/usage/packs?window=7d")
            self.assertEqual(st1, 200)
            self.assertEqual(st2, 200)
            self.assertLess(dt1, 0.25)
            self.assertLess(dt2, 0.25)
            self.assertEqual(usage_calls, 1)
            self.assertEqual(pack_calls, 1)

            # Different query params (24h / days=30 / project_id) use distinct keys
            st3, p3, _ = self._get_json("/api/usage?window=24h")
            self.assertEqual(st3, 200)
            self.assertEqual(p3["window"], "24h")
            self.assertEqual(usage_calls, 2)

            st4, p4, _ = self._get_json("/api/usage?days=30&scope=pack&project_id=proj_1")
            self.assertEqual(st4, 200)
            self.assertEqual(p4["window"], "30d")
            self.assertEqual(usage_calls, 3)

    def test_fleet_snapshot_swr_singleflight_and_invalidation(self) -> None:
        compute_calls = 0
        lock = threading.Lock()
        clock = _FakeClock(500.0)

        def fake_sessions():
            with lock:
                nonlocal compute_calls
                compute_calls += 1
            time.sleep(0.04)
            return [{"id": "s1", "status": "running", "tier": "beta"}]

        with tempfile.TemporaryDirectory() as td:
            pol_path = pathlib.Path(td) / "policy.json"
            aud_path = pathlib.Path(td) / "audit.jsonl"
            svc = _fleet_planner.FleetPlannerService(
                policy_path=pol_path,
                audit_path=aud_path,
                adapters={
                    "list_sessions": fake_sessions,
                    "get_spend_guard": lambda: {"ok": True},
                    "load_projects_state": lambda: {"projects": []},
                    "is_basalt_online": lambda: True,
                },
            )
            svc._snapshot_swr._clock = clock

            # 6 concurrent cold callers coalesce into 1 snapshot computation
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                snaps = list(pool.map(lambda _: svc.get_snapshot(), range(6)))
            self.assertEqual(len(snaps), 6)
            self.assertEqual(compute_calls, 1)

            # Fresh hit within 15s -> zero compute
            clock.advance(10.0)
            svc.get_snapshot()
            self.assertEqual(compute_calls, 1)

            # Stale hit (15s..120s) -> returns stale immediately & refreshes once in background
            clock.advance(10.0)  # age = 20s
            t0 = time.monotonic()
            stale_snap = svc.get_snapshot()
            self.assertLess(time.monotonic() - t0, 0.25)
            self.assertIsInstance(stale_snap, dict)
            deadline = time.monotonic() + 2.0
            while compute_calls < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(compute_calls, 2)

            # Policy update invalidates snapshot cache
            svc.update_policy({"basalt_pup_cap": 3})
            svc.get_snapshot()
            self.assertEqual(compute_calls, 3)

    def test_fleet_snapshot_refreshes_immediately_when_sessions_sig_changes(self) -> None:
        clock = _FakeClock(600.0)
        sig_state = {"gen": 1}
        active_sessions = [[{"id": "s1", "status": "running", "tier": "pup", "model": "local-basalt"}]]
        compute_calls = 0

        def list_sessions():
            nonlocal compute_calls
            compute_calls += 1
            return list(active_sessions[0])

        with tempfile.TemporaryDirectory() as td:
            svc = _fleet_planner.FleetPlannerService(
                policy_path=pathlib.Path(td) / "policy.json",
                audit_path=pathlib.Path(td) / "audit.jsonl",
                adapters={
                    "list_sessions": list_sessions,
                    "get_spend_guard": lambda: {"ok": True},
                    "load_projects_state": lambda: {"projects": []},
                    "is_basalt_online": lambda: True,
                    "sessions_sig": lambda: sig_state["gen"],
                },
            )
            svc._snapshot_swr._clock = clock

            snap1 = svc.get_snapshot()
            self.assertEqual(compute_calls, 1)
            self.assertEqual(snap1["seats"]["total"], 1)

            # Steady sessions_sig -> served from fresh SWR cache (zero compute)
            clock.advance(5.0)
            svc.get_snapshot()
            self.assertEqual(compute_calls, 1)

            # Worker starts -> sessions_sig bumps -> immediate fresh compute
            active_sessions[0].append({"id": "s2", "status": "running", "tier": "pup", "model": "local-basalt"})
            sig_state["gen"] += 1
            snap2 = svc.get_snapshot()
            self.assertEqual(compute_calls, 2)
            self.assertEqual(snap2["seats"]["total"], 2)

    def test_demo_scaling_route_honors_limit_param(self) -> None:
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, payload, _dt = self._get_json("/api/usage/scaling?window=30d&limit=10")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["timeline_limit"], 10)
        self.assertEqual(payload["timeline_count"], 10)
        self.assertTrue(payload["timeline_downsampled"])
        self.assertGreater(payload["timeline_total"], 10)

    def test_api_usage_scaling_http_swr_limit_and_size_budget(self) -> None:
        build_calls = 0
        lock = threading.Lock()
        orig_build = _scaling_telemetry.build_scaling_report

        def wrapped_build(*args, **kwargs):
            nonlocal build_calls
            with lock:
                build_calls += 1
            time.sleep(0.04)
            return orig_build(*args, **kwargs)

        with mock.patch.object(_scaling_telemetry, "build_scaling_report", side_effect=wrapped_build):
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                res = list(pool.map(lambda _: self._get_json("/api/usage/scaling?window=7d&limit=60"), range(6)))
            self.assertEqual(build_calls, 1)
            for status, payload, _dt in res:
                self.assertEqual(status, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["timeline_limit"], 60)
                self.assertLess(len(json.dumps(payload).encode("utf-8")), 100 * 1024)

            # Warm follow-up stays <250ms with zero recompute
            status, _p, dt = self._get_json("/api/usage/scaling?window=7d&limit=60")
            self.assertEqual(status, 200)
            self.assertLess(dt, 0.25)
            self.assertEqual(build_calls, 1)

    def test_enrich_projects_with_quotas_5s_swr(self) -> None:
        calls = 0

        def fake_quota_ctx(spend_guard=None):
            nonlocal calls
            calls += 1
            return {}, {"ok": True}, {}

        st_proj = {"projects": [{"id": "p1", "name": "Demo", "updated_at": "2026-12-21T00:00:00Z"}], "thread_projects": {}}
        with (
            mock.patch.object(_server, "_build_pack_quota_context", side_effect=fake_quota_ctx),
            mock.patch.object(_server._projects, "enrich_projects", side_effect=lambda st, *_a, **_kw: list(st.get("projects") or [])),
        ):
            r1 = _server._enrich_projects_with_quotas(st_proj, sessions=[])
            r2 = _server._enrich_projects_with_quotas(st_proj, sessions=[])
            self.assertEqual(calls, 1)
            self.assertEqual(r1[0]["id"], "p1")
            self.assertEqual(r2[0]["id"], "p1")

            # Mutated project state changes cache key immediately
            st_proj_v2 = {"projects": [{"id": "p1", "name": "Demo", "updated_at": "2026-12-21T00:05:00Z"}], "thread_projects": {}}
            _server._enrich_projects_with_quotas(st_proj_v2, sessions=[])
            self.assertEqual(calls, 2)


class TestUsageFrontendGuardsAndSkeleton(unittest.TestCase):
    """Verify Usage tab AbortController/monotonic guards, loading skeleton & file hygiene."""

    def test_index_html_has_usage_skeleton_and_monotonic_loaders(self) -> None:
        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="usageLoadingSkeleton"', html)
        self.assertIn(".usage-loading-skeleton", html)
        self.assertIn("const packAnalyticsLoader = uxCreateMonotonicLoader(", html)
        self.assertIn("const usageFleetLoader = uxCreateMonotonicLoader(", html)
        self.assertIn("function setUsageColdSkeleton(", html)

    def test_scaling_charts_refresh_aborts_stale_window_switches_under_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        js_path = (WOLFEDEN_DIR / "js" / "scaling-charts.js").as_posix()
        script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(js_path)}, "utf8");
const pending = [];
const abortedSignals = [];
let renderedHtml = "";
const fakeContainer = {{
  set innerHTML(v) {{ renderedHtml = v; }},
  get innerHTML() {{ return renderedHtml; }},
  querySelector() {{ return null; }},
  querySelectorAll() {{ return []; }},
}};
const sandbox = {{
  window: {{}},
  document: {{
    head: {{ appendChild() {{}} }},
    getElementById(id) {{ return id === "usageScalingCard" ? fakeContainer : null; }},
    createElement() {{ return {{}}; }},
  }},
  AbortController,
  Intl,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  console,
  fetch(url, init) {{
    const sig = init && init.signal;
    if (sig) {{
      sig.addEventListener("abort", () => abortedSignals.push(url));
    }}
    return new Promise((resolve, reject) => {{
      pending.push({{ url, sig, resolve, reject }});
    }});
  }},
}};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(code, sandbox);

(async () => {{
  const sc = sandbox.WolfeDenScalingCharts;
  const p24 = sc.refresh("24h");
  const p7 = sc.refresh("7d");
  const p30 = sc.refresh("30d");

  if (abortedSignals.length !== 2) {{
    throw new Error("Expected 2 aborted signals, got " + abortedSignals.length);
  }}
  if (!abortedSignals[0].includes("window=24h") || !abortedSignals[1].includes("window=7d")) {{
    throw new Error("Unexpected aborted URLs: " + JSON.stringify(abortedSignals));
  }}

  // Resolve 30d first, then resolve stale 24h late to prove stale response never overwrites
  const makeResp = (win) => ({{
    ok: true,
    json: async () => ({{
      ok: true,
      window: win,
      generated_at: "2026-12-21T12:00:00Z",
      basalt_online: true,
      latest: {{ kv_hit_rate_pct: 90, decode_tok_s: 55 }},
      timeline: [{{ ts: "2026-12-21T12:00:00Z", kv_hit_rate_pct: 90, decode_tok_s: 55 }}],
      timeline_total: 1000,
      timeline_downsampled: true,
      ring_buffer_max: 2000,
      concurrency_buckets: {{ basalt_slots: [], total_fleet: [], ceilings: {{}}, knees: {{}} }},
    }}),
  }});

  pending[2].resolve(makeResp("30d"));
  await p30;
  pending[0].resolve(makeResp("24h"));
  pending[1].resolve(makeResp("7d"));
  await Promise.all([p24, p7]);

  if (!renderedHtml.includes("(30d window)")) {{
    throw new Error("Expected final rendered window to stay 30d, got: " + renderedHtml.slice(0, 300));
  }}
  if (!renderedHtml.includes("1 pts from 1000 samples")) {{
    throw new Error("Expected downsampled footer text in rendered HTML");
  }}
  console.log("OK");
}})().catch((e) => {{
  console.error(e);
  process.exit(1);
}});
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("OK", proc.stdout)

    def test_modified_files_utf8_no_bom_lf_only(self) -> None:
        for rel in (
            "packages/wolfeden/swr_cache.py",
            "packages/wolfeden/scaling_telemetry.py",
            "packages/wolfeden/fleet_planner.py",
            "packages/wolfeden/server.py",
            "packages/wolfeden/js/scaling-charts.js",
            "packages/wolfeden/index.html",
            "tests/_isolation.py",
            "tests/test_perf_fat6_usage_fleet_swr.py",
        ):
            raw = (REPO_ROOT / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {rel}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {rel}")


if __name__ == "__main__":
    unittest.main()
