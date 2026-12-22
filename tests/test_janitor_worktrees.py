"""Hermetic tests for the Safe Janitor worktrees phase (wp-4y0.37, Retro #2 P0).

Covers four areas from the Retro #2 fix brief:

1. ``TestJanitorLastRunHydration`` -- ``GET /api/janitor/status`` never reports
   ``last_run: null`` after a server restart while prior runs exist: the newest
   completed audit record hydrates ``last_run`` once and is cached; a genuinely
   empty (or all-malformed) audit log still reports ``None``.
2. ``TestJanitorWorktreeFastSkip`` -- the zero-subprocess fast-skip order: with
   the repo-level merged set and branch timestamps hoisted once per repo,
   unmerged / too-young worktrees are skipped WITHOUT spawning
   ``git status --porcelain`` and WITHOUT burning ``inspected_count`` or the
   phase budget.
3. ``TestJanitorWorktreeCursorRotation`` -- the persisted rotating cursor in
   ``wolfeden-janitor-state.json``: a tick truncates at
   ``max_worktrees_per_tick`` and the next tick resumes where it stopped, so a
   backlog drains across sweeps instead of restarting at index 0; the cursor
   resets to 0 on clean completion and wraps around.
4. ``TestJanitorWorktreeMetadataPrune`` -- prunable / missing ghost entries are
   counted, dry-run reports ``would_prune_worktree_metadata``, a live tick runs
   ``git worktree prune`` exactly once per repo and logs
   ``pruned_worktree_metadata``; the state file itself is protected by
   ``is_protected_path()`` so no sweep can delete it.

Every test works inside its own ``tempfile.mkdtemp`` root removed in cleanup and
drives the phase through a batch-aware fake git runner: zero live
``~/.claude``/``~/.wolfepack`` state is read or written, and no real git
subprocess is spawned.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import janitor as _jan  # noqa: E402

HOUR = 3600.0


def _iso(ts: float) -> str:
    return _jan._utc_now_iso(ts)


def _write_json(path, data) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _cp(args, rc, stdout="", stderr=""):
    return subprocess.CompletedProcess(list(args), rc, stdout, stderr)


def _porcelain(entries) -> str:
    """Build ``git worktree list --porcelain`` text from entry dicts.

    Each entry: ``path`` (required), plus optional ``head``, ``branch``,
    ``prunable`` and ``locked`` flags.
    """
    out = []
    for e in entries:
        out.append(f"worktree {e['path']}")
        if e.get("head"):
            out.append(f"HEAD {e['head']}")
        if e.get("branch"):
            out.append(f"branch refs/heads/{e['branch']}")
        if e.get("prunable"):
            out.append("prunable")
        if e.get("locked"):
            out.append("locked")
        out.append("")
    return "\n".join(out) + "\n"


class _BatchFakeGit:
    """Batch-aware ``git_runner`` double for the worktrees phase.

    Supports the repo-level batch lookups (main refs, ``branch --merged``,
    branch timestamps) so the fast-skip and cursor paths are exercised the way
    a real git repo behaves. The per-worktree ``merge-base`` / ``log -1``
    fallbacks answer rc=1: they must never run when the batch lookups work.
    """

    def __init__(
        self,
        porcelain_text="",
        existing_main_refs=("main", "origin/main"),
        merged_branches=(),
        branch_ts=None,
        dirty=None,
        remove_rc=0,
        prune_rc=0,
    ):
        self.porcelain_text = porcelain_text
        self.existing_main_refs = tuple(existing_main_refs)
        self.merged_branches = set(merged_branches)
        self.branch_ts = dict(branch_ts or {})
        self.dirty = dict(dirty or {})
        self.remove_rc = int(remove_rc)
        self.prune_rc = int(prune_rc)
        self.calls = []
        self.removed = []
        self.pruned = []

    def __call__(self, args, cwd, timeout):
        args = [str(a) for a in args]
        cwd_key = _jan._norm_cwd_key(cwd)
        self.calls.append((list(args), cwd_key, timeout))
        if args[:2] == ["worktree", "list"]:
            return _cp(args, 0, self.porcelain_text)
        if args[:2] == ["status", "--porcelain"]:
            return _cp(args, 0, self.dirty.get(cwd_key, ""))
        if args and args[0] == "for-each-ref":
            if "refs/heads/" in args:
                merged_only = any(a.startswith("--merged=") for a in args)
                branches = sorted(self.merged_branches) if merged_only else sorted(self.branch_ts.keys())
                lines = []
                for b in branches:
                    ts = self.branch_ts.get(b)
                    if ts is not None:
                        lines.append(f"{b}\t{int(ts)}")
                    else:
                        lines.append(b)
                return _cp(args, 0, "\n".join(lines) + ("\n" if lines else ""))
            # Return main refs with distinct SHAs unless caller passed tab-delimited ref\tsha lines.
            return _cp(args, 0, "\n".join(self.existing_main_refs))
        if len(args) >= 2 and args[0] == "branch" and args[1] == "--merged":
            return _cp(args, 0, "\n".join(sorted(self.merged_branches)))
        if args and args[0] == "merge-base":
            return _cp(args, 1, "", "fallback must not run when batch refs work")
        if args and args[0] == "log":
            return _cp(args, 1, "", "fallback must not run when batch refs work")
        if len(args) >= 3 and args[:2] == ["worktree", "remove"]:
            self.removed.append(str(args[2]))
            return _cp(args, self.remove_rc, "", "" if self.remove_rc == 0 else "boom")
        if len(args) >= 2 and args[:2] == ["worktree", "prune"]:
            self.pruned.append(cwd_key)
            return _cp(args, self.prune_rc, "", "" if self.prune_rc == 0 else "boom")
        return _cp(args, 1, "", "unexpected git call")

    def count(self, prefix):
        prefix = tuple(prefix)
        n = len(prefix)
        return sum(1 for args, _cwd, _t in self.calls if tuple(args[:n]) == prefix)

    def cwds_for(self, prefix):
        prefix = tuple(prefix)
        n = len(prefix)
        return [cwd for args, cwd, _t in self.calls if tuple(args[:n]) == prefix]


class _WorktreeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-janitor-wt-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.now = time.time()
        self.old = self.now - (48.0 * HOUR)  # past the 24h default worktree age
        self.repo = self.tmp / "repo-main"
        self.repo.mkdir()
        self.root_key = _jan._norm_cwd_key(self.repo)
        self.cfg_path = self.tmp / "janitor-config.json"
        self.audit_path = self.tmp / "janitor-audit.jsonl"
        self.state_path = self.tmp / _jan.JANITOR_STATE_FILENAME

    def make_wt(self, name):
        p = self.tmp / name
        p.mkdir(parents=True, exist_ok=True)
        return p

    def make_service(
        self,
        *,
        git_runner=None,
        sessions=(),
        config_dir=None,
        janitor_cfg=None,
        projects=None,
    ):
        """Build a JanitorService wired to one project rooted at ``self.repo``."""
        if janitor_cfg is not None:
            _write_json(self.cfg_path, janitor_cfg)
        if projects is None:
            projects = {"proj-1": {"root_cwd": str(self.repo), "origin": "user"}}
        adapters = {
            "list_sessions": lambda: [dict(s) for s in sessions],
            "read_config": lambda: {"archived_ids": []},
            "write_config": lambda patch: True,
            "load_projects_state": lambda: dict(projects),
            "active_provider_run_ids": lambda: set(),
            "load_den_lead": lambda: {},
            "unread_inbox_count": lambda pid: 0,
            "pid_alive": lambda pid: False,
            "is_warm_busy": lambda sid: False,
            "runs_dirs": lambda: [],
            "active_bg_task_ids": lambda: set(),
        }
        if config_dir is not None:
            adapters["config_dir"] = lambda: str(config_dir)
        if git_runner is not None:
            adapters["git_runner"] = git_runner
        return _jan.JanitorService(
            config_path=self.cfg_path,
            audit_path=self.audit_path,
            adapters=adapters,
        )

    def tick(self, svc, *, dry_run=True, overrides=None, trigger="manual"):
        return svc.run_tick(
            dry_run=dry_run,
            trigger=trigger,
            now_ts=self.now,
            overrides=overrides,
        )


# ---------------------------------------------------------------------------
# 1. last_run hydration from the audit log
# ---------------------------------------------------------------------------


class TestJanitorLastRunHydration(_WorktreeTestBase):
    def _audit_record(self, run_id, ts, **extra):
        rec = {
            "run_id": run_id,
            "ts": ts,
            "trigger": "cron",
            "dry_run": True,
            "elapsed_ms": 12.5,
            "summary": {"actions": 0, "skipped": 3, "worktrees_total": 2},
            "truncated": False,
            "budget": {"limit": 50, "used": 0, "remaining": 50, "truncated": False},
            "actions": [{"phase": "worktrees", "action": "would_remove_worktree", "path": "/x"}],
            "skipped_by_reason": {"worktree_locked": 2, "report_only_default": 1},
        }
        rec.update(extra)
        return rec

    def test_fresh_service_hydrates_last_run_from_audit(self):
        rec_a = self._audit_record("janitor-aaaa11111111", _iso(self.now - 3600.0))
        rec_b = self._audit_record(
            "janitor-bbbb22222222", _iso(self.now - 1800.0), dry_run=False
        )
        svc_a = self.make_service()
        svc_a.append_audit(rec_a)
        svc_a.append_audit(rec_b)

        # Simulate a server restart: a brand-new service on the same audit file.
        svc_b = self.make_service(git_runner=_BatchFakeGit())
        self.assertIsNone(svc_b._last_run)
        status = svc_b.get_status()
        lr = status["last_run"]
        self.assertIsNotNone(lr)
        self.assertEqual(lr["run_id"], "janitor-bbbb22222222")
        self.assertEqual(lr["finished_at"], rec_b["ts"])
        self.assertFalse(lr["dry_run"])
        self.assertTrue(lr["hydrated_from_audit"])
        self.assertEqual(lr["summary"], rec_b["summary"])
        self.assertEqual(lr["budget"], rec_b["budget"])
        self.assertEqual(lr["elapsed_ms"], 12.5)
        self.assertEqual(lr["action_count"], 1)
        self.assertEqual(lr["skipped_count"], 3)
        self.assertEqual(lr["actions_sample"], rec_b["actions"])
        self.assertEqual(status["recent_audit"][0]["run_id"], "janitor-bbbb22222222")

        # The hydrated record is cached: a second status call returns the same object.
        status2 = svc_b.get_status()
        self.assertIs(status2["last_run"], lr)

        # Once a real run happens in-process, its record wins over the hydrated one.
        res = self.tick(svc_b)
        self.assertTrue(res["ok"])
        status3 = svc_b.get_status()
        self.assertEqual(status3["last_run"]["run_id"], res["run_id"])
        self.assertNotIn("hydrated_from_audit", status3["last_run"])

    def test_empty_audit_still_reports_none_last_run(self):
        svc = self.make_service(git_runner=_BatchFakeGit())
        status = svc.get_status()
        self.assertIsNone(status["last_run"])
        self.assertEqual(status["recent_audit"], [])

    def test_malformed_audit_lines_are_ignored(self):
        good = self._audit_record("janitor-cccc33333333", _iso(self.now - 60.0))
        svc_a = self.make_service()
        svc_a.append_audit(good)
        with open(self.audit_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("garbage-not-json\n")
            fh.write("[1,2,3]\n")
        svc_b = self.make_service(git_runner=_BatchFakeGit())
        lr = svc_b.get_status()["last_run"]
        self.assertIsNotNone(lr)
        self.assertEqual(lr["run_id"], "janitor-cccc33333333")

    def test_audit_with_only_malformed_lines_reports_none(self):
        self.audit_path.write_text("garbage\n[1,2]\n", encoding="utf-8", newline="\n")
        svc = self.make_service(git_runner=_BatchFakeGit())
        self.assertIsNone(svc.get_status()["last_run"])


# ---------------------------------------------------------------------------
# 2. Zero-subprocess fast-skip order
# ---------------------------------------------------------------------------


class TestJanitorWorktreeFastSkip(_WorktreeTestBase):
    def _build_repo(self, n_unmerged=50, merged_names=("pup-merged-old-a", "pup-merged-old-b")):
        unmerged = []
        for i in range(n_unmerged):
            d = self.make_wt(f"wt-unmerged-{i:02d}")
            unmerged.append(
                {
                    "path": str(d),
                    "head": f"{i:040x}",
                    "branch": f"feature-unmerged-{i}",
                }
            )
        merged = []
        for name in merged_names:
            d = self.make_wt(f"wt-{name}")
            merged.append({"path": str(d), "head": "beef" * 10, "branch": name})
        entries = (
            [{"path": str(self.repo), "head": "cafe" * 10, "branch": "main"}]
            + unmerged
            + merged
        )
        branch_ts = {"main": self.old}
        branch_ts.update({name: self.old for name in merged_names})
        fake = _BatchFakeGit(
            porcelain_text=_porcelain(entries),
            merged_branches=set(merged_names) | {"main"},
            branch_ts=branch_ts,
        )
        return fake, unmerged, merged

    def test_status_only_runs_on_merged_old_worktrees(self):
        fake, _unmerged, merged = self._build_repo(n_unmerged=50)
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc)
        self.assertTrue(res["ok"])

        # git status --porcelain runs ONLY on the 2 merged-old worktrees.
        status_cwds = fake.cwds_for(("status", "--porcelain"))
        self.assertEqual(len(status_cwds), 2)
        expected = {_jan._norm_cwd_key(m["path"]) for m in merged}
        self.assertEqual(set(status_cwds), expected)

        scan = res["worktrees_scan"]
        self.assertEqual(scan["total_worktrees"], 52)
        # 50 unmerged worktrees fast-skipped with zero subprocesses (>= 48 per brief).
        self.assertGreaterEqual(scan["skipped_fast_count"], 48)
        self.assertEqual(scan["skipped_fast_count"], 50)
        self.assertEqual(scan["inspected_count"], 2)
        self.assertFalse(scan["truncated"])
        self.assertEqual(res["summary"]["worktrees_reported"], 2)
        self.assertEqual(
            {r["path"] for r in res["worktrees_report"]}, {m["path"] for m in merged}
        )

        # The batch lookups replaced every per-worktree fallback call.
        self.assertEqual(fake.count(("merge-base",)), 0)
        self.assertEqual(fake.count(("log",)), 0)

        unmerged_skips = [
            s
            for s in res["skipped"]
            if s.get("phase") == "worktrees" and s.get("reason") == "worktree_unmerged"
        ]
        self.assertEqual(len(unmerged_skips), 50)

    def test_fast_skips_do_not_burn_inspection_cap_or_budget(self):
        # 60 unmerged worktrees, inspection cap 5: the cap must never engage
        # because fast-skips do not consume inspected_count or wall-clock.
        fake, _unmerged, _merged = self._build_repo(n_unmerged=60, merged_names=())
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc, overrides={"max_worktrees_per_tick": 5})
        scan = res["worktrees_scan"]
        self.assertEqual(scan["total_worktrees"], 60)
        self.assertEqual(scan["inspected_count"], 0)
        self.assertEqual(scan["skipped_fast_count"], 60)
        self.assertFalse(scan["truncated"])
        self.assertIsNone(scan["truncated_reason"])
        self.assertEqual(fake.count(("status", "--porcelain")), 0)
        # Repo-level lookups: 1 worktree list + 1 main-refs lookup + 1 combined
        # for-each-ref --merged=<ref> per unique ref (0 separate branch --merged calls).
        self.assertEqual(fake.count(("worktree", "list")), 1)
        self.assertEqual(fake.count(("for-each-ref",)), 3)
        self.assertEqual(fake.count(("branch", "--merged")), 0)

    def test_main_and_origin_main_same_sha_deduplicated(self):
        fake, _unmerged, _merged = self._build_repo(n_unmerged=10, merged_names=("pup-m1",))
        same_sha = "a" * 40
        fake.existing_main_refs = (f"main\t{same_sha}", f"origin/main\t{same_sha}")
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc)
        self.assertTrue(res["ok"])
        self.assertEqual(res["worktrees_scan"]["inspected_count"], 1)
        # 1 ref lookup + 1 deduplicated --merged=<ref> lookup (not 2).
        self.assertEqual(fake.count(("for-each-ref",)), 2)
        self.assertEqual(fake.count(("branch", "--merged")), 0)

    def test_phase_budget_never_livelocks_cursor_at_zero_inspected(self):
        # Even when repo-level git setup exceeds phase_budget_s before candidate
        # inspection starts, the loop must inspect at least one candidate and
        # advance cursor_next so a large repo never livelocks at cursor_start.
        fake, _unmerged, _merged = self._build_repo(
            n_unmerged=0,
            merged_names=("pup-m0", "pup-m1", "pup-m2"),
        )
        t_val = [100.0]

        def slow_git(args, cwd, timeout):
            if args and args[0] == "for-each-ref":
                # Simulate slow repo setup burning the entire 10s phase_budget_s.
                t_val[0] += 15.0
            return fake(args, cwd, timeout)

        orig_mono = _jan.time.monotonic
        _jan.time.monotonic = lambda: t_val[0]
        try:
            svc = self.make_service(git_runner=slow_git)
            res = self.tick(svc, overrides={"phase_budget_s": 10.0})
        finally:
            _jan.time.monotonic = orig_mono

        scan = res["worktrees_scan"]
        self.assertGreaterEqual(scan["inspected_count"], 1)
        self.assertTrue(scan["truncated"])
        self.assertEqual(scan["truncated_reason"], "phase_budget_s")
        self.assertEqual(scan["cursor_start"], 0)
        self.assertGreater(scan["cursor_next"], 0)


# ---------------------------------------------------------------------------
# 3. Persisted rotating cursor
# ---------------------------------------------------------------------------


class TestJanitorWorktreeCursorRotation(_WorktreeTestBase):
    def _build_rotation_repo(self, n=10):
        dirs = []
        entries = [{"path": str(self.repo), "head": "cafe" * 10, "branch": "main"}]
        branch_ts = {"main": self.old}
        merged = set()
        for i in range(n):
            d = self.make_wt(f"wt-rot-{i:02d}")
            dirs.append(d)
            name = f"pup-rot-{i:02d}"
            entries.append({"path": str(d), "head": "dead" * 10, "branch": name})
            branch_ts[name] = self.old
            merged.add(name)
        fake = _BatchFakeGit(
            porcelain_text=_porcelain(entries),
            merged_branches=merged,
            branch_ts=branch_ts,
        )
        return fake, dirs

    def test_rotating_cursor_drains_backlog_across_ticks(self):
        fake, dirs = self._build_rotation_repo(10)
        svc = self.make_service(git_runner=fake)
        overrides = {"max_worktrees_per_tick": 3}

        # Tick 1: inspects [0, 1, 2], truncates at the cap, saves cursor 3.
        res1 = self.tick(svc, overrides=overrides)
        self.assertEqual(
            [r["path"] for r in res1["worktrees_report"]], [str(d) for d in dirs[0:3]]
        )
        s1 = res1["worktrees_scan"]
        self.assertTrue(s1["truncated"])
        self.assertEqual(s1["truncated_reason"], "max_worktrees_per_tick")
        self.assertEqual((s1["cursor_start"], s1["cursor_next"]), (0, 3))
        state1 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state1["worktrees_cursor"], {self.root_key: 3})
        self.assertEqual(state1["worktrees_root_cursor"], 0)

        # Tick 2: resumes at 3, inspects [3, 4, 5], saves cursor 6.
        res2 = self.tick(svc, overrides=overrides)
        self.assertEqual(
            [r["path"] for r in res2["worktrees_report"]], [str(d) for d in dirs[3:6]]
        )
        s2 = res2["worktrees_scan"]
        self.assertTrue(s2["truncated"])
        self.assertEqual((s2["cursor_start"], s2["cursor_next"]), (3, 6))

        # Tick 3: resumes at 6, inspects [6, 7, 8], saves cursor 9.
        res3 = self.tick(svc, overrides=overrides)
        self.assertEqual(
            [r["path"] for r in res3["worktrees_report"]], [str(d) for d in dirs[6:9]]
        )
        s3 = res3["worktrees_scan"]
        self.assertTrue(s3["truncated"])
        self.assertEqual((s3["cursor_start"], s3["cursor_next"]), (6, 9))

        # Tick 4: resumes at 9, finishes the backlog [9] and wraps cleanly to 0.
        res4 = self.tick(svc, overrides=overrides)
        self.assertEqual(
            [r["path"] for r in res4["worktrees_report"]], [str(d) for d in dirs[9:10]]
        )
        s4 = res4["worktrees_scan"]
        self.assertFalse(s4["truncated"])
        self.assertEqual((s4["cursor_start"], s4["cursor_next"]), (9, 0))
        state4 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state4["worktrees_cursor"], {})
        self.assertEqual(state4["worktrees_root_cursor"], 0)

        # After the wrap the next sweep starts over from index 0.
        res5 = self.tick(svc, overrides=overrides)
        self.assertEqual(
            [r["path"] for r in res5["worktrees_report"]], [str(d) for d in dirs[0:3]]
        )
        self.assertEqual(res5["worktrees_scan"]["cursor_start"], 0)

    def test_state_file_lands_next_to_config_and_is_protected(self):
        fake, _dirs = self._build_rotation_repo(2)
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc, overrides={"max_worktrees_per_tick": 1})
        self.assertTrue(res["ok"])
        # No config_dir adapter: the state file sits next to the janitor config.
        self.assertTrue(self.state_path.is_file())
        self.assertTrue(_jan.is_protected_path(self.state_path))

        # With a config_dir adapter the state file lands there instead.
        other = self.tmp / "cfgdir"
        other.mkdir()
        svc2 = self.make_service(git_runner=fake, config_dir=other)
        self.assertEqual(svc2._state_path(), other / _jan.JANITOR_STATE_FILENAME)
        res2 = self.tick(svc2, overrides={"max_worktrees_per_tick": 1})
        self.assertTrue(res2["ok"])
        self.assertTrue((other / _jan.JANITOR_STATE_FILENAME).is_file())

    def test_corrupt_state_file_falls_back_to_zero(self):
        self.state_path.write_text("{not json", encoding="utf-8", newline="\n")
        fake, _dirs = self._build_rotation_repo(3)
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc)
        self.assertEqual(res["worktrees_scan"]["cursor_start"], 0)

        # Wrong shapes fall back too: non-dict cursors, negative root cursor.
        _write_json(
            self.state_path,
            {"worktrees_cursor": "nope", "worktrees_root_cursor": -5},
        )
        res2 = self.tick(svc)
        self.assertEqual(res2["worktrees_scan"]["cursor_start"], 0)

    def test_state_filename_is_protected_from_sweeps(self):
        self.assertEqual(_jan.JANITOR_STATE_FILENAME, "wolfeden-janitor-state.json")
        self.assertIn(_jan.JANITOR_STATE_FILENAME, _jan.PROTECTED_FILENAMES)
        self.assertTrue(_jan.is_protected_path(self.tmp / "sub" / _jan.JANITOR_STATE_FILENAME))
        self.assertTrue(_jan.is_protected_path(_jan.JANITOR_STATE_FILENAME))


# ---------------------------------------------------------------------------
# 4. Prunable / missing ghost metadata cleanup
# ---------------------------------------------------------------------------


class TestJanitorWorktreeMetadataPrune(_WorktreeTestBase):
    def _build_prune_repo(self):
        missing_a = self.tmp / "wt-gone-a"  # never created: ghost metadata
        missing_b = self.tmp / "wt-gone-b"
        prunable_dir = self.make_wt("wt-prunable-flag")
        locked_dir = self.make_wt("wt-locked")
        entries = [
            {"path": str(self.repo), "head": "cafe" * 10, "branch": "main"},
            {"path": str(missing_a), "head": "dead" * 10, "branch": "pup-gone-a", "prunable": True},
            {"path": str(missing_b), "head": "dead" * 10 + "1", "branch": "pup-gone-b"},
            {"path": str(prunable_dir), "head": "dead" * 10 + "2", "branch": "pup-flag", "prunable": True},
            {"path": str(locked_dir), "head": "dead" * 10 + "3", "branch": "pup-locked", "locked": True},
        ]
        fake = _BatchFakeGit(
            porcelain_text=_porcelain(entries),
            merged_branches={"main"},
            branch_ts={"main": self.old},
        )
        return fake

    def test_dry_run_reports_would_prune_without_touching_metadata(self):
        fake = self._build_prune_repo()
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc, overrides={"prune_merged_worktrees": True})
        scan = res["worktrees_scan"]
        # 2 prunable-flag/missing ghosts + 1 missing directory; locked is not prunable.
        self.assertEqual(scan["prunable_count"], 3)
        self.assertEqual(scan["skipped_fast_count"], 4)
        would = [
            a for a in res["actions"] if a.get("action") == "would_prune_worktree_metadata"
        ]
        self.assertEqual(len(would), 1)
        self.assertEqual(would[0]["root"], str(self.repo))
        self.assertEqual(fake.pruned, [])
        self.assertEqual(fake.count(("worktree", "prune")), 0)

    def test_live_tick_prunes_metadata_once_per_repo(self):
        fake = self._build_prune_repo()
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc, dry_run=False, overrides={"prune_merged_worktrees": True})
        self.assertEqual(fake.count(("worktree", "prune")), 1)
        self.assertEqual(fake.pruned, [self.root_key])
        pruned = [a for a in res["actions"] if a.get("action") == "pruned_worktree_metadata"]
        self.assertEqual(len(pruned), 1)
        self.assertEqual(pruned[0]["root"], str(self.repo))
        # A live tick emits the done action, never the would_ preview.
        self.assertEqual(
            [a for a in res["actions"] if str(a.get("action", "")).startswith("would_")], []
        )

    def test_prune_disabled_never_prunes_or_reports(self):
        fake = self._build_prune_repo()
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc, dry_run=False)  # default prune_merged_worktrees=False
        self.assertEqual(fake.count(("worktree", "prune")), 0)
        wt_actions = [a.get("action") for a in res["actions"] if a.get("phase") == "worktrees"]
        self.assertEqual(wt_actions, [])
        self.assertEqual(res["worktrees_scan"]["prunable_count"], 3)

    def test_live_prune_failure_is_reported(self):
        fake = self._build_prune_repo()
        fake.prune_rc = 1
        svc = self.make_service(git_runner=fake)
        res = self.tick(svc, dry_run=False, overrides={"prune_merged_worktrees": True})
        failed = [a for a in res["actions"] if a.get("action") == "worktree_prune_failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["error"], "boom")
        self.assertEqual(failed[0]["root"], str(self.repo))

    def test_duplicate_main_ref_shas_dedupe_merged_scan_and_prevent_budget_livelock(self):
        wt_a = self.make_wt("wt-a")
        wt_b = self.make_wt("wt-b")
        entries = [
            {"path": str(self.repo), "head": "1111" * 10, "branch": "main"},
            {"path": str(wt_a), "head": "2222" * 10, "branch": "pup-a"},
            {"path": str(wt_b), "head": "3333" * 10, "branch": "pup-b"},
        ]
        # Both main and origin/main point to the exact same SHA -> --merged scan runs ONCE.
        fake = _BatchFakeGit(
            porcelain_text=_porcelain(entries),
            existing_main_refs=("main\tdeadbeef" * 1, "origin/main\tdeadbeef" * 1),
            merged_branches={"main", "pup-a", "pup-b"},
            branch_ts={"main": self.old, "pup-a": self.old, "pup-b": self.old},
        )
        # Simulate slow repo setup that already elapsed phase_budget_s before candidate #0.
        orig_call = fake.__call__
        def slow_setup_git(args, cwd, timeout):
            if args and args[0] == "worktree" and len(args) > 1 and args[1] == "list":
                time.sleep(0.15)
            return orig_call(args, cwd, timeout)
        svc = self.make_service(git_runner=slow_setup_git)
        res = self.tick(svc, dry_run=True, overrides={"phase_budget_s": 0.1})
        scan = res["worktrees_scan"]
        # Deduped: only ONE `for-each-ref --merged=...` call even though 2 refs matched.
        merged_calls = [
            args for args, _cwd, _t in fake.calls
            if args and args[0] == "for-each-ref" and any(a.startswith("--merged=") for a in args)
        ]
        self.assertEqual(len(merged_calls), 1)
        # Forward-progress guarantee: inspects at least 1 candidate and advances cursor instead of livelocking at 0.
        self.assertGreaterEqual(scan["inspected_count"], 1)
        self.assertTrue(scan["truncated"])
        self.assertEqual(scan["truncated_reason"], "phase_budget_s")
        self.assertEqual(scan["cursor_start"], 0)
        self.assertEqual(scan["cursor_next"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)