"""Unit tests for native agy thinking-step handling in _spawn_agy_run_thread.

agy streams ``step_type == "thinking"`` steps as ``text_delta`` chunks and/or
cumulative ``thinking`` snapshots. WolfeDen must surface them as deduplicated
assistant "thinking" content blocks in events.jsonl (which the existing SSE +
Thinking collapsible UI already renders) without leaking any thinking text
into the agent_response text block.
"""

import io
import json
import pathlib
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

import server as _server  # noqa: E402

CONV_ID = "11111111-2222-3333-4444-555555555555"


# ---------------------------------------------------------------------------
# agy stream-json event builders
# ---------------------------------------------------------------------------

def _init_ev():
    return {"event": "init", "conversation_id": CONV_ID, "init": {"model": "gemini-test-model"}}


def _su(step_update):
    return {"event": "step_update", "conversation_id": CONV_ID, "step_update": step_update}


def _think(state, step_index=0, **fields):
    """A thinking step_update; step_index=None omits the index (unindexed step)."""
    su = {"step_type": "thinking", "state": state}
    if step_index is not None:
        su["step_index"] = step_index
    su.update(fields)
    return _su(su)


def _tool(state, step_index=1, tool_name="read_file", **tool_info):
    su = {"step_index": step_index, "step_type": "tool", "state": state, "tool_name": tool_name}
    if tool_info:
        su["tool_info"] = tool_info
    return _su(su)


def _agent(state="DONE", step_index=3, text_delta=None, **fields):
    su = {"step_index": step_index, "step_type": "agent_response", "state": state}
    if text_delta is not None:
        su["text_delta"] = text_delta
    su.update(fields)
    return _su(su)


def _heartbeat(usage):
    """Usage-only step_update: no step_type, no delta, no step_index."""
    return _su({"state": "ACTIVE", "usage": usage})


def _result(response="", status="SUCCESS", **fields):
    res = {"status": status, "response": response, "num_turns": 1, "duration_seconds": 0.5}
    res.update(fields)
    return {"event": "result", "conversation_id": CONV_ID, "result": res}


# ---------------------------------------------------------------------------
# spawn harness: canned stream in, parsed events.jsonl out
# ---------------------------------------------------------------------------

class _FakeProc:
    def __init__(self, pid, stdout_text):
        self.pid = pid
        self.stdout = io.StringIO(stdout_text)
        self.stderr = io.StringIO("")

    def wait(self):
        return 0


def _spawn_with_stream(run_id, stream_events):
    """Run one full _spawn_agy_run_thread against a canned stream; return events."""
    stdout_text = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in stream_events)
    spawns = []

    def _fake_popen(cmd_args, **kwargs):
        proc = _FakeProc(4000 + len(spawns), stdout_text)
        spawns.append(proc)
        return proc

    with tempfile.TemporaryDirectory() as tmp:
        runs_dir = pathlib.Path(tmp) / "runs"
        with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
             mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=_fake_popen), \
             mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
             mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
             mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
            _server._spawn_agy_run_thread(
                run_id=run_id,
                model="antigravity-pro",
                cwd=tmp,
                prompt_text="do the thing",
            )
            # Wait for the pump thread to reach a terminal status AND drop its
            # _ACTIVE_PROVIDER_RUNS entry before the patches come off: a thread
            # that outlives the with block would run against the real globals.
            cid = "harness:%s" % run_id
            meta_path = runs_dir / ("%s.meta.json" % run_id)
            deadline = time.time() + 10.0
            while time.time() < deadline:
                try:
                    status = json.loads(meta_path.read_text(encoding="utf-8")).get("status")
                    if status in ("done", "failed") and cid not in _server._ACTIVE_PROVIDER_RUNS:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.02)
            else:
                raise AssertionError("run %s never reached a terminal status" % run_id)
        events_path = runs_dir / ("%s.events.jsonl" % run_id)
        events = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return events


def _content_blocks(events, btype):
    blocks = []
    for e in events:
        msg = e.get("message")
        if not isinstance(msg, dict):
            continue
        for block in msg.get("content") or []:
            if isinstance(block, dict) and block.get("type") == btype:
                blocks.append(block)
    return blocks


