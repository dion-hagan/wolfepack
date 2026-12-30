"""Hermetic regression tests for wp-4y0.60 (from brg_3bf0cf5185).

Covers both post-Pulse bugs:
1. ``builtin-den-sla`` stranded-Alpha detection (``packages/wolfeden/den_sla_watchdog.py``):
   - Excludes rotated (``rotated_to``), superseded (``rotated_from`` chain and
     ``harness_rotation`` ``direction=retired`` events), archived (both flag
     and ``wolfeden.json`` ``archived_ids``), and non-canonical Den Lead threads
     (``tid != active_den_lead_leaf_tid``).
   - Skips clean ``done`` / ``completed`` / ``idle`` threads.
   - Still flags a genuinely stranded active canonical Den Lead leaf and a
     genuinely stranded Project Lead Alpha.
2. Stale/missing ``agy`` conversation ID resume guard
   (``packages/wolfeden/agy_lifecycle.py`` + ``server._spawn_agy_run_thread``):
   - Detects ``No conversation found with session ID`` across stderr, stdout,
     and JSON ``result`` errors without matching unrelated tool errors.
   - Clears stale ``agy_conversation_id`` / ``session_id`` on run meta and
     retries ONCE as a fresh AGY conversation (preserving prompt/context).
   - Does NOT loop if the retry also fails, leaving the stale ID cleared.

All tests run hermetically under ``tests._isolation.install_test_sandbox()``.
"""

from __future__ import annotations

