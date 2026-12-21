"""Hermetic latency & concurrency regression suite for the sessions/config fast paths (wp-fat.2).

Proves the wp-fat.2 caching contract end to end, with no network, no subprocess and no
live WolfeDen state:

1. A fresh sessions snapshot is served on a pure-time key: ``.meta.json`` mutations inside
   the TTL never trigger ``_runs_meta_signature`` or a rescan; aging past the TTL serves
   the stale snapshot instantly while a single-flight background refresh picks the change up.
2. ``_list_sessions(copy=False)`` hands out the shared read-only snapshot (identity, zero
   clones) while ``copy=True`` returns isolated copies.
3. Rotated-shift auto-archive runs on the background sweep, never on the read path: the
   read only annotates ``live_target_id``/``can_reply`` and leaves ``wolfeden.json`` alone.
4. ``GET /api/sessions`` filters archived sessions (by id, by alias id and by the direct
   ``archived`` flag) behind ``?include_archived=0|false`` and honours weak-ETag
   ``If-None-Match`` (weak, strong, comma-list and mismatched forms) with a bodiless 304.
5. ``GET /api/config`` stays under 200ms while ``_SESSIONS_SCAN_LOCK`` is held by a 2.0s
   slow scan and the quota probes stall.
6. ``GET /api/pulse/status`` never runs git on the HTTP handler thread (stale drift cache
   serves instantly, refresh happens off-thread, before and after ``invalidate_drift_cache``)
   and ``GET /api/server/restart/status`` reads the session cache at most once, never with
   ``use_cache=False``, always with ``copy=False``.
7. ``/api/approvals`` answers in <50ms with zero session scans (empty and populated),
   ``/api/projects`` stays under 150ms while an uncached scan is blocked, and
   ``/api/providers`` serves the stale provider map instantly while refreshing in the
   background (stale-while-revalidate).

Every test runs inside ``install_test_sandbox()`` with per-test temp dirs, saved/restored
module globals and cleaned caches (see ``tests/test_session_stall_regression.py`` for the
pattern this file follows).
"""

from __future__ import annotations

import datetime
import http.client
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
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
import server as _server  # noqa: E402


class _QuietHandler(_server.WolfeDenHandler):
    def log_message(self, format, *args):  # noqa: A002
        return


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    _server._invalidate_providers_cache()
    _agy_store._SUMMARY_CACHE.clear()
    _agy_store._ITEMS_CACHE.clear()


