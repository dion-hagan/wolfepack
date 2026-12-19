#!/usr/bin/env python3
"""Hermetic unit, static, and Playwright E2E tests for chat header `tok/s` display.

Three test classes:
1. `TestTokRateBackend` — unit tests for `_attach_tok_rate_stats` priority & guards,
   plus live HTTP `/api/sessions` and `/api/sessions/<id>` checks against a hermetic server.
2. `TestTokRateStaticAndJSUnits` — UTF-8/LF hygiene, `node --check`, and Node-executed
   unit tests of the real `fmtTokRate` & `computeSessionTokRate` helpers extracted from
   `packages/wolfeden/index.html`.
3. `TestTokRatePlaywrightUI` — live-server Playwright E2E verifying `#hdrTokRate`
   alongside `#hdrTokens`, generation vs effective tooltips, zero/tiny guards,
   live streaming -> completed settlement, and narrow/mobile responsive layout
   with zero horizontal overflow and zero console/page errors.
"""
from __future__ import annotations

import contextlib
import datetime
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SERVER_PY = WOLFEDEN_DIR / "server.py"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _write_jsonl(path: pathlib.Path, events: list[dict]) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events)
    path.write_text(body, encoding="utf-8", newline="\n")
    return path


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _HermeticTokRateMixin:
    """Strictly isolate all WolfeDen state inside a TemporaryDirectory."""

    def _setup_hermetic_server(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.repo_dir = self.root / "repo_bench"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(self.alphas_path, {
            "alphas": [
                {"handle": "sara", "name": "Sara", "gender": "she/her", "traits": [], "model": "claude-opus"},
            ]
        })
        _write_json(self.profiles_path, {
            "profiles": [
                {"id": "claude", "name": "Claude Pack", "slots": {}},
                {"id": "neon", "name": "Neon Pack", "slots": {}},
            ]
        })

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(
            mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "wolfeden-tasks.json")
        )
        if hasattr(_server, "_scheduler") and hasattr(_server._scheduler, "default_schedules_path"):
            sched_path = self.root / "wolfeden-schedules.json"
            self._stack.enter_context(
                mock.patch.object(_server._scheduler, "default_schedules_path", lambda: sched_path)
            )
        if hasattr(_server, "_fetch_claude_code_quota"):
            self._stack.enter_context(
                mock.patch.object(
                    _server, "_fetch_claude_code_quota", lambda *a, **kw: {"available": False, "source": "test_stub"}
                )
            )
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        if hasattr(_council, "COUNCILS_PATH"):
            self._stack.enter_context(
                mock.patch.object(_council, "COUNCILS_PATH", self.root / "wolfeden-councils.json")
            )
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
            )
        if hasattr(_server, "_fetch_repo_prs_sync"):
            self._stack.enter_context(
                mock.patch.object(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
            )
        self._stack.enter_context(mock.patch.dict(os.environ, {
            "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
            "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
            "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
        }))

        self._clear_caches()

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _clear_caches(self) -> None:
        _server._harness_usage_cache.clear()
        _server._scan_cache.clear()
        _server._CRON_SCHEDULER = None
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()

    def _teardown_hermetic_server(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            self._clear_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _seed_run(
        self,
        run_id: str,
        *,
        label: str,
        role: str = "beta",
        model: str = "deepseek",
        resolved_model: str = "OpenRouter/deepseek/deepseek-v4.1-flash",
        status: str = "done",
        duration_s=None,
        usage: dict | None = None,
        events: list[dict] | None = None,
        extra_meta: dict | None = None,
        started_at: str | None = None,
        updated_at: str | None = None,
    ) -> str:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if started_at is None:
            started_at = _iso_utc(now_utc - datetime.timedelta(minutes=1))
        if updated_at is None:
            updated_at = _iso_utc(now_utc)
        meta: dict = {
            "run_id": run_id,
            "label": label,
            "role": role,
            "model": model,
            "resolved_model": resolved_model,
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "status": status,
            "session_id": f"22222222-2222-4222-8222-{abs(hash(run_id)) % 10**12:012d}",
            "started_at": started_at,
            "updated_at": updated_at,
            "duration_s": duration_s,
            "usage": usage,
        }
        if extra_meta:
            meta.update(extra_meta)
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        _write_jsonl(self.runs_dir / f"{run_id}.events.jsonl", events or [])
        return f"harness:{run_id}"

    def _http_get_json(self, path: str) -> dict:
        with urllib.request.urlopen(self.base_url + path, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. Backend unit & HTTP API integration tests
# ---------------------------------------------------------------------------


class TestTokRateBackend(_HermeticTokRateMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_hermetic_server()

    def tearDown(self) -> None:
        self._teardown_hermetic_server()

    def test_explicit_generation_rate(self) -> None:
        st1 = {"output_tokens": 1200}
        _server._attach_tok_rate_stats(st1, meta_dict={"tok_per_sec": 485.44, "duration_s": 30.0})
        self.assertEqual(st1["tok_per_sec"], 485.44)
        self.assertEqual(st1["tok_per_sec_source"], "generation")

        st2 = {"output_tokens": 900}
        _server._attach_tok_rate_stats(
            st2, meta_dict={"timings": {"predicted_per_second": 612.83}, "duration_s": 25.0}
        )
        self.assertEqual(st2["tok_per_sec"], 612.83)
        self.assertEqual(st2["tok_per_sec_source"], "generation")

    def test_true_generation_duration_ollama_and_gen_s(self) -> None:
        # Ollama eval_duration in nanoseconds + eval_count
        st_ollama = {"output_tokens": 500}
        _server._attach_tok_rate_stats(
            st_ollama,
            meta_dict={"duration_s": 20.0},
            event_timing={"gen_duration_s": 2.0, "eval_count": 2400},
        )
        self.assertEqual(st_ollama["tok_per_sec"], 1200.0)
        self.assertEqual(st_ollama["gen_duration_s"], 2.0)
        self.assertEqual(st_ollama["tok_per_sec_source"], "generation")

        # Explicit gen_duration_s in meta_dict
        st_gen = {"output_tokens": 168}
        _server._attach_tok_rate_stats(st_gen, meta_dict={"gen_duration_s": 4.0, "duration_s": 40.0})
        self.assertEqual(st_gen["tok_per_sec"], 42.0)
        self.assertEqual(st_gen["gen_duration_s"], 4.0)
        self.assertEqual(st_gen["tok_per_sec_source"], "generation")

    def test_api_generation_preferred_over_wall_clock(self) -> None:
        st = {"output_tokens": 840}
        _server._attach_tok_rate_stats(
            st,
            meta_dict={"duration_s": 40.0, "usage": {"duration_api_ms": 10000}},
        )
        self.assertEqual(st["tok_per_sec"], 84.0)
        self.assertEqual(st["gen_duration_s"], 10.0)
        self.assertEqual(st["tok_per_sec_source"], "api_generation")

    def test_effective_wall_clock_fallback(self) -> None:
        st = {"output_tokens": 1764}
        _server._attach_tok_rate_stats(st, meta_dict={"duration_s": 42.0})
        self.assertEqual(st["tok_per_sec"], 42.0)
        self.assertEqual(st["effective_duration_s"], 42.0)
        self.assertEqual(st["tok_per_sec_source"], "effective")

    def test_guards_omit_zero_tiny_bool_nan_inf(self) -> None:
        bad_cases = [
            ({"output_tokens": 0}, {"duration_s": 10.0}),
            ({"output_tokens": 200}, {"duration_s": 0.1}),
            ({"output_tokens": 200}, {"duration_s": 0}),
            ({"output_tokens": 200}, {"duration_s": None}),
            ({"output_tokens": 200}, {"duration_s": float("nan")}),
            ({"output_tokens": 200}, {"duration_s": float("inf")}),
            ({"output_tokens": 200}, {"tok_per_sec": True}),
            ({"output_tokens": 200}, {"tok_per_sec": -10}),
            ({"output_tokens": 200}, {"tok_per_sec": 0.004}),
            ({"output_tokens": 200}, {"tok_per_sec": "0.001"}),
            ({"output_tokens": 1}, {"duration_s": 600}),
            ({"output_tokens": 2}, {"duration_s": 500}),
            ({"output_tokens": 200}, {"gen_duration_s": 0.15}),
        ]
        for stats_in, meta_in in bad_cases:
            st = dict(stats_in)
            _server._attach_tok_rate_stats(st, meta_dict=meta_in)
            self.assertNotIn("tok_per_sec", st, f"unexpected tok_per_sec for {stats_in} / {meta_in}")
            self.assertNotIn("tok_per_sec_source", st)

    def test_http_sessions_and_detail_endpoints_expose_tok_per_sec(self) -> None:
        gen_id = self._seed_run(
            "run-local-basalt",
            label="Local Qwen4 Basalt",
            model="local-vllm",
            resolved_model="vLLM/qwen4-35b-a3b",
            duration_s=15.0,
            usage={"usage": {"input_tokens": 4000, "output_tokens": 2400}, "num_turns": 2, "duration_ms": 15000},
            events=[
                {
                    "type": "result",
                    "timestamp": "2026-12-18T10:00:15Z",
                    "eval_duration": 2_000_000_000,
                    "eval_count": 2400,
                    "duration_ms": 15000,
                    "usage": {"input_tokens": 4000, "output_tokens": 2400},
                }
            ],
        )
        eff_id = self._seed_run(
            "run-effective",
            label="Effective Wall Run",
            duration_s=42.0,
            usage={"usage": {"input_tokens": 112236, "output_tokens": 1764}, "num_turns": 4, "duration_ms": 42000},
            events=[
                {
                    "type": "assistant",
                    "timestamp": "2026-12-18T10:00:42Z",
                    "message": {
                        "id": "m_eff",
                        "content": [{"type": "text", "text": "done"}],
                        "usage": {"input_tokens": 112236, "output_tokens": 1764},
                    },
                }
            ],
        )
        zero_id = self._seed_run(
            "run-zero-tiny",
            label="Zero Output Tiny Run",
            duration_s=0.05,
            usage={"usage": {"input_tokens": 5000, "output_tokens": 0}, "num_turns": 1, "duration_ms": 50},
            events=[],
        )

        listing = self._http_get_json("/api/sessions")
        by_id = {s["id"]: s for s in listing.get("sessions", [])}
        self.assertIn(gen_id, by_id)
        self.assertIn(eff_id, by_id)
        self.assertIn(zero_id, by_id)

        self.assertEqual(by_id[gen_id]["stats"]["tok_per_sec"], 1200.0)
        self.assertEqual(by_id[gen_id]["stats"]["gen_duration_s"], 2.0)
        self.assertEqual(by_id[gen_id]["stats"]["tok_per_sec_source"], "generation")

        self.assertEqual(by_id[eff_id]["stats"]["tok_per_sec"], 42.0)
        self.assertEqual(by_id[eff_id]["stats"]["tok_per_sec_source"], "effective")

        self.assertNotIn("tok_per_sec", by_id[zero_id]["stats"])

        # Also check detail endpoint `/api/sessions/<id>`
        detail = self._http_get_json("/api/sessions/" + urllib.parse.quote(gen_id, safe=""))
        self.assertEqual(detail["meta"]["stats"]["tok_per_sec"], 1200.0)
        self.assertEqual(detail["meta"]["stats"]["tok_per_sec_source"], "generation")


# ---------------------------------------------------------------------------
# 2. Static hygiene & Node-executed JS unit tests
# ---------------------------------------------------------------------------


class TestTokRateStaticAndJSUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.server_bytes = SERVER_PY.read_bytes()
        cls.index_text = cls.index_bytes.decode("utf-8")
        cls.inline_js = _extract_inline_js(cls.index_text)

    def test_file_hygiene_and_node_syntax(self) -> None:
        this_test = pathlib.Path(__file__)
        for path, raw in [
            (INDEX_HTML, self.index_bytes),
            (SERVER_PY, self.server_bytes),
            (this_test, this_test.read_bytes()),
        ]:
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory() as tmpdir:
            js_file = pathlib.Path(tmpdir) / "index_inline.js"
            js_file.write_text(self.inline_js, encoding="utf-8", newline="\n")
            res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=60)
            self.assertEqual(res.returncode, 0, f"node --check failed:\n{res.stderr}")

    def test_js_fmt_and_compute_unit_cases(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        start = self.inline_js.index("function fmtTokRate(")
        end = self.inline_js.index("window._wolfedenTokRateHelpers", start)
        helper_src = self.inline_js[start:end]

        test_script = helper_src + r"""
const assert = require("assert");

// 1. fmtTokRate low / mid / >= 1000 formatting
assert.strictEqual(fmtTokRate(0.5), "0.5 tok/s");
assert.strictEqual(fmtTokRate(4.2), "4.2 tok/s");
assert.strictEqual(fmtTokRate(5.0), "5 tok/s");
assert.strictEqual(fmtTokRate(9.96), "10 tok/s");
assert.strictEqual(fmtTokRate(42.3), "42 tok/s");
assert.strictEqual(fmtTokRate(485.1), "485 tok/s");
assert.strictEqual(fmtTokRate(999.6), "1.0k tok/s");
assert.strictEqual(fmtTokRate(1000), "1.0k tok/s");
assert.strictEqual(fmtTokRate(1140), "1.1k tok/s");
assert.strictEqual(fmtTokRate(1200), "1.2k tok/s");

// 2. Guards — NEVER emit "0 tok/s", "NaN", or "Infinity"
for (const bad of [0, -1, 0.01, 0.04, NaN, Infinity, -Infinity, null, undefined, ""]) {
  assert.strictEqual(fmtTokRate(bad), "", "expected empty string for " + String(bad));
}

// 3. Generation timing beats wall-clock effective timing
const genOllama = computeSessionTokRate({
  status: "done",
  duration_s: 30,
  eval_duration: 2_000_000_000,
  eval_count: 2400,
  stats: { output_tokens: 2400 }
});
assert.ok(genOllama);
assert.strictEqual(genOllama.mode, "generation");
assert.strictEqual(genOllama.text, "1.2k tok/s");
assert.ok(genOllama.title.includes("Generation speed"));
assert.ok(genOllama.title.includes("2,400 out tok"));
assert.ok(genOllama.title.includes("2.0s decode"));

const genExplicit = computeSessionTokRate({
  status: "done",
  tok_per_sec: 485.2,
  duration_s: 25,
  stats: { output_tokens: 1500 }
});
assert.ok(genExplicit);
assert.strictEqual(genExplicit.mode, "generation");
assert.strictEqual(genExplicit.text, "485 tok/s");
assert.ok(genExplicit.title.includes("Generation speed"));
assert.ok(genExplicit.title.includes("provider reported"));

// 4. API generation (duration_api_ms)
const apiGen = computeSessionTokRate({
  status: "done",
  duration_s: 40,
  usage: { duration_api_ms: 10000 },
  stats: { output_tokens: 840 }
});
assert.ok(apiGen);
assert.strictEqual(apiGen.mode, "api_generation");
assert.strictEqual(apiGen.text, "84 tok/s");
assert.ok(apiGen.title.includes("API generation speed"));
assert.ok(apiGen.title.includes("excluding tool wait"));

// 5. Effective wall-clock fallback + tooltip
const eff = computeSessionTokRate({
  status: "done",
  duration_s: 42,
  stats: { output_tokens: 1764 }
});
assert.ok(eff);
assert.strictEqual(eff.mode, "effective");
assert.strictEqual(eff.text, "42 tok/s");
assert.strictEqual(eff.live, false);
assert.ok(eff.title.includes("Effective wall-clock rate"));
assert.ok(eff.title.includes("1,764 out tok"));
assert.ok(eff.title.includes("42.0s"));
assert.ok(eff.title.includes("includes tool & wait time"));

// 6. Live streaming elapsed calculation & settling on completion
const startedIso = "2026-12-18T12:00:00Z";
const nowMs = Date.parse("2026-12-18T12:00:10Z");
const liveRes = computeSessionTokRate({
  status: "running",
  started_at: startedIso,
  duration_s: null,
  stats: { output_tokens: 500 }
}, nowMs);
assert.ok(liveRes);
assert.strictEqual(liveRes.mode, "effective");
assert.strictEqual(liveRes.live, true);
assert.strictEqual(liveRes.text, "50 tok/s");
assert.ok(liveRes.title.includes("live"));

const settled = computeSessionTokRate({
  status: "done",
  started_at: startedIso,
  duration_s: 5.0,
  stats: { output_tokens: 500 }
}, nowMs + 60000);
assert.ok(settled);
assert.strictEqual(settled.live, false);
assert.strictEqual(settled.text, "100 tok/s");
assert.ok(!settled.title.includes("· live"));

// 7. Guards return null cleanly
assert.strictEqual(computeSessionTokRate({ status: "done", duration_s: 10, stats: { output_tokens: 0 } }), null);
assert.strictEqual(computeSessionTokRate({ status: "done", duration_s: 0.19, stats: { output_tokens: 50 } }), null);
assert.strictEqual(computeSessionTokRate({ status: "idle", started_at: startedIso, duration_s: null, stats: { output_tokens: 500 } }, nowMs), null);

console.log("JS_UNITS_OK");
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_tok_rate_units.js"
            runner.write_text(test_script, encoding="utf-8", newline="\n")
            res = subprocess.run([node, str(runner)], capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 0, f"JS unit test failed:\n{res.stdout}\n{res.stderr}")
            self.assertIn("JS_UNITS_OK", res.stdout)


# ---------------------------------------------------------------------------
# 3. Playwright live-server UI E2E tests
# ---------------------------------------------------------------------------


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestTokRatePlaywrightUI(_HermeticTokRateMixin, unittest.TestCase):
    _pw = None
    _browser = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._browser is not None:
            cls._browser.close()
        if cls._pw is not None:
            cls._pw.stop()

    def setUp(self) -> None:
        self._setup_hermetic_server()
        self._context = self._browser.new_context(
            viewport={"width": 1440, "height": 900},
            service_workers="block",
        )
        self.page = self._context.new_page()
        self._console_msgs: list[dict] = []
        self._page_errors: list[str] = []
        self.page.on(
            "console",
            lambda msg: self._console_msgs.append({"type": msg.type, "text": msg.text}),
        )
        self.page.on("pageerror", lambda err: self._page_errors.append(str(err)))

    def tearDown(self) -> None:
        try:
            self._drain_ui_errors()
        finally:
            try:
                self._context.close()
            finally:
                self._teardown_hermetic_server()

    def _drain_ui_errors(self) -> None:
        bad_console = []
        for entry in self._console_msgs:
            if entry["type"] != "error":
                continue
            low = entry["text"].lower()
            if "favicon" in low or "sw.js" in low or "service_worker" in low:
                continue
            bad_console.append(entry["text"])
        page_errs = list(self._page_errors)
        self._console_msgs.clear()
        self._page_errors.clear()
        self.assertEqual(page_errs, [], f"uncaught page errors: {page_errs}")
        self.assertEqual(bad_console, [], f"console errors: {bad_console}")

    def _goto_and_select(self, session_id: str) -> None:
        self.page.goto(self.base_url + "/", wait_until="domcontentloaded")
        item = self.page.locator(f'#sessionList .session-item[data-id="{session_id}"]').first
        item.wait_for(state="visible", timeout=15000)
        item.click()
        self.page.wait_for_selector("#threadHeader", state="visible", timeout=10000)
        self.page.wait_for_function(
            "(sid) => window.state ? window.state.activeId === sid : (document.querySelector('#sessionList .session-item.active')?.dataset?.id === sid)",
            arg=session_id,
            timeout=10000,
        )

    def test_header_renders_effective_tok_s_alongside_tokens_and_tooltip(self) -> None:
        sid = self._seed_run(
            "ui-effective",
            label="Bench Effective Run",
            duration_s=42,
            usage={"usage": {"input_tokens": 112236, "output_tokens": 1764}, "num_turns": 4, "duration_ms": 42000},
            events=[
                {
                    "type": "assistant",
                    "timestamp": "2026-12-18T10:00:42Z",
                    "message": {
                        "id": "m1",
                        "content": [{"type": "text", "text": "Benchmark complete."}],
                        "usage": {"input_tokens": 112236, "output_tokens": 1764},
                    },
                }
            ],
        )
        self._goto_and_select(sid)

        hdr_tokens = self.page.locator("#hdrTokens")
        hdr_rate = self.page.locator("#hdrTokRate")
        hdr_tokens.wait_for(state="visible", timeout=10000)
        hdr_rate.wait_for(state="visible", timeout=10000)

        tok_text = hdr_tokens.inner_text()
        self.assertIn("114.0k tok", tok_text)
        self.assertIn("4 turns", tok_text)
        self.assertIn("42s", tok_text)

        self.assertEqual(hdr_rate.inner_text(), "42 tok/s")
        self.assertEqual(hdr_rate.get_attribute("data-tok-rate-mode"), "effective")
        title = hdr_rate.get_attribute("title") or ""
        self.assertIn("1,764 out tok", title)
        self.assertIn("42.0s", title)
        self.assertIn("Effective wall-clock rate", title)

        # Verify #hdrTokRate sits immediately next to #hdrTokens in DOM order
        is_adjacent = self.page.evaluate(
            "() => document.getElementById('hdrTokens').nextElementSibling === document.getElementById('hdrTokRate')"
        )
        self.assertTrue(is_adjacent)

    def test_header_renders_generation_tok_s_for_local_model(self) -> None:
        sid = self._seed_run(
            "ui-local-basalt",
            label="Basalt Qwen4 Decode",
            model="local-vllm",
            resolved_model="vLLM/qwen4-35b-a3b",
            duration_s=18,
            usage={"usage": {"input_tokens": 6000, "output_tokens": 2400}, "num_turns": 2, "duration_ms": 18000},
            events=[
                {
                    "type": "result",
                    "timestamp": "2026-12-18T10:00:18Z",
                    "eval_duration": 2_000_000_000,
                    "eval_count": 2400,
                    "duration_ms": 18000,
                    "usage": {"input_tokens": 6000, "output_tokens": 2400},
                }
            ],
        )
        self._goto_and_select(sid)

        hdr_rate = self.page.locator("#hdrTokRate")
        hdr_rate.wait_for(state="visible", timeout=10000)
        self.assertEqual(hdr_rate.inner_text(), "1.2k tok/s")
        self.assertEqual(hdr_rate.get_attribute("data-tok-rate-mode"), "generation")
        title = hdr_rate.get_attribute("title") or ""
        self.assertIn("Generation speed", title)
        self.assertIn("2,400 out tok", title)
        self.assertIn("2.0s decode", title)

    def test_header_omits_tok_s_when_zero_or_tiny_duration(self) -> None:
        zero_sid = self._seed_run(
            "ui-zero-out",
            label="Zero Output Session",
            duration_s=10,
            usage={"usage": {"input_tokens": 5000, "output_tokens": 0}, "num_turns": 1, "duration_ms": 10000},
        )
        tiny_sid = self._seed_run(
            "ui-tiny-dur",
            label="Tiny Duration Session",
            duration_s=0.1,
            usage={"usage": {"input_tokens": 5000, "output_tokens": 50}, "num_turns": 1, "duration_ms": 100},
        )

        for sid in (zero_sid, tiny_sid):
            self._goto_and_select(sid)
            self.page.locator("#hdrTokens").wait_for(state="visible", timeout=10000)
            rate_display = self.page.evaluate(
                "() => getComputedStyle(document.getElementById('hdrTokRate')).display"
            )
            self.assertEqual(rate_display, "none", f"#hdrTokRate must stay hidden for {sid}")
            header_text = self.page.locator("#threadHeader").inner_text()
            self.assertNotIn("0 tok/s", header_text)
            self.assertNotIn("NaN", header_text)
            self.assertNotIn("Infinity", header_text)

    def test_live_streaming_updates_and_settles_on_completion(self) -> None:
        started_iso = _iso_utc(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=10))
        sid = self._seed_run(
            "ui-live-stream",
            label="Live Stream Qwen",
            model="local-vllm",
            resolved_model="vLLM/qwen4-35b-a3b",
            status="running",
            duration_s=None,
            extra_meta={"pid": os.getpid()},
            started_at=started_iso,
            updated_at=started_iso,
            events=[
                {
                    "type": "assistant",
                    "timestamp": started_iso,
                    "message": {
                        "id": "m_live_1",
                        "content": [{"type": "text", "text": "Streaming tokens..."}],
                        "usage": {"input_tokens": 1000, "output_tokens": 500},
                    },
                }
            ],
        )
        self._goto_and_select(sid)

        hdr_rate = self.page.locator("#hdrTokRate")
        hdr_rate.wait_for(state="visible", timeout=10000)
        live_text = hdr_rate.inner_text()
        self.assertRegex(live_text, r"^\d+(?:\.\d)?k? tok/s$")
        has_live_cls = self.page.evaluate(
            "() => document.getElementById('hdrTokRate').classList.contains('is-live')"
        )
        self.assertTrue(has_live_cls, "expected .is-live class while streaming")

        # Now transition run on disk to completed with final duration_s = 5.0 (500 / 5 = 100 tok/s)
        meta_path = self.runs_dir / "ui-live-stream.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["status"] = "done"
        meta["duration_s"] = 5.0
        meta["usage"] = {
            "usage": {"input_tokens": 1000, "output_tokens": 500},
            "num_turns": 1,
            "duration_ms": 5000,
        }
        _write_json(meta_path, meta)

        self.page.wait_for_function(
            "() => {"
            "  const el = document.getElementById('hdrTokRate');"
            "  return el && el.textContent === '100 tok/s' && !el.classList.contains('is-live');"
            "}",
            timeout=10000,
        )
        settled_title = hdr_rate.get_attribute("title") or ""
        self.assertIn("500 out tok", settled_title)
        self.assertIn("5.0s", settled_title)
        self.assertNotIn("· live", settled_title)

    def test_responsive_narrow_and_mobile_layout_no_overflow(self) -> None:
        sid = self._seed_run(
            "ui-responsive",
            label="Responsive Header Check",
            duration_s=18,
            usage={"usage": {"input_tokens": 51000, "output_tokens": 8730}, "num_turns": 3, "duration_ms": 18000},
            events=[
                {
                    "type": "assistant",
                    "timestamp": "2026-12-18T10:00:18Z",
                    "message": {
                        "id": "m_resp",
                        "content": [{"type": "text", "text": "Compact layout test"}],
                        "usage": {"input_tokens": 51000, "output_tokens": 8730},
                    },
                }
            ],
        )

        # Narrow desktop (960x800): both #hdrTokens and #hdrTokRate visible, single-line, zero overflow
        self.page.set_viewport_size({"width": 960, "height": 800})
        self._goto_and_select(sid)
        self.page.locator("#hdrTokens").wait_for(state="visible", timeout=10000)
        self.page.locator("#hdrTokRate").wait_for(state="visible", timeout=10000)
        self.assertEqual(self.page.locator("#hdrTokRate").inner_text(), "485 tok/s")
        narrow_metrics = self.page.evaluate(
            "() => {"
            "  const r = document.getElementById('hdrTokRate').getBoundingClientRect();"
            "  return { height: r.height, scrollW: document.documentElement.scrollWidth, clientW: document.documentElement.clientWidth };"
            "}"
        )
        self.assertLessEqual(narrow_metrics["height"], 32, f"narrow chip wrapped: {narrow_metrics}")
        self.assertLessEqual(narrow_metrics["scrollW"], narrow_metrics["clientW"], f"narrow overflow: {narrow_metrics}")

        # Mobile (390x844): #hdrTokRate remains visible, single-line, zero horizontal overflow
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.wait_for_function(
            "() => getComputedStyle(document.getElementById('hdrTokRate')).display !== 'none'",
            timeout=5000,
        )
        mobile_metrics = self.page.evaluate(
            "() => {"
            "  const r = document.getElementById('hdrTokRate').getBoundingClientRect();"
            "  return { height: r.height, width: r.width, scrollW: document.documentElement.scrollWidth, clientW: document.documentElement.clientWidth };"
            "}"
        )
        self.assertGreater(mobile_metrics["width"], 0)
        self.assertLessEqual(mobile_metrics["height"], 32, f"mobile chip wrapped: {mobile_metrics}")
        self.assertLessEqual(mobile_metrics["scrollW"], mobile_metrics["clientW"], f"mobile overflow: {mobile_metrics}")


if __name__ == "__main__":
    unittest.main()
