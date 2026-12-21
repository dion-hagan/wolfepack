"""Hermetic tests for the Safe Janitor cron feature (wp-63t).

Covers, per the Beta brief, six areas:

1. ``TestJanitorIsolationAndConfig`` -- sandboxed paths, conservative defaults,
   config validation/normalisation, audit helpers, status shape.
2. ``TestJanitorGuardrailsZeroFalsePositives`` -- active threads, lead/den
   seats, pins, unread inboxes, protected files and open beads are never
   touched, even when they look stale.
3. ``TestJanitorCleanupTargetsAndResurfacing`` -- zombie harness runs, stale
   terminal threads (no resurfacing), gc compaction, orphan previews, closed
   councils/tasks, finished logs, orphan checkpoints, temp/scratch artifacts
   and old closed-bead overlays -- with ``.beads/`` staying 100% intact.
4. ``TestJanitorWorktreesGuardrails`` -- the worktrees phase against a mocked
   git runner: primary/dirty/unmerged/bound worktrees are never removed and
   ``--force`` is never passed.
5. ``TestJanitorDryRunIdempotencyBudgetAndAudit`` -- dry-run byte-identity,
   live-tick idempotency, the per-tick budget, the single-flight lock and the
   append-only audit log.
6. ``TestJanitorSchedulerApiAndUI`` -- scheduler integration (built-in
   schedule, janitor dispatch), the ephemeral HTTP API surface and the
   ``index.html`` janitor card wiring (ids, payload keys, LF/no-BOM,
   ``node --check``).

Every test installs ``tests._isolation.install_test_sandbox()`` (already done
at import below), then works inside its own ``tempfile.mkdtemp`` root that is
removed in cleanup. No live home state is read or mutated.
"""

from __future__ import annotations

import datetime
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
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import (  # noqa: E402
    get_sandbox_root,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

import janitor as _jan  # noqa: E402
import scheduler as _sched  # noqa: E402
import server as _srv  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
HOUR = 3600.0
DAY = 86400.0
_OMIT = object()


def _iso(ts: float) -> str:
    return _jan._utc_now_iso(ts)


def _write_json(path, data) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _touch(path, ts: float) -> None:
    os.utime(path, (ts, ts))


def _read_lines(path):
    text = pathlib.Path(path).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _porcelain(*entries) -> str:
    """Build ``git worktree list --porcelain`` text from (path, head, branch)."""
    out = []
    for path, head, branch in entries:
        out.append(f"worktree {path}")
        if head:
            out.append(f"HEAD {head}")
        if branch:
            out.append(f"branch refs/heads/{branch}")
        out.append("")
    return "\n".join(out) + "\n"


class _Rec:
    """Recorder bag shared by the mock adapters of one test service."""

    def __init__(self) -> None:
        self.writes = []
        self.set_archived_calls = []
        self.gc_calls = []
        self.find_harness_calls = []
        self.reconcile_calls = []
        self.update_meta_calls = []
        self.git_calls = []
        self.prune_caches_calls = 0
        self.unread_inbox_calls = []
        self.beads_calls = []


class _FakeGit:
    """Deterministic ``git_runner`` double for the worktrees phase."""

    def __init__(self, porcelain_text="", dirty=None, merged=True, commit_ts=None, remove_rc=0):
        self.porcelain_text = porcelain_text
        self.dirty = dict(dirty or {})
        self.merged = merged
        self.commit_ts = commit_ts
        self.remove_rc = remove_rc
        self.calls = []
        self.removed = []

    def __call__(self, args, cwd, timeout):
        args = [str(a) for a in args]
        cwd_key = _jan._norm_cwd_key(cwd)
        self.calls.append((list(args), cwd_key))
        if args[:2] == ["worktree", "list"]:
            return subprocess.CompletedProcess(args, 0, self.porcelain_text, "")
        if args[:2] == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, self.dirty.get(cwd_key, ""), "")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(args, 0 if self.merged else 1, "", "")
        if args[:2] == ["log", "-1"]:
            ts = "" if self.commit_ts is None else str(int(self.commit_ts))
            return subprocess.CompletedProcess(args, 0, ts, "")
        if args[:2] == ["worktree", "remove"]:
            self.removed.append(str(args[2]))
            return subprocess.CompletedProcess(
                args, self.remove_rc, "", "" if self.remove_rc == 0 else "boom"
            )
        return subprocess.CompletedProcess(args, 1, "", "unexpected git call")

    def all_args(self):
        for args, _cwd in self.calls:
            for a in args:
                yield a


class _FakeSched:
    """Minimal scheduler double for ``ensure/sync_janitor_schedule`` tests."""

    def __init__(self):
        self.records = {}
        self.updates = []

    def ensure_builtin_schedule(self, sid, defaults):
        if sid not in self.records:
            rec = {"id": sid}
            rec.update(defaults)
            self.records[sid] = rec
            return dict(rec)
        self.records[sid]["builtin"] = True
        return dict(self.records[sid])

    def update_schedule(self, sid, payload):
        self.updates.append((sid, dict(payload)))
        rec = self.records.get(sid)
        if rec is not None:
            rec.update(payload)
            return dict(rec)
        return dict(payload)

    def get_schedule(self, sid):
        rec = self.records.get(sid)
        return dict(rec) if rec is not None else None


class _JanitorTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-janitor-test-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.now = time.time()
        self.old = self.now - (48.0 * HOUR)   # past every default threshold
        self.recent = self.now - (1.0 * HOUR)  # below every default threshold
        self.rec = _Rec()
        self.janitor_cfg_path = self.tmp / "janitor-config.json"
        self.janitor_audit_path = self.tmp / "janitor-audit.jsonl"
        self.wolfeden_conf = {"archived_ids": []}

    # -- service factory ------------------------------------------------------

    def make_service(
        self,
        *,
        sessions=None,
        projects=None,
        den_lead=None,
        provider_runs=(),
        unread_inbox=None,
        beads=_OMIT,
        harness_files=None,
        reconcile_result="done",
        reconcile_raises=False,
        runs_dirs=(),
        config_dir=None,
        projects_dir=None,
        councils_path=None,
        tasks_path=None,
        tasks_log_dir=None,
        active_bg=(),
        checkpoints_dir=None,
        pid_alive=None,
        warm_busy=None,
        git_runner=None,
        gc_archived=None,
        prune_caches=None,
        set_archived=True,
        get_scheduler=None,
        janitor_cfg=None,
    ):
        """Build a JanitorService whose every external call is a recorder mock."""
        rec = self.rec
        conf_state = self.wolfeden_conf
        sess_list = list(sessions or [])
        if janitor_cfg is not None:
            _write_json(self.janitor_cfg_path, janitor_cfg)
        adapters = {}
        adapters["list_sessions"] = lambda: [dict(s) for s in sess_list]

        def read_config():
            return json.loads(json.dumps(conf_state))

        def write_config(patch):
            rec.writes.append(json.loads(json.dumps(patch)))
            if isinstance(patch, dict):
                conf_state.update(patch)
            return True

        adapters["read_config"] = read_config
        adapters["write_config"] = write_config
        if set_archived:
            def set_archived_fn(ids, value, sessions=None):
                rec.set_archived_calls.append((list(ids), bool(value)))
                if value:
                    existing = conf_state.get("archived_ids")
                    merged = list(existing) if isinstance(existing, list) else []
                    for item in ids:
                        if item not in merged:
                            merged.append(item)
                    conf_state["archived_ids"] = merged

            adapters["set_threads_archived"] = set_archived_fn
        adapters["active_provider_run_ids"] = lambda: set(provider_runs)
        adapters["load_den_lead"] = lambda: dict(den_lead or {})
        adapters["load_projects_state"] = lambda: dict(projects or {})

        def unread(pid):
            rec.unread_inbox_calls.append(pid)
            if isinstance(unread_inbox, dict):
                return int(unread_inbox.get(pid, 0))
            return 0

        adapters["unread_inbox_count"] = unread
        if beads is not _OMIT:
            def list_beads(cwd):
                rec.beads_calls.append(str(cwd))
                return beads

            adapters["list_beads_for_project"] = list_beads
        if harness_files is not None:
            def find_harness(run_id):
                rec.find_harness_calls.append(run_id)
                return harness_files.get(run_id)

            def reconcile(meta, events_path, canonical_id=None, now_ts=None):
                rec.reconcile_calls.append(
                    {"canonical_id": canonical_id, "meta_status": meta.get("status")}
                )
                if reconcile_raises:
                    raise RuntimeError("reconcile boom")
                return reconcile_result

            def update_meta(meta_path, updates, run_id=None):
                rec.update_meta_calls.append((str(meta_path), dict(updates), run_id))
                p = pathlib.Path(meta_path)
                data = _jan._read_json_file(p)
                if not isinstance(data, dict):
                    data = {}
                data.update(updates)
                _write_json(p, data)

            adapters["find_harness_files"] = find_harness
            adapters["reconcile_harness_status"] = reconcile
            adapters["update_harness_meta_atomic"] = update_meta
        adapters["pid_alive"] = pid_alive if pid_alive is not None else (lambda pid: False)
        adapters["is_warm_busy"] = warm_busy if warm_busy is not None else (lambda sid: False)
        if gc_archived is not None:
            def gc(ids, sessions=None, preserve_ids=None, now_ts=None):
                rec.gc_calls.append(
                    {"ids": list(ids), "preserve_ids": set(preserve_ids or ())}
                )
                return gc_archived(list(ids), sessions=sessions, preserve_ids=preserve_ids, now_ts=now_ts)

            adapters["gc_archived_ids"] = gc
        if prune_caches is not None:
            def prune():
                rec.prune_caches_calls += 1
                return prune_caches

            adapters["prune_memory_caches"] = prune
        adapters["runs_dirs"] = lambda: [str(r) for r in runs_dirs]
        if config_dir is not None:
            adapters["config_dir"] = lambda: str(config_dir)
        if projects_dir is not None:
            adapters["projects_dir"] = lambda: str(projects_dir)
        if councils_path is not None:
            adapters["councils_path"] = lambda: str(councils_path)
        if tasks_path is not None:
            adapters["tasks_path"] = lambda: str(tasks_path)
        if tasks_log_dir is not None:
            adapters["tasks_log_dir"] = lambda: str(tasks_log_dir)
        adapters["active_bg_task_ids"] = lambda: set(active_bg)
        if checkpoints_dir is not None:
            adapters["checkpoints_dir"] = lambda: str(checkpoints_dir)
        if git_runner is not None:
            adapters["git_runner"] = git_runner
        else:
            def default_git(args, cwd, timeout):
                rec.git_calls.append((list(args), str(cwd)))
                return subprocess.CompletedProcess(args, 128, "", "not a git repository")

            adapters["git_runner"] = default_git
        if get_scheduler is not None:
            adapters["get_scheduler"] = get_scheduler
        return _jan.JanitorService(
            config_path=self.janitor_cfg_path,
            audit_path=self.janitor_audit_path,
            adapters=adapters,
        )

    # -- tick / assertion helpers ----------------------------------------------

    def tick(self, svc, *, dry_run=False, now_ts=None, overrides=None, trigger="manual"):
        return svc.run_tick(
            dry_run=dry_run,
            trigger=trigger,
            now_ts=now_ts if now_ts is not None else self.now,
            overrides=overrides,
        )

    def skip_pairs(self, res):
        return [
            (s.get("thread_id"), s.get("reason"))
            for s in res.get("skipped", [])
            if s.get("thread_id")
        ]

    def action_names(self, res):
        return [a.get("action") for a in res.get("actions", [])]

    def actions_for(self, res, name):
        return [a for a in res.get("actions", []) if a.get("action") == name]

    def snapshot(self, *paths):
        out = {}
        for p in paths:
            p = pathlib.Path(p)
            out[str(p)] = p.read_bytes() if p.is_file() else None
        return out


