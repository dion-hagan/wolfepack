#!/usr/bin/env python3
"""Hermetic tests for wp-36c.12: Codex launch parity and fail-closed permissions.

Covers:
1. ``codex_launch.resolve_permission_args()`` (pure): the tier mapping --
   plan/manual/default -> ``--sandbox read-only`` with no auto-approval;
   acceptEdits/auto/dontAsk -> ``--approve-for-me`` ALONE (wp-36c.15: the
   installed CLI conflicts ``--approve-for-me`` with ``--sandbox``, so the
   writable tiers never carry an explicit sandbox flag); unknown/invalid/None
   -> read-only FAIL CLOSED. ``danger-full-access`` and the removed
   ``--full-auto`` are never emitted.
2. ``codex_launch.validate_launch_cwd()`` (pure): empty/whitespace/non-string/
   non-existent cwd -> OSError (the spawn-failure currency that every
   HTTP-facing call site turns into a 503 ``codex_cli_unavailable``); an
   existing dir -> its stripped normalized string.
3. ``codex_launch.build_codex_exec_args()`` (pure): exact argv shape for fresh
   and resume invocations across every permission mode, the explicit ``-C
   <cwd>``, repeated ``--add-dir`` pairs for the effective additional dirs,
   ``-m``/``-c model_reasoning_effort=`` only when resolved, the stdin ``-``
   prompt, the resume ordering rule (exec-level flags BEFORE ``resume``,
   ``--skip-git-repo-check``/``--json`` after the thread id), and the wp-36c.9
   exec-level ``profile_args`` (``-p wolfeden``) placement in both forms with
   the default keeping the argv byte-identical.
4. End-to-end through ``server._spawn_codex_run_thread`` (fake Popen, real
   pump/reaper): the argv shape per mode matches the helper; Popen ``cwd``
   kwarg is the validated cwd; ``--add-dir`` propagates from
   ``cwd/.claude/settings.local.json`` via
   ``permissions.get_effective_additional_dirs`` (AGY parity); an empty/missing
   cwd raises OSError BEFORE any side effect (no Popen, no RUNS_DIR mkdir, no
   events/meta file); a valid ``existing_thread_id`` resumes while a
   non-UUID starts fresh; and the wp-4y0.30/.32 Pup env scrubbing is
   unchanged by the extraction (a codex Pup keeps OPENAI_API_KEY and gets the
   host CODEX_HOME; a non-codex Pup loses both).

Hermetic: no real codex/agy/claude binary is ever invoked, no network, and no
host agent state (``tests._isolation`` sandbox + temp dirs; ``pathlib.Path.home``
patched for the CODEX_HOME probe; ``CODEX_HOME`` pinned in the spawn base to a
temp dir with no Profile V2 file, wp-36c.9, so the host ``~/.codex`` can never
flip argv). Scope note: the argv builder inside
``providers.run_provider_prompt`` is a separate surface, untouched here, and is
asserted in ``test_codex_cli_transport.py`` (TestProvidersCodexDispatch).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import agy_reaper  # noqa: E402
import codex_launch  # noqa: E402
import permissions as _permissions  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

THREAD = str(uuid.uuid4())


def _wait_for(predicate, timeout=8.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _codex_event(obj):
    """Wrap one event in the real Codex CLI's ``{"id": ..., "msg": {...}}`` envelope."""
    return json.dumps({"id": "evt_%s" % uuid.uuid4().hex[:8], "msg": obj}, ensure_ascii=False)


def _thread_started(tid):
    return _codex_event({"type": "thread.started", "thread_id": tid})


def _turn_completed():
    return _codex_event({"type": "turn.completed",
                         "usage": {"input_tokens": 5, "output_tokens": 3}})


class _FakeStdin(io.StringIO):
    """StringIO that survives close() so a test can assert what codex received."""

    def close(self):
        pass  # keep the buffer readable; the real pipe close is a no-op here


