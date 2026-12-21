#!/usr/bin/env python3
"""Hermetic HTTP tests for the Track 2 Beads & Health Cockpit routes in server.py.

Covers, 100% against a real in-process WolfeDen HTTP server plus the fake
cross-platform ``bd`` CLI stub from ``tests/test_beads_store.py``:

1. ``GET /api/beads/status`` CLI detection and graceful degradation when ``bd``
   is missing: beads routes answer 503 ``bd_not_found`` with the install hint,
   while ``/api/cockpit/health`` stays 200 and reports ``degraded``.
2. Full bead lifecycle over HTTP: create (201) -> deps -> ready filters ->
   enrichment (WolfeDen thread/PR/CI pills) -> patch -> link/unlink threads ->
   close, plus query filters (status/assignee/label/limit) and validation error
   mapping (400/404/503, flag-injection ids never reach a subprocess). The
   close route's ``force`` flag is boolean-validated, ``bd 1.4.0`` refuses
   assigned closes without ``--force``, and a successful close autoclears
   ``active_beta_id`` while keeping thread and PR links.
3. ``GET /api/cockpit/health`` aggregation: seeded DAG/pack/PR-CI counts,
   project scoping of sessions and bindings, closed-bead counts, archived-
   session exclusion (flag, config id and alias), and the all-projects view.
4. Fencing & auth invariants: invalid bearer -> 401; DEMO_MODE -> 403 on every
   mutation while reads stay 200; pup read-only; alpha/beta project fences;
   untrusted request-supplied cwd fence + extra_dirs extension; den_lead
   read-all / never mutates.
5. Non-collision: the new /api/beads* and /api/cockpit* namespaces leave the
   existing /api/tasks routes untouched.
6. The smoke-test orchestrator prompt stays scrubbed of Trello mentions.

Hermeticity: the ``tests._isolation`` sandbox is installed at module import;
every temp dir, fake ``bd`` script, project manifest, link store, token file and
task-log dir lives in a ``tempfile.TemporaryDirectory``; module globals (paths,
DEMO_MODE, session/PR/approval sources, workload-guard inputs) are patched per
test and restored; ``WOLFEPACK_*`` env vars are saved and restored; the network
is never touched beyond the loopback test server.
"""
from __future__ import annotations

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
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module so module-level
# state paths are redirected away from live ~/.wolfepack, ~/.claude, ~/.gemini.
_isolation.install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402

from tests.test_beads_store import _FAKE_BD_TEMPLATE, _fake_bead, _sess  # noqa: E402


class _FakePrMonitor:
    """In-test stand-in for the module-level PR monitor singleton."""

    def __init__(self):
        self.bindings = []

    def list_bindings(self, *, active_only=False):
        out = [dict(b) for b in self.bindings]
        if active_only:
            out = [b for b in out if b.get("active")]
        return out


class _FakeApprovals:
    """Empty approvals registry so the cockpit never reads live state."""

    def list_for_project(self, project_id):
        return []

    def list_all(self, *, project_id=None):
        return []


