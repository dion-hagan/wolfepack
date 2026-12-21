"""Hermetic concurrency and latency regression tests for WolfeDen session stalls (wp-4y0.11).

Proves that ``/api/sessions``, ``/api/approvals``, ``/api/pulse/status``, and
``/api/fleet/snapshot`` stay responsive (``< 500ms``) and return accurate
``200 OK`` payloads even when:

1. A slow ``_list_sessions_uncached`` scan holds ``_SESSIONS_SCAN_LOCK`` for 2.5s.
2. Tier 1 quota network/CLI probes stall for 2.5s on a cold spend guard.
3. An active ``running`` harness session streams into a multi-MB ``.events.jsonl``.
4. ``/api/approvals`` has no pending approvals (fast-path skips ``_list_sessions``).
5. ``PulseController.get_status()`` scans sessions at most once without ``use_cache=False``
   and excludes the Den Lead thread from ``active_count``.
6. ``_list_beads_for_fleet()`` survives ``_invalidate_sessions_cache(keep_stale=True)``
   and serves stale beads immediately while refreshing in the background.
7. ``antigravity_store.list_antigravity_sessions(limit=5)`` bounds cold transcript
   parsing by ``mtime``.
"""

from __future__ import annotations

import base64
import datetime
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import pulse as _pulse  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import server as _server  # noqa: E402


LATENCY_BUDGET_S = 0.5


class _QuietHandler(_server.WolfeDenHandler):
    def log_message(self, format, *args):  # noqa: A002
        return


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assistant_event(msg_id: str, model: str, *, inp: int = 10, out: int = 5, cc: int = 0, cr: int = 0) -> dict:
    return {
        "type": "assistant",
        "timestamp": _utc_now_iso(),
        "message": {
            "id": msg_id,
            "model": model,
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": inp,
                "cache_creation_input_tokens": cc,
                "cache_read_input_tokens": cr,
                "output_tokens": out,
            },
        },
    }


