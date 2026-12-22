"""Hermetic tests for WolfeDen session scan caches, singleflight, and fast thread switching."""

import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _assistant_event(msg_id, model, *, inp=10, out=5, cc=0, cr=0, text="ok", extra=None):
    ev = {
        "type": "assistant",
        "timestamp": "2026-12-19T00:00:00Z",
        "message": {
            "id": msg_id,
            "model": model,
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": {
                "input_tokens": inp,
                "cache_creation_input_tokens": cc,
                "cache_read_input_tokens": cr,
                "output_tokens": out,
            },
        },
    }
    if extra:
        ev.update(extra)
    return ev


def _jsonl(events, trailing_newline=True):
    body = "\n".join(json.dumps(ev) for ev in events)
    return (body + "\n") if trailing_newline else body


class TestHarnessFileCaches(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self._clear_caches()

    def tearDown(self):
        self._clear_caches()
        self._tmp.cleanup()

    def _clear_caches(self):
        with _server._HARNESS_FILE_CACHE_LOCK:
            _server._harness_context_cache.clear()
            _server._harness_actual_model_cache.clear()
            _server._harness_snippet_cache.clear()
        with _server._HARNESS_USAGE_LOCK:
            _server._harness_usage_cache.clear()
            _server._harness_usage_inc_cache.clear()
        with _server._SESSION_ITEMS_CACHE_LOCK:
            _server._SESSION_ITEMS_CACHE.clear()

    def test_context_tokens_cached_and_invalidated_on_growth(self):
        p = self.tmp / "ctx.events.jsonl"
        p.write_text(_jsonl([_assistant_event("m1", "claude-opus", inp=100, out=20)]), encoding="utf-8")

        with mock.patch.object(_server, "_tail_bytes", wraps=_server._tail_bytes) as tail_spy:
            first = _server._harness_context_tokens(p)
            second = _server._harness_context_tokens(p)
            self.assertEqual(first, 120)
            self.assertEqual(second, 120)
            self.assertEqual(tail_spy.call_count, 1)

            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(_assistant_event("m2", "claude-opus", inp=300, out=40)) + "\n")
            third = _server._harness_context_tokens(p)
            self.assertEqual(third, 340)
            self.assertEqual(tail_spy.call_count, 2)

    def test_actual_model_tail_fast_path_and_head_fallback(self):
        p = self.tmp / "model_tail.events.jsonl"
        filler = [{"type": "system", "subtype": "noise", "text": "x" * 2048} for _ in range(180)]
        p.write_text(
            _jsonl(filler + [_assistant_event("m1", "deepseek/deepseek-v4.1-flash")]),
            encoding="utf-8",
        )
        self.assertGreater(p.stat().st_size, _server._HARNESS_ACTUAL_MODEL_TAIL_BYTES)

        with mock.patch.object(pathlib.Path, "read_bytes", side_effect=AssertionError("should not full-read")):
            self.assertEqual(_server._harness_actual_model(p), "deepseek/deepseek-v4.1-flash")
            self.assertEqual(_server._harness_actual_model(p), "deepseek/deepseek-v4.1-flash")

        p2 = self.tmp / "model_head.events.jsonl"
        p2.write_text(
            _jsonl([_assistant_event("m0", "z-ai/glm-5.4")] + filler),
            encoding="utf-8",
        )
        self.assertGreater(p2.stat().st_size, _server._HARNESS_ACTUAL_MODEL_TAIL_BYTES)
        self.assertEqual(_server._harness_actual_model(p2), "z-ai/glm-5.4")

    def test_live_usage_incremental_append_and_truncation_match_fresh_parse(self):
        p = self.tmp / "usage.events.jsonl"
        ev1 = _assistant_event("m1", "deepseek/deepseek-v4.1-flash", inp=100, out=25, cr=50)
        ev2 = _assistant_event("m2", "deepseek/deepseek-v4.1-flash", inp=200, out=30, cc=10)
        ev3 = {
            "type": "result",
            "duration_ms": 2000,
            "duration_api_ms": 1500,
            "eval_count": 60,
            "eval_duration_s": 0.5,
            "usage": {"input_tokens": 500, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 50},
        }
        p.write_text(_jsonl([ev1]), encoding="utf-8")
        u1 = _server._harness_live_usage(p)
        self.assertEqual(u1["input_tokens"], 100)
        self.assertEqual(u1["cache_read_input_tokens"], 50)
        self.assertEqual(u1["output_tokens"], 25)
        # Mutating returned dict must not corrupt cache.
        u1["input_tokens"] = 999999
        self.assertEqual(_server._harness_live_usage(p)["input_tokens"], 100)

        # Append complete line + partial line without trailing newline.
        with p.open("ab") as fh:
            fh.write((json.dumps(ev2) + "\n").encode("utf-8"))
            fh.write(json.dumps(ev3).encode("utf-8"))
        u2_inc = _server._harness_live_usage(p)

        # Compare against fresh full parse with cleared cache.
        with _server._HARNESS_USAGE_LOCK:
            _server._harness_usage_cache.clear()
            _server._harness_usage_inc_cache.clear()
        u2_fresh = _server._harness_live_usage(p)
        self.assertEqual(u2_inc, u2_fresh)
        self.assertAlmostEqual(u2_inc["_timing"]["gen_duration_s"], 0.5)
        self.assertEqual(u2_inc["_timing"]["eval_count"], 60)

        # Append trailing newline and one more assistant message; verify incremental matches.
        ev4 = _assistant_event("m4", "deepseek/deepseek-v4.1-flash", inp=50, out=15)
        with p.open("ab") as fh:
            fh.write(b"\n")
            fh.write((json.dumps(ev4) + "\n").encode("utf-8"))
        # Re-seed incremental state first.
        _server._harness_live_usage(p)
        with _server._HARNESS_USAGE_LOCK:
            inc_state = _server._harness_usage_inc_cache[str(p)]
            self.assertEqual(inc_state["offset"], p.stat().st_size)

        # Truncate file -> must reset cleanly.
        p.write_text(_jsonl([_assistant_event("m9", "claude-opus", inp=7, out=3)]), encoding="utf-8")
        u_trunc = _server._harness_live_usage(p)
        self.assertEqual(u_trunc["input_tokens"], 7)
        self.assertEqual(u_trunc["output_tokens"], 3)

    def test_load_harness_items_cached_incremental_and_non_mutating(self):
        p = self.tmp / "items.events.jsonl"
        p.write_text(_jsonl([{"type": "harness_user", "text": "hello", "timestamp": "2026-12-19T00:00:00Z"}]), encoding="utf-8")
        first = _server._load_harness_items_cached(p)
        self.assertEqual(len(first), 1)
        first.append({"kind": "mutated"})
        second = _server._load_harness_items_cached(p)
        self.assertEqual(len(second), 1)

        with p.open("ab") as fh:
            fh.write((json.dumps(_assistant_event("m1", "claude-opus", text="world")) + "\n").encode("utf-8"))
        third = _server._load_harness_items_cached(p)
        self.assertEqual(len(third), 2)
        self.assertEqual(third[1]["text"], "world")

        # Truncate resets cache.
        p.write_text(_jsonl([{"type": "harness_user", "text": "reset"}]), encoding="utf-8")
        fourth = _server._load_harness_items_cached(p)
        self.assertEqual(len(fourth), 1)
        self.assertEqual(fourth[0]["text"], "reset")