class _BeadsRoutesHarness(unittest.TestCase):
    """Shared scaffolding: temp dirs, fake bd, patched module state, HTTP server."""

    ENV_KEYS = (
        "WOLFEPACK_BD_BIN",
        "WOLFEPACK_PROJECTS_DIR",
        "WOLFEPACK_DEN_LEAD_PATH",
        "WOLFEPACK_PR_BINDINGS_FILE",
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_TASKS_LOG_DIR",
        "FAKE_BD_MODE",
    )

    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in self.ENV_KEYS}
        tmp = tempfile.TemporaryDirectory(prefix="beads-routes-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()

        # Two project repos plus a directory that is inside no fence.
        self.repo_a = self._mkrepo("repo-a")
        self.repo_b = self._mkrepo("repo-b")
        self.elsewhere = self.tmp / "elsewhere"
        self.elsewhere.mkdir()

        # Fake cross-platform bd CLI (a .py target runs under sys.executable).
        self.bd_db_path = self.tmp / "fake-bd-db.json"
        self.bd_script = self.tmp / "fake_bd.py"
        self.bd_script.write_text(
            _FAKE_BD_TEMPLATE.replace("__DB_PATH__", json.dumps(str(self.bd_db_path))),
            encoding="utf-8",
            newline="\n",
        )

        projects_dir = self.tmp / "projects"
        projects_dir.mkdir()
        task_logs = self.tmp / "task-logs"
        task_logs.mkdir()
        os.environ["WOLFEPACK_BD_BIN"] = str(self.bd_script)
        os.environ.pop("FAKE_BD_MODE", None)
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(projects_dir)
        os.environ["WOLFEPACK_DEN_LEAD_PATH"] = str(projects_dir / "den-lead.json")
        os.environ["WOLFEPACK_PR_BINDINGS_FILE"] = str(self.tmp / "absent-bindings.json")
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(task_logs)
        self.addCleanup(self._restore_env)

        # Module-level state: storage paths, demo mode, session/PR/approval sources.
        self._patchers = []

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        _patch(_server, "WOLFEDEN_CONFIG_PATH", new=self.tmp / "wolfeden.json")
        _patch(_server, "RUNTIME_TOKENS_PATH", new=self.tmp / "runtime-tokens-global.json")
        _patch(_server, "WOLFEDEN_TASKS_PATH", new=self.tmp / "tasks.json")
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_projects, "PROJECTS_PATH", new=projects_dir / "projects.json")
        _patch(_projects, "PROJECTS_DIR", new=projects_dir)
        _patch(_projects, "DEN_LEAD_PATH", new=projects_dir / "den-lead.json")
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server, "_APPROVALS", new=_FakeApprovals())
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        self._sessions_mock = _patch(_server, "_list_sessions", return_value=[])
        self.pr_fake = _FakePrMonitor()
        _patch(_server, "_get_pr_monitor", return_value=self.pr_fake)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._RECENT_LAUNCH_TS[:] = []

        self.proj_a = self._mk_project("Repo A", "repo-a", self.repo_a)
        self.proj_b = self._mk_project("Repo B", "repo-b", self.repo_b)

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown_harness)

    # -- teardown ----------------------------------------------------------------

    def _teardown_harness(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self._server_thread.join(timeout=5)
        for patcher in reversed(self._patchers):
            try:
                patcher.stop()
            except Exception:
                pass
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- helpers -----------------------------------------------------------------

    def _mkrepo(self, name):
        repo = self.tmp / name
        (repo / ".git").mkdir(parents=True)
        return repo

    def _mk_project(self, name, slug, root_cwd, **extra):
        payload = {"name": name, "slug": slug, "root_cwd": str(root_cwd)}
        payload.update(extra)
        project, _state = _projects.create_project(payload)
        return project

    def _pid(self, project):
        return str(project["id"])

    def _q(self, **params):
        return urllib.parse.urlencode({k: str(v) for k, v in params.items() if v is not None})

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=15)
        try:
            if headers is None:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            else:
                hdrs = dict(headers)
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
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed

    def _token(self, thread_id, *, project_id=None, tier=None, alpha_handle=None):
        return _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )

    def _auth(self, token):
        return {"Authorization": "Bearer " + str(token)}

    def _seed_beads(self, rows):
        self.bd_db_path.write_text(
            json.dumps(list(rows), indent=2) + "\n", encoding="utf-8", newline="\n"
        )

    def _set_sessions(self, sessions):
        self._sessions_mock.return_value = [dict(s) for s in sessions]

    # -- shared mutation list (every mutating route, one each) ---------------------

    def _mutations(self, pid):
        q = self._q(project_id=pid)
        encoded_tid = urllib.parse.quote("harness:pup-x", safe="")
        return [
            ("POST", "/api/beads", {"project_id": pid, "title": "nope"}),
            ("PATCH", "/api/beads/bd-0001", {"project_id": pid, "status": "closed"}),
            ("POST", "/api/beads/bd-0001/close", {"project_id": pid, "reason": "nope"}),
            ("POST", "/api/beads/bd-0002/deps", {"project_id": pid, "depends_on_id": "bd-0001"}),
            ("POST", "/api/beads/bd-0001/links", {"project_id": pid, "thread_id": "harness:pup-x"}),
            ("DELETE", "/api/beads/bd-0002/deps/bd-0001?" + q, None),
            ("DELETE", "/api/beads/bd-0001/links/threads/" + encoded_tid + "?" + q, None),
        ]


class TestBeadsCliStatusAndDegradation(_BeadsRoutesHarness):
    def test_status_reports_available_fake_bd(self):
        status, body = self._req("GET", "/api/beads/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["available"])
        self.assertEqual(body["version"], "bd version 0.42.0-fake")
        self.assertEqual(body["path"], str(self.bd_script))
        self.assertEqual(body["install_hint"], _beads_store.BEADS_INSTALL_HINT)

    def test_status_reports_unavailable_when_bd_missing(self):
        os.environ["WOLFEPACK_BD_BIN"] = str(self.tmp / "no-such-bd.exe")
        status, body = self._req("GET", "/api/beads/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["available"])
        self.assertTrue(body["error"])
        self.assertIn("gastownhall/beads", body["install_hint"])

    def test_beads_routes_degrade_with_503_when_bd_missing(self):
        os.environ["WOLFEPACK_BD_BIN"] = str(self.tmp / "no-such-bd.exe")
        pid_a = self._pid(self.proj_a)
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a))
        self.assertEqual(status, 503)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "bd_not_found")
        self.assertIn("gastownhall/beads", body["install_hint"])

    def test_cockpit_degrades_gracefully_without_bd(self):
        os.environ["WOLFEPACK_BD_BIN"] = str(self.tmp / "no-such-bd.exe")
        pid_a = self._pid(self.proj_a)
        status, body = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertFalse(body["beads_cli"]["available"])
        dag = body["dag"]
        self.assertFalse(dag["available"])
        self.assertTrue(dag["error"])
        for key in ("total_count", "ready_count", "open_count", "in_progress_count", "closed_count"):
            self.assertEqual(dag[key], 0, key)
        self.assertEqual(dag["ready_tasks"], [])
        self.assertEqual(body["pack"]["total_threads"], 0)
        self.assertEqual(body["pr_ci"]["total_bound"], 0)
        self.assertIsInstance(body["workload_guard"], dict)
        self.assertEqual(body["health"]["status"], "degraded")
        codes = [alert["code"] for alert in body["health"]["alerts"]]
        self.assertIn("bd_cli_missing", codes)

    def test_cockpit_without_project_id_reports_healthy_shell(self):
        status, body = self._req("GET", "/api/cockpit/health")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertIsNone(body["project"]["id"])
        self.assertFalse(body["dag"]["available"])
        self.assertIn("project_cwd", body["dag"]["error"])
        self.assertEqual(body["pack"]["total_threads"], 0)
        self.assertEqual(body["health"]["status"], "healthy")


