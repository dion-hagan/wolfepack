"""Hermetic unit, HTTP API, Node.js, and hygiene tests for wp-dcu.2
(Fleet Scaling & KV Thrash Telemetry interactive SVG line charts).

Strictly hermetic (Standing Rule #7): zero live ``~/.wolfepack`` mutation and
zero live network calls to port 8085.
"""
from __future__ import annotations

import datetime
import http.client
import http.server
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
SCALING_PY = WOLFEDEN_DIR / "scaling_telemetry.py"
SCALING_JS = WOLFEDEN_DIR / "js" / "scaling-charts.js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import (  # noqa: E402
    install_test_sandbox,
    is_under_live_home_state,
    reset_server_caches,
)

install_test_sandbox()

import scaling_telemetry as _st  # noqa: E402
import server as _server  # noqa: E402


NOW = datetime.datetime(2026, 12, 20, 15, 30, 0, tzinfo=datetime.timezone.utc)


def _iso(offset_s: float) -> str:
    return _st.format_iso_utc(NOW + datetime.timedelta(seconds=offset_s))


class TestSandboxAndBasaltPolling(unittest.TestCase):
    """Verify sandbox isolation, Basalt payload parsing, deltas & offline degradation."""

    def test_sandbox_redirects_telemetry_path_and_disables_live_poll(self):
        self.assertFalse(is_under_live_home_state(_st.default_telemetry_path()))
        self.assertFalse(_st._LIVE_BASALT_POLL_ENABLED)

    def test_online_basalt_parsing_and_counter_deltas_with_reset(self):
        with tempfile.TemporaryDirectory() as td:
            ring_path = pathlib.Path(td) / "scaling.jsonl"
            sessions = [
                {"id": "s1", "status": "running", "provider_id": "local-basalt", "model": "local-basalt"},
                {"id": "s2", "status": "running", "resolved_model": "basalt/qwen4-35b-a3b"},
                {"id": "s3", "status": "running", "provider_id": "antigravity", "model": "antigravity-pro"},
                {"id": "s4", "status": "running", "provider_id": "claude", "model": "claude-opus"},
                {"id": "s5", "status": "done", "provider_id": "local-basalt", "model": "local-basalt"},
            ]

            def make_getter(evictions: int, cpu_offload: int, hit_rate: float, tok_s: float, queued: int):
                def _get(url: str, timeout_s: float):
                    self.assertLessEqual(timeout_s, _st.MAX_POLL_TIMEOUT_S)
                    if url.endswith("/v1/status"):
                        payload = {
                            "requests": [
                                {"hit_rate": hit_rate, "decode_tok_s": tok_s, "state": "running"},
                                {"hit_rate": hit_rate - 0.04, "decode_tok_s": tok_s - 4.0, "state": "running"},
                            ],
                            "live": {"queued": queued, "preempted": 1 if queued else 0},
                            "conversation": {"evictions": evictions},
                            "gaps": {"counts": {"cpu_offload": cpu_offload}},
                            "machine": {
                                "gpu": {"vram_used_mib": 24576, "vram_total_mib": 32607},
                                "ram": {"used_gib": 42.5, "total_gib": 128.0},
                            },
                        }
                        return 200, json.dumps(payload)
                    if url.endswith("/metrics"):
                        return 200, "# TYPE basalt_decode_tok_s gauge\nbasalt_decode_tok_s 48.0\n"
                    if url.endswith("/slots"):
                        return 200, json.dumps([{"id": 0, "is_processing": True}, {"id": 1, "is_processing": True}])
                    return 404, ""
                return _get

            # Sample 1: baseline counters -> deltas start at 0
            s1 = _st.collect_sample(
                sessions=sessions,
                http_get=make_getter(10, 2, 0.90, 56.0, 0),
                path=ring_path,
                now=NOW - datetime.timedelta(minutes=10),
            )
            self.assertTrue(s1["basalt_online"])
            self.assertTrue(s1["ts"].endswith("Z"))
            self.assertAlmostEqual(s1["kv_hit_rate_pct"], 88.0, places=1)
            self.assertAlmostEqual(s1["decode_tok_s"], 54.0, places=1)
            self.assertEqual(s1["evictions_delta"], 0)
            self.assertEqual(s1["cpu_offload_delta"], 0)
            self.assertEqual(s1["queued_or_preempted"], 0)
            self.assertEqual(s1["vram_used_mib"], 24576.0)
            self.assertEqual(s1["vram_total_mib"], 32607.0)
            self.assertEqual(s1["ram_used_gib"], 42.5)
            self.assertEqual(s1["ram_total_gib"], 128.0)
            self.assertEqual(s1["active_basalt_agents"], 2)
            self.assertEqual(s1["active_cloud_helium_agents"], 2)
            self.assertEqual(s1["active_total_agents"], 4)

            # Sample 2: evictions 10 -> 15 (+5), cpu_offload 2 -> 4 (+2), queued=2 + preempted=1 = 3
            s2 = _st.collect_sample(
                sessions=sessions,
                http_get=make_getter(15, 4, 0.68, 32.0, 2),
                path=ring_path,
                now=NOW - datetime.timedelta(minutes=5),
            )
            self.assertEqual(s2["evictions_delta"], 5)
            self.assertEqual(s2["cpu_offload_delta"], 2)
            self.assertEqual(s2["queued_or_preempted"], 3)

            # Sample 3: Basalt restarted -> counter reset from 15 -> 2 yields delta 2 (never negative)
            s3 = _st.collect_sample(
                sessions=sessions,
                http_get=make_getter(2, 1, 0.92, 60.0, 0),
                path=ring_path,
                now=NOW,
            )
            self.assertEqual(s3["evictions_delta"], 2)
            self.assertEqual(s3["cpu_offload_delta"], 1)

    def test_prometheus_metrics_and_slots_fallback_parsing(self):
        prom_text = """
# HELP basalt_kv_cache_hits_total KV hits
basalt_kv_cache_hits_total{slot="0"} 80
basalt_kv_cache_misses_total{slot="0"} 20
basalt_kv_evictions_total 7
basalt_cpu_offload_total 3
basalt_requests_waiting 2
basalt_decode_tokens_per_second 49.5
basalt_gpu_vram_used_mib 21000
basalt_gpu_vram_total_mib 32607
basalt_ram_used_gib 38.4
basalt_ram_total_gib 128.0
"""
        parsed = _st.parse_basalt_payloads(
            status_json={},
            metrics_text=prom_text,
            slots_json={"slots": [{"is_processing": True, "timings": {"predicted_per_second": 49.5}}]},
        )
        self.assertEqual(parsed["kv_hit_rate_pct"], 80.0)
        self.assertEqual(parsed["evictions_total"], 7)
        self.assertEqual(parsed["cpu_offload_total"], 3)
        self.assertEqual(parsed["queued_or_preempted"], 2)
        self.assertEqual(parsed["decode_tok_s"], 49.5)
        self.assertEqual(parsed["vram_used_mib"], 21000.0)
        self.assertEqual(parsed["ram_used_gib"], 38.4)
        self.assertEqual(parsed["basalt_busy_slots"], 1)

    def test_offline_basalt_graceful_degraded_fallback_is_fast(self):
        calls = []

        def _failing_get(url: str, timeout_s: float):
            calls.append((url, timeout_s))
            raise ConnectionRefusedError("connection refused")

        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as td:
            sample = _st.collect_sample(
                sessions=[{"id": "c1", "status": "running", "provider_id": "claude", "model": "claude-opus"}],
                http_get=_failing_get,
                path=pathlib.Path(td) / "ring.jsonl",
                now=NOW,
            )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        # Short-circuits on first unreachable endpoint instead of stalling on 3 retries
        self.assertEqual(len(calls), 1)
        self.assertFalse(sample["basalt_online"])
        self.assertTrue(sample["basalt_error"])
        self.assertIsNone(sample["kv_hit_rate_pct"])
        self.assertEqual(sample["active_basalt_agents"], 0)
        self.assertEqual(sample["active_cloud_helium_agents"], 1)
        self.assertEqual(sample["active_total_agents"], 1)

    def test_real_ephemeral_mock_basalt_http_server(self):
        class _FakeBasaltHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/v1/status":
                    body = json.dumps({
                        "live": {"kv": {"hit_rate": 0.875}, "decode_tok_s": 58.3},
                        "conversation": {"evictions": 4},
                        "gaps": {"counts": {"cpu_offload": 1}},
                        "machine": {
                            "gpu": {"vram_used_mib": 20000, "vram_total_mib": 32607},
                            "ram": {"used_gib": 36.0, "total_gib": 128.0},
                        },
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/metrics":
                    body = b"basalt_kv_evictions_total 4\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/slots":
                    body = json.dumps([{"id": 0, "is_processing": True}]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeBasaltHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            with mock.patch.object(_st, "_LIVE_BASALT_POLL_ENABLED", True):
                polled = _st.poll_basalt_endpoints(basalt_url=url, timeout_s=1.0)
            self.assertTrue(polled["basalt_online"])
            self.assertEqual(polled["metrics"]["kv_hit_rate_pct"], 87.5)
            self.assertEqual(polled["metrics"]["decode_tok_s"], 58.3)
            self.assertEqual(polled["metrics"]["evictions_total"], 4)
            self.assertEqual(polled["metrics"]["cpu_offload_total"], 1)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)


class TestRingBufferAndWindowFiltering(unittest.TestCase):
    """Verify bounded ring-buffer rotation and 24h / 7d / 30d / all filtering."""

    def test_ring_buffer_rotates_at_cap_and_filters_windows(self):
        with tempfile.TemporaryDirectory() as td:
            ring_path = pathlib.Path(td) / "scaling.jsonl"
            cap = 10
            # Write 15 samples spanning 10 days -> rotates to newest 10 samples
            offsets_hours = [-240, -216, -192, -180, -170, -160, -100, -72, -48, -30, -20, -12, -6, -2, 0]
            for i, hr in enumerate(offsets_hours):
                _st.append_sample(
                    {
                        "ts": _iso(hr * 3600),
                        "basalt_online": True,
                        "kv_hit_rate_pct": 80.0 + i,
                        "evictions_total": i,
                        "cpu_offload_total": 0,
                        "decode_tok_s": 50.0,
                        "active_basalt_agents": 1,
                        "active_cloud_helium_agents": 1,
                        "active_total_agents": 2,
                    },
                    path=ring_path,
                    max_samples=cap,
                )

            raw_bytes = ring_path.read_bytes()
            self.assertNotIn(b"\r\n", raw_bytes)
            all_rows = _st.load_samples(path=ring_path, window="all", now=NOW, max_samples=cap)
            self.assertEqual(len(all_rows), cap)
            # Oldest 5 were rotated out; first retained is index 5 (-160h -> kv 85.0)
            self.assertEqual(all_rows[0]["kv_hit_rate_pct"], 85.0)
            self.assertEqual(all_rows[-1]["kv_hit_rate_pct"], 94.0)

            rows_24h = _st.load_samples(path=ring_path, window="24h", now=NOW, max_samples=cap)
            self.assertEqual(len(rows_24h), 5)  # -20h, -12h, -6h, -2h, 0h

            rows_7d = _st.load_samples(path=ring_path, window="7d", now=NOW, max_samples=cap)
            self.assertEqual(len(rows_7d), 10)  # -160h is inside 168h (7d)


class TestConcurrencyBucketsAndKneeDetection(unittest.TestCase):
    """Verify fast meta.json-only interval overlap bucketing and knee detection."""

    def _write_meta(self, runs_dir: pathlib.Path, run_id: str, payload: dict):
        (runs_dir / f"{run_id}.meta.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_compute_peak_overlaps_exact_math(self):
        # A=[0,10], B=[2,8], C=[4,6], D=[12,15] -> peaks: A=3, B=3, C=3, D=1
        peaks = _st.compute_peak_overlaps([(0, 10), (2, 8), (4, 6), (12, 15)])
        self.assertEqual(peaks, [3, 3, 3, 1])

    def test_basalt_and_fleet_buckets_knee_detection_and_zero_jsonl_reads(self):
        with tempfile.TemporaryDirectory() as td:
            rdir = pathlib.Path(td)

            # Group 1 (t = -4000..-3900): 1 solo Basalt run (done, 60 tok/s) -> Basalt bucket "1", Fleet "1..2"
            self._write_meta(rdir, "r_b1_1", {
                "run_id": "r_b1_1", "provider_id": "local-basalt", "model": "local-basalt",
                "status": "done", "started_at": _iso(-4000), "finished_at": _iso(-3900),
                "tok_per_sec": 60.0,
            })
            # Place a bogus .events.jsonl next to it and verify scan_meta_runs NEVER opens it!
            events_sentinel = rdir / "r_b1_1.events.jsonl"
            events_sentinel.write_text("NOT VALID JSON SHOULD NEVER BE OPENED\n", encoding="utf-8")

            # Group 2 (t = -3000..-2900): 2 overlapping Basalt runs (both done, 56 tok/s) -> Basalt "2", Fleet "1..2"
            for i in range(2):
                self._write_meta(rdir, f"r_b2_{i}", {
                    "run_id": f"r_b2_{i}", "resolved_model": "basalt/qwen4-35b-a3b",
                    "status": "done", "started_at": _iso(-3000), "finished_at": _iso(-2900),
                    "stats": {"tok_per_sec": 56.0},
                })

            # Group 3 (t = -2000..-1900): 5 overlapping Basalt runs + 6 Cloud runs = 11 total fleet!
            # Basalt -> bucket "5": 2 done, 1 failed, 1 stopped, 1 blocked + 1 hit_max_turns -> 40% failed+stopped & 30 tok/s (-50% drop!)
            basalt_specs = [
                ("done", None, 30.0),
                ("done", None, 32.0),
                ("failed", "error_max_turns", 28.0),
                ("stopped", None, 29.0),
                ("blocked", None, 31.0),
            ]
            for i, (st, sr, tps) in enumerate(basalt_specs):
                meta = {
                    "run_id": f"r_b5_{i}", "provider_id": "local-basalt", "model": "local-basalt",
                    "status": st, "started_at": _iso(-2000), "finished_at": _iso(-1900),
                    "tok_per_sec": tps,
                }
                if sr:
                    meta["stop_reason"] = sr
                self._write_meta(rdir, f"r_b5_{i}", meta)

            for i in range(6):
                self._write_meta(rdir, f"r_cloud_{i}", {
                    "run_id": f"r_cloud_{i}", "provider_id": "openrouter", "model": "glm-pro",
                    "status": "failed" if i < 2 else "done",
                    "started_at": _iso(-2000), "finished_at": _iso(-1900),
                    "tok_per_sec": 40.0,
                })

            # Old run outside 24h window -> excluded in 24h, included in 7d
            self._write_meta(rdir, "r_old", {
                "run_id": "r_old", "provider_id": "local-basalt", "model": "local-basalt",
                "status": "done", "started_at": _iso(-48 * 3600), "finished_at": _iso(-48 * 3600 + 60),
                "tok_per_sec": 62.0,
            })

            orig_open = pathlib.Path.open
            opened_paths = []

            def _spy_open(self_path, *args, **kwargs):
                opened_paths.append(str(self_path))
                return orig_open(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "open", _spy_open):
                res_24h = _st.compute_concurrency_buckets([rdir], window="24h", now=NOW)

            # Verify zero .events.jsonl reads
            self.assertFalse(any(p.endswith(".events.jsonl") for p in opened_paths))

            self.assertEqual(res_24h["total_runs_analyzed"], 14)
            self.assertEqual(res_24h["basalt_runs_analyzed"], 8)

            b_map = {b["label"]: b for b in res_24h["basalt_slots"]}
            self.assertEqual(list(b_map.keys()), ["1", "2", "3", "4", "5", "6+"])
            self.assertEqual(b_map["1"]["runs"], 1)
            self.assertEqual(b_map["1"]["done_pct"], 100.0)
            self.assertEqual(b_map["1"]["median_tok_s"], 60.0)
            self.assertIsNone(b_map["1"]["knee_annotation"])

            self.assertEqual(b_map["2"]["runs"], 2)
            self.assertEqual(b_map["2"]["done_pct"], 100.0)
            self.assertIsNone(b_map["2"]["knee_annotation"])

            self.assertEqual(b_map["5"]["runs"], 5)
            self.assertEqual(b_map["5"]["done_pct"], 40.0)
            self.assertEqual(b_map["5"]["failed_pct"], 20.0)
            self.assertEqual(b_map["5"]["stopped_pct"], 20.0)
            self.assertEqual(b_map["5"]["failed_stopped_pct"], 40.0)
            self.assertEqual(b_map["5"]["blocked_pct"], 20.0)
            self.assertEqual(b_map["5"]["hit_max_turns_pct"], 20.0)
            self.assertEqual(b_map["5"]["median_tok_s"], 30.0)
            self.assertIsNotNone(b_map["5"]["knee_annotation"])
            self.assertIn("failure redline", b_map["5"]["knee_annotation"])
            self.assertIn("tok/s drop", b_map["5"]["knee_annotation"])
            self.assertEqual(res_24h["knees"]["basalt_slots"]["bucket_label"], "5")

            f_map = {b["label"]: b for b in res_24h["total_fleet"]}
            self.assertEqual(
                list(f_map.keys()),
                ["1..2", "3..4", "5..6", "7..8", "9..10", "11..14", "15..20", "20+"],
            )
            self.assertEqual(f_map["1..2"]["runs"], 3)
            self.assertEqual(f_map["11..14"]["runs"], 11)
            # 11 runs: 4 failed+stopped (1 basalt failed, 1 basalt stopped, 2 cloud failed) = 36.4% -> knee!
            self.assertAlmostEqual(f_map["11..14"]["failed_stopped_pct"], 36.4, places=1)
            self.assertIsNotNone(f_map["11..14"]["knee_annotation"])
            self.assertEqual(res_24h["knees"]["total_fleet"]["bucket_label"], "11..14")

            # 7d window includes r_old -> 15 total runs, 9 basalt runs
            res_7d = _st.compute_concurrency_buckets([rdir], window="7d", now=NOW)
            self.assertEqual(res_7d["total_runs_analyzed"], 15)
            self.assertEqual(res_7d["basalt_runs_analyzed"], 9)

    def test_wall_clock_duration_never_fakes_decode_tok_s(self):
        # M1 regression: total run wall-clock duration_s includes human idle time
        # and must NEVER be converted into a fake decode tok/s rate.
        self.assertIsNone(_st._extract_meta_tok_s({"duration_s": 8000, "output_tokens": 400}))
        self.assertIsNone(
            _st._extract_meta_tok_s({"duration_s": 1200, "usage": {"usage": {"output_tokens": 600, "speed": "standard"}}})
        )
        # Explicit generation-only duration or explicit tok_per_sec IS honored.
        self.assertEqual(_st._extract_meta_tok_s({"gen_duration_s": 10.0, "output_tokens": 500}), 50.0)
        self.assertEqual(_st._extract_meta_tok_s({"stats": {"tok_per_sec": 44.2}}), 44.2)

    def test_nested_hit_max_turns_and_partial_separate_from_failed_stopped(self):
        # M2 + M3 regressions: nested usage.hit_max_turns / usage.usage.hit_max_turns /
        # usage.subtype == "error_max_turns" must all be counted, and status="partial"
        # must NOT inflate failed_stopped_pct or falsely trip the redline knee.
        with tempfile.TemporaryDirectory() as td:
            rdir = pathlib.Path(td)
            self._write_meta(rdir, "p1", {
                "run_id": "p1", "provider_id": "local-basalt", "status": "partial",
                "started_at": _iso(-500), "finished_at": _iso(-400),
                "usage": {"hit_max_turns": True},
            })
            self._write_meta(rdir, "p2", {
                "run_id": "p2", "provider_id": "local-basalt", "status": "partial",
                "started_at": _iso(-500), "finished_at": _iso(-400),
                "usage": {"usage": {"hit_max_turns": True}},
            })
            self._write_meta(rdir, "p3", {
                "run_id": "p3", "provider_id": "local-basalt", "status": "partial",
                "started_at": _iso(-500), "finished_at": _iso(-400),
                "usage": {"subtype": "error_max_turns"},
            })
            self._write_meta(rdir, "d1", {
                "run_id": "d1", "provider_id": "local-basalt", "status": "done",
                "started_at": _iso(-500), "finished_at": _iso(-400),
            })

            res = _st.compute_concurrency_buckets([rdir], window="24h", now=NOW)
            b4 = {b["label"]: b for b in res["basalt_slots"]}["4"]
            self.assertEqual(b4["runs"], 4)
            self.assertEqual(b4["done_pct"], 25.0)
            self.assertEqual(b4["partial_count"], 3)
            self.assertEqual(b4["partial_pct"], 75.0)
            self.assertEqual(b4["hit_max_turns_count"], 3)
            self.assertEqual(b4["hit_max_turns_pct"], 75.0)
            self.assertEqual(b4["failed_stopped_pct"], 0.0)
            self.assertIsNone(b4["knee_annotation"])

    def test_buckets_signature_cache_skips_redundant_meta_reads_and_caps_stale_running(self):
        # M4 + N2 regressions: repeated calls with unchanged meta dir signature reuse
        # the cached buckets without re-reading JSON, and a stale ghost `running` meta
        # (>1h without updates) is capped at updated_at rather than stretching to NOW.
        _st.reset_scaling_telemetry_state()
        with tempfile.TemporaryDirectory() as td:
            rdir = pathlib.Path(td)
            # Ghost running meta from 5 hours ago (updated 4.5h ago)
            self._write_meta(rdir, "ghost_run", {
                "run_id": "ghost_run", "provider_id": "local-basalt", "status": "running",
                "started_at": _iso(-5 * 3600), "updated_at": _iso(-4.5 * 3600),
            })
            # Recent completed run 10 minutes ago -> must NOT overlap ghost_run!
            self._write_meta(rdir, "recent_run", {
                "run_id": "recent_run", "provider_id": "local-basalt", "status": "done",
                "started_at": _iso(-600), "finished_at": _iso(-500),
            })

            with mock.patch.object(_st, "scan_meta_runs", wraps=_st.scan_meta_runs) as spy_scan:
                res1 = _st.compute_concurrency_buckets([rdir], window="24h", now=NOW)
                res2 = _st.compute_concurrency_buckets([rdir], window="24h", now=NOW)
                self.assertEqual(spy_scan.call_count, 1)

            b_map = {b["label"]: b for b in res1["basalt_slots"]}
            # Both runs had peak concurrency 1 (ghost_run did not stretch into recent_run)
            self.assertEqual(b_map["1"]["runs"], 2)
            self.assertEqual(b_map["2"]["runs"], 0)
            self.assertEqual(res1, res2)

            # Adding a new meta file invalidates the signature cache automatically.
            self._write_meta(rdir, "recent_run_2", {
                "run_id": "recent_run_2", "provider_id": "local-basalt", "status": "done",
                "started_at": _iso(-600), "finished_at": _iso(-500),
            })
            res3 = _st.compute_concurrency_buckets([rdir], window="24h", now=NOW)
            b_map3 = {b["label"]: b for b in res3["basalt_slots"]}
            self.assertEqual(b_map3["2"]["runs"], 2)


class TestScalingHttpRouteAndStaticJs(unittest.TestCase):
    """Real ephemeral-port WolfeDenServer HTTP checks for /api/usage/scaling & /js/scaling-charts.js."""

    @classmethod
    def setUpClass(cls):
        reset_server_caches()
        cls._log_patch = mock.patch.object(_server.WolfeDenHandler, "log_message", return_value=None)
        cls._log_patch.start()
        cls.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        cls._thread.join(timeout=5)
        cls._log_patch.stop()
        reset_server_caches()

    def _get(self, path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, resp.getheader("Content-Type") or "", resp.getheader("Cache-Control") or "", body
        finally:
            conn.close()

    def test_api_usage_scaling_returns_schema_and_stays_fast(self):
        for win in ("24h", "7d", "30d", "all"):
            with self.subTest(window=win):
                t0 = time.monotonic()
                status, ctype, _cc, body = self._get(f"/api/usage/scaling?window={win}")
                elapsed = time.monotonic() - t0
                self.assertEqual(status, 200)
                self.assertIn("application/json", ctype)
                self.assertLess(elapsed, 1.5)
                data = json.loads(body.decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["window"], win)
                self.assertTrue(data["generated_at"].endswith("Z"))
                self.assertIn("basalt_online", data)
                self.assertFalse(data["basalt_online"])
                self.assertIsInstance(data["timeline"], list)
                self.assertGreaterEqual(len(data["timeline"]), 1)
                self.assertIn("basalt_slots", data["concurrency_buckets"])
                self.assertIn("total_fleet", data["concurrency_buckets"])

    def test_api_usage_scaling_demo_mode(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, _ct, _cc, body = self._get("/api/usage/scaling?window=7d")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["basalt_online"])
        self.assertGreaterEqual(len(data["timeline"]), 10)
        self.assertEqual(data["concurrency_buckets"]["knees"]["basalt_slots"]["bucket_label"], "5")

    def test_static_scaling_charts_js_served_via_routes_static(self):
        status, ctype, cache_ctrl, body = self._get("/js/scaling-charts.js")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/javascript; charset=utf-8")
        self.assertIn("no-cache", cache_ctrl)
        self.assertEqual(body, SCALING_JS.read_bytes())

        status, _ct, _cc, html_body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn(b'<script src="/js/scaling-charts.js"></script>', html_body)
        self.assertIn(b'id="usageScalingCard"', html_body)


class TestScalingJsSyntaxAndHelpers(unittest.TestCase):
    """Verify node --check, index.html inline JS, pure helpers, theme vars & file hygiene."""

    def _node(self) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        return node

    def test_files_are_utf8_no_bom_lf_only_and_no_hardcoded_pt_or_cdn(self):
        for path in (SCALING_PY, SCALING_JS):
            with self.subTest(file=path.name):
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has BOM")
                self.assertNotIn(b"\r\n", raw, f"{path.name} has CRLF")
                text = raw.decode("utf-8")
                self.assertNotIn("America/Los_Angeles", text)
                self.assertNotIn("https://cdn", text.lower())
                self.assertNotIn("https://unpkg", text.lower())

    def test_scaling_js_and_index_inline_scripts_pass_node_check(self):
        node = self._node()
        proc = subprocess.run(
            [node, "--check", str(SCALING_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"node --check scaling-charts.js failed:\n{proc.stderr}")

        html = INDEX_HTML.read_text(encoding="utf-8")
        blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html, re.I)
        self.assertGreaterEqual(len(blocks), 1)
        with tempfile.TemporaryDirectory() as td:
            for idx, src in enumerate(blocks):
                tmp_js = pathlib.Path(td) / f"inline_{idx}.js"
                tmp_js.write_text(src, encoding="utf-8", newline="\n")
                p = subprocess.run(
                    [node, "--check", str(tmp_js)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(p.returncode, 0, f"index.html inline script #{idx} failed:\n{p.stderr}")

    def test_scaling_charts_pure_helpers_under_node(self):
        node = self._node()
        js_src = SCALING_JS.read_text(encoding="utf-8")
        demo_payload = _st.build_demo_scaling_report("7d", now=NOW)
        offline_payload = dict(demo_payload, basalt_online=False, basalt_error="refused")

        harness = (
            js_src
            + "\n;\n"
            + f"const demo = {json.dumps(demo_payload)};\n"
            + f"const offline = {json.dumps(offline_payload)};\n"
            + """
const assert = require("assert");
const sc = globalThis.WolfeDenScalingCharts;
assert.ok(sc, "WolfeDenScalingCharts exported");

// XSS escaping
assert.strictEqual(sc.esc('<img src=x onerror="alert(1)">'), "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;");

// Local TZ formatter uses Intl.DateTimeFormat and produces non-empty string
const fmt = sc.formatLocalTimestamp("2026-12-20T15:30:00Z");
assert.ok(typeof fmt === "string" && fmt.length > 6, "formatted timestamp: " + fmt);

// Chart 1 SVG uses CSS vars and renders paths + spike markers
const tl = sc.buildTimelineSvg(demo.timeline, { window: "7d" });
assert.ok(tl.svg.includes('data-chart="timeline"'));
assert.ok(tl.svg.includes("var(--ok)"));
assert.ok(tl.svg.includes("var(--accent)"));
assert.ok(tl.svg.includes("var(--danger)"));
assert.ok(tl.svg.includes("var(--warn)"));
assert.strictEqual(tl.coords.length, demo.timeline.length);

// Chart 2 SVG renders both Basalt Slots and Total Fleet Agents modes with ceilings & knees
const ccBasalt = sc.buildConcurrencySvg(demo.concurrency_buckets, "basalt_slots");
assert.ok(ccBasalt.svg.includes('data-axis="basalt_slots"'));
assert.ok(ccBasalt.svg.includes("2B/2R Basalt ceiling"));
assert.ok(ccBasalt.svg.includes("KNEE @ 5"));

const ccFleet = sc.buildConcurrencySvg(demo.concurrency_buckets, "total_fleet");
assert.ok(ccFleet.svg.includes('data-axis="total_fleet"'));
assert.ok(ccFleet.svg.includes("10-agent cap"));
assert.ok(ccFleet.svg.includes("KNEE @ 11..14"));

// Card HTML renders offline degraded banner cleanly when basalt_online=false
const cardOff = sc.renderCardHtml(offline, "basalt_slots");
assert.ok(cardOff.html.includes('id="scalingOfflineBanner"'));
assert.ok(cardOff.html.includes("Basalt Offline"));

const cardOn = sc.renderCardHtml(demo, "basalt_slots");
assert.ok(!cardOn.html.includes('id="scalingOfflineBanner"'));
assert.ok(cardOn.html.includes("Basalt Live"));

console.log("OK");
"""
        )
        with tempfile.TemporaryDirectory() as td:
            script = pathlib.Path(td) / "verify_scaling_js.js"
            script.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"Node harness failed:\n{proc.stderr}")
            self.assertEqual(proc.stdout.strip(), "OK")


if __name__ == "__main__":
    unittest.main()