class TestListSessionsSingleflight(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self._saved = {
            "RUNS_DIR": _server.RUNS_DIR,
            "WOLFEDEN_CONFIG_PATH": _server.WOLFEDEN_CONFIG_PATH,
            "PROJECTS_PATH": _projects.PROJECTS_PATH,
            "_SESSIONS_CACHE_TTL_SECONDS": _server._SESSIONS_CACHE_TTL_SECONDS,
        }
        _server.RUNS_DIR = self.tmp / "runs"
        _server.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        _server.WOLFEDEN_CONFIG_PATH = self.tmp / "wolfeden.json"
        _server.WOLFEDEN_CONFIG_PATH.write_text("{}", encoding="utf-8")
        _projects.PROJECTS_PATH = self.tmp / "projects.json"
        _server._SESSIONS_CACHE_TTL_SECONDS = 5.0
        _server._invalidate_sessions_cache()

    def tearDown(self):
        _server.RUNS_DIR = self._saved["RUNS_DIR"]
        _server.WOLFEDEN_CONFIG_PATH = self._saved["WOLFEDEN_CONFIG_PATH"]
        _projects.PROJECTS_PATH = self._saved["PROJECTS_PATH"]
        _server._SESSIONS_CACHE_TTL_SECONDS = self._saved["_SESSIONS_CACHE_TTL_SECONDS"]
        _server._invalidate_sessions_cache()
        self._tmp.cleanup()

    def test_concurrent_cache_miss_runs_uncached_scan_once(self):
        call_count = 0
        count_lock = threading.Lock()
        barrier = threading.Barrier(10)

        def fake_scan():
            nonlocal call_count
            with count_lock:
                call_count += 1
            time.sleep(0.15)
            return [{"id": "harness:one", "status": "done", "updated_at": "2026-12-19T00:00:00Z"}]

        results = []
        res_lock = threading.Lock()

        def worker():
            barrier.wait()
            out = _server._list_sessions()
            with res_lock:
                results.append(out)

        with mock.patch.object(_server, "_list_sessions_uncached", side_effect=fake_scan):
            threads = [threading.Thread(target=worker) for _ in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        self.assertEqual(len(results), 10)
        self.assertEqual(call_count, 1)
        for r in results:
            self.assertEqual(len(r), 1)
            self.assertEqual(r[0]["id"], "harness:one")

    def test_meta_tick_mid_scan_still_caches_but_env_change_does_not(self):
        meta_path = _server.RUNS_DIR / "live-tick.meta.json"
        meta_path.write_text(json.dumps({"run_id": "live-tick", "status": "running"}), encoding="utf-8")
        calls = 0

        def fake_scan_meta_tick():
            nonlocal calls
            calls += 1
            meta_path.write_text(json.dumps({"run_id": "live-tick", "status": "running", "note": "ticked"}), encoding="utf-8")
            return [{"id": "harness:live-tick", "status": "running"}]

        with mock.patch.object(_server, "_list_sessions_uncached", side_effect=fake_scan_meta_tick):
            first = _server._list_sessions()
            second = _server._list_sessions()
        self.assertEqual(calls, 1)
        self.assertEqual(first[0]["id"], "harness:live-tick")
        self.assertEqual(second[0]["id"], "harness:live-tick")

        _server._invalidate_sessions_cache()
        calls_env = 0

        def fake_scan_cfg_change():
            nonlocal calls_env
            calls_env += 1
            if calls_env == 1:
                _server._invalidate_sessions_cache()
            return [{"id": "harness:after-inv", "status": "done"}]

        with mock.patch.object(_server, "_list_sessions_uncached", side_effect=fake_scan_cfg_change):
            _server._list_sessions()
            _server._list_sessions()
        self.assertEqual(calls_env, 2)


class TestHarnessEntryCache(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._orig_all_runs = _server._all_runs_dirs
        _server._all_runs_dirs = lambda: [self.runs_dir]
        with _server._HARNESS_ENTRY_CACHE_LOCK:
            _server._HARNESS_ENTRY_CACHE.clear()

    def tearDown(self):
        _server._all_runs_dirs = self._orig_all_runs
        with _server._HARNESS_ENTRY_CACHE_LOCK:
            _server._HARNESS_ENTRY_CACHE.clear()
        self._tmp.cleanup()

    def _write_run(self, run_id, *, status="done", label="task", text="hello"):
        meta_path = self.runs_dir / f"{run_id}.meta.json"
        ev_path = self.runs_dir / f"{run_id}.events.jsonl"
        meta = {
            "run_id": run_id,
            "status": status,
            "label": label,
            "model": "deepseek",
            "cwd": str(self.tmp),
            "started_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T00:01:00Z",
            "exit_code": 0 if status != "running" else None,
        }
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        ev_path.write_text(_jsonl([_assistant_event("m1", "deepseek/deepseek-v4.1-flash", text=text)]), encoding="utf-8")
        return meta_path, ev_path

    def test_terminal_entry_cached_invalidated_and_isolated(self):
        meta_path, ev_path = self._write_run("run-cache-1", status="done", label="initial")
        with mock.patch.object(_server, "_enrich_harness_entry", wraps=_server._enrich_harness_entry) as enrich_spy, \
                mock.patch.object(_server, "_find_harness_files", wraps=_server._find_harness_files) as find_spy:
            first = _server._list_harness_sessions()
            second = _server._list_harness_sessions()
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)
            self.assertEqual(enrich_spy.call_count, 1)
            self.assertEqual(find_spy.call_count, 0)

            # Mutating returned dict (and nested containers) must not corrupt cached copy.
            second[0]["label"] = "MUTATED"
            second[0]["stats"]["input_tokens"] = 999999
            second[0]["prior_session_ids"].append("bogus-sid")
            third = _server._list_harness_sessions()
            self.assertEqual(third[0]["label"], "initial")
            self.assertNotEqual(third[0]["stats"]["input_tokens"], 999999)
            self.assertEqual(third[0]["prior_session_ids"], [])
            self.assertEqual(enrich_spy.call_count, 1)

            # Modifying events file invalidates the cached entry.
            with ev_path.open("ab") as fh:
                fh.write((json.dumps(_assistant_event("m2", "deepseek/deepseek-v4.1-flash", inp=50, out=10, text="updated")) + "\n").encode("utf-8"))
            fourth = _server._list_harness_sessions()
            self.assertEqual(enrich_spy.call_count, 2)
            self.assertEqual(fourth[0]["last_assistant_snippet"], "updated")

            # Modifying meta file also invalidates the cached entry.
            meta_obj = json.loads(meta_path.read_text(encoding="utf-8"))
            meta_obj["label"] = "renamed-label-longer"
            meta_path.write_text(json.dumps(meta_obj), encoding="utf-8")
            fifth = _server._list_harness_sessions()
            self.assertEqual(enrich_spy.call_count, 3)
            self.assertEqual(fifth[0]["label"], "renamed-label-longer")

    def test_running_entry_never_cached(self):
        self._write_run("run-live-1", status="running", label="still going")
        with mock.patch.object(_server, "_enrich_harness_entry", wraps=_server._enrich_harness_entry) as enrich_spy:
            _server._list_harness_sessions()
            _server._list_harness_sessions()
            self.assertEqual(enrich_spy.call_count, 2)


class TestSpendGuardSingleflightAndReuse(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self._saved_cfg = _server.WOLFEDEN_CONFIG_PATH
        _server.WOLFEDEN_CONFIG_PATH = self.tmp / "wolfeden.json"
        _server.WOLFEDEN_CONFIG_PATH.write_text(json.dumps({
            "claude_daily_limit_usd": 40.0,
            "claude_weekly_limit_usd": 200.0,
            "antigravity_weekly_limit_usd": 500.0,
            "codex_weekly_limit_usd": 250.0,
        }), encoding="utf-8")
        _server._invalidate_spend_guard_cache()

    def tearDown(self):
        _server.WOLFEDEN_CONFIG_PATH = self._saved_cfg
        _server._invalidate_spend_guard_cache()
        self._tmp.cleanup()

    def test_concurrent_expired_cache_coalesces_to_single_compute(self):
        calls = 0
        calls_lock = threading.Lock()
        barrier = threading.Barrier(8)

        def fake_compute(**kwargs):
            nonlocal calls
            with calls_lock:
                calls += 1
            time.sleep(0.12)
            out = {
                "manual_low_spend": False,
                "maintenance_cfg": False,
                "auto_switch": True,
                "daily_limit_usd": 40.0,
                "weekly_limit_usd": 200.0,
                "antigravity_weekly_limit_usd": 500.0,
                "codex_weekly_limit_usd": 250.0,
            }
            with _server._SPEND_GUARD_LOCK:
                _server._SPEND_GUARD_CACHE["ts"] = kwargs["now"]
                _server._SPEND_GUARD_CACHE["data"] = dict(out)
            return out

        results = []
        res_lock = threading.Lock()

        def worker():
            barrier.wait()
            res = _server._compute_spend_guard()
            with res_lock:
                results.append(res)

        with mock.patch.object(_server, "_compute_spend_guard_unlocked", side_effect=fake_compute):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        self.assertEqual(len(results), 8)
        self.assertEqual(calls, 1)

    def test_reuses_passed_sessions_without_rescanning(self):
        fake_h = [{"id": "harness:r1", "run_id": "r1", "source": "harness", "status": "done", "updated_at": "2026-12-19T00:00:00Z"}]
        fake_agy = [{"id": "agy:a1", "source": "antigravity", "status": "idle", "updated_at": "2026-12-19T00:00:00Z"}]
        with mock.patch.object(_server, "_list_harness_sessions", side_effect=AssertionError("should not rescan harness")), \
                mock.patch.object(_server._agy_store, "list_antigravity_sessions", side_effect=AssertionError("should not rescan agy")), \
                mock.patch.object(_server, "_fetch_claude_code_quota", return_value={"live_available": False}), \
                mock.patch.object(_server, "_list_claude_sessions", return_value=[]):
            sg = _server._compute_spend_guard(
                force=True,
                harness_sessions=fake_h,
                agy_sessions=fake_agy,
            )
        self.assertEqual(sg["daily_limit_usd"], 40.0)
        self.assertEqual(sg["weekly_limit_usd"], 200.0)

    def test_cap_change_bypasses_cache(self):
        fake_h = []
        fake_agy = []
        with mock.patch.object(_server, "_fetch_claude_code_quota", return_value={"live_available": False}), \
                mock.patch.object(_server, "_list_claude_sessions", return_value=[]):
            sg1 = _server._compute_spend_guard(harness_sessions=fake_h, agy_sessions=fake_agy)
            self.assertEqual(sg1["antigravity_weekly_limit_usd"], 500.0)
            _server.WOLFEDEN_CONFIG_PATH.write_text(json.dumps({
                "claude_daily_limit_usd": 40.0,
                "claude_weekly_limit_usd": 200.0,
                "antigravity_weekly_limit_usd": 777.0,
                "codex_weekly_limit_usd": 250.0,
            }), encoding="utf-8")
            sg2 = _server._compute_spend_guard(harness_sessions=fake_h, agy_sessions=fake_agy)
            self.assertEqual(sg2["antigravity_weekly_limit_usd"], 777.0)


class TestFrontendLoadingAndCacheHooks(unittest.TestCase):
    def test_index_html_contains_spinners_cache_abort_and_poll_guards(self):
        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        for needle in (
            ".wd-spinner",
            ".thread-loading-state",
            ".sidebar-loading-state",
            "sessionCache: new Map()",
            "AbortController",
            "configInFlight",
            "sessionsInFlight",
            "pollActiveInFlight",
            "loadingSessionId",
            "data-retry-session",
            "fromCache: true",
            "UNDO_COUNT_TTL_MS",
            "undoCountState",
            "inFlightSid",
        ):
            self.assertIn(needle, html, f"missing expected UI perf/loading hook: {needle}")

    def test_highlight_code_html_regex_avoids_redos(self):
        import re
        import shutil
        import subprocess

        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        m = re.search(r"const reHtml = (/.*?/g);", html)
        self.assertIsNotNone(m, "missing reHtml in index.html")
        regex_lit = m.group(1)
        self.assertIn('[^"\\\\]', regex_lit)
        self.assertIn("[^'\\\\]", regex_lit)

        node = shutil.which("node")
        if node:
            js = (
                f"const re = {regex_lit};\n"
                "const payload = \"<div>wasn't \" + '\\\\x'.repeat(40) + ' \"unclosed ' + '\\\\y'.repeat(40) + '</div>';\n"
                "const t0 = Date.now();\n"
                "while (re.exec(payload) !== null) {}\n"
                "const dt = Date.now() - t0;\n"
                "if (dt > 500) { console.error('SLOW:' + dt); process.exit(2); }\n"
                "console.log('OK:' + dt);\n"
            )
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(js)
                tf_path = tf.name
            try:
                t0 = time.perf_counter()
                proc = subprocess.run([node, tf_path], capture_output=True, text=True, timeout=5)
                dt = time.perf_counter() - t0
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                self.assertLess(dt, 2.0)
            finally:
                try:
                    os.unlink(tf_path)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
