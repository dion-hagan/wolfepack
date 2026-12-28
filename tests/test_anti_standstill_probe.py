"""Hermetic unit tests for wp-4y0.52: content-aware anti-standstill probe & P0 stalls."""

from __future__ import annotations

import datetime
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import anti_standstill_probe as _probe  # noqa: E402


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _write_jsonl(path: pathlib.Path, records: list[dict], *, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in records)
    path.write_text(text, encoding="utf-8", newline="\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class _MockServer:
    """Minimal loopback HTTP server for hermetic P0 stall checks."""

    def __init__(self, handler_fn):
        self._handler_fn = handler_fn

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self_req):  # noqa: N802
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
        self.port = self.server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockServer":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


class TestClaudeMtimeSpoofing(unittest.TestCase):
    def test_bridge_session_lines_do_not_reset_clock(self) -> None:
        """Fresh bridge-session writes on a stale transcript must NOT mask standstill."""
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            sess = home / ".claude" / "projects" / "C--code-beatstash" / "old.jsonl"
            _write_jsonl(
                sess,
                [
                    {"type": "user", "timestamp": _iso(now - 19 * 3600)},
                    {"type": "assistant", "timestamp": _iso(now - 18.8 * 3600)},
                    {"type": "bridge-session", "timestamp": _iso(now - 30)},
                    {"type": "summary", "timestamp": _iso(now - 20)},
                    {"type": "file-history-snapshot", "timestamp": _iso(now - 10)},
                    {"type": "system", "timestamp": _iso(now - 5)},
                ],
                mtime=now - 5,
            )
            rc, msg = _probe.run_probe(home=home, env={"ANTI_STANDSTILL_API_BASE": ""}, now=now)
            self.assertEqual(rc, 1)
            self.assertIn("18.8h ago", msg)

    def test_metadata_only_transcript_does_not_count_as_active(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            sess = home / ".claude" / "projects" / "proj-a" / "sync-only.jsonl"
            _write_jsonl(
                sess,
                [
                    {"type": "bridge-session", "timestamp": _iso(now - 15)},
                    {"type": "file-history-snapshot", "timestamp": _iso(now - 10)},
                    {"type": "system", "timestamp": _iso(now - 5)},
                ],
                mtime=now - 5,
            )
            rc, msg = _probe.run_probe(home=home, env={"ANTI_STANDSTILL_API_BASE": ""}, now=now)
            self.assertEqual(rc, 1)
            self.assertIn("no genuine agent turn events", msg)

    def test_genuine_user_or_assistant_turn_counts_as_active(self) -> None:
        now = time.time()
        for ev_type in ("user", "assistant"):
            with tempfile.TemporaryDirectory() as td:
                home = pathlib.Path(td)
                sess = home / ".claude" / "projects" / "proj-a" / "active.jsonl"
                _write_jsonl(
                    sess,
                    [
                        {"type": ev_type, "timestamp": _iso(now - 300)},
                        {"type": "bridge-session", "timestamp": _iso(now - 5)},
                    ],
                    mtime=now - 5,
                )
                rc, msg = _probe.run_probe(home=home, env={"ANTI_STANDSTILL_API_BASE": ""}, now=now)
                self.assertEqual(rc, 0, f"{ev_type} turn must keep probe quiet")
                self.assertEqual(msg, "")

    def test_genuine_turn_without_timestamp_falls_back_to_mtime(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            sess = home / ".claude" / "projects" / "proj-a" / "no-ts.jsonl"
            _write_jsonl(sess, [{"type": "user", "message": "hello"}], mtime=now - 120)
            rc, msg = _probe.run_probe(home=home, env={"ANTI_STANDSTILL_API_BASE": ""}, now=now)
            self.assertEqual(rc, 0)
            self.assertEqual(msg, "")

            os.utime(sess, (now - 20_000, now - 20_000))
            rc, msg = _probe.run_probe(home=home, env={"ANTI_STANDSTILL_API_BASE": ""}, now=now)
            self.assertEqual(rc, 1)
            self.assertIn("5.6h ago", msg)

    def test_stale_turn_buried_under_large_bridge_session_tail(self) -> None:
        """Backward chunk scan finds the real turn even past >64 KiB of sync noise."""
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            sess = home / ".claude" / "projects" / "proj-a" / "noisy.jsonl"
            noise = [
                {"type": "bridge-session", "timestamp": _iso(now - 10), "pad": "x" * 200}
                for _ in range(400)
            ]
            records = [{"type": "assistant", "timestamp": _iso(now - 10 * 3600)}] + noise
            _write_jsonl(sess, records, mtime=now - 10)
            rc, msg = _probe.run_probe(home=home, env={"ANTI_STANDSTILL_API_BASE": ""}, now=now)
            self.assertEqual(rc, 1)
            self.assertIn("10.0h ago", msg)

    def test_bridge_session_in_one_file_does_not_hide_real_turn_in_another(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _write_jsonl(
                home / ".claude" / "projects" / "proj-a" / "sync.jsonl",
                [{"type": "bridge-session", "timestamp": _iso(now - 5)}],
                mtime=now - 5,
            )
            _write_jsonl(
                home / ".claude" / "projects" / "proj-b" / "real.jsonl",
                [{"type": "user", "timestamp": _iso(now - 1800)}],
                mtime=now - 1800,
            )
            rc, msg = _probe.run_probe(home=home, env={"ANTI_STANDSTILL_API_BASE": ""}, now=now)
            self.assertEqual(rc, 0)
            self.assertEqual(msg, "")

    def test_ccr_profile_bridge_session_also_filtered(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            appdata = home / "appdata"
            ccr_file = (
                appdata
                / "claude-code-router"
                / "profiles"
                / "claude-code"
                / "claude"
                / "projects"
                / "C--code-beatstash"
                / "s1.jsonl"
            )
            _write_jsonl(
                ccr_file,
                [
                    {"type": "assistant", "timestamp": _iso(now - 6 * 3600)},
                    {"type": "bridge-session", "timestamp": _iso(now - 10)},
                ],
                mtime=now - 10,
            )
            rc, msg = _probe.run_probe(
                home=home,
                env={"APPDATA": str(appdata), "ANTI_STANDSTILL_API_BASE": ""},
                now=now,
            )
            self.assertEqual(rc, 1)
            self.assertIn("6.0h ago", msg)


class TestHarnessEventFiltering(unittest.TestCase):
    def test_harness_events_require_genuine_turn_types(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            runs = home / "runs"
            _write_jsonl(
                runs / "r1.events.jsonl",
                [{"type": "system", "subtype": "heartbeat", "timestamp": _iso(now - 5)}],
                mtime=now - 5,
            )
            rc, _ = _probe.run_probe(
                home=home,
                env={"WOLFE_PACK_RUNS_DIR": str(runs), "ANTI_STANDSTILL_API_BASE": ""},
                now=now,
            )
            self.assertEqual(rc, 1)

        for ev_type in ("assistant", "harness_user", "result", "agent_response"):
            with tempfile.TemporaryDirectory() as td:
                home = pathlib.Path(td)
                runs = home / "runs"
                _write_jsonl(
                    runs / "r2.events.jsonl",
                    [{"type": ev_type, "timestamp": _iso(now - 120)}],
                    mtime=now - 120,
                )
                rc, msg = _probe.run_probe(
                    home=home,
                    env={"WOLFE_PACK_RUNS_DIR": str(runs), "ANTI_STANDSTILL_API_BASE": ""},
                    now=now,
                )
                self.assertEqual(rc, 0, f"{ev_type} must count as active harness event")
                self.assertEqual(msg, "")


class TestPerProjectP0StallAwareness(unittest.TestCase):
    def test_stalled_p0_fires_even_when_other_project_is_active(self) -> None:
        now = time.time()

        def handler(path, headers):
            if path.startswith("/api/beads"):
                return (
                    200,
                    {
                        "beads": [
                            {
                                "id": "bs-p0-42",
                                "priority": "P0",
                                "status": "in_progress",
                                "project_id": "proj_bs",
                                "project_name": "BeatStash",
                                "updated_at": _iso(now - 18.8 * 3600),
                            }
                        ]
                    },
                )
            if path.startswith("/api/sessions"):
                return (
                    200,
                    {
                        "sessions": [
                            {
                                "id": "sess-wp",
                                "project_id": "proj_wp",
                                "status": "running",
                                "updated_at": _iso(now - 10),
                            }
                        ]
                    },
                )
            return (404, {"error": "not found"})

        with _MockServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            # Active transcript on a different project (wolfepack)
            _write_jsonl(
                home / ".claude" / "projects" / "C--code-wolfepack" / "active.jsonl",
                [{"type": "assistant", "timestamp": _iso(now - 10)}],
                mtime=now - 10,
            )
            rc, msg = _probe.run_probe(
                home=home,
                env={"ANTI_STANDSTILL_API_BASE": srv.base_url},
                now=now,
            )
            self.assertEqual(rc, 1)
            self.assertIn("bs-p0-42", msg)
            self.assertIn("BeatStash", msg)
            self.assertIn("proj_bs", msg)
            self.assertIn("0 running sessions", msg)

    def test_running_session_or_blocked_or_non_p0_does_not_fire(self) -> None:
        now = time.time()

        def handler(path, headers):
            if path.startswith("/api/beads"):
                return (
                    200,
                    {
                        "beads": [
                            # Running session on proj_run
                            {
                                "id": "run-p0",
                                "priority": 0,
                                "status": "in_progress",
                                "project_id": "proj_run",
                                "updated_at": _iso(now - 4 * 3600),
                            },
                            # Blocked via flag
                            {
                                "id": "blk-p0-1",
                                "priority": "P0",
                                "status": "in_progress",
                                "blocked": True,
                                "project_id": "proj_blk",
                                "updated_at": _iso(now - 4 * 3600),
                            },
                            # Blocked via blocked_by list
                            {
                                "id": "blk-p0-2",
                                "priority": 0,
                                "status": "in_progress",
                                "blocked_by": ["dep-1"],
                                "project_id": "proj_blk",
                                "updated_at": _iso(now - 4 * 3600),
                            },
                            # Blocked via label
                            {
                                "id": "blk-p0-3",
                                "priority": "p0",
                                "status": "in_progress",
                                "labels": ["Blocked"],
                                "project_id": "proj_blk",
                                "updated_at": _iso(now - 4 * 3600),
                            },
                            # P1 bead (not P0)
                            {
                                "id": "p1-item",
                                "priority": "P1",
                                "status": "in_progress",
                                "project_id": "proj_idle",
                                "updated_at": _iso(now - 4 * 3600),
                            },
                            # Fresh P0 within 30m window
                            {
                                "id": "fresh-p0",
                                "priority": 0,
                                "status": "in_progress",
                                "project_id": "proj_fresh",
                                "updated_at": _iso(now - 300),
                            },
                        ]
                    },
                )
            if path.startswith("/api/sessions"):
                return (
                    200,
                    {
                        "sessions": [
                            {"id": "s1", "project_id": "proj_run", "status": "running"}
                        ]
                    },
                )
            return (404, {})

        with _MockServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            rc, msg = _probe.run_probe(
                home=home,
                env={"ANTI_STANDSTILL_API_BASE": srv.base_url},
                now=now,
            )
            self.assertEqual(rc, 0, f"unexpected alert: {msg}")

    def test_400_on_flat_beads_enumerates_projects(self) -> None:
        """Matches live WolfeDen /api/beads requiring ?project_id=..."""
        now = time.time()

        def handler(path, headers):
            parsed = urllib.parse.urlparse(path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/api/beads":
                pid = qs.get("project_id", [""])[0]
                if not pid:
                    return (400, {"error": "project_id is required", "code": "missing_project_id"})
                if pid == "proj_bs":
                    return (
                        200,
                        {
                            "beads": [
                                {
                                    "id": "bs-99",
                                    "priority": 0,
                                    "status": "in_progress",
                                    "updated_at": _iso(now - 3600),
                                }
                            ]
                        },
                    )
                return (200, {"beads": []})
            if parsed.path == "/api/projects":
                return (
                    200,
                    {
                        "projects": [
                            {"id": "proj_bs", "name": "BeatStash", "root_cwd": "C:\\code\\beatstash"},
                            {"id": "proj_wp", "name": "WolfePack", "root_cwd": "C:\\code\\wolfepack"},
                        ],
                        "thread_projects": {},
                    },
                )
            if parsed.path == "/api/sessions":
                return (200, {"sessions": []})
            return (404, {})

        with _MockServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            rc, msg = _probe.run_probe(
                home=home,
                env={"ANTI_STANDSTILL_API_BASE": srv.base_url},
                now=now,
            )
            self.assertEqual(rc, 1)
            self.assertIn("bs-99", msg)
            self.assertIn("BeatStash", msg)

    def test_project_transcript_activity_keeps_p0_alive_only_for_real_turns(self) -> None:
        now = time.time()

        def handler(path, headers):
            if path.startswith("/api/beads"):
                return (
                    200,
                    {
                        "beads": [
                            {
                                "id": "bs-p0-7",
                                "priority": 0,
                                "status": "in_progress",
                                "project_id": "proj_bs",
                                "updated_at": _iso(now - 3600),
                            }
                        ]
                    },
                )
            if path.startswith("/api/projects"):
                return (
                    200,
                    {
                        "projects": [
                            {"id": "proj_bs", "name": "BeatStash", "root_cwd": "C:\\code\\beatstash"}
                        ]
                    },
                )
            if path.startswith("/api/sessions"):
                return (200, {"sessions": []})
            return (404, {})

        with _MockServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            proj_tr = home / ".claude" / "projects" / "C--code-beatstash" / "s.jsonl"
            # Case A: only bridge-session spoof -> still stalled!
            _write_jsonl(
                proj_tr,
                [
                    {"type": "assistant", "timestamp": _iso(now - 3600)},
                    {"type": "bridge-session", "timestamp": _iso(now - 10)},
                ],
                mtime=now - 10,
            )
            rc, msg = _probe.run_probe(
                home=home, env={"ANTI_STANDSTILL_API_BASE": srv.base_url}, now=now
            )
            self.assertEqual(rc, 1)
            self.assertIn("bs-p0-7", msg)

            # Case B: real recent turn on that project -> healthy!
            _write_jsonl(
                proj_tr,
                [{"type": "assistant", "timestamp": _iso(now - 300)}],
                mtime=now - 300,
            )
            rc, msg = _probe.run_probe(
                home=home, env={"ANTI_STANDSTILL_API_BASE": srv.base_url}, now=now
            )
            self.assertEqual(rc, 0, msg)

    def test_p0_stall_threshold_env_override(self) -> None:
        now = time.time()

        def handler(path, headers):
            if path.startswith("/api/beads"):
                return (
                    200,
                    {
                        "beads": [
                            {
                                "id": "wp-p0",
                                "priority": "P0",
                                "status": "in_progress",
                                "project_id": "proj_wp",
                                "updated_at": _iso(now - 120),
                            }
                        ]
                    },
                )
            if path.startswith("/api/sessions"):
                return (200, {"sessions": []})
            return (404, {})

        with _MockServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            rc, _ = _probe.run_probe(
                home=home,
                env={"ANTI_STANDSTILL_API_BASE": srv.base_url, "ANTI_STANDSTILL_P0_STALL_SECONDS": "600"},
                now=now,
            )
            self.assertEqual(rc, 0)
            rc, msg = _probe.run_probe(
                home=home,
                env={"ANTI_STANDSTILL_API_BASE": srv.base_url, "ANTI_STANDSTILL_P0_STALL_SECONDS": "60"},
                now=now,
            )
            self.assertEqual(rc, 1)
            self.assertIn("wp-p0", msg)

    def test_unreachable_or_auth_failed_api_fails_open(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _write_jsonl(
                home / ".claude" / "projects" / "proj-a" / "ok.jsonl",
                [{"type": "user", "timestamp": _iso(now - 60)}],
                mtime=now - 60,
            )
            # Unreachable endpoint (connection refused / short timeout)
            rc, msg = _probe.run_probe(
                home=home,
                env={
                    "ANTI_STANDSTILL_API_BASE": "http://127.0.0.1:1",
                    "ANTI_STANDSTILL_HTTP_TIMEOUT": "0.3",
                },
                now=now,
            )
            self.assertEqual(rc, 0, msg)

        def auth_handler(path, headers):
            return (401, {"error": "unauthorized"})

        with _MockServer(auth_handler) as srv, tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _write_jsonl(
                home / ".claude" / "projects" / "proj-a" / "ok.jsonl",
                [{"type": "user", "timestamp": _iso(now - 60)}],
                mtime=now - 60,
            )
            rc, msg = _probe.run_probe(
                home=home,
                env={"ANTI_STANDSTILL_API_BASE": srv.base_url},
                now=now,
            )
            self.assertEqual(rc, 0, msg)

    def test_bearer_token_forwarded_when_configured(self) -> None:
        now = time.time()
        seen_auth: list[str] = []

        def handler(path, headers):
            seen_auth.append(headers.get("Authorization", ""))
            return (200, {"beads": []})

        with _MockServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            rc, _ = _probe.run_probe(
                home=home,
                env={
                    "ANTI_STANDSTILL_API_BASE": srv.base_url,
                    "ANTI_STANDSTILL_API_TOKEN": "tok-test-123",
                },
                now=now,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(seen_auth, ["Bearer tok-test-123"])


class TestCliEntrypoints(unittest.TestCase):
    def test_module_and_script_entrypoints_work(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            env = dict(os.environ)
            env["HOME"] = str(home)
            env["USERPROFILE"] = str(home)
            env["APPDATA"] = str(home / "_no_appdata")
            env["ANTI_STANDSTILL_API_BASE"] = ""
            env["PYTHONPATH"] = str(WOLFEDEN_DIR)

            res_mod = subprocess.run(
                [sys.executable, "-m", "anti_standstill_probe", "--quiet-seconds", "14400"],
                env=env,
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res_mod.returncode, 0, res_mod.stderr)

            res_script = subprocess.run(
                [sys.executable, str(WOLFEDEN_DIR / "anti_standstill_probe.py")],
                env=env,
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res_script.returncode, 0, res_script.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
