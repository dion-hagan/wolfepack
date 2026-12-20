"""Hermetic tests for the Background Command Manager and the graceful
WolfeDen self-restart (Pup 4 — Queue #2 verification).

Classes
  1. TestBackgroundTaskLifecycle             — oneshot spawn → subscribe stream,
                                               tail/offset output, disk log,
                                               done wake, failed & timed_out,
                                               _OutputRing bounds, kanban
                                               coexistence on the HTTP routes.
  2. TestMonitorAndTaskStop                  — notify_on_match debounce, HTTP
                                               stop kills the process,
                                               shutdown_all semantics.
  3. TestBackgroundTaskFencingAndPermissions — demo mode, auth, project fence,
                                               Tier 1/2/3 command policy,
                                               cross-project and sibling-vs-
                                               descendant access, Den Lead.
  4. TestGracefulSelfRestart                 — authorization, validation, 409
                                               guards, 202 flow, SSE broadcast,
                                               port-bind retry, health headers,
                                               Windows spawn flags/breakaway
                                               fallback and guard release when
                                               the replacement dies at spawn.
  5. TestTerminalAndRestartUIAndDocs         — index.html markers + node --check
                                               and SKILL.md documentation.
  6. TestRealSubprocessSelfRestart           — the real thing: a genuine
                                               replacement process, and (on
                                               Windows) survival of the Windows
                                               Job Object the old server sat in.

Safety rails honoured in this file:
  * A real restart NEVER runs inside the shared test process. In every hermetic
    class both ``_server._schedule_server_restart`` and
    ``_server._execute_server_restart`` are replaced with recorders, so no stray
    timer can fire ``os._exit(0)`` in this interpreter. ``TestRealSubprocessSelfRestart``
    runs the restart for real, but only in a spawned child process of its own,
    on an ephemeral port, with ``USERPROFILE``/``HOME`` pointed at a temp dir:
    the live ``:4100`` server and the live ``~/.claude/`` are never touched, and
    every spawned pid is killed in ``finally``.
  * The restart success path deliberately never releases ``_RESTART_LOCK``
    (process-exit design); cleanup releases it and resets
    ``_RESTART_IN_PROGRESS`` after every test.
  * Task logs, the kanban store and project roots live in per-test temp dirs;
    every spawned child is terminated via shutdown_all(include_daemons=True).
  * Spawned commands are cross-platform (``[sys.executable, ...]`` lists for
    real execution; policy-rejected string commands never spawn).
"""
from __future__ import annotations

import errno
import http.client
import json
import os
import pathlib
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bg_tasks as _bg_tasks  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
SKILL_MD = ROOT / "skills" / "wolfeden-sessions" / "SKILL.md"

TERMINAL = _bg_tasks.TERMINAL_STATUSES


def _human() -> dict:
    """A Human caller dict (no thread token) for manager-level calls."""
    return {"kind": "human", "authenticated": True, "thread_id": "", "tier": "human", "project_id": ""}


