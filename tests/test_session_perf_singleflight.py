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
        ):
            self.assertIn(needle, html, f"missing expected UI perf/loading hook: {needle}")


if __name__ == "__main__":
    unittest.main()
