"""Hermetic tests for wp-4y0.69 (Bridge brg_d24973f93f Part 1).

Two fixes are covered:

1. **Scheduled ``reply_thread`` provider routing** (``server._run_scheduled_action``).
   The scheduler used to push every target through ``_WARM_POOL.send_message``,
   so a ``#den`` Neon thread (``agy_cli``) and Codex threads were handed a
   Claude ``session_id`` and the CLI answered "No conversation found with
   session ID". The fix resolves the thread's actual transport and dispatches:
   ``agy_cli`` -> ``_spawn_agy_run_thread``, ``codex_cli`` ->
   ``_spawn_codex_turn_serialized``, everything else (``claude_cli`` / CCR /
   warm pool) -> ``send_message`` with a fresh UUID when the session id is
   missing / not a UUID, plus a clean ``auth_required`` return when the Claude
   CLI is not authenticated.

2. **False-positive stranded Lead Alpha fixes** (``den_sla_watchdog``). Idle
   age is now measured from the MOST RECENT activity timestamp (and the
   freshest ``events.jsonl`` mtime), not ``started_at``; and the text wait
   scan only fires on a closing clause that names BOTH a waiting verb AND
   agent/background work, never human/CEO phrasing, and is skipped entirely
   when ``status_preview_kind == "action"`` (unmatched backgrounded tasks
   still signal).

All tests run hermetically under ``tests._isolation.install_test_sandbox()``.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import sys
import tempfile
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

import den_sla_watchdog as _dsl  # noqa: E402
import server as _srv  # noqa: E402


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _write_json(path: pathlib.Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _write_jsonl(path: pathlib.Path, records: list, *, mtime: float | None = None) -> None:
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


def _task_event(ev_type: str, ts: float, **extra) -> dict:
    return {"type": ev_type, "timestamp": _iso(ts), **extra}


# --------------------------------------------------------------------------
# Part 1 — scheduled reply_thread provider routing
# --------------------------------------------------------------------------


class _ServerSandbox(unittest.TestCase):
    """Patch ``_srv.RUNS_DIR`` into a temp dir so seeded runs resolve on disk."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y69-srv-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.tmp / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        self._orig_runs = _srv.RUNS_DIR
        self._orig_projects = _srv.PROJECTS_DIR
        _srv.RUNS_DIR = self.runs_dir
        _srv.PROJECTS_DIR = self.tmp / "claude-projects"
        _srv._invalidate_sessions_cache()
        with _srv._ALIAS_MAP_LOCK:
            _srv._ALIAS_TO_CANONICAL.clear()

        def _restore() -> None:
            _srv.RUNS_DIR = self._orig_runs
            _srv.PROJECTS_DIR = self._orig_projects
            _srv._invalidate_sessions_cache()
            with _srv._ALIAS_MAP_LOCK:
                _srv._ALIAS_TO_CANONICAL.clear()

        self.addCleanup(_restore)

    def _seed(self, run_id: str, *, model: str, session_id: str = "", extra_meta: dict | None = None) -> None:
        meta = {
            "run_id": run_id,
            "label": f"alpha {run_id}",
            "role": "alpha",
            "model": model,
            "cwd": str(self.repo_dir),
            "status": "idle",
            "started_at": "2026-12-26T08:00:00Z",
            "updated_at": "2026-12-26T09:00:00Z",
            "session_id": session_id,
        }
        if extra_meta:
            meta.update(extra_meta)
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8")

    def _sched(self, target: str) -> dict:
        return {
            "id": "sched-wp4y69-test",
            "name": "Test job",
            "action_type": "reply_thread",
            "target_session_id": target,
            "cwd": str(self.repo_dir),
            "prompt": "Scheduled update: please continue the work.",
        }