# ---------------------------------------------------------------------------
# 1. Isolation & config
# ---------------------------------------------------------------------------


class TestJanitorIsolationAndConfig(_JanitorTestBase):
    def test_default_paths_point_into_sandbox(self):
        root = get_sandbox_root()
        self.assertIsNotNone(root)
        cfg_p = _jan.DEFAULT_JANITOR_CONFIG_PATH
        audit_p = _jan.DEFAULT_JANITOR_AUDIT_PATH
        self.assertEqual(cfg_p, root / ".claude" / "wolfeden-janitor.json")
        self.assertEqual(audit_p, root / ".claude" / "wolfeden-janitor-audit.jsonl")
        self.assertFalse(is_under_live_home_state(cfg_p))
        self.assertFalse(is_under_live_home_state(audit_p))
        with mock.patch.dict(os.environ):
            os.environ.pop("WOLFEPACK_JANITOR_CONFIG_FILE", None)
            os.environ.pop("WOLFEPACK_JANITOR_AUDIT_FILE", None)
            self.assertEqual(_jan.default_janitor_config_path(), cfg_p)
            self.assertEqual(_jan.default_janitor_audit_path(), audit_p)
            svc = _jan.JanitorService()
            self.assertFalse(is_under_live_home_state(svc._config_path()))
            self.assertFalse(is_under_live_home_state(svc._audit_path()))

    def test_env_overrides_win(self):
        cfg_env = self.tmp / "env-cfg.json"
        audit_env = self.tmp / "env-audit.jsonl"
        with mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_JANITOR_CONFIG_FILE": str(cfg_env),
                "WOLFEPACK_JANITOR_AUDIT_FILE": str(audit_env),
            },
        ):
            self.assertEqual(_jan.default_janitor_config_path(), cfg_env)
            self.assertEqual(_jan.default_janitor_audit_path(), audit_env)
            svc = _jan.JanitorService()
            self.assertEqual(svc._config_path(), cfg_env)
            self.assertEqual(svc._audit_path(), audit_env)

    def test_module_constant_fallback_when_env_absent(self):
        mod_cfg = self.tmp / "mod-cfg.json"
        mod_audit = self.tmp / "mod-audit.jsonl"
        with mock.patch.dict(os.environ):
            os.environ.pop("WOLFEPACK_JANITOR_CONFIG_FILE", None)
            os.environ.pop("WOLFEPACK_JANITOR_AUDIT_FILE", None)
            with mock.patch.object(_jan, "DEFAULT_JANITOR_CONFIG_PATH", mod_cfg), mock.patch.object(
                _jan, "DEFAULT_JANITOR_AUDIT_PATH", mod_audit
            ):
                self.assertEqual(_jan.default_janitor_config_path(), mod_cfg)
                self.assertEqual(_jan.default_janitor_audit_path(), mod_audit)

    def test_conservative_defaults(self):
        defaults = _jan.DEFAULT_JANITOR_CONFIG
        self.assertIs(defaults["enabled"], False)
        self.assertIs(defaults["dry_run_default"], True)
        self.assertIs(defaults["prune_merged_worktrees"], False)
        self.assertEqual(defaults["max_items_per_tick"], 50)
        self.assertEqual(defaults["min_idle_hours"], 24.0)
        self.assertEqual(defaults["min_closed_bead_days"], 14.0)
        self.assertEqual(defaults["cron"], "15 */6 * * *")
        svc = self.make_service()
        cfg = svc.get_config()
        self.assertEqual(cfg, defaults)
        self.assertIs(cfg["enabled"], False)
        self.assertIs(cfg["dry_run_default"], True)

    def test_validate_config_patch_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            _jan.validate_config_patch("nope")
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"bogus_key": 1})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"bogus_key": 1, "cron": "@daily"})
        # booleans where numbers are expected
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"min_idle_hours": True})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"max_items_per_tick": True})
        # booleans where booleans are expected
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"enabled": "yes"})
        # negative / out-of-range numbers
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"min_idle_hours": -1})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"min_closed_bead_days": -0.5})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"min_idle_hours": 8761})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"min_closed_bead_days": 3651})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"max_items_per_tick": 0})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"max_items_per_tick": 501})
        # broken cron
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"cron": "61 * * * *"})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"cron": "0 9 * *"})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"cron": "* * * * * 6"})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"cron": 42})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"cron": "  "})
        # boundary values that ARE valid
        cleaned = _jan.validate_config_patch(
            {"min_idle_hours": 0, "max_items_per_tick": 500, "min_closed_bead_days": 3650}
        )
        self.assertEqual(cleaned["min_idle_hours"], 0.0)
        self.assertEqual(cleaned["max_items_per_tick"], 500)
        self.assertEqual(cleaned["min_closed_bead_days"], 3650.0)

    def test_validate_config_patch_normalizes_cron_aliases(self):
        self.assertEqual(_jan.validate_config_patch({"cron": "@daily"})["cron"], "0 9 * * *")
        self.assertEqual(_jan.validate_config_patch({"cron": "@hourly"})["cron"], "0 * * * *")
        self.assertEqual(_jan.validate_config_patch({"cron": "@weekly"})["cron"], "0 9 * * 1")
        self.assertEqual(
            _jan.validate_config_patch({"cron": "15 */6 * * *"})["cron"], "15 */6 * * *"
        )
        cleaned = _jan.validate_config_patch({"max_items_per_tick": 50.0, "min_idle_hours": 2})
        self.assertEqual(cleaned["max_items_per_tick"], 50)
        self.assertEqual(cleaned["min_idle_hours"], 2.0)

    def test_normalize_config_falls_back_per_key(self):
        raw = {
            "cron": "garbage",
            "enabled": "yes",
            "min_idle_hours": -5,
            "max_items_per_tick": 0,
            "min_closed_bead_days": "two",
            "dry_run_default": False,
        }
        cfg = _jan.normalize_config(raw)
        defaults = _jan.DEFAULT_JANITOR_CONFIG
        self.assertEqual(cfg["cron"], defaults["cron"])
        self.assertIs(cfg["enabled"], defaults["enabled"])
        self.assertEqual(cfg["min_idle_hours"], defaults["min_idle_hours"])
        self.assertEqual(cfg["max_items_per_tick"], defaults["max_items_per_tick"])
        self.assertEqual(cfg["min_closed_bead_days"], defaults["min_closed_bead_days"])
        # the one valid key is honoured
        self.assertIs(cfg["dry_run_default"], False)
        self.assertEqual(_jan.normalize_config(None), defaults)
        self.assertEqual(_jan.normalize_config("nope"), defaults)

    def test_update_config_persists_and_syncs_schedule(self):
        fake = _FakeSched()
        svc = self.make_service(get_scheduler=lambda: fake)
        self.assertFalse(self.janitor_cfg_path.exists())
        updated = svc.update_config({"enabled": True, "cron": "0 9 * * *", "max_items_per_tick": 10})
        self.assertTrue(self.janitor_cfg_path.is_file())
        on_disk = json.loads(self.janitor_cfg_path.read_text(encoding="utf-8"))
        self.assertIs(on_disk["enabled"], True)
        self.assertEqual(on_disk["cron"], "0 9 * * *")
        self.assertEqual(on_disk["max_items_per_tick"], 10)
        self.assertIs(updated["enabled"], True)
        self.assertEqual(fake.updates, [("builtin-janitor", {"enabled": True, "cron": "0 9 * * *"})])
        # invalid patches never touch the file
        before = self.janitor_cfg_path.read_bytes()
        with self.assertRaises(ValueError):
            svc.update_config({"min_idle_hours": True})
        self.assertEqual(self.janitor_cfg_path.read_bytes(), before)
        self.assertEqual(len(fake.updates), 1)
        # get_config reflects the persisted patch
        self.assertTrue(svc.get_config()["enabled"])

    def test_append_and_read_audit(self):
        svc = self.make_service()
        svc.append_audit({"run_id": "r1", "dry_run": True})
        svc.append_audit({"run_id": "r2", "dry_run": False})
        lines = self.janitor_audit_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        rec1 = json.loads(lines[0])
        self.assertEqual(rec1["run_id"], "r1")
        self.assertTrue(rec1["ts"])  # ts auto-added
        entries = svc.read_recent_audit(limit=10)
        self.assertEqual([e["run_id"] for e in entries], ["r2", "r1"])  # newest first
        # malformed lines are ignored, limits behave
        with open(self.janitor_audit_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("not-json\n")
        entries = svc.read_recent_audit(limit=10)
        self.assertEqual([e["run_id"] for e in entries], ["r2", "r1"])
        self.assertEqual(svc.read_recent_audit(limit=0), [])
        self.assertEqual(svc.read_recent_audit(limit=-1), [])
        self.assertEqual(len(svc.read_recent_audit(limit="bogus")), 2)  # falls back to 25

    def test_get_status_shape(self):
        fake = _FakeSched()
        _jan.ensure_janitor_schedule(fake, None)
        svc = self.make_service(get_scheduler=lambda: fake)
        data = svc.get_status()
        self.assertTrue(data["ok"])
        self.assertFalse(data["running"])
        self.assertIsNone(data["last_run"])
        self.assertEqual(data["recent_audit"], [])
        self.assertEqual(data["config_path"], str(self.janitor_cfg_path))
        self.assertEqual(data["audit_path"], str(self.janitor_audit_path))
        self.assertEqual(data["schedule_id"], "builtin-janitor")
        self.assertEqual(data["schedule"]["id"], "builtin-janitor")
        # flat convenience keys AND the nested config object
        self.assertEqual(data["enabled"], False)
        self.assertEqual(data["cron"], "15 */6 * * *")
        self.assertIs(data["dry_run_default"], True)
        self.assertIn("config", data)
        self.assertEqual(data["config"]["enabled"], False)
        self.assertEqual(data["config"]["cron"], "15 */6 * * *")
        self.assertIs(data["config"]["dry_run_default"], True)
        res = self.tick(svc)
        self.assertTrue(res["ok"])
        status2 = svc.get_status()
        self.assertIsNotNone(status2["last_run"])
        self.assertEqual(status2["last_run"]["run_id"], res["run_id"])
        self.assertTrue(status2["running"] is False)


# ---------------------------------------------------------------------------
# 2. Guardrails: zero false positives
# ---------------------------------------------------------------------------


class TestJanitorGuardrailsZeroFalsePositives(_JanitorTestBase):
    def test_active_and_running_threads_never_archived_or_reconciled(self):
        meta_dir = self.tmp / "harness"
        meta_dir.mkdir()
        meta_paths = {}
        sessions = []
        for sid, extra in (
            ("harness:run-1", {"status": "running"}),
            ("harness:q-1", {"status": "queued"}),
            ("harness:pa-1", {"status": "idle", "pending_approval_count": 1}),
            ("harness:pid-1", {"status": "idle", "pid": 12345}),
            ("harness:warm-1", {"status": "idle"}),
            ("harness:prov-9", {"status": "idle"}),
        ):
            meta = meta_dir / f"{sid.replace(':', '_')}.meta.json"
            _write_json(meta, {"status": "running", "run_id": sid.split(":", 1)[1]})
            events = meta_dir / f"{sid.replace(':', '_')}.events.jsonl"
            events.write_text("{}\n", encoding="utf-8", newline="\n")
            meta_paths[sid.split(":", 1)[1]] = (str(meta), str(events))
            sess = {"id": sid, "role": "pup", "last_activity": self.old}
            sess.update(extra)
            sessions.append(sess)
        sessions.append({"id": "pup-running", "role": "pup", "status": "running", "last_activity": self.old})
        meta_before = {p: pathlib.Path(p).read_bytes() for p in (m for pair in meta_paths.values() for m in pair)}
        svc = self.make_service(
            sessions=sessions,
            harness_files=meta_paths,
            provider_runs={"harness:prov-9"},
            pid_alive=lambda pid: pid == 12345,
            warm_busy=lambda sid: sid == "harness:warm-1",
        )
        res = self.tick(svc)
        self.assertEqual(res["summary"]["actions"], 0)
        self.assertEqual(res["actions"], [])
        self.assertEqual(self.rec.set_archived_calls, [])
        self.assertEqual(self.rec.update_meta_calls, [])
        self.assertEqual(self.rec.find_harness_calls, [])  # protected threads never probed
        pairs = self.skip_pairs(res)
        for sid in ("harness:run-1", "harness:q-1", "harness:pa-1", "harness:pid-1", "harness:warm-1"):
            self.assertIn((sid, "active_thread"), pairs)
        self.assertIn(("harness:prov-9", "harness_provider_active"), pairs)
        self.assertEqual(self.wolfeden_conf["archived_ids"], [])
        self.assertEqual(self.rec.writes, [])
        for p, blob in meta_before.items():
            self.assertEqual(pathlib.Path(p).read_bytes(), blob)  # metas untouched

    def test_lead_and_den_seats_never_touched(self):
        root = self.tmp / "projroot"
        root.mkdir()
        svc = self.make_service(
            sessions=[
                {"id": "lead-9", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "den-9", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "ctrl-9", "role": "pup", "status": "done", "last_activity": self.old},
            ],
            projects={"proj-1": {"root_cwd": str(root), "lead_thread_id": "lead-9"}},
            den_lead={"thread_id": "den-9", "cwd": str(root)},
        )
        res = self.tick(svc)
        pairs = self.skip_pairs(res)
        self.assertIn(("lead-9", "lead_alpha"), pairs)
        self.assertIn(("den-9", "den_lead"), pairs)
        archived_ids = {i for ids, _v in self.rec.set_archived_calls for i in ids}
        self.assertNotIn("lead-9", archived_ids)
        self.assertNotIn("den-9", archived_ids)
        self.assertIn("ctrl-9", archived_ids)  # control: an ordinary stale pup IS archived
        self.assertNotIn("lead-9", self.wolfeden_conf["archived_ids"])
        self.assertNotIn("den-9", self.wolfeden_conf["archived_ids"])

    def test_multipack_secondary_pack_lead_never_archived(self):
        root = self.tmp / "multipack-proj"
        root.mkdir()
        svc = self.make_service(
            sessions=[
                {"id": "lead-primary", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "lead-secondary", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "ctrl-pup", "role": "pup", "status": "done", "last_activity": self.old},
            ],
            projects={
                "proj-mp": {
                    "root_cwd": str(root),
                    "primary_pack_id": "pack-1",
                    "lead_thread_id": "lead-primary",
                    "packs": [
                        {"id": "pack-1", "slug": "core", "lead_thread_id": "lead-primary"},
                        {"id": "pack-2", "slug": "ops", "lead_thread_id": "lead-secondary"},
                    ],
                }
            },
        )
        res = self.tick(svc)
        pairs = self.skip_pairs(res)
        self.assertIn(("lead-primary", "lead_alpha"), pairs)
        self.assertIn(("lead-secondary", "lead_alpha"), pairs)
        archived_ids = {i for ids, _v in self.rec.set_archived_calls for i in ids}
        self.assertNotIn("lead-primary", archived_ids)
        self.assertNotIn("lead-secondary", archived_ids)
        self.assertIn("ctrl-pup", archived_ids)
        self.assertNotIn("lead-secondary", self.wolfeden_conf["archived_ids"])

    def test_pinned_and_manual_unarchived_never_archived(self):
        self.wolfeden_conf = {"archived_ids": [], "pinned_ids": ["pin-9"], "manual_unarchived_ids": ["man-9"]}
        svc = self.make_service(
            sessions=[
                {"id": "pin-9", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "man-9", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "pin-flag", "role": "pup", "status": "done", "last_activity": self.old, "pinned": True},
            ],
        )
        res = self.tick(svc)
        pairs = self.skip_pairs(res)
        self.assertIn(("pin-9", "pinned"), pairs)
        self.assertIn(("man-9", "manual_unarchived"), pairs)
        self.assertIn(("pin-flag", "pinned"), pairs)
        self.assertEqual(self.rec.set_archived_calls, [])
        self.assertEqual(self.wolfeden_conf["archived_ids"], [])

    def test_unread_inbox_protects_lead_and_inbox_files(self):
        root = self.tmp / "projroot"
        root.mkdir()
        scratch = root / ".wolfepack-tmp"
        scratch.mkdir()
        cfg_dir = self.tmp / "cfgdir"
        cfg_dir.mkdir()
        inbox = cfg_dir / "inbox.json"
        inbox.write_text('{"unread": 2}', encoding="utf-8", newline="\n")
        _touch(inbox, self.old)
        bridge = cfg_dir / "bridge-log.jsonl"
        bridge.write_text('{"line": 1}\n', encoding="utf-8", newline="\n")
        _touch(bridge, self.old)
        s_inbox = scratch / "inbox.json"
        s_inbox.write_text('{"unread": 2}', encoding="utf-8", newline="\n")
        _touch(s_inbox, self.old)
        s_bridge = scratch / "bridge-log.jsonl"
        s_bridge.write_text('{"line": 1}\n', encoding="utf-8", newline="\n")
        _touch(s_bridge, self.old)
        before = self.snapshot(inbox, bridge, s_inbox, s_bridge)
        svc = self.make_service(
            sessions=[{"id": "lead-un", "role": "pup", "status": "done", "last_activity": self.old}],
            projects={"proj-1": {"root_cwd": str(root), "lead_thread_id": "lead-un"}},
            unread_inbox={"proj-1": 2},
            config_dir=cfg_dir,
        )
        res = self.tick(svc)
        archived_ids = {i for ids, _v in self.rec.set_archived_calls for i in ids}
        self.assertNotIn("lead-un", archived_ids)
        reasons = {r for _t, r in self.skip_pairs(res) if _t == "lead-un"}
        self.assertTrue(reasons & {"lead_alpha", "unread_inbox_lead"})
        self.assertIn("proj-1", self.rec.unread_inbox_calls)
        self.assertEqual(self.snapshot(inbox, bridge, s_inbox, s_bridge), before)

    def test_protected_files_never_deleted(self):
        root = self.tmp / "projroot"
        scratch = root / ".wolfepack-tmp"
        scratch.mkdir(parents=True)
        cfg_dir = self.tmp / "cfgdir"
        cfg_dir.mkdir()
        runs_dir = self.tmp / "runs"
        runs_dir.mkdir()
        protected = {
            "USER.md": "user",
            "MEMORY.md": "memory",
            "CLAUDE.md": "claude",
            "AGENTS.md": "agents",
            ".env": "SECRET=1",
            ".env.local": "SECRET=2",
            "wolfeden.json": "{}",
            "settings.json": "{}",
        }
        made = []
        for d in (cfg_dir, runs_dir, scratch):
            (d / ".beads").mkdir(exist_ok=True)
            (d / "skills").mkdir(exist_ok=True)
            for name, body in protected.items():
                p = d / name
                p.write_text(body, encoding="utf-8", newline="\n")
                _touch(p, self.old)
                made.append(p)
            beads = d / ".beads" / "beads.db"
            beads.write_text("BEADS", encoding="utf-8", newline="\n")
            _touch(beads, self.old)
            made.append(beads)
            skill = d / "skills" / "tool.md"
            skill.write_text("# skill", encoding="utf-8", newline="\n")
            _touch(skill, self.old)
            made.append(skill)
        inbox = scratch / "inbox.json"
        inbox.write_text("{}\n", encoding="utf-8", newline="\n")
        _touch(inbox, self.old)
        made.append(inbox)
        junk = scratch / "junk.log"
        junk.write_text("junk\n", encoding="utf-8", newline="\n")
        _touch(junk, self.old)
        before = self.snapshot(*made)
        svc = self.make_service(
            projects={"proj-1": {"root_cwd": str(root)}},
            config_dir=cfg_dir,
            runs_dirs=[runs_dir],
        )
        res = self.tick(svc)
        self.assertIn("pruned_workspace_tmp", self.action_names(res))
        self.assertFalse(junk.exists())  # the phase really ran
        for p in made:
            self.assertTrue(p.is_file(), f"{p} was deleted")
            self.assertEqual(p.read_bytes(), before[str(p)], f"{p} content changed")

    def test_open_beads_never_pruned_and_linked_threads_protected(self):
        root = self.tmp / "projroot"
        root.mkdir()
        projects_dir = self.tmp / "projects"
        (projects_dir / "proj-1").mkdir(parents=True)
        links_file = projects_dir / "proj-1" / "beads-links.json"
        _write_json(
            links_file,
            {
                "project_id": "proj-1",
                "links": {
                    "bead-open": {"thread_ids": ["thr-open"], "active_beta_id": "beta-1"},
                    "bead-ip": {"thread_ids": ["thr-ip"]},
                    "bead-blocked": {"thread_ids": ["thr-bl"]},
                },
            },
        )
        before = links_file.read_bytes()
        beads_list = [
            {"id": "bead-open", "status": "open"},
            {"id": "bead-ip", "status": "in_progress"},
            {"id": "bead-blocked", "status": "blocked"},
        ]
        svc = self.make_service(
            sessions=[
                {"id": "thr-open", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "thr-ip", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "thr-bl", "role": "pup", "status": "done", "last_activity": self.old},
            ],
            projects={"proj-1": {"root_cwd": str(root)}},
            projects_dir=projects_dir,
            beads=beads_list,
        )
        res = self.tick(svc)
        pairs = self.skip_pairs(res)
        self.assertIn(("thr-open", "linked_open_bead"), pairs)
        self.assertIn(("thr-ip", "linked_open_bead"), pairs)
        self.assertIn(("thr-bl", "linked_open_bead"), pairs)
        link_skips = [s for s in res["skipped"] if s.get("phase") == "beads_links"]
        self.assertEqual(
            {(s.get("bead_id"), s.get("reason")) for s in link_skips},
            {("bead-open", "bead_not_closed"), ("bead-ip", "bead_not_closed"), ("bead-blocked", "bead_not_closed")},
        )
        self.assertEqual(links_file.read_bytes(), before)  # file untouched
        self.assertEqual(self.rec.set_archived_calls, [])
        self.assertTrue(self.rec.beads_calls)  # beads were consulted, not assumed

    def test_beads_cli_unavailable_fails_safe(self):
        root = self.tmp / "projroot"
        root.mkdir()
        projects_dir = self.tmp / "projects"
        (projects_dir / "proj-1").mkdir(parents=True)
        links_file = projects_dir / "proj-1" / "beads-links.json"
        _write_json(
            links_file,
            {"project_id": "proj-1", "links": {"bead-x": {"thread_ids": ["thr-x"]}}},
        )
        before = links_file.read_bytes()
        svc = self.make_service(
            sessions=[{"id": "thr-x", "role": "pup", "status": "done", "last_activity": self.old}],
            projects={"proj-1": {"root_cwd": str(root)}},
            projects_dir=projects_dir,
            beads=None,  # adapter returns None -> statuses unavailable
        )
        res = self.tick(svc)
        link_skips = [s for s in res["skipped"] if s.get("phase") == "beads_links"]
        self.assertEqual([(s.get("project_id"), s.get("reason")) for s in link_skips], [("proj-1", "beads_cli_unavailable")])
        self.assertIn(("thr-x", "bead_status_unknown"), self.skip_pairs(res))
        self.assertEqual(self.rec.set_archived_calls, [])  # fail-safe: nothing archived
        self.assertEqual(links_file.read_bytes(), before)

    def test_protected_path_helpers(self):
        self.assertTrue(_jan.is_protected_path(self.tmp / "USER.md"))
        self.assertTrue(_jan.is_protected_path(self.tmp / "user.md"))
        self.assertTrue(_jan.is_protected_path(self.tmp / ".env"))
        self.assertTrue(_jan.is_protected_path(self.tmp / ".env.local"))
        self.assertTrue(_jan.is_protected_path(self.tmp / "inbox.json"))
        self.assertTrue(_jan.is_protected_path(self.tmp / "bridge-log.jsonl"))
        self.assertTrue(_jan.is_protected_path(self.tmp / "settings.json"))
        self.assertTrue(_jan.is_protected_path(self.tmp / ".beads" / "beads.db"))
        self.assertTrue(_jan.is_protected_path(self.tmp / "skills" / "tool.md"))
        self.assertFalse(_jan.is_protected_path(self.tmp / "notes.txt"))
        self.assertFalse(_jan.is_protected_path(self.tmp / "MEMORY.md.bak"))
        root = self.tmp / "root"
        root.mkdir()
        self.assertTrue(_jan._is_within_root(root / "a" / "b.txt", root))
        self.assertTrue(_jan._is_within_root(root, root))
        self.assertFalse(_jan._is_within_root(self.tmp / "other" / "x", root))
        self.assertTrue(_jan._is_atomic_temp_name(".wolfeden.json.tmp.4242.4242"))
        self.assertTrue(_jan._is_atomic_temp_name(".foo.tmp"))
        self.assertFalse(_jan._is_atomic_temp_name("foo.tmp"))
        self.assertFalse(_jan._is_atomic_temp_name("run.meta.json"))
        self.assertFalse(_jan._is_atomic_temp_name(".hidden.txt"))


# ---------------------------------------------------------------------------
# 3. Cleanup targets & resurfacing
# ---------------------------------------------------------------------------


class TestJanitorCleanupTargetsAndResurfacing(_JanitorTestBase):
    def _zombie_fixture(self, last_activity):
        meta_dir = self.tmp / "harness"
        meta_dir.mkdir()
        meta = meta_dir / "zomb-1.meta.json"
        events = meta_dir / "zomb-1.events.jsonl"
        _write_json(meta, {"status": "running", "run_id": "zomb-1"})
        events.write_text("{}\n", encoding="utf-8", newline="\n")
        sessions = [
            {
                "id": "harness:zomb-1",
                "role": "pup",
                "status": "idle",  # on-disk meta says "running": a zombie
                "pid": 987654,
                "last_activity": last_activity,
            }
        ]
        svc = self.make_service(
            sessions=sessions,
            harness_files={"zomb-1": (str(meta), str(events))},
            reconcile_result="done",
        )
        return svc, meta, events

    def test_zombie_harness_reconciled_and_archived(self):
        svc, meta, _events = self._zombie_fixture(self.old)
        res = self.tick(svc)
        names = self.action_names(res)
        self.assertIn("reconciled_zombie_harness", names)
        self.assertIn("archived_thread", names)
        rec_action = self.actions_for(res, "reconciled_zombie_harness")[0]
        self.assertEqual(rec_action["thread_id"], "harness:zomb-1")
        self.assertEqual(rec_action["run_id"], "zomb-1")
        self.assertEqual(rec_action["status"], "done")
        # healed on disk
        after = json.loads(meta.read_text(encoding="utf-8"))
        self.assertEqual(after["status"], "done")
        self.assertIs(after["reconciled_by_janitor"], True)
        self.assertTrue(after["finished_at"])
        self.assertEqual(self.rec.reconcile_calls[0]["canonical_id"], "harness:zomb-1")
        self.assertEqual(self.rec.update_meta_calls[0][2], "zomb-1")
        self.assertEqual(self.rec.set_archived_calls, [(["harness:zomb-1"], True)])
        self.assertIn("harness:zomb-1", self.wolfeden_conf["archived_ids"])

    def test_recent_zombie_reconciled_but_not_archived(self):
        svc, meta, _events = self._zombie_fixture(self.recent)
        res = self.tick(svc)
        after = json.loads(meta.read_text(encoding="utf-8"))
        self.assertEqual(after["status"], "done")  # healing is not gated on idle time
        self.assertIs(after["reconciled_by_janitor"], True)
        self.assertIn(("harness:zomb-1", "below_idle_threshold"), self.skip_pairs(res))
        self.assertEqual(self.rec.set_archived_calls, [])
        self.assertNotIn("harness:zomb-1", self.wolfeden_conf["archived_ids"])

    def test_stale_terminal_threads_archived_with_alias_ids(self):
        svc = self.make_service(
            sessions=[
                {
                    "id": "pup-42",
                    "role": "pup",
                    "status": "done",
                    "last_activity": self.old,
                    "alias_ids": ["claude:xyz-42"],
                    "claude_session_id": "xyz-42",
                },
                {"id": "reviewer-7", "tier": "reviewer", "status": "failed", "last_activity": self.old},
                {"id": "pup-fresh", "role": "pup", "status": "done", "last_activity": self.recent},
                {"id": "pup-noTS", "role": "pup", "status": "done"},
            ],
        )
        res = self.tick(svc)
        self.assertEqual(
            [ids for ids, _v in self.rec.set_archived_calls],
            [["pup-42", "claude:xyz-42"], ["reviewer-7"]],
        )
        self.assertEqual(self.wolfeden_conf["archived_ids"], ["pup-42", "claude:xyz-42", "reviewer-7"])
        pairs = self.skip_pairs(res)
        self.assertIn(("pup-fresh", "below_idle_threshold"), pairs)
        self.assertIn(("pup-noTS", "unknown_last_activity"), pairs)
        self.assertEqual(len(self.actions_for(res, "archived_thread")), 2)

    def test_already_archived_threads_never_resurface(self):
        self.wolfeden_conf = {"archived_ids": ["claude:p7-alias"]}
        svc = self.make_service(
            sessions=[
                {
                    "id": "pup-7",
                    "role": "pup",
                    "alias_ids": ["claude:p7-alias"],
                    "status": "done",
                    "last_activity": self.old,
                },
                {"id": "pup-8", "role": "pup", "archived": True, "status": "done", "last_activity": self.old},
            ],
        )
        res = self.tick(svc)
        self.assertEqual(res["actions"], [])
        self.assertEqual(self.rec.set_archived_calls, [])
        self.assertEqual(self.rec.writes, [])
        self.assertEqual(self.wolfeden_conf["archived_ids"], ["claude:p7-alias"])

    def test_gc_compacts_archived_ids_without_resurfacing(self):
        runs_dir = self.tmp / "runs"
        runs_dir.mkdir()
        (runs_dir / "dir-archived").mkdir()
        (runs_dir / "sess-archived").mkdir()
        self.wolfeden_conf = {
            "archived_ids": ["dir-archived", "sess-archived", "dangling-9", "claude:p7-alias"]
        }

        def gc_impl(ids, sessions=None, preserve_ids=None, now_ts=None):
            forms_by_sess = [_jan._session_id_forms(s) for s in (sessions or [])]
            out = []
            for raw in ids:
                text = str(raw).strip()
                if not text:
                    continue
                if text in (preserve_ids or ()):
                    out.append(text)
                    continue
                on_disk = any(
                    (runs_dir / v).exists()
                    for v in (text, text.replace(":", "_"), text.replace(":", "-"))
                )
                if on_disk:
                    out.append(text)
                    continue
                canon = None
                for forms in forms_by_sess:
                    if text in forms:
                        canon = forms[0]
                        break
                if canon:
                    out.append(canon)
            return out

        svc = self.make_service(
            sessions=[
                {
                    "id": "pup-7",
                    "role": "pup",
                    "archived": True,
                    "alias_ids": ["claude:p7-alias"],
                    "status": "done",
                    "last_activity": self.old,
                },
                {"id": "sess-archived", "role": "pup", "archived": True, "status": "done", "last_activity": self.old},
            ],
            runs_dirs=[runs_dir],
            gc_archived=gc_impl,
        )
        res = self.tick(svc)
        self.assertTrue(self.rec.gc_calls)
        self.assertTrue({"dir-archived", "sess-archived"} <= self.rec.gc_calls[0]["preserve_ids"])
        self.assertIn("compacted_archived_ids", self.action_names(res))
        compact = self.actions_for(res, "compacted_archived_ids")[0]
        self.assertEqual((compact["before"], compact["after"]), (4, 3))
        self.assertEqual(
            self.wolfeden_conf["archived_ids"], ["dir-archived", "sess-archived", "pup-7"]
        )
        self.assertNotIn("dangling-9", self.wolfeden_conf["archived_ids"])
        self.assertEqual(self.rec.set_archived_calls, [])  # nothing re-archived

    def test_orphan_previews_pruned_live_and_pinned_kept(self):
        runs_dir = self.tmp / "runs"
        runs_dir.mkdir()
        (runs_dir / "on-disk-9").mkdir()
        self.wolfeden_conf = {
            "archived_ids": [],
            "pinned_ids": ["pin-9"],
            "status_previews": {
                "claude:live-1": "Preview",
                "pin-9": "Pinned",
                "on-disk-9": "OnDisk",
                "dead-9": "Orphan",
            },
            "custom_titles": {"claude:live-1": "Live", "dead-8": "Orphan"},
        }
        svc = self.make_service(
            sessions=[{"id": "claude:live-1", "status": "idle"}],
            runs_dirs=[runs_dir],
        )
        dry = self.tick(svc, dry_run=True)
        dry_names = self.action_names(dry)
        self.assertIn("would_compact_status_previews", dry_names)
        self.assertIn("would_compact_custom_titles", dry_names)
        self.assertEqual(self.rec.writes, [])  # dry run wrote nothing
        live = self.tick(svc)
        names = self.action_names(live)
        self.assertIn("compacted_status_previews", names)
        self.assertIn("compacted_custom_titles", names)
        self.assertEqual(
            self.wolfeden_conf["status_previews"],
            {"claude:live-1": "Preview", "pin-9": "Pinned", "on-disk-9": "OnDisk"},
        )
        self.assertEqual(self.wolfeden_conf["custom_titles"], {"claude:live-1": "Live"})
        removed = {i for a in self.actions_for(live, "compacted_status_previews") for i in a["ids"]}
        self.assertEqual(removed, {"dead-9"})

    def test_closed_councils_and_tasks_archived_live_ones_untouched(self):
        councils = self.tmp / "councils.json"
        _write_json(
            councils,
            {
                "councils": {
                    "c-old": {"status": "completed", "updated_at": self.old},
                    "c-run": {"status": "running", "updated_at": self.old},
                    "c-fresh": {"status": "done", "updated_at": self.recent},
                    "c-already": {"status": "done", "archived": True, "updated_at": self.old},
                }
            },
        )
        tasks = self.tmp / "tasks.json"
        _write_json(
            tasks,
            {
                "tasks": {
                    "t-done": {"status": "done", "closed_at": self.old},
                    "t-open": {"status": "open", "updated_at": self.old},
                    "t-ip": {"status": "in_progress", "updated_at": self.old},
                    "t-blocked": {"status": "blocked", "updated_at": self.old},
                    "t-fresh": {"status": "done", "closed_at": self.recent},
                }
            },
        )
        svc = self.make_service(councils_path=councils, tasks_path=tasks)
        res = self.tick(svc)
        names = self.action_names(res)
        self.assertIn("archived_council", names)
        self.assertIn("archived_task", names)
        self.assertEqual([a["id"] for a in self.actions_for(res, "archived_council")], ["c-old"])
        self.assertEqual([a["id"] for a in self.actions_for(res, "archived_task")], ["t-done"])
        cdata = json.loads(councils.read_text(encoding="utf-8"))["councils"]
        tdata = json.loads(tasks.read_text(encoding="utf-8"))["tasks"]
        self.assertTrue(cdata["c-old"]["archived"])
        self.assertTrue(cdata["c-old"]["archived_at"])
        self.assertNotIn("archived", cdata["c-run"])
        self.assertNotIn("archived", cdata["c-fresh"])
        self.assertIs(cdata["c-already"]["archived"], True)  # already archived: silently skipped
        self.assertNotIn("archived_at", cdata["c-already"])
        self.assertTrue(tdata["t-done"]["archived"])
        for key in ("t-open", "t-ip", "t-blocked", "t-fresh"):
            self.assertNotIn("archived", tdata[key])
        skips = {(s.get("id"), s.get("reason")) for s in res["skipped"] if s.get("phase") == "surfaces"}
        self.assertIn(("c-run", "active_surface"), skips)
        self.assertIn(("c-fresh", "below_age_threshold"), skips)
        self.assertIn(("t-open", "active_task"), skips)
        self.assertIn(("t-ip", "active_task"), skips)
        self.assertIn(("t-blocked", "active_task"), skips)
        self.assertIn(("t-fresh", "below_age_threshold"), skips)

    def test_finished_logs_and_orphan_checkpoints_pruned(self):
        log_dir = self.tmp / "bglogs"
        log_dir.mkdir()
        ck_dir = self.tmp / "cps"
        ck_dir.mkdir()
        bg_active = log_dir / "bg-active.log"
        bg_active.write_text("x", encoding="utf-8", newline="\n")
        _touch(bg_active, self.old)
        bg_old = log_dir / "bg-old.log"
        bg_old.write_text("x", encoding="utf-8", newline="\n")
        _touch(bg_old, self.old)
        bg_new = log_dir / "bg-new.log"
        bg_new.write_text("x", encoding="utf-8", newline="\n")
        _touch(bg_new, self.recent)
        bg_txt = log_dir / "bg-old.txt"
        bg_txt.write_text("x", encoding="utf-8", newline="\n")
        _touch(bg_txt, self.old)
        live_ck = ck_dir / "claude_live-ck.json"
        live_ck.write_text("{}", encoding="utf-8", newline="\n")
        _touch(live_ck, self.old)
        orphan_ck = ck_dir / "orphan-ck.json"
        orphan_ck.write_text("{}", encoding="utf-8", newline="\n")
        _touch(orphan_ck, self.old)
        fresh_ck = ck_dir / "fresh-ck.json"
        fresh_ck.write_text("{}", encoding="utf-8", newline="\n")
        _touch(fresh_ck, self.recent)
        svc = self.make_service(
            sessions=[{"id": "claude:live-ck", "archived": False, "status": "idle"}],
            tasks_log_dir=log_dir,
            active_bg={"bg-active"},
            checkpoints_dir=ck_dir,
        )
        res = self.tick(svc)
        names = self.action_names(res)
        self.assertIn("pruned_task_log", names)
        self.assertIn("pruned_checkpoint", names)
        self.assertEqual([a["file"] for a in self.actions_for(res, "pruned_task_log")], ["bg-old.log"])
        self.assertEqual([a["file"] for a in self.actions_for(res, "pruned_checkpoint")], ["orphan-ck.json"])
        self.assertFalse(bg_old.exists())
        self.assertFalse(orphan_ck.exists())
        self.assertTrue(bg_active.exists())  # active bg task kept
        self.assertTrue(bg_new.exists())  # recent kept
        self.assertTrue(bg_txt.exists())  # not a .log
        self.assertTrue(live_ck.exists())  # live session checkpoint kept
        self.assertTrue(fresh_ck.exists())  # recent kept
        skips = {(s.get("reason"), s.get("file")) for s in res["skipped"] if s.get("phase") == "surfaces"}
        self.assertIn(("active_bg_task", "bg-active.log"), skips)
        self.assertIn(("below_age_threshold", "bg-new.log"), skips)
        self.assertIn(("below_age_threshold", "fresh-ck.json"), skips)

    def test_old_artifacts_pruned_recent_and_protected_kept(self):
        cfg_dir = self.tmp / "cfgdir"
        cfg_dir.mkdir()
        old_tmp = cfg_dir / ".wolfeden.json.tmp.4242.4242"
        old_tmp.write_text("{}", encoding="utf-8", newline="\n")
        _touch(old_tmp, self.old)
        fresh_tmp = cfg_dir / ".fresh.tmp.1.1"
        fresh_tmp.write_text("{}", encoding="utf-8", newline="\n")
        _touch(fresh_tmp, self.recent)
        runs_dir = self.tmp / "runs"
        runs_dir.mkdir()
        old_meta_tmp = runs_dir / ".run-5.meta.json.tmp.9.9"
        old_meta_tmp.write_text("{}", encoding="utf-8", newline="\n")
        _touch(old_meta_tmp, self.old)
        orphan_prompt = runs_dir / "run-7.prompt.txt"
        orphan_prompt.write_text("p", encoding="utf-8", newline="\n")
        _touch(orphan_prompt, self.old)
        kept_prompt = runs_dir / "run-6.prompt.txt"
        kept_prompt.write_text("p", encoding="utf-8", newline="\n")
        _touch(kept_prompt, self.old)
        kept_meta = runs_dir / "run-6.meta.json"
        kept_meta.write_text("{}", encoding="utf-8", newline="\n")
        _touch(kept_meta, self.old)
        fresh_prompt = runs_dir / "run-8.prompt.txt"
        fresh_prompt.write_text("p", encoding="utf-8", newline="\n")
        _touch(fresh_prompt, self.recent)
        projroot = self.tmp / "projroot"
        scratch = projroot / ".wolfepack-tmp"
        (scratch / "notes").mkdir(parents=True)
        junk = scratch / "scratch.log"
        junk.write_text("j", encoding="utf-8", newline="\n")
        _touch(junk, self.old)
        deep = scratch / "notes" / "deep.md"
        deep.write_text("d", encoding="utf-8", newline="\n")
        _touch(deep, self.old)
        recent_scratch = scratch / "recent.txt"
        recent_scratch.write_text("r", encoding="utf-8", newline="\n")
        _touch(recent_scratch, self.recent)
        svc = self.make_service(
            projects={"proj-a": {"root_cwd": str(projroot)}},
            config_dir=cfg_dir,
            runs_dirs=[runs_dir],
        )
        res = self.tick(svc)
        names = self.action_names(res)
        self.assertEqual(names.count("pruned_temp_file"), 2)
        self.assertEqual(names.count("pruned_orphan_prompt"), 1)
        self.assertEqual(names.count("pruned_workspace_tmp"), 2)
        self.assertFalse(old_tmp.exists())
        self.assertFalse(old_meta_tmp.exists())
        self.assertFalse(orphan_prompt.exists())
        self.assertFalse(junk.exists())
        self.assertFalse(deep.exists())
        self.assertTrue(fresh_tmp.exists())
        self.assertTrue(kept_prompt.exists())
        self.assertTrue(kept_meta.exists())
        self.assertTrue(fresh_prompt.exists())
        self.assertTrue(recent_scratch.exists())

    def test_old_closed_bead_link_pruned_beads_dir_intact(self):
        projroot = self.tmp / "projroot"
        beads_dir = projroot / ".beads"
        beads_dir.mkdir(parents=True)
        beads_db = beads_dir / "beads.db"
        beads_db.write_text("BEADS-DB", encoding="utf-8", newline="\n")
        scratch = projroot / ".wolfepack-tmp"
        (scratch / ".beads").mkdir(parents=True)
        overlay = scratch / ".beads" / "overlay.db"
        overlay.write_text("OVERLAY", encoding="utf-8", newline="\n")
        _touch(overlay, self.old)
        junk = scratch / "junk.log"
        junk.write_text("j", encoding="utf-8", newline="\n")
        _touch(junk, self.old)
        projects_dir = self.tmp / "projects"
        (projects_dir / "proj-1").mkdir(parents=True)
        links_file = projects_dir / "proj-1" / "beads-links.json"
        closed_old = self.old - 20 * DAY
        closed_recent = self.now - 2 * DAY
        _write_json(
            links_file,
            {
                "project_id": "proj-1",
                "links": {
                    "bead-old": {"thread_ids": ["thr-old"], "closed_at": closed_old},
                    "bead-recent": {"thread_ids": ["thr-recent"], "closed_at": closed_recent},
                    "bead-open": {"thread_ids": ["thr-open"]},
                },
            },
        )
        beads_db_before = beads_db.read_bytes()
        overlay_before = overlay.read_bytes()
        svc = self.make_service(
            projects={"proj-1": {"root_cwd": str(projroot)}},
            projects_dir=projects_dir,
            beads=[
                {"id": "bead-old", "status": "closed", "closed_at": closed_old},
                {"id": "bead-recent", "status": "closed", "closed_at": closed_recent},
                {"id": "bead-open", "status": "open"},
            ],
        )
        res = self.tick(svc)
        self.assertIn("removed_stale_bead_link", self.action_names(res))
        removed = self.actions_for(res, "removed_stale_bead_link")[0]
        self.assertEqual((removed["project_id"], removed["bead_id"]), ("proj-1", "bead-old"))
        after = json.loads(links_file.read_text(encoding="utf-8"))
        self.assertEqual(after["project_id"], "proj-1")
        self.assertEqual(set(after["links"]), {"bead-recent", "bead-open"})
        skips = {(s.get("bead_id"), s.get("reason")) for s in res["skipped"] if s.get("phase") == "beads_links"}
        self.assertIn(("bead-recent", "below_age_threshold"), skips)
        self.assertIn(("bead-open", "bead_not_closed"), skips)
        # .beads/ is 100% intact even though the overlay scratch was cleaned
        self.assertEqual(beads_db.read_bytes(), beads_db_before)
        self.assertEqual(overlay.read_bytes(), overlay_before)
        self.assertFalse(junk.exists())  # the artifacts phase did run


# ---------------------------------------------------------------------------
# 4. Worktrees guardrails (mocked git_runner)
# ---------------------------------------------------------------------------


class TestJanitorWorktreesGuardrails(_JanitorTestBase):
    def _repo(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        wt1 = self.tmp / "wt-one"
        wt1.mkdir()
        return repo, wt1

    def _svc(self, fake, repo, sessions=None, **kw):
        return self.make_service(
            sessions=sessions,
            projects={"proj-wt": {"root_cwd": str(repo)}},
            git_runner=fake,
            **kw,
        )

    def test_primary_worktree_skipped(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            merged=True,
            commit_ts=self.old,
        )
        svc = self._svc(fake, repo)
        res = self.tick(svc, overrides={"prune_merged_worktrees": True})
        reported_paths = {e["path"] for e in res["worktrees_report"]}
        skipped_paths = {s.get("path") for s in res["skipped"] if s.get("phase") == "worktrees"}
        self.assertNotIn(str(repo), reported_paths)
        self.assertNotIn(str(repo), skipped_paths)
        self.assertIn(str(wt1), reported_paths)
        # also when the primary is NOT index 0: path==root still counts as primary
        fake2 = _FakeGit(
            porcelain_text=_porcelain(
                (wt1, "bbb2222", "feat/one"),
                (repo, "aaa1111", "main"),
            ),
            merged=True,
            commit_ts=self.old,
        )
        svc2 = self._svc(fake2, repo)
        res2 = self.tick(svc2, overrides={"prune_merged_worktrees": True})
        reported2 = {e["path"] for e in res2["worktrees_report"]}
        skipped2 = {s.get("path") for s in res2["skipped"] if s.get("phase") == "worktrees"}
        self.assertNotIn(str(repo), reported2)
        self.assertNotIn(str(repo), skipped2)
        self.assertNotIn(str(wt1), reported2)  # index 0 -> silently primary

    def test_dirty_worktree_never_removed(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            dirty={_jan._norm_cwd_key(wt1): " M tracked.txt\n"},
            merged=True,
            commit_ts=self.old,
        )
        svc = self._svc(fake, repo)
        res = self.tick(svc, overrides={"prune_merged_worktrees": True})
        wt_skips = [s for s in res["skipped"] if s.get("phase") == "worktrees" and s.get("path") == str(wt1)]
        self.assertEqual([s["reason"] for s in wt_skips], ["worktree_dirty"])
        self.assertEqual(fake.removed, [])
        self.assertEqual(res["actions"], [])
        self.assertEqual(self.rec.git_calls, [])
        # merge checks never run for a dirty worktree
        self.assertNotIn("merge-base", [a[0] for a, _c in fake.calls])

    def test_unmerged_worktree_never_removed(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            merged=False,
            commit_ts=self.old,
        )
        svc = self._svc(fake, repo)
        res = self.tick(svc, overrides={"prune_merged_worktrees": True})
        wt_skips = [s for s in res["skipped"] if s.get("phase") == "worktrees" and s.get("path") == str(wt1)]
        self.assertEqual([s["reason"] for s in wt_skips], ["worktree_unmerged"])
        self.assertEqual(fake.removed, [])
        self.assertEqual(res["worktrees_report"], [])

    def test_bound_session_cwd_never_removed(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            merged=True,
            commit_ts=self.old,
        )
        svc = self._svc(
            fake,
            repo,
            sessions=[{"id": "sess-bound", "role": "alpha", "cwd": str(wt1), "status": "idle"}],
        )
        res = self.tick(svc, overrides={"prune_merged_worktrees": True})
        wt_skips = [s for s in res["skipped"] if s.get("phase") == "worktrees" and s.get("path") == str(wt1)]
        self.assertEqual([s["reason"] for s in wt_skips], ["worktree_bound_to_session"])
        self.assertEqual(fake.removed, [])
        self.assertEqual(res["worktrees_report"], [])

    def test_default_prune_false_reports_only_never_removes(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            merged=True,
            commit_ts=self.old,
        )
        svc = self._svc(fake, repo)  # default prune_merged_worktrees=False
        res = self.tick(svc)
        self.assertEqual(res["summary"]["worktrees_reported"], 1)
        self.assertEqual(len(res["worktrees_report"]), 1)
        entry = res["worktrees_report"][0]
        self.assertEqual(entry["path"], str(wt1))
        self.assertEqual(entry["branch"], "feat/one")
        self.assertEqual(entry["head"], "bbb2222")
        self.assertIs(entry["merged"], True)
        self.assertIs(entry["dirty"], False)
        self.assertAlmostEqual(entry["age_hours"], 48.0, places=1)
        wt_skips = [s for s in res["skipped"] if s.get("phase") == "worktrees" and s.get("path") == str(wt1)]
        self.assertEqual([s["reason"] for s in wt_skips], ["report_only_default"])
        self.assertEqual(fake.removed, [])
        self.assertNotIn("worktree", [a[0] for a, _c in fake.calls if a[:1] == ["worktree"] and a[1:2] == ["remove"]])
        self.assertEqual([a for a in fake.all_args() if a in ("-f", "--force")], [])

    def test_dry_run_with_prune_true_removes_nothing(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            merged=True,
            commit_ts=self.old,
        )
        svc = self._svc(fake, repo)
        res = self.tick(svc, dry_run=True, overrides={"prune_merged_worktrees": True})
        self.assertIn("would_remove_worktree", self.action_names(res))
        self.assertNotIn("removed_worktree", self.action_names(res))
        self.assertEqual(fake.removed, [])
        remove_calls = [a for a, _c in fake.calls if a[:2] == ["worktree", "remove"]]
        self.assertEqual(remove_calls, [])
        self.assertEqual(res["summary"]["dry_run"], True)

    def test_live_prune_true_removes_without_force(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            merged=True,
            commit_ts=self.old,
        )
        svc = self._svc(fake, repo)
        res = self.tick(svc, dry_run=False, overrides={"prune_merged_worktrees": True})
        self.assertIn("removed_worktree", self.action_names(res))
        self.assertEqual(fake.removed, [str(wt1)])
        remove_calls = [a for a, _c in fake.calls if a[:2] == ["worktree", "remove"]]
        self.assertEqual(remove_calls, [["worktree", "remove", str(wt1)]])
        self.assertEqual([a for a in fake.all_args() if a in ("-f", "--force")], [])

    def test_remove_failure_is_reported_not_raised(self):
        repo, wt1 = self._repo()
        fake = _FakeGit(
            porcelain_text=_porcelain(
                (repo, "aaa1111", "main"),
                (wt1, "bbb2222", "feat/one"),
            ),
            merged=True,
            commit_ts=self.old,
            remove_rc=1,
        )
        svc = self._svc(fake, repo)
        res = self.tick(svc, overrides={"prune_merged_worktrees": True})
        self.assertTrue(res["ok"])
        self.assertIn("worktree_remove_failed", self.action_names(res))
        failed = self.actions_for(res, "worktree_remove_failed")[0]
        self.assertEqual(failed["path"], str(wt1))
        self.assertEqual(fake.removed, [str(wt1)])


# ---------------------------------------------------------------------------
# 5. Dry-run, idempotency, budget, single-flight and audit
# ---------------------------------------------------------------------------


class TestJanitorDryRunIdempotencyBudgetAndAudit(_JanitorTestBase):
    def _full_stale_fixture(self):
        """One service with something stale for every phase."""
        self.councils = self.tmp / "councils.json"
        _write_json(self.councils, {"councils": {"c-old": {"status": "completed", "updated_at": self.old}}})
        self.tasks = self.tmp / "tasks.json"
        _write_json(self.tasks, {"tasks": {"t-done": {"status": "done", "closed_at": self.old}}})
        self.log_dir = self.tmp / "bglogs"
        self.log_dir.mkdir()
        self.old_log = self.log_dir / "old-job.log"
        self.old_log.write_text("x\n", encoding="utf-8", newline="\n")
        _touch(self.old_log, self.old)
        self.ck_dir = self.tmp / "cps"
        self.ck_dir.mkdir()
        self.orphan_ck = self.ck_dir / "orphan-ck.json"
        self.orphan_ck.write_text("{}", encoding="utf-8", newline="\n")
        _touch(self.orphan_ck, self.old)
        self.cfg_dir = self.tmp / "cfgdir"
        self.cfg_dir.mkdir()
        self.old_tmp = self.cfg_dir / ".wolfeden.json.tmp.1.1"
        self.old_tmp.write_text("{}", encoding="utf-8", newline="\n")
        _touch(self.old_tmp, self.old)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.orphan_prompt = self.runs_dir / "run-1.prompt.txt"
        self.orphan_prompt.write_text("p\n", encoding="utf-8", newline="\n")
        _touch(self.orphan_prompt, self.old)
        self.projroot = self.tmp / "projroot"
        scratch = self.projroot / ".wolfepack-tmp"
        scratch.mkdir(parents=True)
        self.junk = scratch / "junk.log"
        self.junk.write_text("j\n", encoding="utf-8", newline="\n")
        _touch(self.junk, self.old)
        self.projects_dir = self.tmp / "projects"
        pd = self.projects_dir / "proj-1"
        pd.mkdir(parents=True)
        self.links_file = pd / "beads-links.json"
        self.closed_old = self.old - 20 * DAY
        _write_json(
            self.links_file,
            {"project_id": "proj-1", "links": {"bead-old": {"thread_ids": ["thr-old"], "closed_at": self.closed_old}}},
        )
        self.sessions = [{"id": "pup-arch", "role": "pup", "status": "done", "last_activity": self.old}]
        self.beads_list = [{"id": "bead-old", "status": "closed", "closed_at": self.closed_old}]
        return self.make_service(
            sessions=self.sessions,
            projects={"proj-1": {"root_cwd": str(self.projroot)}},
            projects_dir=self.projects_dir,
            beads=self.beads_list,
            councils_path=self.councils,
            tasks_path=self.tasks,
            tasks_log_dir=self.log_dir,
            checkpoints_dir=self.ck_dir,
            config_dir=self.cfg_dir,
            runs_dirs=[self.runs_dir],
        )

    def _fixture_files(self):
        return self.snapshot(
            self.councils,
            self.tasks,
            self.old_log,
            self.orphan_ck,
            self.old_tmp,
            self.orphan_prompt,
            self.junk,
            self.links_file,
        )

    def test_dry_run_previews_everything_and_changes_nothing(self):
        svc = self._full_stale_fixture()
        before = self._fixture_files()
        conf_before = json.dumps(self.wolfeden_conf, sort_keys=True)
        res = self.tick(svc, dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["ok"])
        names = set(self.action_names(res))
        for expected in (
            "would_archive_thread",
            "would_archive_council",
            "would_archive_task",
            "would_prune_task_log",
            "would_prune_checkpoint",
            "would_prune_temp_file",
            "would_prune_orphan_prompt",
            "would_prune_workspace_tmp",
            "would_remove_stale_bead_link",
        ):
            self.assertIn(expected, names)
        for name in names:
            self.assertTrue(name.startswith("would_"), f"non-preview action in dry run: {name}")
        self.assertEqual(self._fixture_files(), before)  # byte-identical
        self.assertEqual(json.dumps(self.wolfeden_conf, sort_keys=True), conf_before)
        self.assertEqual(self.rec.set_archived_calls, [])
        self.assertEqual(self.rec.writes, [])
        lines = _read_lines(self.janitor_audit_path)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0]["dry_run"])
        self.assertEqual(lines[0]["summary"]["dry_run"], True)

    def test_live_tick_then_immediate_second_tick_is_idempotent(self):
        svc = self._full_stale_fixture()
        res1 = self.tick(svc, dry_run=False)
        self.assertFalse(res1["dry_run"])
        self.assertGreaterEqual(res1["summary"]["actions"], 9)
        # everything was actually cleaned
        self.assertFalse(self.old_log.exists())
        self.assertFalse(self.orphan_ck.exists())
        self.assertFalse(self.old_tmp.exists())
        self.assertFalse(self.orphan_prompt.exists())
        self.assertFalse(self.junk.exists())
        cdata = json.loads(self.councils.read_text(encoding="utf-8"))["councils"]
        tdata = json.loads(self.tasks.read_text(encoding="utf-8"))["tasks"]
        self.assertTrue(cdata["c-old"]["archived"])
        self.assertTrue(tdata["t-done"]["archived"])
        after_links = json.loads(self.links_file.read_text(encoding="utf-8"))
        self.assertEqual(after_links["links"], {})
        self.assertIn("pup-arch", self.wolfeden_conf["archived_ids"])
        conf1 = json.dumps(self.wolfeden_conf, sort_keys=True)
        files1 = self._fixture_files()
        res2 = self.tick(svc, dry_run=False)
        self.assertEqual(res2["summary"]["actions"], 0)  # idempotent
        self.assertEqual(res2["actions"], [])
        self.assertEqual(json.dumps(self.wolfeden_conf, sort_keys=True), conf1)
        self.assertEqual(self._fixture_files(), files1)
        self.assertEqual(len(_read_lines(self.janitor_audit_path)), 2)

    def test_budget_caps_actions_and_later_ticks_drain(self):
        log_dir = self.tmp / "budget-logs"
        log_dir.mkdir()
        for n in ("a.log", "b.log", "c.log", "d.log", "e.log", "f.log"):
            p = log_dir / n
            p.write_text("x\n", encoding="utf-8", newline="\n")
            _touch(p, self.old)
        svc = self.make_service(tasks_log_dir=log_dir)
        r1 = self.tick(svc, overrides={"max_items_per_tick": 2})
        self.assertEqual(r1["budget"]["limit"], 2)
        self.assertEqual(r1["budget"]["used"], 2)
        self.assertIs(r1["budget"]["truncated"], True)
        self.assertIs(r1["summary"]["truncated"], True)
        self.assertEqual(sorted(a["file"] for a in r1["actions"]), ["a.log", "b.log"])
        exhausted = [s for s in r1["skipped"] if s.get("reason") == "budget_exhausted"]
        self.assertEqual(len(exhausted), 4)
        # the budget is per tick: the next tick starts fresh and drains the rest
        r2 = self.tick(svc)
        self.assertEqual(
            sorted(a["file"] for a in r2["actions"]),
            ["c.log", "d.log", "e.log", "f.log"],
        )
        self.assertIs(r2["budget"]["truncated"], False)
        self.assertEqual([p.name for p in log_dir.iterdir()], [])

    def test_single_flight_lock_rejects_concurrent_tick(self):
        svc = self.make_service()
        with svc._run_lock:
            status = svc.get_status()
            self.assertTrue(status["running"])
            res = svc.run_tick(dry_run=True, now_ts=self.now)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "already_running")
        self.assertTrue(res["dry_run"])
        self.assertFalse(self.janitor_audit_path.exists())  # rejected run is not audited
        res2 = self.tick(svc, dry_run=True)
        self.assertTrue(res2["ok"])
        self.assertTrue(self.janitor_audit_path.is_file())

    def test_overrides_are_validated_before_running(self):
        svc = self.make_service()
        with self.assertRaises(ValueError):
            svc.run_tick(overrides={"bogus": 1}, now_ts=self.now)
        with self.assertRaises(ValueError):
            svc.run_tick(overrides={"max_items_per_tick": 0}, now_ts=self.now)
        with self.assertRaises(ValueError):
            svc.run_tick(overrides="nope", now_ts=self.now)
        res = svc.run_tick(overrides={"max_items_per_tick": 2}, dry_run=True, now_ts=self.now)
        self.assertTrue(res["ok"])
        self.assertEqual(res["budget"]["limit"], 2)

    def test_audit_is_append_only_and_newest_first(self):
        svc = self.make_service()
        self.tick(svc, dry_run=True, trigger="manual")
        self.tick(svc, dry_run=False, trigger="cron")
        lines = _read_lines(self.janitor_audit_path)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["trigger"], "manual")
        self.assertTrue(lines[0]["dry_run"])
        self.assertEqual(lines[1]["trigger"], "cron")
        self.assertFalse(lines[1]["dry_run"])
        first_two_run_ids = [l["run_id"] for l in lines]
        for entry in lines:
            self.assertTrue(entry["run_id"].startswith("janitor-"))
            self.assertTrue(entry["ts"])
            self.assertIn("summary", entry)
            self.assertIn("budget", entry)
            self.assertIn("actions", entry)
        svc.append_audit({"run_id": "extra-1"})
        svc.append_audit({"run_id": "extra-2"})
        lines2 = _read_lines(self.janitor_audit_path)
        self.assertEqual(len(lines2), 4)
        self.assertEqual([l["run_id"] for l in lines2[:2]], first_two_run_ids)  # never truncated
        entries = svc.read_recent_audit(limit=2)
        self.assertEqual([e["run_id"] for e in entries], ["extra-2", "extra-1"])
        self.assertEqual(svc.read_recent_audit(limit=1)[0]["run_id"], "extra-2")