import datetime
import http.server
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import agy_lifecycle as _agy_lc  # noqa: E402
import agy_reaper as _agy_reaper  # noqa: E402
import den_sla_watchdog as _dsl  # noqa: E402
import server as _server  # noqa: E402


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _write_json(path: pathlib.Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _write_jsonl(path: pathlib.Path, records: list[dict], *, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in records)
    path.write_text(text, encoding="utf-8", newline="\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _assistant_event(text: str, ts: float) -> dict:
    return {
        "type": "assistant",
        "timestamp": _iso(ts),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


class _MockServer:
    def __init__(self, handler_fn):
        self.seen_paths: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self_req):  # noqa: N802
                self.seen_paths.append(self_req.path)
                status, body = handler_fn(self_req.path, self_req.headers)
                payload = json.dumps(body).encode("utf-8")
                self_req.send_response(status)
                self_req.send_header("Content-Type", "application/json")
                self_req.send_header("Content-Length", str(len(payload)))
                self_req.end_headers()
                self_req.wfile.write(payload)

            def log_message(self_req, format, *args):  # noqa: A002
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockServer":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


class TestDenSlaStrandedAlphaExclusions(unittest.TestCase):
    WAIT_TEXT = (
        "Delegated the audit. I'm waiting on the review agent to finish "
        "before I report back."
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wolfepack-den-sla-guard-")
        self.addCleanup(self._tmp.cleanup)
        self.home = pathlib.Path(self._tmp.name)
        self.runs_dir = self.home / "_runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.home / "_cwd"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.projects_dir = self.home / ".wolfepack" / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.now = time.time()

    def env(self, **overrides) -> dict:
        base = {
            "DEN_SLA_API_BASE": "",
            "DEN_SLA_API_TOKEN": "",
            "WOLFEDEN_API_BASE": "",
            "WOLFE_PACK_RUNS_DIR": str(self.runs_dir),
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEPACK_DEN_LEAD_PATH": str(self.home / ".wolfepack" / "den-lead.json"),
            "CLAUDE_HOME": "",
        }
        base.update({k: str(v) for k, v in overrides.items()})
        return base

    def probe(self, *, env: dict | None = None):
        return _dsl.run_probe(
            home=self.home,
            env=env if env is not None else self.env(),
            cwd=self.cwd,
            now=self.now,
        )

    def seed_run(
        self,
        run_id: str,
        *,
        role: str = "alpha",
        label: str | None = None,
        status: str = "done",
        age_s: float = 3600.0,
        events: list[dict] | None = None,
        rotated_to: str = "",
        rotated_from: str = "",
        archived: bool = False,
        extra: dict | None = None,
    ) -> dict:
        meta = {
            "run_id": run_id,
            "label": label if label is not None else f"{role} {run_id}",
            "role": role,
            "model": "helium",
            "cwd": str(self.cwd),
            "status": status,
            "started_at": _iso(self.now - age_s),
            # wp-4y0.69: idle age is measured from the MOST RECENT activity, so
            # ``updated_at`` must reflect the full idle age for a genuinely
            # stranded thread to be flagged.
            "updated_at": _iso(self.now - age_s),
            "session_id": f"conv-{run_id}",
        }
        if rotated_to:
            meta["rotated_to"] = rotated_to
        if rotated_from:
            meta["rotated_from"] = rotated_from
        if archived:
            meta["archived"] = True
        if extra:
            meta.update(extra)
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        if events is not None:
            # Pin the events-file mtime to the simulated idle age so the
            # freshest-activity refinement does not read a just-written file.
            _write_jsonl(self.runs_dir / f"{run_id}.events.jsonl", events, mtime=self.now - age_s)
        return meta

    def set_den_lead(self, thread_id: str) -> None:
        _write_json(
            self.home / ".wolfepack" / "den-lead.json",
            {"version": 1, "alpha_handle": "wolfe", "thread_id": thread_id},
        )

    def set_archived_ids(self, archived_ids: list[str]) -> None:
        _write_json(self.home / ".claude" / "wolfeden.json", {"archived_ids": archived_ids})

    def test_rotated_den_lead_threads_excluded(self) -> None:
        ev = [_assistant_event(self.WAIT_TEXT, self.now - 300)]
        self.seed_run(
            "20261227-070038-d31758",
            role="alpha",
            label="Wolfe — Den Lead",
            rotated_to="harness:20261227-090048-0cfd6b",
            events=ev,
        )
        self.seed_run(
            "20261227-090048-0cfd6b",
            role="alpha",
            label="Wolfe — Den Lead",
            rotated_from="harness:20261227-070038-d31758",
            rotated_to="harness:20261227-110000-active",
            events=ev,
        )
        self.seed_run(
            "20261227-110000-active",
            role="alpha",
            label="Wolfe — Den Lead",
            status="idle",
            rotated_from="harness:20261227-090048-0cfd6b",
            events=[_assistant_event("All clear.", self.now - 60)],
        )
        self.set_den_lead("harness:20261227-070038-d31758")

        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_superseded_excluded_even_if_rotated_to_missing(self) -> None:
        ev = [_assistant_event(self.WAIT_TEXT, self.now - 300)]
        # Old shift lacks rotated_to on its own meta; only successor carries rotated_from.
        self.seed_run("20261227-070038-d31758", role="alpha", events=ev)
        self.seed_run(
            "20261227-090048-0cfd6b",
            role="alpha",
            status="idle",
            rotated_from="harness:20261227-070038-d31758",
            events=[_assistant_event("Standing down.", self.now - 60)],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_archived_ids_in_wolfeden_config_excluded(self) -> None:
        ev = [_assistant_event(self.WAIT_TEXT, self.now - 300)]
        # Disk meta does NOT set archived=True; wolfeden.json archived_ids does.
        self.seed_run("20261227-070038-d31758", role="alpha", events=ev)
        self.set_archived_ids(["harness:20261227-070038-d31758"])

        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_non_canonical_den_lead_excluded_via_api_and_leaf(self) -> None:
        ev = [_assistant_event(self.WAIT_TEXT, self.now - 300)]
        self.seed_run("070038-d31758", role="alpha", label="Wolfe — Den Lead", events=ev)
        self.seed_run("090048-0cfd6b", role="den_lead", label="Shift 2", events=ev)
        self.seed_run(
            "110000-active",
            role="alpha",
            label="Wolfe — Den Lead",
            status="idle",
            events=[_assistant_event("All done.", self.now - 60)],
        )
        sessions = [
            {
                "id": "harness:070038-d31758",
                "run_id": "070038-d31758",
                "role": "alpha",
                "label": "Wolfe — Den Lead",
                "status": "done",
                "started_at": _iso(self.now - 3600),
            },
            {
                "id": "harness:090048-0cfd6b",
                "run_id": "090048-0cfd6b",
                "role": "den_lead",
                "label": "Shift 2",
                "status": "done",
                "started_at": _iso(self.now - 3000),
            },
            {
                "id": "harness:110000-active",
                "run_id": "110000-active",
                "role": "alpha",
                "label": "Wolfe — Den Lead",
                "status": "idle",
                "started_at": _iso(self.now - 1200),
            },
        ]

        def handler(path, headers):
            route = urllib.parse.urlparse(path).path
            if route == "/api/sessions":
                return 200, {"sessions": sessions}
            if route == "/api/den-lead":
                return 200, {"ok": True, "den_lead": {"thread_id": "harness:110000-active"}}
            if route == "/api/beads":
                return 200, {"beads": []}
            return 404, {"error": "not found"}

        with _MockServer(handler) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
            self.assertEqual((rc, msg), (0, ""))
            self.assertIn("/api/sessions?include_archived=0", srv.seen_paths)
            self.assertIn("/api/den-lead", srv.seen_paths)

    def test_retired_rotation_event_in_events_jsonl_excluded(self) -> None:
        self.seed_run(
            "070038-d31758",
            role="alpha",
            events=[
                _assistant_event(self.WAIT_TEXT, self.now - 600),
                {
                    "type": "harness_rotation",
                    "direction": "retired",
                    "timestamp": _iso(self.now - 300),
                    "from_id": "harness:070038-d31758",
                    "to_id": "harness:090048-0cfd6b",
                },
            ],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_clean_done_completed_and_idle_excluded(self) -> None:
        self.seed_run(
            "clean-done",
            status="done",
            events=[_assistant_event("All checks passed; PR ready.", self.now - 300)],
        )
        self.seed_run(
            "clean-completed",
            status="completed",
            events=[_assistant_event(self.WAIT_TEXT, self.now - 300)],
        )
        self.seed_run(
            "clean-idle",
            status="idle",
            events=[_assistant_event(self.WAIT_TEXT, self.now - 300)],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_stranded_active_den_lead_leaf_still_triggers(self) -> None:
        ev = [_assistant_event(self.WAIT_TEXT, self.now - 300)]
        self.seed_run(
            "070038-d31758",
            role="alpha",
            label="Wolfe — Den Lead",
            rotated_to="harness:110000-active",
            events=ev,
        )
        self.seed_run(
            "110000-active",
            role="alpha",
            label="Wolfe — Den Lead",
            status="done",
            rotated_from="harness:070038-d31758",
            events=ev,
        )
        self.set_den_lead("harness:110000-active")

        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("stranded Lead Alphas (1)", msg)
        self.assertIn("harness:110000-active", msg)
        self.assertNotIn("070038-d31758", msg)

    def test_stranded_project_alpha_still_triggers_with_den_lead_set(self) -> None:
        ev = [_assistant_event(self.WAIT_TEXT, self.now - 300)]
        self.set_den_lead("harness:110000-active")
        self.seed_run(
            "proj-alpha-stranded",
            role="alpha",
            label="alpha proj_x",
            status="done",
            events=ev,
        )
        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("harness:proj-alpha-stranded", msg)


class _FakeProc:
    def __init__(self, pid: int, stdout_lines: list[str], stderr_text: str = "", rc: int = 0):
        self.pid = pid
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(line + "\n" for line in stdout_lines))
        self.stderr = io.StringIO(stderr_text)
        self._rc = rc
        self.returncode = rc

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        return self._rc

    def terminate(self):
        pass

    def kill(self):
        pass


class TestAgyResumeMissingConversationGuard(unittest.TestCase):
    STALE_CID = "11111111-1111-4111-8111-111111111111"
    NEW_CID = "22222222-2222-4222-8222-222222222222"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wolfepack-agy-resume-guard-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.tmp / "repo"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self._orig_runs_dir = _server.RUNS_DIR
        _server.RUNS_DIR = self.runs_dir
        _agy_reaper.reset_tracked_agy_procs()

        def _cleanup():
            _server.RUNS_DIR = self._orig_runs_dir
            _agy_reaper.reset_tracked_agy_procs()

        self.addCleanup(_cleanup)

    def _seed_meta(self, run_id: str) -> pathlib.Path:
        meta_path = self.runs_dir / f"{run_id}.meta.json"
        _write_json(
            meta_path,
            {
                "run_id": run_id,
                "status": "done",
                "model": "helium",
                "cwd": str(self.cwd),
                "session_id": self.STALE_CID,
                "agy_conversation_id": self.STALE_CID,
            },
        )
        return meta_path

    def _wait_terminal(self, run_id: str, meta_path: pathlib.Path, timeout_s: float = 5.0) -> dict:
        cid = f"harness:{run_id}"
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with _server._PARENT_WAKE_LOCK:
                active = cid in _server._ACTIVE_PROVIDER_RUNS
            if not active:
                return json.loads(meta_path.read_text(encoding="utf-8"))
            time.sleep(0.02)
        self.fail(f"agy run thread for {run_id} did not finish within {timeout_s}s")

    def _run_with_procs(
        self,
        run_id: str,
        procs: list[_FakeProc],
        *,
        fallback_prompt: str = "",
    ) -> tuple[dict, list[list[str]], list[str], list[dict]]:
        meta_path = self._seed_meta(run_id)
        events_path = self.runs_dir / f"{run_id}.events.jsonl"
        spawn_cmds: list[list[str]] = []
        fed_prompts: list[str] = []
        idx = {"n": 0}

        def fake_popen(cmd, **kw):
            spawn_cmds.append(list(cmd))
            p = procs[idx["n"]]
            idx["n"] += 1
            orig_close = p.stdin.close

            def capture_close():
                fed_prompts.append(p.stdin.getvalue())
                orig_close()

            p.stdin.close = capture_close
            return p

        with mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_server._providers, "is_pup_sandbox_role", return_value=False), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
             mock.patch.object(_server, "_thread_env", return_value={}), \
             mock.patch.object(_server, "_schedule_post_turn_auto_rotate"), \
             mock.patch.object(_server, "_maybe_notify_parent_on_child_done"), \
             mock.patch.object(_server, "_drain_parent_callback_queue"), \
             mock.patch.object(_server._agy_lifecycle, "retire_prior_run_tree", return_value={}), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=fake_popen):
            _server._spawn_agy_run_thread(
                run_id=run_id,
                model="helium",
                cwd=str(self.cwd),
                prompt_text="Resume check prompt",
                existing_conversation_id=self.STALE_CID,
                fallback_prompt_text=fallback_prompt or None,
            )
            final_meta = self._wait_terminal(run_id, meta_path)

        events = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return final_meta, spawn_cmds, fed_prompts, events

    def _success_stream(self, conv_id: str) -> list[str]:
        return [
            json.dumps({"event": "init", "conversation_id": conv_id, "init": {"model": "helium"}}),
            json.dumps(
                {
                    "event": "result",
                    "conversation_id": conv_id,
                    "result": {"status": "SUCCESS", "response": "Recovered OK", "usage": {}},
                }
            ),
        ]

    def test_helper_matches_missing_conversation_not_tool_errors(self) -> None:
        self.assertTrue(
            _agy_lc.is_missing_agy_conversation_error(
                f"No conversation found with session ID: {self.STALE_CID}"
            )
        )
        self.assertTrue(_agy_lc.is_missing_agy_conversation_error("conversation not found"))
        self.assertTrue(_agy_lc.is_missing_agy_conversation_error("Session does not exist"))
        self.assertFalse(_agy_lc.is_missing_agy_conversation_error("file 'foo.py' not found"))
        self.assertFalse(_agy_lc.is_missing_agy_conversation_error("command not found"))
        self.assertFalse(_agy_lc.is_missing_agy_conversation_error("session token not found"))
        self.assertFalse(_agy_lc.is_missing_agy_conversation_error("session key invalid"))
        self.assertFalse(_agy_lc.is_missing_agy_conversation_error(""))

        self.assertFalse(
            _agy_lc.should_retry_agy_resume_fresh(
                attempted_conv_id=self.STALE_CID,
                already_retried=True,
                error_text="No conversation found with session ID: x",
                rc=1,
            )
        )
        self.assertFalse(
            _agy_lc.should_retry_agy_resume_fresh(
                attempted_conv_id=None,
                already_retried=False,
                error_text="No conversation found with session ID: x",
                rc=1,
            )
        )
        self.assertFalse(
            _agy_lc.should_retry_agy_resume_fresh(
                attempted_conv_id=self.STALE_CID,
                already_retried=False,
                error_text="No conversation found with session ID: x",
                rc=0,
                got_result=True,
                result_is_error=False,
            )
        )

    def test_stderr_missing_conversation_clears_stale_id_and_retries_once(self) -> None:
        p1 = _FakeProc(
            101,
            stdout_lines=[],
            stderr_text=f"No conversation found with session ID: {self.STALE_CID}",
            rc=1,
        )
        p2 = _FakeProc(102, stdout_lines=self._success_stream(self.NEW_CID), rc=0)

        meta, cmds, prompts, _events = self._run_with_procs(
            "agy-retry-stderr", [p1, p2], fallback_prompt="Carryover context"
        )
        self.assertEqual(len(cmds), 2)
        self.assertIn("--conversation", cmds[0])
        self.assertIn(self.STALE_CID, cmds[0])
        self.assertNotIn("--conversation", cmds[1])
        self.assertEqual(prompts[1], "Carryover context")
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["agy_conversation_id"], self.NEW_CID)
        self.assertEqual(meta["session_id"], self.NEW_CID)

    def test_stdout_missing_conversation_retries_once(self) -> None:
        p1 = _FakeProc(
            201,
            stdout_lines=[f"No conversation found with session ID: {self.STALE_CID}"],
            stderr_text="",
            rc=1,
        )
        p2 = _FakeProc(202, stdout_lines=self._success_stream(self.NEW_CID), rc=0)

        meta, cmds, _prompts, _events = self._run_with_procs("agy-retry-stdout", [p1, p2])
        self.assertEqual(len(cmds), 2)
        self.assertNotIn("--conversation", cmds[1])
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["agy_conversation_id"], self.NEW_CID)

    def test_json_result_error_missing_conversation_retries_once(self) -> None:
        p1 = _FakeProc(
            301,
            stdout_lines=[
                json.dumps(
                    {
                        "event": "result",
                        "conversation_id": self.STALE_CID,
                        "result": {
                            "status": "ERROR",
                            "error": f"No conversation found with session ID: {self.STALE_CID}",
                        },
                    }
                )
            ],
            rc=0,
        )
        p2 = _FakeProc(302, stdout_lines=self._success_stream(self.NEW_CID), rc=0)

        meta, cmds, _prompts, _events = self._run_with_procs("agy-retry-result-err", [p1, p2])
        self.assertEqual(len(cmds), 2)
        self.assertNotIn("--conversation", cmds[1])
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["agy_conversation_id"], self.NEW_CID)

    def test_retry_failure_does_not_loop_and_clears_stale_id(self) -> None:
        err = f"No conversation found with session ID: {self.STALE_CID}"
        p1 = _FakeProc(401, stdout_lines=[], stderr_text=err, rc=1)
        p2 = _FakeProc(402, stdout_lines=[], stderr_text=err, rc=1)
        p3 = _FakeProc(403, stdout_lines=self._success_stream(self.NEW_CID), rc=0)

        meta, cmds, _prompts, _events = self._run_with_procs("agy-retry-cap", [p1, p2, p3])
        self.assertEqual(len(cmds), 2, "must retry at most ONCE")
        self.assertEqual(meta["status"], "failed")
        self.assertIsNone(meta["agy_conversation_id"])
        self.assertIsNone(meta["session_id"])

    def test_unrelated_not_found_error_preserves_conversation_id(self) -> None:
        p1 = _FakeProc(
            501,
            stdout_lines=[],
            stderr_text="Error: file 'missing.py' not found",
            rc=1,
        )
        meta, cmds, _prompts, _events = self._run_with_procs("agy-unrelated-err", [p1])
        self.assertEqual(len(cmds), 1)
        self.assertEqual(meta["status"], "failed")
        self.assertEqual(meta["agy_conversation_id"], self.STALE_CID)


if __name__ == "__main__":
    unittest.main(verbosity=2)
