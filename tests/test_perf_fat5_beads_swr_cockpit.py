"""Hermetic + Playwright performance & correctness suite for wp-fat.5.

Covers:
1. SWR caching (fresh=15s, stale=120s, single-flight background refresh,
   generation-safe mutation invalidation), unified full-list cache keys
   (no limit=500 mismatch), and 300s ``detect_beads_cli()`` caching in
   ``packages/wolfeden/beads_store.py``.
2. Sub-second O(1) ``GET /api/beads/<id>?view=preview`` and
   ``GET /api/beads/batch?ids=...&view=preview`` (< 100 ms on warm cache,
   ZERO ``bd`` subprocesses, skipping Fleet ETA and ``_list_sessions()``),
   cross-project Human/Den Lead batching, project-scoped agent fencing, and
   input validation.
3. Elimination of redundant 2nd ``bd list --limit 500`` and double
   ``_list_sessions()`` calls in ``GET /api/beads?enriched=1`` (< 350 ms).
4. ``/api/cockpit/health`` single-list in-memory ``derive_ready_beads()``
   (ZERO ``bd ready`` subprocesses) + SWR + ``copy=False`` sessions snapshot
   responding in < 250 ms even under simulated slow ``bd`` subprocesses.
5. Frontend Bead Preview Deck (``packages/wolfeden/index.html``): batch fetch
   with backward-compatible fallback, 150ms hover debounce, 5s timeout + Retry,
   AbortController on hover/thread switch, and Playwright Dark/Light E2E.
"""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

NODE = shutil.which("node")

