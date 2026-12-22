"""Tests for unrestricted Council Alpha execution and Council initial context seeding."""

import pathlib
import sys
import tempfile
import threading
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

import council as _council  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


class ProviderTimeoutAndStreamingTests(unittest.TestCase):
    def test_streaming_subprocess_no_timeout_completes(self):
        cmd = [sys.executable, "-c", "print('hello-council')"]
        ok, text, err, sid = _providers._run_streaming_subprocess(
            cmd, cwd=str(ROOT), env=None, timeout=None
        )
        self.assertTrue(ok)
        self.assertEqual(text, "hello-council")
        self.assertIsNone(err)
        self.assertIsNone(sid)

    def test_streaming_subprocess_zero_timeout_disables_timeout(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(0.2); print('still-alive')"]
        ok, text, err, _sid = _providers._run_streaming_subprocess(
            cmd, cwd=str(ROOT), env=None, timeout=0
        )
        self.assertTrue(ok)
        self.assertEqual(text, "still-alive")
        self.assertIsNone(err)

    def test_streaming_subprocess_preset_stop_event_skips_spawn(self):
        stop_ev = threading.Event()
        stop_ev.set()
        with mock.patch("subprocess.Popen") as m_popen:
            ok, text, err, sid = _providers._run_streaming_subprocess(
                [sys.executable, "-c", "print('never')"],
                cwd=str(ROOT),
                env=None,
                timeout=None,
                stop_event=stop_ev,
            )
        m_popen.assert_not_called()
        self.assertFalse(ok)
        self.assertEqual(text, "")
        self.assertEqual(err, "Stopped by user")
        self.assertIsNone(sid)

    def test_streaming_subprocess_stop_event_cancels_when_no_timeout(self):
        stop_ev = threading.Event()
        cmd = [sys.executable, "-c", "import time, sys; print('started', flush=True); time.sleep(30)"]
        seen = []

        def _on_ev(ev):
            seen.append(ev)
            stop_ev.set()

        ok, text, err, _sid = _providers._run_streaming_subprocess(
            cmd, cwd=str(ROOT), env=None, timeout=None, on_event=_on_ev, stop_event=stop_ev
        )
        self.assertFalse(ok)
        self.assertEqual(err, "Stopped by user")
        self.assertIn("started", text)
        self.assertTrue(seen)

    def test_streaming_subprocess_nonzero_exit_does_not_duplicate_stdout_in_error(self):
        cmd = [sys.executable, "-c", "import sys; print('partial answer'); sys.exit(2)"]
        ok, text, err, _sid = _providers._run_streaming_subprocess(
            cmd, cwd=str(ROOT), env=None, timeout=None
        )
        self.assertFalse(ok)
        self.assertEqual(text, "partial answer")
        self.assertEqual(err, "Exit code 2")

    def test_streaming_subprocess_parses_agy_stream_json_and_dedups_unindexed_tools(self):
        conv_uuid = "11111111-2222-3333-4444-555555555555"
        events = [
            {"event": "init", "conversation_id": conv_uuid, "init": {"model": "gemini-4-neon-high"}},
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "read_file",
                    "tool_info": {"parameters": {"Path": "/workspace/VERSION"}},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "state": "DONE",
                    "tool_name": "read_file",
                    "tool_info": {"output": "1.0.0"},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "run_command",
                    "tool_info": {"parameters": {"CommandLine": "git status"}},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_type": "tool",
                    "state": "DONE",
                    "tool_name": "run_command",
                    "tool_info": {"output": "clean"},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 2, "step_type": "agent_response", "text_delta": "Part one."},
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 2, "step_type": "agent_response", "state": "DONE"},
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 3, "step_type": "agent_response", "text_delta": "Part two."},
            },
            {
                "event": "result",
                "conversation_id": conv_uuid,
                "result": {"status": "SUCCESS", "response": "Part two.", "conversation_id": conv_uuid},
            },
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        emitted = []
        ok, text, err, sid = _providers._run_streaming_subprocess(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            env=None,
            timeout=None,
            on_event=emitted.append,
        )
        self.assertTrue(ok)
        self.assertEqual(text, "Part one.\n\nPart two.")
        self.assertIsNone(err)
        self.assertEqual(sid, conv_uuid)
        tool_events = [e for e in emitted if e.get("kind") == "tool"]
        self.assertEqual(len(tool_events), 2)
        self.assertEqual(tool_events[0]["name"], "read_file")
        self.assertEqual(tool_events[1]["name"], "run_command")

    def test_streaming_subprocess_agy_error_without_status(self):
        events = [
            {"event": "result", "result": {"error": "quota exceeded"}},
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        ok, _text, err, _sid = _providers._run_streaming_subprocess(
            [sys.executable, "-c", script], cwd=str(ROOT), env=None, timeout=None
        )
        self.assertFalse(ok)
        self.assertEqual(err, "quota exceeded")

    def test_streaming_subprocess_parses_codex_json_events(self):
        events = [
            {"type": "item.started", "item": {"id": "cmd1", "type": "command_execution", "command": "pytest -q"}},
            {"type": "item.completed", "item": {"id": "cmd1", "type": "command_execution", "command": "pytest -q"}},
            {"type": "item.completed", "item": {"id": "msg1", "type": "agent_message", "text": "All checks green."}},
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        emitted = []
        ok, text, err, _sid = _providers._run_streaming_subprocess(
            [sys.executable, "-c", script], cwd=str(ROOT), env=None, timeout=None, on_event=emitted.append
        )
        self.assertTrue(ok)
        self.assertEqual(text, "All checks green.")
        self.assertIsNone(err)
        tool_events = [e for e in emitted if e.get("kind") == "tool"]
        self.assertEqual(len(tool_events), 1)
        self.assertIn("pytest", tool_events[0]["summary"])

    def test_claude_allowed_tools_omitted_when_none_and_kept_by_default(self):
        captured = []

        def fake_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured.append((list(cmd), timeout))
            return True, "ok", None, None

        with mock.patch.object(_providers, "_find_claude_bin", return_value="claude"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            _providers.run_provider_prompt(
                "claude-opus", "hi", str(ROOT), permission_mode="acceptEdits",
                timeout=None, on_event=lambda _e: None, allowed_tools=None,
            )
            _providers.run_provider_prompt(
                "claude-opus", "hi", str(ROOT), permission_mode="acceptEdits",
                timeout=120, on_event=lambda _e: None,
            )

        unrestricted_cmd, unrestricted_timeout = captured[0]
        default_cmd, default_timeout = captured[1]
        self.assertNotIn("--allowedTools", unrestricted_cmd)
        self.assertIsNone(unrestricted_timeout)
        self.assertIn("--allowedTools", default_cmd)
        self.assertEqual(default_timeout, 120)

    def test_antigravity_streaming_uses_stream_json_and_streaming_subprocess(self):
        captured = []

        def fake_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured.append((list(cmd), timeout, stop_event))
            return True, "neon-answer", None, "11111111-2222-3333-4444-555555555555"

        stop_ev = threading.Event()
        with mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
             mock.patch.object(_providers, "probe_native_cli_status", return_value={"agy": {"authenticated": True, "bin_path": "agy"}}), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            res = _providers.run_provider_prompt(
                "antigravity-pro", "hi", str(ROOT), permission_mode="acceptEdits",
                timeout=None, on_event=lambda _e: None, stop_event=stop_ev, allowed_tools=None,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["text"], "neon-answer")
        self.assertEqual(res["transport"], "agy_cli")
        cmd, timeout_val, passed_stop = captured[0]
        self.assertIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertIsNone(timeout_val)
        self.assertIs(passed_stop, stop_ev)

    def test_codex_streaming_uses_full_auto_and_stdin(self):
        captured = []

        def fake_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured.append((list(cmd), input_text, timeout))
            return True, "codex-answer", None, None

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            res = _providers.run_provider_prompt(
                "codex-gpt", "big prompt body", str(ROOT), permission_mode="acceptEdits",
                timeout=None, on_event=lambda _e: None, allowed_tools=None,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["text"], "codex-answer")
        cmd, inp, timeout_val = captured[0]
        self.assertIn("--approve-for-me", cmd)
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertNotIn("--full-auto", cmd)
        self.assertEqual(cmd[-1], "-")
        self.assertEqual(inp, "big prompt body")
        self.assertIsNone(timeout_val)


class CouncilCapabilitiesAndContextTests(unittest.TestCase):
    def test_invoke_alpha_turn_defaults_to_read_only_and_bounded_timeout(self):
        with mock.patch.object(_providers, "run_provider_prompt", return_value={"ok": True, "text": "done"}) as m_run:
            _server._invoke_alpha_turn({"handle": "alpha1", "model": "antigravity-pro"}, "prompt", str(ROOT))
        m_run.assert_called_once()
        kwargs = m_run.call_args.kwargs
        self.assertEqual(kwargs["permission_mode"], "plan")
        self.assertEqual(kwargs["timeout"], _server.DEFAULT_COUNCIL_TURN_TIMEOUT_S)
        self.assertGreater(kwargs["timeout"], 0)
        self.assertEqual(kwargs["allowed_tools"], _server.COUNCIL_READ_ONLY_TOOLS)
        self.assertTrue(kwargs["ephemeral"])

    def test_council_persists_context_and_injects_into_prompt_on_every_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            councils_file = tmp_path / "councils.json"
            alphas_file = tmp_path / "alphas.json"
            seen_prompts = []

            def fake_invoke(alpha, prompt, cwd, snapshot, on_event=None, stop_event=None):
                seen_prompts.append((alpha["handle"], prompt))
                return {"ok": True, "text": f"reply from {alpha['handle']}"}

            res = _council.start_council(
                {
                    "topic": "Plan the council overhaul",
                    "participants": ["wolfe", "neon"],
                    "max_rounds": 2,
                    "cwd": str(ROOT),
                    "context": "## Workspace\n- Branch: main\n- Active work: council seed",
                    "context_sources": ["workspace:main", "thread:Alpha"],
                },
                fake_invoke,
                path=councils_file,
                alphas_path=alphas_file,
                background=False,
            )

            self.assertEqual(res["status"], "done")
            self.assertEqual(res["context"], "## Workspace\n- Branch: main\n- Active work: council seed")
            self.assertEqual(res["context_sources"], ["workspace:main", "thread:Alpha"])
            self.assertEqual(len(seen_prompts), 4)
            for _handle, prompt in seen_prompts:
                self.assertIn("Starting Context (current state when this council was convened):", prompt)
                self.assertIn("Active work: council seed", prompt)
                self.assertNotIn("Provide your next concise", prompt)
                self.assertIn("read-only", prompt)
                self.assertTrue(_server._is_ephemeral_council_prompt(prompt))

    def test_consult_alpha_preserves_context_and_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            councils_file = tmp_path / "councils.json"
            alphas_file = tmp_path / "alphas.json"
            seen = []

            def fake_invoke(alpha, prompt, cwd, snapshot, on_event=None, stop_event=None):
                seen.append(prompt)
                return {"ok": True, "text": "consult reply"}

            out = _council.consult_alpha(
                "wolfe",
                "neon",
                "Check routing",
                str(ROOT),
                fake_invoke,
                path=councils_file,
                alphas_path=alphas_file,
                background=False,
                context="Current status: routing PR merged",
                context_sources=["thread:Alpha"],
                project_id="proj_123",
            )
            c = out["council"]
            self.assertEqual(c["context"], "Current status: routing PR merged")
            self.assertEqual(c["context_sources"], ["thread:Alpha"])
            self.assertEqual(c["project_id"], "proj_123")
            self.assertTrue(all("Current status: routing PR merged" in p for p in seen))

    def test_draft_council_context_reads_workspace_git_and_handles_non_git(self):
        draft = _server._draft_council_context(cwd=str(ROOT))
        self.assertIn("## Workspace", draft["context"])
        self.assertIn("Recent commits:", draft["context"])
        self.assertTrue(any(s.startswith("workspace:") for s in draft["sources"]))

        with tempfile.TemporaryDirectory() as tmp:
            non_git = _server._draft_council_context(cwd=tmp)
            self.assertIn("## Workspace", non_git["context"])
            self.assertIn(tmp, non_git["context"])


if __name__ == "__main__":
    unittest.main()