class TestScheduledReplyThreadRouting(_ServerSandbox):
    def test_agy_neon_thread_spawns_agy_not_warm_pool(self) -> None:
        rid = "20261226-090000-agy001"
        conv_id = "agy-conv-12345"
        self._seed(
            rid,
            model="gemini-4-neon",
            session_id=conv_id,
            extra_meta={"agy_conversation_id": conv_id},
        )
        seat = {
            "id": f"harness:{rid}",
            "cwd": str(self.repo_dir),
            "session_id": conv_id,
            "label": "Den Lead",
            "model": "gemini-4-neon",
        }
        sent: list[dict] = []
        agy: list[dict] = []

        def fake_send(**kw):
            sent.append(kw)

        def fake_agy(**kw):
            agy.append(kw)

        with mock.patch.object(
            _srv, "_find_live_den_lead_seat", return_value=(seat, "idle")
        ), mock.patch.object(_srv._WARM_POOL, "send_message", side_effect=fake_send), mock.patch.object(
            _srv, "_spawn_agy_run_thread", side_effect=fake_agy
        ):
            res = _srv._run_scheduled_action(self._sched("den"), "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(agy), 1, "agy_cli thread must spawn _spawn_agy_run_thread")
        self.assertEqual(agy[0]["run_id"], rid)
        self.assertEqual(agy[0]["model"], "gemini-4-neon")
        self.assertEqual(agy[0]["existing_conversation_id"], conv_id)
        self.assertEqual(agy[0]["sender"], "scheduler")
        self.assertEqual(sent, [], "warm pool must NEVER be called for an agy_cli thread")

    def test_codex_thread_spawns_codex_not_warm_pool(self) -> None:
        rid = "20261226-090000-codex1"
        self._seed(
            rid,
            model="codex-gpt",
            session_id="codex-thread-9",
            extra_meta={"codex_thread_id": "codex-thread-9"},
        )
        sent: list[dict] = []
        codex: list[dict] = []

        def fake_send(**kw):
            sent.append(kw)

        def fake_codex(**kw):
            codex.append(kw)

        with mock.patch.object(
            _srv._WARM_POOL, "send_message", side_effect=fake_send
        ), mock.patch.object(_srv, "_spawn_codex_turn_serialized", side_effect=fake_codex):
            res = _srv._run_scheduled_action(self._sched(f"harness:{rid}"), "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(codex), 1, "codex_cli thread must spawn _spawn_codex_turn_serialized")
        self.assertEqual(codex[0]["run_id"], rid)
        self.assertEqual(codex[0]["model"], "codex-gpt")
        self.assertEqual(codex[0]["existing_thread_id"], "codex-thread-9")
        self.assertEqual(codex[0]["sender"], "scheduler")
        self.assertEqual(sent, [], "warm pool must NEVER be called for a codex_cli thread")

    def test_claude_missing_session_id_uses_warm_pool_with_new_uuid(self) -> None:
        rid = "20261226-090000-claude1"
        self._seed(rid, model="claude-sonnet", session_id="")
        sent: list[dict] = []
        agy: list[dict] = []
        codex: list[dict] = []

        def fake_send(**kw):
            sent.append(kw)

        with mock.patch.object(
            _srv._providers, "resolve_execution_route", return_value={"transport": "claude_cli"}
        ), mock.patch.object(_srv, "_read_wolfeden_config", return_value={}), mock.patch.object(
            _srv._WARM_POOL, "is_warm", return_value=False
        ), mock.patch.object(
            _srv._session_ops, "check_claude_cli_auth", return_value={"ok": True}
        ), mock.patch.object(
            _srv._WARM_POOL, "send_message", side_effect=fake_send
        ), mock.patch.object(
            _srv, "_spawn_agy_run_thread", side_effect=lambda **kw: agy.append(kw)
        ), mock.patch.object(
            _srv, "_spawn_codex_turn_serialized", side_effect=lambda **kw: codex.append(kw)
        ):
            res = _srv._run_scheduled_action(self._sched(f"harness:{rid}"), "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(sent), 1, "claude_cli thread must use the warm pool")
        self.assertEqual(sent[0]["new_session"], True, "missing session_id -> new_session=True")
        self.assertTrue(
            _srv._providers.is_valid_uuid(sent[0]["session_id"]),
            "a fresh valid UUID must be generated for a missing session_id",
        )
        self.assertEqual(agy, [])
        self.assertEqual(codex, [])

    def test_claude_nonuuid_session_id_uses_warm_pool_with_new_uuid(self) -> None:
        rid = "20261226-090000-claude2"
        self._seed(rid, model="claude-sonnet", session_id="bogus-not-a-uuid")
        sent: list[dict] = []

        def fake_send(**kw):
            sent.append(kw)

        with mock.patch.object(
            _srv._providers, "resolve_execution_route", return_value={"transport": "claude_cli"}
        ), mock.patch.object(_srv, "_read_wolfeden_config", return_value={}), mock.patch.object(
            _srv._WARM_POOL, "is_warm", return_value=False
        ), mock.patch.object(
            _srv._session_ops, "check_claude_cli_auth", return_value={"ok": True}
        ), mock.patch.object(
            _srv._WARM_POOL, "send_message", side_effect=fake_send
        ):
            res = _srv._run_scheduled_action(self._sched(f"harness:{rid}"), "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["new_session"], True, "non-UUID session_id -> new_session=True")
        self.assertTrue(_srv._providers.is_valid_uuid(sent[0]["session_id"]))
        self.assertNotEqual(sent[0]["session_id"], "bogus-not-a-uuid")

    def test_claude_auth_required_returns_clean_error(self) -> None:
        rid = "20261226-090000-claude3"
        self._seed(rid, model="claude-sonnet", session_id="5e9b4fb6-76d9-894b-2cd3-3e7caf3e2ee1")
        sent: list[dict] = []

        def fake_send(**kw):
            sent.append(kw)

        with mock.patch.object(
            _srv._providers, "resolve_execution_route", return_value={"transport": "claude_cli"}
        ), mock.patch.object(_srv, "_read_wolfeden_config", return_value={}), mock.patch.object(
            _srv._WARM_POOL, "is_warm", return_value=False
        ), mock.patch.object(
            _srv._session_ops,
            "check_claude_cli_auth",
            return_value={"ok": False, "error": "Claude CLI is not authenticated"},
        ), mock.patch.object(
            _srv._WARM_POOL, "send_message", side_effect=fake_send
        ):
            res = _srv._run_scheduled_action(self._sched(f"harness:{rid}"), "")
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("code"), "auth_required")
        self.assertIn("auth_required", res.get("error", ""))
        self.assertEqual(sent, [], "no message may be sent when auth is required")


# --------------------------------------------------------------------------
# Part 2 — stranded Lead Alpha false-positive fixes
# --------------------------------------------------------------------------


class _WatchdogSandbox(unittest.TestCase):
    """Temp home + runs dir; drive ``check_stranded_lead_alphas`` directly."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y69-dsl-")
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

    def _stranded(self) -> list[dict]:
        return _dsl.check_stranded_lead_alphas(
            env=self.env(), now=self.now, home=self.home, cwd=self.cwd
        )

    def _seed(
        self,
        run_id: str,
        *,
        started_at_s: float,
        updated_at_s: float,
        events_mtime_s: float,
        events: list | None = None,
        role: str = "alpha",
        status: str = "done",
        label: str | None = None,
        model: str = "deepseek",
        extra: dict | None = None,
    ) -> None:
        meta = {
            "run_id": run_id,
            "label": label if label is not None else f"{role} {run_id}",
            "role": role,
            "model": model,
            "cwd": str(self.cwd),
            "status": status,
            "started_at": _iso(started_at_s),
            "updated_at": _iso(updated_at_s),
            "session_id": "",
        }
        if extra:
            meta.update(extra)
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        if events is not None:
            _write_jsonl(self.runs_dir / f"{run_id}.events.jsonl", events, mtime=events_mtime_s)


class TestStrandedAlphaFalsePositives(_WatchdogSandbox):
    WAIT_TEXT = "Delegated the review. I'm waiting on the review agent to finish before I report."

    def test_started_45m_ago_updated_2m_ago_not_flagged(self) -> None:
        # Old thread, but it posted 2m ago -> idle age is 120s, not 2700s.
        self._seed(
            "run-fresh-update",
            started_at_s=self.now - 2700,
            updated_at_s=self.now - 120,
            events_mtime_s=self.now - 120,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 120)],
        )
        self.assertEqual(self._stranded(), [])

    def test_recent_events_mtime_not_flagged(self) -> None:
        # Metadata lags (age 1200s, in range) but the events file was written
        # 120s ago -> the freshest activity signal suppresses the finding.
        self._seed(
            "run-events-fresh",
            started_at_s=self.now - 1200,
            updated_at_s=self.now - 1200,
            events_mtime_s=self.now - 120,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 120)],
        )
        self.assertEqual(self._stranded(), [])

    def test_human_ceo_dion_directive_phrases_not_flagged(self) -> None:
        phrases = [
            "Waiting on CEO.",
            "Standing by for the next directive.",
            "Holding pending CEO approval.",
            "Awaiting user input.",
            "Waiting on Dion for sign-off.",
        ]
        for i, phrase in enumerate(phrases):
            self._seed(
                f"run-human-{i}",
                started_at_s=self.now - 1200,
                updated_at_s=self.now - 1200,
                events_mtime_s=self.now - 1200,
                events=[_assistant_event(phrase, self.now - 1200)],
            )
        self.assertEqual(self._stranded(), [], "human/CEO phrasing must never strand-flag")

    def test_status_preview_kind_action_text_not_flagged(self) -> None:
        # ``status_preview_kind == "action"`` means explicitly waiting on a
        # human -> the text wait scan is skipped even though WAIT_TEXT would fire.
        self._seed(
            "run-action",
            started_at_s=self.now - 1200,
            updated_at_s=self.now - 1200,
            events_mtime_s=self.now - 1200,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 1200)],
            extra={"status_preview_kind": "action"},
        )
        self.assertEqual(self._stranded(), [])

    def test_status_preview_kind_action_unmatched_task_still_flagged(self) -> None:
        # Even with ``status_preview_kind == "action"``, an unmatched
        # ``is_backgrounded`` task event still signals a stranded alpha.
        self._seed(
            "run-action-task",
            started_at_s=self.now - 2000,
            updated_at_s=self.now - 2000,
            events_mtime_s=self.now - 2000,
            events=[
                _task_event("task_started", self.now - 1400, task_id="t-1", is_backgrounded=True),
            ],
            extra={"status_preview_kind": "action"},
        )
        findings = self._stranded()
        self.assertEqual(len(findings), 1)
        self.assertIn("backgrounded task", findings[0]["detail"])

    def test_genuinely_stranded_text_flagged(self) -> None:
        # Idle 20m since last activity, 0 running children, closing text waits
        # on a background agent -> flagged.
        self._seed(
            "run-stranded-text",
            started_at_s=self.now - 1200,
            updated_at_s=self.now - 1200,
            events_mtime_s=self.now - 1200,
            events=[_assistant_event(self.WAIT_TEXT, self.now - 1200)],
        )
        findings = self._stranded()
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["session_id"], "harness:run-stranded-text")
        self.assertIn("waits on background work", findings[0]["detail"])
        self.assertGreaterEqual(findings[0]["age_s"], _dsl.STRANDED_MIN_AGE_SECONDS)

    def test_genuinely_stranded_unmatched_task_flagged(self) -> None:
        self._seed(
            "run-stranded-task",
            started_at_s=self.now - 2000,
            updated_at_s=self.now - 2000,
            events_mtime_s=self.now - 2000,
            events=[
                _task_event("task_started", self.now - 1400, task_id="t-7", is_backgrounded=True),
            ],
        )
        findings = self._stranded()
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["session_id"], "harness:run-stranded-task")
        self.assertIn("1 backgrounded task(s)", findings[0]["detail"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()