# ---------------------------------------------------------------------------
# 6. Scheduler integration, HTTP API and UI wiring
# ---------------------------------------------------------------------------


class TestJanitorSchedulerApiAndUI(_JanitorTestBase):
    # -- shared HTTP setup -----------------------------------------------------

    def setUp(self) -> None:
        super().setUp()
        for key in (
            "WOLFEPACK_JANITOR_CONFIG_FILE",
            "WOLFEPACK_JANITOR_AUDIT_FILE",
            "WOLFEPACK_SCHEDULES_FILE",
        ):
            saved = os.environ.get(key)
            self.addCleanup(self._restore_env, key, saved)
        os.environ["WOLFEPACK_JANITOR_CONFIG_FILE"] = str(self.janitor_cfg_path)
        os.environ["WOLFEPACK_JANITOR_AUDIT_FILE"] = str(self.janitor_audit_path)
        os.environ["WOLFEPACK_SCHEDULES_FILE"] = str(self.tmp / "schedules.json")
        self.addCleanup(setattr, _srv, "_JANITOR_SERVICE", None)
        self.addCleanup(setattr, _srv, "_CRON_SCHEDULER", None)
        self.addCleanup(setattr, _srv, "DEMO_MODE", _srv.DEMO_MODE)
        _srv._JANITOR_SERVICE = None
        _srv._CRON_SCHEDULER = None
        self.log_dir = self.tmp / "bglogs"
        self.log_dir.mkdir()
        self.svc = self.make_service(
            tasks_log_dir=self.log_dir,
            get_scheduler=lambda: _srv._CRON_SCHEDULER,
        )
        _srv._JANITOR_SERVICE = self.svc

    @staticmethod
    def _restore_env(key, value):
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def _start_server(self):
        httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        def stop():
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

        self.addCleanup(stop)
        return f"http://127.0.0.1:{port}"

    @staticmethod
    def _req(base, method, path, body=None):
        data = None
        headers = {
            "Content-Type": "application/json",
            _srv.HUMAN_SESSION_HEADER: _srv.get_human_session_token(),
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}

    # -- scheduler integration ---------------------------------------------------

    def test_ensure_janitor_schedule_idempotent_and_disabled_by_default(self):
        store = self.tmp / "sched-unit.json"
        sched = _sched.CronScheduler(store)
        rec = _jan.ensure_janitor_schedule(sched, None)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["id"], "builtin-janitor")
        self.assertEqual(rec["name"], "Safe Janitor Hygiene")
        self.assertEqual(rec["cron"], "15 */6 * * *")
        self.assertIs(rec["enabled"], False)  # conservative default
        self.assertEqual(rec["action_type"], "janitor")
        self.assertIs(rec["builtin"], True)
        # idempotent: repeated ensure does not duplicate the schedule
        _jan.ensure_janitor_schedule(sched, {"enabled": True, "cron": "0 9 * * *"})
        _jan.ensure_janitor_schedule(sched, None)
        stored = json.loads(store.read_text(encoding="utf-8"))["schedules"]
        self.assertEqual(len([s for s in stored if s.get("id") == "builtin-janitor"]), 1)
        # sync aligns the built-in schedule with the config
        synced = _jan.sync_janitor_schedule(sched, {"enabled": True, "cron": "0 9 * * *"})
        self.assertIs(synced["enabled"], True)
        self.assertEqual(synced["cron"], "0 9 * * *")
        stored2 = json.loads(store.read_text(encoding="utf-8"))["schedules"]
        self.assertEqual(len([s for s in stored2 if s.get("id") == "builtin-janitor"]), 1)

    def test_delete_builtin_and_missing_schedule(self):
        store = self.tmp / "sched-del.json"
        sched = _sched.CronScheduler(store)
        _jan.ensure_janitor_schedule(sched, None)
        with self.assertRaises(ValueError) as cm:
            sched.delete_schedule("builtin-janitor")
        self.assertIn("built-in", str(cm.exception).lower())
        with self.assertRaises(LookupError):
            sched.delete_schedule("does-not-exist")
        stored = json.loads(store.read_text(encoding="utf-8"))["schedules"]
        self.assertTrue(any(s.get("id") == "builtin-janitor" for s in stored))

    def test_tick_fires_janitor_runner_when_enabled(self):
        store = self.tmp / "sched-tick.json"
        fired = []

        def runner(sched_for_run):
            fired.append(dict(sched_for_run))
            return {"ok": True}

        sched = _sched.CronScheduler(store, janitor_runner=runner)
        now = datetime.datetime(2026, 12, 19, 10, 0)
        sched.ensure_builtin_schedule(
            "builtin-janitor",
            {
                "name": "Safe Janitor Hygiene",
                "cron": "* * * * *",
                "enabled": False,
                "action_type": "janitor",
                "trigger_on": "always",
                "check_cmd": "",
                "builtin": True,
            },
        )
        sched.tick(now, async_dispatch=False)
        self.assertEqual(fired, [])  # disabled: never fires
        sched.update_schedule("builtin-janitor", {"enabled": True})
        sched.tick(now, async_dispatch=False)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["id"], "builtin-janitor")
        self.assertEqual(fired[0]["action_type"], "janitor")
        sched.tick(now, async_dispatch=False)
        self.assertEqual(len(fired), 1)  # same minute: no refire
        sched.tick(datetime.datetime(2026, 12, 19, 10, 1), async_dispatch=False)
        self.assertEqual(len(fired), 2)  # next matching minute fires again
        sched.update_schedule("builtin-janitor", {"enabled": False})
        sched.tick(datetime.datetime(2026, 12, 19, 10, 2), async_dispatch=False)
        self.assertEqual(len(fired), 2)  # disabled again: stays quiet

    def test_schedule_helper_edge_cases(self):
        self.assertIsNone(_jan.ensure_janitor_schedule(None, None))
        self.assertIsNone(_jan.ensure_janitor_schedule(object(), None))
        self.assertIsNone(_jan.sync_janitor_schedule(None, {"enabled": True}))

    # -- HTTP API -----------------------------------------------------------------

    def test_http_status_endpoint(self):
        base = self._start_server()
        code, data = self._req(base, "GET", "/api/janitor/status")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertIs(data["enabled"], False)
        self.assertEqual(data["cron"], "15 */6 * * *")
        self.assertIs(data["dry_run_default"], True)
        self.assertFalse(data["running"])
        self.assertIsNone(data["last_run"])
        self.assertEqual(data["recent_audit"], [])
        self.assertEqual(data["config_path"], str(self.janitor_cfg_path))
        self.assertEqual(data["audit_path"], str(self.janitor_audit_path))
        self.assertEqual(data["schedule_id"], "builtin-janitor")
        self.assertIn("config", data)
        self.assertIs(data["config"]["enabled"], False)
        self.assertEqual(data["config"]["cron"], "15 */6 * * *")
        schedule = data["schedule"]
        self.assertIsNotNone(schedule)
        self.assertEqual(schedule["id"], "builtin-janitor")
        self.assertIs(schedule["builtin"], True)
        self.assertIs(schedule["enabled"], False)
        self.assertEqual(schedule["action_type"], "janitor")
        # the built-in schedule was persisted into the (temp) store
        store = json.loads((self.tmp / "schedules.json").read_text(encoding="utf-8"))
        self.assertTrue(any(s.get("id") == "builtin-janitor" for s in store["schedules"]))

    def test_http_config_patch_endpoint(self):
        base = self._start_server()
        code, _ = self._req(base, "GET", "/api/janitor/status")  # builds the scheduler
        self.assertEqual(code, 200)
        patch = {
            "enabled": True,
            "cron": "0 9 * * *",
            "min_idle_hours": 12.0,
            "min_closed_bead_days": 7.0,
            "max_items_per_tick": 10,
            "dry_run_default": False,
            "prune_merged_worktrees": True,
        }
        code, res = self._req(base, "PATCH", "/api/janitor/config", patch)
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["config"]["enabled"], True)
        self.assertEqual(res["config"]["cron"], "0 9 * * *")
        self.assertEqual(res["config"]["min_idle_hours"], 12.0)
        self.assertEqual(res["config"]["min_closed_bead_days"], 7.0)
        self.assertEqual(res["config"]["max_items_per_tick"], 10)
        self.assertIs(res["config"]["dry_run_default"], False)
        self.assertIs(res["config"]["prune_merged_worktrees"], True)
        self.assertEqual(res["schedule"]["id"], "builtin-janitor")
        # persisted
        on_disk = json.loads(self.janitor_cfg_path.read_text(encoding="utf-8"))
        self.assertIs(on_disk["enabled"], True)
        self.assertEqual(on_disk["cron"], "0 9 * * *")
        # schedule synced through the live scheduler
        code2, status = self._req(base, "GET", "/api/janitor/status")
        self.assertEqual(code2, 200)
        self.assertIs(status["enabled"], True)
        self.assertIs(status["schedule"]["enabled"], True)
        self.assertEqual(status["schedule"]["cron"], "0 9 * * *")
        # invalid patches -> 400 and no file change
        before = self.janitor_cfg_path.read_bytes()
        for bad in ({"nope": 1}, {"min_idle_hours": True}, {"cron": "61 * * * *"}, {"max_items_per_tick": 0}):
            code3, _ = self._req(base, "PATCH", "/api/janitor/config", bad)
            self.assertEqual(code3, 400, f"expected 400 for {bad}")
        self.assertEqual(self.janitor_cfg_path.read_bytes(), before)

    def test_http_run_endpoint_dry_then_live(self):
        base = self._start_server()
        seed = self.log_dir / "job-1.log"
        seed.write_text("x\n", encoding="utf-8", newline="\n")
        _touch(seed, self.old)
        # dry run
        code, res = self._req(base, "POST", "/api/janitor/run?sync=1", {"dry_run": True})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertIn("summary", res)
        self.assertIn("would_prune_task_log", [a.get("action") for a in res["actions"]])
        self.assertTrue(seed.exists())
        self.assertEqual(len(_read_lines(self.janitor_audit_path)), 1)
        # live run
        code, res = self._req(base, "POST", "/api/janitor/run?sync=1", {"dry_run": False})
        self.assertEqual(code, 200)
        self.assertFalse(res["dry_run"])
        self.assertIn("pruned_task_log", [a.get("action") for a in res["actions"]])
        self.assertFalse(seed.exists())
        self.assertEqual(len(_read_lines(self.janitor_audit_path)), 2)
        # empty body falls back to dry_run_default (True)
        code, res = self._req(base, "POST", "/api/janitor/run?sync=1", {})
        self.assertEqual(code, 200)
        self.assertTrue(res["dry_run"])
        self.assertEqual(len(_read_lines(self.janitor_audit_path)), 3)
        # overrides reach the tick budget
        code, res = self._req(
            base, "POST", "/api/janitor/run?sync=1", {"dry_run": True, "overrides": {"max_items_per_tick": 3}}
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["budget"]["limit"], 3)
        self.assertEqual(len(_read_lines(self.janitor_audit_path)), 4)
        # status reflects the audit, newest first
        code, status = self._req(base, "GET", "/api/janitor/status")
        self.assertEqual(code, 200)
        recent = status["recent_audit"]
        self.assertEqual(len(recent), 4)
        self.assertTrue(recent[0]["dry_run"])  # overrides run (last)
        self.assertTrue(recent[1]["dry_run"])  # empty-body run
        self.assertFalse(recent[2]["dry_run"])  # live run
        self.assertTrue(recent[3]["dry_run"])  # first dry run

    def test_http_run_validation_and_single_flight(self):
        base = self._start_server()
        for bad in ({"dry_run": "yes"}, {"dry_run": 1}, {"overrides": {"bogus": 1}}, {"overrides": "nope"}):
            code, _ = self._req(base, "POST", "/api/janitor/run", bad)
            self.assertEqual(code, 400, f"expected 400 for {bad}")
        with self.svc._run_lock:
            code, res = self._req(base, "POST", "/api/janitor/run", {"dry_run": True})
        self.assertEqual(code, 409)
        self.assertIn("already_running", json.dumps(res))

    def test_http_demo_mode_blocks_run_and_config(self):
        base = self._start_server()
        _srv.DEMO_MODE = True
        code, _ = self._req(base, "POST", "/api/janitor/run", {"dry_run": True})
        self.assertEqual(code, 403)
        code2, _ = self._req(base, "PATCH", "/api/janitor/config", {"enabled": True})
        self.assertEqual(code2, 403)
        code3, _ = self._req(base, "GET", "/api/janitor/status")
        self.assertEqual(code3, 200)  # status stays readable in demo mode

    def test_http_delete_builtin_schedule_400(self):
        base = self._start_server()
        code, _ = self._req(base, "GET", "/api/janitor/status")
        self.assertEqual(code, 200)
        code2, res = self._req(base, "DELETE", "/api/schedules/builtin-janitor")
        self.assertEqual(code2, 400)
        self.assertIn("built-in", json.dumps(res).lower())

    # -- UI wiring -----------------------------------------------------------------

    @property
    def html(self):
        if not hasattr(self, "_html"):
            self._html = INDEX_HTML.read_text(encoding="utf-8")
        return self._html

    def test_ui_card_and_control_ids(self):
        required = (
            "janitorCard",
            "janitorDryRunBtn",
            "janitorRunNowBtn",
            "janitorToggleBtn",
            "janitorSaveConfigBtn",
            "janitorCronInput",
            "janitorMinIdleInput",
            "janitorMinBeadDaysInput",
            "janitorMaxItemsInput",
            "janitorDryRunDefaultChk",
            "janitorPruneWorktreesChk",
        )
        for elem_id in required:
            self.assertIn(f'id="{elem_id}"', self.html, f"missing #{elem_id} in index.html")

    def test_ui_api_endpoints_and_payload_keys(self):
        start_marker = "/* --- 2b. Safe Janitor (wp-63t)"
        end_marker = "/* --- 3. Bounded Memory"
        self.assertIn(start_marker, self.html)
        self.assertIn(end_marker, self.html)
        segment = self.html[self.html.index(start_marker) : self.html.index(end_marker)]
        # endpoints
        self.assertIn("/api/janitor/status", segment)
        self.assertIn("/api/janitor/run", segment)
        self.assertIn("/api/janitor/config", segment)
        self.assertIn('method: "POST"', segment)
        self.assertIn('method: "PATCH"', segment)
        # dry-run / live run bodies
        self.assertIn("dry_run: true", segment)
        self.assertIn("dry_run: false", segment)
        # exact payload keys the save-config body must carry
        for key in (
            "cron",
            "min_idle_hours",
            "min_closed_bead_days",
            "max_items_per_tick",
            "dry_run_default",
            "prune_merged_worktrees",
            "enabled",
        ):
            self.assertIn(key, segment)
        # status rendering reads the audit feed
        self.assertIn("recent_audit", segment)
        self.assertIn("window._fetchJanitorStatus", segment)

    def test_ui_file_is_lf_without_bom(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not carry a UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must use LF line endings only")

    def test_ui_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        blocks = re.findall(r"<script>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(blocks, "no inline <script> blocks found in index.html")
        js_dir = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-janitor-js-"))
        self.addCleanup(shutil.rmtree, str(js_dir), ignore_errors=True)
        for i, block in enumerate(blocks):
            script = js_dir / f"block-{i}.js"
            script.write_text(block, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(script)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node --check failed for inline script block {i}: {proc.stderr[:2000]}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)