class _BasePerfFat2Test(unittest.TestCase):
    """Sandboxed WolfeDen HTTP server + per-test temp state, per the stall-regression pattern."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-perf-fat2-")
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

        # Keep the suite hermetic: no live localhost socket probes.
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

    # -- helpers ---------------------------------------------------------

    def _http_get(self, path: str, headers: dict | None = None, timeout: float = 5.0):
        """GET via http.client; returns (status, raw_bytes, lowercased_headers, elapsed_s)."""
        t0 = time.monotonic()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            hdrs = {str(k).lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()
        elapsed = time.monotonic() - t0
        return status, raw, hdrs, elapsed

    def _http_get_json(self, path: str, headers: dict | None = None, timeout: float = 5.0):
        status, raw, hdrs, elapsed = self._http_get(path, headers=headers, timeout=timeout)
        body = json.loads(raw.decode("utf-8")) if raw else None
        return status, body, hdrs, elapsed

    def _write_harness_session(self, run_id: str, meta: dict | None = None) -> pathlib.Path:
        base = {
            "run_id": run_id,
            "status": "done",
            "role": "pup",
            "model": "claude-opus",
            "cwd": str(self.project_dir),
            "label": run_id,
            "started_at": _utc_now_iso(),
            "updated_at": _utc_now_iso(),
        }
        if meta:
            base.update(meta)
        meta_path = self.runs_dir / ("%s.meta.json" % run_id)
        ev_path = self.runs_dir / ("%s.events.jsonl" % run_id)
        meta_path.write_text(json.dumps(base, indent=2) + "\n", encoding="utf-8", newline="\n")
        ev_path.write_text("", encoding="utf-8", newline="\n")
        return meta_path

    def _warm_sessions_cache(self, attempts: int = 4) -> list[dict]:
        """Populate the sessions TTL cache and return the served snapshot.

        The first real scan of a test can rewrite projects.json once (den-lead
        normalization in the projects module), which changes the env fingerprint
        mid-scan and makes ``_store_sessions_cache_if_valid`` drop that snapshot.
        Re-scan until the cache actually holds one so measured calls hit the
        fresh path instead of a cold blocking scan.
        """
        last: list[dict] = []
        for _ in range(attempts):
            _server._invalidate_sessions_cache()
            last = _server._list_sessions()
            with _server._SESSIONS_CACHE_LOCK:
                if _server._SESSIONS_CACHE["data"] is not None:
                    return last
        raise AssertionError("sessions cache never populated while warming")

    @staticmethod
    def _spin_until(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return bool(predicate())

    def _warm_sessions_until_fresh(self, max_rounds: int = 6) -> None:
        """Warm the sessions cache until one round is served fresh (zero scans).

        A single cold ``_list_sessions()`` does not guarantee the store sticks:
        first-scan side effects can move the env fingerprint mid-scan, and
        ``_store_sessions_cache_if_valid`` then silently drops the snapshot. Keep
        calling the cached path under an uncached spy until one round makes zero
        uncached calls — that round was served fresh, so the cache is warm and the
        measurements that follow are deterministic.
        """
        real_uncached = _server._list_sessions_uncached
        for _round in range(max_rounds):
            scans: list[int] = []

            def _spy(*args, **kwargs):
                scans.append(1)
                return real_uncached(*args, **kwargs)

            _server._list_sessions_uncached = _spy
            try:
                _server._list_sessions()
            finally:
                _server._list_sessions_uncached = real_uncached
            if not scans:
                return
        self.fail("sessions cache never went fresh after %d warm rounds" % max_rounds)


class PerfFat2SessionsConfigTests(_BasePerfFat2Test):

    def test_sessions_pure_time_swr_ignores_meta_mutation_within_ttl(self):
        # Default TTL/stale window per the wp-fat.2 contract.
        self.assertAlmostEqual(_server._SESSIONS_CACHE_TTL_SECONDS, 2.0)
        self.assertAlmostEqual(_server._SESSIONS_STALE_MAX_AGE_SECONDS, 30.0)

        self._write_harness_session("pure-time", {"label": "Pure Time Worker"})
        self._warm_sessions_until_fresh()
        first = _server._list_sessions()  # fresh hit: zero scans, zero meta reads
        self.assertEqual([s["id"] for s in first], ["harness:pure-time"])

        # Mutate the run meta on disk INSIDE the TTL window.
        meta_path = self.runs_dir / "pure-time.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["label"] = "MUTATED-LABEL"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        orig_sig = _server._runs_meta_signature
        orig_uncached = _server._list_sessions_uncached
        sig_calls: list[int] = []
        uncached_calls: list[int] = []

        def _boom_sig(*args, **kwargs):
            sig_calls.append(1)
            raise AssertionError("_runs_meta_signature must not run on a fresh pure-time hit")

        def _spy_uncached(*args, **kwargs):
            uncached_calls.append(1)
            return orig_uncached(*args, **kwargs)

        _server._runs_meta_signature = _boom_sig
        _server._list_sessions_uncached = _spy_uncached
        try:
            second = _server._list_sessions()
        finally:
            _server._runs_meta_signature = orig_sig
            _server._list_sessions_uncached = orig_uncached

        self.assertEqual(sig_calls, [], "fresh hit recomputed the runs-meta signature")
        self.assertEqual(uncached_calls, [], "fresh hit rescanned the runs dir")
        # The served snapshot predates the on-disk mutation: pure-time key, no meta scan.
        self.assertEqual(second[0]["label"], "Pure Time Worker")

        # --- Age past the 2s TTL but inside the 30s stale window: serve stale instantly,
        # refresh in the background (single flight), cache updates once the scan lands.
        with _server._SESSIONS_CACHE_LOCK:
            _server._SESSIONS_CACHE["ts"] = time.monotonic() - 5.0
        release = threading.Event()
        started = threading.Event()
        orig_uncached = _server._list_sessions_uncached

        def _slow_scan(*args, **kwargs):
            started.set()
            if not release.wait(5.0):
                raise AssertionError("slow background scan was never released")
            return orig_uncached(*args, **kwargs)

        _server._list_sessions_uncached = _slow_scan
        try:
            t0 = time.monotonic()
            stale = _server._list_sessions()
            elapsed = time.monotonic() - t0
            print("[perf-fat2] sessions stale serve: %.4fs (budget 0.15)" % elapsed)
            self.assertLess(elapsed, 0.15, "stale snapshot served too slowly: %.3fs" % elapsed)
            self.assertEqual(stale[0]["label"], "Pure Time Worker")
            self.assertTrue(started.wait(2.0), "single-flight background refresh never started")
            self.assertTrue(_server._SESSIONS_REFRESH_INFLIGHT or not started.is_set())
        finally:
            release.set()
            self.assertTrue(
                self._spin_until(lambda: not _server._SESSIONS_REFRESH_INFLIGHT),
                "background sessions refresh never finished",
            )
            _server._list_sessions_uncached = orig_uncached

        # The refreshed snapshot picked up the on-disk mutation.
        self.assertTrue(
            self._spin_until(
                lambda: (_server._SESSIONS_CACHE["data"] or [{}])[0].get("label") == "MUTATED-LABEL"
            ),
            "refreshed cache did not pick up the mutated meta",
        )

    def test_list_sessions_copy_false_returns_shared_readonly_snapshot(self):
        self._write_harness_session("snap-a", {"label": "Snap A"})
        self._write_harness_session("snap-b", {"label": "Snap B"})
        self._warm_sessions_until_fresh()  # warm until one round is served fresh (zero scans)

        orig_clone = _server._clone_session_list
        clone_calls: list[int] = []

        def _spy_clone(sessions, *args, **kwargs):
            clone_calls.append(1)
            return orig_clone(sessions, *args, **kwargs)

        _server._clone_session_list = _spy_clone
        try:
            snap1 = _server._list_sessions(copy=False)
            snap2 = _server._list_sessions(copy=False)
            self.assertIs(snap1, snap2, "copy=False must hand out the shared snapshot")
            self.assertEqual(len(snap1), 2)
            self.assertIs(snap1[0], snap2[0], "copy=False must share entry objects too")
            self.assertEqual(clone_calls, [], "copy=False must not clone")

            cloned = _server._list_sessions(copy=True)
            self.assertIsNot(cloned, snap1)
            self.assertGreaterEqual(len(clone_calls), 1)
            self.assertEqual([s["id"] for s in cloned], [s["id"] for s in snap1])
            self.assertIsNot(cloned[0], snap1[0])
            orig_label = snap1[0]["label"]
            cloned[0]["label"] = "MUTATED"
            self.assertEqual(cloned[0]["label"], "MUTATED")
            self.assertEqual(snap1[0]["label"], orig_label, "clone mutation leaked into the snapshot")
        finally:
            _server._clone_session_list = orig_clone

    def test_rotated_shift_sweep_runs_off_read_path(self):
        cfg_path = _server.WOLFEDEN_CONFIG_PATH
        cfg_path.write_text(json.dumps({"archived_ids": []}) + "\n", encoding="utf-8")
        self._write_harness_session("rot-old", {
            "label": "Rot Old", "status": "done", "rotated_to": "harness:rot-live",
        })
        self._write_harness_session("rot-live", {"label": "Rot Live", "status": "done"})

        warm_pool = mock.MagicMock()
        warm_pool.is_busy.return_value = False
        warm_pool.is_warm.return_value = False
        warm_pool.info.return_value = None
        patches = [
            mock.patch.object(_server, "_WARM_POOL", warm_pool),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]),
            mock.patch.object(_server, "_attach_git_pr", return_value=None),
            mock.patch.object(_server, "_compute_spend_guard", return_value={}),
            mock.patch.object(_server, "_launch_worker",
                              side_effect=AssertionError("read path must not spawn workers")),
            mock.patch.object(_server, "_spawn_agy_run_thread",
                              side_effect=AssertionError("read path must not spawn agy workers")),
            mock.patch.object(_server, "_spawn_claude_reply",
                              side_effect=AssertionError("read path must not spawn claude replies")),
        ]
        for p in patches:
            p.start()
        try:
            _server._invalidate_sessions_cache()
            sessions = _server._list_sessions(use_cache=False)
            by_id = {s["id"]: s for s in sessions}
            self.assertEqual(by_id["harness:rot-old"]["live_target_id"], "harness:rot-live")
            self.assertFalse(by_id["harness:rot-old"]["can_reply"])
            self.assertTrue(by_id["harness:rot-live"]["can_reply"])

            # The read path annotates rotated shifts read-only: wolfeden.json untouched.
            saved_before = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_before.get("archived_ids"), [])

            # The auto-archive lives on the background sweep, driven explicitly here.
            _server._run_rotated_shift_sweep_once()

            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("harness:rot-old", saved["archived_ids"])
            self.assertNotIn("harness:rot-live", saved["archived_ids"])
        finally:
            for p in reversed(patches):
                p.stop()

    def test_api_sessions_include_archived_filter_and_etag_304(self):
        archived_by_id = ["harness:aid-%02d" % i for i in range(35)]
        alias_sessions = ["harness:alias-%d" % i for i in range(3)]
        alias_ids = ["harness:alx-%d" % i for i in range(3)]
        direct_archived = ["harness:dir-%d" % i for i in range(2)]
        active = ["harness:act-%d" % i for i in range(3)]

        cfg_path = _server.WOLFEDEN_CONFIG_PATH
        cfg_path.write_text(
            json.dumps({"archived_ids": archived_by_id + alias_ids}) + "\n", encoding="utf-8"
        )

        synthetic = []
        for sid in archived_by_id:
            synthetic.append({"id": sid, "label": sid, "display_title": sid,
                              "status": "done", "can_reply": False})
        for sid, alias in zip(alias_sessions, alias_ids):
            synthetic.append({"id": sid, "label": sid, "display_title": sid,
                              "status": "done", "can_reply": False, "alias_ids": [alias]})
        for sid in direct_archived:
            synthetic.append({"id": sid, "label": sid, "display_title": sid,
                              "status": "done", "can_reply": False, "archived": True})
        for sid in active:
            synthetic.append({"id": sid, "label": sid, "display_title": sid,
                              "status": "done", "can_reply": True})
        self.assertEqual(len(synthetic), 43)

        orig_uncached = _server._list_sessions_uncached
        _server._list_sessions_uncached = lambda *a, **k: [dict(s) for s in synthetic]
        try:
            _server._invalidate_sessions_cache()
            status, raw, hdrs, elapsed = self._http_get("/api/sessions")
            self.assertEqual(status, 200, raw[:400])
            body = json.loads(raw.decode("utf-8"))
            self.assertEqual(len(body["sessions"]), 43)
            etag_full = hdrs.get("etag", "")
            self.assertTrue(etag_full.startswith('W/"') and etag_full.endswith('"'), etag_full)
            self.assertEqual(hdrs.get("cache-control"), "no-cache")
            self.assertGreater(len(raw), 0)

            for filt in ("?include_archived=0", "?include_archived=false"):
                status, raw_f, hdrs_f, _ = self._http_get("/api/sessions" + filt)
                self.assertEqual(status, 200, raw_f[:400])
                body_f = json.loads(raw_f.decode("utf-8"))
                self.assertEqual(sorted(s["id"] for s in body_f["sessions"]), sorted(active))
                self.assertLess(len(raw_f), len(raw), "filtered payload must be strictly smaller")
                etag_f = hdrs_f.get("etag", "")
                self.assertTrue(etag_f.startswith('W/"') and etag_f.endswith('"'), etag_f)
                self.assertNotEqual(etag_f, etag_full)

            # Weak ETag round trip -> 304 with an empty body.
            status, raw304, hdrs304, _ = self._http_get(
                "/api/sessions", headers={"If-None-Match": etag_full})
            self.assertEqual(status, 304)
            self.assertEqual(raw304, b"")
            self.assertEqual(hdrs304.get("etag"), etag_full)

            # Strong form (no W/ prefix) still validates.
            strong = etag_full[len('W/'):]
            status, raw_s, _, _ = self._http_get(
                "/api/sessions", headers={"If-None-Match": strong})
            self.assertEqual(status, 304)
            self.assertEqual(raw_s, b"")

            # Comma-separated list containing the etag validates.
            status, _, _, _ = self._http_get(
                "/api/sessions", headers={"If-None-Match": '"other", %s' % etag_full})
            self.assertEqual(status, 304)

            # Mismatched etag -> full 200.
            status, raw_m, hdrs_m, _ = self._http_get(
                "/api/sessions", headers={"If-None-Match": '"deadbeef"'})
            self.assertEqual(status, 200, raw_m[:400])
            self.assertEqual(len(json.loads(raw_m.decode("utf-8"))["sessions"]), 43)
            self.assertTrue(hdrs_m.get("etag", "").startswith('W/"'))
        finally:
            _server._list_sessions_uncached = orig_uncached
            _server._invalidate_sessions_cache()

    def test_api_config_under_200ms_during_slow_scan_and_slow_quota_probes(self):
        self._write_harness_session("cfg-worker", {"label": "Cfg Worker"})
        # Warm every cache the config path touches: a stored sessions snapshot
        # (use_cache=False never populates the cache) plus the spend guard compute.
        self._warm_sessions_until_fresh()
        warm_cfg = _server._get_ui_config()
        self.assertIsInstance(warm_cfg, dict)

        # Age the spend guard past its 15s fresh window (wall clock), inside the 300s stale one.
        with _server._SPEND_GUARD_LOCK:
            _server._SPEND_GUARD_CACHE["ts"] = time.time() - 20.0

        # Hold _SESSIONS_SCAN_LOCK with a slow scan for as long as the test needs.
        release_scan = threading.Event()
        scan_started = threading.Event()
        orig_uncached = _server._list_sessions_uncached

        def _slow_uncached(*args, **kwargs):
            scan_started.set()
            if not release_scan.wait(5.0):
                raise AssertionError("slow scan was never released")
            return orig_uncached(*args, **kwargs)

        def _scan_holder():
            with _server._SESSIONS_SCAN_LOCK:
                _server._list_sessions_uncached()

        # Block the quota probes so any background refresh stalls far past the budget.
        release_quota = threading.Event()

        def _slow_agy(agy_bin, timeout=8.0):
            release_quota.wait(5.0)
            return (1, "", "blocked by test")

        def _slow_urlopen(*args, **kwargs):
            release_quota.wait(5.0)
            raise OSError("blocked by test")

        _server._list_sessions_uncached = _slow_uncached
        holder = threading.Thread(target=_scan_holder, daemon=True)
        holder.start()
        try:
            self.assertTrue(scan_started.wait(2.0), "slow scan never started under the lock")
            with mock.patch.object(_server, "_run_agy_usage_cli", _slow_agy), \
                 mock.patch.object(urllib.request, "urlopen", _slow_urlopen):
                status, raw, hdrs, elapsed = self._http_get("/api/config")
            self.assertEqual(status, 200, raw[:400])
            print("[perf-fat2] /api/config during held scan: %.4fs (budget 0.20)" % elapsed)
            self.assertLess(elapsed, 0.20, "/api/config took %.3fs during a held scan lock" % elapsed)
            body = json.loads(raw.decode("utf-8"))
            for key in ("default_cwd", "recent_cwds", "spend_guard", "projects",
                        "workload_guard", "den_lead"):
                self.assertIn(key, body)
        finally:
            release_scan.set()
            release_quota.set()
            holder.join(timeout=5.0)
            _server._list_sessions_uncached = orig_uncached
            self.assertTrue(
                self._spin_until(lambda: not _server._SPEND_GUARD_REFRESH_INFLIGHT),
                "spend guard refresh never finished",
            )

        # Config still serves normally once the storm clears.
        status, raw, hdrs, elapsed = self._http_get("/api/config")
        self.assertEqual(status, 200, raw[:400])
        print("[perf-fat2] /api/config after recovery: %.4fs (budget 0.50)" % elapsed)
        self.assertLess(elapsed, 0.5, "/api/config took %.3fs after recovery" % elapsed)

    def test_pulse_status_zero_sync_git_and_restart_status_single_cached_read(self):
        self._write_harness_session("pulse-worker", {"label": "Pulse Worker"})

        ctrl = _pulse.PulseController(
            _server,
            repo_dir=self.tmp,
            boot_sha="aaaa1111",
            drift_provider=None,
            drift_cache_ttl_s=15.0,
        )
        with _server._PULSE_LOCK:
            prev_service = _server._PULSE_SERVICE
            _server._PULSE_SERVICE = ctrl

        # Warm the sessions cache (verified stored) and take one unmeasured pulse GET
        # so first-call handler costs never land on a measured round. Drift is fresh
        # here, so this GET spawns no git refresh.
        self._warm_sessions_cache()
        ctrl._drift_checked_mono = time.monotonic()
        status_pre, raw_pre, _, _ = self._http_get("/api/pulse/status")
        self.assertEqual(status_pre, 200, raw_pre[:300])

        git_idents: list[tuple[str, int]] = []
        handler_idents: list[int] = []
        orig_get_status = _pulse.PulseController.get_status

        def _spy_get_status(self, *args, **kwargs):
            handler_idents.append(threading.get_ident())
            return orig_get_status(self, *args, **kwargs)

        def _make_git_patch(round_tag: str, release: threading.Event):
            def _head(repo_dir):
                git_idents.append(("head-" + round_tag, threading.get_ident()))
                release.wait(5.0)
                return "bbbb2222"  # != boot sha -> the runner also counts drift

            def _count(repo_dir, boot_sha):
                git_idents.append(("count-" + round_tag, threading.get_ident()))
                release.wait(5.0)
                return 3

            return _head, _count

        try:
            with mock.patch.object(_pulse.PulseController, "get_status", _spy_get_status), \
                 mock.patch.object(_pulse, "detect_git_head") as head_mock, \
                 mock.patch.object(_pulse, "count_git_drift") as count_mock:
                # Round 1: drift clock aged past the 15s TTL. The HTTP path must serve the
                # cached drift instantly and refresh off the handler thread.
                release1 = threading.Event()
                head1, count1 = _make_git_patch("r1", release1)
                head_mock.side_effect = head1
                count_mock.side_effect = count1
                ctrl._drift_checked_mono = time.monotonic() - 20.0

                status, raw, hdrs, elapsed = self._http_get("/api/pulse/status")
                self.assertEqual(status, 200, raw[:300])
                print("[perf-fat2] /api/pulse/status stale drift: %.4fs (budget 0.10)" % elapsed)
                self.assertLess(elapsed, 0.10, "pulse status took %.3fs" % elapsed)
                self.assertIsInstance(json.loads(raw.decode("utf-8")), dict)
                self.assertTrue(
                    self._spin_until(lambda: any(tag.startswith("head-r1") for tag, _ in git_idents)),
                    "background drift refresh never started",
                )
                release1.set()
                self.assertTrue(
                    self._spin_until(
                        lambda: any(tag.startswith("count-r1") for tag, _ in git_idents)
                        and not ctrl._drift_refresh_inflight
                    ),
                    "first drift refresh never completed",
                )

                # Round 2: invalidate the drift clock entirely; HTTP still never goes sync.
                release2 = threading.Event()
                head2, count2 = _make_git_patch("r2", release2)
                head_mock.side_effect = head2
                count_mock.side_effect = count2
                ctrl.invalidate_drift_cache()

                status, raw, hdrs, elapsed = self._http_get("/api/pulse/status")
                self.assertEqual(status, 200, raw[:300])
                print("[perf-fat2] /api/pulse/status invalidated: %.4fs (budget 0.10)" % elapsed)
                self.assertLess(elapsed, 0.10, "pulse status (invalidated) took %.3fs" % elapsed)
                self.assertTrue(
                    self._spin_until(lambda: any(tag.startswith("head-r2") for tag, _ in git_idents)),
                    "second drift refresh never started",
                )
                release2.set()
                self.assertTrue(
                    self._spin_until(
                        lambda: any(tag.startswith("count-r2") for tag, _ in git_idents)
                        and not ctrl._drift_refresh_inflight
                    ),
                    "second drift refresh never completed",
                )

                # Git helpers must never have run on an HTTP handler thread. If they had,
                # the blocking patches above would also have blown the latency budgets.
                handler_set = set(handler_idents)
                self.assertTrue(handler_set, "get_status was never observed on a handler thread")
                for tag, ident in git_idents:
                    self.assertNotIn(ident, handler_set, "git ran on the HTTP handler thread (%s)" % tag)
        finally:
            with _server._PULSE_LOCK:
                _server._PULSE_SERVICE = prev_service

        # --- /api/server/restart/status: at most one cached session read, copy=False ---
        self._warm_sessions_until_fresh()  # endpoint must read a fresh snapshot, never a cold scan
        ls_calls: list[dict] = []
        orig_list_sessions = _server._list_sessions

        def _spy_list_sessions(*args, **kwargs):
            ls_calls.append(kwargs)
            return orig_list_sessions(*args, **kwargs)

        _server._list_sessions = _spy_list_sessions
        try:
            status, raw, hdrs, elapsed = self._http_get("/api/server/restart/status")
            self.assertEqual(status, 200, raw[:300])
            print("[perf-fat2] /api/server/restart/status: %.4fs (budget 0.10)" % elapsed)
            self.assertLess(elapsed, 0.10, "restart status took %.3fs" % elapsed)
            self.assertIsInstance(json.loads(raw.decode("utf-8")), dict)
        finally:
            _server._list_sessions = orig_list_sessions

        self.assertLessEqual(len(ls_calls), 1, "restart status read the session cache more than once")
        for kwargs in ls_calls:
            self.assertFalse(kwargs.get("use_cache", True) is False,
                             "restart status forced an uncached session scan")
        if ls_calls:
            self.assertIs(ls_calls[0].get("copy"), False,
                          "restart status should read the shared snapshot (copy=False)")

    def test_approvals_projects_and_providers_fast_swr(self):
        # --- approvals: empty fast path answers with zero session scans ---
        def _boom_sessions(*args, **kwargs):
            raise AssertionError("approvals path must not scan sessions")

        human_hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        with mock.patch.object(_server, "_list_sessions", _boom_sessions):
            status, raw, hdrs, elapsed = self._http_get("/api/approvals", headers=human_hdrs)
            self.assertEqual(status, 200, raw[:300])
            print("[perf-fat2] /api/approvals empty: %.4fs (budget 0.05)" % elapsed)
            self.assertLess(elapsed, 0.05, "empty approvals took %.3fs" % elapsed)
            body = json.loads(raw.decode("utf-8"))
            self.assertEqual(body.get("count"), 0)
            self.assertEqual(body.get("approvals"), [])

            # --- approvals: one pending entry enriched from the name map, still zero scans ---
            self._write_harness_session("pup-ap-1", {"label": "Pup Approval Test"})
            _server._SESSION_NAME_MAP["harness:pup-ap-1"] = "Pup Approval Test"
            _server._APPROVALS.add(
                "harness:pup-ap-1",
                "req-ap-1",
                {"id": "req-ap-1", "kind": "tool_approval", "tool_name": "Bash",
                 "message": "approve?"},
            )
            try:
                # Unmeasured warm-up: the populated path pays one-time lazy costs
                # (projects-state load, name-map enrichment, first git-branch stats)
                # that are not part of the endpoint's steady-state budget.
                status_w, raw_w, _, _ = self._http_get("/api/approvals", headers=human_hdrs)
                self.assertEqual(status_w, 200, raw_w[:300])
                status, raw, hdrs, elapsed = self._http_get("/api/approvals", headers=human_hdrs)
                self.assertEqual(status, 200, raw[:300])
                print("[perf-fat2] /api/approvals populated: %.4fs (budget 0.05)" % elapsed)
                self.assertLess(elapsed, 0.05, "populated approvals took %.3fs" % elapsed)
                body = json.loads(raw.decode("utf-8"))
                self.assertEqual(body.get("count"), 1)
                self.assertEqual(len(body.get("approvals", [])), 1)
                self.assertEqual(body["approvals"][0].get("session_key"), "harness:pup-ap-1")
                self.assertEqual(body["approvals"][0].get("session_name"), "Pup Approval Test")
            finally:
                with _server._APPROVALS._lock:
                    _server._APPROVALS._by_session.clear()
                    _server._APPROVALS._version += 1

        # --- projects: warm caches, then a blocked uncached scan must not stall the endpoint ---
        self._write_harness_session("proj-worker", {"label": "Proj Worker"})
        self._warm_sessions_until_fresh()  # populate the sessions cache (use_cache=False never stores)
        _server._get_ui_config()  # warm the spend guard from the stored snapshot
        release_scan = threading.Event()
        scan_started = threading.Event()
        orig_uncached = _server._list_sessions_uncached

        def _slow_uncached(*args, **kwargs):
            scan_started.set()
            if not release_scan.wait(5.0):
                raise AssertionError("slow scan was never released")
            return orig_uncached(*args, **kwargs)

        _server._list_sessions_uncached = _slow_uncached
        try:
            # Age past the sessions TTL so the projects read takes the stale path and
            # its background refresh lands on the blocked scan.
            with _server._SESSIONS_CACHE_LOCK:
                _server._SESSIONS_CACHE["ts"] = time.monotonic() - 5.0
            status, raw, hdrs, elapsed = self._http_get("/api/projects")
            self.assertEqual(status, 200, raw[:400])
            print("[perf-fat2] /api/projects during blocked scan: %.4fs (budget 0.15)" % elapsed)
            self.assertLess(elapsed, 0.15, "/api/projects took %.3fs during a blocked scan" % elapsed)
            body = json.loads(raw.decode("utf-8"))
            self.assertIsInstance(body.get("projects"), list)
            self.assertTrue(scan_started.wait(2.0), "projects background refresh never hit the scan")
        finally:
            release_scan.set()
            self.assertTrue(
                self._spin_until(lambda: not _server._SESSIONS_REFRESH_INFLIGHT),
                "sessions background refresh never finished",
            )
            _server._list_sessions_uncached = orig_uncached

        # --- providers SWR: stale map served instantly, refresh lands in the background ---
        v1 = {"claude": {"available": True, "v": 1}}
        v2 = {"claude": {"available": True, "v": 2}}
        release_prov = threading.Event()
        prov_started = threading.Event()

        def _detect_v1(probe_local=True, **kwargs):
            return json.loads(json.dumps(v1))

        def _detect_v2(*args, **kwargs):
            prov_started.set()
            release_prov.wait(5.0)
            return json.loads(json.dumps(v2))

        with mock.patch.object(_providers, "detect_providers", side_effect=_detect_v1):
            status, raw, hdrs, elapsed = self._http_get("/api/providers")
            self.assertEqual(status, 200, raw[:300])
            self.assertEqual(json.loads(raw.decode("utf-8"))["providers"]["claude"]["v"], 1)

        # Stale: past the 15s TTL, inside the 300s stale window (monotonic clock).
        with _server._PROVIDERS_CACHE_LOCK:
            _server._PROVIDERS_CACHE["ts"] = time.monotonic() - 20.0

        with mock.patch.object(_providers, "detect_providers", side_effect=_detect_v2):
            status, raw, hdrs, elapsed = self._http_get("/api/providers")
            self.assertEqual(status, 200, raw[:300])
            self.assertEqual(json.loads(raw.decode("utf-8"))["providers"]["claude"]["v"], 1,
                             "stale providers map must be served while refreshing")
            print("[perf-fat2] /api/providers stale SWR: %.4fs (budget 0.10)" % elapsed)
            self.assertLess(elapsed, 0.10, "stale providers GET took %.3fs" % elapsed)
            self.assertTrue(prov_started.wait(2.0), "providers background refresh never started")
            release_prov.set()
            self.assertTrue(
                self._spin_until(lambda: not _server._PROVIDERS_REFRESH_INFLIGHT),
                "providers background refresh never finished",
            )

        status, raw, hdrs, elapsed = self._http_get("/api/providers")
        self.assertEqual(status, 200, raw[:300])
        self.assertEqual(json.loads(raw.decode("utf-8"))["providers"]["claude"]["v"], 2,
                         "refreshed providers map never landed")


if __name__ == "__main__":
    unittest.main()