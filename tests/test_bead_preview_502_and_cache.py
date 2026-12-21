"""Hermetic regression tests for wp-06a.4: Bead Preview Card 502s & Read Cache.

Covers:
1. Cross-project single-Bead resolution (`GET /api/beads/<id>`) for Human and
   Den Lead callers when ``project_id`` is omitted OR hints the wrong project,
   returning HTTP 200 with the true resolved ``project_id``.
2. Clean HTTP 404 (``{"ok": false, "code": "not_found", "error": "bead_not_found"}``)
   for genuinely missing Bead IDs / wrong prefixes across all projects — NEVER 502.
   Genuine unexpected ``bd`` infrastructure crashes still return HTTP 502.
   Project-scoped agents (Alpha / Beta / Pup) remain strictly project-fenced.
3. Thread-safe 15s TTL cache + per-cwd single-flight coalescing around
   ``list_beads`` and ``get_bead``, proving 4 concurrent calls coalesce into ONE
   ``bd`` read and distinct concurrent calls on the same cwd serialize cleanly.
4. Immediate cache invalidation on every Bead mutation (create, update, close,
   dep add/remove, link) and clean reset via ``tests._isolation.reset_server_caches``.
5. Frontend ``beadDeckCurrentProjectId(beadId)`` / ``projectIdForBead(beadId)``
   prefix lookup & Den Lead omission tested verbatim under Node.js, plus
   ``node --check`` on every inline ``<script>`` block.
6. Playwright Dark & Light E2E verifying Den Lead Bead Preview Deck hover
   across 4 tabs yields HTTP 200 (zero 502s, zero page/console errors).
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

SCRIPT_TAG_RE = re.compile(r"<script(?![^>]*\bsrc=)([^>]*)>(.*?)</script>", re.DOTALL | re.IGNORECASE)

LIGHT_THEME_INIT_SCRIPT = (
    "document.addEventListener('DOMContentLoaded', () => {"
    " document.documentElement.setAttribute('data-theme', 'light');"
    " document.documentElement.classList.add('theme-light');"
    " if (document.body) document.body.classList.add('theme-light', 'light');"
    "});"
)


# ---------------------------------------------------------------------------
# Per-cwd fake `bd` CLI that mimics real `bd 1.4+` exit codes, JSON errors,
# per-project stores, invocation logging, and optional artificial latency.
# ---------------------------------------------------------------------------

_MULTI_PROJECT_BD_SCRIPT = r'''#!/usr/bin/env python3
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


def _save_db(db_path, rows):
    with open(db_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(rows, fh, indent=2)


def _load_db(db_path):
    if not os.path.isfile(db_path):
        return []
    with open(db_path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main():
    argv = sys.argv[1:]
    cwd = _norm(os.getcwd())
    if argv and argv[0] in ("--version", "version"):
        print("bd version 1.4.0-fake-multi")
        return 0

    delay_ms = float(os.environ.get("FAKE_MULTI_BD_DELAY_MS", "0") or "0")
    if delay_ms > 0:
        time.sleep(delay_ms / 1000.0)

    cmd = argv[0] if argv else ""
    _log({"cwd": cwd, "argv": argv, "ts": time.time()})

    mode = os.environ.get("FAKE_MULTI_BD_MODE", "")
    if mode == "crash":
        sys.stderr.write("Error: dolt internal storage crash\n")
        return 3

    store_map = _load_map()
    info = store_map.get(cwd)
    if not info:
        sys.stderr.write("Error: no beads database found\n")
        return 1

    db_path = info["db"]
    prefix = info.get("prefix", "bd")
    rows = _load_db(db_path)

    if cmd == "list":
        limit = None
        if "--limit" in argv:
            idx = argv.index("--limit")
            if idx + 1 < len(argv):
                limit = int(argv[idx + 1])
        out = list(rows)
        if limit is not None:
            out = out[:limit]
        print(json.dumps(out))
        return 0

    if cmd == "ready":
        out = [r for r in rows if r.get("status") == "open"]
        print(json.dumps(out))
        return 0

    if cmd == "show":
        bid = argv[1] if len(argv) > 1 else ""
        if prefix and "-" in bid and not bid.lower().startswith(prefix.lower() + "-"):
            sys.stderr.write(f"Error: issue ID {bid} does not match database prefix {prefix}\n")
            return 1
        found = [r for r in rows if str(r.get("id")) == bid]
        if not found:
            sys.stderr.write(f"Issue {bid} not found\n")
            print(json.dumps({
                "error": "no issues found matching the provided IDs",
                "schema_version": 1,
            }))
            return 1
        print(json.dumps(found))
        return 0

    if cmd == "create":
        title = "Untitled"
        if "--title" in argv:
            title = argv[argv.index("--title") + 1]
        new_id = f"{prefix}-{len(rows) + 1:03d}"
        row = {
            "id": new_id,
            "title": title,
            "status": "open",
            "priority": 2,
            "issue_type": "task",
            "labels": [],
            "dependencies": [],
        }
        rows.append(row)
        _save_db(db_path, rows)
        print(json.dumps(row))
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
        if "--notes" in argv:
            target["notes"] = argv[argv.index("--notes") + 1]
        _save_db(db_path, rows)
        print(json.dumps(target))
        return 0

    if cmd == "close":
        bid = argv[1] if len(argv) > 1 else ""
        target = next((r for r in rows if str(r.get("id")) == bid), None)
        if target is None:
            sys.stderr.write(f"Issue {bid} not found\n")
            return 1
        target["status"] = "closed"
        _save_db(db_path, rows)
        print(json.dumps(target))
        return 0

    if cmd == "dep":
        sub = argv[1] if len(argv) > 1 else ""
        bid = argv[2] if len(argv) > 2 else ""
        dep_id = argv[3] if len(argv) > 3 else ""
        target = next((r for r in rows if str(r.get("id")) == bid), None)
        if target is None:
            sys.stderr.write(f"Issue {bid} not found\n")
            return 1
        deps = list(target.get("dependencies") or [])
        if sub == "add":
            deps.append({"depends_on_id": dep_id, "type": "blocks"})
        elif sub == "remove":
            deps = [d for d in deps if d.get("depends_on_id") != dep_id]
        target["dependencies"] = deps
        _save_db(db_path, rows)
        print(json.dumps({"ok": True, "id": bid, "depends_on_id": dep_id}))
        return 0

    sys.stderr.write(f"unknown command: {cmd}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


class _FakePrMonitor:
    def list_bindings(self):
        return []


class _MultiProjectBeadsHarness(unittest.TestCase):
    """Hermetic WolfeDen server with three registered projects and per-cwd fake `bd`."""

    def setUp(self) -> None:
        reset_server_caches()
        self._tmp_ctx = tempfile.TemporaryDirectory(prefix="wp-06a4-beads-")
        self.addCleanup(self._tmp_ctx.cleanup)
        self.tmp = pathlib.Path(self._tmp_ctx.name).resolve()

        self.repo_other = self.tmp / "other-app"
        self.repo_wp = self.tmp / "wolfepack-app"
        self.repo_nobeads = self.tmp / "no-beads-app"
        for repo in (self.repo_other, self.repo_wp, self.repo_nobeads):
            (repo / ".git").mkdir(parents=True)

        # Configure real-style .beads/metadata.json on repo_other ("oa") and repo_wp ("wp").
        (self.repo_other / ".beads").mkdir()
        (self.repo_other / ".beads" / "metadata.json").write_text(
            json.dumps({"database": "dolt", "dolt_database": "oa"}) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        (self.repo_wp / ".beads").mkdir()
        (self.repo_wp / ".beads" / "metadata.json").write_text(
            json.dumps({"database": "dolt", "dolt_database": "wp"}) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        self.db_other = self.tmp / "db_other.json"
        self.db_wp = self.tmp / "db_wp.json"
        self.store_map_path = self.tmp / "store_map.json"
        self.bd_log_path = self.tmp / "bd_calls.jsonl"
        self.bd_log_path.write_text("", encoding="utf-8", newline="\n")

        self.db_other.write_text(
            json.dumps([
                {
                    "id": "oa-101",
                    "title": "Other project bead",
                    "status": "open",
                    "priority": 2,
                    "issue_type": "task",
                    "description": "Lives in repo_other.",
                    "labels": ["other"],
                    "dependencies": [],
                }
            ], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        self.db_wp.write_text(
            json.dumps([
                {
                    "id": "wp-643",
                    "title": "Public Website Epic",
                    "status": "in_progress",
                    "priority": 1,
                    "issue_type": "epic",
                    "description": "Initiative for the public site.",
                    "labels": ["initiative"],
                    "dependencies": [],
                },
                {
                    "id": "wp-643.1",
                    "title": "Core layout",
                    "status": "closed",
                    "priority": 1,
                    "issue_type": "task",
                    "parent": "wp-643",
                    "description": "Shipped core layout.",
                    "labels": ["site"],
                    "dependencies": [],
                },
                {
                    "id": "wp-643.2",
                    "title": "Interactive demos",
                    "status": "in_progress",
                    "priority": 1,
                    "issue_type": "task",
                    "parent": "wp-643",
                    "description": "Build interactive demos.",
                    "labels": ["site"],
                    "dependencies": [],
                },
                {
                    "id": "wp-06a.4",
                    "title": "Fix Bead Preview Card 502s",
                    "status": "in_progress",
                    "priority": 1,
                    "issue_type": "bug",
                    "description": "Cross-project resolution + 15s TTL coalescing cache.",
                    "labels": ["chat", "beads"],
                    "dependencies": [],
                },
            ], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        store_map = {
            os.path.normcase(str(self.repo_other.resolve())): {"db": str(self.db_other), "prefix": "oa"},
            os.path.normcase(str(self.repo_wp.resolve())): {"db": str(self.db_wp), "prefix": "wp"},
        }
        self.store_map_path.write_text(json.dumps(store_map, indent=2) + "\n", encoding="utf-8", newline="\n")

        self.bd_script = self.tmp / "fake_multi_bd.py"
        self.bd_script.write_text(
            _MULTI_PROJECT_BD_SCRIPT
            .replace("__STORE_MAP_PATH__", json.dumps(str(self.store_map_path)))
            .replace("__LOG_PATH__", json.dumps(str(self.bd_log_path))),
            encoding="utf-8",
            newline="\n",
        )

        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "WOLFEPACK_BD_BIN",
                "FAKE_MULTI_BD_MODE",
                "FAKE_MULTI_BD_DELAY_MS",
                "WOLFEPACK_PROJECTS_DIR",
                "WOLFEPACK_DEN_LEAD_PATH",
                "WOLFEPACK_PR_BINDINGS_FILE",
                "WOLFEPACK_RUNTIME_TOKENS_PATH",
                "WOLFEPACK_TASKS_LOG_DIR",
            )
        }
        projects_dir = self.tmp / "projects"
        projects_dir.mkdir()
        task_logs = self.tmp / "task-logs"
        task_logs.mkdir()
        os.environ["WOLFEPACK_BD_BIN"] = str(self.bd_script)
        os.environ.pop("FAKE_MULTI_BD_MODE", None)
        os.environ.pop("FAKE_MULTI_BD_DELAY_MS", None)
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(projects_dir)
        os.environ["WOLFEPACK_DEN_LEAD_PATH"] = str(projects_dir / "den-lead.json")
        os.environ["WOLFEPACK_PR_BINDINGS_FILE"] = str(self.tmp / "absent-bindings.json")
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(task_logs)
        self.addCleanup(self._restore_env)

        self._patchers = []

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
        _patch(_projects, "PROJECTS_PATH", new=projects_dir / "projects.json")
        _patch(_projects, "PROJECTS_DIR", new=projects_dir)
        _patch(_projects, "DEN_LEAD_PATH", new=projects_dir / "den-lead.json")
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        self._sessions_mock = _patch(_server, "_list_sessions", return_value=[])
        _patch(_server, "_get_pr_monitor", return_value=_FakePrMonitor())

        reset_server_caches()

        # Deliberately register OtherApp FIRST (so projs[0] is NOT WolfePack!).
        self.proj_other, _ = _projects.create_project({
            "name": "OtherApp",
            "slug": "other-app",
            "root_cwd": str(self.repo_other),
        })
        self.proj_wp, _ = _projects.create_project({
            "name": "WolfePack",
            "slug": "wolfepack",
            "root_cwd": str(self.repo_wp),
        })
        self.proj_nobeads, _ = _projects.create_project({
            "name": "DocsOnly",
            "slug": "docs-only",
            "root_cwd": str(self.repo_nobeads),
        })

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown_server)

    def _teardown_server(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self._server_thread.join(timeout=5)
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass
        reset_server_caches()

    def _restore_env(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _clear_bd_log(self) -> None:
        self.bd_log_path.write_text("", encoding="utf-8", newline="\n")

    def _read_bd_log(self) -> list[dict]:
        raw = self.bd_log_path.read_text(encoding="utf-8").strip()
        if not raw:
            return []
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


# ---------------------------------------------------------------------------
# 1. Cross-project resolution, 404-not-502, and prefix exposure
# ---------------------------------------------------------------------------


class TestCrossProjectBeadResolutionAnd404(_MultiProjectBeadsHarness):
    def test_omitted_project_id_resolves_across_projects_for_human_and_den_lead(self) -> None:
        # Human caller: GET /api/beads/wp-643 without project_id -> 200 with true project_id
        self._clear_bd_log()
        status, body = self._req("GET", "/api/beads/wp-643")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["project_id"], self.proj_wp["id"])
        self.assertEqual(body["bead"]["id"], "wp-643")
        self.assertEqual(body["bead"]["title"], "Public Website Epic")

        # Prefix match went straight to repo_wp without probing repo_other or repo_nobeads.
        calls = self._read_bd_log()
        show_calls = [c for c in calls if c["argv"][:1] == ["show"]]
        self.assertEqual(len(show_calls), 1, calls)
        self.assertEqual(show_calls[0]["cwd"], os.path.normcase(str(self.repo_wp.resolve())))

        # Den Lead bearer token: GET /api/beads/oa-101 without project_id -> 200 with proj_other
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-lead-seat"})
        tok = _server._issue_thread_token(
            "harness:den-lead-seat", project_id="", tier="den_lead", alpha_handle="sara"
        )
        status, body = self._req("GET", "/api/beads/oa-101", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["project_id"], self.proj_other["id"])
        self.assertEqual(body["bead"]["id"], "oa-101")

    def test_wrong_hinted_project_id_resolves_to_true_project_not_502(self) -> None:
        # Reproduces live Den Lead bug: GET /api/beads/wp-643?project_id=<proj_other>
        q = urllib.parse.urlencode({"project_id": self.proj_other["id"]})
        status, body = self._req("GET", f"/api/beads/wp-643?{q}")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["project_id"], self.proj_wp["id"])
        self.assertEqual(body["bead"]["id"], "wp-643")

        # Also works when hinted project has no .beads/ directory at all
        q_nb = urllib.parse.urlencode({"project_id": self.proj_nobeads["id"]})
        status, body = self._req("GET", f"/api/beads/oa-101?{q_nb}")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["project_id"], self.proj_other["id"])
        self.assertEqual(body["bead"]["id"], "oa-101")

    def test_unknown_bead_and_unknown_prefix_return_404_never_502(self) -> None:
        for path in (
            "/api/beads/wp-999999",
            f"/api/beads/wp-999999?project_id={self.proj_other['id']}",
            "/api/beads/zz-404",
            f"/api/beads/zz-404?project_id={self.proj_wp['id']}",
        ):
            with self.subTest(path=path):
                status, body = self._req("GET", path)
                self.assertEqual(status, 404, body)
                self.assertFalse(body.get("ok"))
                self.assertEqual(body.get("code"), "not_found")
                self.assertEqual(body.get("error"), "bead_not_found")

    def test_real_bd_infra_crash_still_returns_502(self) -> None:
        os.environ["FAKE_MULTI_BD_MODE"] = "crash"
        status, body = self._req("GET", f"/api/beads/wp-643?project_id={self.proj_wp['id']}")
        self.assertEqual(status, 502, body)
        self.assertEqual(body.get("code"), "bd_error")

    def test_project_scoped_agent_remains_strictly_fenced(self) -> None:
        beta_tok = _server._issue_thread_token(
            "harness:beta-other", project_id=self.proj_other["id"], tier="beta", alpha_handle="beta"
        )
        hdrs = {"Authorization": f"Bearer {beta_tok}"}
        # Asking for a bead from proj_wp with no project_id only checks proj_other -> 404 (no leak)
        status, body = self._req("GET", "/api/beads/wp-643", headers=hdrs)
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("error"), "bead_not_found")
        # Explicitly requesting proj_wp is 403 cross_project_denied
        status, body = self._req("GET", f"/api/beads/wp-643?project_id={self.proj_wp['id']}", headers=hdrs)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

    def test_projects_api_exposes_detected_bead_prefix(self) -> None:
        status, body = self._req("GET", "/api/projects")
        self.assertEqual(status, 200, body)
        by_id = {p["id"]: p for p in body["projects"]}
        self.assertEqual(by_id[self.proj_other["id"]].get("bead_prefix"), "oa")
        self.assertEqual(by_id[self.proj_wp["id"]].get("bead_prefix"), "wp")
        self.assertFalse(by_id[self.proj_nobeads["id"]].get("bead_prefix"))


# ---------------------------------------------------------------------------
# 2. 15s TTL Cache, Per-CWD Single-Flight Coalescing & Mutation Invalidation
# ---------------------------------------------------------------------------


class TestBeadsTtlCacheAndSingleFlight(_MultiProjectBeadsHarness):
    def test_ttl_cache_hits_and_expires(self) -> None:
        self._clear_bd_log()
        pid = self.proj_wp["id"]

        # First GET runs 1 show + 1 list
        s1, b1 = self._req("GET", f"/api/beads/wp-643?project_id={pid}")
        self.assertEqual(s1, 200, b1)
        calls_1 = self._read_bd_log()
        self.assertEqual(len([c for c in calls_1 if c["argv"][:1] == ["show"]]), 1)
        self.assertEqual(len([c for c in calls_1 if c["argv"][:1] == ["list"]]), 1)

        # Second GET within 15s TTL makes ZERO additional bd subprocesses
        s2, b2 = self._req("GET", f"/api/beads/wp-643?project_id={pid}")
        self.assertEqual(s2, 200, b2)
        self.assertEqual(b2["bead"]["title"], "Public Website Epic")
        calls_2 = self._read_bd_log()
        self.assertEqual(len(calls_2), len(calls_1), "TTL cache hit should invoke zero bd calls")

        # Shorten TTL + stale window and wait for full expiry -> refetches cleanly
        with mock.patch.object(_beads_store, "BEAD_READ_CACHE_TTL_SEC", 0.05), \
             mock.patch.object(_beads_store, "BEAD_READ_CACHE_STALE_SEC", 0.05):
            _beads_store.clear_beads_read_cache()
            self._clear_bd_log()
            self._req("GET", f"/api/beads/wp-643?project_id={pid}")
            before = len(self._read_bd_log())
            time.sleep(0.08)
            self._req("GET", f"/api/beads/wp-643?project_id={pid}")
            after = len(self._read_bd_log())
            self.assertGreater(after, before, "Expired TTL cache entry should re-invoke bd")

    def test_four_concurrent_calls_coalesce_into_single_bd_read(self) -> None:
        os.environ["FAKE_MULTI_BD_DELAY_MS"] = "180"
        self._clear_bd_log()
        pid = self.proj_wp["id"]

        barrier = threading.Barrier(4)

        def _fetch():
            barrier.wait(timeout=5)
            return self._req("GET", f"/api/beads/wp-06a.4?project_id={pid}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_fetch) for _ in range(4)]
            results = [f.result(timeout=15) for f in futs]

        for status, body in results:
            self.assertEqual(status, 200, body)
            self.assertEqual(body["bead"]["id"], "wp-06a.4")
            self.assertEqual(body["project_id"], pid)

        calls = self._read_bd_log()
        show_calls = [c for c in calls if c["argv"][:1] == ["show"]]
        list_calls = [c for c in calls if c["argv"][:1] == ["list"]]
        self.assertEqual(len(show_calls), 1, f"4 concurrent GETs must coalesce bd show to 1 call: {calls}")
        self.assertEqual(len(list_calls), 1, f"4 concurrent GETs must coalesce bd list to 1 call: {calls}")

    def test_four_tab_concurrent_deck_coalesces_list_and_serializes_same_cwd(self) -> None:
        """Four concurrent hovers on 4 distinct beads coalesce bd list into 1 and never overlap on Dolt."""
        active_lock = threading.Lock()
        active_now = 0
        max_concurrent = 0
        invocations: list[list[str]] = []

        def _tracking_runner(argv, cwd, timeout):
            nonlocal active_now, max_concurrent
            with active_lock:
                active_now += 1
                if active_now > max_concurrent:
                    max_concurrent = active_now
                invocations.append(list(argv[1:]))
            try:
                time.sleep(0.06)
                cmd = argv[1]
                if cmd == "list":
                    rows = json.loads(self.db_wp.read_text(encoding="utf-8"))
                    return (0, json.dumps(rows), "")
                if cmd == "show":
                    bid = argv[2]
                    rows = json.loads(self.db_wp.read_text(encoding="utf-8"))
                    hit = [r for r in rows if r["id"] == bid]
                    return (0, json.dumps(hit), "")
                return (1, "", "unexpected")
            finally:
                with active_lock:
                    active_now -= 1

        _beads_store.clear_beads_read_cache()
        client = _beads_store.BeadsClient(bd_bin=["fake-bd"], runner=_tracking_runner)
        bead_ids = ["wp-643", "wp-643.1", "wp-643.2", "wp-06a.4"]
        barrier = threading.Barrier(len(bead_ids))

        def _hover(bid):
            barrier.wait(timeout=5)
            r1 = client.get_bead(self.repo_wp, bid)
            r2 = client.list_beads(self.repo_wp, limit=500)
            return r1, r2

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            res = [f.result(timeout=15) for f in [pool.submit(_hover, b) for b in bead_ids]]

        for r1, r2 in res:
            self.assertTrue(r1["ok"], r1)
            self.assertTrue(r2["ok"], r2)
        list_runs = [a for a in invocations if a and a[0] == "list"]
        self.assertEqual(len(list_runs), 1, f"4-tab hover must coalesce list_beads into 1 call: {invocations}")
        self.assertEqual(max_concurrent, 1, "Same-cwd bd invocations must serialize cleanly without Dolt lock collision")

    def test_mutations_invalidate_cache_immediately(self) -> None:
        pid = self.proj_wp["id"]

        # Warm the cache for GET /api/beads and GET /api/beads/wp-06a.4
        s, b = self._req("GET", f"/api/beads/wp-06a.4?project_id={pid}")
        self.assertEqual(s, 200, b)
        self.assertEqual(b["bead"]["title"], "Fix Bead Preview Card 502s")
        s_list, b_list = self._req("GET", f"/api/beads?project_id={pid}")
        self.assertEqual(s_list, 200, b_list)
        initial_count = b_list["count"]

        # 1. POST /api/beads (create) invalidates cache immediately
        s_create, b_create = self._req("POST", "/api/beads", {"project_id": pid, "title": "Freshly created bead"})
        self.assertEqual(s_create, 201, b_create)
        new_id = b_create["bead"]["id"]
        s_list2, b_list2 = self._req("GET", f"/api/beads?project_id={pid}")
        self.assertEqual(s_list2, 200, b_list2)
        self.assertEqual(b_list2["count"], initial_count + 1)

        # 2. PATCH /api/beads/<id> invalidates cache immediately
        s_patch, b_patch = self._req("PATCH", f"/api/beads/{new_id}", {"project_id": pid, "title": "Updated title"})
        self.assertEqual(s_patch, 200, b_patch)
        s_get, b_get = self._req("GET", f"/api/beads/{new_id}?project_id={pid}")
        self.assertEqual(s_get, 200, b_get)
        self.assertEqual(b_get["bead"]["title"], "Updated title")

        # 3. POST /api/beads/<id>/deps invalidates cache immediately
        s_dep, b_dep = self._req("POST", f"/api/beads/{new_id}/deps", {
            "project_id": pid, "depends_on_id": "wp-643",
        })
        self.assertEqual(s_dep, 200, b_dep)
        s_get2, b_get2 = self._req("GET", f"/api/beads/{new_id}?project_id={pid}")
        self.assertEqual(s_get2, 200, b_get2)
        dep_ids = [d.get("depends_on_id") for d in (b_get2["bead"].get("dependencies") or [])]
        self.assertIn("wp-643", dep_ids)

        # 4. POST /api/beads/<id>/close invalidates cache immediately
        s_close, b_close = self._req("POST", f"/api/beads/{new_id}/close", {"project_id": pid, "reason": "done"})
        self.assertEqual(s_close, 200, b_close)
        s_get3, b_get3 = self._req("GET", f"/api/beads/{new_id}?project_id={pid}")
        self.assertEqual(s_get3, 200, b_get3)
        self.assertEqual(b_get3["bead"]["status"], "closed")

        # 5. reset_server_caches() drops all entries cleanly
        self._clear_bd_log()
        reset_server_caches()
        self._req("GET", f"/api/beads/{new_id}?project_id={pid}")
        self.assertGreaterEqual(len(self._read_bd_log()), 1, "reset_server_caches must clear beads read cache")


# ---------------------------------------------------------------------------
# 3. Frontend JS Unit Tests (`beadDeckCurrentProjectId` / `projectIdForBead`)
#    + `node --check` over every inline `<script>` block
# ---------------------------------------------------------------------------


@unittest.skipIf(NODE is None, "Node.js is not on PATH")
class TestFrontendBeadPrefixLookupAndSyntax(unittest.TestCase):
    def test_all_inline_scripts_pass_node_check(self) -> None:
        html = INDEX_HTML.read_bytes().decode("utf-8")
        blocks = SCRIPT_TAG_RE.findall(html)
        self.assertGreater(len(blocks), 0, "Expected inline <script> blocks in index.html")
        with tempfile.TemporaryDirectory(prefix="wp-06a4-nodecheck-") as tmp:
            for idx, (_attrs, body) in enumerate(blocks):
                script_path = pathlib.Path(tmp) / f"inline_{idx}.js"
                script_path.write_text(body, encoding="utf-8", newline="\n")
                proc = subprocess.run(
                    [NODE, "--check", str(script_path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"inline script #{idx} failed node --check:\n{proc.stderr}",
                )

    def test_bead_deck_current_project_id_and_project_id_for_bead(self) -> None:
        html = INDEX_HTML.read_bytes().decode("utf-8")

        def _slice(start_marker: str, end_marker: str) -> str:
            i = html.index(start_marker)
            j = html.index(end_marker, i)
            return html[i:j]

        helpers_block = _slice(
            "  function beadDeckIsDenLeadThread() {",
            "  function beadDeckFindMsgRoot(",
        )
        proj_block = _slice(
            "  function resolveBeadsProjectId() {",
            "  function projectObjById(",
        )
        fetch_block = _slice(
            "  const BEAD_PREVIEW_CACHE_TTL_MS =",
            "  const BEAD_PRETTY_SITREP_HEADING_RE =",
        )

        js_test = "\n".join([
            "const BEADS_ALL_PROJECTS = '__all__';",
            "function $cid() { return null; }",
            "const cockpit = { projectOverride: '', beadsItems: [] };",
            "const state = {",
            "  activeId: 'harness:den-lead-sara',",
            "  activeProjectId: null,",
            "  activeMeta: { id: 'harness:den-lead-sara', tier: 'den_lead', scope: 'den' },",
            "  denLead: { thread_id: 'harness:den-lead-sara', alpha_handle: 'sara' },",
            "  projects: [",
            "    { id: 'proj_other', name: 'OtherApp', slug: 'other-app', bead_prefix: 'oa' },",
            "    { id: 'proj_wp', name: 'WolfePack', slug: 'wolfepack', bead_prefix: 'wp' },",
            "    { id: 'proj_nb', name: 'DocsOnly', slug: 'docs-only' },",
            "  ],",
            "};",
            "function assertEq(a, b, msg) {",
            "  if (a !== b) throw new Error(msg + ': expected ' + JSON.stringify(b) + ', got ' + JSON.stringify(a));",
            "}",
            fetch_block,
            helpers_block,
            proj_block,
            r"""