def _fake_jwt(exp_epoch: int, plan_type: str = "pro") -> str:
    def _b64(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    header = _b64({"alg": "none", "typ": "JWT"})
    payload = _b64({"exp": exp_epoch, "https://api.openai.com/auth": {"chatgpt_plan_type": plan_type}})
    return f"{header}.{payload}.sig"


def _clear_all_local_caches() -> None:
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


class _BaseStallRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-stall-reg-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = self.tmp / "sample-project"
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.projects_store_dir = self.tmp / "projects-state"
        self.projects_store_dir.mkdir(parents=True, exist_ok=True)
        self.claude_projects_dir = self.tmp / "claude-projects"
        self.claude_projects_dir.mkdir(parents=True, exist_ok=True)
        self.brain_dir = self.tmp / "agy-brain"
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        self.codex_sessions_dir = self.tmp / "codex-sessions"
        self.codex_sessions_dir.mkdir(parents=True, exist_ok=True)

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
            "_SESSIONS_CACHE_TTL_SECONDS": _server._SESSIONS_CACHE_TTL_SECONDS,
            "_AGY_USAGE_SUBPROCESS_ENABLED": _server._AGY_USAGE_SUBPROCESS_ENABLED,
            "_ROUTER_PROFILES_SCAN_ENABLED": _server._ROUTER_PROFILES_SCAN_ENABLED,
            "DEMO_MODE": _server.DEMO_MODE,
        }
        self._saved_projects = {
            "PROJECTS_PATH": _projects.PROJECTS_PATH,
            "PROJECTS_DIR": _projects.PROJECTS_DIR,
        }
        self._saved_providers = {
            "PROFILES_PATH": _providers.PROFILES_PATH,
        }
        self._saved_agy = {
            "ANTIGRAVITY_BRAIN_DIR": _agy_store.ANTIGRAVITY_BRAIN_DIR,
            "ANTIGRAVITY_CLI_BRAIN_DIR": _agy_store.ANTIGRAVITY_CLI_BRAIN_DIR,
        }

        _server.RUNS_DIR = self.runs_dir
        _server.EXTRA_RUNS_DIRS = []
        _server.PROJECTS_DIR = self.claude_projects_dir
        _server.WOLFEDEN_CONFIG_PATH = self.tmp / "wolfeden.json"
        _server.WOLFEDEN_CONFIG_PATH.write_text(json.dumps({"pulse_enabled": True}), encoding="utf-8")
        _server.WOLFEDEN_CLAUDE_QUOTA_PATH = self.tmp / "claude-quota.json"
        _server.WOLFEDEN_ANTIGRAVITY_QUOTA_PATH = self.tmp / "agy-quota.json"
        _server.WOLFEDEN_CODEX_QUOTA_PATH = self.tmp / "codex-quota.json"
        _server.CLAUDE_CREDENTIALS_PATH = self.tmp / "claude-credentials.json"
        _server.CODEX_AUTH_PATH = self.tmp / "codex-auth.json"
        _server.CODEX_SESSIONS_DIR = self.codex_sessions_dir
        _server._SESSIONS_CACHE_TTL_SECONDS = 5.0
        _server._AGY_USAGE_SUBPROCESS_ENABLED = False
        _server._ROUTER_PROFILES_SCAN_ENABLED = False
        _server.DEMO_MODE = False

        _projects.PROJECTS_PATH = self.tmp / "projects.json"
        _projects.PROJECTS_DIR = self.projects_store_dir
        _projects.PROJECTS_PATH.write_text(
            json.dumps({
                "projects": [
                    {
                        "id": "proj-alpha",
                        "slug": "alpha",
                        "name": "Alpha Project",
                        "root_cwd": str(self.project_dir),
                        "cwd": str(self.project_dir),
                    }
                ],
                "thread_projects": {},
            }),
            encoding="utf-8",
        )
        _providers.PROFILES_PATH = self.tmp / "profiles.json"
        _agy_store.ANTIGRAVITY_BRAIN_DIR = self.brain_dir / "desktop"
        _agy_store.ANTIGRAVITY_CLI_BRAIN_DIR = self.brain_dir

        # Keep fleet snapshot hermetic (no live localhost:8085 socket probe).
        with _server._BASALT_ONLINE_LOCK:
            _server._BASALT_ONLINE_CACHE["ts"] = time.monotonic()
            _server._BASALT_ONLINE_CACHE["url"] = _providers.get_basalt_models_url()
            _server._BASALT_ONLINE_CACHE["online"] = False

        _clear_all_local_caches()
        self._pulse_ctrl = _pulse.PulseController(
            _server,
            repo_dir=self.tmp,
            boot_sha="deadbeef",
            drift_provider=lambda _sha: 0,
        )
        with _server._PULSE_LOCK:
            self._saved_pulse_service = _server._PULSE_SERVICE
            _server._PULSE_SERVICE = self._pulse_ctrl

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.port = self._httpd.server_address[1]
        self._server_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._server_thread.start()

    def tearDown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._server_thread.join(timeout=5.0)
        with _server._PULSE_LOCK:
            _server._PULSE_SERVICE = self._saved_pulse_service

        for attr, val in self._saved_server.items():
            setattr(_server, attr, val)
        for attr, val in self._saved_projects.items():
            setattr(_projects, attr, val)
        for attr, val in self._saved_providers.items():
            setattr(_providers, attr, val)
        for attr, val in self._saved_agy.items():
            setattr(_agy_store, attr, val)

        _clear_all_local_caches()
        self._tmp.cleanup()

    def _http_get_json(self, path: str, timeout: float = 5.0) -> tuple[int, dict, float]:
        t0 = time.monotonic()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        finally:
            conn.close()
        elapsed = time.monotonic() - t0
        return status, json.loads(raw.decode("utf-8")), elapsed

    def _write_running_harness_run(
        self,
        run_id: str,
        events: list[dict],
        *,
        padding_bytes: int = 0,
        label: str = "Active Worker",
    ) -> tuple[pathlib.Path, pathlib.Path]:
        now_iso = _utc_now_iso()
        meta_path = self.runs_dir / f"{run_id}.meta.json"
        ev_path = self.runs_dir / f"{run_id}.events.jsonl"
        meta = {
            "run_id": run_id,
            "session_id": f"sess-{run_id}",
            "pid": os.getpid(),
            "status": "running",
            "role": "pup",
            "model": "deepseek/deepseek-v4.1-flash",
            "cwd": str(self.project_dir),
            "label": label,
            "started_at": now_iso,
            "updated_at": now_iso,
            "turn_started_at": now_iso,
        }
        with ev_path.open("w", encoding="utf-8", newline="\n") as fh:
            for ev in events:
                fh.write(json.dumps(ev) + "\n")
            if padding_bytes > 0:
                chunk_text = "x" * 2048
                filler_line = json.dumps({"type": "system", "subtype": "noise", "text": chunk_text}) + "\n"
                written = 0
                while written < padding_bytes:
                    fh.write(filler_line)
                    written += len(filler_line)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return meta_path, ev_path

    def _warm_fleet_beads_cache(self, beads: list[dict]) -> str:
        norm = os.path.normcase(os.path.abspath(str(self.project_dir)))
        with _server._FLEET_ADAPTER_CACHE_LOCK:
            _server._FLEET_BEADS_CACHE[norm] = (time.monotonic(), list(beads))
        return norm

    def _seed_persisted_quotas(self) -> None:
        now_iso = _utc_now_iso()
        _server.WOLFEDEN_CLAUDE_QUOTA_PATH.write_text(
            json.dumps({
                "source": "claude_oauth",
                "five_hour_pct": 12.0,
                "seven_day_pct": 24.0,
                "updated_at": now_iso,
            }),
            encoding="utf-8",
        )
        _server.WOLFEDEN_ANTIGRAVITY_QUOTA_PATH.write_text(
            json.dumps({
                "provider": "antigravity",
                "source": "agy_cli",
                "five_hour_pct": 10.0,
                "seven_day_pct": 15.0,
                "fetched_at": now_iso,
                "updated_at": now_iso,
            }),
            encoding="utf-8",
        )
        _server.WOLFEDEN_CODEX_QUOTA_PATH.write_text(
            json.dumps({
                "provider": "codex",
                "source": "codex_oauth",
                "five_hour_pct": 5.0,
                "seven_day_pct": 8.0,
                "fetched_at": now_iso,
                "updated_at": now_iso,
            }),
            encoding="utf-8",
        )

    def _run_concurrent_gets(self, paths: list[str]) -> dict[str, tuple[int, dict, float]]:
        results: dict[str, tuple[int, dict, float]] = {}
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(paths))
        lock = threading.Lock()

        def _fetch(p: str) -> None:
            try:
                barrier.wait(timeout=3.0)
                res = self._http_get_json(p)
                with lock:
                    results[p] = res
            except BaseException as exc:  # pragma: no cover - captured for assertion
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_fetch, args=(p,), daemon=True) for p in paths]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=6.0)
        if errors:
            raise errors[0]
        return results


