#!/usr/bin/env python3
"""Hermetic unit, JS-runtime, and Playwright DOM tests for CLI Live Focus &
Readable Tool Summaries (Antigravity Desktop parity for `agy` CLI & Claude Code).

Covers:
1. `TestToolSummaryParity` — `server._tool_summary`, `antigravity_store._tool_summary`,
   and `providers._summarize_tool_use`: `toolSummary` / `description` priority over raw
   `CommandLine`/`command`, humanized file/search/subagent summaries, skill preservation,
   and transcript normalization.
2. `TestLiveFocusJSUnits` — UTF-8/LF hygiene, `node --check`, and Node-executed tests
   for `ingestProgressToolItem`, `ingestProgressThinkingItem`, `applyWorkingPreviewFocus`,
   `stripWorkingPreviewPrefix`, `extractThinkingHeadline`, `update_steps` focus wiring,
   and `state.liveFocusSince` elapsed timer reset on focus change.
3. `TestLiveFocusPlaywrightUI` — live hermetic server + Playwright DOM verification of
   `#liveFocusBarBtn` across `toolSummary`, Claude `Bash` `description`, `update_steps`,
   thinking headlines, and live `POST /api/preview` (`--kind working`) SSE updates.
"""
from __future__ import annotations

import contextlib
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
import unittest
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _write_jsonl(path: pathlib.Path, events: list[dict]) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events)
    path.write_text(body, encoding="utf-8", newline="\n")
    return path


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


def _extract_js_function(js: str, fn_name: str) -> str:
    """Extract a top-level (2-space indented) JS function definition."""
    m = re.search(rf"^  function\s+{re.escape(fn_name)}\s*\([^)]*\)\s*\{{.*?\n  \}}", js, re.M | re.S)
    if not m:
        raise AssertionError(f"Could not find JS function {fn_name!r}")
    return m.group(0)


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 1. Tool summary parity unit tests
# ---------------------------------------------------------------------------