class TestBeadsCrudLifecycle(_BeadsRoutesHarness):
    def test_full_lifecycle(self):
        pid_a = self._pid(self.proj_a)
        q = self._q(project_id=pid_a)

        # create -> 201 with the normalized bead row
        status, body = self._req("POST", "/api/beads", {
            "project_id": pid_a, "title": "First bead",
            "priority": "P1", "labels": ["alpha", "ui"],
        })
        self.assertEqual(status, 201, body)
        self.assertTrue(body["ok"])
        bead = body["bead"]
        self.assertEqual(bead["id"], "bd-0001")
        self.assertEqual(bead["title"], "First bead")
        self.assertEqual(bead["status"], "open")
        self.assertEqual(bead["priority"], "1")
        self.assertIn("alpha", bead["labels"])
        self.assertEqual(body["project_id"], pid_a)

        status, body = self._req("POST", "/api/beads", {"project_id": pid_a, "title": "Second bead"})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["bead"]["id"], "bd-0002")

        # list
        status, body = self._req("GET", "/api/beads?" + q)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["project_id"], pid_a)

        # deps: bd-0002 is blocked by bd-0001
        status, body = self._req("POST", "/api/beads/bd-0002/deps",
                                 {"project_id": pid_a, "depends_on_id": "bd-0001"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead_id"], "bd-0002")
        self.assertEqual(body["depends_on_id"], "bd-0001")
        self.assertEqual(body["dep_type"], "blocks")

        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, ready="1"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])

        # enriched ready list, before any linkage exists
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, ready="1", enriched="1"))
        self.assertEqual(status, 200, body)
        we = body["beads"][0]["wolfeden"]
        self.assertEqual(we["link"]["thread_ids"], [])
        self.assertEqual(we["threads"], [])
        self.assertIsNone(we["active_beta"])
        self.assertIsNone(we["pr"])

        # patch: status + assignee + add_labels
        status, body = self._req("PATCH", "/api/beads/bd-0001", {
            "project_id": pid_a, "status": "in_progress",
            "assignee": "rowan", "add_labels": ["wip"],
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead"]["status"], "in_progress")
        self.assertEqual(body["bead"]["assignee"], "rowan")
        self.assertIn("wip", body["bead"]["labels"])

        # single-bead GET is always enriched; unknown bead is 404 not_found
        status, body = self._req("GET", "/api/beads/bd-0001?" + q)
        self.assertEqual(status, 200, body)
        self.assertIn("wolfeden", body["bead"])
        status, body = self._req("GET", "/api/beads/bd-9999?" + q)
        self.assertEqual(status, 404, body)
        self.assertEqual(body["code"], "not_found")

        # link threads: pup + beta (beta becomes the active_beta_id)
        status, body = self._req("POST", "/api/beads/bd-0001/links",
                                 {"project_id": pid_a, "thread_id": "harness:pup-x", "role": "pup"})
        self.assertEqual(status, 200, body)
        self.assertIn("harness:pup-x", body["link"]["thread_ids"])
        status, body = self._req("POST", "/api/beads/bd-0001/links",
                                 {"project_id": pid_a, "thread_id": "harness:beta-a", "role": "beta"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["link"]["active_beta_id"], "harness:beta-a")

        self._set_sessions([
            _sess("harness:pup-x", role="pup", status="running", project_id=pid_a),
            _sess("harness:beta-a", role="beta", status="running", project_id=pid_a),
        ])
        status, body = self._req("GET", "/api/beads/bd-0001?" + q)
        self.assertEqual(status, 200, body)
        we = body["bead"]["wolfeden"]
        self.assertEqual({t["id"] for t in we["threads"]}, {"harness:pup-x", "harness:beta-a"})
        roles = {t["id"]: t["role"] for t in we["threads"]}
        self.assertEqual(roles["harness:pup-x"], "pup")
        self.assertEqual(roles["harness:beta-a"], "beta")
        self.assertEqual(we["active_beta"]["id"], "harness:beta-a")
        self.assertIsNone(we["pr"])

        # PR link + live binding merge (live CI wins over the stored value)
        self.pr_fake.bindings = [{
            "thread_id": "harness:pup-x", "repo": "o/r", "pr_number": 42,
            "url": "https://github.com/o/r/pull/42", "head_ref": "rowan/beads-routes",
            "ci_state": "PASS", "active": True, "failing_checks": [],
        }]
        status, body = self._req("POST", "/api/beads/bd-0001/links", {
            "project_id": pid_a, "pr_number": 42, "pr_url": "https://github.com/o/r/pull/42",
            "branch": "rowan/beads-routes", "pr_repo": "o/r", "ci_status": "pending",
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["link"]["pr_number"], 42)
        self.assertEqual(body["link"]["ci_status"], "pending")
        self.assertEqual(body["link"]["pr_repo"], "o/r")

        status, body = self._req("GET", "/api/beads/bd-0001?" + q)
        self.assertEqual(status, 200, body)
        pr = body["bead"]["wolfeden"]["pr"]
        self.assertEqual(pr["repo"], "o/r")
        self.assertEqual(pr["pr_number"], 42)
        self.assertEqual(pr["ci_status"], "pass")
        self.assertEqual(pr["branch"], "rowan/beads-routes")

        # remove the dependency: bd-0002 becomes ready (bd-0001 is in_progress)
        status, body = self._req("DELETE", "/api/beads/bd-0002/deps/bd-0001?" + q)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead_id"], "bd-0002")
        self.assertEqual(body["depends_on_id"], "bd-0001")
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, ready="1"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0002"])

        # unlink a thread; the beta stays linked and stays active beta
        encoded_tid = urllib.parse.quote("harness:pup-x", safe="")
        status, body = self._req("DELETE", "/api/beads/bd-0001/links/threads/" + encoded_tid + "?" + q)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["thread_id"], "harness:pup-x")
        self.assertEqual(body["link"]["thread_ids"], ["harness:beta-a"])
        self.assertEqual(body["link"]["active_beta_id"], "harness:beta-a")

        # close with a reason
        status, body = self._req("POST", "/api/beads/bd-0002/close",
                                 {"project_id": pid_a, "reason": "shipped"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead"]["status"], "closed")
        self.assertEqual(body["bead"]["closed_reason"], "shipped")
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, ready="1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["beads"], [])

    def test_validation_and_error_mapping(self):
        pid_a = self._pid(self.proj_a)
        q = self._q(project_id=pid_a)

        # flag-injection bead id is rejected before any subprocess runs
        status, body = self._req("GET", "/api/beads/--flag?" + q)
        self.assertEqual(status, 400, body)
        self.assertIn("bead_id", body.get("error", ""))

        # missing / invalid / unknown project ids
        status, body = self._req("GET", "/api/beads")
        self.assertEqual(status, 400, body)
        self.assertEqual(body["code"], "missing_project_id")
        status, body = self._req("GET", "/api/beads?" + self._q(project_id="bad!id"))
        self.assertEqual(status, 400, body)
        self.assertEqual(body["code"], "invalid_project_id")
        status, body = self._req("GET", "/api/beads?" + self._q(project_id="zzz-nope"))
        self.assertEqual(status, 404, body)
        self.assertEqual(body["code"], "project_not_found")

        # create without a title
        status, body = self._req("POST", "/api/beads", {"project_id": pid_a})
        self.assertEqual(status, 400, body)
        self.assertIn("title", body.get("error", ""))

        # links without thread_id or PR fields
        status, body = self._req("POST", "/api/beads/bd-0001/links", {"project_id": pid_a})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "thread_id or PR link fields required")

        # patch with an invalid status
        self._seed_beads([_fake_bead("bd-0001")])
        status, body = self._req("PATCH", "/api/beads/bd-0001",
                                 {"project_id": pid_a, "status": "not_a_status"})
        self.assertEqual(status, 400, body)

        # limit handling: garbage is a 400, a valid int truncates
        self._seed_beads([_fake_bead("bd-0001"), _fake_bead("bd-0002")])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, limit="abc"))
        self.assertEqual(status, 400, body)
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, limit="1"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])

    def test_list_filters_status_assignee_label(self):
        pid_a = self._pid(self.proj_a)
        self._seed_beads([
            _fake_bead("bd-0001", status="open", assignee="rowan", labels=["ui"]),
            _fake_bead("bd-0002", status="in_progress"),
            _fake_bead("bd-0003", status="closed"),
        ])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, status="in_progress"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0002"])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, assignee="rowan"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, label="ui"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, ready="1"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])
        # an invalid status filter is a validation 400, never a 500
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, status="nonsense"))
        self.assertEqual(status, 400, body)

    def test_close_force_flag_and_active_beta_autoclear(self):
        pid_a = self._pid(self.proj_a)
        q = self._q(project_id=pid_a)
        # an assigned, in-progress bead with a beta, a pup and a PR linked to it
        self._seed_beads([_fake_bead("bd-0001", status="in_progress", assignee="rowan")])
        status, body = self._req("POST", "/api/beads/bd-0001/links",
                                 {"project_id": pid_a, "thread_id": "harness:beta-a",
                                  "set_active_beta": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["link"]["active_beta_id"], "harness:beta-a")
        status, body = self._req("POST", "/api/beads/bd-0001/links",
                                 {"project_id": pid_a, "thread_id": "harness:pup-x", "role": "pup"})
        self.assertEqual(status, 200, body)
        status, body = self._req("POST", "/api/beads/bd-0001/links", {
            "project_id": pid_a, "pr_number": 42, "pr_url": "https://github.com/o/r/pull/42",
            "branch": "rowan/close-force", "pr_repo": "o/r", "ci_status": "pending",
        })
        self.assertEqual(status, 200, body)
        self._set_sessions([
            _sess("harness:beta-a", role="beta", status="running", project_id=pid_a),
            _sess("harness:pup-x", role="pup", status="running", project_id=pid_a),
        ])

        # a non-boolean force is a 400 before any subprocess runs
        status, body = self._req("POST", "/api/beads/bd-0001/close",
                                 {"project_id": pid_a, "force": "yes"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "force must be a boolean")

        # force=False on an assigned bead: bd 1.4.0 refuses; nothing is cleared
        status, body = self._req("POST", "/api/beads/bd-0001/close",
                                 {"project_id": pid_a, "force": False})
        self.assertNotEqual(status, 200)
        self.assertEqual(body["code"], "bd_error")
        self.assertIn("--force", body.get("stderr", ""))
        status, body = self._req("GET", "/api/beads/bd-0001?" + q)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead"]["status"], "in_progress")
        link = body["bead"]["wolfeden"]["link"]
        self.assertEqual(link["active_beta_id"], "harness:beta-a")  # failed close clears nothing
        self.assertEqual(sorted(link["thread_ids"]), ["harness:beta-a", "harness:pup-x"])
        self.assertEqual(link["pr_number"], 42)

        # the default force=True closes the assigned bead and clears only the beta
        status, body = self._req("POST", "/api/beads/bd-0001/close",
                                 {"project_id": pid_a, "reason": "done"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead"]["status"], "closed")
        self.assertEqual(body["bead"]["closed_reason"], "done")
        status, body = self._req("GET", "/api/beads/bd-0001?" + q)
        self.assertEqual(status, 200, body)
        link = body["bead"]["wolfeden"]["link"]
        self.assertIsNone(link["active_beta_id"])  # autocleared on close
        self.assertEqual(sorted(link["thread_ids"]), ["harness:beta-a", "harness:pup-x"])
        self.assertEqual(link["pr_number"], 42)
        self.assertEqual(link["branch"], "rowan/close-force")


class TestCockpitHealthEndpoint(_BeadsRoutesHarness):
    def _seed_cockpit_state(self):
        pid_a = self._pid(self.proj_a)
        pid_b = self._pid(self.proj_b)
        self._seed_beads([
            _fake_bead("bd-0001", status="open"),
            _fake_bead("bd-0002", status="open", depends_on=["bd-0001"]),
            _fake_bead("bd-0003", status="in_progress"),
            _fake_bead("bd-0004", status="closed"),
        ])
        status, body = self._req("POST", "/api/beads/bd-0001/links",
                                 {"project_id": pid_a, "thread_id": "harness:pup-x", "role": "pup"})
        self.assertEqual(status, 200, body)
        self._set_sessions([
            _sess("harness:pup-x", role="pup", status="running", project_id=pid_a),
            _sess("harness:idle-a", role="pup", status="done", project_id=pid_a),
            _sess("harness:beta-b", role="beta", status="running", project_id=pid_b),
        ])
        self.pr_fake.bindings = [{
            "thread_id": "harness:pup-x", "repo": "o/r", "pr_number": 7,
            "url": "https://github.com/o/r/pull/7", "head_ref": "rowan/cockpit",
            "ci_state": "PASS", "active": True, "failing_checks": [],
        }]
        return pid_a, pid_b

    def test_cockpit_counts_seeded_project_state(self):
        pid_a, _pid_b = self._seed_cockpit_state()
        status, body = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["project"]["id"], pid_a)
        self.assertTrue(body["beads_cli"]["available"])

        dag = body["dag"]
        self.assertTrue(dag["available"])
        self.assertEqual(dag["total_count"], 4)
        self.assertEqual(dag["open_count"], 2)
        self.assertEqual(dag["in_progress_count"], 1)
        self.assertEqual(dag["closed_count"], 1)
        self.assertEqual(dag["blocked_count"], 0)
        self.assertEqual(dag["ready_count"], 1)
        self.assertEqual(dag["ready_tasks"][0]["id"], "bd-0001")
        self.assertEqual(dag["ready_tasks"][0]["wolfeden"]["threads"][0]["id"], "harness:pup-x")

        pack = body["pack"]
        self.assertEqual(pack["total_threads"], 2)  # beta-b belongs to the other project
        self.assertEqual(pack["running_count"], 1)
        self.assertEqual(pack["active_pups"], 1)
        self.assertEqual(pack["active_betas"], 0)
        self.assertEqual(pack["blocked_count"], 0)
        self.assertEqual(pack["pending_approvals_count"], 0)

        pr_ci = body["pr_ci"]
        self.assertEqual(pr_ci["total_bound"], 1)
        self.assertEqual(pr_ci["passing_count"], 1)
        self.assertEqual(pr_ci["failing_count"], 0)

        self.assertEqual(body["workload_guard"]["level"], "ok")
        self.assertEqual(body["health"]["status"], "healthy")
        self.assertEqual(body["health"]["alerts"], [])

    def test_closed_beads_listed_and_counted(self):
        pid_a = self._pid(self.proj_a)
        self._seed_beads([
            _fake_bead("bd-0001", status="open"),
            _fake_bead("bd-0002", status="open"),
            _fake_bead("bd-0003", status="closed"),
            _fake_bead("bd-0004", status="closed"),
            _fake_bead("bd-0005", status="closed"),
        ])
        # the unfiltered list passes --all (bd 1.4.0), so closed beads come back too
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["count"], 5)
        self.assertEqual(
            {b["id"] for b in body["beads"]},
            {"bd-0001", "bd-0002", "bd-0003", "bd-0004", "bd-0005"},
        )
        # the cockpit reports the exact closed count from the same --all listing
        status, body = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, body)
        dag = body["dag"]
        self.assertTrue(dag["available"])
        self.assertEqual(dag["total_count"], 5)
        self.assertEqual(dag["open_count"], 2)
        self.assertEqual(dag["closed_count"], 3)

    def test_cockpit_excludes_archived_sessions(self):
        pid_a = self._pid(self.proj_a)
        self._seed_beads([_fake_bead("bd-0001", status="open")])
        # persisted config archives one session by id and one by alias id
        (self.tmp / "wolfeden.json").write_text(
            json.dumps({"archived_ids": ["harness:arch-cfg", "harness:arch-alias-old"]}),
            encoding="utf-8", newline="\n",
        )
        self._set_sessions([
            _sess("harness:live-pup", role="pup", status="running", project_id=pid_a),
            _sess("harness:arch-flag", role="pup", status="blocked", archived=True,
                  blocker_summary="stale", project_id=pid_a),
            _sess("harness:arch-cfg", role="pup", status="blocked", project_id=pid_a),
            _sess("harness:arch-new", role="beta", alias_ids=["harness:arch-alias-old"],
                  status_preview_kind="blocked", project_id=pid_a),
        ])
        status, body = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, body)
        pack = body["pack"]
        self.assertEqual(pack["total_threads"], 1)  # only the live pup counts
        self.assertEqual(pack["running_count"], 1)
        self.assertEqual(pack["active_pups"], 1)
        self.assertEqual(pack["blocked_count"], 0)  # archived blocked threads never count
        self.assertEqual(pack["blocked_threads"], [])
        self.assertEqual(body["health"]["status"], "healthy")
        self.assertEqual(body["health"]["alerts"], [])

    def test_cockpit_all_projects_view(self):
        self._seed_cockpit_state()
        status, body = self._req("GET", "/api/cockpit/health")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertIsNone(body["project"]["id"])
        # no project cwd -> the DAG degrades, everything else stays populated
        self.assertFalse(body["dag"]["available"])
        self.assertIn("project_cwd", body["dag"]["error"])
        self.assertEqual(body["pack"]["total_threads"], 3)  # unscoped: every session
        self.assertEqual(body["pr_ci"]["total_bound"], 1)
        self.assertEqual(body["health"]["status"], "healthy")