def _function_body(js: str, name: str):
    """Brace-counted body of ``function <name>(...) { ... }`` in inline JS."""
    m = re.search(r"function\s+%s\s*\(" % re.escape(name), js)
    if not m:
        return None
    start = js.find("{", m.end())
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(js)):
        ch = js[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return js[start:i + 1]
    return None


class _BgtasksHermeticMixin:
    """Temp-dir sandbox + isolated WolfeDen HTTP server for these tests."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="bgtasks-restart-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo_a = self._mkrepo("repo-a")
        self.repo_b = self._mkrepo("repo-b")
        self.repo_c = self._mkrepo("repo-c")
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.log_dir = self.tmp / "task-logs"
        self.log_dir.mkdir()
        self.cfg_path = self.tmp / "wolfeden.json"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.kanban_tasks_path = self.tmp / "wolfeden-tasks.json"
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        self.den_lead_path = self.tmp / "den-lead.json"
        self.profiles_path = self.tmp / "profiles.json"

        self._env_saved = []
        for key in (
            "WOLFEPACK_TASKS_LOG_DIR",
            "WOLFEPACK_RUNTIME_TOKENS_PATH",
            "WOLFEPACK_PROJECTS_DIR",
            "WOLFEPACK_DEN_LEAD_PATH",
        ):
            self._env_saved.append((key, os.environ.get(key)))
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(self.log_dir)

        # Recorders: wakes go through the patched _enqueue_parent_callback;
        # restart scheduling/execution are faked so os._exit never happens.
        self.wake_items = []
        self.restart_schedule_calls = []
        self.restart_execute_calls = []

        def _fake_enqueue_parent_callback(parent_id, item, *, attempt_drain=True):
            self.wake_items.append({"parent_id": parent_id, "item": item})
            return None

        def _fake_execute_server_restart(**kwargs):
            self.restart_execute_calls.append(kwargs)

        def _fake_schedule_server_restart(**kwargs):
            self.restart_schedule_calls.append(kwargs)
            # Mimic the real scheduler's flag, then run the recorder inline —
            # no Timer is ever created, so nothing can fire os._exit(0).
            _server._RESTART_IN_PROGRESS = True
            _fake_execute_server_restart(
                drain_timeout_s=float(kwargs.get("drain_timeout_s", 15.0)),
                active_run_ids=list(kwargs.get("active_run_ids") or []),
                force=bool(kwargs.get("force", False)),
            )

        self._patchers = []
        for patcher in (
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path),
            mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path),
            mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.kanban_tasks_path),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path),
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]),
            mock.patch.object(_server, "_attach_git_pr", side_effect=lambda session, *a, **k: session),
            mock.patch.object(_server, "_compute_spend_guard", return_value={}),
            mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda session, *a, **k: session),
            mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")),
            mock.patch.object(_server, "_enqueue_parent_callback", side_effect=_fake_enqueue_parent_callback),
            mock.patch.object(_server, "_execute_server_restart", side_effect=_fake_execute_server_restart),
            mock.patch.object(_server, "_schedule_server_restart", side_effect=_fake_schedule_server_restart),
            mock.patch.object(_server.WolfeDenHandler, "log_message"),
        ):
            patcher.start()
            self._patchers.append(patcher)
        self.addCleanup(self._cleanup_hermetic)

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._http_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._http_thread.start()

    def _cleanup_hermetic(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
            self._http_thread.join(timeout=3)
        except Exception:
            pass
        mgr = getattr(_server, "_BG_TASKS", None)
        if mgr is not None:
            try:
                mgr.shutdown_all(include_daemons=True)
            except Exception:
                pass
        _server._BG_TASKS = None
        _server._RESTART_IN_PROGRESS = False
        _server._RESTART_COMPLETE_EVENT.clear()
        try:
            # The success path never releases this lock (process-exit design).
            _server._RESTART_LOCK.release()
        except RuntimeError:
            pass
        for patcher in reversed(self._patchers):
            try:
                patcher.stop()
            except Exception:
                pass
        for name in ("_reset_runtime_tokens_cache", "_invalidate_sessions_cache", "_reset_parent_wake_state"):
            fn = getattr(_server, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        for key, old in self._env_saved:
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        try:
            self._tmp.cleanup()
        except OSError:
            pass

    # --- HTTP helpers ---------------------------------------------------------

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            status = resp.status
            out_headers = {str(k).lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()
        try:
            parsed = json.loads(data) if data.strip() else {}
        except ValueError:
            parsed = {"_raw": data}
        return status, parsed, out_headers

    def _sse_frames(self, path, timeout=15):
        """Read SSE frames line-by-line until a ``done`` event or EOF."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        frames = []
        try:
            conn.request("GET", path, headers={"Connection": "close"})
            resp = conn.getresponse()
            status = resp.status
            if status != 200:
                return status, frames
            cur_event = None
            cur_data = []
            while True:
                raw = resp.fp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("event:"):
                    cur_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    cur_data.append(line.split(":", 1)[1].lstrip())
                elif line == "":
                    if cur_event is not None:
                        frames.append((cur_event, "\n".join(cur_data)))
                        if cur_event == "done":
                            break
                    cur_event = None
                    cur_data = []
        finally:
            conn.close()
        return status, frames

    def _auth(self, token):
        return {"Authorization": "Bearer " + token}

    def _agent_headers(self, thread_id, *, project_id=None, tier=None, alpha_handle=None):
        token = _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )
        return self._auth(token)

    def _wait_task(self, fetch, task_id, *, timeout=15.0):
        """Poll ``fetch(task_id)`` (→ body dict with "task") until terminal."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = fetch(task_id)
            status = str((last.get("task") or {}).get("status") or "")
            if status in TERMINAL:
                return last
            time.sleep(0.05)
        raise AssertionError("task %s never settled within %ss (last=%r)" % (task_id, timeout, last))

    # --- sandbox helpers ------------------------------------------------------

    def _mkrepo(self, name):
        root = self.tmp / name
        (root / ".git").mkdir(parents=True)
        return root

    def _mk_project(self, name, slug, root, delegation=None):
        payload = {"name": name, "slug": slug, "root_cwd": str(root)}
        if delegation is not None:
            payload["permission_delegation"] = delegation
        project, _state = _projects.create_project(payload)
        return project


# =============================================================================
# 1. Background task lifecycle
# =============================================================================


class TestBackgroundTaskLifecycle(_BgtasksHermeticMixin, unittest.TestCase):
    def _mgr(self, wakes=None, events=None):
        kwargs = {"log_dir": str(self.log_dir)}
        if wakes is not None:
            kwargs["wake_fn"] = lambda tid, msg, meta: wakes.append((tid, msg, meta))
        if events is not None:
            kwargs["on_event"] = lambda *a, **k: events.append(a)
        return _bg_tasks.BackgroundTaskManager(**kwargs)

    def test_oneshot_lifecycle_output_offsets_log_and_done_wake(self):
        wakes = []
        events = []
        mgr = self._mgr(wakes=wakes, events=events)
        human = _human()
        cmd = [sys.executable, "-u", "-c",
               "import time; print('alpha-line'); time.sleep(0.4); print('beta-line')"]
        snap = mgr.start_task({
            "command": cmd,
            "cwd": str(self.repo_a),
            "kind": "oneshot",
            "timeout_s": 60,
            "owner_thread_id": "harness:pup-owner",
            "notify_on_done": True,
            "label": "lifecycle-oneshot",
        }, caller=human, srv=None)
        tid = snap["id"]
        self.assertRegex(tid, r"^bg_[0-9a-f]{8}$")
        self.assertEqual(snap["task_id"], tid)
        self.assertEqual(snap["status"], "running")
        self.assertEqual(snap["kind"], "oneshot")
        self.assertEqual(snap["label"], "lifecycle-oneshot")
        self.assertEqual(snap["owner_thread_id"], "harness:pup-owner")

        # Live subscribe: chunks then one done event on the queue.
        _snapshot, _initial, _next_off, _trunc, q, unsub = mgr.subscribe(tid, caller=human, srv=None)
        self.addCleanup(unsub)
        chunks = []
        done_item = None
        deadline = time.monotonic() + 12
        while done_item is None and time.monotonic() < deadline:
            try:
                item = q.get(timeout=1.0)
            except queue.Empty:
                continue
            itype = str((item or {}).get("type") or "")
            if itype == "chunk":
                chunks.append(str(item.get("text") or ""))
            elif itype == "done":
                done_item = item
        self.assertIsNotNone(done_item, "subscribe queue never delivered a done event")
        self.assertEqual(done_item["task"]["status"], "done")
        self.assertEqual(done_item["task"]["exit_code"], 0)
        self.assertIn("beta-line", "".join(chunks))

        # Settled state via get_task: tail output + offsets.
        final = self._wait_task(lambda t: mgr.get_task(t, caller=human, srv=None), tid, timeout=10)
        self.assertEqual(final["task"]["status"], "done")
        self.assertEqual(final["task"]["exit_code"], 0)
        self.assertIn("alpha-line", final["output"])
        self.assertIn("beta-line", final["output"])
        total = final["next_offset"]
        self.assertGreater(total, 0)
        self.assertFalse(final["truncated"])
        # Resume from offset 0 replays everything; from the end replays nothing.
        whole = mgr.get_task(tid, caller=human, srv=None, offset=0)
        self.assertEqual(whole["output"], final["output"])
        self.assertEqual(whole["next_offset"], total)
        past_end = mgr.get_task(tid, caller=human, srv=None, offset=total)
        self.assertEqual(past_end["output"], "")
        self.assertEqual(past_end["next_offset"], total)

        # One structured completion wake to the owning session.
        deadline = time.monotonic() + 5
        while not wakes and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(wakes), 1)
        target, msg, meta = wakes[0]
        self.assertEqual(target, "harness:pup-owner")
        self.assertTrue(msg.startswith("[Background Task Completed]"))
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual(meta["task_id"], tid)
        self.assertTrue(any(name == "tasks" for name, _payload in events),
                        "lifecycle should publish 'tasks' SSE events")

        # Disk log under the temp log dir.
        log_path = pathlib.Path(final["task"]["log_path"])
        self.assertEqual(log_path.parent, self.log_dir)
        text = ""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
            if "finished" in text:
                break
            time.sleep(0.05)
        self.assertIn("started", text)
        self.assertIn("alpha-line", text)
        self.assertIn("finished status=done", text)

    def test_nonzero_exit_marks_failed(self):
        wakes = []
        mgr = self._mgr(wakes=wakes)
        human = _human()
        snap = mgr.start_task({
            "command": [sys.executable, "-u", "-c",
                        "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
            "cwd": str(self.repo_a),
            "kind": "oneshot",
            "timeout_s": 60,
            "owner_thread_id": "harness:pup-owner",
            "notify_on_done": True,
        }, caller=human, srv=None)
        tid = snap["id"]
        final = self._wait_task(lambda t: mgr.get_task(t, caller=human, srv=None), tid, timeout=15)
        self.assertEqual(final["task"]["status"], "failed")
        self.assertEqual(final["task"]["exit_code"], 3)
        self.assertIn("boom", final["output"])
        deadline = time.monotonic() + 5
        while not wakes and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(wakes), 1)
        _target, msg, meta = wakes[0]
        self.assertTrue(msg.startswith("[Background Task Completed]"))
        self.assertIn("Status: failed | Exit code: 3", msg)
        self.assertEqual(meta["status"], "failed")
        self.assertEqual(meta["exit_code"], 3)

    def test_oneshot_timeout_terminates_process(self):
        wakes = []
        mgr = self._mgr(wakes=wakes)
        human = _human()
        snap = mgr.start_task({
            "command": [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
            "cwd": str(self.repo_a),
            "kind": "oneshot",
            "timeout_s": 1,
            "owner_thread_id": "harness:pup-owner",
            "notify_on_done": False,
        }, caller=human, srv=None)
        tid = snap["id"]
        final = self._wait_task(lambda t: mgr.get_task(t, caller=human, srv=None), tid, timeout=15)
        self.assertEqual(final["task"]["status"], "timed_out")
        deadline = time.monotonic() + 10.0
        while final["task"]["duration_s"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
            final = mgr.get_task(tid, caller=human, srv=None)
        duration = final["task"]["duration_s"]
        self.assertIsNotNone(duration)
        self.assertLess(float(duration), 15)
        proc = mgr._tasks[tid].get("proc")
        self.assertIsNotNone(proc)
        self.assertIsNotNone(proc.poll(), "timed-out task's process must be gone")
        self.assertEqual(wakes, [], "notify_on_done=False must not wake the owner")

    def test_output_ring_line_cap_byte_cap_and_offsets(self):
        ring = _bg_tasks._OutputRing(max_bytes=4096, max_lines=4)
        offs = [ring.append("line-%d\n" % i) for i in range(6)]
        self.assertTrue(ring.truncated, "line cap eviction must set truncated")
        self.assertEqual(ring.total_lines, 6)
        self.assertEqual(ring.total_bytes, 6 * 7)
        for (s1, e1), (s2, _e2) in zip(offs, offs[1:]):
            self.assertEqual(e1, s2, "append offsets must chain monotonically")
        text, next_off, _trunc = ring.tail_lines(10)
        self.assertEqual(text, "line-2\nline-3\nline-4\nline-5\n")
        self.assertEqual(next_off, ring.total_bytes)
        text2, _n2, trunc2 = ring.tail_lines(2)
        self.assertEqual(text2, "line-4\nline-5\n")
        self.assertTrue(trunc2)
        text3, total3, lost3 = ring.read_from_offset(offs[4][0])
        self.assertEqual(text3, "line-4\nline-5\n")
        self.assertEqual(total3, ring.total_bytes)
        self.assertFalse(lost3)
        text4, _t4, lost4 = ring.read_from_offset(0)
        self.assertTrue(lost4, "offset older than the retained window reports loss")
        self.assertIn("line-2", text4)

        ring2 = _bg_tasks._OutputRing(max_bytes=1024, max_lines=100)
        big = ("x" * 600) + "\n"  # 601 bytes; two appends exceed the cap
        ring2.append(big)
        ring2.append(big)
        self.assertTrue(ring2.truncated)
        text5, next5, _t5 = ring2.tail_lines(10)
        self.assertEqual(text5, big)
        self.assertEqual(next5, 2 * len(big.encode("utf-8")))

    def test_get_task_validation_and_offsets(self):
        st, body, _ = self._req("GET", "/api/tasks/not-a-valid-id")
        self.assertEqual(st, 400, body)
        self.assertEqual(body.get("code"), "bad_request")
        st, body, _ = self._req("GET", "/api/tasks/bg_deadbeef")
        self.assertEqual(st, 404, body)
        self.assertEqual(body.get("code"), "task_not_found")
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": [sys.executable, "-u", "-c", "print('solo')"],
            "cwd": str(self.repo_a), "kind": "oneshot", "timeout_s": 30,
        })
        self.assertEqual(st, 202, body)
        tid = body["task"]["id"]
        self._wait_task(lambda t: self._req("GET", "/api/tasks/" + t)[1], tid, timeout=15)
        st, body, _ = self._req("GET", "/api/tasks/%s?tail=abc" % tid)
        self.assertEqual(st, 400)
        self.assertIn("invalid tail or offset", body.get("error") or "")
        st, body, _ = self._req("GET", "/api/tasks/%s?offset=xx" % tid)
        self.assertEqual(st, 400)
        full = self._req("GET", "/api/tasks/%s" % tid)[1]
        total = full["next_offset"]
        self.assertGreater(total, 0)
        self.assertIn("solo", full["output"])
        st, body, _ = self._req("GET", "/api/tasks/%s?offset=%d" % (tid, total))
        self.assertEqual(st, 200)
        self.assertEqual(body["output"], "")
        self.assertEqual(body["next_offset"], total)
        st, body, _ = self._req("GET", "/api/tasks/%s?offset=0" % tid)
        self.assertEqual(st, 200)
        self.assertEqual(body["output"], full["output"])

    def test_stream_endpoint_frames_for_running_task(self):
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": [sys.executable, "-u", "-c",
                        "import time; print('mid'); time.sleep(1.2); print('end-marker')"],
            "cwd": str(self.repo_a), "kind": "oneshot", "timeout_s": 30,
        })
        self.assertEqual(st, 202, body)
        tid = body["task"]["id"]
        status, frames = self._sse_frames("/api/tasks/%s/stream" % tid)
        self.assertEqual(status, 200)
        self.assertTrue(frames, "no SSE frames received")
        self.assertEqual(frames[0][0], "task")
        self.assertEqual(frames[-1][0], "done")
        task_payload = json.loads(frames[0][1])
        self.assertEqual(task_payload["task"]["id"], tid)
        done_payload = json.loads(frames[-1][1])
        self.assertEqual(done_payload["task"]["status"], "done")
        self.assertEqual(done_payload["task"]["exit_code"], 0)
        chunk_text = "".join(
            str(json.loads(d).get("text") or "") for ev, d in frames if ev == "chunk"
        )
        self.assertIn("end-marker", chunk_text)

    def test_stream_of_finished_task_short_circuits(self):
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": [sys.executable, "-u", "-c", "print('fin-marker')"],
            "cwd": str(self.repo_a), "kind": "oneshot", "timeout_s": 30,
        })
        self.assertEqual(st, 202, body)
        tid = body["task"]["id"]
        self._wait_task(lambda t: self._req("GET", "/api/tasks/" + t)[1], tid, timeout=15)
        status, frames = self._sse_frames("/api/tasks/%s/stream" % tid)
        self.assertEqual(status, 200)
        events = [ev for ev, _d in frames]
        self.assertEqual(events, ["task", "done"])
        task_payload = json.loads(frames[0][1])
        self.assertIn("fin-marker", task_payload.get("output") or "")
        self.assertEqual(json.loads(frames[1][1])["task"]["status"], "done")

    def test_kanban_and_bg_tasks_coexist(self):
        proj_a = self._mk_project(
            "Alpha Repo", "alpha-repo", self.repo_a,
            delegation={"mode": "beta_delegated", "presets": ["python-dev"]},
        )
        (self.repo_a / "sample.py").write_text("print('sample')\n", encoding="utf-8", newline="\n")
        agent_headers = self._agent_headers(
            "harness:alpha-a", project_id=proj_a["id"], tier="alpha", alpha_handle="sara"
        )
        with mock.patch.object(_server, "_create_task") as mk, \
                mock.patch.object(_server, "_update_task") as mut:
            st, body, _ = self._req("POST", "/api/tasks/start", {
                "command": [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
                "cwd": str(self.repo_a), "project_id": proj_a["id"],
                "kind": "oneshot", "timeout_s": 120, "label": "human-task",
            })
            self.assertEqual(st, 202, body)
            t_human = body["task"]["id"]
            st, body, _ = self._req("POST", "/api/tasks/start", {
                "command": "python -m py_compile sample.py",
                "cwd": str(self.repo_a), "kind": "oneshot", "timeout_s": 60,
                "label": "agent-task",
            }, headers=agent_headers)
            self.assertEqual(st, 202, body)
            t_agent = body["task"]["id"]
            # /api/tasks/start must route to the bg manager, never to the
            # kanban create/update handlers.
            mk.assert_not_called()
            mut.assert_not_called()

            # Bare human GET keeps the kanban shape and adds bg_tasks.
            st, body, _ = self._req("GET", "/api/tasks")
            self.assertEqual(st, 200, body)
            for key in ("tasks", "active_count", "archived_count", "bg_tasks", "workload_guard"):
                self.assertIn(key, body)
            self.assertEqual(body["tasks"], [])
            self.assertEqual(body["active_count"], 0)
            self.assertEqual(body["archived_count"], 0)
            self.assertEqual(
                sorted(t["id"] for t in body["bg_tasks"]), sorted([t_human, t_agent])
            )

            # ?type=bg returns the bg list under both keys.
            st, body, _ = self._req("GET", "/api/tasks?type=bg")
            self.assertEqual(st, 200, body)
            self.assertEqual(
                sorted(t["id"] for t in body["tasks"]), sorted([t_human, t_agent])
            )
            self.assertEqual(
                sorted(t["id"] for t in body["bg_tasks"]), sorted([t_human, t_agent])
            )

            # An agent (no query) gets the bg list — only its own visible tasks.
            st, body, _ = self._req("GET", "/api/tasks", headers=agent_headers)
            self.assertEqual(st, 200, body)
            self.assertEqual([t["id"] for t in body["tasks"]], [t_agent])
            self.assertEqual([t["id"] for t in body["bg_tasks"]], [t_agent])
            mk.assert_not_called()
            mut.assert_not_called()


# =============================================================================
# 2. Monitor wakes and stopping
# =============================================================================


class TestMonitorAndTaskStop(_BgtasksHermeticMixin, unittest.TestCase):
    def test_monitor_match_debounce_single_wake_then_http_stop(self):
        cmd = [sys.executable, "-u", "-c",
               "import time; print('ERROR alpha'); print('ERROR beta'); time.sleep(30)"]
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": cmd, "cwd": str(self.repo_a), "kind": "oneshot",
            "owner_thread_id": "harness:pup-watch", "timeout_s": 120,
            "notify_on_match": "ERROR", "min_interval_s": 10.0, "label": "watched",
        })
        self.assertEqual(st, 202, body)
        tid = body["task"]["id"]
        out = ""
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            st, body, _ = self._req("GET", "/api/tasks/" + tid)
            self.assertEqual(st, 200, body)
            out = body.get("output") or ""
            if "ERROR alpha" in out and "ERROR beta" in out:
                break
            time.sleep(0.1)
        self.assertIn("ERROR alpha", out)
        self.assertIn("ERROR beta", out)
        # Both matching lines land well inside min_interval_s=10: exactly one wake.
        time.sleep(0.4)
        wakes = [w for w in self.wake_items if w["parent_id"] == "harness:pup-watch"]
        self.assertEqual(len(wakes), 1, "matching wakes must be debounced to exactly one")
        item = wakes[0]["item"]
        self.assertEqual(item.get("child_id"), tid)
        self.assertIn("[Background Task Match]", item.get("message") or "")
        self.assertIn("ERROR", item.get("message") or "")
        st, body, _ = self._req("GET", "/api/tasks/" + tid)
        self.assertEqual(body["task"]["match_notify_count"], 1)

        st, body, _ = self._req("POST", "/api/tasks/%s/stop" % tid)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["task"]["status"], "stopped")
        proc = _server._get_bg_tasks()._tasks[tid].get("proc")
        self.assertIsNotNone(proc)
        self.assertIsNotNone(proc.poll(), "stopped task's process must have exited")

    def test_shutdown_all_stops_oneshots_and_respects_daemon_keep(self):
        mgr = _bg_tasks.BackgroundTaskManager(
            log_dir=str(self.log_dir), on_event=lambda *a, **k: None
        )
        human = _human()

        def sleep_cmd():
            return [sys.executable, "-u", "-c", "import time; time.sleep(30)"]

        t1 = mgr.start_task({
            "command": sleep_cmd(), "cwd": str(self.repo_a),
            "kind": "oneshot", "timeout_s": 120,
        }, caller=human, srv=None)
        t2 = mgr.start_task({
            "command": sleep_cmd(), "cwd": str(self.repo_a),
            "kind": "daemon", "keep_on_server_restart": False,
        }, caller=human, srv=None)
        t3 = mgr.start_task({
            "command": sleep_cmd(), "cwd": str(self.repo_a),
            "kind": "daemon", "keep_on_server_restart": True,
        }, caller=human, srv=None)
        for t in (t1, t2, t3):
            self.assertEqual(
                mgr.get_task(t["id"], caller=human, srv=None)["task"]["status"], "running"
            )
        oneshot_ids = mgr.active_oneshot_ids()
        self.assertIn(t1["id"], oneshot_ids)
        self.assertNotIn(t2["id"], oneshot_ids)
        self.assertNotIn(t3["id"], oneshot_ids)

        stopped = mgr.shutdown_all()
        self.assertEqual(stopped, 2, "oneshot + non-keep daemon stop; keep-daemon survives")
        self.assertEqual(mgr.get_task(t1["id"], caller=human, srv=None)["task"]["status"], "stopped")
        self.assertEqual(mgr.get_task(t2["id"], caller=human, srv=None)["task"]["status"], "stopped")
        self.assertEqual(mgr.get_task(t3["id"], caller=human, srv=None)["task"]["status"], "running")
        self.assertIsNotNone(mgr._tasks[t1["id"]]["proc"].poll())
        self.assertIsNotNone(mgr._tasks[t2["id"]]["proc"].poll())

        stopped2 = mgr.shutdown_all(include_daemons=True)
        self.assertEqual(stopped2, 1)
        self.assertEqual(mgr.get_task(t3["id"], caller=human, srv=None)["task"]["status"], "stopped")
        self.assertIsNotNone(mgr._tasks[t3["id"]]["proc"].poll())

    def test_stop_shell_command_kills_grandchild_process(self):
        """Stopping a shell=True task must terminate spawned grandchildren, not just cmd/sh."""
        pid_file = self.tmp / "grandchild.pid"
        grandchild_script = (
            "import os, pathlib, subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "pathlib.Path(%r).write_text(str(p.pid), encoding='utf-8'); "
            "print('GRANDCHILD_READY', flush=True); "
            "time.sleep(60)" % str(pid_file)
        )
        shell_cmd = '"%s" -u -c "%s"' % (sys.executable, grandchild_script)
        st, started, _ = self._req("POST", "/api/tasks/start", {
            "command": shell_cmd,
            "cwd": str(self.repo_a),
            "kind": "daemon",
        })
        self.assertEqual(st, 202, started)
        tid = started["task"]["id"]
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not pid_file.is_file():
            time.sleep(0.05)
        self.assertTrue(pid_file.is_file(), "grandchild pid file was never created")
        gpid = int(pid_file.read_text(encoding="utf-8").strip())

        st, stopped, _ = self._req("POST", "/api/tasks/%s/stop" % tid, {})
        self.assertEqual(st, 200, stopped)
        self.assertEqual(stopped["task"]["status"], "stopped")

        # Give the OS a moment to reap the terminated grandchild PID.
        reap_deadline = time.monotonic() + 5.0
        while time.monotonic() < reap_deadline and _server._pid_alive(gpid):
            time.sleep(0.05)
        self.assertFalse(_server._pid_alive(gpid), "grandchild pid %d survived shell stop" % gpid)


# =============================================================================
# 3. Fencing and permissions over HTTP
# =============================================================================


class TestBackgroundTaskFencingAndPermissions(_BgtasksHermeticMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.proj_a = self._mk_project(
            "Alpha Repo", "alpha-repo", self.repo_a,
            delegation={"mode": "beta_delegated", "presets": ["python-dev"]},
        )
        self.proj_b = self._mk_project(
            "Beta Repo", "beta-repo", self.repo_b,
            delegation={"mode": "beta_delegated", "presets": ["shell-inspect"]},
        )
        self.proj_c = self._mk_project(
            "Gamma Repo", "gamma-repo", self.repo_c,
            delegation={"mode": "human_only"},
        )
        (self.repo_a / "sample.py").write_text("print('sample')\n", encoding="utf-8", newline="\n")
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-seat"})
        self.tok_alpha_a = _server._issue_thread_token(
            "harness:alpha-a", project_id=self.proj_a["id"], tier="alpha", alpha_handle="sara"
        )
        self.tok_pup_a2 = _server._issue_thread_token(
            "harness:pup-a2", project_id=self.proj_a["id"], tier="pup"
        )
        self.tok_pup_b = _server._issue_thread_token(
            "harness:pup-b", project_id=self.proj_b["id"], tier="pup"
        )
        self.tok_den = _server._issue_thread_token(
            "harness:den-seat", project_id="", tier="den_lead", alpha_handle="sara"
        )

    def _start_sleep_task(self, **extra):
        payload = {
            "command": [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
            "cwd": str(self.repo_a), "kind": "oneshot", "timeout_s": 120,
        }
        payload.update(extra)
        st, body, _ = self._req("POST", "/api/tasks/start", payload)
        self.assertEqual(st, 202, body)
        return body["task"]["id"]

    def test_demo_mode_blocks_bg_routes_and_shapes_reads(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            st, body, _ = self._req("GET", "/api/tasks")
            self.assertEqual(st, 200, body)
            self.assertIn("tasks", body)
            self.assertIn("archived", body)
            self.assertEqual(body.get("bg_tasks"), [])
            st, body, _ = self._req("GET", "/api/tasks?type=bg")
            self.assertEqual(st, 200, body)
            self.assertEqual(body.get("tasks"), [])
            self.assertEqual(body.get("bg_tasks"), [])
            st, body, _ = self._req("POST", "/api/tasks/start", {
                "command": "echo hi", "cwd": str(self.repo_a),
            })
            self.assertEqual(st, 403, body)
            st, body, _ = self._req("POST", "/api/tasks/bg_deadbeef/stop")
            self.assertEqual(st, 403, body)

    def test_unauthenticated_agent_start_rejected(self):
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": "git status", "cwd": str(self.repo_a),
        }, headers={"X-WolfeDen-Thread-Id": "harness:pup-anon"})
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), "auth_token_required")

    def test_unauthenticated_agent_cannot_stop(self):
        tid = self._start_sleep_task(project_id=self.proj_a["id"])
        st, body, _ = self._req(
            "POST", "/api/tasks/%s/stop" % tid,
            headers={"X-WolfeDen-Thread-Id": "harness:pup-anon"},
        )
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), "auth_token_required")

    def test_cwd_outside_project_fence_denied(self):
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": "git status", "cwd": str(self.repo_b),
        }, headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

    def test_tier3_commands_blocked_for_agents(self):
        for cmd in ("cat .env", "git push origin main"):
            st, body, _ = self._req("POST", "/api/tasks/start", {
                "command": cmd, "cwd": str(self.repo_a),
            }, headers=self._auth(self.tok_alpha_a))
            self.assertEqual(st, 403, (cmd, body))
            self.assertEqual(body.get("code"), "command_blocked", cmd)
            self.assertEqual(body.get("tier"), 3, cmd)
        st, body, _ = self._req("GET", "/api/tasks?type=bg")
        self.assertEqual(body.get("tasks"), [], "blocked commands must not create tasks")

    def test_tier2_command_denied_for_non_den_lead(self):
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": "git status", "cwd": str(self.repo_b),
        }, headers=self._auth(self.tok_pup_b))
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "permission_denied")
        self.assertEqual(body.get("tier"), 2)

    def test_tier1_python_dev_command_accepted(self):
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": "python -m py_compile sample.py",
            "cwd": str(self.repo_a), "kind": "oneshot", "timeout_s": 60,
            "label": "tier1",
        }, headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 202, body)
        task = body["task"]
        self.assertEqual(task["owner_thread_id"], "harness:alpha-a")
        self.assertEqual(task["project_id"], self.proj_a["id"])
        self.assertEqual(task["kind"], "oneshot")
        tid = task["id"]
        final = self._wait_task(lambda t: self._req("GET", "/api/tasks/" + t)[1], tid, timeout=20)
        # Whether the bare `python` on PATH succeeds or not is irrelevant here;
        # what matters is that Tier-1 authorization let it spawn and settle.
        self.assertIn(final["task"]["status"], ("done", "failed"))

    def test_cross_project_access_denied(self):
        tid = self._start_sleep_task(project_id=self.proj_a["id"])
        st, body, _ = self._req("GET", "/api/tasks/" + tid)
        self.assertEqual(st, 200, body)
        st, body, _ = self._req("GET", "/api/tasks/" + tid, headers=self._auth(self.tok_pup_b))
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")
        st, body, _ = self._req(
            "POST", "/api/tasks/%s/stop" % tid, headers=self._auth(self.tok_pup_b)
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")
        st, body, _ = self._req(
            "GET", "/api/tasks?project_id=" + self.proj_a["id"], headers=self._auth(self.tok_pup_b)
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")
        st, body, _ = self._req(
            "GET", "/api/tasks?project_id=" + self.proj_b["id"], headers=self._auth(self.tok_pup_b)
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body.get("tasks"), [])

    def test_sibling_denied_but_owner_descendant_parent_allowed(self):
        tid = self._start_sleep_task(
            project_id=self.proj_a["id"], owner_thread_id="harness:beta-x"
        )
        tid2 = self._start_sleep_task(
            project_id=self.proj_a["id"], owner_thread_id="harness:beta-x"
        )
        tok_alpha_y = _server._issue_thread_token(
            "harness:alpha-y", project_id=self.proj_a["id"], tier="alpha", alpha_handle="sara"
        )
        tok_lonely = _server._issue_thread_token(
            "harness:lonely-p", project_id=self.proj_a["id"], tier="pup"
        )
        graph = [
            {"id": "harness:alpha-y", "parent_id": None},
            {"id": "harness:beta-x", "parent_id": "harness:alpha-y"},
            {"id": "harness:pup-z", "parent_id": "harness:beta-x"},
            {"id": "harness:lonely-p", "parent_id": None},
        ]
        with mock.patch.object(_server, "_list_sessions", lambda *a, **k: [dict(s) for s in graph]):
            # Unrelated session in the same project: denied both ways.
            st, body, _ = self._req(
                "POST", "/api/tasks/%s/stop" % tid2, headers=self._auth(tok_lonely)
            )
            self.assertEqual(st, 403, body)
            self.assertEqual(body.get("code"), "task_access_denied")
            st, body, _ = self._req("GET", "/api/tasks/" + tid2, headers=self._auth(tok_lonely))
            self.assertEqual(st, 403, body)
            self.assertEqual(body.get("code"), "task_access_denied")
            # Parent Alpha of the task owner: may read and stop.
            st, body, _ = self._req("GET", "/api/tasks/" + tid, headers=self._auth(tok_alpha_y))
            self.assertEqual(st, 200, body)
            st, body, _ = self._req(
                "POST", "/api/tasks/%s/stop" % tid, headers=self._auth(tok_alpha_y)
            )
            self.assertEqual(st, 200, body)
            self.assertEqual(body["task"]["status"], "stopped")

    def test_den_lead_task_rights_and_human_only_block(self):
        # Den Lead may start a Tier-2-classified task on a normal project.
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
            "cwd": str(self.repo_a), "project_id": self.proj_a["id"],
            "kind": "daemon", "label": "den-daemon",
        }, headers=self._auth(self.tok_den))
        self.assertEqual(st, 202, body)
        tid = body["task"]["id"]
        st, body, _ = self._req("GET", "/api/tasks/" + tid, headers=self._auth(self.tok_den))
        self.assertEqual(st, 200, body)
        st, body, _ = self._req(
            "POST", "/api/tasks/%s/stop" % tid, headers=self._auth(self.tok_den)
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["task"]["status"], "stopped")
        # human_only project: Den Lead cannot start there...
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": "git status", "cwd": str(self.repo_c),
            "project_id": self.proj_c["id"],
        }, headers=self._auth(self.tok_den))
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "human_approval_required")
        # ...nor read or stop a Human-started task inside it...
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
            "cwd": str(self.repo_c), "project_id": self.proj_c["id"],
            "kind": "oneshot", "timeout_s": 120,
        })
        self.assertEqual(st, 202, body)
        tid_c = body["task"]["id"]
        st, body, _ = self._req("GET", "/api/tasks/" + tid_c, headers=self._auth(self.tok_den))
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "human_approval_required")
        st, body, _ = self._req(
            "POST", "/api/tasks/%s/stop" % tid_c, headers=self._auth(self.tok_den)
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "human_approval_required")
        # ...but Tier-3 stays blocked for Den Lead too.
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": "cat .env", "cwd": str(self.repo_a),
            "project_id": self.proj_a["id"],
        }, headers=self._auth(self.tok_den))
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "command_blocked")


# =============================================================================
# 4. Graceful self-restart
# =============================================================================


class TestGracefulSelfRestart(_BgtasksHermeticMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # No live sessions unless a test says otherwise.
        patcher = mock.patch.object(_server, "_list_sessions", lambda *a, **k: [])
        patcher.start()
        self.addCleanup(patcher.stop)
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-seat"})
        self.tok_den = _server._issue_thread_token(
            "harness:den-seat", project_id="", tier="den_lead", alpha_handle="sara"
        )
        self.tok_alpha = _server._issue_thread_token("harness:alpha-r", project_id="", tier="alpha")
        self.tok_beta = _server._issue_thread_token("harness:beta-r", project_id="", tier="beta")
        self.tok_pup = _server._issue_thread_token("harness:pup-r", project_id="", tier="pup")

    def test_demo_mode_forbids_restart(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            st, body, _ = self._req(
                "POST", "/api/server/restart", {"force": False, "drain_timeout_s": 15}
            )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "demo_mode")
        self.assertEqual(self.restart_schedule_calls, [])

    def test_unauthenticated_and_non_den_lead_agents_forbidden(self):
        st, body, _ = self._req(
            "POST", "/api/server/restart", {},
            headers={"X-WolfeDen-Thread-Id": "harness:pup-anon"},
        )
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), "auth_token_required")
        for tok in (self.tok_alpha, self.tok_beta, self.tok_pup):
            st, body, _ = self._req("POST", "/api/server/restart", {}, headers=self._auth(tok))
            self.assertEqual(st, 403, body)
            self.assertEqual(body.get("code"), "restart_forbidden")
        self.assertEqual(self.restart_schedule_calls, [])

    def test_invalid_payload_rejected(self):
        for payload in (
            {"force": "yes"},
            {"force": 1},
            {"drain_timeout_s": "15"},
            {"drain_timeout_s": True},
            {"drain_timeout_s": 0},
            {"drain_timeout_s": -1},
            {"drain_timeout_s": 121},
        ):
            st, body, _ = self._req("POST", "/api/server/restart", payload)
            self.assertEqual(st, 400, (payload, body))
            self.assertTrue(body.get("error"))
        self.assertEqual(self.restart_schedule_calls, [])

    def test_active_oneshot_blocks_and_force_overrides(self):
        st, body, _ = self._req("POST", "/api/tasks/start", {
            "command": [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
            "cwd": str(self.repo_a), "kind": "oneshot", "timeout_s": 120,
        })
        self.assertEqual(st, 202, body)
        tid = body["task"]["id"]
        st, body, _ = self._req(
            "POST", "/api/server/restart", {"force": False, "drain_timeout_s": 15}
        )
        self.assertEqual(st, 409, body)
        self.assertEqual(body.get("code"), "active_runs_in_progress")
        self.assertIn(tid, body.get("active_run_ids") or [])
        self.assertIn("force=true", body.get("hint") or "")
        self.assertEqual(self.restart_schedule_calls, [])
        # force=true proceeds and reports what was in flight.
        st, body, _ = self._req("POST", "/api/server/restart", {"force": True})
        self.assertEqual(st, 202, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["restarting"])
        self.assertEqual(body["pid"], os.getpid())
        self.assertEqual(body["active_runs_at_restart"], [tid])
        self.assertEqual(len(self.restart_schedule_calls), 1)
        sched = self.restart_schedule_calls[0]
        self.assertTrue(sched["force"])
        self.assertEqual(sched["drain_timeout_s"], 15.0)
        self.assertEqual(sched["active_run_ids"], [tid])
        self.assertEqual(len(self.restart_execute_calls), 1)
        self.assertTrue(self.restart_execute_calls[0]["force"])
        self.assertEqual(self.restart_execute_calls[0]["active_run_ids"], [tid])

    def test_running_session_blocks_restart(self):
        with mock.patch.object(_server, "_list_sessions", lambda *a, **k: [
            {"id": "harness:busy-1", "status": "running"},
            {"id": "harness:idle-1", "status": "done"},
        ]):
            st, body, _ = self._req("POST", "/api/server/restart", {"force": False})
        self.assertEqual(st, 409, body)
        self.assertEqual(body.get("code"), "active_runs_in_progress")
        self.assertEqual(body.get("active_run_ids"), ["harness:busy-1"])
        self.assertEqual(self.restart_schedule_calls, [])

    def test_human_restart_202_publishes_and_never_runs_for_real(self):
        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            # No body at all: the route must tolerate a missing one.
            st, body, _ = self._req("POST", "/api/server/restart")
        self.assertEqual(st, 202, body)
        self.assertEqual(
            body,
            {"ok": True, "restarting": True, "pid": os.getpid(), "active_runs_at_restart": []},
        )
        pub.assert_called_once()
        args = pub.call_args[0]
        self.assertEqual(args[0], "server_restarting")
        payload = args[1]
        self.assertEqual(payload["pid"], os.getpid())
        self.assertEqual(payload["force"], False)
        self.assertEqual(payload["drain_timeout_s"], 15.0)
        self.assertEqual(payload["active_runs_at_restart"], [])
        self.assertEqual(len(self.restart_schedule_calls), 1)
        self.assertEqual(self.restart_schedule_calls[0]["drain_timeout_s"], 15.0)
        self.assertEqual(self.restart_execute_calls[0]["force"], False)
        self.assertTrue(_server._RESTART_IN_PROGRESS)

    def test_den_lead_restart_allowed(self):
        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish"):
            st, body, _ = self._req(
                "POST", "/api/server/restart", {"force": False, "drain_timeout_s": 5},
                headers=self._auth(self.tok_den),
            )
        self.assertEqual(st, 202, body)
        self.assertTrue(body["restarting"])
        self.assertEqual(len(self.restart_schedule_calls), 1)
        self.assertEqual(self.restart_schedule_calls[0]["drain_timeout_s"], 5.0)

    def test_second_restart_conflicts_while_pending(self):
        acquired = _server._RESTART_LOCK.acquire(blocking=False)
        self.assertTrue(acquired)
        _server._RESTART_IN_PROGRESS = True
        try:
            st, body, _ = self._req("POST", "/api/server/restart", {"force": False})
            self.assertEqual(st, 409, body)
            self.assertEqual(body.get("code"), "restart_in_progress")
        finally:
            _server._RESTART_LOCK.release()
        self.assertEqual(self.restart_schedule_calls, [])

    def test_bind_retries_eaddrinuse_then_binds(self):
        sentinel = object()
        calls = []

        def fake_factory(addr, handler):
            calls.append(addr)
            if len(calls) < 3:
                raise OSError(errno.EADDRINUSE, "Address already in use")
            return sentinel

        with mock.patch.object(_server, "WolfeDenServer", side_effect=fake_factory):
            srv = _server._bind_wolfeden_server("127.0.0.1", 0, max_attempts=5, retry_delay_s=0.01)
        self.assertIs(srv, sentinel)
        self.assertEqual(len(calls), 3, "must retry exactly until the third attempt succeeds")

    def test_bind_retries_windows_address_message(self):
        exc = OSError(None, "only one usage of each socket address")
        sentinel = object()
        m = mock.MagicMock(side_effect=[exc, sentinel])
        with mock.patch.object(_server, "WolfeDenServer", m):
            srv = _server._bind_wolfeden_server("127.0.0.1", 0, max_attempts=3, retry_delay_s=0.01)
        self.assertIs(srv, sentinel)
        self.assertEqual(m.call_count, 2)

    def test_bind_non_eaddrinuse_reraises_immediately(self):
        boom = OSError(errno.EACCES, "permission denied")
        m = mock.MagicMock(side_effect=boom)
        with mock.patch.object(_server, "WolfeDenServer", m):
            with self.assertRaises(OSError):
                _server._bind_wolfeden_server("127.0.0.1", 0, max_attempts=5, retry_delay_s=0.01)
        self.assertEqual(m.call_count, 1, "non-EADDRINUSE bind errors must not be retried")

    def test_bind_gives_up_after_max_attempts(self):
        m = mock.MagicMock(side_effect=OSError(errno.EADDRINUSE, "Address already in use"))
        with mock.patch.object(_server, "WolfeDenServer", m):
            with self.assertRaises(OSError):
                _server._bind_wolfeden_server("127.0.0.1", 0, max_attempts=2, retry_delay_s=0.01)
        self.assertEqual(m.call_count, 2)

    def test_schedule_server_restart_uses_non_daemon_timer(self):
        """The timer thread must outlive main(), so it can never be a daemon."""
        timer = None
        # Unpatch only the scheduler so the real one runs; the executor stays
        # recorded, so the Timer can fire the recorder but never os._exit(0).
        sched_patcher = next(
            p for p in self._patchers
            if getattr(p, "attribute", None) == "_schedule_server_restart"
        )
        sched_patcher.stop()
        try:
            timer = _server._schedule_server_restart(delay_s=60.0, drain_timeout_s=5.0)
            self.assertIsInstance(timer, threading.Timer)
            self.assertFalse(
                timer.daemon,
                "the restart timer must be non-daemon: interpreter teardown would "
                "otherwise kill _execute_server_restart before it spawns the replacement",
            )
            self.assertTrue(_server._RESTART_IN_PROGRESS)
            self.assertFalse(
                _server._RESTART_COMPLETE_EVENT.is_set(),
                "a restart now pending must leave the completion event clear",
            )
        finally:
            # Cancel before re-patching: the long-delay Timer is cancelled, so
            # the recorder it fired at would never have run anyway.
            if timer is not None:
                timer.cancel()
            sched_patcher.start()
            _server._RESTART_IN_PROGRESS = False
            _server._RESTART_COMPLETE_EVENT.clear()
            try:
                # The success path deliberately never releases this lock.
                _server._RESTART_LOCK.release()
            except RuntimeError:
                pass

    def test_spawn_restart_replacement_windows_flags_and_breakaway_fallback(self):
        """Windows spawn flags, the one-shot breakaway fallback, and no blind retries."""
        detached_process = 0x00000008
        expected_base = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | _server.CREATE_NO_WINDOW
            | _server.CREATE_BREAKAWAY_FROM_JOB
        )
        sentinel = object()
        with mock.patch.object(_server.os, "name", "nt"), \
                mock.patch.object(_server.subprocess, "Popen",
                                  return_value=sentinel) as popen:
            proc = _server._spawn_restart_replacement(
                ["python", "server.py"], cwd="C:/tmp", stdout=None, stderr=None
            )
        self.assertIs(proc, sentinel)
        self.assertEqual(popen.call_count, 1)
        _args, kwargs = popen.call_args
        self.assertEqual(kwargs["creationflags"], expected_base)
        self.assertEqual(
            kwargs["creationflags"] & detached_process, 0,
            "DETACHED_PROCESS must never be combined with CREATE_NO_WINDOW",
        )
        self.assertTrue(kwargs["close_fds"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)

        # An outer Job Object that forbids breakaway gives a permission error:
        # retry exactly once without the flag.
        denied = PermissionError(13, "Access is denied", None, 5)
        with mock.patch.object(_server.os, "name", "nt"), \
                mock.patch.object(_server.subprocess, "Popen",
                                  side_effect=[denied, sentinel]) as popen:
            proc = _server._spawn_restart_replacement(
                ["python", "server.py"], cwd="C:/tmp", stdout=None, stderr=None
            )
        self.assertIs(proc, sentinel)
        self.assertEqual(popen.call_count, 2)
        first_flags = popen.call_args_list[0][1]["creationflags"]
        second_flags = popen.call_args_list[1][1]["creationflags"]
        self.assertEqual(first_flags, expected_base)
        self.assertEqual(
            second_flags, subprocess.CREATE_NEW_PROCESS_GROUP | _server.CREATE_NO_WINDOW
        )
        self.assertEqual(second_flags & _server.CREATE_BREAKAWAY_FROM_JOB, 0)
        self.assertTrue(popen.call_args_list[1][1]["close_fds"])

        # Any other OSError is a real failure: surface it, never retry.
        boom = FileNotFoundError(2, "The system cannot find the file specified")
        with mock.patch.object(_server.os, "name", "nt"), \
                mock.patch.object(_server.subprocess, "Popen", side_effect=boom) as popen:
            with self.assertRaises(FileNotFoundError):
                _server._spawn_restart_replacement(
                    ["python", "server.py"], cwd="C:/tmp", stdout=None, stderr=None
                )
        self.assertEqual(popen.call_count, 1, "non-permission spawn errors must not be retried")

    def test_execute_server_restart_logs_and_releases_guards_on_failure(self):
        """A failed/dead replacement releases the guards; a healthy one exits."""
        class _Proc:
            def __init__(self, rc, pid=42424):
                self._rc = rc
                self.pid = pid

            def poll(self):
                return self._rc

        fake_home = self.tmp / "fakehome"
        exec_patcher = next(
            p for p in self._patchers
            if getattr(p, "attribute", None) == "_execute_server_restart"
        )
        exec_patcher.stop()
        try:
            def _trigger_failure(spawn_effect):
                exits = []
                _server._RESTART_IN_PROGRESS = True
                _server._RESTART_COMPLETE_EVENT.clear()
                _server._RESTART_LOCK.acquire(blocking=False)
                try:
                    with mock.patch.object(_server, "_ACTIVE_SERVER", None), \
                            mock.patch.object(_server, "_RESTART_SPAWN_VERIFY_S", 0.0), \
                            mock.patch.object(_server.pathlib.Path, "home",
                                              return_value=fake_home), \
                            mock.patch.object(_server, "_spawn_restart_replacement",
                                              side_effect=spawn_effect), \
                            mock.patch.object(_server.os, "_exit",
                                              side_effect=lambda code: exits.append(code)):
                        _server._execute_server_restart()
                    self.assertEqual(exits, [])
                    self.assertFalse(_server._RESTART_IN_PROGRESS)
                    self.assertTrue(
                        _server._RESTART_COMPLETE_EVENT.is_set(),
                        "a restart that gave up must wake main() instead of leaving it waiting",
                    )
                    self.assertTrue(
                        _server._RESTART_LOCK.acquire(blocking=False),
                        "the restart lock must be released so the request can be retried",
                    )
                    _server._RESTART_LOCK.release()
                finally:
                    _server._RESTART_IN_PROGRESS = False
                    _server._RESTART_COMPLETE_EVENT.clear()
                    try:
                        _server._RESTART_LOCK.release()
                    except RuntimeError:
                        pass

            # (1) The spawn itself fails.
            _trigger_failure(OSError(13, "Access is denied"))

            # (2) The spawn succeeds but the child is already dead.
            _trigger_failure(lambda *a, **k: _Proc(1))

            # (3) A healthy child: the old process exits and both logs were opened.
            exits = []
            _server._RESTART_IN_PROGRESS = True
            _server._RESTART_COMPLETE_EVENT.clear()
            _server._RESTART_LOCK.acquire(blocking=False)
            try:
                with mock.patch.object(_server, "_ACTIVE_SERVER", None), \
                        mock.patch.object(_server, "_RESTART_SPAWN_VERIFY_S", 0.0), \
                        mock.patch.object(_server.pathlib.Path, "home", return_value=fake_home), \
                        mock.patch.object(_server, "_spawn_restart_replacement",
                                          return_value=_Proc(None)), \
                        mock.patch.object(_server.os, "_exit",
                                          side_effect=lambda code: exits.append(code)):
                    _server._execute_server_restart()
            finally:
                _server._RESTART_IN_PROGRESS = False
                _server._RESTART_COMPLETE_EVENT.clear()
                try:
                    _server._RESTART_LOCK.release()
                except RuntimeError:
                    pass
            self.assertEqual(exits, [0], "a healthy replacement must make the old process exit(0)")
            log_dir = fake_home / ".claude"
            self.assertTrue(
                (log_dir / "wolfeden-server.log").is_file(),
                "replacement stdout must log to .claude/wolfeden-server.log",
            )
            self.assertTrue(
                (log_dir / "wolfeden-server.err.log").is_file(),
                "replacement stderr must log to .claude/wolfeden-server.err.log (dot spelling, "
                "matching launch-wolfeden.ps1 and howl)",
            )
        finally:
            exec_patcher.start()

    def test_health_identity_headers(self):
        st, body, headers = self._req("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertEqual(body, {"ok": True})
        self.assertEqual(headers.get("x-wolfeden-pid"), str(os.getpid()))
        self.assertEqual(headers.get("x-wolfeden-started-at"), _server._SERVER_STARTED_AT)
        self.assertTrue(headers.get("x-wolfeden-started-at"))


# =============================================================================
# 4b. The real thing: an actual replacement process on an ephemeral port
# =============================================================================


class TestRealSubprocessSelfRestart(unittest.TestCase):
    """Drive a real self-restart end to end, in spawned child processes only.

    Nothing here touches the live WolfeDen on :4100 or the live ``~/.claude/``:
    each server child runs on an ephemeral 127.0.0.1 port with ``USERPROFILE``
    and ``HOME`` pointed at a temp dir, and every pid it spawns is killed in
    ``finally``.
    """

    _WRAPPER_TEMPLATE = """\
