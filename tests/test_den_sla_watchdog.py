"""Hermetic tests for wp-4y0.55: the zero-token Den Lead SLA watchdog probe.

Covers:
1. Healthy fleet: ``run_probe`` exits 0 with an empty message (the scheduler
   records a zero-token skip) when no SLA class breaches.
2. Stalled P0 beads: a non-blocked ``in_progress`` P0 whose project has no
   running session and idle activity past ``DEN_SLA_P0_IDLE_MIN`` fires; the
   live-WolfeDen 400 fallback enumerates projects; a running session
   suppresses; a narrower idle window fires earlier; P1/blocked beads never.
3. Stranded Lead Alphas: a done (not archived, not rotated) alpha aged
   15m-48h whose events file shows waiting language or an unmatched
   backgrounded task fires; running children, youth, rotation, archiving,
   non-alpha roles, negated text and the 48h cap stay quiet.
4. Stale Bridge memos: unread ``#den`` memos at 10m+ and high/urgent/CEO/
   Gate0 memos at 30m+ fire; the 24h cap, acknowledgement, the moved-on
   Lead Alpha exemption and below-window memos stay quiet; ``#den`` is
   detected via the memo's ``to_project_id`` too; malformed inboxes fail open.
5. Fail-open: unreachable, unauthorized or malformed API responses never
   raise and never fire; the bearer token is forwarded.
6. Den sentinel wiring: ``den``/``#den`` pass target validation verbatim and
   resolve to the live Den Lead seat at fire time (skipping cleanly when no
   live ``#den`` thread exists); generic resolution still rejects unknowns.
7. Built-in registration: pair defaults, fresh-install enablement with the
   ``den`` sentinel target, and legacy custom absorption (including the
   workflow-order guarantee that anti-standstill keeps the */30 cadence for
   "standstill" names).
8. CLI entrypoints: ``python -m den_sla_watchdog`` and the script path exit
   0/1 correctly with the diagnostic on stdout, and the window flags
   override the defaults.

All tests run hermetically under ``tests._isolation.install_test_sandbox()``.
"""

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
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import builtin_schedules as _bs  # noqa: E402
import den_sla_watchdog as _dsl  # noqa: E402
import scheduler as _sched  # noqa: E402
import server as _srv  # noqa: E402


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


def _write_inbox(home: pathlib.Path, project_id: str, messages: list[dict]) -> None:
    _write_json(
        home / ".wolfepack" / "projects" / project_id / "inbox.json",
        {"version": 1, "messages": messages},
    )


def _memo(
    memo_id: str,
    created: float,
    *,
    priority: str = "normal",
    status: str = "unread",
    subject: str = "Fleet update",
    to_project_id: str = "",
    body: str = "",
) -> dict:
    memo = {
        "id": memo_id,
        "mode": "bridge",
        "priority": priority,
        "status": status,
        "subject": subject,
        "body": body,
        "created_at": _iso(created),
    }
    if to_project_id:
        memo["to_project_id"] = to_project_id
    return memo


