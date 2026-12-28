"""Hermetic tests for wp-4y0.43: default-on built-in schedules + legacy migration.

Covers:
1. Fresh install: ``builtin-sprint-retro``, ``builtin-anti-standstill`` and
   ``builtin-den-sla`` are registered as built-ins, **enabled by default**,
   with generalized prompts (no personal paths, identities or project slugs);
   ``builtin-task-recovery`` stays enabled by default; ``builtin-janitor``
   keeps its existing opt-in default.
2. Upgrade migration: legacy custom duplicates (known ids, name/cadence
   signatures, native action types) are absorbed into the matching built-in —
   run history merges and dedupes, counters sum, sidecar run logs move, an
   explicit "disabled" choice is carried over to a fresh built-in, and the
   custom record is removed so no cadence can fire twice. Idempotent on
   re-run; unresolved known ids are reported, never guessed at.
3. Single execution per cadence: after migration exactly one schedule per
   workflow remains and a tick fires each cadence once.
4. Anti-standstill native zero-token probe (wp-bl9.11, wp-bl9.12): measures
   genuine agent activity per provider — Claude transcripts under the project
   transcript roots, Codex rollout sessions (``$CODEX_HOME/sessions``),
   Antigravity brain transcripts (desktop + CLI/harness) and harness run
   events (``*.events.jsonl`` in the howl runs dirs) — never server-side
   fleet state (``~/.wolfepack`` telemetry, task drops) and never provider
   telemetry outside session directories (Codex ``log/``/``history.jsonl``,
   non-transcript brain files, non-event run files); exits non-zero only
   when the newest activity write is stale past the quiet window; fail-open
   on empty/missing roots; stat-race guarded (a janitor unlink mid-scan
   degrades to "not newest", never crashes the probe); single line, portable
   across cmd.exe/sh, exception-free. Stale-default refresh: a built-in
   record still carrying a frozen previous-generation probe/prompt verbatim
   (pre-wp-bl9.11 or wp-bl9.11) is refreshed to the current defaults at
   registration (exact match only; user edits and custom schedules untouched).
5. Server wiring: ``_get_cron_scheduler`` registers the built-ins after the
   janitor/task-recovery ensures, inside its own try/except.
6. Living Guide: glossary terms, FAQ entry, guide.html rows and the
   guide-app.js offline fallbacks cover the new built-ins.

All tests run hermetically under ``tests._isolation.install_test_sandbox()``.
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
DOCS_DIR = ROOT / "docs"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import scheduler as _sched  # noqa: E402
import builtin_schedules as _bs  # noqa: E402
import den_sla_watchdog as _dsl  # noqa: E402
import janitor as _jan_mod  # noqa: E402
import task_recovery as _tr_mod  # noqa: E402
import guide_content as _gc  # noqa: E402

GLOSSARY_MD = DOCS_DIR / "glossary.md"
FAQ_MD = DOCS_DIR / "faq.md"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
SERVER_PY = WOLFEDEN_DIR / "server.py"

NEW_GLOSSARY_SLUGS = ("sprint-retro-watch", "anti-standstill-watchdog", "den-lead-sla-watchdog")
NEW_FAQ_SLUGS = ("why-did-my-old-custom-schedules-disappear-after-the-upgrade",)

# Patterns that must never appear in a shipped default: machine-specific
# paths, personal identities, repo/worktree slugs or live schedule ids.
_FORBIDDEN_DEFAULT_PATTERNS = (
    re.compile(r"[A-Za-z]:[\\/]"),          # drive-letter path (C:\, C:/)
    re.compile(r"/Users/"),                  # macOS home
    re.compile(r"/home/"),                   # Linux home
    re.compile(r"~"),                        # shell home expansion
    re.compile(r"Dion", re.IGNORECASE),      # personal identity
    re.compile(r"wolfepack-wt", re.IGNORECASE),
    re.compile(r"handoff", re.IGNORECASE),
    re.compile(r"\btorin\b", re.IGNORECASE),
    re.compile(r"sched-[0-9a-f]{10}"),       # a live store id
)


def _write_json(path: pathlib.Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _read_store(path: pathlib.Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["schedules"]


def _seeded_recs(path: pathlib.Path) -> list[dict]:
    """Read a store file tolerantly: bare list (seed shape) or ``{"schedules": [...]}``."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw["schedules"] if isinstance(raw, dict) else raw


def _run_rec(run_id: str, finished_at: str, status: str = "ok", summary: str = "done") -> dict:
    return {
        "run_id": run_id,
        "started_at": finished_at,
        "finished_at": finished_at,
        "manual": False,
        "status": status,
        "summary": summary,
        "reason": "cron",
        "elapsed_ms": 1000,
        "has_log": False,
    }


def _custom_record(
    sid: str,
    name: str,
    cron: str,
    *,
    enabled: bool = True,
    runs: list | None = None,
    action_type: str = "run_pup",
    trigger_on: str = "always",
    check_cmd: str = "",
    last_run_at: str | None = None,
    last_status: str | None = None,
    zero_token_skips: int = 0,
    triggered_runs: int = 0,
) -> dict:
    """A legacy custom schedule in the shape ``_load_all`` accepts."""
    rec = {
        "id": sid,
        "name": name,
        "cron": cron,
        "enabled": enabled,
        "builtin": False,
        "cwd": "",
        "check_cmd": check_cmd,
        "trigger_on": trigger_on,
        "action_type": action_type,
        "model": "deepseek",
        "prompt": "legacy custom prompt",
        "action_cmd": "",
        "target_session_id": "",
        "timeout_sec": 60,
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-12-20T00:00:00Z",
        "last_run_at": last_run_at,
        "last_status": last_status,
        "last_summary": "",
        "last_minute_key": "",
        "zero_token_skips": zero_token_skips,
        "triggered_runs": triggered_runs,
        "runs": runs or [],
    }
    return rec


def _new_scheduler(tmp_root: pathlib.Path) -> _sched.CronScheduler:
    return _sched.CronScheduler(
        tmp_root / "schedules.json",
        logs_dir=tmp_root / "schedule-logs",
    )


def _server_style_register(sched: _sched.CronScheduler) -> dict:
    """Replicate the server's ``_get_cron_scheduler`` registration sequence."""
    _jan_mod.ensure_janitor_schedule(sched, _jan_mod.DEFAULT_JANITOR_CONFIG)
    _tr_mod.ensure_task_recovery_schedule(sched, _tr_mod.DEFAULT_RECOVERY_CONFIG)
    return _bs.register_default_builtin_schedules(sched)


def _by_id(sched: _sched.CronScheduler, sid: str) -> dict | None:
    for it in sched.list_schedules():
        if it.get("id") == sid:
            return it
    return None