class _FakeProc:
    """Fake codex.exe: finite pipes, instant exit (same recipe as the
    ``test_codex_cli_transport.py`` fake -- ``poll()`` returning immediately is
    all the reaper and the streaming reader need)."""

    def __init__(self, stdout_lines=(), stderr_text="", rc=0, pid=24680, feed_stdin=False):
        self.pid = pid
        lines = list(stdout_lines)
        self.stdout = io.StringIO(("\n".join(lines) + "\n") if lines else "")
        self.stderr = io.StringIO(stderr_text)
        self.stdin = _FakeStdin() if feed_stdin else None
        self._rc = rc
        self.killed = False

    def wait(self, timeout=None):
        return self._rc

    def poll(self):
        return self._rc

    def terminate(self):
        self.killed = True

    def kill(self):
        self.killed = True


# ---------------------------------------------------------------------------
# 1/2. Pure helper: fail-closed permission mapping and cwd validation
# ---------------------------------------------------------------------------

class TestResolvePermissionArgs(unittest.TestCase):
    def test_read_only_tiers_get_read_only_and_no_auto_approval(self):
        for mode in ("plan", "manual", "default"):
            with self.subTest(mode=mode):
                sandbox, approval = codex_launch.resolve_permission_args(mode)
                self.assertEqual(sandbox, ["--sandbox", codex_launch.SANDBOX_READ_ONLY])
                self.assertEqual(approval, [])

    def test_unattended_write_tiers_get_the_approval_preset_alone(self):
        # wp-36c.15 (brg_3bf0cf5185): the installed codex CLI rejects
        # ``--sandbox`` together with ``--approve-for-me`` (exit_code 2), so
        # the writable tiers carry the preset alone -- it is what grants the
        # workspace-write sandbox plus auto-approval (wp-4y0.32's verified
        # providers.py shape).
        for mode in ("acceptEdits", "auto", "dontAsk"):
            with self.subTest(mode=mode):
                sandbox, approval = codex_launch.resolve_permission_args(mode)
                self.assertEqual(sandbox, [])
                self.assertEqual(approval, ["--approve-for-me"])

    def test_unknown_or_invalid_modes_fail_closed_to_read_only(self):
        # An ambiguous mode must never silently escalate (wp-36c.12): unknown,
        # empty, wrong-typed and case-variant values all degrade to read-only.
        for mode in ("bogus", "", "   ", None, 42, "ACCEPTEDITS", "auto-edit",
                     "dangerously-skip", ["acceptEdits"]):
            with self.subTest(mode=mode):
                sandbox, approval = codex_launch.resolve_permission_args(mode)
                self.assertEqual(sandbox, ["--sandbox", codex_launch.SANDBOX_READ_ONLY])
                self.assertEqual(approval, [])

    def test_never_emits_full_access_or_the_removed_full_auto(self):
        for mode in ("plan", "manual", "default", "acceptEdits", "auto",
                     "dontAsk", "bogus", "", None):
            with self.subTest(mode=mode):
                sandbox, approval = codex_launch.resolve_permission_args(mode)
                self.assertNotIn("danger-full-access", sandbox + approval)
                self.assertNotIn("--full-auto", sandbox + approval)


class TestValidateLaunchCwd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._tmp.cleanup)

    def test_empty_whitespace_and_non_string_cwd_raise_oserror(self):
        # OSError, not ValueError: every HTTP-facing call site of
        # _spawn_codex_run_thread catches only OSError (503 codex_cli_unavailable).
        for bad in ("", "   ", None, 42, self.work, True):
            with self.subTest(cwd=bad):
                with self.assertRaises(OSError):
                    codex_launch.validate_launch_cwd(bad)

    def test_missing_directory_raises_oserror(self):
        with self.assertRaises(OSError):
            codex_launch.validate_launch_cwd(str(self.root / "no-such-dir"))

    def test_existing_directory_returns_the_stripped_normalized_string(self):
        out = codex_launch.validate_launch_cwd("  %s  " % self.work)
        self.assertEqual(out, str(pathlib.Path(str(self.work))))
        # Idempotent: the server rebinds cwd to this value before the builder
        # re-validates it.
        self.assertEqual(codex_launch.validate_launch_cwd(out), out)


# ---------------------------------------------------------------------------
# 3. Pure helper: argv assembly (fresh vs resume, -C, --add-dir, model/effort)
# ---------------------------------------------------------------------------