class TestToolSummaryParity(unittest.TestCase):
    def _assert_all_three(self, name: str, tool_input, expected: str) -> None:
        self.assertEqual(_agy_store._tool_summary(name, tool_input), expected)
        self.assertEqual(_server._tool_summary(name, tool_input), expected)
        self.assertEqual(_providers._summarize_tool_use(name, tool_input), expected)

    def test_agy_run_command_prefers_tool_summary_over_command_line(self) -> None:
        inp = {
            "CommandLine": "Get-ChildItem -Recurse C:/code/wolfepack/packages/wolfeden | Select-Object Name",
            "toolSummary": "List WolfeDen package files",
            "WaitMsBeforeAsync": 5000,
        }
        self._assert_all_three("run_command", inp, "List WolfeDen package files")
        self._assert_all_three("default_api:run_command", inp, "List WolfeDen package files")

    def test_claude_bash_prefers_description_over_command(self) -> None:
        inp = {
            "command": "python -m unittest discover -s tests -p 'test_*.py'",
            "description": "Run WolfeDen unit test suite",
        }
        self._assert_all_three("Bash", inp, "Run WolfeDen unit test suite")

    def test_shell_tools_fallback_to_running_command_when_summary_missing_or_blank(self) -> None:
        self._assert_all_three(
            "run_command",
            {"CommandLine": "git   status\n  -sb", "toolSummary": "   "},
            "Running git status -sb",
        )
        self._assert_all_three(
            "Bash",
            {"command": "pytest -q"},
            "Running pytest -q",
        )
        self._assert_all_three(
            "command_execution",
            {"command": "pytest -q", "path": ""},
            "Running pytest -q",
        )

    def test_common_file_tools_format_cleanly(self) -> None:
        self._assert_all_three("read_file", {"Path": r"C:\code\wolfepack\packages\wolfeden\server.py"}, "Reading server.py")
        self._assert_all_three("Read", {"file_path": "/repo/packages/wolfeden/server.py"}, "Reading server.py")
        self._assert_all_three("view_file", {"AbsolutePath": "/repo/README.md"}, "Reading README.md")
        self._assert_all_three("edit_file", {"Path": "/repo/packages/wolfeden/index.html"}, "Editing index.html")
        self._assert_all_three("Edit", {"file_path": r"C:\repo\packages\wolfeden\index.html"}, "Editing index.html")
        self._assert_all_three("replace_file_content", {"TargetFile": "/repo/providers.py"}, "Editing providers.py")
        self._assert_all_three("write_file", {"Path": "/repo/tests/foo.py"}, "Writing foo.py")
        self._assert_all_three("Write", {"file_path": "/repo/tests/foo.py"}, "Writing foo.py")
        self._assert_all_three("write_to_file", {"TargetFile": "/repo/docs/bar.md"}, "Writing bar.md")

    def test_search_find_list_fetch_and_subagent_tools_format_cleanly(self) -> None:
        self._assert_all_three("Grep", {"pattern": "liveFocusBarBtn"}, "Searching liveFocusBarBtn")
        self._assert_all_three("grep_search", {"Query": "ingestProgressToolItem"}, "Searching ingestProgressToolItem")
        self._assert_all_three("search_web", {"query": "playwright sync api"}, "Searching playwright sync api")
        self._assert_all_three("Glob", {"pattern": "tests/test_*.py"}, "Searching tests/test_*.py")
        self._assert_all_three("list_dir", {"DirectoryPath": "/repo/packages/wolfeden"}, "Listing wolfeden")
        self._assert_all_three("WebFetch", {"url": "https://example.com/docs"}, "Fetching https://example.com/docs")
        self._assert_all_three("invoke_subagent", {"Role": "Codebase Researcher", "Prompt": "Audit"}, "Delegating to Codebase Researcher")
        self._assert_all_three("Agent", {"description": "Audit live focus bar", "prompt": "Check DOM"}, "Audit live focus bar")

    def test_skill_invocation_takes_precedence_over_file_read_summary(self) -> None:
        self._assert_all_three("read_file", {"Path": "/repo/skills/recall/SKILL.md"}, "Skill recall")
        self._assert_all_three("Read", {"file_path": r"C:\code\wolfepack\skills\thread-preview\SKILL.md"}, "Skill thread-preview")

    def test_long_summary_clips_cleanly_and_handles_non_dict_input(self) -> None:
        long_summary = "Inspecting " + ("very long detail " * 10)
        res = _server._tool_summary("run_command", {"toolSummary": long_summary, "CommandLine": "echo hi"})
        self.assertLessEqual(len(res), 90)
        self.assertTrue(res.endswith("..."))
        self._assert_all_three("custom_tool", None, "custom_tool")
        self._assert_all_three("", {}, "Tool")

    def test_transcript_normalizers_emit_humanized_summaries(self) -> None:
        harness_ev = {
            "type": "assistant",
            "timestamp": "2026-12-18T12:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "Bash",
                        "input": {"command": "git diff --stat", "description": "Inspect diff summary"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tu2",
                        "name": "Read",
                        "input": {"file_path": "/repo/packages/wolfeden/server.py"},
                    },
                ]
            },
        }
        items = _server._normalize_harness_event(harness_ev)
        self.assertEqual([i["summary"] for i in items], ["Inspect diff summary", "Reading server.py"])

        claude_items = _server._normalize_claude_line(harness_ev)
        self.assertEqual([i["summary"] for i in claude_items], ["Inspect diff summary", "Reading server.py"])

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            conv_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
            tpath = pathlib.Path(td) / "transcript.jsonl"
            _write_jsonl(tpath, [
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "created_at": "2026-12-18T12:00:00Z",
                    "content": "Check files",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-18T12:00:05Z",
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {"CommandLine": "ls -la", "toolSummary": "List workspace files"},
                        },
                        {
                            "name": "edit_file",
                            "args": {"Path": r"C:\code\wolfepack\packages\wolfeden\index.html"},
                        },
                    ],
                },
            ])
            _summary, agy_items = _agy_store._parse_transcript_full(tpath, conv_id)
            tool_summaries = [i["summary"] for i in agy_items if i.get("kind") == "tool_use"]
            self.assertEqual(tool_summaries, ["List workspace files", "Editing index.html"])


# ---------------------------------------------------------------------------
# 2. Static hygiene & Node-executed JS unit tests for index.html focus logic
# ---------------------------------------------------------------------------


class TestLiveFocusJSUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_bytes = INDEX_HTML.read_bytes()
        cls.html = cls.raw_bytes.decode("utf-8")
        cls.js = _extract_inline_js(cls.html)

    def test_index_html_hygiene_and_node_syntax_check(self) -> None:
        self.assertFalse(self.raw_bytes.startswith(b"\xef\xbb\xbf"), "index.html must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw_bytes, "index.html must use LF line endings")
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            js_file = pathlib.Path(td) / "inline.js"
            js_file.write_text(self.js, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, "index.html inline JS failed node --check:\n" + proc.stderr)

    def _run_node_harness(self, script_body: str) -> dict:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        needed_fns = [
            "toText",
            "parseItemTs",
            "normalizeStepStatus",
            "stripWorkingPreviewPrefix",
            "extractThinkingHeadline",
            "setLiveFocus",
            "applyWorkingPreviewFocus",
            "ingestProgressThinkingItem",
            "syncTaskMapToSteps",
            "ingestProgressToolItem",
        ]
        extracted = "\n\n".join(_extract_js_function(self.js, fn) for fn in needed_fns)
        harness = (
            "const state = {\n"
            "  liveSteps: [],\n"
            "  liveStepsAnchorEl: null,\n"
            "  liveFocus: '',\n"
            "  liveFocusExplicit: false,\n"
            "  liveFocusSource: '',\n"
            "  liveFocusSince: null,\n"
            "  liveFocusTs: 0,\n"
            "  liveTaskMap: new Map(),\n"
            "  liveTaskSeq: 0,\n"
            "};\n\n"
            + extracted
            + "\n\n"
            + script_body
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            script_path = pathlib.Path(td) / "harness.js"
            script_path.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(script_path)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            return json.loads(proc.stdout.strip())

    def test_update_steps_wiring_and_elapsed_reset_and_clear(self) -> None:
        res = self._run_node_harness(
            """
            const out = {};
            // 1. Tool call sets initial focus & timestamp
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'read_file',
              summary: 'Reading server.py',
              timestamp: '2026-12-18T10:00:00Z',
            });
            out.t1 = { focus: state.liveFocus, explicit: state.liveFocusExplicit, since: state.liveFocusSince };

            // 2. Different tool resets liveFocusSince to its own timestamp
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'edit_file',
              summary: 'Editing index.html',
              timestamp: '2026-12-18T10:00:15Z',
            });
            out.t2 = { focus: state.liveFocus, explicit: state.liveFocusExplicit, since: state.liveFocusSince };

            // 3. Repeating the exact same tool summary does NOT reset liveFocusSince
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'edit_file',
              summary: 'Editing index.html',
              timestamp: '2026-12-18T10:00:22Z',
            });
            out.t3 = { focus: state.liveFocus, since: state.liveFocusSince };

            // 4. update_steps sets active in_progress step title & liveFocusExplicit = true
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'default_api:update_steps',
              input: {
                steps: [
                  { title: 'Inspect anchors', status: 'done' },
                  { title: 'Wire update_steps into liveFocus', status: 'in_progress' },
                  { title: 'Run Playwright tests', status: 'pending' },
                ],
              },
              timestamp: '2026-12-18T10:00:30Z',
            });
            out.t4 = { focus: state.liveFocus, explicit: state.liveFocusExplicit, since: state.liveFocusSince };

            // 5. Tool call while update_steps has in_progress step does NOT override liveFocus
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'read_file',
              summary: 'Reading providers.py',
              timestamp: '2026-12-18T10:00:40Z',
            });
            out.t5 = { focus: state.liveFocus, explicit: state.liveFocusExplicit, since: state.liveFocusSince };

            // 6. update_steps with NO in_progress step clears liveFocusExplicit so fallback takes over,
            //    and keeps liveFocusTs at the clearing timestamp so stale previews cannot resurrect
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'update_steps',
              input: {
                steps: [
                  { title: 'Inspect anchors', status: 'done' },
                  { title: 'Wire update_steps into liveFocus', status: 'done' },
                ],
              },
              timestamp: '2026-12-18T10:00:50Z',
            });
            applyWorkingPreviewFocus({
              status: 'running',
              status_preview_kind: 'working',
              status_preview: 'Working: Stale preview from turn start',
              status_preview_updated_at: '2026-12-18T10:00:01Z',
              status_preview_is_fallback: false,
            }, false);
            out.t6 = { focus: state.liveFocus, explicit: state.liveFocusExplicit };

            // 7. Subsequent tool summary takes over cleanly with new liveFocusSince
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'run_command',
              summary: 'Run full unittest suite',
              timestamp: '2026-12-18T10:01:00Z',
            });
            out.t7 = { focus: state.liveFocus, explicit: state.liveFocusExplicit, since: state.liveFocusSince };

            console.log(JSON.stringify(out));
            """
        )
        t0 = int(datetime.datetime(2026, 12, 18, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        self.assertEqual(res["t1"], {"focus": "Reading server.py", "explicit": False, "since": t0})
        self.assertEqual(res["t2"], {"focus": "Editing index.html", "explicit": False, "since": t0 + 15000})
        self.assertEqual(res["t3"], {"focus": "Editing index.html", "since": t0 + 15000})
        self.assertEqual(
            res["t4"],
            {"focus": "Wire update_steps into liveFocus", "explicit": True, "since": t0 + 30000},
        )
        self.assertEqual(
            res["t5"],
            {"focus": "Wire update_steps into liveFocus", "explicit": True, "since": t0 + 30000},
        )
        self.assertEqual(res["t6"], {"focus": "", "explicit": False})
        self.assertEqual(
            res["t7"],
            {"focus": "Run full unittest suite", "explicit": False, "since": t0 + 60000},
        )

    def test_working_preview_and_thinking_headline_helpers(self) -> None:
        res = self._run_node_harness(
            """
            const out = {};
            out.stripped = [
              stripWorkingPreviewPrefix('Working: running 130 WolfeDen tests'),
              stripWorkingPreviewPrefix('working:   Auditing CCR routing  '),
              stripWorkingPreviewPrefix('Working — verifying rebase'),
              stripWorkingPreviewPrefix('Already clean label'),
            ];
            out.headlines = [
              extractThinkingHeadline('**Inspecting CCR routing**\\nLet me read server.py next.'),
              extractThinkingHeadline('### Checking Playwright harness\\nMore details here.'),
              extractThinkingHeadline('First sentence is crisp and clear. Second sentence is extra long detail that should not clutter the live focus bar.'),
            ];

            // Thinking sets focus when not explicit
            ingestProgressThinkingItem({
              kind: 'thinking',
              text: '**Auditing live focus timer**\\nChecking liveFocusSince resets.',
              timestamp: '2026-12-18T11:00:00Z',
            });
            out.afterThinking = { focus: state.liveFocus, source: state.liveFocusSource };

            // Newer working preview updates focus and strips "Working: "
            applyWorkingPreviewFocus({
              status: 'running',
              status_preview_kind: 'working',
              status_preview: 'Working: Running Playwright DOM checks',
              status_preview_updated_at: '2026-12-18T11:00:10Z',
              status_preview_is_fallback: false,
            }, false);
            // Older thinking block arriving after a fresher working preview must NOT overwrite it
            ingestProgressThinkingItem({
              kind: 'thinking',
              text: '**Older thought from before preview**',
              timestamp: '2026-12-18T11:00:05Z',
            });
            out.afterWorkingPreview = { focus: state.liveFocus, source: state.liveFocusSource };

            // Newer tool takes over from working preview
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'read_file',
              summary: 'Reading index.html',
              timestamp: '2026-12-18T11:00:20Z',
            });
            // Poll with the OLDER working preview must NOT clobber the newer tool focus
            applyWorkingPreviewFocus({
              status: 'running',
              status_preview_kind: 'working',
              status_preview: 'Working: Running Playwright DOM checks',
              status_preview_updated_at: '2026-12-18T11:00:10Z',
              status_preview_is_fallback: false,
            }, false);
            out.afterPollOlderPreview = { focus: state.liveFocus, source: state.liveFocusSource };

            // Fallback snippet preview is ignored
            state.liveFocus = '';
            state.liveFocusSource = '';
            applyWorkingPreviewFocus({
              status: 'running',
              status_preview_kind: 'snippet',
              status_preview: 'Some assistant snippet',
              status_preview_updated_at: '2026-12-18T11:00:30Z',
              status_preview_is_fallback: true,
            }, true);
            out.afterFallbackSnippet = state.liveFocus;

            // Explicit update_focus blocks both thinking and working preview
            ingestProgressToolItem({
              kind: 'tool_use',
              name: 'update_focus',
              input: { focus: 'Explicit desktop focus' },
              timestamp: '2026-12-18T11:00:40Z',
            });
            ingestProgressThinkingItem({
              kind: 'thinking',
              text: '**Should be ignored**',
              timestamp: '2026-12-18T11:00:45Z',
            });
            applyWorkingPreviewFocus({
              status: 'running',
              status_preview_kind: 'working',
              status_preview: 'Working: Should also be ignored',
              status_preview_updated_at: '2026-12-18T11:00:50Z',
              status_preview_is_fallback: false,
            }, true);
            out.afterExplicitProtected = state.liveFocus;

            console.log(JSON.stringify(out));
            """
        )
        self.assertEqual(
            res["stripped"],
            [
                "running 130 WolfeDen tests",
                "Auditing CCR routing",
                "verifying rebase",
                "Already clean label",
            ],
        )
        self.assertEqual(res["headlines"][0], "Inspecting CCR routing")
        self.assertEqual(res["headlines"][1], "Checking Playwright harness")
        self.assertEqual(res["headlines"][2], "First sentence is crisp and clear.")
        self.assertEqual(res["afterThinking"], {"focus": "Auditing live focus timer", "source": "thinking"})
        self.assertEqual(res["afterWorkingPreview"], {"focus": "Running Playwright DOM checks", "source": "preview"})
        self.assertEqual(res["afterPollOlderPreview"], {"focus": "Reading index.html", "source": "tool"})
        self.assertEqual(res["afterFallbackSnippet"], "")
        self.assertEqual(res["afterExplicitProtected"], "Explicit desktop focus")


# ---------------------------------------------------------------------------
# 3. Hermetic Playwright DOM verification of #liveFocusBarBtn
# ---------------------------------------------------------------------------


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestLiveFocusPlaywrightUI(unittest.TestCase):
    _pw = None
    _browser = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._browser is not None:
            cls._browser.close()
        if cls._pw is not None:
            cls._pw.stop()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.repo_dir = self.root / "repo_focus"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(self.alphas_path, {"alphas": []})
        _write_json(self.profiles_path, {"profiles": []})

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(
            mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "wolfeden-tasks.json")
        )
        if hasattr(_server, "_scheduler") and hasattr(_server._scheduler, "default_schedules_path"):
            sched_path = self.root / "wolfeden-schedules.json"
            self._stack.enter_context(
                mock.patch.object(_server._scheduler, "default_schedules_path", lambda: sched_path)
            )
        if hasattr(_server, "_fetch_claude_code_quota"):
            self._stack.enter_context(
                mock.patch.object(
                    _server, "_fetch_claude_code_quota", lambda *a, **kw: {"available": False, "source": "test_stub"}
                )
            )
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        if hasattr(_council, "COUNCILS_PATH"):
            self._stack.enter_context(
                mock.patch.object(_council, "COUNCILS_PATH", self.root / "wolfeden-councils.json")
            )
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        self._stack.enter_context(mock.patch.object(_agy_store, "list_antigravity_sessions", lambda *a, **kw: []))
        if hasattr(_server, "_fetch_repo_prs_sync"):
            self._stack.enter_context(mock.patch.object(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {}))
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                },
            )
        )

        self._clear_caches()
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

        self._context = self._browser.new_context(
            viewport={"width": 1440, "height": 900},
            service_workers="block",
        )
        self.page = self._context.new_page()
        self._console_msgs: list[dict] = []
        self._page_errors: list[str] = []
        self.page.on("console", lambda msg: self._console_msgs.append({"type": msg.type, "text": msg.text}))
        self.page.on("pageerror", lambda err: self._page_errors.append(str(err)))

    def _clear_caches(self) -> None:
        _server._harness_usage_cache.clear()
        _server._scan_cache.clear()
        _server._CRON_SCHEDULER = None
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()

    def tearDown(self) -> None:
        try:
            bad_console = [
                e["text"]
                for e in self._console_msgs
                if e["type"] == "error"
                and not any(tok in e["text"].lower() for tok in ("favicon", "sw.js", "service_worker"))
            ]
            self.assertEqual(self._page_errors, [], f"uncaught page errors: {self._page_errors}")
            self.assertEqual(bad_console, [], f"console errors: {bad_console}")
        finally:
            try:
                self._context.close()
            finally:
                try:
                    self._httpd.shutdown()
                    self._httpd.server_close()
                finally:
                    self._clear_caches()
                    self._stack.close()
                    self._tmp.cleanup()

    def _seed_run(self, run_id: str, *, label: str, status: str = "running", events: list[dict] | None = None) -> str:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        meta = {
            "run_id": run_id,
            "label": label,
            "role": "beta",
            "model": "antigravity-neon",
            "resolved_model": "Antigravity/neon-high",
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "status": status,
            "session_id": f"33333333-3333-4333-8333-{abs(hash(run_id)) % 10**12:012d}",
            "started_at": _iso_utc(now_utc - datetime.timedelta(seconds=30)),
            "updated_at": _iso_utc(now_utc),
        }
        if status == "running":
            meta["pid"] = os.getpid()
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        _write_jsonl(self.runs_dir / f"{run_id}.events.jsonl", events or [])
        return f"harness:{run_id}"

    def _goto_and_select(self, session_id: str) -> None:
        self.page.goto(self.base_url + "/", wait_until="domcontentloaded")
        item = self.page.locator(f'#sessionList .session-item[data-id="{session_id}"]').first
        item.wait_for(state="visible", timeout=15000)
        item.click()
        self.page.wait_for_selector("#threadHeader", state="visible", timeout=10000)
        self.page.wait_for_function(
            "(sid) => document.querySelector('#sessionList .session-item.active')?.dataset?.id === sid",
            arg=session_id,
            timeout=10000,
        )

    def _post_preview(self, thread_id: str, text: str, kind: str = "working") -> None:
        body = json.dumps({"thread_id": thread_id, "text": text, "kind": kind}).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/api/preview",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)

    def test_focus_bar_shows_tool_summary_over_raw_command_and_humanized_file_tools(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        sid = self._seed_run(
            "focus-tool-summary",
            label="CLI Tool Summary Run",
            status="running",
            events=[
                {
                    "type": "harness_user",
                    "sender": "user",
                    "text": "Inspect WolfeDen package files",
                    "timestamp": _iso_utc(now - datetime.timedelta(seconds=20)),
                },
                {
                    "type": "assistant",
                    "timestamp": _iso_utc(now - datetime.timedelta(seconds=15)),
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-read",
                                "name": "read_file",
                                "input": {"Path": r"C:\code\wolfepack\packages\wolfeden\server.py"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu-cmd",
                                "name": "run_command",
                                "input": {
                                    "CommandLine": "Get-ChildItem C:/code/wolfepack/packages/wolfeden",
                                    "toolSummary": "List WolfeDen package files",
                                },
                            },
                        ]
                    },
                },
            ],
        )
        self._goto_and_select(sid)

        bar = self.page.locator("#liveFocusBarBtn")
        bar.wait_for(state="visible", timeout=10000)
        label_text = bar.locator("span").first.inner_text()
        self.assertEqual(label_text, "List WolfeDen package files")
        self.assertNotIn("Get-ChildItem", label_text)

        # Collapsed work-group also carries the humanized file tool title
        group_html = self.page.locator("details.work-group").first.inner_html()
        self.assertIn("Reading server.py", group_html)
        self.assertNotIn("read_file server.py", group_html)

    def test_focus_bar_wires_update_steps_and_falls_back_when_cleared(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        run_id = "focus-update-steps"
        events = [
            {
                "type": "harness_user",
                "sender": "user",
                "text": "Run steps",
                "timestamp": _iso_utc(now - datetime.timedelta(seconds=25)),
            },
            {
                "type": "assistant",
                "timestamp": _iso_utc(now - datetime.timedelta(seconds=20)),
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu-steps-1",
                            "name": "update_steps",
                            "input": {
                                "steps": [
                                    {"title": "Audit server tool summaries", "status": "done"},
                                    {"title": "Wire live focus dock", "status": "in_progress"},
                                    {"title": "Verify with Playwright", "status": "pending"},
                                ]
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "tu-read-1",
                            "name": "Read",
                            "input": {"file_path": "/repo/packages/wolfeden/index.html"},
                        },
                    ]
                },
            },
        ]
        sid = self._seed_run(run_id, label="Update Steps Focus", status="running", events=events)
        self._goto_and_select(sid)

        bar = self.page.locator("#liveFocusBarBtn")
        bar.wait_for(state="visible", timeout=10000)
        # Active update_steps step takes precedence over the subsequent Read tool
        self.assertEqual(bar.locator("span").first.inner_text(), "Wire live focus dock")

        # Now append an update_steps with NO in_progress step + a Bash call with description
        events.append({
            "type": "assistant",
            "timestamp": _iso_utc(now - datetime.timedelta(seconds=2)),
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu-steps-2",
                        "name": "update_steps",
                        "input": {
                            "steps": [
                                {"title": "Audit server tool summaries", "status": "done"},
                                {"title": "Wire live focus dock", "status": "done"},
                                {"title": "Verify with Playwright", "status": "done"},
                            ]
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "tu-bash-1",
                        "name": "Bash",
                        "input": {
                            "command": "python -m unittest discover -s tests",
                            "description": "Run Playwright verification suite",
                        },
                    },
                ]
            },
        })
        _write_jsonl(self.runs_dir / f"{run_id}.events.jsonl", events)

        self.page.wait_for_function(
            "() => document.querySelector('#liveFocusBarBtn span')?.textContent === 'Run Playwright verification suite'",
            timeout=10000,
        )
        self.assertEqual(bar.locator("span").first.inner_text(), "Run Playwright verification suite")

    def test_focus_bar_thinking_headline_and_live_working_preview_sse(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        sid = self._seed_run(
            "focus-preview-bridge",
            label="Working Preview Bridge",
            status="running",
            events=[
                {
                    "type": "harness_user",
                    "sender": "user",
                    "text": "Investigate CCR routing",
                    "timestamp": _iso_utc(now - datetime.timedelta(seconds=15)),
                },
                {
                    "type": "assistant",
                    "timestamp": _iso_utc(now - datetime.timedelta(seconds=10)),
                    "message": {
                        "content": [
                            {
                                "type": "thinking",
                                "thinking": "**Inspecting CCR routing and server bottlenecks**\nLet me inspect server.py first.",
                            }
                        ]
                    },
                },
            ],
        )
        self._goto_and_select(sid)

        bar = self.page.locator("#liveFocusBarBtn")
        bar.wait_for(state="visible", timeout=10000)
        self.assertEqual(
            bar.locator("span").first.inner_text(),
            "Inspecting CCR routing and server bottlenecks",
        )

        # Push a live working preview via /api/preview (same endpoint as set-preview.py --kind working)
        self._post_preview(sid, "Working: Running full regression suite across 485 tests", kind="working")

        self.page.wait_for_function(
            "() => document.querySelector('#liveFocusBarBtn span')?.textContent === 'Running full regression suite across 485 tests'",
            timeout=10000,
        )
        self.assertEqual(
            bar.locator("span").first.inner_text(),
            "Running full regression suite across 485 tests",
        )

    def test_focus_bar_hidden_when_session_is_done(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        sid = self._seed_run(
            "focus-done-hidden",
            label="Completed Run",
            status="done",
            events=[
                {
                    "type": "assistant",
                    "timestamp": _iso_utc(now - datetime.timedelta(seconds=5)),
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-done",
                                "name": "run_command",
                                "input": {"CommandLine": "echo ok", "toolSummary": "Final check"},
                            },
                            {"type": "text", "text": "All finished."},
                        ]
                    },
                }
            ],
        )
        self._goto_and_select(sid)
        self.page.wait_for_selector(".msg-assistant", state="visible", timeout=10000)
        self.assertEqual(self.page.locator("#liveFocusBarBtn").count(), 0)


if __name__ == "__main__":
    unittest.main()