class TestBeadsFencingAndAuth(_BeadsRoutesHarness):
    def test_unauthenticated_callers_get_401_human_auth_required(self):
        pid_a = self._pid(self.proj_a)
        q = self._q(project_id=pid_a)
        for method, path, payload in (
            ("GET", "/api/beads?" + q, None),
            ("GET", "/api/beads/bd-0001?" + q, None),
            ("GET", "/api/beads/batch?ids=bd-0001", None),
            ("GET", "/api/cockpit/health?" + q, None),
            ("POST", "/api/beads", {"project_id": pid_a, "title": "x"}),
        ):
            with self.subTest(method=method, path=path):
                status, body = self._req(method, path, payload, headers={})
                self.assertEqual(status, 401, body)
                self.assertEqual(body["code"], "human_auth_required")

    def test_invalid_bearer_token_gets_401(self):
        hdrs = self._auth("deadbeef" * 8)
        pid_a = self._pid(self.proj_a)
        q = self._q(project_id=pid_a)
        status, body = self._req("GET", "/api/beads?" + q, headers=hdrs)
        self.assertEqual(status, 401, body)
        self.assertEqual(body["code"], "invalid_thread_token")
        status, body = self._req("GET", "/api/beads/status", headers=hdrs)
        self.assertEqual(status, 401, body)
        status, body = self._req("GET", "/api/cockpit/health?" + q, headers=hdrs)
        self.assertEqual(status, 401, body)
        status, body = self._req("POST", "/api/beads", {"project_id": pid_a, "title": "x"}, headers=hdrs)
        self.assertEqual(status, 401, body)

    def test_demo_mode_blocks_all_mutations_but_allows_reads(self):
        pid_a = self._pid(self.proj_a)
        self._seed_beads([_fake_bead("bd-0001"), _fake_bead("bd-0002")])
        with mock.patch.object(_server, "DEMO_MODE", True):
            for method, path, body in self._mutations(pid_a):
                status, resp = self._req(method, path, body)
                self.assertEqual(status, 403, (method, path, resp))
                self.assertEqual(resp["code"], "demo_mode", (method, path))
            # reads still work in demo mode
            status, resp = self._req("GET", "/api/beads?" + self._q(project_id=pid_a))
            self.assertEqual(status, 200, resp)
            self.assertEqual(resp["count"], 2)
            status, resp = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_a))
            self.assertEqual(status, 200, resp)

    def test_pup_agent_is_read_only_and_project_fenced(self):
        pid_a = self._pid(self.proj_a)
        pid_b = self._pid(self.proj_b)
        self._seed_beads([_fake_bead("bd-0001")])
        hdrs = self._auth(self._token("harness:pup-a", project_id=pid_a, tier="pup"))

        # reads inside the token's project (and by default) work
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a), headers=hdrs)
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])
        status, body = self._req("GET", "/api/beads", headers=hdrs)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["project_id"], pid_a)
        status, body = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_a), headers=hdrs)
        self.assertEqual(status, 200, body)

        # another project is fenced
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_b), headers=hdrs)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")

        # every mutation is refused for pups
        for method, path, body in self._mutations(pid_a):
            status, resp = self._req(method, path, body, headers=hdrs)
            self.assertEqual(status, 403, (method, path, resp))
            self.assertEqual(resp["code"], "pup_forbidden", (method, path))

        # a token bound to no project can never touch beads
        orphan = self._auth(self._token("harness:pup-orphan", project_id="", tier="pup"))
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a), headers=orphan)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")

    def test_alpha_and_beta_agents_write_within_their_project_only(self):
        pid_a = self._pid(self.proj_a)
        pid_b = self._pid(self.proj_b)
        alpha = self._auth(self._token("harness:alpha-a", project_id=pid_a, tier="alpha"))
        beta = self._auth(self._token("harness:beta-b", project_id=pid_b, tier="beta"))

        # alpha creates and patches inside its own project without naming it
        status, body = self._req("POST", "/api/beads", {"title": "alpha bead"}, headers=alpha)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["project_id"], pid_a)
        created_id = body["bead"]["id"]
        status, body = self._req("PATCH", "/api/beads/" + created_id,
                                 {"status": "in_progress"}, headers=alpha)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead"]["status"], "in_progress")
        # ... but never in another project
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_b), headers=alpha)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")
        status, body = self._req("POST", "/api/beads", {"project_id": pid_b, "title": "x"}, headers=alpha)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")

        # beta does the same on the other side
        self._seed_beads([_fake_bead("bd-0007")])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_b), headers=beta)
        self.assertEqual(status, 200, body)
        status, body = self._req("POST", "/api/beads/bd-0007/close",
                                 {"project_id": pid_b, "reason": "beta done"}, headers=beta)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bead"]["status"], "closed")
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a), headers=beta)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")

    def test_untrusted_cwd_is_fenced_and_extra_dirs_extends_it(self):
        pid_a = self._pid(self.proj_a)
        alpha = self._auth(self._token("harness:alpha-a", project_id=pid_a, tier="alpha"))

        # request-supplied cwd pointing outside the manifest fence is refused
        status, body = self._req("POST", "/api/beads",
                                 {"project_id": pid_a, "title": "x", "project_cwd": str(self.repo_b)},
                                 headers=alpha)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")
        status, body = self._req("POST", "/api/beads",
                                 {"project_id": pid_a, "title": "x", "cwd": str(self.elsewhere)},
                                 headers=alpha)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a, cwd=str(self.repo_b)),
                                 headers=alpha)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")

        # extra_dirs widens the fence: repo_b becomes usable for this project
        fenced = self._mk_project("Fenced Extra", "fenced-extra", self.repo_a,
                                  extra_dirs=[str(self.repo_b)])
        pid_f = self._pid(fenced)
        fenced_hdrs = self._auth(self._token("harness:alpha-f", project_id=pid_f, tier="alpha"))
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_f, cwd=str(self.repo_b)),
                                 headers=fenced_hdrs)
        self.assertEqual(status, 200, body)
        status, body = self._req("POST", "/api/beads",
                                 {"project_id": pid_f, "title": "x", "project_cwd": str(self.repo_b)},
                                 headers=fenced_hdrs)
        self.assertEqual(status, 201, body)
        # still fenced against a directory that is in no root
        status, body = self._req("POST", "/api/beads",
                                 {"project_id": pid_f, "title": "x", "project_cwd": str(self.elsewhere)},
                                 headers=fenced_hdrs)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")

    def test_den_lead_reads_every_project_but_never_mutates(self):
        pid_a = self._pid(self.proj_a)
        pid_b = self._pid(self.proj_b)
        self._seed_beads([_fake_bead("bd-0001")])
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-seat"})
        hdrs = self._auth(self._token("harness:den-seat", project_id="", tier="den_lead",
                                      alpha_handle="sara"))

        # read-all visibility across projects
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a), headers=hdrs)
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_b), headers=hdrs)
        self.assertEqual(status, 200, body)
        status, body = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_b), headers=hdrs)
        self.assertEqual(status, 200, body)

        # but beads still need a project to scope to
        status, body = self._req("GET", "/api/beads", headers=hdrs)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["code"], "missing_project_id")

        # den lead never mutates
        for method, path, body in self._mutations(pid_a):
            status, resp = self._req(method, path, body, headers=hdrs)
            self.assertEqual(status, 403, (method, path, resp))
            self.assertEqual(resp["code"], "den_lead_read_only", (method, path))