import pathlib, sys
sys.path.insert(0, %(wolfeden_dir)r)
import server
server._collect_active_restart_runs = lambda: []
sys.exit(server.main(["--host", "127.0.0.1", "--port", %(port_str)r]))
"""

    @staticmethod
    def _free_port():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])
        finally:
            sock.close()

    @staticmethod
    def _kill(pid):
        """Best-effort force-kill of a pid this test spawned (never raises)."""
        if not pid:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True, timeout=30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                os.kill(int(pid), signal.SIGKILL)
        except Exception:
            pass

    @staticmethod
    def _health(port, timeout=2.0):
        """``(pid, started_at)`` from /api/health, or ``None`` when unreachable."""
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            data = resp.read()
            if resp.status != 200:
                return None
            headers = {str(k).lower(): v for k, v in resp.getheaders()}
            try:
                parsed = json.loads(data.decode("utf-8", errors="replace"))
            except ValueError:
                parsed = {}
            if not isinstance(parsed, dict) or not parsed.get("ok"):
                return None
            pid = headers.get("x-wolfeden-pid")
            return (int(pid) if pid else None, headers.get("x-wolfeden-started-at"))
        except (OSError, http.client.HTTPException):
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _wait_for_health(self, port, *, not_pid=None, timeout=15.0):
        """Poll /api/health until it answers (from a pid other than ``not_pid``)."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self._health(port)
            if last is not None and (not_pid is None or last[0] != not_pid):
                return last
            time.sleep(0.1)
        raise AssertionError(
            "no healthy server on :%d within %ss (not_pid=%r, last=%r)"
            % (port, timeout, not_pid, last)
        )

    def _make_fake_home(self):
        """Temp ``USERPROFILE`` with a ngrok-free config, so no tunnel starts."""
        fake_home = pathlib.Path(tempfile.mkdtemp(prefix="wolfeden-restart-home-"))
        (fake_home / ".claude").mkdir(parents=True, exist_ok=True)
        (fake_home / ".wolfepack").mkdir(parents=True, exist_ok=True)
        (fake_home / ".claude" / "wolfeden.json").write_text(
            json.dumps({"ngrok_enabled": False}) + "\n", encoding="utf-8", newline="\n"
        )
        return fake_home

    def _spawn_server(self, port, fake_home, wrapper_script, stdout_extra=None):
        """Start a WolfeDen child on ``port`` with its home in ``fake_home``."""
        log_dir = fake_home / ".claude"
        env = dict(os.environ)
        env["USERPROFILE"] = str(fake_home)
        env["HOME"] = str(fake_home)
        env["WOLFEDEN_DISABLE_NGROK"] = "1"
        env.pop("WOLFEDEN_ALLOW_NGROK_IN_TEST", None)
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(WOLFEDEN_DIR), env.get("PYTHONPATH") or "") if p
        )
        env["PYTHONUNBUFFERED"] = "1"
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with open(str(log_dir / "wolfeden-server.log"), "ab") as out_f, \
                open(str(log_dir / "wolfeden-server.err.log"), "ab") as err_f:
            if stdout_extra is not None:
                out_f.write(stdout_extra)
                out_f.flush()
            proc = subprocess.Popen(
                [sys.executable, "-u", str(wrapper_script)],
                cwd=str(ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                creationflags=creationflags,
            )
        return proc

    def test_real_subprocess_self_restart_spawns_and_binds_replacement(self):
        """Parent exits 0, the replacement takes the same port, and it stays up."""
        port = self._free_port()
        fake_home = self._make_fake_home()
        pids = []
        tmpdirs = [fake_home]
        wrapper_dir = pathlib.Path(tempfile.mkdtemp(prefix="wolfeden-restart-wrapper-"))
        tmpdirs.append(wrapper_dir)
        wrapper = wrapper_dir / "restart_harness_server.py"
        wrapper.write_text(
            self._WRAPPER_TEMPLATE % {"wolfeden_dir": str(WOLFEDEN_DIR), "port_str": str(port)},
            encoding="utf-8", newline="\n",
        )
        try:
            proc = self._spawn_server(port, fake_home, wrapper)
            pids.append(proc.pid)
            pid1, _started1 = self._wait_for_health(port)
            pids.append(pid1)
            self.assertNotEqual(pid1, os.getpid())

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                conn.request(
                    "POST", "/api/server/restart",
                    body=json.dumps({"force": True, "drain_timeout_s": 5}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                status, raw = resp.status, resp.read()
            finally:
                conn.close()
            body = json.loads(raw.decode("utf-8", errors="replace"))
            self.assertEqual(status, 202, body)
            self.assertEqual(body.get("pid"), pid1)

            # The old process drains, hands off, and exits cleanly.
            self.assertEqual(proc.wait(timeout=10), 0, "the old server must exit 0 after handing off")

            # ...and the replacement binds the very same port as a new pid.
            pid2, _started2 = self._wait_for_health(port, not_pid=pid1, timeout=15.0)
            pids.append(pid2)
            self.assertNotEqual(pid2, pid1, "the replacement must be a new process")
            self.assertNotEqual(pid2, os.getpid())

            # Still up half a second later: it did not die right after binding.
            time.sleep(0.5)
            again = self._health(port)
            self.assertIsNotNone(again, "the replacement stopped responding after 0.5s")
            self.assertEqual(again[0], pid2)

            err_text = (fake_home / ".claude" / "wolfeden-server.err.log").read_text(
                encoding="utf-8", errors="replace"
            )
            self.assertIn("WolfeDen self-restart: old pid=", err_text)
            self.assertIn("WolfeDen self-restart: spawned replacement pid=", err_text)
            out_text = (fake_home / ".claude" / "wolfeden-server.log").read_text(
                encoding="utf-8", errors="replace"
            )
            self.assertIn("WolfeDen listening on", out_text)
        finally:
            for pid in pids:
                self._kill(pid)
            for tmpdir in tmpdirs:
                shutil.rmtree(str(tmpdir), ignore_errors=True)

    @unittest.skipUnless(os.name == "nt", "Windows-only")
    def test_windows_job_object_breakaway_survival(self):
        """The replacement escapes a KILL_ON_JOB_CLOSE job object holding the old server."""
        job_object_limit_kill_on_job_close = 0x2000
        job_object_limit_breakaway_ok = 0x0800
        probe_flags = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | _server.CREATE_NO_WINDOW
            | _server.CREATE_BREAKAWAY_FROM_JOB
        )
        try:
            probe = subprocess.Popen(
                [sys.executable, "-c", "pass"], creationflags=probe_flags,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 5:
                self.skipTest("outer Windows Job Object forbids breakaway")
            raise
        probe.wait(timeout=30)

        import ctypes

        class _JobObjectBasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JobObjectExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JobObjectBasicLimitInformation),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job_object_extended_limit_information = 9
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

        process_set_quotas = 0x0100
        process_terminate = 0x0001
        job = kernel32.CreateJobObjectW(None, None)
        handle = None
        port = self._free_port()
        fake_home = self._make_fake_home()
        pids = []
        tmpdirs = [fake_home]
        wrapper_dir = pathlib.Path(tempfile.mkdtemp(prefix="wolfeden-restart-wrapper-"))
        tmpdirs.append(wrapper_dir)
        wrapper = wrapper_dir / "restart_harness_server.py"
        wrapper.write_text(
            self._WRAPPER_TEMPLATE % {"wolfeden_dir": str(WOLFEDEN_DIR), "port_str": str(port)},
            encoding="utf-8", newline="\n",
        )
        try:
            if not job:
                self.skipTest("CreateJobObjectW failed (err=%s)" % ctypes.get_last_error())
            info = _JobObjectExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = (
                job_object_limit_kill_on_job_close | job_object_limit_breakaway_ok
            )
            if not kernel32.SetInformationJobObject(
                job, job_object_extended_limit_information,
                ctypes.byref(info), ctypes.sizeof(info),
            ):
                self.skipTest("could not set job limits (err=%s)" % ctypes.get_last_error())

            proc = self._spawn_server(port, fake_home, wrapper)
            pids.append(proc.pid)
            handle = kernel32.OpenProcess(
                process_set_quotas | process_terminate, False, int(proc.pid)
            )
            if handle and kernel32.AssignProcessToJobObject(job, handle):
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass
                handle = None
            else:
                if handle:
                    try:
                        kernel32.CloseHandle(handle)
                    except Exception:
                        pass
                    handle = None
                self.skipTest(
                    "could not assign the server to the job object (err=%s)"
                    % ctypes.get_last_error()
                )

            pid1, _started1 = self._wait_for_health(port)
            pids.append(pid1)

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                conn.request(
                    "POST", "/api/server/restart",
                    body=json.dumps({"force": True, "drain_timeout_s": 5}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                status = resp.status
                resp.read()
            finally:
                conn.close()
            self.assertEqual(status, 202)

            # Wait for the old process to be gone, then kill the job object.
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.1)
            self.assertIsNotNone(proc.poll(), "the old server never exited")
            kernel32.CloseHandle(job)
            job = None

            # The replacement asked for breakaway, so closing the job (which
            # kills every process still inside it) must not take it down.
            pid2, _started2 = self._wait_for_health(port, not_pid=pid1, timeout=15.0)
            pids.append(pid2)
            self.assertNotEqual(pid2, pid1)
            time.sleep(0.5)
            again = self._health(port)
            self.assertIsNotNone(
                again, "the replacement died with the job object -- breakaway failed"
            )
            self.assertEqual(again[0], pid2)
        finally:
            if handle:
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass
            if job:
                try:
                    kernel32.CloseHandle(job)
                except Exception:
                    pass
            for pid in pids:
                self._kill(pid)
            for tmpdir in tmpdirs:
                shutil.rmtree(str(tmpdir), ignore_errors=True)


# =============================================================================
# 5. Terminal/restart UI and skill docs
# =============================================================================


class TestTerminalAndRestartUIAndDocs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_raw = INDEX_HTML.read_bytes()
        cls.html_text = cls.html_raw.decode("utf-8")
        cls.js = "\n".join(re.findall(r"<script>(.*?)</script>", cls.html_text, re.S))
        cls.skill_raw = SKILL_MD.read_bytes()
        cls.skill_text = cls.skill_raw.decode("utf-8")

    def test_index_html_utf8_no_bom_lf(self):
        self.assertFalse(self.html_raw.startswith(b"\xef\xbb\xbf"), "index.html must not carry a BOM")
        self.assertNotIn(b"\r\n", self.html_raw, "index.html must stay LF-only")

    def test_index_html_passes_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        self.assertTrue(self.js.strip(), "no inline <script> extracted from index.html")
        with tempfile.TemporaryDirectory(prefix="node-check-") as tmp:
            js_path = pathlib.Path(tmp) / "inline.js"
            js_path.write_text(self.js, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, timeout=120)
        self.assertEqual(
            proc.returncode, 0,
            proc.stderr.decode("utf-8", errors="replace")[:2000],
        )

    def test_terminal_panel_and_restart_ui_markers(self):
        for marker in (
            "Live Tasks & Shell",
            "Thread Tool Log",
            "/api/tasks?type=bg",
            "/api/tasks/start",
            '"/stream"',
            '"/stop"',
            "hdrRestartBtn",
            "restartModal",
            "X-WolfeDen-Pid",
        ):
            self.assertIn(marker, self.html_text, marker)

    def test_sse_listeners_and_restart_functions(self):
        self.assertIsNotNone(
            re.search(r'addEventListener\("tasks"', self.js), '"tasks" SSE listener missing'
        )
        self.assertIsNotNone(
            re.search(r'addEventListener\("server_restarting"', self.js),
            '"server_restarting" SSE listener missing',
        )
        body = _function_body(self.js, "requestServerRestart")
        self.assertIsNotNone(body, "requestServerRestart function not found")
        self.assertIn("/api/server/restart", body)
        self.assertIn("drain_timeout_s", body)
        body2 = _function_body(self.js, "beginRestartReconnectFlow")
        self.assertIsNotNone(body2, "beginRestartReconnectFlow function not found")
        self.assertIn("X-WolfeDen-Pid", body2)

    def test_skill_md_utf8_no_bom_lf_frontmatter(self):
        self.assertFalse(self.skill_raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not carry a BOM")
        self.assertNotIn(b"\r\n", self.skill_raw, "SKILL.md must stay LF-only")
        self.assertTrue(self.skill_text.startswith("---\n"), "frontmatter must open the file")
        self.assertIn("name: wolfeden-sessions", self.skill_text[:400])

    def test_skill_md_documents_bg_tasks_and_restart(self):
        i6 = self.skill_text.find("## 6.")
        i7 = self.skill_text.find("## 7.")
        irules = self.skill_text.find("## Rules of thumb")
        self.assertGreater(i6, -1, "section 6 missing")
        self.assertGreater(i7, i6, "section 7 must follow section 6")
        self.assertGreater(irules, i7, "sections must sit before Rules of thumb")
        for marker in (
            "/api/tasks/start",
            "/api/tasks",
            "/api/tasks/<id>/stop",
            "/api/server/restart",
            "[Background Task Completed]",
            "[Background Task Match]",
            "min_interval_s",
            "show_in_terminal",
            "restart_forbidden",
            "active_runs_in_progress",
            "restart_in_progress",
            "server_restarting",
            "command_blocked",
            "cross_project_denied",
        ):
            self.assertIn(marker, self.skill_text, marker)


if __name__ == "__main__":
    unittest.main(verbosity=2)