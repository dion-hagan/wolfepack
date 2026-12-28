#!/usr/bin/env python3
"""Regression tests for wp-36c.15: codex exec mutually-exclusive flag guard.

Bead brg_3bf0cf5185: ``codex_launch.resolve_permission_args`` used to emit
``--sandbox workspace-write`` TOGETHER WITH ``--approve-for-me`` for the
writable tiers, and the installed Codex CLI rejects that combination with
exit_code 2 ("error: the argument '--sandbox <SANDBOX_MODE>' cannot be used
with '--approve-for-me'"), crashing Codex seats on Pulse auto-resume.

These tests pin the fixed contract of ``codex_launch``:

1. NO permission mode -- plan, acceptEdits, auto, dontAsk, default, manual,
   bypassPermissions, unknown, empty or wrong-typed values -- produces an argv
   (fresh or resume) that carries ``--sandbox``/``-s`` together with
   ``--approve-for-me``/``--full-auto``.
2. Read-only tiers keep ``--sandbox read-only``; writable tiers carry
   ``--approve-for-me`` ALONE (the preset that conflicts with ``--sandbox`` is
   what grants workspace-write plus auto-approval -- wp-4y0.32's verified
   providers.py shape).
3. ``danger-full-access`` and the removed ``--full-auto`` are never emitted.
4. ``build_codex_exec_args`` refuses (ValueError) to assemble a conflicting
   argv even if a future tier edit recombines the two flag sets.
5. wp-36c.9: the optional ``profile_args`` parameter (default ``()``) carries
   the exec-level profile selection -- ``["-p", "wolfeden"]`` when the
   dedicated Config Profile V2 file is synced -- right after ``exec`` in both
   the fresh and resume forms, leaving every other argv position untouched
   and never recombining the wp-36c.15 flag sets. The default keeps every
   existing caller's argv byte-identical.

Hermetic: pure argv assembly only -- no codex binary, no server import, no
host state (``codex_launch`` is stdlib-only).
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import codex_launch  # noqa: E402

# Every permission mode the fleet can hand to a codex seat, plus the
# fail-closed junk values. bypassPermissions is deliberately in the matrix:
# wp-36c.12's design fails it closed to read-only (only the exact
# WRITE_PERMISSION_MODES escalate), and it must still never emit a
# conflicting pair.
ALL_MODES = (
    "plan", "acceptEdits", "auto", "dontAsk", "default", "manual",
    "bypassPermissions", "bogus", "", "   ", "ACCEPTEDITS", "auto-edit",
    "dangerously-skip", None, 42, ["acceptEdits"],
)

READ_ONLY_MODES = ("plan", "manual", "default")
WRITE_MODES = ("acceptEdits", "auto", "dontAsk")
FAIL_CLOSED_MODES = ("bogus", "", "   ", "ACCEPTEDITS", "auto-edit",
                     "dangerously-skip", "bypassPermissions", None, 42,
                     ["acceptEdits"])


class _ArgvMatrixBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.work = pathlib.Path(self._tmp.name) / "work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._tmp.cleanup)

    def _build(self, mode, thread_id=None):
        return codex_launch.build_codex_exec_args(
            codex_bin="codex", permission_mode=mode, cwd=str(self.work),
            model="m-1", effort="medium", thread_id=thread_id)


class TestNoMutuallyExclusiveFlags(_ArgvMatrixBase):
    """The wp-36c.15 regression matrix: mode x form, never both flag sets."""

    def test_no_mode_ever_combines_sandbox_with_an_approval_preset(self):
        for mode in ALL_MODES:
            for tid in (None, "resume-thread"):  # fresh + resume forms
                with self.subTest(mode=mode, resume=tid is not None):
                    argv = self._build(mode, thread_id=tid)
                    has_sandbox = any(t in codex_launch.SANDBOX_FLAGS for t in argv)
                    has_preset = any(t in codex_launch.APPROVAL_PRESET_FLAGS for t in argv)
                    self.assertFalse(
                        has_sandbox and has_preset,
                        "conflicting argv for mode %r resume=%r: %r" % (mode, tid, argv))

    def test_never_emits_full_auto_or_danger_full_access(self):
        for mode in ALL_MODES:
            with self.subTest(mode=mode):
                argv = self._build(mode)
                self.assertNotIn("--full-auto", argv)
                self.assertNotIn("danger-full-access", argv)

    def test_read_only_tiers_keep_the_read_only_sandbox_alone(self):
        for mode in READ_ONLY_MODES:
            for tid in (None, "resume-thread"):
                with self.subTest(mode=mode, resume=tid is not None):
                    argv = self._build(mode, thread_id=tid)
                    self.assertIn("--sandbox", argv)
                    self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
                    self.assertNotIn("--approve-for-me", argv)

    def test_writable_tiers_carry_the_approval_preset_alone(self):
        # wp-36c.15: --approve-for-me is the preset that grants workspace-write
        # plus auto-approval; an explicit --sandbox conflicts with it in the
        # installed CLI, so the writable tiers must NOT carry one.
        for mode in WRITE_MODES:
            for tid in (None, "resume-thread"):
                with self.subTest(mode=mode, resume=tid is not None):
                    argv = self._build(mode, thread_id=tid)
                    self.assertIn("--approve-for-me", argv)
                    self.assertNotIn("--sandbox", argv)
                    self.assertNotIn("-s", argv)
                    self.assertNotIn("workspace-write", argv)

    def test_fail_closed_modes_degrade_to_read_only_without_escalation(self):
        # wp-36c.12 design unchanged by wp-36c.15: anything outside the exact
        # writable set -- including bypassPermissions and case variants -- is
        # read-only with no auto-approval.
        for mode in FAIL_CLOSED_MODES:
            with self.subTest(mode=mode):
                sandbox, approval = codex_launch.resolve_permission_args(mode)
                self.assertEqual(sandbox, ["--sandbox", codex_launch.SANDBOX_READ_ONLY])
                self.assertEqual(approval, [])


class TestResolvePermissionArgsDisjointness(unittest.TestCase):
    def test_sandbox_and_approval_sets_are_always_disjoint(self):
        for mode in ALL_MODES:
            with self.subTest(mode=mode):
                sandbox, approval = codex_launch.resolve_permission_args(mode)
                overlap = set(sandbox) & set(approval)
                self.assertFalse(overlap, "mode %r returns overlapping sets: %r" % (mode, overlap))
                # A non-empty approval set must never ride along with a sandbox
                # flag, and every mode gets exactly one of the two shapes.
                if approval:
                    self.assertFalse(any(t in codex_launch.SANDBOX_FLAGS for t in sandbox))
                self.assertTrue(sandbox or approval, "mode %r got no permission flags" % (mode,))


class TestConflictBackstop(unittest.TestCase):
    def test_builder_refuses_a_recombined_argv(self):
        # If a future tier edit makes resolve_permission_args return both
        # sets, the builder must abort with a clear ValueError instead of
        # emitting the exit_code 2 argv (wp-36c.15 structural backstop).
        original = codex_launch.resolve_permission_args
        try:
            codex_launch.resolve_permission_args = lambda mode: (
                ["--sandbox", "workspace-write"], ["--approve-for-me"])
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                work = pathlib.Path(tmp) / "work"
                work.mkdir()
                with self.assertRaises(ValueError):
                    codex_launch.build_codex_exec_args(
                        codex_bin="codex", permission_mode="acceptEdits",
                        cwd=str(work))
        finally:
            codex_launch.resolve_permission_args = original

    def test_guard_accepts_both_fixed_shapes_and_rejects_both_conflicts(self):
        codex_launch._assert_no_permission_conflict(
            ["codex", "exec", "--sandbox", "read-only", "-"])
        codex_launch._assert_no_permission_conflict(
            ["codex", "exec", "--approve-for-me", "-"])
        with self.assertRaises(ValueError):
            codex_launch._assert_no_permission_conflict(
                ["codex", "exec", "--sandbox", "workspace-write",
                 "--approve-for-me", "-"])
        with self.assertRaises(ValueError):
            codex_launch._assert_no_permission_conflict(
                ["codex", "exec", "-s", "read-only", "--approve-for-me", "-"])


class TestProfileArgsPlacement(_ArgvMatrixBase):
    """wp-36c.9: the optional ``profile_args`` parameter carries the exec-level
    profile selection (``["-p", "wolfeden"]``) right after ``exec`` -- before
    ``resume`` on the resume form, before ``--skip-git-repo-check`` on a fresh
    run -- without disturbing the wp-36c.12/-15 argv shapes."""

    PROFILE_ARGS = ["-p", "wolfeden"]

    def _build_profile(self, mode, thread_id=None):
        return codex_launch.build_codex_exec_args(
            codex_bin="codex", permission_mode=mode, cwd=str(self.work),
            model="m-1", effort="medium", thread_id=thread_id,
            profile_args=self.PROFILE_ARGS)

    def test_default_keeps_every_existing_callers_argv_byte_identical(self):
        for mode in ("plan", "acceptEdits", None):
            for tid in (None, "resume-thread"):  # fresh + resume forms
                with self.subTest(mode=mode, resume=tid is not None):
                    implicit = self._build(mode, thread_id=tid)
                    explicit = codex_launch.build_codex_exec_args(
                        codex_bin="codex", permission_mode=mode,
                        cwd=str(self.work), model="m-1", effort="medium",
                        thread_id=tid, profile_args=())
                    none = codex_launch.build_codex_exec_args(
                        codex_bin="codex", permission_mode=mode,
                        cwd=str(self.work), model="m-1", effort="medium",
                        thread_id=tid, profile_args=None)
                    self.assertEqual(implicit, explicit)
                    self.assertEqual(implicit, none)
                    self.assertNotIn("-p", implicit)

    def test_profile_args_lead_both_forms_right_after_exec(self):
        fresh = self._build_profile("acceptEdits")
        self.assertEqual(fresh[:4], ["codex", "exec", "-p", "wolfeden"])
        # Fresh form: -p precedes --skip-git-repo-check/--json.
        self.assertLess(fresh.index("-p"), fresh.index("--skip-git-repo-check"))
        self.assertIn("-C", fresh)

        resume = self._build_profile("acceptEdits", thread_id="resume-thread")
        self.assertEqual(resume[:4], ["codex", "exec", "-p", "wolfeden"])
        # Exec-level rule (wp-4y0.32): -p, the permission flags and -C precede
        # `resume`; --skip-git-repo-check follows the thread id there.
        self.assertLess(resume.index("-p"), resume.index("resume"))
        self.assertLess(resume.index("--approve-for-me"), resume.index("resume"))
        self.assertLess(resume.index("-C"), resume.index("resume"))
        self.assertGreater(resume.index("--skip-git-repo-check"), resume.index("resume"))

    def test_profile_args_do_not_disturb_the_rest_of_the_argv(self):
        for mode in ("plan", "acceptEdits"):
            for tid in (None, "resume-thread"):
                with self.subTest(mode=mode, resume=tid is not None):
                    plain = self._build(mode, thread_id=tid)
                    profiled = self._build_profile(mode, thread_id=tid)
                    # Identical argv except the two tokens inserted at index 2.
                    self.assertEqual(profiled[:2], plain[:2])
                    self.assertEqual(profiled[2:4], self.PROFILE_ARGS)
                    self.assertEqual(profiled[4:], plain[2:])

    def test_profile_args_never_trip_the_wp_36c_15_conflict_guard(self):
        # -p is a profile selection, not a permission flag: across the whole
        # mode matrix and both forms it must not recombine --sandbox with
        # --approve-for-me (the builder's backstop would raise ValueError).
        for mode in ALL_MODES:
            for tid in (None, "resume-thread"):
                with self.subTest(mode=mode, resume=tid is not None):
                    argv = self._build_profile(mode, thread_id=tid)
                    has_sandbox = any(t in codex_launch.SANDBOX_FLAGS for t in argv)
                    has_preset = any(t in codex_launch.APPROVAL_PRESET_FLAGS for t in argv)
                    self.assertFalse(
                        has_sandbox and has_preset,
                        "conflicting argv for mode %r resume=%r: %r" % (mode, tid, argv))


if __name__ == "__main__":
    unittest.main(verbosity=2)