class TestTasksNonCollision(_BeadsRoutesHarness):
    def test_beads_and_cockpit_namespaces_leave_tasks_routes_untouched(self):
        pid_a = self._pid(self.proj_a)

        # the existing kanban route keeps its exact shape
        status, tasks_body = self._req("GET", "/api/tasks")
        self.assertEqual(status, 200, tasks_body)
        self.assertIsInstance(tasks_body.get("tasks"), list)
        self.assertIn("bg_tasks", tasks_body)
        self.assertIn("workload_guard", tasks_body)

        # the new namespaces answer alongside it
        status, beads_body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, beads_body)
        status, status_body = self._req("GET", "/api/beads/status")
        self.assertEqual(status, 200, status_body)
        status, cockpit_body = self._req("GET", "/api/cockpit/health?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, cockpit_body)

        # neither namespace leaks into the other
        status, _body = self._req("GET", "/api/tasks/beads")
        self.assertEqual(status, 400)  # bg_tasks rejects non-bg task id shape
        status, body = self._req("GET", "/api/beads/tasks?" + self._q(project_id=pid_a))
        self.assertEqual(status, 404)  # "tasks" is a valid bead-id shape but no such bead
        self.assertEqual(body["code"], "not_found")


class TestCockpitAndBeadsUI(unittest.TestCase):
    """Static DOM/API-wiring checks for the Queue #3 Phase 2 cockpit + beads UI.

    Read-only text assertions against ``packages/wolfeden/index.html`` (no
    server, no browser), plus a ``node --check`` syntax gate over the inline
    ``<script>`` blocks. The node gate skips when node is not installed; any
    non-zero node exit fails the test.
    """

    @classmethod
    def setUpClass(cls):
        cls.html_path = WOLFEDEN_DIR / "index.html"
        cls.html = cls.html_path.read_text(encoding="utf-8")

    def _assert_present(self, needles):
        for needle in needles:
            with self.subTest(needle=needle[:80]):
                self.assertIn(needle, self.html)

    def _extract_function(self, name):
        marker = "function " + name + "("
        start = self.html.find(marker)
        self.assertNotEqual(start, -1, "%s not found in index.html" % marker)
        open_pos = self.html.find("{", start)
        self.assertNotEqual(open_pos, -1)
        depth = 0
        for i in range(open_pos, len(self.html)):
            ch = self.html[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return self.html[start:i + 1]
        self.fail("unbalanced braces while extracting %s" % name)

    def test_cockpit_strip_dom_ids_exist(self):
        self._assert_present([
            'id="cockpitHealthStrip"',
            'id="cockpitHealthBadge"',
            'id="cockpitPackCounters"',
            'id="cockpitBlockedPill"',
            'id="cockpitApprovalsPill"',
            'id="cockpitPrCiPill"',
            'id="cockpitGuardPill"',
            'id="cockpitOpenBeadsBtn"',
            'id="cockpitReadyCountPill"',
            'id="cockpitBdBanner"',
            'id="cockpitBdBannerText"',
            'id="cockpitBdBannerDismiss"',
        ])

    def test_beads_board_dom_ids_and_filter_tabs_exist(self):
        # Phase 2 replaced the split tasks-mode board with one unified Beads
        # cockpit: layout tabs (board/agents/dag) over project/pack/agent/
        # priority filters, a search box and the initiative rollup bar.
        self._assert_present([
            'id="beadsBoardPanel"',
            'id="beadsToolbar"',
            'id="beadsLayoutTabs"',
            'data-beads-layout="board"',
            'data-beads-layout="agents"',
            'data-beads-layout="dag"',
            'id="beadsProjectSelect"',
            'BEADS_ALL_PROJECTS = "__all__"',
            'id="beadsPackFilter"',
            'id="beadsAgentFilter"',
            'id="beadsPriorityFilter"',
            'id="beadsGroupByInitBtn"',
            'id="beadsSearchInput"',
            'id="beadsBoardNotice"',
            'id="beadsViewport"',
            'id="beadsKanbanBoard"',
            'id="beadsAgentLanes"',
            'id="beadsDagList"',
            'id="syncBeadsPrsBtn"',
            'id="refreshBeadsBtn"',
            'id="openNewBeadModalBtn"',
        ])
        # the split-mode shell is retired
        for gone in ('id="tasksModeTabs"', 'id="kanbanBoard"'):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, self.html)

    def test_split_mode_retired_and_layout_tabs_present(self):
        # The old tasks-mode toggle (beads vs kanban) and its kanban DOM are
        # retired; the unified cockpit switches board/agents/dag layouts inside
        # the beads panel and refreshes the list when the tasks view opens.
        for gone in ('id="tasksModeTabs"', 'id="openTaskModalBtn"',
                     'id="kanbanBoard"', 'id="tasksArchivedList"'):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, self.html)
        self._assert_present([
            'id="beadsLayoutTabs"',
            'data-beads-layout="board"',
            'data-beads-layout="agents"',
            'data-beads-layout="dag"',
            'if (state.view === "tasks" && window._fetchBeadsList) window._fetchBeadsList();',
        ])

    def test_bead_modal_dom_ids_exist(self):
        self._assert_present([
            'id="newBeadModal"',
            'id="newBeadTitle"',
            'id="newBeadDesc"',
            'id="newBeadPriority"',
            'id="newBeadLabels"',
            'id="newBeadDeps"',
            'id="newBeadError"',
            'id="submitNewBeadBtn"',
            'id="cancelNewBeadBtn"',
            'id="closeNewBeadModalBtn"',
            'id="linkBeadPrModal"',
            'id="linkBeadPrId"',
            'id="linkBeadPrNumber"',
            'id="linkBeadPrCi"',
            'id="linkBeadPrUrl"',
            'id="linkBeadPrRepo"',
            'id="linkBeadPrBranch"',
            'id="linkBeadPrError"',
            'id="submitLinkBeadPrBtn"',
            'id="cancelLinkBeadPrBtn"',
            'id="closeLinkBeadPrModalBtn"',
        ])

    def test_api_wiring_strings_present(self):
        self._assert_present([
            '"/api/cockpit/health"',
            '"/api/beads?"',
            '"/api/beads/"',
            '"/api/beads/sync-prs"',
            '"/links"',
        ])

    def test_controller_hooks_are_exposed_and_wired(self):
        self._assert_present([
            "window._fetchCockpitHealth = fetchCockpitHealth;",
            "window._fetchBeadsList = fetchBeadsList;",
            # the tasks-view refresh hook replaced the split-mode beads toggle
            'if (state.view === "tasks" && window._fetchBeadsList) window._fetchBeadsList();',
            # drag-and-drop status moves, the optimistic-update rollback and
            # the click-to-copy / focus affordances on the unified board
            "moveBeadStatusOptimistic",
            "dataset.dropStatus",
            "Status update rolled back",
            "data-copy-bead-id",
            "copyBeadId",
            "data-focus-bead",
            "focusBeadById",
        ])

    def test_finish_restart_reconnect_reenables_button_and_keeps_flow(self):
        body = self._extract_function("finishRestartReconnect")
        self.assertIn("hdrRestartBtn", body)
        self.assertIn("disabled = false", body)
        # the Track B restart flow itself is untouched
        self.assertIn('clearSidebarReconnectError("restart")', body)
        self.assertIn("reconnectSidebarEvents()", body)
        self.assertIn("fetchBgTasks()", body)
        self.assertIn('state.drawerTab === "terminal"', body)
        self.assertIn("renderDrawerTerminalLiveList()", body)
        self.assertIn("_fetchCockpitHealth", body)

    def test_track_b_markers_intact(self):
        # Track B's data paths survive the unified cockpit (drawer terminal
        # live list, background-task fetch, legacy-task import drawer); its
        # split-mode kanban shell DOM is retired.
        self._assert_present([
            "renderDrawerTerminalLiveList",
            "fetchBgTasks",
            'id="legacyTasksBanner"',
            'id="importLegacyTasksBtn"',
            'id="archiveLegacyTasksBtn"',
            "importLegacyTaskToBead",
        ])
        for gone in ('id="kanbanBoard"', 'id="tasksArchivedList"',
                     'id="openTaskModalBtn"'):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, self.html)

    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS syntax gate skipped")
        blocks = re.findall(r"<script>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(blocks, "no inline <script> blocks found in index.html")
        tmp_dir = ROOT / ".wolfepack-tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        for idx, block in enumerate(blocks):
            path = tmp_dir / ("cockpit_ui_block_%d.js" % idx)
            path.write_text(block, encoding="utf-8", newline="\n")
            try:
                proc = subprocess.run(
                    [node, "--check", str(path)],
                    capture_output=True, text=True, errors="replace", timeout=120,
                )
                self.assertEqual(
                    proc.returncode, 0,
                    "node --check failed on inline <script> block %d:\n%s" % (idx, proc.stderr),
                )
            finally:
                path.unlink(missing_ok=True)


class TestSmokeTestPromptScrub(unittest.TestCase):
    """The smoke-test orchestrator prompt must stay scrubbed of the retired Trello workflow."""

    def test_no_trello_mentions_in_smoke_test_prompt(self):
        prompt_path = ROOT / "packages" / "packrun" / "prompts" / "smoke-test-orchestrator.md"
        self.assertTrue(prompt_path.is_file(), prompt_path)
        text = prompt_path.read_text(encoding="utf-8").lower()
        self.assertNotIn("trello", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