class TestSessionStallRegression(_BaseStallRegressionTest):
    def test_concurrent_http_reads_during_slow_sessions_scan(self) -> None:
        self._write_running_harness_run(
            "run-warm-01",
            [_assistant_event("m1", "deepseek/deepseek-v4.1-flash", inp=120, out=30)],
            label="Warm Running Worker",
        )
        self._warm_fleet_beads_cache([{"id": "wp-10", "title": "Warm bead", "status": "open"}])

        gen_before = _server._SESSIONS_CACHE_GENERATION
        warmed = _server._list_sessions()
        self.assertTrue(any(s.get("run_id") == "run-warm-01" for s in warmed))
        if _server._SESSIONS_CACHE["stale_data"] is None:
            # First scan on a fresh config may persist derived state (bumping generation);
            # a follow-up scan populates the warm + stale caches.
            gen_mid = _server._SESSIONS_CACHE_GENERATION
            warmed = _server._list_sessions()
            with _server._SESSIONS_CACHE_LOCK:
                self.assertIsNotNone(
                    _server._SESSIONS_CACHE["stale_data"],
                    f"stale_data still None (gen {gen_before}->{gen_mid}->{_server._SESSIONS_CACHE_GENERATION})",
                )
        with _server._SPEND_GUARD_LOCK:
            self.assertIsNotNone(_server._SPEND_GUARD_CACHE["data"])

        entered_scan = threading.Event()
        release_scan = threading.Event()

        def _slow_scan():
            entered_scan.set()
            release_scan.wait(timeout=2.5)
            return list(warmed)

        _server._invalidate_sessions_cache(keep_stale=True)
        with _server._SESSIONS_CACHE_LOCK:
            self.assertIsNotNone(_server._SESSIONS_CACHE["stale_data"], "stale_data dropped on keep_stale=True")
            self.assertEqual(
                _server._SESSIONS_CACHE["stale_struct_key"],
                _server._sessions_struct_key(),
                "stale_struct_key drifted",
            )

        with mock.patch.object(_server, "_list_sessions_uncached", side_effect=_slow_scan):
            slow_thread = threading.Thread(target=_server._list_sessions, kwargs={"use_cache": True}, daemon=True)
            slow_thread.start()
            try:
                self.assertTrue(entered_scan.wait(timeout=2.0), "slow scan never acquired _SESSIONS_SCAN_LOCK")
                paths = ["/api/sessions", "/api/approvals", "/api/pulse/status", "/api/fleet/snapshot"]
                results = self._run_concurrent_gets(paths)
                still_alive = slow_thread.is_alive()
            finally:
                release_scan.set()
                slow_thread.join(timeout=5.0)

        timings = {p: round(results[p][2], 3) for p in paths}
        for p in paths:
            status, body, elapsed = results[p]
            self.assertEqual(status, 200, f"{p} returned {status}: {body}")
            self.assertLess(elapsed, LATENCY_BUDGET_S, f"{p} took {elapsed:.3f}s (budget {LATENCY_BUDGET_S}s; timings={timings})")
        self.assertTrue(still_alive, f"slow scan finished before concurrent reads returned (timings={timings})")

        self.assertIsInstance(results["/api/sessions"][1].get("sessions"), list)
        self.assertGreaterEqual(len(results["/api/sessions"][1]["sessions"]), 1)
        self.assertIsInstance(results["/api/approvals"][1].get("approvals"), list)
        pulse_body = results["/api/pulse/status"][1]
        self.assertIn("phase", pulse_body)
        self.assertIn("active_count", pulse_body)
        fleet_body = results["/api/fleet/snapshot"][1]
        self.assertIn("seats", fleet_body)
        self.assertIn("workers", fleet_body)

    def test_cold_spend_guard_and_http_reads_skip_slow_tier1_quota_probes(self) -> None:
        self._write_running_harness_run(
            "run-quota-01",
            [_assistant_event("m1", "deepseek/deepseek-v4.1-flash", inp=80, out=20)],
        )
        self._warm_fleet_beads_cache([{"id": "wp-11", "title": "Quota test bead", "status": "open"}])
        self._seed_persisted_quotas()

        future_ms = int((time.time() + 3600) * 1000)
        future_s = int(time.time() + 3600)
        _server.CLAUDE_CREDENTIALS_PATH.write_text(
            json.dumps({
                "claudeAiOauth": {
                    "accessToken": "sk-ant-test-token",
                    "expiresAt": future_ms,
                    "subscriptionType": "max",
                }
            }),
            encoding="utf-8",
        )
        _server.CODEX_AUTH_PATH.write_text(
            json.dumps({
                "auth_mode": "chatgpt",
                "tokens": {
                    "access_token": _fake_jwt(future_s),
                    "account_id": "acct-test",
                },
            }),
            encoding="utf-8",
        )
        _server._AGY_USAGE_SUBPROCESS_ENABLED = True
        _server._invalidate_spend_guard_cache()
        _server._invalidate_sessions_cache()

        release_probe = threading.Event()
        probe_threads: list[threading.Thread] = []
        probe_lock = threading.Lock()
        probe_hits: list[str] = []

        def _slow_urlopen(req, timeout=5):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "anthropic.com" in url or "chatgpt.com" in url:
                with probe_lock:
                    probe_hits.append(url)
                    probe_threads.append(threading.current_thread())
                release_probe.wait(timeout=2.5)
                raise urllib.error.URLError("simulated slow probe released")
            raise urllib.error.URLError(f"blocked in hermetic test: {url}")

        def _slow_agy_cli(agy_bin, timeout=8.0):
            with probe_lock:
                probe_hits.append("agy_cli")
                probe_threads.append(threading.current_thread())
            release_probe.wait(timeout=2.5)
            return (1, "", "simulated slow cli released")

        try:
            with (
                mock.patch.object(_server.urllib.request, "urlopen", side_effect=_slow_urlopen),
                mock.patch.object(_server, "_run_agy_usage_cli", side_effect=_slow_agy_cli),
                mock.patch.object(_providers, "_find_agy_bin", return_value="agy"),
            ):
                t0 = time.monotonic()
                sessions = _server._list_sessions()
                cold_elapsed = time.monotonic() - t0
                self.assertIsInstance(sessions, list)
                self.assertGreaterEqual(len(sessions), 1)
                self.assertLess(cold_elapsed, LATENCY_BUDGET_S, f"cold _list_sessions took {cold_elapsed:.3f}s")

                st_s, body_s, el_s = self._http_get_json("/api/sessions")
                self.assertEqual(st_s, 200)
                self.assertLess(el_s, LATENCY_BUDGET_S, f"/api/sessions took {el_s:.3f}s")
                self.assertGreaterEqual(len(body_s.get("sessions") or []), 1)

                st_f, body_f, el_f = self._http_get_json("/api/fleet/snapshot")
                self.assertEqual(st_f, 200)
                self.assertLess(el_f, LATENCY_BUDGET_S, f"/api/fleet/snapshot took {el_f:.3f}s")
                self.assertIn("seats", body_f)
        finally:
            release_probe.set()
            with probe_lock:
                threads_to_join = list(probe_threads)
            for t in threads_to_join:
                if t is not threading.current_thread():
                    t.join(timeout=5.0)

        # Ensure persisted snapshots answered without waiting for slow Tier 1 probes.
        with _server._SPEND_GUARD_LOCK:
            guard = _server._SPEND_GUARD_CACHE["data"]
        self.assertIsNotNone(guard)

    def test_multimb_active_events_jsonl_concurrent_reads(self) -> None:
        meta_path, ev_path = self._write_running_harness_run(
            "run-big-01",
            [_assistant_event("m1", "deepseek/deepseek-v4.1-flash", inp=100, out=25)],
            padding_bytes=4 * 1024 * 1024,
            label="Big Streaming Worker",
        )
        self.assertGreaterEqual(ev_path.stat().st_size, 4 * 1024 * 1024)
        self._warm_fleet_beads_cache([{"id": "wp-12", "title": "Big log bead", "status": "open"}])

        warmed = _server._list_sessions()
        match = next(s for s in warmed if s.get("run_id") == "run-big-01")
        self.assertEqual(match["stats"]["input_tokens"], 100)
        self.assertEqual(match["stats"]["output_tokens"], 25)

        # Simulate live streaming growth and meta mtime tick.
        with ev_path.open("ab") as fh:
            fh.write((json.dumps(_assistant_event("m2", "deepseek/deepseek-v4.1-flash", inp=200, out=35)) + "\n").encode("utf-8"))
        st_meta = meta_path.stat()
        os.utime(meta_path, ns=(st_meta.st_atime_ns, st_meta.st_mtime_ns + 1_000_000))

        paths = ["/api/sessions", "/api/approvals", "/api/pulse/status", "/api/fleet/snapshot"]
        results = self._run_concurrent_gets(paths)

        for p in paths:
            status, body, elapsed = results[p]
            self.assertEqual(status, 200, f"{p} returned {status}: {body}")
            self.assertLess(elapsed, LATENCY_BUDGET_S, f"{p} took {elapsed:.3f}s (budget {LATENCY_BUDGET_S}s)")

        pulse_body = results["/api/pulse/status"][1]
        self.assertGreaterEqual(pulse_body.get("active_count", 0), 1)

        sess_list = results["/api/sessions"][1]["sessions"]
        big_sess = next(s for s in sess_list if s.get("run_id") == "run-big-01")
        self.assertEqual(big_sess["status"], "running")
        self.assertEqual(big_sess["stats"]["input_tokens"], 300)
        self.assertEqual(big_sess["stats"]["output_tokens"], 60)

    def test_approvals_empty_fast_path_bypasses_list_sessions(self) -> None:
        self.assertFalse(_server._APPROVALS.has_pending())
        with mock.patch.object(_server, "_list_sessions", side_effect=AssertionError("should bypass _list_sessions")) as spy:
            status, body, elapsed = self._http_get_json("/api/approvals")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "approvals": [], "count": 0})
        self.assertLess(elapsed, LATENCY_BUDGET_S)
        self.assertEqual(spy.call_count, 0)

    def test_pulse_get_status_calls_list_sessions_once_and_excludes_den_lead(self) -> None:
        sample_sessions = [
            {"id": "harness:den-lead-1", "status": "running", "role": "alpha", "label": "Den Lead"},
            {"id": "harness:worker-1", "status": "running", "role": "pup", "label": "Worker 1"},
            {"id": "harness:done-1", "status": "done", "role": "pup", "label": "Done Worker"},
        ]
        ctrl = _pulse.PulseController(
            _server,
            repo_dir=self.tmp,
            boot_sha="deadbeef",
            drift_provider=lambda _sha: 0,
        )
        with (
            mock.patch.object(_projects, "load_den_lead", return_value={"thread_id": "harness:den-lead-1"}),
            mock.patch.object(_server, "_list_sessions", return_value=sample_sessions) as list_spy,
            mock.patch.object(_server, "_is_session_busy", return_value=False),
        ):
            status = ctrl.get_status()

        self.assertEqual(list_spy.call_count, 1)
        call = list_spy.call_args
        self.assertNotEqual(call.kwargs.get("use_cache"), False)
        self.assertEqual(status["active_count"], 1)

    def test_fleet_beads_stale_while_revalidate_and_survives_keep_stale_invalidate(self) -> None:
        beads_dir = self.project_dir / ".beads"
        beads_dir.mkdir(parents=True, exist_ok=True)
        norm_cwd = self._warm_fleet_beads_cache([{"id": "wp-1", "title": "Initial"}])

        _server._invalidate_sessions_cache(keep_stale=True)
        with _server._FLEET_ADAPTER_CACHE_LOCK:
            self.assertIn(norm_cwd, _server._FLEET_BEADS_CACHE)
            # Age past TTL but keep within stale-while-revalidate window.
            stale_ts = time.monotonic() - (_server._FLEET_BEADS_CACHE_TTL_S + 5.0)
            _server._FLEET_BEADS_CACHE[norm_cwd] = (stale_ts, [{"id": "wp-1", "title": "Initial"}])

        refresh_started = threading.Event()
        release_refresh = threading.Event()

        def _slow_fetch(cwd):
            refresh_started.set()
            release_refresh.wait(timeout=2.0)
            return [{"id": "wp-2", "title": "Fresh"}]

        with mock.patch.object(_server, "_fetch_beads_for_fleet_sync", side_effect=_slow_fetch):
            t0 = time.monotonic()
            stale_result = _server._list_beads_for_fleet(str(self.project_dir))
            elapsed = time.monotonic() - t0
            self.assertEqual(stale_result, [{"id": "wp-1", "title": "Initial"}])
            self.assertLess(elapsed, LATENCY_BUDGET_S)
            self.assertTrue(refresh_started.wait(timeout=2.0), "background beads refresh did not start")
            release_refresh.set()

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with _server._FLEET_ADAPTER_CACHE_LOCK:
                    if norm_cwd not in _server._FLEET_BEADS_INFLIGHT:
                        break
                time.sleep(0.01)

            fresh_result = _server._list_beads_for_fleet(str(self.project_dir))

        self.assertEqual(fresh_result, [{"id": "wp-2", "title": "Fresh"}])

    def test_antigravity_store_bounds_cold_parsing_by_mtime(self) -> None:
        base_epoch = time.time() - 10_000
        total_convs = 120
        for i in range(total_convs):
            conv_id = f"conv-{i:04d}-test"
            logs_dir = self.brain_dir / conv_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            transcript = logs_dir / "transcript.jsonl"
            ts_iso = _agy_store._epoch_iso(base_epoch + i * 10)
            transcript.write_text(
                "\n".join([
                    json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": f"Task {i}", "created_at": ts_iso}),
                    json.dumps({"type": "PLANNER_RESPONSE", "model": "antigravity-flash", "output_tokens": 10, "created_at": ts_iso}),
                ]) + "\n",
                encoding="utf-8",
            )
            mtime = base_epoch + i * 10
            os.utime(transcript, (mtime, mtime))

        _agy_store._SUMMARY_CACHE.clear()
        with mock.patch.object(_agy_store, "_parse_transcript_full", wraps=_agy_store._parse_transcript_full) as parse_spy:
            sessions = _agy_store.list_antigravity_sessions(brain_dir=self.brain_dir, limit=5)

        self.assertEqual(len(sessions), 5)
        expected_ids = [f"conv-{i:04d}-test" for i in range(total_convs - 1, total_convs - 6, -1)]
        self.assertEqual([s["session_id"] for s in sessions], expected_ids)
        self.assertLessEqual(parse_spy.call_count, 45)
        self.assertLess(parse_spy.call_count, total_convs)

    def test_pulse_drift_stale_while_revalidate_nonblocking(self) -> None:
        ctrl = _pulse.PulseController(
            _server,
            repo_dir=self.tmp,
            boot_sha="aaaa1111",
            drift_provider=None,
            drift_cache_ttl_s=1.0,
        )
        with (
            mock.patch.object(_pulse, "detect_git_head", return_value="aaaa1111"),
            mock.patch.object(_pulse, "count_git_drift", return_value=0),
        ):
            d0, sha0 = ctrl.get_drift_commits()
        self.assertEqual((d0, sha0), (0, "aaaa1111"))

        # Age cache past TTL so SWR kicks in.
        with ctrl._lock:
            ctrl._drift_checked_mono = time.monotonic() - 10.0

        started = threading.Event()
        release = threading.Event()

        def _slow_head(_repo):
            started.set()
            release.wait(timeout=2.0)
            return "bbbb2222"

        with (
            mock.patch.object(_pulse, "detect_git_head", side_effect=_slow_head),
            mock.patch.object(_pulse, "count_git_drift", return_value=3),
        ):
            t0 = time.monotonic()
            d_stale, sha_stale = ctrl.get_drift_commits()
            elapsed = time.monotonic() - t0
            self.assertEqual((d_stale, sha_stale), (0, "aaaa1111"))
            self.assertLess(elapsed, LATENCY_BUDGET_S)
            self.assertTrue(started.wait(timeout=2.0), "async drift refresh did not start")
            release.set()

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with ctrl._lock:
                    if not ctrl._drift_refresh_inflight:
                        break
                time.sleep(0.01)

            d_fresh, sha_fresh = ctrl.get_drift_commits()
        self.assertEqual((d_fresh, sha_fresh), (3, "bbbb2222"))


if __name__ == "__main__":
    unittest.main()