def _run_probe(
    check_cmd: str,
    home: pathlib.Path,
    *,
    appdata: str | None = None,
    projects_dirs: str | None = None,
    cwd: pathlib.Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run the probe exactly as the scheduler would; return (returncode, stdout).

    Hermetic by construction: ``HOME``/``USERPROFILE`` point at ``home`` and
    ``APPDATA`` at a nonexistent path under it unless the caller overrides,
    so the probe never sees the real machine's transcripts; every provider
    locator the probe reads (``WOLFEDEN_PROJECTS_DIRS``, ``CODEX_HOME``,
    ``CLAUDE_HOME``, ``WOLFE_PACK_RUNS_DIR``) is dropped unless the caller
    sets it via ``projects_dirs``/``extra_env``; and the working directory is
    pinned to an empty dir under ``home`` (or the caller's ``cwd``) so the
    probe's harness-runs cwd channels never see the real repo's runs dir.
    """
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = appdata if appdata is not None else str(home / "_no_appdata")
    for var in (
        "WOLFEDEN_PROJECTS_DIRS",
        "CODEX_HOME",
        "CLAUDE_HOME",
        "WOLFE_PACK_RUNS_DIR",
        "WOLFEDEN_DIR",
        "ANTI_STANDSTILL_API_BASE",
        "WOLFEDEN_API_BASE",
        "ANTI_STANDSTILL_BEADS_URL",
        "ANTI_STANDSTILL_SESSIONS_URL",
        "ANTI_STANDSTILL_PROJECTS_URL",
        "ANTI_STANDSTILL_API_TOKEN",
        "WOLFEDEN_API_TOKEN",
        "ANTI_STANDSTILL_P0_STALL_SECONDS",
        "DEN_SLA_API_BASE",
        "DEN_SLA_API_TOKEN",
    ):
        env.pop(var, None)
    # Keep probes hermetic even if a live WolfeDen server is listening on :4100.
    env["ANTI_STANDSTILL_API_BASE"] = ""
    env["DEN_SLA_API_BASE"] = ""
    env["WOLFEDEN_DIR"] = str(WOLFEDEN_DIR)
    if projects_dirs is not None:
        env["WOLFEDEN_PROJECTS_DIRS"] = projects_dirs
    if extra_env:
        env.update(extra_env)
    if cwd is None:
        cwd = home / "_cwd"
        cwd.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(check_cmd, shell=True, env=env, capture_output=True, text=True,
                         timeout=60, cwd=str(cwd))
    return res.returncode, (res.stdout or "").strip()


# ---------------------------------------------------------------------------
# 1. Fresh install defaults
# ---------------------------------------------------------------------------


class TestFreshInstallDefaults(unittest.TestCase):
    def test_retro_and_standstill_registered_enabled_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sched = _new_scheduler(pathlib.Path(td))
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(
                report["ensured"],
                [
                    _bs.SPRINT_RETRO_SCHEDULE_ID,
                    _bs.ANTI_STANDSTILL_SCHEDULE_ID,
                    _bs.DEN_SLA_SCHEDULE_ID,
                ],
            )
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["migrated"], [])

            retro = _by_id(sched, _bs.SPRINT_RETRO_SCHEDULE_ID)
            self.assertIsNotNone(retro)
            self.assertTrue(retro["builtin"])
            self.assertTrue(retro["enabled"], "Sprint Retro must ship enabled by default")
            self.assertEqual(retro["cron"], "15 */3 * * *")
            self.assertEqual(retro["action_type"], "run_pup")
            self.assertEqual(retro["trigger_on"], "always")
            self.assertEqual(retro["model"], "deepseek")
            self.assertTrue(retro["prompt"].strip())

            standstill = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertIsNotNone(standstill)
            self.assertTrue(standstill["builtin"])
            self.assertTrue(standstill["enabled"], "Anti-Standstill must ship enabled by default")
            self.assertEqual(standstill["cron"], "10,40 * * * *")
            self.assertEqual(standstill["action_type"], "run_pup")
            self.assertEqual(standstill["trigger_on"], "nonzero")
            self.assertTrue(standstill["check_cmd"].strip())
            self.assertTrue(standstill["prompt"].strip())

    def test_den_sla_registered_enabled_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sched = _new_scheduler(pathlib.Path(td))
            _bs.register_default_builtin_schedules(sched)

            den_sla = _by_id(sched, _bs.DEN_SLA_SCHEDULE_ID)
            self.assertIsNotNone(den_sla)
            self.assertTrue(den_sla["builtin"])
            self.assertTrue(den_sla["enabled"], "Den Lead SLA Watchdog must ship enabled by default")
            self.assertEqual(den_sla["name"], "Den Lead SLA Watchdog")
            self.assertEqual(den_sla["cron"], "*/30 * * * *")
            self.assertEqual(den_sla["action_type"], "reply_thread")
            self.assertEqual(den_sla["trigger_on"], "nonzero")
            self.assertEqual(den_sla["check_cmd"], _bs.DEN_SLA_CHECK_CMD)
            self.assertEqual(den_sla["prompt"], _bs.DEN_SLA_PROMPT)
            self.assertIn("{check_output}", den_sla["prompt"])
            # The #den target stays the sentinel: resolved to the live leaf
            # thread at fire time, never frozen into a stale harness id.
            self.assertEqual(den_sla["target_session_id"], _bs.DEN_SLA_TARGET_SESSION_ID)
            self.assertEqual(den_sla["target_session_id"], "den")

    def test_task_recovery_enabled_and_janitor_still_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sched = _new_scheduler(pathlib.Path(td))
            _server_style_register(sched)
            recovery = _by_id(sched, _bs.TASK_RECOVERY_SCHEDULE_ID)
            self.assertIsNotNone(recovery)
            self.assertTrue(recovery["builtin"])
            self.assertTrue(recovery["enabled"], "Zero-Drop Task Recovery must ship enabled by default")
            self.assertEqual(recovery["cron"], "*/15 * * * *")
            janitor = _by_id(sched, _bs.JANITOR_SCHEDULE_ID)
            self.assertIsNotNone(janitor)
            self.assertFalse(janitor["enabled"], "Safe Janitor keeps its existing opt-in default")

    def test_registration_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sched = _new_scheduler(root)
            _server_style_register(sched)
            second = _server_style_register(sched)
            self.assertEqual(second["migrated"], [])
            self.assertEqual(second["skipped"], [])
            self.assertEqual(second["unresolved"], [])
            self.assertEqual(second["errors"], [])
            listed = sched.list_schedules()
            for sid in _bs.BUILTIN_SCHEDULE_IDS:
                hits = [it for it in listed if it.get("id") == sid]
                self.assertEqual(len(hits), 1, f"{sid} must exist exactly once")

    def test_store_reload_keeps_builtins_and_settings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sched = _new_scheduler(root)
            _server_style_register(sched)
            # Simulate a restart: a fresh scheduler over the same store.
            reopened = _new_scheduler(root)
            _server_style_register(reopened)
            retro = _by_id(reopened, _bs.SPRINT_RETRO_SCHEDULE_ID)
            self.assertIsNotNone(retro)
            self.assertTrue(retro["enabled"], "A re-registration must not reset user-visible state")
            self.assertEqual(retro["cron"], "15 */3 * * *")


# ---------------------------------------------------------------------------
# 2. Legacy duplicate migration (upgrade path)
# ---------------------------------------------------------------------------


class TestLegacyMigrationUpgrade(unittest.TestCase):
    def test_upgrade_absorbs_known_legacy_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            _write_json(store, {"version": 1, "schedules": [
                _custom_record(
                    "sched-3aae986c8a", "Upstream Sprint Retro", "15 */3 * * *",
                    runs=[_run_rec("run-aaa1", "2026-12-20T03:15:00Z"),
                          _run_rec("run-aaa2", "2026-12-21T03:15:00Z")],
                    last_run_at="2026-12-21T03:15:00Z", last_status="ok",
                    zero_token_skips=3, triggered_runs=2,
                ),
                _custom_record(
                    "sched-119077322e", "Overnight Anti-Standstill Watchdog", "10,40 * * * *",
                    trigger_on="nonzero", check_cmd="echo stale",
                    runs=[_run_rec("run-bbb1", "2026-12-21T10:40:00Z", status="skipped_zero_token")],
                    last_run_at="2026-12-21T10:40:00Z", zero_token_skips=1,
                ),
                _custom_record(
                    "sched-067dde49c8", "Zero-Drop Task Recovery", "*/15 * * * *",
                    action_type="task_recovery",
                    runs=[_run_rec("run-ccc1", "2026-12-21T12:00:00Z", status="skipped_zero_token")],
                    last_run_at="2026-12-21T12:00:00Z",
                ),
            ]})
            sched = _new_scheduler(root)
            report = _server_style_register(sched)

            self.assertEqual(report["errors"], [])
            migrated = {(m["legacy_id"], m["target"]) for m in report["migrated"]}
            self.assertEqual(migrated, {
                ("sched-3aae986c8a", _bs.SPRINT_RETRO_SCHEDULE_ID),
                ("sched-119077322e", _bs.ANTI_STANDSTILL_SCHEDULE_ID),
                ("sched-067dde49c8", _bs.TASK_RECOVERY_SCHEDULE_ID),
            })
            ids = {it["id"] for it in _read_store(store)}
            for legacy_id in ("sched-3aae986c8a", "sched-119077322e", "sched-067dde49c8"):
                self.assertNotIn(legacy_id, ids, "legacy custom record must be removed")

            retro = _by_id(sched, _bs.SPRINT_RETRO_SCHEDULE_ID)
            run_ids = [r["run_id"] for r in retro["runs"]]
            self.assertEqual(run_ids, ["run-aaa2", "run-aaa1"], "history merged newest first")
            self.assertEqual(retro["zero_token_skips"], 3)
            self.assertEqual(retro["triggered_runs"], 2)
            self.assertTrue(retro["enabled"], "carry_enabled keeps the legacy operative choice")
            self.assertEqual(retro["last_run_at"], "2026-12-21T03:15:00Z")
            self.assertEqual(retro["last_status"], "ok")

            recovery = _by_id(sched, _bs.TASK_RECOVERY_SCHEDULE_ID)
            self.assertIn("run-ccc1", [r["run_id"] for r in recovery["runs"]])

    def test_migration_preserves_disabled_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            _write_json(store, {"version": 1, "schedules": [
                _custom_record(
                    "sched-119077322e", "Overnight Anti-Standstill Watchdog", "10,40 * * * *",
                    enabled=False,
                    runs=[_run_rec("run-ddd1", "2026-12-21T10:40:00Z")],
                    last_run_at="2026-12-21T10:40:00Z",
                ),
            ]})
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(len(report["migrated"]), 1)
            standstill = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertFalse(standstill["enabled"], "a user-disabled legacy watch stays disabled")

    def test_fresh_builtin_with_history_keeps_its_own_enabled_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            # Pre-create the built-in as "already live but disabled", with a run.
            _write_json(store, {"version": 1, "schedules": [
                dict(
                    _custom_record("x", "x", "0 0 * * *"),  # placeholder, replaced below
                    id=_bs.ANTI_STANDSTILL_SCHEDULE_ID,
                    builtin=True,
                    enabled=False,
                    cron="10,40 * * * *",
                    runs=[_run_rec("run-eee1", "2026-12-21T10:40:00Z")],
                    last_run_at="2026-12-21T10:40:00Z",
                ),
                _custom_record(
                    "sched-119077322e", "Overnight Anti-Standstill Watchdog", "10,40 * * * *",
                    enabled=True,
                    runs=[_run_rec("run-fff1", "2026-12-20T10:40:00Z")],
                    last_run_at="2026-12-20T10:40:00Z",
                ),
            ]})
            sched = _new_scheduler(root)
            _bs.register_default_builtin_schedules(sched)
            standstill = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertFalse(
                standstill["enabled"],
                "a built-in that already ran keeps its own enabled state (no carry-over)",
            )
            run_ids = [r["run_id"] for r in standstill["runs"]]
            self.assertEqual(sorted(run_ids), ["run-eee1", "run-fff1"], "history still merges")

    def test_migration_is_idempotent_and_dedupes_replayed_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            legacy = _custom_record(
                "sched-3aae986c8a", "Upstream Sprint Retro", "15 */3 * * *",
                runs=[_run_rec("run-ggg1", "2026-12-20T03:15:00Z"),
                      _run_rec("run-ggg2", "2026-12-21T03:15:00Z")],
                last_run_at="2026-12-21T03:15:00Z",
            )
            _write_json(store, {"version": 1, "schedules": [legacy]})
            sched = _new_scheduler(root)
            first = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(len(first["migrated"]), 1)
            self.assertEqual(first["migrated"][0]["merged_runs"], 2)

            # Crash replay: the legacy record is back in the store with the
            # same run ids (e.g. a store written before the delete landed).
            _write_json(store, {"version": 1, "schedules": _read_store(store) + [legacy]})
            sched2 = _new_scheduler(root)
            second = _bs.register_default_builtin_schedules(sched2)
            self.assertEqual(len(second["migrated"]), 1)
            self.assertEqual(second["migrated"][0]["merged_runs"], 0, "replayed run ids must dedupe")
            retro = _by_id(sched2, _bs.SPRINT_RETRO_SCHEDULE_ID)
            run_ids = [r["run_id"] for r in retro["runs"]]
            self.assertEqual(sorted(run_ids), ["run-ggg1", "run-ggg2"], "no duplicated history")

            # Third pass: nothing legacy left anywhere.
            sched3 = _new_scheduler(root)
            third = _bs.register_default_builtin_schedules(sched3)
            self.assertEqual(third["migrated"], [])
            self.assertEqual(third["skipped"], [])
            self.assertEqual(third["unresolved"], [])

    def test_signature_matching_for_unknown_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            _write_json(store, {"version": 1, "schedules": [
                _custom_record("sched-aaaa1111bb", "Upstream Sprint Retro", "*/180 * * * *"),
                _custom_record("sched-bbbb2222cc", "Standstill Watch (renamed)", "10,40 * * * *"),
                _custom_record("sched-cccc3333dd", "Recovery Watchdog", "*/15 * * * *"),
                _custom_record("sched-dddd4444ee", "Standup Notes", "0 9 * * *"),
                _custom_record(
                    "sched-119077322e", "Overnight Anti-Standstill (moved hours)", "0 9 * * *"
                ),
            ]})
            sched = _new_scheduler(root)
            report = _server_style_register(sched)
            targets = {m["legacy_id"]: m["target"] for m in report["migrated"]}
            self.assertEqual(targets.get("sched-aaaa1111bb"), _bs.SPRINT_RETRO_SCHEDULE_ID)
            self.assertEqual(targets.get("sched-bbbb2222cc"), _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(targets.get("sched-cccc3333dd"), _bs.TASK_RECOVERY_SCHEDULE_ID)
            self.assertEqual(targets.get("sched-119077322e"), _bs.ANTI_STANDSTILL_SCHEDULE_ID,
                             "known id + workflow name matches even on a moved cadence")
            self.assertNotIn("sched-dddd4444ee", targets, "unrelated custom schedule is untouched")
            self.assertIn("sched-dddd4444ee", {it["id"] for it in _read_store(store)})

    def test_native_action_type_is_decisive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            _write_json(store, {"version": 1, "schedules": [
                _custom_record(
                    "sched-9999zzzzyy", "My Recovery Thing", "0 1 * * *",
                    action_type="task_recovery",
                    runs=[_run_rec("run-hhh1", "2026-12-21T01:00:00Z")],
                    last_run_at="2026-12-21T01:00:00Z",
                ),
                _custom_record(
                    "sched-8888yyyyxx", "Whatever I Call It", "0 2 * * *",
                    action_type="janitor", enabled=True,
                    runs=[_run_rec("run-iii1", "2026-12-21T02:00:00Z")],
                    last_run_at="2026-12-21T02:00:00Z",
                ),
            ]})
            sched = _new_scheduler(root)
            report = _server_style_register(sched)
            targets = {m["legacy_id"]: m["target"] for m in report["migrated"]}
            self.assertEqual(targets.get("sched-9999zzzzyy"), _bs.TASK_RECOVERY_SCHEDULE_ID)
            self.assertEqual(targets.get("sched-8888yyyyxx"), _bs.JANITOR_SCHEDULE_ID)
            janitor = _by_id(sched, _bs.JANITOR_SCHEDULE_ID)
            self.assertIn("run-iii1", [r["run_id"] for r in janitor["runs"]])
            self.assertTrue(janitor["enabled"], "the live custom janitor's enabled state is carried")

    def test_unresolved_known_id_is_reported_not_guessed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            _write_json(store, {"version": 1, "schedules": [
                _custom_record("sched-3aae986c8a", "Quarterly Books", "0 9 * * *"),
            ]})
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["unresolved"], ["sched-3aae986c8a"])
            self.assertEqual(report["migrated"], [])
            self.assertEqual(report["errors"], [])
            self.assertIn("sched-3aae986c8a", {it["id"] for it in _read_store(store)},
                          "an unidentifiable known id stays put for the operator")

    def test_absorb_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sched = _new_scheduler(root)
            _bs.register_default_builtin_schedules(sched)
            with self.assertRaises(LookupError):
                sched.absorb_legacy_schedule("builtin-does-not-exist", "sched-3aae986c8a")
            with self.assertRaises(ValueError):
                sched.absorb_legacy_schedule(_bs.SPRINT_RETRO_SCHEDULE_ID, _bs.SPRINT_RETRO_SCHEDULE_ID)
            res = sched.absorb_legacy_schedule(_bs.SPRINT_RETRO_SCHEDULE_ID, "sched-absent99")
            self.assertFalse(res["removed"])
            self.assertFalse(res["legacy_found"])

    def test_sidecar_run_logs_move_with_the_migration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = root / "schedules.json"
            legacy_id = "sched-3aae986c8a"
            _write_json(store, {"version": 1, "schedules": [
                _custom_record(legacy_id, "Upstream Sprint Retro", "15 */3 * * *",
                               runs=[_run_rec("run-jjj1", "2026-12-21T03:15:00Z")],
                               last_run_at="2026-12-21T03:15:00Z"),
            ]})
            sched = _new_scheduler(root)
            logs_dir = sched.logs_dir
            legacy_logs = logs_dir / legacy_id
            builtin_logs = logs_dir / _bs.SPRINT_RETRO_SCHEDULE_ID
            legacy_logs.mkdir(parents=True, exist_ok=True)
            builtin_logs.mkdir(parents=True, exist_ok=True)
            (legacy_logs / "run-jjj1.json").write_text('{"legacy": true}', encoding="utf-8")
            (legacy_logs / "run-jjj0.json").write_text('{"older": true}', encoding="utf-8")
            (builtin_logs / "run-jjj1.json").write_text('{"builtin": true}', encoding="utf-8")

            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(len(report["migrated"]), 1)
            self.assertEqual(report["migrated"][0]["merged_runs"], 1)
            self.assertTrue((builtin_logs / "run-jjj0.json").exists(), "non-colliding log moves")
            self.assertEqual(
                (builtin_logs / "run-jjj1.json").read_text(encoding="utf-8"),
                '{"builtin": true}',
                "the built-in's copy of a same-named run wins",
            )
            self.assertFalse(legacy_logs.exists(), "the legacy log dir is removed")


# ---------------------------------------------------------------------------
# 3. Single execution per cadence
# ---------------------------------------------------------------------------


class TestSingleExecutionPerCadence(unittest.TestCase):
    def _seeded(self, root: pathlib.Path) -> _sched.CronScheduler:
        store = root / "schedules.json"
        _write_json(store, {"version": 1, "schedules": [
            _custom_record("sched-3aae986c8a", "Upstream Sprint Retro", "15 */3 * * *"),
            _custom_record("sched-119077322e", "Overnight Anti-Standstill Watchdog", "10,40 * * * *"),
            _custom_record("sched-067dde49c8", "Zero-Drop Task Recovery", "*/15 * * * *",
                           action_type="task_recovery"),
        ]})
        sched = _new_scheduler(root)
        _server_style_register(sched)
        return sched

    def test_exactly_one_schedule_remains_per_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seeded(root)
            items = _read_store(root / "schedules.json")
            customs = [it for it in items if not it.get("builtin")]
            self.assertEqual(customs, [], "no custom duplicates may survive the migration")
            for cron, sid in (
                ("15 */3 * * *", _bs.SPRINT_RETRO_SCHEDULE_ID),
                ("10,40 * * * *", _bs.ANTI_STANDSTILL_SCHEDULE_ID),
                ("*/15 * * * *", _bs.TASK_RECOVERY_SCHEDULE_ID),
            ):
                hits = [it["id"] for it in items if it.get("cron") == cron]
                self.assertEqual(hits, [sid], f"exactly one {cron} schedule must remain")

    def test_tick_fires_each_cadence_once_after_migration(self) -> None:
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sched = self._seeded(root)
            empty_home = root / "empty-home"
            empty_home.mkdir()
            saved = {
                k: os.environ.get(k)
                for k in ("HOME", "USERPROFILE", "APPDATA", "WOLFEDEN_DIR", "ANTI_STANDSTILL_API_BASE")
            }
            os.environ["HOME"] = str(empty_home)
            os.environ["USERPROFILE"] = str(empty_home)
            # The probe subprocess reads APPDATA for the router transcript tree;
            # point it at a nonexistent path so the tick stays hermetic.
            os.environ["APPDATA"] = str(empty_home / "_no_appdata")
            os.environ["WOLFEDEN_DIR"] = str(WOLFEDEN_DIR)
            os.environ["ANTI_STANDSTILL_API_BASE"] = ""
            try:
                # 03:15 — retro (15 */3) and recovery (*/15) are due; the
                # standstill watch (10,40) and janitor (15 */6) are not.
                fired = sched.tick(now=datetime.datetime(2026, 12, 21, 3, 15), async_dispatch=False)
                self.assertEqual(set(fired), {_bs.SPRINT_RETRO_SCHEDULE_ID, _bs.TASK_RECOVERY_SCHEDULE_ID})
                retro = _by_id(sched, _bs.SPRINT_RETRO_SCHEDULE_ID)
                self.assertEqual(len(retro["runs"]), 1, "the retro fires exactly once per due tick")
                self.assertEqual(retro["runs"][0]["status"], "ok")

                # 10:40 — only the standstill watch is due. Its native probe
                # finds no fleet files in the empty home: zero-token skip.
                fired = sched.tick(now=datetime.datetime(2026, 12, 21, 10, 40), async_dispatch=False)
                self.assertEqual(fired, [_bs.ANTI_STANDSTILL_SCHEDULE_ID])
                standstill = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
                self.assertEqual(standstill["runs"][0]["status"], "skipped_zero_token")
                self.assertEqual(standstill["zero_token_skips"], 1)
                # The retro must not fire again at this minute.
                retro = _by_id(sched, _bs.SPRINT_RETRO_SCHEDULE_ID)
                self.assertEqual(len(retro["runs"]), 1)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


# ---------------------------------------------------------------------------
# 4. Anti-standstill native zero-token probe
# ---------------------------------------------------------------------------


def _iso_ago(age_s: float) -> str:
    dt = datetime.datetime.fromtimestamp(time.time() - age_s, tz=datetime.timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _touch(p: pathlib.Path, age_s: float) -> None:
    """Create ``p`` (with parents) whose content and mtime reflect ``age_s`` ago.

    For Claude ``.jsonl`` transcripts and howl ``*.events.jsonl`` files, writes
    a genuine turn event carrying the matching timestamp so content-aware
    probes (wp-4y0.52) see the intended event age.
    """
    p.parent.mkdir(parents=True, exist_ok=True)
    ts_iso = _iso_ago(age_s)
    name = p.name
    if name.endswith(".events.jsonl"):
        content = json.dumps({"type": "assistant", "timestamp": ts_iso}) + "\n"
    elif name == "transcript.jsonl" and ".system_generated" in p.parts:
        content = json.dumps({"type": "PLANNER_RESPONSE", "created_at": ts_iso}) + "\n"
    elif name.endswith(".jsonl") and ".codex" not in p.parts and "custom-codex" not in p.parts:
        content = json.dumps({"type": "assistant", "timestamp": ts_iso}) + "\n"
    else:
        content = "{}"
    p.write_text(content, encoding="utf-8", newline="\n")
    ts = time.time() - age_s
    os.utime(p, (ts, ts))


class TestAntiStandstillProbe(unittest.TestCase):
    def test_probe_ignores_fresh_server_state_when_agent_activity_is_stale(self) -> None:
        """wp-bl9.11 regression: telemetry/task-drop writes must not mask a standstill.

        The pre-fix probe took the newest mtime across ``~/.wolfepack/*`` too,
        so the server's own telemetry and task-drop writes kept every tick at
        ``skipped_zero_token`` through a real 18h standstill.
        """
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            # Fresh server-side state — the exact files that poisoned the old probe.
            _touch(home / ".wolfepack" / "scaling-telemetry.jsonl", 60)
            _touch(home / ".wolfepack" / "task-intake.jsonl", 60)
            _touch(home / ".wolfepack" / "task-drops-ledger.jsonl", 60)
            _touch(home / ".wolfepack" / "task-drops-summary.jsonl", 60)
            # Stale agent transcripts: newest write is past the quiet window.
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 18 * 3600)
            _touch(home / ".claude" / "projects" / "proj-b" / "sess-2.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            rc, out = _run_probe(check, home)
            self.assertEqual(rc, 1, "fresh telemetry must not mask a real standstill")
            self.assertIn("standstill probe", out)
            self.assertIn("5.0h ago", out, "diagnostic must report the newest transcript age")

    def test_probe_skips_when_agent_activity_is_fresh(self) -> None:
        """Genuine active work: a recent transcript write keeps the healthy zero-token skip."""
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _touch(home / ".wolfepack" / "scaling-telemetry.jsonl", 60)
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl", 120)
            rc, out = _run_probe(check, home)
            self.assertEqual(rc, 0, "an active fleet must record the healthy zero-token skip")
            self.assertEqual(out, "", "a clean skip stays silent")

            # The newest write alone decides: everything stale -> exit 1.
            stale_age = _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600
            sess = home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl"
            _touch(sess, stale_age)
            self.assertEqual(_run_probe(check, home)[0], 1)

    def test_probe_counts_router_profile_transcripts(self) -> None:
        """Router-driven installs keep transcripts under the profile tree, not ~/.claude.

        Mirrors ``server._claude_projects_roots``: both ``profiles/<x>/projects``
        and ``profiles/<x>/<y>/projects`` depths must count as agent activity,
        or the fixed probe would false-fire on exactly the installs the fleet
        runs (claude-code-router profiles).
        """
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            # Windows-style APPDATA router tree at the deeper profiles/<x>/<y>/projects depth.
            appdata = home / "_appdata"
            _touch(appdata / "claude-code-router" / "profiles" / "claude-code" / "claude"
                   / "projects" / "proj-x" / "sess-9.jsonl", 300)
            self.assertEqual(_run_probe(check, home, appdata=str(appdata))[0], 0)
            # Home-relative router root at the profiles/<x>/projects depth.
            with tempfile.TemporaryDirectory() as td2:
                home2 = pathlib.Path(td2)
                _touch(home2 / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                       _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
                _touch(home2 / ".claude-code-router" / "profiles" / "p1" / "projects"
                       / "proj-y" / "sess-8.jsonl", 600)
                self.assertEqual(_run_probe(check, home2)[0], 0)

    def test_probe_honors_projects_dirs_env(self) -> None:
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            extra = pathlib.Path(td) / "extra-roots"
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            _touch(extra / "proj-z" / "sess-7.jsonl", 300)
            # Without the env var the default root is stale -> standstill.
            self.assertEqual(_run_probe(check, home)[0], 1)
            # With it, the added transcript root counts -> healthy skip.
            rc, _ = _run_probe(check, home, projects_dirs=str(extra))
            self.assertEqual(rc, 0)

    def test_probe_ignores_non_transcript_files(self) -> None:
        """Only session transcripts (``*.jsonl``) are activity; stray files are not."""
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _touch(home / ".claude" / "projects" / "proj-a" / "notes.md", 60)
            _touch(home / ".claude" / "projects" / "proj-a" / "settings.json", 60)
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            self.assertEqual(_run_probe(check, home)[0], 1)

    def test_probe_failopen_on_missing_or_empty_roots(self) -> None:
        """A fresh install with no fleet state stays quiet (established contract)."""
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(_run_probe(check, pathlib.Path(td))[0], 0)
        with tempfile.TemporaryDirectory() as td:
            empty_home = pathlib.Path(td)
            (empty_home / ".claude" / "projects").mkdir(parents=True)
            self.assertEqual(_run_probe(check, empty_home)[0], 0)
        # A directory named like a transcript is not activity (the is_file filter).
        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td)
            (fake_home / ".claude" / "projects" / "proj-a" / "dir.jsonl").mkdir(parents=True)
            self.assertEqual(_run_probe(check, fake_home)[0], 0)

    def test_probe_counts_fresh_codex_rollout_session(self) -> None:
        """wp-bl9.12: an active Codex session keeps the healthy zero-token skip.

        Codex writes date-nested rollout transcripts under
        ``${CODEX_HOME:-~/.codex}/sessions`` (mirroring ``server.CODEX_SESSIONS_DIR``).
        The wp-bl9.11 Claude-only probe never saw them and false-fired on a
        genuinely active Codex fleet. Codex telemetry outside ``sessions``
        (``log/``, ``history.jsonl``) must never count.
        """
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            # Codex telemetry outside sessions never counts as activity.
            _touch(home / ".codex" / "log" / "codex-tui.log", 60)
            _touch(home / ".codex" / "history.jsonl", 60)
            # Stale rollout -> the standstill is still detected.
            _touch(home / ".codex" / "sessions" / "2026" / "12" / "24" / "rollout-old.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 600)
            self.assertEqual(_run_probe(check, home)[0], 1)
            # Fresh rollout -> healthy skip restored.
            _touch(home / ".codex" / "sessions" / "2026" / "12" / "25" / "rollout-new.jsonl", 120)
            self.assertEqual(_run_probe(check, home)[0], 0)

    def test_probe_honors_codex_home_env(self) -> None:
        """``CODEX_HOME`` redirects the sessions root (howl/sync-skills convention)."""
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            # The default ~/.codex holds nothing; without the env var -> standstill.
            self.assertEqual(_run_probe(check, home)[0], 1)
            custom = pathlib.Path(td) / "custom-codex"
            _touch(custom / "sessions" / "2026" / "12" / "25" / "rollout-c.jsonl", 300)
            rc, _ = _run_probe(check, home, extra_env={"CODEX_HOME": str(custom)})
            self.assertEqual(rc, 0, "the CODEX_HOME sessions tree must count")

    def test_probe_counts_fresh_antigravity_transcript(self) -> None:
        """wp-bl9.12: both Antigravity brain roots (desktop + CLI/harness) count.

        Mirrors ``antigravity_store``: each conversation's
        ``.system_generated/logs/transcript.jsonl`` under
        ``~/.gemini/antigravity/brain`` (desktop) and
        ``~/.gemini/antigravity-cli/brain`` (CLI/harness) is genuine activity;
        other files in a conversation dir are not.
        """
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        for brain in ((".gemini", "antigravity", "brain"), (".gemini", "antigravity-cli", "brain")):
            with tempfile.TemporaryDirectory() as td:
                home = pathlib.Path(td)
                _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                       _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
                _touch(home.joinpath(*brain) / "conv-1" / ".system_generated" / "logs"
                       / "transcript.jsonl", 300)
                self.assertEqual(_run_probe(check, home)[0], 0,
                                 f"a fresh Antigravity transcript under {brain} must count")
        # Non-transcript files in the brain tree are not session activity.
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            _touch(home / ".gemini" / "antigravity-cli" / "brain" / "conv-1"
                   / ".system_generated" / "logs" / "other.log", 60)
            _touch(home / ".gemini" / "antigravity-cli" / "brain" / "conv-1"
                   / "artifacts" / "out.bin", 60)
            self.assertEqual(_run_probe(check, home)[0], 1,
                             "brain files outside the transcript path must not count")

    def test_probe_counts_fresh_harness_run_events(self) -> None:
        """wp-bl9.12: howl/harness run events keep the skip across every documented channel.

        Mirrors howl's runs-dir resolution (``internal/config``):
        ``WOLFE_PACK_RUNS_DIR`` -> ``${CLAUDE_HOME:-~/.claude}/packrun-runs``
        -> the repo runs dir, which the probe also reaches cwd-relative
        (the server's cwd is ``<repo>/packages/wolfeden`` under ``howl den``,
        or the repo root when launched from there). Only ``*.events.jsonl``
        counts — ``.meta.json`` and other run-dir files are not activity.
        """
        if shutil.which("python") is None:
            self.skipTest("python not on PATH (the probe runs via a shell)")
        check = _bs.ANTI_STANDSTILL_CHECK_CMD

        def _stale_home(home: pathlib.Path) -> None:
            _touch(home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)

        # Channel 1: WOLFE_PACK_RUNS_DIR.
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _stale_home(home)
            runs = pathlib.Path(td) / "howl-runs"
            _touch(runs / "run-1.events.jsonl", 300)
            self.assertEqual(_run_probe(check, home)[0], 1)
            rc, _ = _run_probe(check, home, extra_env={"WOLFE_PACK_RUNS_DIR": str(runs)})
            self.assertEqual(rc, 0, "WOLFE_PACK_RUNS_DIR events must count")
        # Channel 2: ~/.claude/packrun-runs (legacy fallback).
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _stale_home(home)
            _touch(home / ".claude" / "packrun-runs" / "run-2.events.jsonl", 300)
            self.assertEqual(_run_probe(check, home)[0], 0)
        # Channel 2b: CLAUDE_HOME redirects the fallback root.
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _stale_home(home)
            alt = pathlib.Path(td) / "alt-claude"
            _touch(alt / "packrun-runs" / "run-3.events.jsonl", 300)
            rc, _ = _run_probe(check, home, extra_env={"CLAUDE_HOME": str(alt)})
            self.assertEqual(rc, 0, "CLAUDE_HOME/packrun-runs events must count")
        # Channel 3a: server cwd at the repo root -> <cwd>/packages/packrun/runs.
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            home.mkdir()
            _stale_home(home)
            repo = pathlib.Path(td) / "repo"
            _touch(repo / "packages" / "packrun" / "runs" / "run-4.events.jsonl", 300)
            rc, _ = _run_probe(check, home, cwd=repo)
            self.assertEqual(rc, 0, "repo-root cwd channel must count")
        # Channel 3b: server cwd at packages/wolfeden -> <cwd>/../packrun/runs.
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            home.mkdir()
            _stale_home(home)
            repo = pathlib.Path(td) / "repo"
            wolfeden = repo / "packages" / "wolfeden"
            wolfeden.mkdir(parents=True)
            _touch(repo / "packages" / "packrun" / "runs" / "run-5.events.jsonl", 300)
            rc, _ = _run_probe(check, home, cwd=wolfeden)
            self.assertEqual(rc, 0, "wolfeden cwd channel must count")
        # Non-event files in a runs dir are not activity.
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            _stale_home(home)
            runs = pathlib.Path(td) / "howl-runs"
            _touch(runs / "run-6.meta.json", 60)
            _touch(runs / "notes.txt", 60)
            self.assertEqual(_run_probe(check, home)[0], 1)

    def test_probe_stat_race_is_guarded(self) -> None:
        """wp-bl9.12: a janitor unlink mid-scan must not crash the probe or mask a standstill.

        The janitor's prune phases unlink old run logs/checkpoints/artifacts
        while the probe globs, so ``p.stat()`` can hit a vanished file. An
        unguarded stat died with a traceback — a non-zero exit that woke a
        Pup on a healthy idle fleet (false fire). Executed in-process with
        ``Path.stat``/``Path.is_file`` patched for one doomed transcript to
        make the race deterministic (pathlib's glob itself never stats, so
        the patch only intercepts the probe's own calls).
        """
        body = _bs.ANTI_STANDSTILL_CHECK_CMD[len('python -c "'):-1]
        code = compile(body, "<probe>", "exec")

        def _exec(home: pathlib.Path, doomed: pathlib.Path) -> tuple[int, str]:
            real_is_file = pathlib.Path.is_file
            real_stat = pathlib.Path.stat

            def is_file(self: pathlib.Path) -> bool:
                # is_file saw the file before the janitor's unlink landed.
                if self == doomed:
                    return True
                return real_is_file(self)

            def stat(self: pathlib.Path, *a, **k):
                if self == doomed:
                    raise FileNotFoundError(2, "No such file or directory", str(self))
                return real_stat(self, *a, **k)

            buf = io.StringIO()
            exit_code: int | None = None
            with mock.patch.object(pathlib.Path, "home", return_value=home), \
                    mock.patch.object(pathlib.Path, "is_file", is_file), \
                    mock.patch.object(pathlib.Path, "stat", stat), \
                    mock.patch.object(pathlib.Path, "cwd", return_value=home / "_no_cwd"), \
                    mock.patch.dict(os.environ, {"ANTI_STANDSTILL_API_BASE": ""}, clear=True), \
                    contextlib.redirect_stdout(buf):
                try:
                    exec(code, {"__name__": "__probe__"})  # noqa: S102 - probe body under test
                except SystemExit as exc:
                    exit_code = int(exc.code or 0)
            self.assertIsNotNone(exit_code, "the probe must exit via sys.exit, not a traceback")
            return exit_code, buf.getvalue().strip()

        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            doomed = home / ".claude" / "projects" / "proj-r" / "sess-race.jsonl"
            _touch(doomed, _bs.ANTI_STANDSTILL_QUIET_SECONDS + 600)
            # Scenario A: the raced file vanishes, but another stale transcript
            # remains -> the standstill is still detected (no crash, no mask).
            _touch(home / ".claude" / "projects" / "proj-r" / "sess-old.jsonl",
                   _bs.ANTI_STANDSTILL_QUIET_SECONDS + 3600)
            rc, out = _exec(home, doomed)
            self.assertEqual(rc, 1, "a vanished file must not mask a real standstill")
            self.assertIn("standstill probe", out)
            self.assertIn("5.0h ago", out)
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            doomed = home / ".claude" / "projects" / "proj-r" / "sess-race.jsonl"
            _touch(doomed, 600)
            # Scenario B: the raced file vanishes while a fresh Codex rollout
            # exists -> the healthy zero-token skip is preserved.
            _touch(home / ".codex" / "sessions" / "2026" / "12" / "25" / "rollout-new.jsonl", 120)
            rc, out = _exec(home, doomed)
            self.assertEqual(rc, 0, "the stat race must not break the healthy skip")
            self.assertEqual(out, "")
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            doomed = home / ".claude" / "projects" / "proj-r" / "sess-race.jsonl"
            _touch(doomed, 60)
            # Scenario C: every file vanished mid-scan -> fail-open quiet.
            rc, out = _exec(home, doomed)
            self.assertEqual(rc, 0)
            self.assertEqual(out, "")

    def test_probe_is_single_line_portable_and_general(self) -> None:
        check = _bs.ANTI_STANDSTILL_CHECK_CMD
        self.assertNotIn("\n", check, "multi-line probes break cmd.exe")
        self.assertEqual(check.count('"'), 2, "exactly one quoted -c argument")
        self.assertIn("14400", check)
        self.assertIn("anti_standstill_probe", check)
        for pat in _FORBIDDEN_DEFAULT_PATTERNS:
            self.assertIsNone(pat.search(check), f"probe must not contain {pat.pattern!r}")
        # wp-bl9.11: neither launcher nor probe module scans the poisoned server-state root.
        self.assertNotIn(".wolfepack", check)
        probe_src = (WOLFEDEN_DIR / "anti_standstill_probe.py").read_text(encoding="utf-8")
        self.assertNotIn("'.wolfepack'", probe_src)
        self.assertNotIn('".wolfepack"', probe_src)
        # wp-bl9.12: provider-neutral coverage lives in anti_standstill_probe.py.
        for marker in (".claude", ".codex", "CODEX_HOME", "gemini", "antigravity",
                       "WOLFE_PACK_RUNS_DIR", "CLAUDE_HOME", "packrun-runs",
                       "*.events.jsonl", "bridge-session"):
            self.assertIn(marker, probe_src, f"probe module must cover {marker!r}")
        # The launcher body must be valid Python (it is a `python -c` one-liner).
        body = check[len('python -c "'):-1]
        compile(body, "<probe>", "exec")

    def test_probe_window_matches_prompt_text(self) -> None:
        self.assertEqual(_bs.ANTI_STANDSTILL_QUIET_SECONDS, 14_400)
        self.assertIn("14400", _bs.ANTI_STANDSTILL_CHECK_CMD)
        self.assertIn("4 hours", _bs.ANTI_STANDSTILL_PROMPT)
        # The fired Pup sees the probe's staleness diagnostic through this marker.
        self.assertIn("{check_output}", _bs.ANTI_STANDSTILL_PROMPT)

    def test_stale_constants_freeze_the_pre_fix_defaults(self) -> None:
        """The refresh guard only ever matches the frozen old values verbatim."""
        # Generation 1 (pre-wp-bl9.11): the telemetry-poisoned broad scan.
        self.assertIn("'.wolfepack'", _bs.ANTI_STANDSTILL_CHECK_CMD_STALE)
        self.assertIn("*/*", _bs.ANTI_STANDSTILL_CHECK_CMD_STALE)
        self.assertNotIn("{check_output}", _bs.ANTI_STANDSTILL_PROMPT_STALE)
        self.assertIn("no fleet file activity", _bs.ANTI_STANDSTILL_PROMPT_STALE)
        self.assertNotIn(_bs.ANTI_STANDSTILL_CHECK_CMD, _bs.ANTI_STANDSTILL_CHECK_CMD_STALE)
        # Generation 2 (wp-bl9.11): Claude-only transcripts, unguarded stat.
        # Frozen verbatim so live installs migrate; the frozen value stays a
        # valid one-liner and must never grow provider coverage (that is the
        # new default's job, not the frozen generation's).
        prev = _bs.ANTI_STANDSTILL_CHECK_CMD_PREVIOUS
        self.assertIn("'.claude'", prev)
        self.assertIn("claude-code-router", prev)
        self.assertNotIn("codex", prev.lower())
        self.assertNotIn("gemini", prev)
        self.assertNotIn("_safe", prev, "the wp-bl9.11 probe had no stat-race guard")
        self.assertEqual(prev.count('"'), 2)
        self.assertNotIn("\n", prev)
        compile(prev[len('python -c "'):-1], "<probe-previous>", "exec")
        self.assertIn("no agent transcript", _bs.ANTI_STANDSTILL_PROMPT_PREVIOUS)
        self.assertNotIn(_bs.ANTI_STANDSTILL_CHECK_CMD, prev)
        # The three generations are distinct frozen values.
        self.assertNotEqual(_bs.ANTI_STANDSTILL_CHECK_CMD_STALE, prev)
        v3 = _bs.ANTI_STANDSTILL_CHECK_CMD_V3
        self.assertIn("_safe", v3)
        self.assertIn("CODEX_HOME", v3)
        self.assertEqual(v3.count('"'), 2)
        self.assertNotIn("\n", v3)
        compile(v3[len('python -c "'):-1], "<probe-v3>", "exec")
        self.assertNotEqual(_bs.ANTI_STANDSTILL_CHECK_CMD, v3)
        self.assertNotEqual(prev, v3)
        self.assertNotEqual(_bs.ANTI_STANDSTILL_CHECK_CMD_STALE, v3)
        self.assertIn("no agent activity", _bs.ANTI_STANDSTILL_PROMPT_V3)
        self.assertNotEqual(_bs.ANTI_STANDSTILL_PROMPT, _bs.ANTI_STANDSTILL_PROMPT_V3)


class TestDenSlaBuiltinDefaults(unittest.TestCase):
    """wp-4y0.55: the Den Lead SLA launcher, prompt sync and hermetic smoke."""

    def test_den_sla_launcher_is_single_line_portable_and_general(self) -> None:
        check = _bs.DEN_SLA_CHECK_CMD
        self.assertNotIn("\n", check, "multi-line probes break cmd.exe")
        self.assertEqual(check.count('"'), 2, "exactly one quoted -c argument")
        self.assertIn("den_sla_watchdog", check)
        for pat in _FORBIDDEN_DEFAULT_PATTERNS:
            self.assertIsNone(pat.search(check), f"probe must not contain {pat.pattern!r}")
        # The launcher body must be valid Python (it is a `python -c` one-liner).
        body = check[len('python -c "'):-1]
        compile(body, "<den-sla-probe>", "exec")

    def test_den_sla_prompt_and_windows_stay_in_sync(self) -> None:
        self.assertEqual(_bs.DEN_SLA_P0_IDLE_MIN, _dsl.DEFAULT_P0_IDLE_MIN)
        self.assertEqual(_bs.DEN_SLA_P0_IDLE_MIN, 30)
        self.assertIn("30 minutes", _bs.DEN_SLA_PROMPT)
        # The fired Den Lead sees the probe's diagnostic through this marker.
        self.assertIn("{check_output}", _bs.DEN_SLA_PROMPT)
        for phrase in ("P0", "Lead Alpha", "Bridge memo"):
            self.assertIn(phrase, _bs.DEN_SLA_PROMPT)

    def test_den_sla_check_cmd_smoke_is_clean_under_a_fresh_home(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            rc, out = _run_probe(_bs.DEN_SLA_CHECK_CMD, home)
            self.assertEqual(rc, 0, out)
            self.assertEqual(out.strip(), "")


# ---------------------------------------------------------------------------
# 4b. Stale-default refresh (wp-bl9.11 / wp-bl9.12 rollout)
# ---------------------------------------------------------------------------


class TestStaleDefaultRefresh(unittest.TestCase):
    """Existing built-ins carrying a frozen previous-generation probe/prompt are refreshed.

    ``ensure_builtin_schedule`` never touches an existing record, so without
    this reconciliation every install created before the current probe fix
    would keep running an old generation (telemetry-poisoned, then
    Claude-only) forever. Two generations are frozen verbatim; the refresh
    matches them exactly only — user edits and custom schedules are never
    overwritten.
    """

    def _seed_builtin(self, root: pathlib.Path, *, check_cmd: str, prompt: str,
                      enabled: bool = True) -> None:
        rec = {
            "id": _bs.ANTI_STANDSTILL_SCHEDULE_ID,
            "name": _bs.ANTI_STANDSTILL_SCHEDULE_NAME,
            "cron": "10,40 * * * *",
            "enabled": enabled,
            "builtin": True,
            "cwd": "",
            "check_cmd": check_cmd,
            "trigger_on": "nonzero",
            "action_type": "run_pup",
            "model": "deepseek",
            "prompt": prompt,
            "action_cmd": "",
            "target_session_id": "",
            "timeout_sec": 45,
            "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-20T00:00:00Z",
            "last_run_at": None,
            "last_status": None,
            "last_summary": "",
            "last_minute_key": "",
            "zero_token_skips": 7,
            "triggered_runs": 0,
            "runs": [],
        }
        _write_json(root / "schedules.json", [rec])

    def test_stale_probe_and_prompt_are_refreshed_to_current_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_builtin(root, check_cmd=_bs.ANTI_STANDSTILL_CHECK_CMD_STALE,
                               prompt=_bs.ANTI_STANDSTILL_PROMPT_STALE, enabled=False)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["errors"], [])
            self.assertEqual(
                report["refreshed"],
                [{"id": _bs.ANTI_STANDSTILL_SCHEDULE_ID, "fields": ["check_cmd", "prompt"]}],
            )
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["check_cmd"], _bs.ANTI_STANDSTILL_CHECK_CMD)
            self.assertEqual(rec["prompt"], _bs.ANTI_STANDSTILL_PROMPT)
            # Nothing else about the record changes: the enabled choice, the
            # cadence and the counters all survive the refresh.
            self.assertFalse(rec["enabled"], "a user-disabled built-in stays disabled")
            self.assertEqual(rec["cron"], "10,40 * * * *")
            self.assertEqual(rec["zero_token_skips"], 7)
            self.assertTrue(rec["builtin"])

            # Idempotent: re-running the registration is a no-op.
            report2 = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report2["refreshed"], [])
            self.assertEqual(report2["errors"], [])

    def test_user_edited_builtin_is_never_refreshed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            custom_cmd = "python -c \"import sys; sys.exit(0)\""
            custom_prompt = "My own standstill watch prompt."
            self._seed_builtin(root, check_cmd=custom_cmd, prompt=custom_prompt)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["refreshed"], [], "a user-edited built-in is left alone")
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(rec["check_cmd"], custom_cmd)
            self.assertEqual(rec["prompt"], custom_prompt)

    def test_mixed_staleness_refreshes_only_the_stale_field(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Probe already current (manually fixed), prompt still the old one.
            self._seed_builtin(root, check_cmd=_bs.ANTI_STANDSTILL_CHECK_CMD,
                               prompt=_bs.ANTI_STANDSTILL_PROMPT_STALE)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(
                report["refreshed"],
                [{"id": _bs.ANTI_STANDSTILL_SCHEDULE_ID, "fields": ["prompt"]}],
            )
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(rec["check_cmd"], _bs.ANTI_STANDSTILL_CHECK_CMD)
            self.assertEqual(rec["prompt"], _bs.ANTI_STANDSTILL_PROMPT)

    def test_previous_generation_probe_and_prompt_are_refreshed(self) -> None:
        """wp-bl9.12: an install that received the wp-bl9.11 probe migrates in place."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_builtin(root, check_cmd=_bs.ANTI_STANDSTILL_CHECK_CMD_PREVIOUS,
                               prompt=_bs.ANTI_STANDSTILL_PROMPT_PREVIOUS, enabled=False)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["errors"], [])
            self.assertEqual(
                report["refreshed"],
                [{"id": _bs.ANTI_STANDSTILL_SCHEDULE_ID, "fields": ["check_cmd", "prompt"]}],
            )
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(rec["check_cmd"], _bs.ANTI_STANDSTILL_CHECK_CMD)
            self.assertEqual(rec["prompt"], _bs.ANTI_STANDSTILL_PROMPT)
            self.assertFalse(rec["enabled"], "a user-disabled built-in stays disabled")
            self.assertEqual(rec["zero_token_skips"], 7)
            # Idempotent: re-running the registration is a no-op.
            self.assertEqual(_bs.register_default_builtin_schedules(sched)["refreshed"], [])

    def test_two_generation_mixed_staleness_refreshes_both_fields(self) -> None:
        """check_cmd frozen at generation 1, prompt at generation 2: both refresh."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_builtin(root, check_cmd=_bs.ANTI_STANDSTILL_CHECK_CMD_STALE,
                               prompt=_bs.ANTI_STANDSTILL_PROMPT_PREVIOUS)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["errors"], [])
            self.assertEqual(
                report["refreshed"],
                [{"id": _bs.ANTI_STANDSTILL_SCHEDULE_ID, "fields": ["check_cmd", "prompt"]}],
            )
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(rec["check_cmd"], _bs.ANTI_STANDSTILL_CHECK_CMD)
            self.assertEqual(rec["prompt"], _bs.ANTI_STANDSTILL_PROMPT)

    def test_near_miss_previous_values_are_never_refreshed(self) -> None:
        """A user edit one character away from a frozen probe is left alone."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            near_cmd = _bs.ANTI_STANDSTILL_CHECK_CMD_PREVIOUS.replace("14400", "14401")
            near_prompt = _bs.ANTI_STANDSTILL_PROMPT_PREVIOUS.replace("4 hours", "5 hours")
            self._seed_builtin(root, check_cmd=near_cmd, prompt=near_prompt)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["refreshed"], [], "only verbatim matches refresh")
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(rec["check_cmd"], near_cmd)
            self.assertEqual(rec["prompt"], near_prompt)

    def test_custom_schedule_carrying_previous_probe_is_untouched(self) -> None:
        """Refresh only ever touches the built-in record, never a custom schedule."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # The built-in itself is already current; a *custom* schedule that
            # happens to carry the same probe text must keep it verbatim.
            self._seed_builtin(root, check_cmd=_bs.ANTI_STANDSTILL_CHECK_CMD,
                               prompt=_bs.ANTI_STANDSTILL_PROMPT)
            custom = _custom_record(
                "sched-custom99", "nightly audit", "0 3 * * *",
                check_cmd=_bs.ANTI_STANDSTILL_CHECK_CMD_PREVIOUS,
            )
            custom["prompt"] = _bs.ANTI_STANDSTILL_PROMPT_PREVIOUS
            recs = _seeded_recs(root / "schedules.json")
            recs.append(custom)
            _write_json(root / "schedules.json", recs)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["refreshed"], [])
            # Nothing changed, so the store keeps the seeded shape; read it
            # tolerantly (bare list or {"schedules": [...]}).
            stored = {it["id"]: it for it in _seeded_recs(root / "schedules.json")}
            self.assertIn("sched-custom99", stored, "the custom record must survive")
            self.assertEqual(stored["sched-custom99"]["check_cmd"],
                             _bs.ANTI_STANDSTILL_CHECK_CMD_PREVIOUS)
            self.assertEqual(stored["sched-custom99"]["prompt"],
                             _bs.ANTI_STANDSTILL_PROMPT_PREVIOUS)

    def test_v3_generation_probe_and_prompt_are_refreshed(self) -> None:
        """wp-4y0.52: an install running the wp-bl9.12 raw-mtime probe upgrades cleanly."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_builtin(root, check_cmd=_bs.ANTI_STANDSTILL_CHECK_CMD_V3,
                               prompt=_bs.ANTI_STANDSTILL_PROMPT_V3, enabled=False)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["errors"], [])
            self.assertEqual(
                report["refreshed"],
                [{"id": _bs.ANTI_STANDSTILL_SCHEDULE_ID, "fields": ["check_cmd", "prompt"]}],
            )
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(rec["check_cmd"], _bs.ANTI_STANDSTILL_CHECK_CMD)
            self.assertEqual(rec["prompt"], _bs.ANTI_STANDSTILL_PROMPT)
            self.assertFalse(rec["enabled"], "a user-disabled built-in stays disabled")
            self.assertEqual(rec["zero_token_skips"], 7)
            self.assertEqual(_bs.register_default_builtin_schedules(sched)["refreshed"], [])

    def test_fresh_install_registers_current_defaults_without_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sched = _new_scheduler(root)
            report = _bs.register_default_builtin_schedules(sched)
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["refreshed"], [])
            rec = _by_id(sched, _bs.ANTI_STANDSTILL_SCHEDULE_ID)
            self.assertEqual(rec["check_cmd"], _bs.ANTI_STANDSTILL_CHECK_CMD)
            self.assertEqual(rec["prompt"], _bs.ANTI_STANDSTILL_PROMPT)


# ---------------------------------------------------------------------------
# 5. Defaults are general + ids stay in sync
# ---------------------------------------------------------------------------


class TestDefaultsAreGeneral(unittest.TestCase):
    def test_no_personal_paths_or_identities_in_defaults(self) -> None:
        for sid, defaults in _bs._BUILTIN_DEFAULT_PAIRS:
            for key, value in defaults.items():
                if not isinstance(value, str):
                    continue
                for pat in _FORBIDDEN_DEFAULT_PATTERNS:
                    self.assertIsNone(
                        pat.search(value),
                        f"{sid}.{key} must not contain {pat.pattern!r}: {value!r}",
                    )

    def test_ids_match_their_source_modules(self) -> None:
        self.assertEqual(_bs.TASK_RECOVERY_SCHEDULE_ID, _tr_mod.TASK_RECOVERY_SCHEDULE_ID)
        self.assertEqual(_bs.JANITOR_SCHEDULE_ID, _jan_mod.JANITOR_SCHEDULE_ID)
        self.assertEqual(_bs.TASK_RECOVERY_SCHEDULE_ID, "builtin-task-recovery")
        self.assertEqual(_bs.JANITOR_SCHEDULE_ID, "builtin-janitor")
        self.assertEqual(_bs.DEN_SLA_SCHEDULE_ID, "builtin-den-sla")
        self.assertEqual(_bs.DEN_SLA_TARGET_SESSION_ID, "den")


# ---------------------------------------------------------------------------
# 6. Server wiring
# ---------------------------------------------------------------------------


class TestServerWiring(unittest.TestCase):
    def test_get_cron_scheduler_registers_builtins_after_existing_ensures(self) -> None:
        text = SERVER_PY.read_text(encoding="utf-8")
        self.assertIn("import builtin_schedules as _builtin_schedules", text)
        start = text.index("def _get_cron_scheduler(")
        end = text.index("\ndef ", start + 1)
        body = text[start:end]
        self.assertIn("register_default_builtin_schedules(_CRON_SCHEDULER)", body)
        self.assertGreater(
            body.index("register_default_builtin_schedules"),
            body.index("ensure_task_recovery_schedule"),
            "the legacy reconciliation must run after the owned built-ins exist",
        )
        self.assertGreater(
            body.index("register_default_builtin_schedules"),
            body.index("ensure_janitor_schedule"),
        )

    def test_den_sentinel_wiring_stays_thin(self) -> None:
        """wp-4y0.55: the ``den`` sentinel resolves at fire time, inline only."""
        text = SERVER_PY.read_text(encoding="utf-8")
        start = text.index("def _run_scheduled_action(")
        end = text.index("\ndef ", start + 1)
        body = text[start:end]
        self.assertIn('"den", "#den"', body)
        self.assertIn("_find_live_den_lead_seat()", body)
        self.assertIn("Skipped: no live #den thread yet", body)
        # The scheduler-side validator passes the sentinel through untouched.
        vstart = text.index("def _resolve_schedule_target_session_id(")
        vend = text.index("\ndef ", vstart + 1)
        self.assertIn('"den", "#den"', text[vstart:vend])


# ---------------------------------------------------------------------------
# 7. Living Guide artifacts
# ---------------------------------------------------------------------------


class TestLivingGuideArtifacts(unittest.TestCase):
    def test_glossary_parses_new_terms(self) -> None:
        _gc.clear_guide_content_cache()
        content = _gc.get_guide_content(glossary_path=GLOSSARY_MD, faq_path=FAQ_MD)
        self.assertTrue(content["ok"])
        terms = {t["slug"]: t for t in content["glossary"]["terms"]}
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(slug, terms, f"glossary.md must parse to slug {slug!r}")
            term = terms[slug]
            self.assertTrue(term["short_def"], f"{slug} needs a non-empty short_def")
            self.assertIn("Harness", term["category"])

    def test_faq_parses_new_entry(self) -> None:
        _gc.clear_guide_content_cache()
        content = _gc.get_guide_content(glossary_path=GLOSSARY_MD, faq_path=FAQ_MD)
        entries = {e["slug"]: e for e in content["faq"]["entries"]}
        for slug in NEW_FAQ_SLUGS:
            self.assertIn(slug, entries, f"faq.md must parse to slug {slug!r}")
            entry = entries[slug]
            self.assertTrue(entry["question"])
            self.assertFalse(entry["question"].startswith('"'))
            self.assertTrue(entry["quick_fix"])
            self.assertIn("**Why this happens:**", entry["answer_md"])
            self.assertIn("**How to avoid it next time:**", entry["answer_md"])
            self.assertIn("Projects", entry["category"])

    def test_guide_html_references_new_terms(self) -> None:
        raw = GUIDE_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "guide.html must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "guide.html must use LF line endings")
        text = raw.decode("utf-8")
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(f'data-term="{slug}"', text, f"guide.html needs a term span for {slug}")
        for marker in ("builtin-sprint-retro", "builtin-anti-standstill", "builtin-den-sla"):
            self.assertIn(marker, text, f"guide.html must mention {marker!r}")

    def test_guide_app_js_fallbacks_cover_new_slugs(self) -> None:
        text = GUIDE_APP_JS.read_text(encoding="utf-8")
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(f'slug: "{slug}"', text, f"FALLBACK_GLOSSARY must cover {slug}")
        for slug in NEW_FAQ_SLUGS:
            self.assertIn(f'slug: "{slug}"', text, f"FALLBACK_FAQ must cover {slug}")

    def test_guide_app_js_passes_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        res = subprocess.run(
            [node, "--check", str(GUIDE_APP_JS)], capture_output=True, text=True, timeout=120
        )
        self.assertEqual(res.returncode, 0, f"guide-app.js syntax error:\n{res.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)