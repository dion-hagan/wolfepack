"""Hermetic tests for Pup spawn storm guard (wp-dcu.8).

Covers:
1. Unit tests for ``packages/wolfeden/pup_guard.py``:
   - Normal 1st and 2nd distinct Builder Pups allowed under a Beta (cap=2)
   - 3rd concurrent Builder Pup blocked with 429 ``max_pups_per_beta_exceeded``
   - Distinct ``role == "reviewer"`` excluded from Builder cap
   - Rapid duplicate Pup spawn blocked with 409 ``duplicate_pup_spawn_blocked``
     returning ``existing_run_id`` (matching on task_hash, explicit label,
     legacy meta without task_hash, and ``harness:`` prefix normalization)
   - Re-launch allowed immediately once prior Pup finishes (``done``/``stopped``)
     or its PID dies
   - Fleet ``max_total_active_agents`` ceiling enforced (429
     ``max_total_active_agents_exceeded``)
   - Live Fleet Policy JSON and ``WOLFE_MAX_PUPS_PER_BETA`` env precedence
   - Human-only ``force``/``bypass_pup_cap``/``allow_duplicate`` enforcement
     (agent callers cannot bypass)
2. HTTP integration tests against ``WolfeDenServer`` on ``127.0.0.1:0``
   exercising ``POST /api/runs/launch`` with ``_execute_launch`` mocked.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import projects as _projects  # noqa: E402
import pup_guard as _pup_guard  # noqa: E402
import server as _server  # noqa: E402


def _write_meta(runs_dir: pathlib.Path, run_id: str, data: dict) -> pathlib.Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    payload = {"run_id": run_id, **data}
    path = runs_dir / f"{run_id}.meta.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


class TestPupGuardUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-pup-guard-"))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.policy_file = self.tmp / "fleet-policy.json"
        self.policy_file.write_text(
            json.dumps({"max_pups_per_beta": 2, "max_total_active_agents": 10}) + "\n",
            encoding="utf-8",
        )
        _pup_guard.reset_guard_state()

    def tearDown(self) -> None:
        _pup_guard.reset_guard_state()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_allows_two_distinct_pups_and_blocks_third_under_same_beta(self) -> None:
        parent = "harness:beta-001"
        p1 = {
            "tier": "pup",
            "role": "pup",
            "parent_id": parent,
            "label": "Build module A",
            "prompt": "Implement feature A cleanly",
        }
        st1, body1, res1 = _pup_guard.check_and_reserve_pup_launch(
            p1, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertIsNone(st1)
        self.assertIsNone(body1)
        self.assertIsNotNone(res1)
        _pup_guard.confirm_pup_launch(res1, run_id="run-a", runs_dir=self.runs_dir)
        _write_meta(
            self.runs_dir,
            "run-a",
            {
                "parent_id": parent,
                "role": "pup",
                "label": "Build module A",
                "status": "running",
                "pid": os.getpid(),
            },
        )

        p2 = {
            "tier": "pup",
            "role": "pup",
            "parent_id": parent,
            "label": "Build module B",
            "prompt": "Implement feature B cleanly",
        }
        st2, body2, res2 = _pup_guard.check_and_reserve_pup_launch(
            p2, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertIsNone(st2)
        self.assertIsNone(body2)
        self.assertIsNotNone(res2)
        _pup_guard.confirm_pup_launch(res2, run_id="run-b", runs_dir=self.runs_dir)
        _write_meta(
            self.runs_dir,
            "run-b",
            {
                "parent_id": parent,
                "role": "pup",
                "label": "Build module B",
                "status": "running",
                "pid": os.getpid(),
            },
        )

        # 3rd concurrent Builder Pup under the same Beta must be blocked with 429.
        p3 = {
            "tier": "pup",
            "role": "pup",
            "parent_id": parent,
            "label": "Build module C",
            "prompt": "Implement feature C cleanly",
        }
        st3, body3, res3 = _pup_guard.check_and_reserve_pup_launch(
            p3, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertEqual(st3, 429)
        self.assertIsNone(res3)
        assert body3 is not None
        self.assertFalse(body3["ok"])
        self.assertEqual(body3["code"], _pup_guard.CODE_MAX_PUPS_PER_BETA)
        self.assertEqual(body3["parent_id"], parent)
        self.assertEqual(body3["active_pups"], 2)
        self.assertEqual(body3["limit"], 2)
        self.assertEqual(body3["active_run_ids"], ["run-a", "run-b"])

        # A distinct Beta still has its own quota of 2 Builder Pups.
        p_other = {
            "tier": "pup",
            "role": "pup",
            "parent_id": "harness:beta-002",
            "label": "Build module C",
            "prompt": "Implement feature C cleanly",
        }
        st_o, body_o, res_o = _pup_guard.check_and_reserve_pup_launch(
            p_other, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertIsNone(st_o)
        self.assertIsNone(body_o)
        self.assertIsNotNone(res_o)

    def test_reviewer_role_excluded_from_builder_cap_but_deduped(self) -> None:
        parent = "harness:beta-rev"
        for idx in (1, 2):
            _write_meta(
                self.runs_dir,
                f"builder-{idx}",
                {
                    "parent_id": parent,
                    "role": "pup",
                    "label": f"Builder {idx}",
                    "status": "running",
                    "pid": os.getpid(),
                },
            )
        # Beta is at 2/2 Builder Pups, yet a distinct Reviewer Pup is still allowed.
        rev_payload = {
            "tier": "pup",
            "role": "reviewer",
            "parent_id": parent,
            "label": "Review diff",
            "prompt": "Review the diff in read-only plan mode",
        }
        st, body, res = _pup_guard.check_and_reserve_pup_launch(
            rev_payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertIsNone(st)
        self.assertIsNone(body)
        self.assertIsNotNone(res)
        _pup_guard.confirm_pup_launch(res, run_id="rev-1", runs_dir=self.runs_dir)

        # A duplicate of that same active Reviewer Pup IS blocked.
        st_dup, body_dup, res_dup = _pup_guard.check_and_reserve_pup_launch(
            rev_payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertEqual(st_dup, 409)
        self.assertIsNone(res_dup)
        assert body_dup is not None
        self.assertEqual(body_dup["code"], _pup_guard.CODE_DUPLICATE_PUP_SPAWN)
        self.assertEqual(body_dup["existing_run_id"], "rev-1")

    def test_blocks_rapid_duplicate_spawn_and_returns_existing_run_id(self) -> None:
        parent = "harness:beta-dup"
        payload = {
            "tier": "pup",
            "parent_id": parent,
            "label": "Fix auth race",
            "prompt": "Fix the race condition in auth handler",
        }
        st1, _, res1 = _pup_guard.check_and_reserve_pup_launch(
            payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}, now_epoch=1000.0
        )
        self.assertIsNone(st1)
        _pup_guard.confirm_pup_launch(res1, run_id="run-dup-1", runs_dir=self.runs_dir, now_epoch=1000.0)

        # Rapid retry 2 seconds later with bare parent id (no "harness:" prefix) & extra whitespace.
        dup_payload = {
            "tier": "pup",
            "parent_id": "beta-dup",
            "label": "  fix   auth  race ",
            "prompt": "Fix   the race condition in auth handler",
        }
        st2, body2, res2 = _pup_guard.check_and_reserve_pup_launch(
            dup_payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}, now_epoch=1002.0
        )
        self.assertEqual(st2, 409)
        self.assertIsNone(res2)
        assert body2 is not None
        self.assertFalse(body2["ok"])
        self.assertEqual(body2["code"], _pup_guard.CODE_DUPLICATE_PUP_SPAWN)
        self.assertEqual(body2["existing_run_id"], "run-dup-1")

    def test_no_false_positive_for_unlabeled_distinct_prompts_with_shared_prefix(self) -> None:
        prefix = "You are a WolfePack Pup working inside the wolfepack repository on task: "
        parent = "harness:beta-prefix"
        p1 = {"tier": "pup", "parent_id": parent, "label": "", "prompt": prefix + "implement part 1"}
        p2 = {"tier": "pup", "parent_id": parent, "label": "", "prompt": prefix + "implement part 2"}

        st1, _, res1 = _pup_guard.check_and_reserve_pup_launch(
            p1, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertIsNone(st1)
        _pup_guard.confirm_pup_launch(res1, run_id="run-p1", runs_dir=self.runs_dir)

        st2, body2, res2 = _pup_guard.check_and_reserve_pup_launch(
            p2, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}
        )
        self.assertIsNone(st2)
        self.assertIsNone(body2)
        self.assertIsNotNone(res2)

    def test_allows_relaunch_once_prior_pup_finishes_done_or_stopped(self) -> None:
        parent = "harness:beta-retry"
        payload = {
            "tier": "pup",
            "parent_id": parent,
            "label": "Run migration test",
            "prompt": "Verify migration 042 cleanly",
        }
        st1, _, res1 = _pup_guard.check_and_reserve_pup_launch(
            payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}, now_epoch=2000.0
        )
        self.assertIsNone(st1)
        _pup_guard.confirm_pup_launch(res1, run_id="run-fin-1", runs_dir=self.runs_dir, now_epoch=2000.0)
        _write_meta(
            self.runs_dir,
            "run-fin-1",
            {
                "parent_id": parent,
                "role": "pup",
                "label": "Run migration test",
                "status": "running",
                "pid": os.getpid(),
            },
        )

        # While still running -> blocked.
        st_block, _, _ = _pup_guard.check_and_reserve_pup_launch(
            payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}, now_epoch=2005.0
        )
        self.assertEqual(st_block, 409)

        # Transition prior Pup to status="done" -> immediate re-launch allowed!
        _write_meta(
            self.runs_dir,
            "run-fin-1",
            {
                "parent_id": parent,
                "role": "pup",
                "label": "Run migration test",
                "status": "done",
                "finished_at": "2026-12-21T08:00:10Z",
                "pid": os.getpid(),
            },
        )
        st2, body2, res2 = _pup_guard.check_and_reserve_pup_launch(
            payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}, now_epoch=2010.0
        )
        self.assertIsNone(st2)
        self.assertIsNone(body2)
        self.assertIsNotNone(res2)
        _pup_guard.confirm_pup_launch(res2, run_id="run-fin-2", runs_dir=self.runs_dir, now_epoch=2010.0)

        # Transition 2nd Pup to status="stopped" -> re-launch allowed again!
        _write_meta(
            self.runs_dir,
            "run-fin-2",
            {
                "parent_id": parent,
                "role": "pup",
                "label": "Run migration test",
                "status": "stopped",
                "finished_at": "2026-12-21T08:00:20Z",
                "pid": os.getpid(),
            },
        )
        st3, body3, res3 = _pup_guard.check_and_reserve_pup_launch(
            payload, runs_dir=self.runs_dir, policy_path=self.policy_file, env={}, now_epoch=2015.0
        )
        self.assertIsNone(st3)
        self.assertIsNone(body3)
        self.assertIsNotNone(res3)

    def test_blocks_when_max_total_active_agents_reached(self) -> None:
        self.policy_file.write_text(
            json.dumps({"max_pups_per_beta": 5, "max_total_active_agents": 3}) + "\n",
            encoding="utf-8",
        )
        active_sessions = [
            # The alpha seat never counts toward the worker ceiling; 3 workers do.
            {"id": "claude:alpha-1", "role": "alpha", "status": "running"},
            {"id": "antigravity:beta-1", "role": "beta", "status": "running"},
            {"id": "antigravity:beta-2", "role": "beta", "status": "running"},
            {"id": "harness:pup-existing", "run_id": "pup-existing", "role": "pup", "status": "running"},
        ]
        st, body, res = _pup_guard.check_and_reserve_pup_launch(
            {
                "tier": "pup",
                "parent_id": "antigravity:beta-1",
                "label": "New distinct Pup",
                "prompt": "Do distinct work",
            },
            runs_dir=self.runs_dir,
            active_sessions=active_sessions,
            policy_path=self.policy_file,
            env={},
        )
        self.assertEqual(st, 429)
        self.assertIsNone(res)
        assert body is not None
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], _pup_guard.CODE_MAX_TOTAL_ACTIVE_AGENTS)
        self.assertEqual(body["active_agents"], 3)
        self.assertEqual(body["limit"], 3)

    def test_dead_pid_meta_does_not_block_new_launch(self) -> None:
        parent = "harness:beta-dead"
        for idx in (1, 2):
            _write_meta(
                self.runs_dir,
                f"dead-{idx}",
                {
                    "parent_id": parent,
                    "role": "pup",
                    "label": f"Stale {idx}",
                    "status": "running",
                    "pid": 55500 + idx,
                },
            )
        st, body, res = _pup_guard.check_and_reserve_pup_launch(
            {
                "tier": "pup",
                "parent_id": parent,
                "label": "Stale 1",
                "prompt": "Fresh retry",
            },
            runs_dir=self.runs_dir,
            policy_path=self.policy_file,
            env={},
            pid_alive_fn=lambda _pid: False,
        )
        self.assertIsNone(st)
        self.assertIsNone(body)
        self.assertIsNotNone(res)

    def test_force_bypass_only_honored_for_human_callers(self) -> None:
        parent = "harness:beta-force"
        for idx in (1, 2):
            _write_meta(
                self.runs_dir,
                f"f-{idx}",
                {
                    "parent_id": parent,
                    "role": "pup",
                    "label": f"Task {idx}",
                    "status": "running",
                    "pid": os.getpid(),
                },
            )
        payload = {
            "tier": "pup",
            "parent_id": parent,
            "label": "Task 3",
            "prompt": "Attempt bypass",
            "force": True,
            "bypass_pup_cap": True,
        }
        # Agent caller attempting force bypass MUST still be rejected.
        st_agent, body_agent, res_agent = _pup_guard.check_and_reserve_pup_launch(
            payload,
            runs_dir=self.runs_dir,
            policy_path=self.policy_file,
            env={},
            is_human=False,
        )
        self.assertEqual(st_agent, 429)
        self.assertIsNone(res_agent)
        assert body_agent is not None
        self.assertEqual(body_agent["code"], _pup_guard.CODE_MAX_PUPS_PER_BETA)

        # Human/CEO caller with explicit force bypass IS allowed.
        st_human, body_human, res_human = _pup_guard.check_and_reserve_pup_launch(
            payload,
            runs_dir=self.runs_dir,
            policy_path=self.policy_file,
            env={},
            is_human=True,
        )
        self.assertIsNone(st_human)
        self.assertIsNone(body_human)
        self.assertIsNotNone(res_human)

    def test_policy_and_env_precedence(self) -> None:
        pol = _pup_guard.read_pup_guard_policy(policy_path=self.policy_file, env={})
        self.assertEqual(pol["max_pups_per_beta"], 2)
        self.assertEqual(pol["max_total_active_agents"], 10)

        pol_env = _pup_guard.read_pup_guard_policy(
            policy_path=self.policy_file,
            env={
                "WOLFE_MAX_PUPS_PER_BETA": "4",
                "WOLFE_MAX_TOTAL_ACTIVE_AGENTS": "14",
                "WOLFE_PUP_DEDUPE_WINDOW_S": "90",
            },
        )
        self.assertEqual(pol_env["max_pups_per_beta"], 4)
        self.assertEqual(pol_env["max_total_active_agents"], 14)
        self.assertEqual(pol_env["dedupe_window_s"], 90.0)

    def test_orphaned_pidless_meta_expires_after_stale_horizon(self) -> None:
        parent = "harness:beta-pidless"
        # Fresh pid: null meta (5 minutes old) MUST count as active and block cap=1.
        _write_meta(
            self.runs_dir,
            "pidless-fresh",
            {
                "parent_id": parent,
                "role": "pup",
                "label": "Warm Pup",
                "status": "running",
                "pid": None,
                "started_at": "2026-12-21T08:00:00Z",
                "updated_at": "2026-12-21T08:00:00Z",
            },
        )
        fresh_now = _pup_guard._parse_iso_epoch("2026-12-21T08:05:00Z")
        st_fresh, body_fresh, res_fresh = _pup_guard.check_and_reserve_pup_launch(
            {"tier": "pup", "parent_id": parent, "label": "Other Pup", "prompt": "Distinct work"},
            runs_dir=self.runs_dir,
            max_pups_per_beta=1,
            env={},
            now_epoch=fresh_now,
        )
        self.assertEqual(st_fresh, 429)
        self.assertIsNone(res_fresh)
        assert body_fresh is not None
        self.assertEqual(body_fresh["code"], _pup_guard.CODE_MAX_PUPS_PER_BETA)

        # Orphaned pid: null meta (2 hours old, past 30m default horizon) must NOT wedge slots.
        stale_now = _pup_guard._parse_iso_epoch("2026-12-21T10:00:00Z")
        st_stale, body_stale, res_stale = _pup_guard.check_and_reserve_pup_launch(
            {"tier": "pup", "parent_id": parent, "label": "Warm Pup", "prompt": "Retry after crash"},
            runs_dir=self.runs_dir,
            max_pups_per_beta=1,
            env={},
            now_epoch=stale_now,
        )
        self.assertIsNone(st_stale)
        self.assertIsNone(body_stale)
        self.assertIsNotNone(res_stale)

    def test_non_pup_tiers_not_blocked_by_pup_guard(self) -> None:
        st, body, res = _pup_guard.check_and_reserve_pup_launch(
            {"tier": "beta", "label": "Beta 1", "prompt": "Work on feature"},
            runs_dir=self.runs_dir,
            policy_path=self.policy_file,
            env={},
        )
        self.assertIsNone(st)
        self.assertIsNone(body)
        self.assertIsNone(res)


class TestPupGuardHttpIntegration(unittest.TestCase):
    """End-to-end HTTP tests for POST /api/runs/launch on an ephemeral WolfeDenServer."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-pup-http-"))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.policy_file = self.tmp / "fleet-policy.json"
        self.policy_file.write_text(
            json.dumps({"max_pups_per_beta": 2, "max_total_active_agents": 4}) + "\n",
            encoding="utf-8",
        )
        _pup_guard.reset_guard_state()

        self.launch_counter = 0
        self.mock_sessions: list[dict] = []

        def _fake_execute_launch(payload, **_kwargs):
            self.launch_counter += 1
            run_id = f"20261221-00000{self.launch_counter}-test{self.launch_counter:02d}"
            _write_meta(
                self.runs_dir,
                run_id,
                {
                    "parent_id": payload.get("parent_id") or "",
                    "role": payload.get("role") or "pup",
                    "label": payload.get("label") or "",
                    "status": "running",
                    "pid": os.getpid(),
                },
            )
            return 202, {"ok": True, "run_id": run_id, "id": f"harness:{run_id}"}

        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects-dir"
        self.projects_path.write_text(
            json.dumps({
                "projects": [
                    {
                        "id": "proj-pup-guard",
                        "slug": "pup-guard",
                        "name": "Pup Guard Test",
                        "root_cwd": str(self.tmp),
                        "cwd": str(self.tmp),
                    }
                ],
                "thread_projects": {
                    "harness:beta-http-1": "proj-pup-guard",
                    "harness:beta-other": "proj-pup-guard",
                    "harness:beta-exc": "proj-pup-guard",
                },
            }) + "\n",
            encoding="utf-8",
        )
        self.patches = [
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tmp / "runtime-tokens.json"),
            mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_server, "_execute_launch", side_effect=_fake_execute_launch),
            mock.patch.object(_server, "_list_sessions", side_effect=lambda use_cache=True: list(self.mock_sessions)),
            mock.patch.dict(
                os.environ,
                {"WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_file)},
                clear=False,
            ),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        _server._reset_runtime_tokens_cache()
        self.addCleanup(_server._reset_runtime_tokens_cache)

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        _pup_guard.reset_guard_state()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _post_launch(self, body: dict, headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = {"Content-Type": "application/json"}
            if headers:
                hdrs.update(headers)
            conn.request("POST", "/api/runs/launch", body=json.dumps(body), headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
        finally:
            conn.close()

    def test_http_launch_enforces_dedupe_per_beta_cap_relaunch_and_total_cap(self) -> None:
        parent = "harness:beta-http-1"
        beta_tok = _server._issue_thread_token(parent, project_id="proj-pup-guard", tier="beta")
        agent_headers = {"Authorization": f"Bearer {beta_tok}", "X-WolfeDen-Role": "beta"}

        # 1st Pup -> 202
        st1, b1 = self._post_launch(
            {
                "tier": "pup",
                "parent_id": parent,
                "model": "qwen4",
                "cwd": str(self.tmp),
                "permission_mode": "acceptEdits",
                "label": "Pup Alpha",
                "prompt": "Implement step 1",
            },
            headers=agent_headers,
        )
        self.assertEqual(st1, 202, b1)
        run1 = b1["run_id"]

        # Duplicate of 1st Pup -> 409 duplicate_pup_spawn_blocked
        st_dup, b_dup = self._post_launch(
            {
                "tier": "pup",
                "parent_id": parent,
                "model": "qwen4",
                "cwd": str(self.tmp),
                "permission_mode": "acceptEdits",
                "label": "Pup Alpha",
                "prompt": "Implement step 1",
            },
            headers=agent_headers,
        )
        self.assertEqual(st_dup, 409, b_dup)
        self.assertFalse(b_dup["ok"])
        self.assertEqual(b_dup["code"], _pup_guard.CODE_DUPLICATE_PUP_SPAWN)
        self.assertEqual(b_dup["existing_run_id"], run1)

        # 2nd distinct Pup -> 202
        st2, b2 = self._post_launch(
            {
                "tier": "pup",
                "parent_id": parent,
                "model": "qwen4",
                "cwd": str(self.tmp),
                "permission_mode": "acceptEdits",
                "label": "Pup Beta",
                "prompt": "Implement step 2",
            },
            headers=agent_headers,
        )
        self.assertEqual(st2, 202, b2)

        # 3rd distinct Pup under same Beta -> 429 max_pups_per_beta_exceeded (even if agent sends force=True)
        st3, b3 = self._post_launch(
            {
                "tier": "pup",
                "parent_id": parent,
                "model": "qwen4",
                "cwd": str(self.tmp),
                "permission_mode": "acceptEdits",
                "label": "Pup Gamma",
                "prompt": "Implement step 3",
                "force": True,
            },
            headers=agent_headers,
        )
        self.assertEqual(st3, 429, b3)
        self.assertFalse(b3["ok"])
        self.assertEqual(b3["code"], _pup_guard.CODE_MAX_PUPS_PER_BETA)
        self.assertEqual(b3["active_pups"], 2)
        self.assertEqual(b3["limit"], 2)

        # Mark 1st Pup done -> re-launching Pup Alpha now succeeds (202)!
        _write_meta(
            self.runs_dir,
            run1,
            {
                "parent_id": parent,
                "role": "pup",
                "label": "Pup Alpha",
                "status": "done",
                "finished_at": "2026-12-21T08:05:00Z",
                "pid": os.getpid(),
            },
        )
        st_retry, b_retry = self._post_launch(
            {
                "tier": "pup",
                "parent_id": parent,
                "model": "qwen4",
                "cwd": str(self.tmp),
                "permission_mode": "acceptEdits",
                "label": "Pup Alpha",
                "prompt": "Implement step 1",
            },
            headers=agent_headers,
        )
        self.assertEqual(st_retry, 202, b_retry)

        # Now saturate fleet max_total_active_agents=4 (2 running Pups + 2 worker
        # sessions). The alpha seat is excluded from the worker ceiling: were it
        # counted, active_agents would be 5, not the asserted 4.
        self.mock_sessions = [
            {"id": "claude:alpha-seat", "role": "alpha", "status": "running"},
            {"id": "antigravity:beta-seat", "role": "beta", "status": "running"},
            {"id": "harness:pup-seat", "role": "pup", "status": "running"},
        ]
        st_tot, b_tot = self._post_launch(
            {
                "tier": "pup",
                "parent_id": "harness:beta-other",
                "model": "qwen4",
                "cwd": str(self.tmp),
                "permission_mode": "acceptEdits",
                "label": "Pup Delta",
                "prompt": "Implement step 4",
            },
            headers=agent_headers,
        )
        self.assertEqual(st_tot, 429, b_tot)
        self.assertFalse(b_tot["ok"])
        self.assertEqual(b_tot["code"], _pup_guard.CODE_MAX_TOTAL_ACTIVE_AGENTS)
        self.assertEqual(b_tot["active_agents"], 4)
        self.assertEqual(b_tot["limit"], 4)

    def test_http_rejects_invalid_parent_id_and_releases_on_launch_exception(self) -> None:
        beta_tok = _server._issue_thread_token("harness:beta-exc", project_id="proj-pup-guard", tier="beta")
        beta_headers = {"Authorization": f"Bearer {beta_tok}", "X-WolfeDen-Role": "beta"}
        # Invalid parent_id containing control char -> 400 before guard runs.
        st_bad, b_bad = self._post_launch(
            {
                "tier": "pup",
                "parent_id": "bad\nparent",
                "model": "qwen4",
                "cwd": str(self.tmp),
                "permission_mode": "acceptEdits",
                "label": "Bad parent",
                "prompt": "Should fail validation",
            },
            headers=beta_headers,
        )
        self.assertEqual(st_bad, 400, b_bad)
        self.assertIn("invalid parent_id", b_bad.get("error", ""))

        # If _execute_launch raises an exception, reservation is released cleanly.
        parent = "harness:beta-exc"
        payload = {
            "tier": "pup",
            "parent_id": parent,
            "model": "qwen4",
            "cwd": str(self.tmp),
            "permission_mode": "acceptEdits",
            "label": "Flaky launch",
            "prompt": "Retryable task",
        }
        with mock.patch.object(_server, "_execute_launch", side_effect=RuntimeError("boom")):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/runs/launch",
                    body=json.dumps(payload),
                    headers={"Content-Type": "application/json", **beta_headers},
                )
                try:
                    conn.getresponse().read()
                except Exception:
                    pass
            finally:
                conn.close()

        # Immediately retrying the exact same payload must succeed (202), not 409!
        st_ok, b_ok = self._post_launch(payload, headers=beta_headers)
        self.assertEqual(st_ok, 202, b_ok)


if __name__ == "__main__":
    unittest.main()