def _events_with_block_type(events, btype):
    out = []
    for e in events:
        msg = e.get("message")
        if isinstance(msg, dict) and any(
            isinstance(b, dict) and b.get("type") == btype for b in msg.get("content") or []
        ):
            out.append(e)
    return out


def _thinking_texts(events):
    return [b.get("thinking") for b in _content_blocks(events, "thinking")]


def _assistant_texts(events):
    return [b.get("text") for b in _content_blocks(events, "text")]


def _normalized_kinds(events):
    """Uniform item kinds per events.jsonl line, skipping the harness_user echo."""
    kinds = []
    for e in events:
        for item in _server._normalize_harness_event(e):
            if item.get("kind") != "user":
                kinds.append(item.get("kind"))
    return kinds


# ---------------------------------------------------------------------------
# Direct unit tests for the merge helper
# ---------------------------------------------------------------------------

class TestMergeAgyThinkingUpdate(unittest.TestCase):
    def test_thinking_snapshot_replaces_empty_buffer(self):
        self.assertEqual(_server._merge_agy_thinking_update("", {"thinking": "abc"}), "abc")
        self.assertEqual(_server._merge_agy_thinking_update(None, {"thinking": "abc"}), "abc")

    def test_thinking_snapshot_wins_over_text(self):
        self.assertEqual(_server._merge_agy_thinking_update("", {"thinking": "T", "text": "X"}), "T")

    def test_empty_thinking_snapshot_falls_back_to_text(self):
        self.assertEqual(_server._merge_agy_thinking_update("", {"thinking": "", "text": "X"}), "X")

    def test_text_snapshot_replaces_empty_buffer(self):
        self.assertEqual(_server._merge_agy_thinking_update("", {"text": "xyz"}), "xyz")

    def test_cumulative_snapshot_extending_buffer_wins(self):
        self.assertEqual(
            _server._merge_agy_thinking_update("line1\n", {"thinking": "line1\nline2\n"}),
            "line1\nline2\n",
        )

    def test_longer_diverging_snapshot_wins(self):
        self.assertEqual(_server._merge_agy_thinking_update("abc", {"thinking": "xyzw"}), "xyzw")

    def test_stale_shorter_snapshot_keeps_buffer(self):
        self.assertEqual(
            _server._merge_agy_thinking_update("abcdefghij", {"thinking": "abc"}),
            "abcdefghij",
        )

    def test_thinking_delta_appends(self):
        self.assertEqual(_server._merge_agy_thinking_update("ab", {"thinking_delta": "cd"}), "abcd")

    def test_text_delta_fallback_appends(self):
        self.assertEqual(_server._merge_agy_thinking_update("ab", {"text_delta": "cd"}), "abcd")

    def test_thinking_delta_wins_over_text_delta(self):
        self.assertEqual(
            _server._merge_agy_thinking_update("ab", {"thinking_delta": "cd", "text_delta": "ef"}),
            "abcd",
        )

    def test_snapshot_wins_over_deltas(self):
        self.assertEqual(
            _server._merge_agy_thinking_update("ab", {"thinking": "ab cd", "thinking_delta": "ef"}),
            "ab cd",
        )

    def test_multiline_text_preserved_without_collapse(self):
        merged = _server._merge_agy_thinking_update("a\n\n  b  \n", {"thinking_delta": "c\n  d\n"})
        self.assertEqual(merged, "a\n\n  b  \nc\n  d\n")

    def test_payloadless_update_returns_current(self):
        self.assertEqual(_server._merge_agy_thinking_update("cur", {}), "cur")
        self.assertEqual(_server._merge_agy_thinking_update("", {"state": "ACTIVE"}), "")


# ---------------------------------------------------------------------------
# End-to-end stream tests through _spawn_agy_run_thread
# ---------------------------------------------------------------------------