class TestBuildCodexExecArgs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._tmp.cleanup)

    def _build(self, **overrides):
        kwargs = dict(codex_bin="codex", permission_mode="acceptEdits",
                      cwd=str(self.work), model="", effort="", thread_id=None)
        kwargs.update(overrides)
        return codex_launch.build_codex_exec_args(**kwargs)

    def test_fresh_argv_shape_per_permission_mode(self):
        # sandbox=None marks the writable tiers: wp-36c.15 -- they carry
        # --approve-for-me ALONE (the installed CLI conflicts it with an
        # explicit --sandbox; the preset grants workspace-write + approval).
        cases = [
            ("plan", "read-only", False),
            ("manual", "read-only", False),
            ("default", "read-only", False),
            ("acceptEdits", None, True),
            ("auto", None, True),
            ("dontAsk", None, True),
            ("bogus", "read-only", False),  # fail closed
            ("", "read-only", False),
        ]
        for mode, sandbox, approve in cases:
            with self.subTest(mode=mode):
                argv = self._build(permission_mode=mode, model="m-1", effort="medium")
                expected = [
                    "codex", "exec", "--skip-git-repo-check", "--json",
                ]
                if sandbox is not None:
                    expected += ["--sandbox", sandbox]
                if approve:
                    expected.append("--approve-for-me")
                expected += [
                    "-C", str(self.work),
                    "-m", "m-1", "-c", "model_reasoning_effort=medium", "-",
                ]
                self.assertEqual(argv, expected)

    def test_resume_argv_shape_exec_level_flags_precede_the_verb(self):
        argv = self._build(thread_id=THREAD, model="m-1", effort="high")
        self.assertEqual(argv, [
            "codex", "exec", "--approve-for-me",
            "-C", str(self.work),
            "resume", THREAD, "--skip-git-repo-check", "--json",
            "-m", "m-1", "-c", "model_reasoning_effort=high", "-",
        ])
        # The wp-4y0.32 ordering rule: codex exec resume rejects the exec-level
        # flags before the verb; --skip-git-repo-check/--json follow the id.
        # wp-36c.15: the writable tier carries --approve-for-me ALONE -- no
        # --sandbox, the installed CLI conflicts the two.
        self.assertNotIn("--sandbox", argv)
        self.assertLess(argv.index("--approve-for-me"), argv.index("resume"))
        self.assertLess(argv.index("-C"), argv.index("resume"))
        self.assertGreater(argv.index("--skip-git-repo-check"), argv.index("resume"))
        self.assertGreater(argv.index("--json"), argv.index("resume"))

    def test_read_only_resume_still_carries_the_sandbox_before_the_verb(self):
        argv = self._build(permission_mode="plan", thread_id=THREAD)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertNotIn("--approve-for-me", argv)
        self.assertLess(argv.index("--sandbox"), argv.index("resume"))

    def test_blank_thread_id_selects_a_fresh_run(self):
        for tid in ("", "   ", None):
            with self.subTest(thread_id=tid):
                argv = self._build(thread_id=tid)
                self.assertNotIn("resume", argv)
                # Fresh: --skip-git-repo-check/--json lead the run; the default
                # writable tier carries --approve-for-me alone (wp-36c.15).
                self.assertLess(argv.index("--skip-git-repo-check"), argv.index("--approve-for-me"))

    def test_thread_id_is_stripped_in_the_resume_verb(self):
        argv = self._build(thread_id="  %s  " % THREAD)
        self.assertEqual(argv[argv.index("resume") + 1], THREAD)

    def test_additional_dirs_become_add_dir_pairs_in_both_forms(self):
        d1, d2 = self.root / "extra-1", self.root / "extra-2"
        d1.mkdir()
        d2.mkdir()
        dirs = [str(d1), "", "   ", str(d2)]
        for tid in (None, THREAD):
            with self.subTest(resume=tid is not None):
                argv = self._build(thread_id=tid, additional_dirs=dirs)
                pairs = [argv[i + 1] for i, t in enumerate(argv)
                         if t == codex_launch.ADD_DIR_FLAG]
                self.assertEqual(pairs, [str(d1), str(d2)])
                # Blank entries never produce a bare --add-dir flag.
                self.assertEqual(argv.count(codex_launch.ADD_DIR_FLAG), 2)

    def test_default_additional_dirs_is_empty_and_none_is_tolerated(self):
        argv_default = self._build()
        argv_none = self._build(additional_dirs=None)
        self.assertNotIn(codex_launch.ADD_DIR_FLAG, argv_default)
        self.assertEqual(argv_default, argv_none)

    def test_profile_args_lead_both_forms_without_disturbing_the_shape(self):
        # wp-36c.9: the dedicated Profile V2 selection rides right after
        # `exec` -- before --skip-git-repo-check on a fresh run, before
        # `resume` on the resume form -- while -C/--add-dir keep their
        # wp-36c.12 positions and the writable tier keeps --approve-for-me
        # alone (wp-36c.15).
        extra = self.root / "extra-profile"
        extra.mkdir(exist_ok=True)
        profile = ["-p", "wolfeden"]
        fresh = self._build(profile_args=profile, additional_dirs=[str(extra)])
        self.assertEqual(fresh, [
            "codex", "exec", "-p", "wolfeden", "--skip-git-repo-check",
            "--json", "--approve-for-me", "-C", str(self.work),
            "--add-dir", str(extra), "-",
        ])
        resume = self._build(profile_args=profile, thread_id=THREAD,
                             additional_dirs=[str(extra)])
        self.assertEqual(resume, [
            "codex", "exec", "-p", "wolfeden", "--approve-for-me",
            "-C", str(self.work), "--add-dir", str(extra),
            "resume", THREAD, "--skip-git-repo-check", "--json", "-",
        ])

    def test_default_profile_args_keep_the_argv_unchanged(self):
        for tid in (None, THREAD):
            with self.subTest(resume=tid is not None):
                implicit = self._build(thread_id=tid)
                explicit = self._build(thread_id=tid, profile_args=())
                none = self._build(thread_id=tid, profile_args=None)
                self.assertEqual(implicit, explicit)
                self.assertEqual(implicit, none)
                self.assertNotIn("-p", implicit)

    def test_empty_model_and_effort_omit_their_flags(self):
        argv = self._build()
        self.assertNotIn("-m", argv)
        self.assertFalse(any(t.startswith("model_reasoning_effort") for t in argv))
        self.assertEqual(argv[-3:], ["-C", str(self.work), "-"])

    def test_prompt_never_enters_argv(self):
        # The prompt is delivered on stdin via `-` (Windows 32k arg limit);
        # the builder takes no prompt at all.
        argv = self._build(model="m-1")
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("do the thing", argv)

    def test_invalid_cwd_raises_oserror_from_the_builder(self):
        # Defense in depth: the server validates before the first Popen, and
        # the builder re-validates on every call (including the pump retry).
        for bad in ("", None, str(self.root / "gone")):
            with self.subTest(cwd=bad):
                with self.assertRaises(OSError):
                    self._build(cwd=bad)


