"""Unit tests for cross-provider skill-invocation visibility in WolfeDen.

Covers:
  * Claude `Skill` tool detection (`_normalize_claude_line`, `_normalize_harness_event`).
  * Antigravity / Codex `read_file`-style SKILL.md loaders (Windows and POSIX paths).
  * Edit/Write/Bash and root-level `SKILL.md` false-positive guards.
  * `partial` status + `hit_max_turns` enrichment from summed `result` events.
  * Stopped CCR/OpenRouter runs that never wrote a `result` event (estimated usage).
  * The `index.html` UI contract for the partial status and skill chips.
"""

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

WIN_SKILL_PATH = r"C:\Users\Dion\.gemini\config\plugins\wolfepack\skills\delegate-worker\SKILL.md"
POSIX_SKILL_PATH = "/home/dev/.agents/skills/thread-preview/SKILL.md"
BUILTIN_SKILL_PATH = r"C:\Users\Dion\.gemini\antigravity-cli\builtin\skills\antigravity_guide\SKILL.md"
REPO_SKILL_PATH = r"C:\code\wolfepack\skills\delegate-worker\SKILL.md"


def _clear_caches():
    _server._harness_usage_cache.clear()
    _server._harness_actual_model_cache.clear()
    _server._harness_snippet_cache.clear()
    _server._BRANCH_CACHE.clear()
    with _agy_store._CACHE_LOCK:
        _agy_store._SUMMARY_CACHE.clear()
        _agy_store._ITEMS_CACHE.clear()


def _write_transcript(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(r) for r in records) + "\n"
    path.write_text(body, encoding="utf-8", newline="\n")
    return path


def _read_file_record(path, tool="read_file", created_at="2026-12-18T05:00:00Z"):
    return {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": created_at,
        "model": "gemini-4-neon-high",
        "tool_calls": [{"name": tool, "args": {"Path": path}}],
    }


def _tool_use_items(items):
    return [it for it in items if it.get("kind") == "tool_use"]


def _claude_tool_use(name, tool_input, tool_id="tu-1"):
    return {
        "type": "assistant",
        "timestamp": "2026-12-18T05:00:00Z",
        "message": {
            "model": "claude-sonnet-5-5",
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}],
        },
    }


def _harness_tool_use(name, tool_input, tool_id="tu-1"):
    return {
        "type": "assistant",
        "timestamp": "2026-12-18T05:00:00Z",
        "message": {
            "model": "claude-sonnet-5-5",
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}],
        },
    }


class _BaseCase(unittest.TestCase):
    def setUp(self):
        _clear_caches()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)

    def tearDown(self):
        _clear_caches()
        self._tmp.cleanup()

    def write_run(self, run_id, meta, events):
        """Write <run_id>.meta.json and <run_id>.events.jsonl into a temp runs dir."""
        runs_dir = self.tmp_path / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        (runs_dir / ("%s.meta.json" % run_id)).write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        body = "".join(json.dumps(e) + "\n" for e in events)
        (runs_dir / ("%s.events.jsonl" % run_id)).write_text(body, encoding="utf-8", newline="\n")
        return runs_dir

    def enrich(self, runs_dir, meta, run_id, pid_alive=False):
        """Call _enrich_harness_entry against an isolated runs dir with a stubbed warm pool."""
        with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
             mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
             mock.patch.object(_server._WARM_POOL, "info", return_value=None), \
             mock.patch.object(_server, "_pid_alive", return_value=pid_alive):
            return _server._enrich_harness_entry(meta, run_id)