def _assistant_event(text: str, ts: float) -> dict:
    return {
        "type": "assistant",
        "timestamp": _iso(ts),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def _task_event(ev_type: str, ts: float, **extra) -> dict:
    return {"type": ev_type, "timestamp": _iso(ts), **extra}


def _user_event(text: str, ts: float) -> dict:
    return {
        "type": "user",
        "timestamp": _iso(ts),
        "message": {"role": "user", "content": text},
    }


class _MockServer:
    """Minimal loopback HTTP server for hermetic API-backed checks."""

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


class _ProbeTestCase(unittest.TestCase):
    """Base: temp home, empty runs dir, hermetic cwd and API disabled."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wolfepack-den-sla-")
        self.addCleanup(self._tmp.cleanup)
        self.home = pathlib.Path(self._tmp.name)
        self.runs_dir = self.home / "_runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.home / "_cwd"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.now = time.time()

    def env(self, **overrides) -> dict:
        base = {
            "DEN_SLA_API_BASE": "",
            "DEN_SLA_API_TOKEN": "",
            "WOLFEDEN_API_BASE": "",
            "WOLFE_PACK_RUNS_DIR": str(self.runs_dir),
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
        status: str = "done",
        age_s: float = 3600.0,
        events: list[dict] | None = None,
        session_id: str = "",
        rotated_to: str = "",
        archived: bool = False,
    ) -> None:
        """Write a harness ``*.meta.json`` (+ optional events file) into the runs dir."""
        meta = {
            "run_id": run_id,
            "label": f"{role} {run_id}",
            "role": role,
            "model": "deepseek",
            "cwd": str(self.cwd),
            "status": status,
            "started_at": _iso(self.now - age_s),
            # wp-4y0.69: idle age is measured from the MOST RECENT activity, so
            # ``updated_at`` must reflect the full idle age (not a fresh value)
            # for a genuinely-stranded thread to be flagged.
            "updated_at": _iso(self.now - age_s),
            "session_id": session_id,
        }
        if rotated_to:
            meta["rotated_to"] = rotated_to
        if archived:
            meta["archived"] = True
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        if events is not None:
            # Pin the events-file mtime to the simulated idle age so the
            # freshest-activity refinement does not read a just-written file.
            _write_jsonl(self.runs_dir / f"{run_id}.events.jsonl", events, mtime=self.now - age_s)

    @staticmethod
    def api_handler(*, sessions=None, beads=None, projects=None):
        sessions = sessions or []
        beads = beads or []
        projects = projects or []

        def handler(path, headers):
            route = urllib.parse.urlparse(path).path
            if route == "/api/sessions":
                return 200, {"sessions": sessions}
            if route == "/api/beads":
                return 200, {"beads": beads}
            if route == "/api/projects":
                return 200, {"projects": projects}
            return 404, {"error": "not found"}

        return handler


class TestHealthyProbe(_ProbeTestCase):
    def test_clean_fleet_exits_zero_silently(self) -> None:
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_fresh_fleet_with_recent_memo_stays_quiet(self) -> None:
        with _MockServer(
            self.api_handler(
                sessions=[
                    {
                        "id": "claude:abc",
                        "role": "alpha",
                        "status": "running",
                        "project_id": "proj_a",
                        "last_activity_at": _iso(self.now - 30),
                    }
                ],
                beads=[],
            )
        ) as srv:
            _write_inbox(
                self.home,
                "den",
                [_memo("brg_fresh", self.now - 300, to_project_id="den")],
            )
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual((rc, msg), (0, ""))


class TestStalledP0Breaches(_ProbeTestCase):
    def _p0_bead(self, bead_id: str, *, age_s: float = 3600.0, **extra) -> dict:
        bead = {
            "id": bead_id,
            "priority": "P0",
            "status": "in_progress",
            "project_id": "proj_x",
            "updated_at": _iso(self.now - age_s),
        }
        bead.update(extra)
        return bead

    def test_stalled_p0_bead_fires(self) -> None:
        bead = self._p0_bead("bs-p0-7")
        with _MockServer(
            self.api_handler(beads=[bead], projects=[{"id": "proj_x", "name": "Proj X"}])
        ) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual(rc, 1, msg)
        self.assertIn("stalled P0 beads (1)", msg)
        self.assertIn("bs-p0-7", msg)
        self.assertIn("proj_x", msg)

    def test_running_session_suppresses_stalled_p0(self) -> None:
        bead = self._p0_bead("bs-p0-7")
        session = {
            "id": "claude:zz",
            "project_id": "proj_x",
            "status": "running",
            "last_activity_at": _iso(self.now - 60),
        }
        with _MockServer(self.api_handler(sessions=[session], beads=[bead])) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual((rc, msg), (0, ""))

    def test_idle_window_env_override_fires_earlier(self) -> None:
        # A 20-minute-old P0 sits inside the default 30m window ...
        bead = self._p0_bead("bs-p0-8", age_s=1200, project_id="proj_y")
        with _MockServer(self.api_handler(beads=[bead])) as srv:
            rc_default, msg_default = self.probe(
                env=self.env(DEN_SLA_API_BASE=srv.base_url)
            )
            # ... but breaches a narrowed 10m window.
            rc_narrow, msg_narrow = self.probe(
                env=self.env(DEN_SLA_API_BASE=srv.base_url, DEN_SLA_P0_IDLE_MIN="10")
            )
        self.assertEqual((rc_default, msg_default), (0, ""))
        self.assertEqual(rc_narrow, 1, msg_narrow)
        self.assertIn("bs-p0-8", msg_narrow)

    def test_api_400_falls_back_to_project_enumeration(self) -> None:
        def handler(path, headers):
            parsed = urllib.parse.urlparse(path)
            if parsed.path == "/api/sessions":
                return 200, {"sessions": []}
            if parsed.path == "/api/projects":
                return 200, {"projects": [{"id": "proj_z", "name": "Proj Z"}]}
            if parsed.path == "/api/beads":
                query = urllib.parse.parse_qs(parsed.query)
                if "project_id" not in query:
                    return 400, {"error": "project_id is required"}
                pid = query["project_id"][0]
                beads = (
                    [
                        {
                            "id": "bs-p0-9",
                            "priority": "P0",
                            "status": "in_progress",
                            "updated_at": _iso(self.now - 3600),
                        }
                    ]
                    if pid == "proj_z"
                    else []
                )
                return 200, {"beads": beads}
            return 404, {"error": "not found"}

        with _MockServer(handler) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual(rc, 1, msg)
        self.assertIn("bs-p0-9", msg)
        self.assertIn("proj_z", msg)

    def test_non_p0_and_blocked_beads_ignored(self) -> None:
        beads = [
            self._p0_bead("bs-p1-1", age_s=7200, priority="P1"),
            self._p0_bead("bs-p0-blk", age_s=7200, blocked=True),
        ]
        with _MockServer(self.api_handler(beads=beads)) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual((rc, msg), (0, ""))


class TestStrandedLeadAlphas(_ProbeTestCase):
    WAIT_TEXT = (
        "Delegated the review. I'm waiting on the review agent to finish "
        "before I report."
    )

    def test_done_alpha_waiting_text_fires(self) -> None:
        self.seed_run(
            "run-alpha-1",
            age_s=3600,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 300)],
        )
        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("stranded Lead Alphas (1)", msg)
        self.assertIn("harness:run-alpha-1", msg)

    def test_unmatched_backgrounded_task_fires(self) -> None:
        self.seed_run(
            "run-alpha-2",
            age_s=2000,
            events=[
                _assistant_event("Delegated to a background Pup.", self.now - 1500),
                _task_event(
                    "task_started", self.now - 1400, task_id="t-1", is_backgrounded=True
                ),
            ],
        )
        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("1 backgrounded task(s)", msg)

    def test_completed_backgrounded_task_does_not_fire(self) -> None:
        self.seed_run(
            "run-alpha-3",
            age_s=2000,
            events=[
                _assistant_event("Delegated to a background Pup.", self.now - 1500),
                _task_event(
                    "task_started", self.now - 1400, task_id="t-1", is_backgrounded=True
                ),
                _task_event("task_completed", self.now - 1300, task_id="t-1"),
            ],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_task_notification_closes_pending_task(self) -> None:
        self.seed_run(
            "run-alpha-4",
            age_s=2000,
            events=[
                _task_event(
                    "task_started", self.now - 1400, task_id="t-9", is_backgrounded=True
                ),
                _user_event("<task-notification>done</task-notification>", self.now - 1300),
            ],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_running_child_suppresses(self) -> None:
        alpha = {
            "id": "harness:run-alpha-5",
            "role": "alpha",
            "status": "done",
            "project_id": "proj_den",
            "started_at": _iso(self.now - 3600),
        }
        child = {
            "id": "harness:pup-child",
            "role": "pup",
            "status": "running",
            "parent_id": "harness:run-alpha-5",
        }
        self.seed_run(
            "run-alpha-5",
            age_s=3600,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 300)],
        )
        with _MockServer(self.api_handler(sessions=[alpha, child])) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual((rc, msg), (0, ""))

    def test_archived_alpha_skipped(self) -> None:
        self.seed_run(
            "run-alpha-6",
            age_s=3600,
            archived=True,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 300)],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_rotated_alpha_skipped(self) -> None:
        self.seed_run(
            "run-alpha-7",
            age_s=3600,
            rotated_to="harness:run-alpha-8",
            events=[_assistant_event(self.WAIT_TEXT, self.now - 300)],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_young_alpha_skipped(self) -> None:
        self.seed_run(
            "run-alpha-9",
            age_s=300,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 100)],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_stale_beyond_48h_window_skipped(self) -> None:
        self.seed_run(
            "run-alpha-10",
            age_s=200_000,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 199_000)],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_non_alpha_role_skipped(self) -> None:
        self.seed_run(
            "run-pup-1",
            role="pup",
            age_s=3600,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 300)],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_negated_wait_text_does_not_fire(self) -> None:
        self.seed_run(
            "run-alpha-11",
            age_s=3600,
            events=[
                _assistant_event(
                    "I won't wait for the tests; posting the summary now.",
                    self.now - 300,
                )
            ],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))


class TestStaleBridgeMemoBreaches(_ProbeTestCase):
    def test_den_inbox_memo_fires_at_ten_minutes(self) -> None:
        _write_inbox(
            self.home,
            "den",
            [_memo("brg_den1", self.now - 900, to_project_id="den")],
        )
        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("stale Bridge memos (1)", msg)
        self.assertIn("brg_den1", msg)
        self.assertIn("#den", msg)

    def test_den_memo_below_window_stays_quiet(self) -> None:
        _write_inbox(
            self.home, "den", [_memo("brg_den2", self.now - 500, to_project_id="den")]
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_den_memo_detected_by_to_project_id(self) -> None:
        # A #den memo living in another project's inbox still breaches at 10m.
        _write_inbox(
            self.home, "proj_x", [_memo("brg_x1", self.now - 700, to_project_id="den")]
        )
        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("brg_x1", msg)
        self.assertIn("#den", msg)

    def test_high_priority_memo_fires_at_thirty_minutes(self) -> None:
        _write_inbox(
            self.home,
            "proj_b",
            [_memo("brg_high1", self.now - 2400, priority="high")],
        )
        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("brg_high1", msg)
        self.assertIn("proj_b", msg)

    def test_high_priority_below_window_stays_quiet(self) -> None:
        _write_inbox(
            self.home, "proj_b", [_memo("brg_high2", self.now - 1500, priority="urgent")]
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_moved_on_alpha_exempts_high_memo(self) -> None:
        # The project's Lead Alpha has a newer turn >5m after memo creation:
        # the alpha moved on, so the unread memo is no longer an SLA breach.
        _write_inbox(
            self.home, "proj_b", [_memo("brg_ex1", self.now - 2400, priority="high")]
        )
        alpha = {
            "id": "claude:alpha-b",
            "role": "alpha",
            "status": "idle",
            "project_id": "proj_b",
            "started_at": _iso(self.now - 120),
            "last_activity_at": _iso(self.now - 60),
        }
        with _MockServer(self.api_handler(sessions=[alpha])) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual((rc, msg), (0, ""))

    def test_ceo_gate0_memo_fires_without_high_priority(self) -> None:
        _write_inbox(
            self.home,
            "proj_c",
            [
                _memo(
                    "brg_gate1",
                    self.now - 2400,
                    priority="normal",
                    subject="Gate0 approval needed for the pricing rollout",
                )
            ],
        )
        rc, msg = self.probe()
        self.assertEqual(rc, 1, msg)
        self.assertIn("brg_gate1", msg)

    def test_memo_beyond_24h_cap_skipped(self) -> None:
        _write_inbox(
            self.home,
            "den",
            [_memo("brg_old1", self.now - 90_000, priority="urgent", to_project_id="den")],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_acknowledged_and_normal_memos_skipped(self) -> None:
        _write_inbox(
            self.home,
            "proj_b",
            [
                _memo("brg_ack1", self.now - 2400, priority="high", status="acknowledged"),
                _memo("brg_norm1", self.now - 7200),
            ],
        )
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_malformed_inbox_fails_open(self) -> None:
        inbox_dir = self.home / ".wolfepack" / "projects" / "den"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        (inbox_dir / "inbox.json").write_bytes(b"{not json at all")
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))


class TestFailOpen(_ProbeTestCase):
    def test_unreachable_api_keeps_probe_quiet(self) -> None:
        rc, msg = self.probe(
            env=self.env(DEN_SLA_API_BASE="http://127.0.0.1:1", DEN_SLA_HTTP_TIMEOUT="0.3")
        )
        self.assertEqual((rc, msg), (0, ""))

    def test_unauthorized_api_keeps_probe_quiet(self) -> None:
        def handler(path, headers):
            return (401, {"error": "unauthorized"})

        with _MockServer(handler) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual((rc, msg), (0, ""))

    def test_malformed_payloads_fail_open(self) -> None:
        def handler(path, headers):
            return (200, {"sessions": "junk", "beads": "junk"})

        with _MockServer(handler) as srv:
            rc, msg = self.probe(env=self.env(DEN_SLA_API_BASE=srv.base_url))
        self.assertEqual((rc, msg), (0, ""))

    def test_corrupt_runs_meta_fails_open(self) -> None:
        (self.runs_dir / "junk.meta.json").write_bytes(b"\xff\xfe{invalid")
        (self.runs_dir / "junk.events.jsonl").write_bytes(b"\x00\x01 not jsonl\n")
        rc, msg = self.probe()
        self.assertEqual((rc, msg), (0, ""))

    def test_bearer_token_forwarded_when_configured(self) -> None:
        seen: list[str] = []

        def handler(path, headers):
            seen.append(headers.get("Authorization", ""))
            return (200, {"sessions": [], "beads": []})

        with _MockServer(handler) as srv:
            rc, _ = self.probe(
                env=self.env(
                    DEN_SLA_API_BASE=srv.base_url,
                    DEN_SLA_API_TOKEN="tok-den-1",
                    WOLFEDEN_API_TOKEN="tok-den-1",
                )
            )
        self.assertEqual(rc, 0)
        self.assertTrue(seen)
        self.assertTrue(all(a == "Bearer tok-den-1" for a in seen))


class TestDenSentinelResolution(unittest.TestCase):
    """The ``den`` sentinel survives validation and resolves at fire time."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wolfepack-den-sla-srv-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.tmp / "wolfepack"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.claude_projects = self.tmp / "claude-projects"
        self.claude_projects.mkdir(parents=True, exist_ok=True)

        self._orig_runs_dir = _srv.RUNS_DIR
        self._orig_projects_dir = _srv.PROJECTS_DIR
        _srv.RUNS_DIR = self.runs_dir
        _srv.PROJECTS_DIR = self.claude_projects
        _srv._invalidate_sessions_cache()
        with _srv._ALIAS_MAP_LOCK:
            _srv._ALIAS_TO_CANONICAL.clear()

        def _restore() -> None:
            _srv.RUNS_DIR = self._orig_runs_dir
            _srv.PROJECTS_DIR = self._orig_projects_dir
            _srv._invalidate_sessions_cache()
            with _srv._ALIAS_MAP_LOCK:
                _srv._ALIAS_TO_CANONICAL.clear()

        self.addCleanup(_restore)

    def _seed_harness_run(self, run_id: str, *, session_id: str, label: str = "Den Lead") -> None:
        meta = {
            "run_id": run_id,
            "label": label,
            "role": "alpha",
            "model": "deepseek",
            "cwd": str(self.repo_dir),
            "status": "idle",
            "started_at": "2026-12-26T08:00:00Z",
            "updated_at": "2026-12-26T09:00:00Z",
            "session_id": session_id,
        }
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8")

    def _sched_record(self, target: str) -> dict:
        return {
            "id": "sched-den-sla-test",
            "name": _bs.DEN_SLA_SCHEDULE_NAME,
            "action_type": "reply_thread",
            "target_session_id": target,
            "cwd": str(self.repo_dir),
            "prompt": (
                "den-sla: stale Bridge memos (1): brg_x -> den (#den) unread 12m"
            ),
        }

    def test_sentinel_passes_target_validation_verbatim(self) -> None:
        self.assertEqual(_srv._resolve_schedule_target_session_id("den"), "den")
        self.assertEqual(_srv._resolve_schedule_target_session_id("#den"), "#den")
        self.assertEqual(_srv._resolve_schedule_target_session_id("DEN"), "DEN")

    def test_fire_time_resolves_sentinel_to_live_den_seat(self) -> None:
        rid = "20261226-090000-den001"
        session_id = "5e9b4fb6-76d9-894b-2cd3-3e7caf3e2ee1"
        self._seed_harness_run(rid, session_id=session_id)
        seat = {
            "id": f"harness:{rid}",
            "cwd": str(self.repo_dir),
            "session_id": session_id,
            "label": "Den Lead",
            "model": "deepseek",
        }
        sent: list[dict] = []

        def fake_send(**kwargs):
            sent.append(kwargs)

        with mock.patch.object(
            _srv, "_find_live_den_lead_seat", return_value=(seat, "idle")
        ), mock.patch.object(_srv._WARM_POOL, "send_message", side_effect=fake_send):
            res = _srv._run_scheduled_action(self._sched_record("den"), "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["session_id"], f"harness:{rid}")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["session_key"], f"harness:{rid}")
        self.assertEqual(sent[0]["run_id"], rid)
        self.assertIn("brg_x", sent[0]["prompt_text"])

    def test_fire_time_skips_when_no_live_den_thread(self) -> None:
        sent: list[dict] = []

        def fake_send(**kwargs):
            sent.append(kwargs)

        with mock.patch.object(
            _srv, "_find_live_den_lead_seat", return_value=(None, "offline")
        ), mock.patch.object(_srv._WARM_POOL, "send_message", side_effect=fake_send):
            res = _srv._run_scheduled_action(self._sched_record("#den"), "")
        self.assertEqual(res, {"ok": True, "summary": "Skipped: no live #den thread yet"})
        self.assertEqual(sent, [])

    def test_generic_resolution_still_rejects_unknown_targets(self) -> None:
        with self.assertRaises(ValueError):
            _srv._resolve_schedule_target_session_id("harness:20991231-000000-dead01")


def _custom_record(
    sid: str,
    name: str,
    cron: str,
    *,
    enabled: bool = True,
    runs: list | None = None,
    action_type: str = "run_pup",
    trigger_on: str = "always",
    zero_token_skips: int = 0,
    triggered_runs: int = 0,
) -> dict:
    """A legacy custom schedule in the shape ``_load_all`` accepts."""
    return {
        "id": sid,
        "name": name,
        "cron": cron,
        "enabled": enabled,
        "builtin": False,
        "cwd": "",
        "check_cmd": "",
        "trigger_on": trigger_on,
        "action_type": action_type,
        "model": "deepseek",
        "prompt": "legacy custom prompt",
        "action_cmd": "",
        "target_session_id": "",
        "timeout_sec": 60,
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-12-20T00:00:00Z",
        "last_run_at": None,
        "last_status": None,
        "last_summary": "",
        "last_minute_key": "",
        "zero_token_skips": zero_token_skips,
        "triggered_runs": triggered_runs,
        "runs": runs or [],
    }


def _run_rec(run_id: str, finished_at: str, status: str = "ok") -> dict:
    return {
        "run_id": run_id,
        "started_at": finished_at,
        "finished_at": finished_at,
        "manual": False,
        "status": status,
        "summary": "done",
        "reason": "cron",
        "elapsed_ms": 1000,
        "has_log": False,
    }


def _read_store(path: pathlib.Path) -> list[dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw["schedules"] if isinstance(raw, dict) else raw


class TestBuiltinRegistration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wolfepack-den-sla-reg-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)

    def _scheduler(self) -> _sched.CronScheduler:
        return _sched.CronScheduler(
            self.root / "schedules.json", logs_dir=self.root / "schedule-logs"
        )

    @staticmethod
    def _by_id(sched: _sched.CronScheduler, schedule_id: str) -> dict:
        for it in sched.list_schedules():
            if it.get("id") == schedule_id:
                return it
        raise AssertionError(f"{schedule_id} not found")

    def test_pair_defaults_shape(self) -> None:
        self.assertIn(_bs.DEN_SLA_SCHEDULE_ID, _bs.BUILTIN_SCHEDULE_IDS)
        defaults = dict(_bs._BUILTIN_DEFAULT_PAIRS)[_bs.DEN_SLA_SCHEDULE_ID]
        self.assertEqual(defaults["cron"], "*/30 * * * *")
        self.assertEqual(defaults["action_type"], "reply_thread")
        self.assertEqual(defaults["trigger_on"], "nonzero")
        self.assertTrue(defaults["enabled"])
        self.assertEqual(defaults["target_session_id"], _bs.DEN_SLA_TARGET_SESSION_ID)
        self.assertEqual(defaults["target_session_id"], "den")
        self.assertIn("den_sla_watchdog", defaults["check_cmd"])
        self.assertIn("{check_output}", defaults["prompt"])

    def test_fresh_install_registers_enabled_with_den_target(self) -> None:
        sched = self._scheduler()
        report = _bs.register_default_builtin_schedules(sched)
        self.assertEqual(report["errors"], [])
        self.assertEqual(
            report["ensured"],
            [
                _bs.SPRINT_RETRO_SCHEDULE_ID,
                _bs.ANTI_STANDSTILL_SCHEDULE_ID,
                _bs.DEN_SLA_SCHEDULE_ID,
            ],
        )
        rec = self._by_id(sched, _bs.DEN_SLA_SCHEDULE_ID)
        self.assertTrue(rec["enabled"])
        self.assertEqual(rec["target_session_id"], "den")
        self.assertEqual(rec["action_type"], "reply_thread")
        self.assertEqual(rec["trigger_on"], "nonzero")
        self.assertEqual(rec["cron"], "*/30 * * * *")
        self.assertEqual(rec["check_cmd"], _bs.DEN_SLA_CHECK_CMD)
        self.assertEqual(rec["prompt"], _bs.DEN_SLA_PROMPT)

    def test_legacy_den_sla_custom_is_absorbed(self) -> None:
        store = self.root / "schedules.json"
        legacy = _custom_record(
            "sched-d3551a000001",
            "Den SLA Watchdog",
            "*/30 * * * *",
            action_type="reply_thread",
            trigger_on="nonzero",
            runs=[_run_rec("run-den1", "2026-12-25T00:30:00Z")],
            zero_token_skips=4,
            triggered_runs=2,
        )
        _write_json(store, {"version": 1, "schedules": [legacy]})
        sched = self._scheduler()
        report = _bs.register_default_builtin_schedules(sched)
        self.assertEqual(report["errors"], [])
        self.assertIn(
            {
                "legacy_id": "sched-d3551a000001",
                "target": _bs.DEN_SLA_SCHEDULE_ID,
                "merged_runs": 1,
            },
            report["migrated"],
        )
        ids = {it["id"] for it in _read_store(store)}
        self.assertNotIn("sched-d3551a000001", ids, "custom record must be removed")
        rec = self._by_id(sched, _bs.DEN_SLA_SCHEDULE_ID)
        self.assertIn("run-den1", [r["run_id"] for r in rec["runs"]])
        self.assertEqual(rec["zero_token_skips"], 4)
        self.assertEqual(rec["triggered_runs"], 2)
        self.assertTrue(rec["enabled"])

    def test_den_sla_name_with_unrelated_cadence_is_left_alone(self) -> None:
        store = self.root / "schedules.json"
        legacy = _custom_record("sched-d3551a000002", "Den SLA Watchdog", "0 9 * * *")
        _write_json(store, {"version": 1, "schedules": [legacy]})
        sched = self._scheduler()
        report = _bs.register_default_builtin_schedules(sched)
        self.assertEqual(report["migrated"], [])
        self.assertIn("sched-d3551a000002", {it["id"] for it in _read_store(store)})

    def test_standstill_names_still_win_the_30m_cadence(self) -> None:
        store = self.root / "schedules.json"
        legacy = _custom_record(
            "sched-b2bb2222cc30", "Standstill Watch (renamed)", "*/30 * * * *"
        )
        _write_json(store, {"version": 1, "schedules": [legacy]})
        sched = self._scheduler()
        report = _bs.register_default_builtin_schedules(sched)
        targets = {m["legacy_id"]: m["target"] for m in report["migrated"]}
        self.assertEqual(
            targets.get("sched-b2bb2222cc30"),
            _bs.ANTI_STANDSTILL_SCHEDULE_ID,
            "anti-standstill claims the */30 cadence for standstill names first",
        )


class TestCliEntrypoints(unittest.TestCase):
    @staticmethod
    def _pinned_env(home: pathlib.Path) -> dict:
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["APPDATA"] = str(home / "_no_appdata")
        env["LOCALAPPDATA"] = str(home / "_no_localappdata")
        env["DEN_SLA_API_BASE"] = ""
        env["WOLFEDEN_API_BASE"] = ""
        env["WOLFE_PACK_RUNS_DIR"] = ""
        env["CLAUDE_HOME"] = ""
        env["DEN_SLA_PROJECTS_DIR"] = ""
        env["WOLFEPACK_PROJECTS_DIR"] = ""
        env["PYTHONPATH"] = str(WOLFEDEN_DIR)
        return env

    def _seed_den_memo(self, home: pathlib.Path, age_s: float = 900.0) -> None:
        _write_inbox(
            home,
            "den",
            [_memo("brg_cli1", time.time() - age_s, to_project_id="den")],
        )

    def test_module_and_script_entrypoints_work(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            env = self._pinned_env(home)
            res_mod = subprocess.run(
                [sys.executable, "-m", "den_sla_watchdog"],
                env=env,
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_mod.returncode, 0, res_mod.stderr)
            self.assertEqual(res_mod.stdout.strip(), "")

            res_script = subprocess.run(
                [sys.executable, str(WOLFEDEN_DIR / "den_sla_watchdog.py")],
                env=env,
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_script.returncode, 0, res_script.stderr)

    def test_cli_breach_exits_one_with_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            self._seed_den_memo(home)
            res = subprocess.run(
                [sys.executable, "-m", "den_sla_watchdog"],
                env=self._pinned_env(home),
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn("den-sla:", res.stdout)
            self.assertIn("stale Bridge memos", res.stdout)
            self.assertIn("brg_cli1", res.stdout)

    def test_cli_window_flag_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            # A 15-minute-old #den memo breaches the default 10m window ...
            self._seed_den_memo(home)
            res_default = subprocess.run(
                [sys.executable, "-m", "den_sla_watchdog"],
                env=self._pinned_env(home),
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_default.returncode, 1, res_default.stderr)
            # ... but stays inside a widened 30m window.
            res_wide = subprocess.run(
                [sys.executable, "-m", "den_sla_watchdog", "--den-unread-min", "30"],
                env=self._pinned_env(home),
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_wide.returncode, 0, res_wide.stderr)
            self.assertEqual(res_wide.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)