(async function () {
  // 1. Den Lead thread: wp-643 maps to proj_wp via bead_prefix (NEVER projs[0] = proj_other!)
  assertEq(beadDeckIsDenLeadThread(), true, "Den Lead thread detected");
  assertEq(projectIdForBead("wp-643"), "proj_wp", "projectIdForBead maps wp-643 -> proj_wp");
  assertEq(beadDeckCurrentProjectId("wp-643"), "proj_wp", "beadDeckCurrentProjectId maps wp-643 -> proj_wp");
  assertEq(beadDeckCurrentProjectId("oa-101"), "proj_other", "beadDeckCurrentProjectId maps oa-101 -> proj_other");

  // 2. Den Lead thread + unknown prefix -> omits project_id ("") so backend resolves cross-project
  assertEq(projectIdForBead("zz-999"), "", "Den Lead unknown prefix omits project_id");
  assertEq(beadDeckCurrentProjectId("zz-999"), "", "beadDeckCurrentProjectId omits unknown prefix in Den Lead");

  // 3. Regular project thread with mismatched activeProjectId (proj_other) referencing wp-643
  state.activeId = "harness:beta-other";
  state.activeMeta = { id: "harness:beta-other", tier: "beta", scope: "project" };
  state.activeProjectId = "proj_other";
  assertEq(beadDeckIsDenLeadThread(), false, "Project thread is not Den Lead");
  assertEq(beadDeckCurrentProjectId("wp-643"), "proj_wp", "cross-project ref resolves to prefix-matched proj_wp");
  assertEq(beadDeckCurrentProjectId("oa-101"), "proj_other", "same-project ref stays on proj_other");
  assertEq(beadDeckCurrentProjectId("zz-999"), "", "conflicting prefix omits mismatched activeProjectId");

  // 4. Dynamic fallback when bead_prefix is absent: cockpit.beadsItems + unique initials
  state.projects = [
    { id: "proj_alpha", name: "AlphaBravo", slug: "alpha-bravo" },
    { id: "proj_wp2", name: "WolfePack", slug: "wolfepack" },
  ];
  state.activeProjectId = null;
  cockpit.beadsItems = [{ id: "ab-12", _project_id: "proj_alpha" }];
  assertEq(beadDeckCurrentProjectId("ab-99"), "proj_alpha", "infers project from loaded cockpit beads prefix");
  assertEq(beadDeckCurrentProjectId("wp-643"), "proj_wp2", "infers unique camelCase initials (WolfePack -> wp)");

  // 5. projectIdForBead(null) preserves default fallback for modal creation
  assertEq(projectIdForBead(null), "proj_alpha", "null bead preserves first-project fallback");

  // 6. fetchBeadPreviewDetail handles 404 bead_not_found cleanly and stores resolved project_id
  clearBeadPreviewCache();
  const res404 = await fetchBeadPreviewDetail("zz-404", {
    fetchImpl: async () => ({
      status: 404,
      ok: false,
      json: async () => ({ ok: false, code: "not_found", error: "bead_not_found" }),
    }),
  });
  assertEq(res404.status, "not_found", "404 maps to not_found");
  assertEq(res404.error, "Bead not found", "bead_not_found displays human-friendly text");

  let requestedUrl = "";
  const res200 = await fetchBeadPreviewDetail("wp-643", {
    projectId: "",
    fetchImpl: async (url) => {
      requestedUrl = url;
      return {
        status: 200,
        ok: true,
        json: async () => ({ ok: true, project_id: "proj_wp2", bead: { id: "wp-643", title: "Epic" } }),
      };
    },
  });
  assertEq(requestedUrl, "/api/beads/wp-643", "empty projectId omits query param");
  assertEq(res200.status, "ok", "200 maps to ok");
  assertEq(res200.projectId, "proj_wp2", "server-resolved project_id retained on cached entry");

  console.log("WP06A4_FRONTEND_PREFIX_OK");
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
""",
        ])

        with tempfile.TemporaryDirectory(prefix="wp-06a4-js-") as tmp:
            runner = pathlib.Path(tmp) / "test_prefix.js"
            runner.write_text(js_test, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                cwd=tmp,
            )
        self.assertEqual(proc.returncode, 0, f"Node test failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("WP06A4_FRONTEND_PREFIX_OK", proc.stdout)


# ---------------------------------------------------------------------------
# 4. Playwright Dark & Light E2E: Den Lead 4-tab Bead Preview Deck (0 x 502)
# ---------------------------------------------------------------------------


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestBeadPreviewDeckPlaywrightE2E(_MultiProjectBeadsHarness):
    def _run_theme_pass(self, theme: str) -> None:
        base_url = f"http://127.0.0.1:{self.port}"
        page_errors: list[str] = []
        console_errors: list[str] = []
        bead_responses: list[tuple[str, int]] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1360, "height": 900})
            if theme == "light":
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on(
                "response",
                lambda resp: bead_responses.append((resp.url, resp.status))
                if "/api/beads/" in resp.url
                else None,
            )

            try:
                with page.expect_response(
                    lambda r: r.url.endswith("/api/projects") and r.status == 200,
                    timeout=20000,
                ):
                    page.goto(base_url + "/", wait_until="domcontentloaded", timeout=30000)

                page.wait_for_selector("#threadInner", state="attached", timeout=15000)
                # Give project state hydration one frame to settle before injecting the message.
                page.wait_for_timeout(200)

                # In default All-Projects / Den Lead view (activeProjectId = null, OtherApp is projs[0]),
                # append an assistant message with 4 wp-* bead refs into #threadInner so the live
                # MutationObserver mounts the Bead Preview Deck and fetches from /api/beads/<id>.
                page.evaluate(
                    """() => {
                      const host = document.getElementById('threadInner');
                      const msg = document.createElement('div');
                      msg.className = 'msg-assistant';
                      msg.id = 'wp06a4-e2e-msg';
                      const md = document.createElement('div');
                      md.className = 'md';
                      md.innerHTML =
                        'Tracking '
                        + '<span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-643">wp-643</span>, '
                        + '<span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-643.1">wp-643.1</span>, '
                        + '<span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-643.2">wp-643.2</span>, and '
                        + '<span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-06a.4">wp-06a.4</span>.';
                      msg.appendChild(md);
                      host.appendChild(msg);
                    }"""
                )

                # Inline refs start collapsed with 0 eager fetches (wp-fat.14).
                page.wait_for_selector("#wp06a4-e2e-msg .bead-preview-deck.is-collapsed", state="attached", timeout=10000)
                page.wait_for_timeout(200)
                self.assertEqual(
                    [u for (u, _st) in bead_responses if "/api/beads/wp-" in u or "/api/beads/batch" in u],
                    [],
                    f"{theme} pass expected 0 eager bead fetches before hover",
                )

                # Hover across all 4 tabs and assert each lazily hydrates cleanly with HTTP 200 (zero 502s)
                expected_titles = [
                    ("wp-643", "Public Website Epic"),
                    ("wp-643.1", "Core layout"),
                    ("wp-643.2", "Interactive demos"),
                    ("wp-06a.4", "Fix Bead Preview Card 502s"),
                ]
                for bid, title in expected_titles:
                    tab_sel = f'#wp06a4-e2e-msg [data-bead-deck-tab="{bid}"]'
                    page.locator(tab_sel).dispatch_event("pointerover")
                    page.wait_for_function(
                        """([expected]) => {
                          const stage = document.querySelector('#wp06a4-e2e-msg .bead-deck-stage');
                          return stage && !stage.hidden && stage.textContent.includes(expected);
                        }""",
                        arg=[title],
                        timeout=15000,
                    )

                # Verify clean 404 (never 502) for a nonexistent bead ref
                nf_status = page.evaluate(
                    """async (wrongPid) => {
                      const res = await fetch('/api/beads/zz-404?project_id=' + encodeURIComponent(wrongPid));
                      return { status: res.status, body: await res.json() };
                    }""",
                    self.proj_other["id"],
                )
                self.assertEqual(nf_status["status"], 404, nf_status)
                self.assertEqual(nf_status["body"].get("error"), "bead_not_found")
            finally:
                browser.close()

        self.assertEqual(page_errors, [], f"{theme} pass had page errors: {page_errors}")
        # Filter expected 404 resource log from our explicit zz-404 check; zero 5xx/JS errors allowed.
        bad_console = [e for e in console_errors if "404" not in e]
        self.assertEqual(bad_console, [], f"{theme} pass had unexpected console errors: {bad_console}")
        wp_responses = [
            (u, st) for (u, st) in bead_responses
            if "/api/beads/wp-" in u or ("/api/beads/batch" in u and "wp-" in u)
        ]
        self.assertGreaterEqual(len(wp_responses), 1, f"Expected >= 1 wp-* batch/preview response, got {wp_responses}")
        for url, st in wp_responses:
            self.assertEqual(st, 200, f"{theme} pass got HTTP {st} for {url}")
            # Prefix lookup routed wp-* directly to proj_wp (not projs[0] = proj_other!)
            self.assertNotIn(self.proj_other["id"], url, f"{theme} pass sent wrong project_id in {url}")
        self.assertFalse(any(st >= 500 for (_u, st) in bead_responses), f"Saw 5xx in {bead_responses}")

    def test_den_lead_bead_preview_deck_dark_and_light(self) -> None:
        self._run_theme_pass("dark")
        self._run_theme_pass("light")


if __name__ == "__main__":
    unittest.main()