class SkillToolDetectionTests(_BaseCase):
    """Case 1: the Claude Code / howl `Skill` tool."""

    def test_detect_skill_invocation_reads_skill_key(self):
        self.assertEqual(_agy_store.detect_skill_invocation("Skill", {"skill": "delegate-worker"}), "delegate-worker")

    def test_detect_skill_invocation_strips_leading_slash_from_name_key(self):
        self.assertEqual(_agy_store.detect_skill_invocation("Skill", {"name": "/thread-preview"}), "thread-preview")

    def test_detect_skill_invocation_is_case_insensitive_and_blank_safe(self):
        self.assertEqual(_agy_store.detect_skill_invocation("skill", {"skill": "recall"}), "recall")
        self.assertEqual(_agy_store.detect_skill_invocation("SKILL", {"skill": "recall"}), "recall")
        self.assertIsNone(_agy_store.detect_skill_invocation("Skill", {"skill": "   "}))
        self.assertIsNone(_agy_store.detect_skill_invocation("Skill", {}))

    def test_normalize_claude_line_sets_skill_name_and_summary(self):
        items = _server._normalize_claude_line(_claude_tool_use("Skill", {"skill": "delegate-worker"}))
        tool_use = _tool_use_items(items)
        self.assertEqual(len(tool_use), 1)
        self.assertEqual(tool_use[0]["skill_name"], "delegate-worker")
        self.assertEqual(tool_use[0]["summary"], "Skill delegate-worker")

    def test_normalize_claude_line_strips_slash_and_lowercases_tool_name(self):
        items = _server._normalize_claude_line(_claude_tool_use("skill", {"name": "/thread-preview"}))
        tool_use = _tool_use_items(items)
        self.assertEqual(len(tool_use), 1)
        self.assertEqual(tool_use[0]["skill_name"], "thread-preview")
        self.assertEqual(tool_use[0]["summary"], "Skill thread-preview")

    def test_normalize_harness_event_sets_skill_name_and_summary(self):
        items = _server._normalize_harness_event(_harness_tool_use("Skill", {"skill": "delegate-worker"}))
        tool_use = _tool_use_items(items)
        self.assertEqual(len(tool_use), 1)
        self.assertEqual(tool_use[0]["skill_name"], "delegate-worker")
        self.assertEqual(tool_use[0]["summary"], "Skill delegate-worker")

        items_slash = _server._normalize_harness_event(_harness_tool_use("Skill", {"name": "/thread-preview"}))
        tool_use_slash = _tool_use_items(items_slash)
        self.assertEqual(tool_use_slash[0]["skill_name"], "thread-preview")
        self.assertEqual(tool_use_slash[0]["summary"], "Skill thread-preview")


class FileLoaderSkillDetectionTests(_BaseCase):
    """Case 2: Antigravity / Codex read-file skill loaders, Windows and POSIX paths."""

    def test_antigravity_transcript_detects_windows_posix_and_builtin_skill_reads(self):
        conv_id = "11111111-2222-3333-4444-555555555555"
        path = _write_transcript(
            self.tmp_path / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                 "created_at": "2026-12-18T04:59:00Z", "content": "Load the skills"},
                _read_file_record(WIN_SKILL_PATH, tool="read_file", created_at="2026-12-18T05:00:00Z"),
                _read_file_record(POSIX_SKILL_PATH, tool="view_file", created_at="2026-12-18T05:01:00Z"),
                _read_file_record(BUILTIN_SKILL_PATH, tool="read_file", created_at="2026-12-18T05:02:00Z"),
            ],
        )

        _summary, items = _agy_store._parse_transcript_full(path, conv_id)
        tool_use = _tool_use_items(items)
        self.assertEqual(len(tool_use), 3)

        self.assertEqual(tool_use[0]["skill_name"], "delegate-worker")
        self.assertEqual(tool_use[0]["summary"], "Skill delegate-worker")

        self.assertEqual(tool_use[1]["skill_name"], "thread-preview")
        self.assertEqual(tool_use[1]["summary"], "Skill thread-preview")

        self.assertEqual(tool_use[2]["skill_name"], "antigravity_guide")
        self.assertEqual(tool_use[2]["summary"], "Skill antigravity_guide")

    def test_normalize_harness_event_read_matches_lowercase_skill_md(self):
        obj = _harness_tool_use("Read", {"file_path": "skills/create-skill/skill.md"})
        items = _server._normalize_harness_event(obj)
        tool_use = _tool_use_items(items)
        self.assertEqual(len(tool_use), 1)
        self.assertEqual(tool_use[0]["skill_name"], "create-skill")
        self.assertEqual(tool_use[0]["summary"], "Skill create-skill")

    def test_providers_summarize_tool_use_reports_skill(self):
        self.assertEqual(
            _providers._summarize_tool_use("read_file", {"Path": "/repo/skills/recall/SKILL.md"}),
            "Skill recall",
        )

    def test_dot_skills_directory_is_recognised(self):
        self.assertEqual(
            _agy_store.detect_skill_invocation("read_file", {"path": "/home/dev/.agents/.skills/thread-preview/SKILL.md"}),
            "thread-preview",
        )


