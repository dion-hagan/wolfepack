"""wp-4y0.34: a Council-sized prompt must never travel as subprocess argv.

Windows ``CreateProcess`` caps the entire command line at 32,767 characters.
Every provider branch used to paste the cumulative Council prompt straight into
argv, so a multi-round Council died with::

    OSError: [WinError 206] The filename or extension is too long

``agy_cli`` was the outlier. ``claude``, ``codex``, CCR and local Basalt all
already piped the prompt on stdin, while the ``agy`` branch of
``providers.run_provider_prompt`` put the prompt after ``-p`` and passed
``input_text=None``, and ``server._spawn_agy_run_thread`` did the same with
``stdin=subprocess.DEVNULL``. These tests pin every branch to stdin and hold
argv to a fixed budget.
"""

import io
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

# A cumulative Council prompt: several rounds of seeded context glued together.
# Comfortably past both the 32,767-char CreateProcess cap and the argv budget
# these tests hold the command line to.
SENTINEL = "WP-4Y0-34-COUNCIL-PROMPT"
PROMPT = SENTINEL + "\n" + ("Round context line. " * 2000)
CONVO_UUID = "11111111-2222-3333-4444-555555555555"
ARGV_BUDGET = 8192


def _wait_for(pred, timeout=8.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


class _FakeStdin(io.StringIO):
    """StringIO that survives close() so a test can read what the child got."""

    def close(self):
        pass


class _FakeProcResult:
    """Shape ``_run_subprocess`` returns: parsed stdout, stderr, return code."""

    def __init__(self, stdout, stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class CouncilPromptArgvTests(unittest.TestCase):
    """No provider branch may put the prompt in argv; all must use stdin."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.cwd = self.root / "worktree"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._tmp.cleanup)
        self.assertGreater(len(PROMPT), 40000)

    def tearDown(self):
        _wait_for(lambda: not _server._ACTIVE_PROVIDER_RUNS, timeout=5.0)

    # -- helpers ---------------------------------------------------------

    def _assert_prompt_off_argv(self, cmd, prompt=PROMPT, bare_flag="-p"):
        """argv must be flag-shaped only: no prompt text, and a fixed budget.

        ``bare_flag`` is the print-mode flag that must stay valueless (``-p`` for
        claude/agy); codex instead ends argv with a ``-`` positional and passes
        ``bare_flag=None``.
        """
        cmd = [str(a) for a in cmd]
        joined = " ".join(cmd)
        self.assertNotIn(SENTINEL, joined)
        self.assertNotIn(prompt, joined)
        total = sum(len(a) for a in cmd)
        self.assertLess(
            total, ARGV_BUDGET,
            "argv totals %d chars: %r" % (total, cmd),
        )
        if bare_flag is None:
            return
        # The prompt must not merely be small, it must be absent: the print flag
        # is bare and its value slot is taken by the next flag.
        self.assertIn(bare_flag, cmd)
        following = cmd[cmd.index(bare_flag) + 1]
        self.assertTrue(
            following.startswith("--"),
            "%s must stay a bare flag; got %r after it" % (bare_flag, following),
        )

    def _assert_agy_stdin_argv(self, cmd, prompt=PROMPT):
        """agy must pass `--input-format text` (never `-p`) and keep prompt off argv."""
        cmd = [str(a) for a in cmd]
        self._assert_prompt_off_argv(cmd, prompt=prompt, bare_flag=None)
        self.assertNotIn("-p", cmd, "bare -p fails arg-parsing in agy: %r" % (cmd,))
        self.assertNotIn("--print", cmd, "bare --print fails arg-parsing in agy: %r" % (cmd,))
        self.assertIn("--input-format", cmd)
        self.assertEqual(cmd[cmd.index("--input-format") + 1], "text")

    def _agy_cli_status(self):
        return {"agy": {"authenticated": True, "bin_path": "agy"}}

    # -- agy_cli via providers.run_provider_prompt -----------------------

    def test_agy_cli_streaming_keeps_prompt_off_argv(self):
        captured = {}

        def fake_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["cmd"] = list(cmd)
            captured["input_text"] = input_text
            return True, "neon-answer", None, CONVO_UUID

        with mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
             mock.patch.object(_providers, "probe_native_cli_status",
                               return_value=self._agy_cli_status()), \
             mock.patch.object(_providers._permissions, "get_effective_additional_dirs",
                               return_value=()), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            res = _providers.run_provider_prompt(
                "antigravity-pro", PROMPT, str(self.cwd), permission_mode="acceptEdits",
                timeout=60, on_event=lambda _e: None,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["transport"], "agy_cli")
        self._assert_agy_stdin_argv(captured["cmd"])
        self.assertEqual(captured["input_text"], PROMPT)

    def test_agy_cli_non_streaming_keeps_prompt_off_argv(self):
        captured = {}

        def fake_run(cmd, cwd, env, timeout, input_text=None):
            captured["cmd"] = list(cmd)
            captured["input_text"] = input_text
            return _FakeProcResult(json.dumps({
                "status": "SUCCESS",
                "response": "neon-answer",
                "conversation_id": CONVO_UUID,
            }))

        with mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
             mock.patch.object(_providers, "probe_native_cli_status",
                               return_value=self._agy_cli_status()), \
             mock.patch.object(_providers._permissions, "get_effective_additional_dirs",
                               return_value=()), \
             mock.patch.object(_providers, "_run_subprocess", side_effect=fake_run):
            res = _providers.run_provider_prompt(
                "antigravity-pro", PROMPT, str(self.cwd), permission_mode="acceptEdits",
                timeout=60,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["transport"], "agy_cli")
        self._assert_agy_stdin_argv(captured["cmd"])
        self.assertEqual(captured["input_text"], PROMPT)

    # -- agy_cli via server._spawn_agy_run_thread -------------------------

    def test_spawn_agy_run_thread_keeps_prompt_off_argv_and_feeds_stdin(self):
        captured = {}

        class _FakeAgyProc:
            def __init__(self, pid=31337):
                self.pid = pid
                lines = [
                    json.dumps({"event": "init", "conversation_id": CONVO_UUID,
                                "init": {"model": "gemini-4-neon-high"}}),
                    json.dumps({"event": "result", "conversation_id": CONVO_UUID,
                                "result": {"status": "SUCCESS", "response": "All done",
                                           "duration_seconds": 0.3, "num_turns": 1}}),
                ]
                self.stdout = io.StringIO("\n".join(lines) + "\n")
                self.stderr = io.StringIO("")
                self.stdin = _FakeStdin()

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        def fake_popen(cmd_args, **kwargs):
            captured["cmd"] = list(cmd_args)
            captured["stdin_kw"] = kwargs.get("stdin")
            proc = _FakeAgyProc()
            captured["proc"] = proc
            return proc

        with mock.patch.object(_server, "RUNS_DIR", self.runs_dir), \
             mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs",
                               return_value=[]), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
             mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
             mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
            _server._spawn_agy_run_thread(
                run_id="winerror206-agy",
                model="antigravity-pro",
                cwd=str(self.cwd),
                prompt_text=PROMPT,
            )
            fed = _wait_for(
                lambda: bool(captured.get("proc"))
                and captured["proc"].stdin.getvalue() == PROMPT
                and "harness:winerror206-agy" not in _server._ACTIVE_PROVIDER_RUNS
            )

        self.assertTrue(fed, "the 40k Council prompt never reached the agy child's stdin")
        proc = captured["proc"]
        self._assert_agy_stdin_argv(captured["cmd"])
        self.assertEqual(proc.stdin.getvalue(), PROMPT)
        # A regression back to DEVNULL would starve the child silently.
        self.assertEqual(captured["stdin_kw"], subprocess.PIPE)

    def test_spawn_agy_run_thread_strips_nul_from_the_stdin_prompt(self):
        """The NUL guarantee moves with the prompt: argv no longer carries it."""
        captured = {}
        nul = chr(0)

        class _FakeAgyProc:
            def __init__(self, pid=31338):
                self.pid = pid
                self.stdout = io.StringIO("")
                self.stderr = io.StringIO("")
                self.stdin = _FakeStdin()

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        def fake_popen(cmd_args, **kwargs):
            captured["cmd"] = list(cmd_args)
            proc = _FakeAgyProc()
            captured["proc"] = proc
            return proc

        with mock.patch.object(_server, "RUNS_DIR", self.runs_dir), \
             mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs",
                               return_value=[]), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
             mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
             mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
            _server._spawn_agy_run_thread(
                run_id="winerror206-nul",
                model="antigravity-pro",
                cwd=str(self.cwd),
                prompt_text="hello%s world" % nul,
                fallback_prompt_text="fallback%s text" % nul,
            )
            _wait_for(
                lambda: bool(captured.get("proc"))
                and "hello world" in captured["proc"].stdin.getvalue()
                and "harness:winerror206-nul" not in _server._ACTIVE_PROVIDER_RUNS
            )

        self.assertTrue(captured, "subprocess.Popen was never called")
        self._assert_agy_stdin_argv(captured["cmd"], prompt="hello world")
        for arg in captured["cmd"]:
            self.assertNotIn(nul, str(arg))
        # NUL must not survive onto stdin either, or Popen/the child rejects it.
        self.assertNotIn(nul, captured["proc"].stdin.getvalue())

    # -- claude and codex were already correct; keep them that way --------

    def test_claude_cli_keeps_prompt_off_argv(self):
        captured = {}

        def fake_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["cmd"] = list(cmd)
            captured["input_text"] = input_text
            return True, "claude-answer", None, None

        settings_path = str(self.root / "isolated-settings.json")
        with mock.patch.object(_providers, "_find_claude_bin", return_value="claude"), \
             mock.patch.object(_providers._permissions, "write_gate0_fallback_policy",
                               return_value=None), \
             mock.patch.object(_providers._permissions, "write_isolated_gate0_settings",
                               return_value=settings_path), \
             mock.patch.object(_providers._permissions, "get_effective_additional_dirs",
                               return_value=()), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            res = _providers.run_provider_prompt(
                "claude-opus", PROMPT, str(self.cwd), permission_mode="acceptEdits",
                timeout=60, on_event=lambda _e: None,
            )

        self.assertTrue(res["ok"], res)
        self._assert_prompt_off_argv(captured["cmd"])
        self.assertEqual(captured["input_text"], PROMPT)

    def test_codex_cli_keeps_prompt_off_argv(self):
        captured = {}

        def fake_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["cmd"] = list(cmd)
            captured["input_text"] = input_text
            return True, "codex-answer", None, None

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            res = _providers.run_provider_prompt(
                "codex-gpt", PROMPT, str(self.cwd), permission_mode="acceptEdits",
                timeout=60, on_event=lambda _e: None,
            )

        self.assertTrue(res["ok"], res)
        self._assert_prompt_off_argv(captured["cmd"], bare_flag=None)
        self.assertEqual(captured["input_text"], PROMPT)
        # codex reads the prompt from the trailing "-" positional.
        self.assertEqual(captured["cmd"][-1], "-")


if __name__ == "__main__":
    unittest.main()