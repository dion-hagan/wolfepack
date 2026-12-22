"""Tests for unrestricted Council Alpha execution and Council initial context seeding."""

import json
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

import antigravity_store as _agy_store  # noqa: E402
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

    # --- wp-4y0.33: multi-step agy turns must never return blank text ---------

    def test_streaming_subprocess_agy_multistep_done_text_captured_without_deltas(self):
        # A multi-step agy turn that streams no text_delta chunks and delivers
        # the final body on the agent_response DONE step must still return that
        # text (previously: ok=True with text "").
        conv_uuid = "11111111-2222-3333-4444-555555555555"
        events = [
            {"event": "init", "conversation_id": conv_uuid, "init": {"model": "gemini-4-neon-high"}},
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "thinking", "state": "DONE", "thinking": "Inspect the repo first."},
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 2, "step_type": "tool", "state": "ACTIVE",
                    "tool_name": "read_file",
                    "tool_info": {"parameters": {"Path": "/workspace/VERSION"}},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 2, "step_type": "tool", "state": "DONE",
                    "tool_name": "read_file",
                    "tool_info": {"output": "1.0.0"},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 3, "step_type": "tool", "state": "ACTIVE",
                    "tool_name": "run_command",
                    "tool_info": {"parameters": {"CommandLine": "git status"}},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 3, "step_type": "tool", "state": "DONE",
                    "tool_name": "run_command",
                    "tool_info": {"output": "clean"},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 4, "step_type": "agent_response", "state": "DONE",
                    "text": "The repo is clean and VERSION is 1.0.0.",
                },
            },
            {
                "event": "result",
                "conversation_id": conv_uuid,
                "result": {"status": "SUCCESS", "response": "", "conversation_id": conv_uuid},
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
        self.assertEqual(text, "The repo is clean and VERSION is 1.0.0.")
        self.assertIsNone(err)
        self.assertEqual(sid, conv_uuid)
        # The live stream shows the DONE body exactly once.
        streamed = "".join(e.get("text") or "" for e in emitted if e.get("kind") == "text_delta")
        self.assertEqual(streamed, text)

    def test_streaming_subprocess_agy_done_text_deduped_against_streamed_deltas(self):
        # When deltas AND a matching full DONE body arrive for the same step,
        # the response must be captured exactly once — never doubled.
        conv_uuid = "33333333-4444-5555-6666-777777777777"
        events = [
            {"event": "init", "conversation_id": conv_uuid, "init": {"model": "gemini-4-neon-high"}},
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "Hello "},
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "world."},
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "agent_response", "state": "DONE", "text": "Hello world."},
            },
            {
                "event": "result",
                "conversation_id": conv_uuid,
                "result": {"status": "SUCCESS", "response": "", "conversation_id": conv_uuid},
            },
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        emitted = []
        ok, text, err, _sid = _providers._run_streaming_subprocess(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            env=None,
            timeout=None,
            on_event=emitted.append,
        )
        self.assertTrue(ok)
        self.assertEqual(text, "Hello world.")
        self.assertIsNone(err)
        streamed = "".join(e.get("text") or "" for e in emitted if e.get("kind") == "text_delta")
        self.assertEqual(streamed, "Hello world.")

    def test_streaming_subprocess_agy_done_text_extends_streamed_deltas(self):
        # When the DONE body is the authoritative extended version of the
        # streamed deltas, the segment is replaced — never appended to.
        conv_uuid = "44444444-5555-6666-8888-999999999999"
        events = [
            {"event": "init", "conversation_id": conv_uuid, "init": {"model": "gemini-4-neon-high"}},
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "Part "},
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "one."},
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "agent_response", "state": "DONE", "text": "Part one. Done."},
            },
            {
                "event": "result",
                "conversation_id": conv_uuid,
                "result": {"status": "SUCCESS", "response": "", "conversation_id": conv_uuid},
            },
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        ok, text, err, _sid = _providers._run_streaming_subprocess(
            [sys.executable, "-c", script], cwd=str(ROOT), env=None, timeout=None
        )
        self.assertTrue(ok)
        self.assertEqual(text, "Part one. Done.")
        self.assertIsNone(err)

    def test_streaming_subprocess_agy_intermediate_and_final_responses_captured(self):
        # Multi-step turn: an intermediate agent_response before tool calls and
        # a final one after — the final text must be captured.
        conv_uuid = "66666666-7777-8888-9999-aaaaaaaaaaaa"
        events = [
            {"event": "init", "conversation_id": conv_uuid, "init": {"model": "gemini-4-neon-high"}},
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 1, "step_type": "agent_response", "state": "DONE",
                    "text": "Let me check the repo.",
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 2, "step_type": "tool", "state": "ACTIVE",
                    "tool_name": "read_file",
                    "tool_info": {"parameters": {"Path": "/workspace/VERSION"}},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 2, "step_type": "tool", "state": "DONE",
                    "tool_name": "read_file",
                    "tool_info": {"output": "1.0.0"},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 3, "step_type": "agent_response", "state": "DONE",
                    "text": "The repo is clean; VERSION is 1.0.0.",
                },
            },
            {
                "event": "result",
                "conversation_id": conv_uuid,
                "result": {"status": "SUCCESS", "response": "", "conversation_id": conv_uuid},
            },
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        ok, text, err, _sid = _providers._run_streaming_subprocess(
            [sys.executable, "-c", script], cwd=str(ROOT), env=None, timeout=None
        )
        self.assertTrue(ok)
        self.assertIn("The repo is clean; VERSION is 1.0.0.", text)
        self.assertIn("Let me check the repo.", text)
        self.assertEqual(text, "Let me check the repo.\n\nThe repo is clean; VERSION is 1.0.0.")
        self.assertIsNone(err)

    def test_streaming_subprocess_agy_result_body_key_fallbacks(self):
        # An empty result.response must not blank a captured stream: the
        # result body falls back to text / output / message keys.
        conv_uuid = "77777777-8888-9999-aaaaaaaa-bbbbbbbbbbbb"
        events = [
            {"event": "init", "conversation_id": conv_uuid, "init": {"model": "gemini-4-neon-high"}},
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "Checking now."},
            },
            {
                "event": "result",
                "conversation_id": conv_uuid,
                "result": {"status": "SUCCESS", "response": "", "output": "Final answer is 42."},
            },
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        ok, text, err, _sid = _providers._run_streaming_subprocess(
            [sys.executable, "-c", script], cwd=str(ROOT), env=None, timeout=None
        )
        self.assertTrue(ok)
        self.assertEqual(text, "Final answer is 42.")
        self.assertIsNone(err)

    def test_agy_payload_text_shape_handling(self):
        # Unit-level coverage of the body-shape extraction shared by the
        # streaming and non-streaming agy paths.
        self.assertEqual(_providers._agy_payload_text({"response": "R", "text": "T"}, ("response", "text")), "R")
        self.assertEqual(_providers._agy_payload_text({"response": "   ", "text": "T"}, ("response", "text")), "T")
        self.assertEqual(_providers._agy_payload_text({"message": {"content": "M"}}, ("message",)), "M")
        self.assertEqual(
            _providers._agy_payload_text(
                {"content": [{"type": "text", "text": "B1"}, {"type": "text", "text": "B2"}]},
                ("content",),
            ),
            "B1B2",
        )
        self.assertEqual(_providers._agy_payload_text({}, ("text",)), "")
        self.assertEqual(_providers._agy_payload_text(None, ("text",)), "")
        self.assertEqual(
            _providers._agy_step_full_text({"step_type": "agent_response", "state": "DONE", "response": "R"}),
            "R",
        )

    def test_streaming_subprocess_agy_empty_stream_falls_back_to_transcript(self):
        # When every capture path is empty but the conversation id is known,
        # the final PLANNER_RESPONSE text is recovered from the brain
        # transcript (server.py harness rule: last PLANNER_RESPONSE with
        # content and no pending tool_calls after the last explicit USER_INPUT).
        conv_uuid = "12345678-1234-5678-9abc-def012345678"
        events = [
            {"event": "init", "conversation_id": conv_uuid, "init": {"model": "gemini-4-neon-high"}},
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 1, "step_type": "tool", "state": "ACTIVE",
                    "tool_name": "read_file", "tool_info": {},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_uuid,
                "step_update": {
                    "step_index": 1, "step_type": "tool", "state": "DONE",
                    "tool_name": "read_file", "tool_info": {},
                },
            },
            {
                "event": "result",
                "conversation_id": conv_uuid,
                "result": {"status": "SUCCESS", "response": "", "conversation_id": conv_uuid},
            },
        ]
        script = "import json\nfor e in %r:\n    print(json.dumps(e), flush=True)\n" % (events,)
        with tempfile.TemporaryDirectory() as tmp:
            brain = pathlib.Path(tmp)
            log_path = brain / conv_uuid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-22T10:00:00Z", "content": "council question"},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-12-22T10:00:01Z", "content": "", "tool_calls": [{"name": "read_file"}]},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-12-22T10:00:05Z", "content": "Recovered final answer from the transcript."},
            ]
            log_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            with mock.patch.object(_agy_store, "ANTIGRAVITY_CLI_BRAIN_DIR", brain):
                ok, text, err, sid = _providers._run_streaming_subprocess(
                    [sys.executable, "-c", script], cwd=str(ROOT), env=None, timeout=None
                )
        self.assertTrue(ok)
        self.assertEqual(text, "Recovered final answer from the transcript.")
        self.assertIsNone(err)
        self.assertEqual(sid, conv_uuid)

    def test_run_provider_prompt_agy_json_mode_captures_alternate_body_keys(self):
        # Non-streaming agy JSON payload: response empty but text / output /
        # message carries the body.
        class _FakeProc:
            returncode = 0
            stderr = ""

        with mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
             mock.patch.object(_providers, "probe_native_cli_status", return_value={"agy": {"authenticated": True, "bin_path": "agy"}}):
            for key in ("text", "output", "message"):
                proc = _FakeProc()
                proc.stdout = json.dumps({
                    "status": "SUCCESS",
                    "response": "",
                    key: "JSON body via %s" % key,
                    "conversation_id": "11111111-2222-3333-4444-555555555555",
                })
                with mock.patch.object(_providers, "_run_subprocess", return_value=proc):
                    res = _providers.run_provider_prompt(
                        "antigravity-pro", "hi", str(ROOT), permission_mode="plan", timeout=None
                    )
                self.assertTrue(res["ok"], key)
                self.assertEqual(res["text"], "JSON body via %s" % key, key)
                self.assertEqual(res["transport"], "agy_cli")

    def test_run_provider_prompt_agy_json_empty_response_falls_back_to_transcript(self):
        # Non-streaming agy JSON with an empty response and a known
        # conversation id: the transcript fallback recovers the final text.
        conv_uuid = "22222222-3333-4444-5555-666666666666"

        class _FakeProc:
            returncode = 0
            stderr = ""
            stdout = json.dumps({"status": "SUCCESS", "response": "", "conversation_id": conv_uuid})

        with tempfile.TemporaryDirectory() as tmp:
            brain = pathlib.Path(tmp)
            log_path = brain / conv_uuid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-22T11:00:00Z", "content": "council question"},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-12-22T11:00:05Z", "content": "Recovered JSON answer."},
            ]
            log_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            with mock.patch.object(_agy_store, "ANTIGRAVITY_CLI_BRAIN_DIR", brain), \
                 mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
                 mock.patch.object(_providers, "probe_native_cli_status", return_value={"agy": {"authenticated": True, "bin_path": "agy"}}), \
                 mock.patch.object(_providers, "_run_subprocess", return_value=_FakeProc()):
                res = _providers.run_provider_prompt(
                    "antigravity-pro", "hi", str(ROOT), permission_mode="plan", timeout=None
                )
        self.assertTrue(res["ok"])
        self.assertEqual(res["text"], "Recovered JSON answer.")
        self.assertEqual(res["transport"], "agy_cli")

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

    # --- wp-4y0.33: empty provider text must never persist as a silent "done" --

    def test_invoke_alpha_turn_empty_provider_text_surfaces_explicit_error(self):
        original = {
            "ok": True,
            "text": "   ",
            "model": "antigravity-pro",
            "transport": "agy_cli",
            "error": None,
        }
        with mock.patch.object(_providers, "run_provider_prompt", return_value=original):
            res = _server._invoke_alpha_turn(
                {"handle": "alpha1", "model": "antigravity-pro"}, "prompt", str(ROOT)
            )
        # The blank "ok" result becomes an explicit error ...
        self.assertFalse(res["ok"])
        self.assertIn("empty response", str(res["error"]))
        # ... without mutating the provider's own result dict.
        self.assertTrue(original["ok"])
        self.assertEqual(original["text"], "   ")
        self.assertIsNone(original["error"])
        # ... and Council normalization keeps it an error turn, not a silent done.
        ok, text, _model, error = _council._normalize_invoke_result(
            res, {"handle": "alpha1", "model": "antigravity-pro"}
        )
        self.assertFalse(ok)
        self.assertEqual(text, "")
        self.assertIn("empty response", error)

    def test_invoke_alpha_turn_empty_text_error_counts_tool_steps(self):
        def fake_run(**kwargs):
            on_event = kwargs.get("on_event")
            if callable(on_event):
                on_event({"kind": "tool", "name": "Read", "summary": "VERSION"})
                on_event({"kind": "tool", "name": "Grep", "summary": "pattern"})
            return {"ok": True, "text": "", "error": None}

        with mock.patch.object(_providers, "run_provider_prompt", side_effect=fake_run):
            res = _server._invoke_alpha_turn(
                {"handle": "alpha1", "model": "antigravity-pro"},
                "prompt",
                str(ROOT),
                on_event=lambda _e: None,
            )
        self.assertFalse(res["ok"])
        self.assertIn("after 2 tool step(s)", str(res["error"]))

    def test_council_persists_error_turn_not_silent_done_for_empty_text(self):
        # End-to-end: a provider that comes back "ok" with a blank body must
        # produce error turns and an errored council — never status "done"
        # with text "" and error None.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            councils_file = tmp_path / "councils.json"
            alphas_file = tmp_path / "alphas.json"
            blank = {"ok": True, "text": "", "model": "antigravity-pro", "transport": "agy_cli", "error": None}
            with mock.patch.object(_providers, "run_provider_prompt", return_value=dict(blank)):
                res = _council.start_council(
                    {
                        "topic": "Empty provider regression",
                        "participants": ["wolfe", "neon"],
                        "max_rounds": 1,
                        "cwd": str(ROOT),
                    },
                    _server._invoke_alpha_turn,
                    path=councils_file,
                    alphas_path=alphas_file,
                    background=False,
                )
            self.assertEqual(res["status"], "error")
            # turns = the initial user topic turn + one alpha turn per participant.
            alpha_turns = [t for t in (res.get("turns") or []) if t.get("speaker_type") == "alpha"]
            self.assertEqual(len(alpha_turns), 2)
            for turn in alpha_turns:
                self.assertEqual(turn["status"], "error")
                self.assertEqual(turn["text"], "")
                self.assertIn("empty response", str(turn["error"]))
            self.assertFalse(res.get("summary"))
            # The same turns landed in the persisted council file.
            persisted = json.loads(councils_file.read_text(encoding="utf-8"))
            self.assertEqual(len(persisted), 1)
            self.assertEqual(persisted[0]["status"], "error")
            self.assertEqual(len(persisted[0].get("turns") or []), 3)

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