class SkillFalsePositiveGuardTests(_BaseCase):
    """Case 3: writes, shells and root-level SKILL.md files are never skill loads."""

    MUTATING_TOOLS = ("Edit", "Write", "edit_file", "write_file", "write_to_file", "Bash")

    def test_mutating_tools_touching_a_skill_path_are_not_skill_invocations(self):
        for tool in self.MUTATING_TOOLS:
            for key in ("file_path", "path", "Path"):
                with self.subTest(tool=tool, key=key):
                    self.assertIsNone(_agy_store.detect_skill_invocation(tool, {key: REPO_SKILL_PATH}))

    def test_normalize_harness_event_never_sets_skill_name_for_mutating_tools(self):
        for tool in self.MUTATING_TOOLS:
            with self.subTest(tool=tool):
                items = _server._normalize_harness_event(_harness_tool_use(tool, {"file_path": REPO_SKILL_PATH}))
                tool_use = _tool_use_items(items)
                self.assertEqual(len(tool_use), 1)
                self.assertNotIn("skill_name", tool_use[0])

    def test_normalize_claude_line_never_sets_skill_name_for_mutating_tools(self):
        for tool in self.MUTATING_TOOLS:
            with self.subTest(tool=tool):
                items = _server._normalize_claude_line(_claude_tool_use(tool, {"file_path": REPO_SKILL_PATH}))
                tool_use = _tool_use_items(items)
                self.assertEqual(len(tool_use), 1)
                self.assertNotIn("skill_name", tool_use[0])

    def test_root_and_non_skills_paths_are_not_skill_invocations(self):
        for tool in ("read_file", "Read"):
            for path_value in ("/SKILL.md", r"C:\SKILL.md", "SKILL.md", "/repo/SKILL.md", r"C:\repo\docs\SKILL.md"):
                with self.subTest(tool=tool, path=path_value):
                    self.assertIsNone(_agy_store.detect_skill_invocation(tool, {"file_path": path_value}))

    def test_skill_folder_without_skill_md_is_not_a_skill_invocation(self):
        self.assertIsNone(
            _agy_store.detect_skill_invocation("read_file", {"file_path": r"C:\code\wolfepack\skills\delegate-worker\README.md"})
        )

    def test_skills_folder_named_skill_md_is_rejected(self):
        # `.../skills/skills/SKILL.md` has no real skill folder name between them.
        self.assertIsNone(_agy_store.detect_skill_invocation("read_file", {"file_path": "/repo/skills/skills/SKILL.md"}))
        self.assertIsNone(_agy_store.detect_skill_invocation("read_file", {"file_path": "/repo/skills/../SKILL.md"}))

    def test_read_tool_without_any_path_key_is_not_a_skill_invocation(self):
        self.assertIsNone(_agy_store.detect_skill_invocation("Read", {"file_path": 123}))
        self.assertIsNone(_agy_store.detect_skill_invocation("Read", {}))


class PartialStatusEnrichmentTests(_BaseCase):
    """Case 4: a run stopped by max turns keeps `partial` and sums both result events."""

    def test_partial_run_sums_result_events_and_flags_hit_max_turns(self):
        run_id = "031018-partial-run"
        usage_wrap = {
            "num_turns": 12,
            "hit_max_turns": True,
            "is_error": True,
            "usage": {
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 0,
            },
        }
        meta = {
            "run_id": run_id,
            "label": "Hearthworks partial run",
            "role": "pup",
            "model": "claude-sonnet",
            "resolved_model": "claude-sonnet-5-5",
            "cwd": str(self.tmp_path),
            "status": "partial",
            "hit_max_turns": True,
            "session_id": "11111111-2222-3333-4444-555555555555",
            "started_at": "2026-12-18T05:00:00Z",
            "updated_at": "2026-12-18T05:05:00Z",
            "usage": usage_wrap,
        }
        events = [
            {"type": "harness_user", "sender": "user", "text": "Build the skills visibility tests"},
            {
                "type": "assistant",
                "timestamp": "2026-12-18T05:01:00Z",
                "message": {
                    "id": "msg-main",
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "Working on it"}],
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
            {
                "type": "result",
                "subtype": "error_max_turns",
                "is_error": True,
                "num_turns": 12,
                "usage": {
                    "input_tokens": 1000,
                    "cache_creation_input_tokens": 200,
                    "cache_read_input_tokens": 500,
                    "output_tokens": 300,
                },
            },
            {"type": "harness_user", "sender": "orchestrator", "text": "Wrap up now"},
            {
                "type": "assistant",
                "timestamp": "2026-12-18T05:04:00Z",
                "message": {
                    "id": "msg-wrap",
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "Wrapping up"}],
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 1,
                "usage": {
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 50,
                },
            },
        ]

        runs_dir = self.write_run(run_id, meta, events)
        out = self.enrich(runs_dir, meta, run_id)

        self.assertEqual(out["status"], "partial")
        self.assertIs(out["hit_max_turns"], True)
        # 1000 + 100 input, 200 cache write, 500 cache read, 300 + 50 output = 2150
        self.assertEqual(out["stats"]["total_tokens"], 2150)
        self.assertEqual(out["stats"]["input_tokens"], 1100)
        self.assertEqual(out["stats"]["cache_write_tokens"], 200)
        self.assertEqual(out["stats"]["cache_read_tokens"], 500)
        self.assertEqual(out["stats"]["output_tokens"], 350)
        self.assertIs(out["stats"]["cost_is_sampled"], False)
        self.assertGreater(out["stats"]["est_cost_usd"], 0)