# ---------------------------------------------------------------------------
# 4. End-to-end through _spawn_codex_run_thread (fake Popen, real pump)
# ---------------------------------------------------------------------------

class _CodexLaunchParityBase(unittest.TestCase):
    """Compact hermetic base for the spawn function: every WolfeDen state path
    lives in a TemporaryDirectory and the noisy collaborators are mocked. Same
    recipe as test_reply_model_and_agy_meta_persist.py / test_codex_cli_transport.py."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd_dir = self.root / "work"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self.extra_dir = self.root / "extra"
        self.extra_dir.mkdir(parents=True, exist_ok=True)
        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack(mock.patch.object(_server._providers, "_find_codex_bin", return_value="codex"))
        # wp-36c.9 hermeticity: the spawn resolves the `-p wolfeden` Profile V2
        # flag against CODEX_HOME; the mocked _thread_env carries none, so pin
        # os.environ at a temp dir with no wolfeden.config.toml -- the host's
        # real ~/.codex can never flip argv (test_planted_profile_v2_file...
        # plants the managed file there deliberately).
        stack(mock.patch.dict(os.environ,
                              {"CODEX_HOME": str(self.root / "codex-home")}))
        # Deterministic argv: model/effort pass through to the flags verbatim.
        stack(mock.patch.object(_server._providers, "resolve_codex_model",
                                side_effect=lambda m: m))
        stack(mock.patch.object(_server._providers, "resolve_codex_effort",
                                side_effect=lambda e: e))
        # Non-pup default: a "beta" tier never enters the sandbox branch
        # (PUP_SANDBOX_ROLES = {"", "pup", "worker", "reviewer"} -- an EMPTY
        # tier is sandboxed by default, so the base must name a non-sandbox
        # tier). Pup tests override this with WOLFEDEN_TIER="pup".
        stack(mock.patch.object(_server, "_thread_env",
                                return_value={"WOLFEDEN_TIER": "beta"}))
        stack(mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None))
        stack(mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None))
        stack(mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None))
        stack(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        stack(mock.patch.object(_server, "_record_launch_event", return_value=None))
        self.addCleanup(self._stack.close)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(agy_reaper.reset_tracked_agy_procs)
        self.addCleanup(_server._ACTIVE_PROVIDER_RUNS.clear)

    def tearDown(self):
        _server._ACTIVE_PROVIDER_RUNS.clear()

    def _spawn(self, run_id, **overrides):
        kwargs = dict(run_id=run_id, model="codex-mini", cwd=str(self.cwd_dir),
                      prompt_text="parity probe", effort="medium")
        kwargs.update(overrides)
        return _server._spawn_codex_run_thread(**kwargs)

    def _spawn_and_capture(self, run_id, stdout_lines=(), pid=24680, **overrides):
        """Spawn with a fake Popen; wait for the pump to reach a terminal meta."""
        proc = _FakeProc(stdout_lines=stdout_lines, rc=0, pid=pid, feed_stdin=True)
        with mock.patch.object(_server.subprocess, "Popen", return_value=proc) as m_popen:
            self._spawn(run_id, **overrides)
            self.assertTrue(_wait_for(
                lambda: "harness:%s" % run_id not in _server._ACTIVE_PROVIDER_RUNS
                and self._meta_status(run_id) in ("done", "failed")),
                "codex run %s never finished" % run_id)
        return m_popen, proc

    def _meta_status(self, run_id):
        path = self.runs_dir / ("%s.meta.json" % run_id)
        try:
            return _read_json(path).get("status")
        except (OSError, ValueError):
            return None


class TestSpawnCodexLaunchParity(_CodexLaunchParityBase):
    def test_permission_tiers_reach_the_spawned_argv(self):
        # sandbox=None marks the writable tiers: wp-36c.15 -- they carry
        # --approve-for-me ALONE (the installed CLI conflicts it with an
        # explicit --sandbox; the preset grants workspace-write + approval).
        cases = [
            ("plan", "read-only", False),
            ("manual", "read-only", False),
            ("default", "read-only", False),
            ("acceptEdits", None, True),
            ("auto", None, True),
            ("dontAsk", None, True),
            ("bogus-mode", "read-only", False),  # fail closed, never escalate
        ]
        for i, (mode, sandbox, approve) in enumerate(cases):
            with self.subTest(mode=mode):
                run_id = "parity-tier-%d" % i
                m_popen, proc = self._spawn_and_capture(run_id, permission_mode=mode)
                argv = list(m_popen.call_args.args[0])
                self.assertEqual(argv[0], "codex")
                self.assertEqual(argv[1], "exec")
                if sandbox is None:
                    self.assertNotIn("--sandbox", argv)
                else:
                    self.assertEqual(argv[argv.index("--sandbox") + 1], sandbox)
                self.assertEqual("--approve-for-me" in argv, approve)
                # Fail-closed invariants: no full-access escalation anywhere.
                self.assertNotIn("danger-full-access", argv)
                self.assertNotIn("--full-auto", argv)
                # Explicit cwd flag + stdin prompt (never argv).
                self.assertEqual(argv[argv.index("-C") + 1], str(self.cwd_dir))
                self.assertEqual(argv[-1], "-")
                self.assertNotIn("parity probe", argv)
                self.assertTrue(_wait_for(lambda: proc.stdin.getvalue() == "parity probe"),
                                "prompt was never written to codex stdin (%s)" % mode)
                self.assertEqual(self._meta_status(run_id), "done")

    def test_popen_cwd_kwarg_is_the_validated_cwd(self):
        # The process working directory and the `-C` flag agree, and a padded
        # cwd is normalized once at the spawn boundary.
        padded = "  %s  " % self.cwd_dir
        m_popen, _ = self._spawn_and_capture("parity-cwdkw", cwd=padded)
        self.assertEqual(m_popen.call_args.kwargs["cwd"], str(self.cwd_dir))
        argv = list(m_popen.call_args.args[0])
        self.assertEqual(argv[argv.index("-C") + 1], str(self.cwd_dir))

    def test_empty_or_missing_cwd_raises_oserror_before_any_side_effect(self):
        # Fail closed (wp-36c.12): no Popen, no RUNS_DIR mkdir, no events file,
        # no meta file, no active-run registration.
        fresh_runs = self.root / "runs-never-created"
        missing_dir = str(self.root / "no-such-dir")
        for i, bad in enumerate(("", "   ", None, missing_dir)):
            with self.subTest(cwd=bad):
                run_id = "parity-badcwd-%d" % i
                with mock.patch.object(_server, "RUNS_DIR", fresh_runs), \
                     mock.patch.object(_server.subprocess, "Popen") as m_popen:
                    with self.assertRaises(OSError):
                        self._spawn(run_id, cwd=bad)
                    m_popen.assert_not_called()
                self.assertFalse(fresh_runs.exists(),
                                 "RUNS_DIR was created for a refused cwd")
                self.assertFalse((self.runs_dir / ("%s.events.jsonl" % run_id)).exists())
                self.assertFalse((self.runs_dir / ("%s.meta.json" % run_id)).exists())
                self.assertNotIn("harness:%s" % run_id, _server._ACTIVE_PROVIDER_RUNS)

    def test_valid_thread_id_resumes_with_exec_flags_before_the_verb(self):
        m_popen, _ = self._spawn_and_capture(
            "parity-resume", stdout_lines=[_thread_started(THREAD), _turn_completed()],
            existing_thread_id=THREAD)
        argv = list(m_popen.call_args.args[0])
        self.assertIn("resume", argv)
        self.assertEqual(argv[argv.index("resume") + 1], THREAD)
        # wp-36c.15: the default writable tier resumes with --approve-for-me
        # alone (no --sandbox -- the installed CLI conflicts the two), still
        # ahead of the verb per the wp-4y0.32 ordering rule.
        self.assertNotIn("--sandbox", argv)
        self.assertLess(argv.index("--approve-for-me"), argv.index("resume"))
        self.assertLess(argv.index("-C"), argv.index("resume"))
        self.assertGreater(argv.index("--skip-git-repo-check"), argv.index("resume"))
        # The captured thread id lands in meta for later turns (unchanged).
        meta = _read_json(self.runs_dir / "parity-resume.meta.json")
        self.assertEqual(meta.get("codex_thread_id"), THREAD)

    def test_non_uuid_thread_id_starts_a_fresh_run(self):
        m_popen, _ = self._spawn_and_capture("parity-fresh", existing_thread_id="not-a-uuid")
        argv = list(m_popen.call_args.args[0])
        self.assertNotIn("resume", argv)
        # wp-36c.15: the default writable tier leads with --approve-for-me
        # alone (no --sandbox -- the installed CLI conflicts the two).
        self.assertLess(argv.index("--skip-git-repo-check"), argv.index("--approve-for-me"))

    def test_planted_profile_v2_file_selects_the_dedicated_profile(self):
        # wp-36c.9: the spawn resolves `-p wolfeden` against the codex home the
        # child actually reads (CODEX_HOME, pinned hermetically in the base to
        # a dir with no Profile V2 file). Without it argv is unchanged; once
        # the managed wolfeden.config.toml exists, the flag leads right after
        # `exec` -- on the fresh AND the resume form (exec-level placement).
        m_popen, _ = self._spawn_and_capture("parity-noprofile")
        self.assertNotIn("-p", list(m_popen.call_args.args[0]))

        profile_home = self.root / "codex-home"
        profile_home.mkdir()
        (profile_home / "wolfeden.config.toml").write_text(
            "# WOLFE_CODEX_PROFILE_START (managed by wolfepack sync-skills.py)\n"
            'project_doc_fallback_filenames = ["CLAUDE.md"]\n'
            "project_doc_max_bytes = 131072\n"
            "# WOLFE_CODEX_PROFILE_END\n",
            encoding="utf-8")
        m_popen, _ = self._spawn_and_capture("parity-profile")
        argv = list(m_popen.call_args.args[0])
        self.assertEqual(argv[:4], ["codex", "exec", "-p", "wolfeden"])
        self.assertNotIn("-p", argv[4:])
        self.assertEqual(argv[-1], "-")

        m_popen, _ = self._spawn_and_capture(
            "parity-profile-resume",
            stdout_lines=[_thread_started(THREAD), _turn_completed()],
            existing_thread_id=THREAD)
        argv = list(m_popen.call_args.args[0])
        self.assertEqual(argv[:4], ["codex", "exec", "-p", "wolfeden"])
        self.assertLess(argv.index("-p"), argv.index("resume"))
        self.assertGreater(argv.index("--skip-git-repo-check"), argv.index("resume"))

    def test_additional_dirs_propagate_via_add_dir_from_project_settings(self):
        # AGY parity: permissions.get_effective_additional_dirs(cwd=cwd) feeds
        # one --add-dir pair per effective directory, on fresh AND resume.
        _write_json(self.cwd_dir / ".claude" / "settings.local.json",
                    {"permissions": {"additionalDirectories": [str(self.extra_dir)]}})
        expected = _permissions.get_effective_additional_dirs(cwd=str(self.cwd_dir))
        # permissions normalizes directory strings (slash form on Windows), so
        # compare through pathlib equality rather than raw text.
        self.assertTrue(
            any(pathlib.Path(v) == pathlib.Path(str(self.extra_dir)) for v in expected),
            "%s not among the effective additional dirs: %r" % (self.extra_dir, expected))
        for i, tid in enumerate((None, THREAD)):
            with self.subTest(resume=tid is not None):
                run_id = "parity-adddir-%d" % i
                m_popen, _ = self._spawn_and_capture(run_id, existing_thread_id=tid)
                argv = list(m_popen.call_args.args[0])
                values = [argv[j + 1] for j, t in enumerate(argv)
                          if t == codex_launch.ADD_DIR_FLAG]
                self.assertEqual(sorted(values), sorted(expected))
                # The cwd itself is never an --add-dir (permissions excludes it;
                # it appears in argv only as the -C value).
                self.assertFalse(
                    any(pathlib.Path(v) == pathlib.Path(str(self.cwd_dir)) for v in values),
                    values)

    def test_codex_pup_keeps_the_openai_key_and_gets_the_host_codex_home(self):
        # wp-4y0.30/.32 scrub parity, unchanged by the wp-36c.12 extraction.
        host_home = self.root / "host-home"
        (host_home / ".codex").mkdir(parents=True)
        pup_env = {"WOLFEDEN_TIER": "pup", "OPENAI_API_KEY": "sk-test-oai",
                   "ANTHROPIC_API_KEY": "sk-ant-test", "CODEX_HOME": ""}
        with mock.patch.object(_server, "_thread_env", return_value=dict(pup_env)), \
             mock.patch.object(pathlib.Path, "home", return_value=host_home):
            m_popen, _ = self._spawn_and_capture("parity-pup-codex", model="codex-mini")
            env = dict(m_popen.call_args.kwargs["env"])
        self.assertEqual(env.get("OPENAI_API_KEY"), "sk-test-oai")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env.get("CODEX_HOME"), str(host_home / ".codex"))

    def test_non_codex_pup_loses_the_openai_key_and_never_inherits_codex_home(self):
        host_home = self.root / "host-home"
        (host_home / ".codex").mkdir(parents=True)
        pup_env = {"WOLFEDEN_TIER": "pup", "OPENAI_API_KEY": "sk-test-oai",
                   "ANTHROPIC_API_KEY": "sk-ant-test", "CODEX_HOME": str(host_home / ".codex")}
        with mock.patch.object(_server, "_thread_env", return_value=dict(pup_env)), \
             mock.patch.object(pathlib.Path, "home", return_value=host_home):
            m_popen, _ = self._spawn_and_capture("parity-pup-other", model="deepseek")
            env = dict(m_popen.call_args.kwargs["env"])
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CODEX_HOME"):
            self.assertNotIn(key, env)


if __name__ == "__main__":
    unittest.main(verbosity=2)