_FAKE_BD_SCRIPT = r'''#!/usr/bin/env python3
import json
import os
import pathlib
import sys
import time

STORE_MAP_PATH = __STORE_MAP_PATH__
LOG_PATH = __LOG_PATH__


def _norm(p):
    return os.path.normcase(str(pathlib.Path(p).resolve()))


def _log(entry):
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _load_map():
    with open(STORE_MAP_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _load_db(db_path):
    if not os.path.isfile(db_path):
        return []
    with open(db_path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _save_db(db_path, rows):
    with open(db_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(rows, fh, indent=2)


def main():
    argv = sys.argv[1:]
    cwd = _norm(os.getcwd())
    if argv and argv[0] in ("--version", "version"):
        _log({"cwd": cwd, "argv": argv, "ts": time.time()})
        print("bd version 1.4.0-fat5")
        return 0

    delay_ms = float(os.environ.get("FAT5_BD_DELAY_MS", "0") or "0")
    if delay_ms > 0:
        time.sleep(delay_ms / 1000.0)

    cmd = argv[0] if argv else ""
    _log({"cwd": cwd, "argv": argv, "ts": time.time()})

    store_map = _load_map()
    info = store_map.get(cwd)
    if not info:
        sys.stderr.write("Error: no beads database found\n")
        return 1

    db_path = info["db"]
    prefix = info.get("prefix", "wp")
    rows = _load_db(db_path)

    if cmd == "list":
        status_f = None
        if "--status" in argv:
            status_f = argv[argv.index("--status") + 1]
        out = list(rows)
        if status_f:
            out = [r for r in out if r.get("status") == status_f]
        print(json.dumps(out))
        return 0

    if cmd == "ready":
        out = [r for r in rows if r.get("status") == "open"]
        print(json.dumps(out))
        return 0

    if cmd == "show":
        bid = argv[1] if len(argv) > 1 else ""
        found = [r for r in rows if str(r.get("id")) == bid]
        if not found:
            sys.stderr.write(f"Issue {bid} not found\n")
            return 1
        print(json.dumps(found))
        return 0

    if cmd == "update":
        bid = argv[1] if len(argv) > 1 else ""
        target = next((r for r in rows if str(r.get("id")) == bid), None)
        if target is None:
            sys.stderr.write(f"Issue {bid} not found\n")
            return 1
        if "--title" in argv:
            target["title"] = argv[argv.index("--title") + 1]
        if "--status" in argv:
            target["status"] = argv[argv.index("--status") + 1]
        _save_db(db_path, rows)
        print(json.dumps(target))
        return 0

    sys.stderr.write(f"unknown command: {cmd}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


class _FakePrMonitor:
    def list_bindings(self):
        return []


def _run_node(script_path: pathlib.Path, cwd: pathlib.Path) -> subprocess.CompletedProcess:
    kw: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 30,
        "cwd": str(cwd),
    }
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run([NODE, str(script_path)], **kw)


class _Fat5BeadsHarness(unittest.TestCase):
    """Hermetic WolfeDen server with two projects and logging fake `bd`."""

    def setUp(self) -> None:
        reset_server_caches()
        self._tmp_ctx = tempfile.TemporaryDirectory(prefix="wp-fat5-beads-")
        self.addCleanup(self._tmp_ctx.cleanup)
        self.tmp = pathlib.Path(self._tmp_ctx.name).resolve()

        self.repo_wp = self.tmp / "wolfepack-repo"
        self.repo_oa = self.tmp / "other-repo"
        for repo, pfx in ((self.repo_wp, "wp"), (self.repo_oa, "oa")):
            (repo / ".git").mkdir(parents=True)
            (repo / ".beads").mkdir()
            (repo / ".beads" / "metadata.json").write_text(
                json.dumps({"database": "dolt", "dolt_database": pfx}) + "\n",
                encoding="utf-8",
                newline="\n",
            )

        self.db_wp = self.tmp / "db_wp.json"
        self.db_oa = self.tmp / "db_oa.json"
        self.store_map_path = self.tmp / "store_map.json"
        self.bd_log_path = self.tmp / "bd_calls.jsonl"
        self.bd_log_path.write_text("", encoding="utf-8", newline="\n")

        self.db_wp.write_text(
            json.dumps([
                {
                    "id": "wp-fat",
                    "title": "Initiative: System-Wide Performance Budget (<1s)",
                    "status": "in_progress",
                    "priority": 1,
                    "issue_type": "epic",
                    "labels": ["initiative", "performance"],
                    "dependencies": [],
                },
                {
                    "id": "wp-fat.5",
                    "title": "Sub-second Beads-in-Chat & cockpit health",
                    "status": "in_progress",
                    "priority": 1,
                    "issue_type": "bug",
                    "assignee": "rowan",
                    "labels": ["performance", "beads"],
                    "description": "### 1. MISSION\nCut chat Bead preview latency to <100ms.",
                    "dependencies": [{"depends_on_id": "wp-fat", "type": "parent-child"}],
                },
                {
                    "id": "wp-open-ready",
                    "title": "Unblocked ready bead",
                    "status": "open",
                    "priority": 2,
                    "issue_type": "task",
                    "dependencies": [{"depends_on_id": "wp-closed-dep", "type": "blocks"}],
                },
                {
                    "id": "wp-open-blocked",
                    "title": "Blocked by open bead",
                    "status": "open",
                    "priority": 2,
                    "issue_type": "task",
                    "dependencies": [{"depends_on_id": "wp-open-ready", "type": "blocks"}],
                },
                {
                    "id": "wp-closed-dep",
                    "title": "Already closed dependency",
                    "status": "closed",
                    "priority": 2,
                    "issue_type": "task",
                    "dependencies": [],
                },
            ], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        self.db_oa.write_text(
            json.dumps([
                {
                    "id": "oa-101",
                    "title": "Other App Bead",
                    "status": "open",
                    "priority": 2,
                    "issue_type": "task",
                    "dependencies": [],
                }
            ], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        self.store_map_path.write_text(
            json.dumps({
                os.path.normcase(str(self.repo_wp)): {"db": str(self.db_wp), "prefix": "wp"},
                os.path.normcase(str(self.repo_oa)): {"db": str(self.db_oa), "prefix": "oa"},
            }),
            encoding="utf-8",
            newline="\n",
        )

        self.bd_script = self.tmp / "fake_bd_fat5.py"
        self.bd_script.write_text(
            _FAKE_BD_SCRIPT
            .replace("__STORE_MAP_PATH__", repr(str(self.store_map_path)))
            .replace("__LOG_PATH__", repr(str(self.bd_log_path))),
            encoding="utf-8",
            newline="\n",
        )

        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir(parents=True)

        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "WOLFEPACK_BD_BIN",
                "WOLFEPACK_PROJECTS_DIR",
                "WOLFEPACK_DEN_LEAD_PATH",
                "WOLFEPACK_PR_BINDINGS_FILE",
                "WOLFEPACK_RUNTIME_TOKENS_PATH",
                "FAT5_BD_DELAY_MS",
            )
        }
        os.environ["WOLFEPACK_BD_BIN"] = str(self.bd_script)
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        os.environ["WOLFEPACK_DEN_LEAD_PATH"] = str(self.projects_dir / "den-lead.json")
        os.environ["WOLFEPACK_PR_BINDINGS_FILE"] = str(self.tmp / "absent-bindings.json")
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ.pop("FAT5_BD_DELAY_MS", None)
        self.addCleanup(self._restore_env)

        self._patchers = []
        self.addCleanup(self._stop_patchers)

        def _patch(target, attr, **kwargs):
            p = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(p)
            return p.start()

        (self.tmp / "wolfeden.json").write_text(
            json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8", newline="\n"
        )
        _patch(_server, "WOLFEDEN_CONFIG_PATH", new=self.tmp / "wolfeden.json")
        _patch(_server, "RUNTIME_TOKENS_PATH", new=self.tmp / "runtime-tokens-global.json")
        _patch(_server, "WOLFEDEN_TASKS_PATH", new=self.tmp / "tasks.json")
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_projects, "PROJECTS_PATH", new=self.projects_dir / "projects.json")
        _patch(_projects, "PROJECTS_DIR", new=self.projects_dir)
        _patch(_projects, "DEN_LEAD_PATH", new=self.projects_dir / "den-lead.json")
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        _patch(_server, "_get_pr_monitor", return_value=_FakePrMonitor())
        self._sessions_mock = _patch(_server, "_list_sessions", return_value=[])
        reset_server_caches()

        self.proj_wp, _ = _projects.create_project({
            "name": "WolfePack",
            "slug": "wolfepack",
            "root_cwd": str(self.repo_wp),
        })
        self.proj_oa, _ = _projects.create_project({
            "name": "OtherApp",
            "slug": "other-app",
            "root_cwd": str(self.repo_oa),
        })

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._srv_thread.start()
        self.addCleanup(self._teardown_server)

    def _stop_patchers(self) -> None:
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass
        self._patchers.clear()

    def _restore_env(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reset_server_caches()

    def _teardown_server(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self._srv_thread.join(timeout=5)
        # Wait for any in-flight SWR background bd subprocess to exit so Windows
        # does not hold an open cwd handle during TemporaryDirectory cleanup.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with _beads_store._CACHE_LOCK:
                pending = len(_beads_store._BG_REFRESH_INFLIGHT)
            if pending == 0:
                break
            time.sleep(0.05)

    def _clear_bd_log(self) -> None:
        self.bd_log_path.write_text("", encoding="utf-8", newline="\n")

    def _read_bd_log(self) -> list[dict]:
        raw = self.bd_log_path.read_text(encoding="utf-8")
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            if headers is not None:
                hdrs = dict(headers)
            else:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        finally:
            conn.close()
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        return status, parsed


class TestBeadsSwrAndCliCache(_Fat5BeadsHarness):
    def test_detect_beads_cli_cached_300s(self) -> None:
        self._clear_bd_log()
        for _ in range(8):
            res = _beads_store.detect_beads_cli()
            self.assertTrue(res["available"])
            self.assertEqual(res["version"], "bd version 1.4.0-fat5")
        version_calls = [c for c in self._read_bd_log() if c["argv"][:1] in (["--version"], ["version"])]
        self.assertEqual(len(version_calls), 1, f"Expected 1 cached CLI probe, got {version_calls}")

        _beads_store.clear_beads_read_cache()
        res2 = _beads_store.detect_beads_cli()
        self.assertTrue(res2["available"])
        version_calls2 = [c for c in self._read_bd_log() if c["argv"][:1] in (["--version"], ["version"])]
        self.assertEqual(len(version_calls2), 2)

    def test_unified_list_cache_key_eliminates_limit_500_mismatch(self) -> None:
        self._clear_bd_log()
        client = _beads_store.BeadsClient()
        r_full = client.list_beads(self.repo_wp)
        r_500 = client.list_beads(self.repo_wp, limit=500)
        r_2 = client.list_beads(self.repo_wp, limit=2)
        self.assertTrue(r_full["ok"] and r_500["ok"] and r_2["ok"])
        self.assertEqual(r_full["count"], 5)
        self.assertEqual(r_500["count"], 5)
        self.assertEqual(r_2["count"], 2)
        list_calls = [c for c in self._read_bd_log() if c["argv"][:1] == ["list"]]
        self.assertEqual(len(list_calls), 1, f"Unified list key must coalesce limit variants: {list_calls}")

    def test_swr_fresh_stale_singleflight_and_mutation_invalidation(self) -> None:
        call_count = 0
        version = {"n": 1}
        gate = threading.Event()
        gate.set()

        def runner(argv, cwd, timeout):
            nonlocal call_count
            call_count += 1
            if argv[1] == "list":
                gate.wait(timeout=5)
                time.sleep(0.08)
                return (
                    0,
                    json.dumps([{"id": "wp-1", "title": f"v{version['n']}", "status": "open"}]),
                    "",
                )
            if argv[1] == "update":
                version["n"] += 1
                return (0, json.dumps({"id": "wp-1", "title": f"v{version['n']}", "status": "closed"}), "")
            return (0, "bd version 1.4.0", "")

        _beads_store.clear_beads_read_cache()
        client = _beads_store.BeadsClient(bd_bin=["fake-bd"], runner=runner)

        with mock.patch.object(_beads_store, "BEAD_READ_CACHE_TTL_SEC", 0.05), \
             mock.patch.object(_beads_store, "BEAD_READ_CACHE_STALE_SEC", 5.0):
            # Cold fetch populates v1
            r1 = client.list_beads(self.repo_wp)
            self.assertEqual(r1["beads"][0]["title"], "v1")
            self.assertEqual(call_count, 1)

            # Fresh hit -> 0 runner calls
            r2 = client.list_beads(self.repo_wp)
            self.assertEqual(r2["beads"][0]["title"], "v1")
            self.assertEqual(call_count, 1)

            # Enter stale SWR window -> 4 concurrent callers return v1 immediately (< 50ms)
            # and trigger ONLY ONE background refresh to v2.
            time.sleep(0.07)
            version["n"] = 2
            t0 = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                stale_results = [f.result(timeout=5) for f in [pool.submit(client.list_beads, self.repo_wp) for _ in range(4)]]
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 80.0, f"SWR stale hit should return immediately, took {elapsed_ms:.1f}ms")
            for res in stale_results:
                self.assertEqual(res["beads"][0]["title"], "v1")

            # Wait for single-flight background refresh to land v2
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                cur = client.list_beads(self.repo_wp)
                if cur["beads"][0]["title"] == "v2":
                    break
                time.sleep(0.02)
            self.assertEqual(client.list_beads(self.repo_wp)["beads"][0]["title"], "v2")
            self.assertEqual(call_count, 2, "4 stale SWR hits must coalesce into 1 background refresh")

            # Mutation invalidates cache immediately and bumps generation
            upd = client.update_bead(self.repo_wp, "wp-1", status="closed")
            self.assertTrue(upd["ok"])
            r_after = client.list_beads(self.repo_wp)
            self.assertEqual(r_after["beads"][0]["title"], "v3")


class TestFastPreviewBatchAndCockpitHealth(_Fat5BeadsHarness):
    def test_preview_and_batch_o1_warm_under_100ms_zero_bd_zero_eta_zero_sessions(self) -> None:
        pid = self.proj_wp["id"]
        # Warm unified list snapshot with one GET /api/beads
        st_warm, b_warm = self._req("GET", f"/api/beads?project_id={pid}")
        self.assertEqual(st_warm, 200, b_warm)
        self._clear_bd_log()
        self._sessions_mock.reset_mock()

        with mock.patch.object(_beads_store, "compute_beads_eta", side_effect=AssertionError("preview must skip ETA")):
            # Single ?view=preview
            t0 = time.perf_counter()
            st1, b1 = self._req("GET", f"/api/beads/wp-fat.5?project_id={pid}&view=preview")
            dt1_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(st1, 200, b1)
            self.assertEqual(b1["view"], "preview")
            self.assertEqual(b1["project_id"], pid)
            self.assertEqual(b1["bead"]["id"], "wp-fat.5")
            self.assertEqual(b1["bead"]["epic_id"], "wp-fat")
            self.assertLess(dt1_ms, 100.0, f"?view=preview took {dt1_ms:.1f}ms (budget <100ms)")

            # Batch /api/beads/batch?ids=...&view=preview
            t1 = time.perf_counter()
            st2, b2 = self._req(
                "GET",
                f"/api/beads/batch?ids=wp-fat,wp-fat.5,wp-open-ready,zz-404&view=preview&project_id={pid}",
            )
            dt2_ms = (time.perf_counter() - t1) * 1000.0
            self.assertEqual(st2, 200, b2)
            self.assertEqual(b2["view"], "preview")
            self.assertEqual(b2["count"], 3)
            self.assertIn("wp-fat.5", b2["beads"])
            self.assertEqual(b2["projects"]["wp-fat.5"], pid)
            self.assertEqual(b2["missing"], ["zz-404"])
            self.assertLess(dt2_ms, 100.0, f"/api/beads/batch took {dt2_ms:.1f}ms (budget <100ms)")

        # ZERO bd subprocesses and ZERO _list_sessions() calls!
        self.assertEqual(self._read_bd_log(), [], "Warm preview/batch must spawn 0 bd subprocesses")
        self.assertEqual(self._sessions_mock.call_count, 0, "Preview/batch must skip _list_sessions()")

    def test_batch_cross_project_human_and_fenced_agent_and_validation(self) -> None:
        # Human cross-project batch resolves wp-* and oa-* in one request without project_id
        st, body = self._req("GET", "/api/beads/batch?ids=wp-fat.5,oa-101,zz-missing&view=preview")
        self.assertEqual(st, 200, body)
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["projects"]["wp-fat.5"], self.proj_wp["id"])
        self.assertEqual(body["projects"]["oa-101"], self.proj_oa["id"])
        self.assertEqual(body["missing"], ["zz-missing"])

        # Project-scoped agent cannot cross project fence
        tok = _server._issue_thread_token("harness:pup-fence", project_id=self.proj_oa["id"], tier="pup")
        hdrs = {"Authorization": f"Bearer {tok}"}
        st_deny, _ = self._req("GET", f"/api/beads/batch?ids=wp-fat.5&project_id={self.proj_wp['id']}", headers=hdrs)
        self.assertEqual(st_deny, 403)

        # Validation: empty ids, flag injection, >50 ids, invalid view
        self.assertEqual(self._req("GET", "/api/beads/batch?ids=")[0], 400)
        self.assertEqual(self._req("GET", "/api/beads/batch?ids=--evil")[0], 400)
        too_many = ",".join(f"wp-{i}" for i in range(51))
        self.assertEqual(self._req("GET", f"/api/beads/batch?ids={too_many}")[0], 400)
        self.assertEqual(self._req("GET", "/api/beads/batch?ids=wp-fat.5&view=bogus")[0], 400)

    def test_enriched_beads_single_sessions_snapshot_and_no_second_limit500(self) -> None:
        pid = self.proj_wp["id"]
        # Warm full list first
        self.assertEqual(self._req("GET", f"/api/beads?project_id={pid}")[0], 200)
        self._clear_bd_log()
        self._sessions_mock.reset_mock()

        t0 = time.perf_counter()
        st, body = self._req("GET", f"/api/beads?project_id={pid}&enriched=1")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(st, 200, body)
        self.assertIn("timeline_summary", body)
        self.assertLess(dt_ms, 350.0, f"/api/beads?enriched=1 took {dt_ms:.1f}ms (budget <350ms)")
        # The Beads route itself must read _list_sessions(copy=False) ONLY ONCE
        # (reusing that snapshot across _enrich_beads + build_timeline_summary).
        readonly_calls = [
            c for c in self._sessions_mock.call_args_list if c.kwargs.get("copy") is False
        ]
        self.assertEqual(
            len(readonly_calls),
            1,
            f"Expected 1 _list_sessions(copy=False) call in /api/beads?enriched=1, got {self._sessions_mock.call_args_list}",
        )
        self.assertEqual(self._read_bd_log(), [], "Warm enriched list should reuse unified cache")

    def test_cockpit_health_single_list_derivation_and_under_250ms_with_slow_bd(self) -> None:
        pid = self.proj_wp["id"]
        self._clear_bd_log()
        self._sessions_mock.reset_mock()

        # Cold /api/cockpit/health: 1 --version (cached 300s) + 1 list --all + ZERO bd ready!
        st1, snap1 = self._req("GET", f"/api/cockpit/health?project_id={pid}")
        self.assertEqual(st1, 200, snap1)
        self.assertTrue(snap1["ok"])
        self.assertTrue(snap1["dag"]["available"])
        self.assertIsNone(snap1["dag"]["error"])
        # In-memory ready derivation: wp-open-ready has closed dep -> READY; wp-open-blocked has open dep -> NOT ready.
        self.assertEqual([b["id"] for b in snap1["dag"]["ready_tasks"]], ["wp-open-ready"])
        self.assertEqual(snap1["dag"]["ready_count"], 1)
        self.assertEqual(self._sessions_mock.call_args.kwargs.get("copy"), False)

        calls = self._read_bd_log()
        ready_calls = [c for c in calls if c["argv"][:1] == ["ready"]]
        list_calls = [c for c in calls if c["argv"][:1] == ["list"]]
        self.assertEqual(ready_calls, [], f"/api/cockpit/health must NEVER spawn bd ready: {calls}")
        self.assertEqual(len(list_calls), 1, f"Expected 1 list call, got {calls}")

        # Now simulate a very slow (600ms) bd subprocess in the SWR stale window:
        # /api/cockpit/health MUST respond in < 250ms immediately from stale SWR cache!
        os.environ["FAT5_BD_DELAY_MS"] = "600"
        with mock.patch.object(_beads_store, "BEAD_READ_CACHE_TTL_SEC", 0.02), \
             mock.patch.object(_beads_store, "BEAD_READ_CACHE_STALE_SEC", 120.0):
            time.sleep(0.04)
            t0 = time.perf_counter()
            st2, snap2 = self._req("GET", f"/api/cockpit/health?project_id={pid}")
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(st2, 200, snap2)
            self.assertEqual(snap2["dag"]["ready_count"], 1)
            self.assertLess(
                dt_ms,
                250.0,
                f"SWR /api/cockpit/health must respond <250ms even with 600ms bd delay, took {dt_ms:.1f}ms",
            )

    def test_cross_project_batch_partial_failure_returns_errors_not_missing(self) -> None:
        _beads_store.clear_beads_read_cache()
        orig_run_json = _beads_store.BeadsClient._run_json
        wp_norm = os.path.normcase(str(self.repo_wp.resolve()))

        def _flaky_run_json(client_self, project_cwd, args, *, timeout=None):
            cwd_norm = os.path.normcase(str(pathlib.Path(project_cwd).resolve()))
            if cwd_norm == wp_norm and args[:1] == ["list"]:
                return {
                    "ok": False,
                    "code": "bd_error",
                    "error": "simulated dolt lock timeout",
                    "returncode": 1,
                    "stderr": "dolt lock timeout",
                    "stdout": "",
                }
            return orig_run_json(client_self, project_cwd, args, timeout=timeout)

        with mock.patch.object(_beads_store.BeadsClient, "_run_json", _flaky_run_json):
            st, body = self._req("GET", "/api/beads/batch?ids=wp-fat.5,oa-101,zz-999&view=preview")
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertIn("oa-101", body.get("beads") or {})
        self.assertNotIn("wp-fat.5", body.get("missing") or [], "failing project ID must NEVER be reported missing")
        self.assertIn("zz-999", body.get("missing") or [])
        errors = body.get("errors") or {}
        self.assertIn("wp-fat.5", errors, body)
        self.assertEqual(errors["wp-fat.5"].get("code"), "bd_error")
        self.assertEqual(errors["wp-fat.5"].get("project_id"), self.proj_wp["id"])

    def test_cold_cockpit_health_timeout_bound_degrades_gracefully(self) -> None:
        _beads_store.clear_beads_read_cache()
        self.assertLessEqual(_beads_store.COCKPIT_BD_TIMEOUT_SEC, 8.0)
        self.assertLessEqual(
            min(_beads_store.DETECT_BD_TIMEOUT_SEC, 3.0) + _beads_store.COCKPIT_BD_TIMEOUT_SEC,
            11.0,
        )

        recorded_detect_timeouts: list[float] = []

        def _spy_detect(bd_bin=None, *, timeout=_beads_store.DETECT_BD_TIMEOUT_SEC, runner=None):
            recorded_detect_timeouts.append(float(timeout))
            return {"available": False, "error": "spy-offline"}

        with mock.patch.object(_beads_store, "detect_beads_cli", _spy_detect):
            _beads_store.build_cockpit_snapshot(self.proj_wp)
        self.assertEqual(len(recorded_detect_timeouts), 1)
        self.assertLessEqual(recorded_detect_timeouts[0], 3.0)

        def _stalling_runner(argv, cwd, timeout):
            if any(tok in ("--version", "version") for tok in argv):
                return (0, "bd version 1.4.0", "")
            raise subprocess.TimeoutExpired(argv, timeout)

        client = _beads_store.BeadsClient(
            bd_bin=["fake-bd"],
            runner=_stalling_runner,
            timeout=_beads_store.COCKPIT_BD_TIMEOUT_SEC,
        )
        t0 = time.perf_counter()
        snap = _beads_store.build_cockpit_snapshot(self.proj_wp, client=client)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(snap.get("ok"))
        self.assertFalse(snap["dag"]["available"])
        self.assertIn("timed out", str(snap["dag"].get("error") or "").lower())
        self.assertLess(elapsed_ms, 12000.0)


class TestFrontendBeadPreviewBatchAndDebounce(unittest.TestCase):
    @unittest.skipUnless(NODE, "node is not installed")
    def test_batch_fallback_debounce_timeout_and_abort_in_node(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        m_start = html.index("// --- Native Inline Bead Ref Highlighting")
        m_end = html.index("// --- End Native Inline Bead Ref Highlighting")
        pure_src = html[m_start:m_end]
        w_start = html.index("// --- Browser wiring for Native Inline Bead Ref Highlighting")
        w_end = html.index("// --- End Browser wiring for Native Inline Bead Ref Highlighting")
        wiring_src = html[w_start:w_end]

        js = f"""
function esc(s) {{ return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }}
function assertEq(a, b, msg) {{ if (a !== b) throw new Error(msg + ": got " + JSON.stringify(a) + " expected " + JSON.stringify(b)); }}
{pure_src}

(async function () {{
  // 1. fetchBeadPreviewBatch hits /api/beads/batch?ids=...&view=preview & populates 60s cache
  clearBeadPreviewCache();
  const seen = [];
  const batchFetch = async function (url) {{
    seen.push(url);
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        ok: true,
        view: "preview",
        beads: {{
          "wp-1": {{ id: "wp-1", title: "One", status: "open" }},
          "wp-2": {{ id: "wp-2", title: "Two", status: "in_progress" }},
        }},
        projects: {{ "wp-1": "proj_wp", "wp-2": "proj_wp" }},
        missing: ["zz-404"],
        count: 2,
      }}),
    }};
  }};
  const res = await fetchBeadPreviewBatch(["wp-1", "wp-2", "zz-404"], {{ fetchImpl: batchFetch }});
  assertEq(seen.length, 1, "one batch call");
  assertEq(seen[0].includes("/api/beads/batch?ids=wp-1%2Cwp-2%2Czz-404&view=preview"), true, "batch URL shape");
  assertEq(res["wp-1"].status, "ok", "wp-1 ok");
  assertEq(res["wp-2"].projectId, "proj_wp", "wp-2 projectId preserved");
  assertEq(res["zz-404"].status, "not_found", "zz-404 mapped to not_found");

  // Second call hits 60s cache with ZERO network calls
  await fetchBeadPreviewBatch(["wp-1", "wp-2"], {{ fetchImpl: batchFetch }});
  assertEq(seen.length, 1, "second batch served from 60s client cache");

  // 2. Graceful fallback to per-ID ?view=preview when /api/beads/batch returns 404
  clearBeadPreviewCache();
  const fbUrls = [];
  const fbFetch = async function (url) {{
    fbUrls.push(url);
    if (url.startsWith("/api/beads/batch")) {{
      return {{ ok: false, status: 404, json: async () => ({{ error: "not found" }}) }};
    }}
    return {{ ok: true, status: 200, json: async () => ({{ ok: true, bead: {{ id: "wp-9", title: "Fallback" }} }}) }};
  }};
  const fbRes = await fetchBeadPreviewBatch(["wp-9"], {{ fetchImpl: fbFetch }});
  assertEq(fbRes["wp-9"].status, "ok", "fallback succeeded");
  assertEq(fbUrls[1], "/api/beads/wp-9?view=preview", "fallback used ?view=preview");

  // 3. Timeout produces Request timed out (not cached) and caller abort returns aborted
  clearBeadPreviewCache();
  const slowFetch = function (_url, init) {{
    return new Promise((_resolve, reject) => {{
      if (init && init.signal) {{
        init.signal.addEventListener("abort", () => {{
          const e = new Error("Aborted");
          e.name = "AbortError";
          reject(e);
        }});
      }}
    }});
  }};
  const toRes = await fetchBeadPreviewDetail("wp-slow", {{ fetchImpl: slowFetch, timeoutMs: 40 }});
  assertEq(toRes.status, "error", "timeout maps to error");
  assertEq(toRes.error, "Request timed out", "timeout error message");

  const ac = new AbortController();
  setTimeout(() => ac.abort(), 15);
  const abRes = await fetchBeadPreviewDetail("wp-abort", {{ fetchImpl: slowFetch, signal: ac.signal, timeoutMs: 5000 }});
  assertEq(abRes.status, "aborted", "caller abort returns aborted");
  assertEq(abRes.aborted, true, "aborted flag set");

  // 4. 150ms hover debounce cancels uncached hover fetch on quick pointerout
  assertEq(BEAD_PREVIEW_HOVER_DEBOUNCE_MS, 150, "150ms hover debounce constant");
  assertEq(BEAD_PREVIEW_FETCH_TIMEOUT_MS, 5000, "5s fetch timeout constant");

  console.log("FAT5_FRONTEND_UNIT_OK");
}})().catch((err) => {{
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
}});
"""
        with tempfile.TemporaryDirectory(prefix="wp-fat5-node-") as tmp:
            p = pathlib.Path(tmp) / "test_fat5_ui.js"
            p.write_text(js, encoding="utf-8", newline="\n")
            proc = _run_node(p, pathlib.Path(tmp))
        self.assertEqual(proc.returncode, 0, f"Node test failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("FAT5_FRONTEND_UNIT_OK", proc.stdout)

    @unittest.skipUnless(NODE, "node is not installed")
    def test_frontend_batch_partial_errors_abort_and_stale_refresh_via_node(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        m_start = html.index("// --- Native Inline Bead Ref Highlighting")
        m_end = html.index("// --- End Native Inline Bead Ref Highlighting")
        pure_src = html[m_start:m_end]
        h_start = html.index("  function hydrateBeadDeckBatchForControllers(ctrls) {")
        h_end = html.index("  function collectBeadDeckRefsFromRoot(msgEl) {")
        hydrate_src = html[h_start:h_end]

        js = f"""
function esc(s) {{ return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }}
function assertEq(a, b, msg) {{ if (a !== b) throw new Error(msg + ": got " + JSON.stringify(a) + " expected " + JSON.stringify(b)); }}
{pure_src}
const beadDeckActiveAborts = new Set();
function beadDeckCurrentProjectId() {{ return ""; }}
function renderBeadDeckController() {{}}
{hydrate_src}

(async function () {{
  // 1. Partial batch errors must NOT be cached as not_found; Retry re-fetches and succeeds
  clearBeadPreviewCache();
  let batchCalls = 0;
  const flakyBatchFetch = async function () {{
    batchCalls += 1;
    if (batchCalls === 1) {{
      return {{
        ok: true,
        status: 200,
        json: async () => ({{
          ok: true,
          view: "preview",
          beads: {{ "oa-1": {{ id: "oa-1", title: "Healthy", status: "open" }} }},
          projects: {{ "oa-1": "proj_oa" }},
          missing: ["zz-404"],
          errors: {{ "wp-err1": {{ project_id: "proj_wp", code: "bd_error", error: "dolt lock timeout" }} }},
          count: 1,
        }}),
      }};
    }}
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        ok: true,
        view: "preview",
        beads: {{ "wp-err1": {{ id: "wp-err1", title: "Recovered", status: "in_progress" }} }},
        projects: {{ "wp-err1": "proj_wp" }},
        missing: [],
        errors: {{}},
        count: 1,
      }}),
    }};
  }};
  const r1 = await fetchBeadPreviewBatch(["oa-1", "wp-err1", "zz-404"], {{ fetchImpl: flakyBatchFetch }});
  assertEq(r1["oa-1"].status, "ok", "healthy bead ok");
  assertEq(r1["zz-404"].status, "not_found", "truly missing bead not_found");
  assertEq(r1["wp-err1"].status, "error", "errored bead maps to error");
  assertEq(r1["wp-err1"].error, "dolt lock timeout", "errored bead keeps message");
  assertEq(getBeadPreviewCachedEntry("wp-err1", {{}}), null, "errored bead is NOT cached");
  assertEq(getBeadPreviewCachedEntry("zz-404", {{}}).status, "not_found", "missing bead IS cached not_found");

  // Second call re-fetches wp-err1 only (oa-1 and zz-404 hit cache) and recovers!
  const r2 = await fetchBeadPreviewBatch(["oa-1", "wp-err1", "zz-404"], {{ fetchImpl: flakyBatchFetch }});
  assertEq(batchCalls, 2, "second call re-fetched errored ID");
  assertEq(r2["wp-err1"].status, "ok", "errored bead recovered on retry");

  // 2. isBeadPreviewEntryFresh enforces 60s ok TTL & 30s not_found TTL
  const t0 = 1000000;
  assertEq(isBeadPreviewEntryFresh({{ status: "ok", fetchedAt: t0 }}, t0 + 30000), true, "ok fresh at 30s");
  assertEq(isBeadPreviewEntryFresh({{ status: "ok", fetchedAt: t0 }}, t0 + 65000), false, "ok stale at 65s");
  assertEq(isBeadPreviewEntryFresh({{ status: "ok", stale: true, fetchedAt: t0 }}, t0 + 1000), false, "stale flag is not fresh");
  assertEq(isBeadPreviewEntryFresh({{ status: "not_found", fetchedAt: t0 }}, t0 + 25000), true, "not_found fresh at 25s");
  assertEq(isBeadPreviewEntryFresh({{ status: "not_found", fetchedAt: t0 }}, t0 + 35000), false, "not_found expired at 35s");
  assertEq(isBeadPreviewEntryFresh({{ status: "error", fetchedAt: t0 }}, t0 + 100), false, "error never fresh");

  // 3. Aborted hydrateBeadDeckBatchForControllers resets ctrl._batchHydrated = false
  clearBeadPreviewCache();
  const origFetch = globalThis.fetch;
  try {{
    globalThis.fetch = function (_url, init) {{
      return new Promise((_resolve, reject) => {{
        if (init && init.signal) {{
          init.signal.addEventListener("abort", () => {{
            const e = new Error("Aborted");
            e.name = "AbortError";
            reject(e);
          }});
        }}
      }});
    }};
    const ctrl = {{
      root: {{ contains: () => true }},
      deckEl: {{}},
      refs: ["wp-abort-batch"],
      fetched: {{}},
      _batchHydrated: true,
    }};
    hydrateBeadDeckBatchForControllers([ctrl]);
    for (const ac of Array.from(beadDeckActiveAborts)) ac.abort();
    await new Promise((r) => setTimeout(r, 30));
    assertEq(ctrl._batchHydrated, false, "aborted batch resets _batchHydrated");
    assertEq(ctrl.fetched["wp-abort-batch"], undefined, "aborted entry not stored on ctrl");
  }} finally {{
    globalThis.fetch = origFetch;
  }}

  console.log("FAT5_REVIEW_FIXES_NODE_OK");
}})().catch((err) => {{
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
}});
"""
        with tempfile.TemporaryDirectory(prefix="wp-fat5-node-fix-") as tmp:
            p = pathlib.Path(tmp) / "test_fat5_fixes.js"
            p.write_text(js, encoding="utf-8", newline="\n")
            proc = _run_node(p, pathlib.Path(tmp))
        self.assertEqual(proc.returncode, 0, f"Node fix test failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("FAT5_REVIEW_FIXES_NODE_OK", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestFat5PlaywrightBatchHydration(_Fat5BeadsHarness):
    def test_chat_deck_batches_via_api_beads_batch_dark_and_light(self) -> None:
        base_url = f"http://127.0.0.1:{self.port}"
        for theme in ("dark", "light"):
            page_errors: list[str] = []
            console_errors: list[str] = []
            batch_urls: list[tuple[str, int]] = []
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1360, "height": 900})
                if theme == "light":
                    context.add_init_script(
                        "document.addEventListener('DOMContentLoaded', () => {"
                        " document.documentElement.setAttribute('data-theme', 'light');"
                        " document.documentElement.classList.add('theme-light');"
                        "});"
                    )
                page = context.new_page()
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on(
                    "response",
                    lambda r: batch_urls.append((r.url, r.status)) if "/api/beads/batch" in r.url else None,
                )
                try:
                    with page.expect_response(lambda r: r.url.endswith("/api/projects") and r.status == 200, timeout=20000):
                        page.goto(base_url + "/", wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_selector("#threadInner", state="attached", timeout=15000)
                    page.wait_for_timeout(150)

                    page.evaluate(
                        """() => {
                          const host = document.getElementById('threadInner');
                          const msg = document.createElement('div');
                          msg.className = 'msg-assistant';
                          msg.id = 'fat5-deck-msg';
                          const md = document.createElement('div');
                          md.className = 'md';
                          const payload = JSON.stringify({
                            ok: true,
                            refs: ['wp-fat', 'wp-fat.5', 'wp-open-ready'],
                            hints: {},
                            selected: 'wp-fat',
                            title: 'Performance Roadmap',
                          });
                          const meta = document.createElement('div');
                          meta.className = 'bead-cards-fence-meta';
                          meta.setAttribute('data-bead-cards-meta', '1');
                          meta.setAttribute('data-bead-cards-payload', payload);
                          md.appendChild(meta);
                          msg.appendChild(md);
                          host.appendChild(msg);
                        }"""
                    )

                    page.wait_for_function(
                        """() => {
                          const stage = document.querySelector('#fat5-deck-msg .bead-deck-stage');
                          return stage && stage.textContent.includes('System-Wide Performance Budget');
                        }""",
                        timeout=15000,
                    )

                    # Hover wp-fat.5 tab -> instant 0ms cache hit from the batch response!
                    page.locator('#fat5-deck-msg [data-bead-deck-tab="wp-fat.5"]').dispatch_event("pointerover")
                    page.wait_for_function(
                        """() => {
                          const stage = document.querySelector('#fat5-deck-msg .bead-deck-stage');
                          return stage && stage.textContent.includes('Sub-second Beads-in-Chat');
                        }""",
                        timeout=5000,
                    )
                finally:
                    browser.close()

            self.assertEqual(page_errors, [], f"{theme} page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"{theme} console errors: {console_errors}")
            self.assertGreaterEqual(len(batch_urls), 1, f"{theme}: expected /api/beads/batch call")
            self.assertTrue(all(st == 200 for (_u, st) in batch_urls), batch_urls)
            self.assertTrue(any("view=preview" in u for (u, _st) in batch_urls), batch_urls)


if __name__ == "__main__":
    unittest.main()