class StoppedCcrRunUsageTests(_BaseCase):
    """Case 5: a stopped CCR/OpenRouter run with no `result` event still reports spend."""

    def test_stopped_run_without_result_event_estimates_usage_and_marks_it_sampled(self):
        run_id = "031020-5e23e5"
        meta = {
            "run_id": run_id,
            "label": "GLM skills sweep",
            "role": "pup",
            "model": "glm-pro",
            "resolved_model": "OpenRouter/z-ai/glm-5.4",
            "cwd": str(self.tmp_path),
            "status": "running",
            "pid": 99999999,
            "session_id": None,
            "started_at": "2026-12-18T05:00:00Z",
            "updated_at": "2026-12-18T05:03:00Z",
            "usage": None,
        }
        prompt = "Audit the WolfeDen skill visibility wiring and report findings." * 8
        events = [
            {"type": "harness_user", "sender": "user", "text": prompt},
            {"type": "system", "subtype": "thinking_tokens", "estimated_tokens_delta": 420},
            {
                "type": "assistant",
                "timestamp": "2026-12-18T05:01:00Z",
                "message": {
                    "id": "ccr-msg-1",
                    "model": "z-ai/glm-5.4",
                    "content": [
                        {"type": "text", "text": "Reading the transcript helpers to confirm the summary path."},
                        {"type": "tool_use", "id": "ccr-tu-1", "name": "read_file",
                         "input": {"path": "/repo/packages/wolfeden/antigravity_store.py"}},
                    ],
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-18T05:01:30Z",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "ccr-tu-1", "is_error": False,
                         "content": "def detect_skill_invocation(name, tool_input): ..." * 20},
                    ],
                },
            },
            {"type": "system", "subtype": "thinking_tokens", "estimated_tokens_delta": 180},
            {
                "type": "assistant",
                "timestamp": "2026-12-18T05:02:00Z",
                "message": {
                    "id": "ccr-msg-2",
                    "model": "z-ai/glm-5.4",
                    "content": [
                        {"type": "text", "text": "Second pass across the providers module."},
                        {"type": "tool_use", "id": "ccr-tu-2", "name": "read_file",
                         "input": {"path": "/repo/packages/wolfeden/providers.py"}},
                    ],
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        ]

        runs_dir = self.write_run(run_id, meta, events)
        out = self.enrich(runs_dir, meta, run_id, pid_alive=False)

        self.assertEqual(out["status"], "stopped")
        self.assertGreater(out["stats"]["total_tokens"], 0)
        self.assertGreater(out["stats"]["est_cost_usd"], 0)
        self.assertIs(out["stats"]["cost_is_sampled"], True)
        # The estimated output must include the thinking deltas recorded on the stream.
        self.assertGreaterEqual(out["stats"]["output_tokens"], 600)

    def test_stopped_run_without_any_signal_reports_zero_without_crashing(self):
        run_id = "031021-quiet-run"
        meta = {
            "run_id": run_id,
            "label": "Quiet run",
            "model": "glm-pro",
            "resolved_model": "OpenRouter/z-ai/glm-5.4",
            "cwd": str(self.tmp_path),
            "status": "running",
            "pid": 99999999,
            "usage": None,
        }
        runs_dir = self.write_run(run_id, meta, [])
        out = self.enrich(runs_dir, meta, run_id, pid_alive=False)

        self.assertEqual(out["status"], "stopped")
        self.assertEqual(out["stats"]["total_tokens"], 0)
        self.assertEqual(out["stats"]["est_cost_usd"], 0)


class SkillVisibilityUiContractTests(unittest.TestCase):
    """Case 6: index.html carries the partial status and skill chip hooks."""

    @classmethod
    def setUpClass(cls):
        cls.html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")

    def test_partial_status_styles_and_label_exist(self):
        self.assertIn(".status-dot.partial", self.html)
        self.assertIn(".status-pill.partial", self.html)
        self.assertIn("Partial · Max turns", self.html)

    def test_skill_step_and_chip_markup_exists(self):
        self.assertIn(".work-step-kind.skill", self.html)
        self.assertIn(".work-skill-chip", self.html)
        self.assertIn("item.skill_name", self.html)

    def test_skill_chip_reads_the_normalized_skill_name(self):
        idx = self.html.index("const skillName = (typeof item.skill_name")
        window = self.html[idx: idx + 400]
        self.assertIn("skillName", window)


if __name__ == "__main__":
    unittest.main()