class TestAgyThinkingStream(unittest.TestCase):
    def test_interleaved_full_turn(self):
        events = _spawn_with_stream("think-interleaved", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="Considering the repo layout.\n"),
            _think("ACTIVE", 0, text_delta="Then checking the tests.\n"),
            _think("DONE", 0),
            _tool("ACTIVE", 1, parameters={"Path": "README.md"}),
            _tool("DONE", 1, output="hello from readme"),
            _think("ACTIVE", 2, thinking="First thought line."),
            _think("ACTIVE", 2, thinking="First thought line.\nSecond thought line."),
            _think("DONE", 2, thinking="First thought line.\nSecond thought line."),
            _think("DONE", 2, thinking="First thought line.\nSecond thought line."),
            _agent("ACTIVE", 3, text_delta="Here is the answer.\n"),
            _agent("ACTIVE", 3, text_delta="It is ready.\n"),
            _agent("DONE", 3, usage={"input_tokens": 100, "output_tokens": 20}),
            _result("Here is the answer.\nIt is ready.", usage={"input_tokens": 100, "output_tokens": 20}),
        ])

        # Exactly two thinking blocks, full multiline text, zero duplication.
        self.assertEqual(_thinking_texts(events), [
            "Considering the repo layout.\nThen checking the tests.",
            "First thought line.\nSecond thought line.",
        ])
        # Zero thinking leak into the agent_response text block.
        self.assertEqual(_assistant_texts(events), ["Here is the answer.\nIt is ready."])
        # Thinking events carry zero usage so last_usage is never double-counted.
        think_events = _events_with_block_type(events, "thinking")
        self.assertEqual(len(think_events), 2)
        for e in think_events:
            self.assertEqual(e["message"]["usage"], {"input_tokens": 0, "output_tokens": 0})
            self.assertEqual(e["session_id"], CONV_ID)
        # The agent_response event carries the step's own (non-zero) usage.
        text_events = _events_with_block_type(events, "text")
        self.assertEqual(len(text_events), 1)
        self.assertEqual(text_events[0]["message"]["usage"]["input_tokens"], 100)
        self.assertEqual(text_events[0]["message"]["usage"]["output_tokens"], 20)
        # Tool blocks intact and paired, in order.
        tool_uses = _content_blocks(events, "tool_use")
        tool_results = _content_blocks(events, "tool_result")
        self.assertEqual(len(tool_uses), 1)
        self.assertEqual(tool_uses[0]["name"], "read_file")
        self.assertEqual(tool_uses[0]["input"], {"Path": "README.md"})
        self.assertEqual(len(tool_results), 1)
        self.assertEqual(tool_results[0]["tool_use_id"], tool_uses[0]["id"])
        self.assertEqual(tool_results[0]["content"], "hello from readme")
        self.assertFalse(tool_results[0]["is_error"])
        # Exactly one result event, success.
        result_events = [e for e in events if e.get("type") == "result"]
        self.assertEqual(len(result_events), 1)
        self.assertEqual(result_events[0]["subtype"], "success")
        # WolfeDen-normalized order: thinking, tool_use, tool_result, thinking,
        # assistant, system_result.
        self.assertEqual(
            _normalized_kinds(events),
            ["thinking", "tool_use", "tool_result", "thinking", "assistant", "system_result"],
        )

    def test_deltas_then_full_snapshot_on_done_emits_once(self):
        events = _spawn_with_stream("think-delta-then-snapshot", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="Step A. "),
            _think("ACTIVE", 0, text_delta="Step B."),
            _think("DONE", 0, thinking="Step A. Step B."),
            _result(),
        ])
        self.assertEqual(_thinking_texts(events), ["Step A. Step B."])

    def test_duplicate_done_snapshots_emit_once(self):
        events = _spawn_with_stream("think-duplicate-done", [
            _init_ev(),
            _think("ACTIVE", 0, thinking="Planning the move."),
            _think("DONE", 0),
            _think("DONE", 0, thinking="Planning the move."),
            _think("DONE", 0, thinking="Planning the move."),
            _result(),
        ])
        self.assertEqual(_thinking_texts(events), ["Planning the move."])

    def test_unclosed_active_flushed_on_step_transition_and_late_done_deduped(self):
        events = _spawn_with_stream("think-unclosed-transition", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="Thinking hard."),
            _tool("ACTIVE", 1, parameters={"Path": "notes.txt"}),
            _tool("DONE", 1, output="note contents"),
            _think("DONE", 0, thinking="Thinking hard."),
            _result(),
        ])
        # The tool step flushed the unclosed thinking step before tool_use...
        self.assertEqual(
            _normalized_kinds(events),
            ["thinking", "tool_use", "tool_result", "system_result"],
        )
        # ...and the late DONE for step 0 did not emit a second block.
        self.assertEqual(_thinking_texts(events), ["Thinking hard."])
        tool_uses = _content_blocks(events, "tool_use")
        self.assertEqual(len(tool_uses), 1)
        self.assertEqual(tool_uses[0]["input"], {"Path": "notes.txt"})
        tool_results = _content_blocks(events, "tool_result")
        self.assertEqual(len(tool_results), 1)
        self.assertEqual(tool_results[0]["content"], "note contents")

    def test_unclosed_active_flushed_on_result(self):
        events = _spawn_with_stream("think-unclosed-result", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="Still thinking when the result lands."),
            _result(),
        ])
        self.assertEqual(_thinking_texts(events), ["Still thinking when the result lands."])
        self.assertEqual(_normalized_kinds(events), ["thinking", "system_result"])

    def test_unclosed_active_flushed_on_eof_without_result(self):
        events = _spawn_with_stream("think-eof-no-result", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="Cut off mid-thought."),
        ])
        self.assertEqual(_thinking_texts(events), ["Cut off mid-thought."])
        self.assertEqual([e for e in events if e.get("type") == "result"], [])
        self.assertEqual(_normalized_kinds(events), ["thinking"])

    def test_completed_state_flushes(self):
        events = _spawn_with_stream("think-completed", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="Wrap-up reasoning."),
            _think("COMPLETED", 0),
            _result(),
        ])
        self.assertEqual(_thinking_texts(events), ["Wrap-up reasoning."])

    def test_unindexed_thinking_steps(self):
        events = _spawn_with_stream("think-unindexed", [
            _init_ev(),
            _think("ACTIVE", None, text_delta="First unindexed thought."),
            _think("DONE", None),
            _think("DONE", None, thinking="First unindexed thought."),
            _tool("ACTIVE", 5),
            _tool("DONE", 5, output="ok"),
            _think("ACTIVE", None, text_delta="Second unindexed thought."),
            _think("DONE", None),
            _result(),
        ])
        self.assertEqual(_thinking_texts(events), ["First unindexed thought.", "Second unindexed thought."])
        self.assertEqual(
            _normalized_kinds(events),
            ["thinking", "tool_use", "tool_result", "thinking", "system_result"],
        )

    def test_usage_only_heartbeat_does_not_split_thinking(self):
        events = _spawn_with_stream("think-heartbeat", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="Delib"),
            _heartbeat({"input_tokens": 5, "output_tokens": 2}),
            _think("ACTIVE", 0, text_delta="erating."),
            _think("DONE", 0),
            _agent("ACTIVE", 3, text_delta="Done thinking."),
            _agent("DONE", 3),
            _result(),
        ])
        # One unsplit block even though a usage-only heartbeat arrived mid-step.
        self.assertEqual(_thinking_texts(events), ["Deliberating."])
        # The heartbeat still updated last_usage for the agent_response event.
        text_events = _events_with_block_type(events, "text")
        self.assertEqual(len(text_events), 1)
        self.assertEqual(text_events[0]["message"]["usage"]["input_tokens"], 5)
        self.assertEqual(text_events[0]["message"]["usage"]["output_tokens"], 2)

    def test_empty_or_whitespace_thinking_emits_no_block(self):
        events = _spawn_with_stream("think-empty", [
            _init_ev(),
            _think("ACTIVE", 0, text_delta="   \n "),
            _think("DONE", 0),
            _think("DONE", 1),
            _agent("ACTIVE", 3, text_delta="Only the answer."),
            _agent("DONE", 3),
            _result(),
        ])
        self.assertEqual(_thinking_texts(events), [])
        self.assertEqual(_assistant_texts(events), ["Only the answer."])
        self.assertEqual(_normalized_kinds(events), ["assistant", "system_result"])


if __name__ == "__main__":
    unittest.main()
