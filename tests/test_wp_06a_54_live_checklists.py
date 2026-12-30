#!/usr/bin/env python3
"""Hermetic tests for wp-06a.54: Live Task Checklists Across Providers &
Human-Readable Tool Activity.

Covers:
1. `TestShellSummaryHumanizer` — `antigravity_store.format_tool_summary` (plus
   parity with `server._tool_summary` and `providers._summarize_tool_use`):
   PowerShell UTF-8 wrapper stripping, `bd`, `git`, `source-index.py`,
   `set-preview.py`, `sync-memory.py`, `sync-skills.py`,
   `check-monolith-freeze.py`, `bead-attach.py`, test runners, Bridge/API
   endpoints, script basenames, and progress-meta tool labels.
2. `TestAgyRunnerSummaryPreservation` — `_spawn_agy_run_thread` preserves
   `step_update` summary/title/description fields outside
   `tool_info.parameters` into `params["toolSummary"]` without overwriting an
   existing explicit `toolSummary`.
3. `TestLiveChecklistsJSUnits` — Node unit & DOM-stub tests exercising the real
   `packages/wolfeden/js/live-checklists.js` module together with the extracted
   functions from `packages/wolfeden/index.html`:
   - `update_steps`, `update_focus`, `TodoWrite`, `TaskCreate`, `TaskUpdate`,
     and Codex `update_plan` populate `state.liveSteps` / `.live-steps-card`.
   - None of those progress-meta tools render as `<details class="work-step">`,
     none create an empty ghost `details.work-group`, none inflate
     `group.toolCount`, and their `tool_result`s never create orphan rows.
   - `.live-steps-card` renders header, counter (`Tasks · 2 of 3`,
     `All 3 tasks done`, `Task done`), progress bar, and inline anchoring.
   - Real tool calls render inside a muted collapsed `Details · N steps`
     disclosure (`is-muted-disclosure`).
4. `TestLiveChecklistsAssetsAndRules` — asset hygiene (LF, no BOM,
   `node --check`, dark/light CSS selectors), index.html `<link>`/`<script>`
   wiring, bootstrap contract checklist line across all roles, and section 15
   in `templates/antigravity-plugin-AGENTS.md`.
"""
from __future__ import annotations

import io
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
JS_FILE = WOLFEDEN_DIR / "js" / "live-checklists.js"
CSS_FILE = WOLFEDEN_DIR / "css" / "live-checklists.css"
TEMPLATE_AGENTS = ROOT / "templates" / "antigravity-plugin-AGENTS.md"

for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import bootstrap_contract as _bc  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


def _extract_js_function(js: str, fn_name: str) -> str:
    m = re.search(rf"^  function\s+{re.escape(fn_name)}\s*\([^)]*\)\s*\{{.*?\n  \}}", js, re.M | re.S)
    if not m:
        raise AssertionError(f"Could not find JS function {fn_name!r}")
    return m.group(0)


# ---------------------------------------------------------------------------
# 1. Human-readable shell summaries
# ---------------------------------------------------------------------------


class TestShellSummaryHumanizer(unittest.TestCase):
    def _assert_all_three(self, name: str, tool_input: dict, expected: str) -> None:
        self.assertEqual(_agy_store.format_tool_summary(name, tool_input), expected)
        self.assertEqual(_server._tool_summary(name, tool_input), expected)
        self.assertEqual(_providers._summarize_tool_use(name, tool_input), expected)

    def test_strips_powershell_utf8_wrapper_prefix(self) -> None:
        cmd = (
            "try { $OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "[Console]::OutputEncoding = $OutputEncoding } catch {}; "
            "$env:PYTHONUTF8 = '1'; "
            "bd update wp-06a.54 --status in_progress"
        )
        self._assert_all_three("run_command", {"CommandLine": cmd}, "Updating Bead wp-06a.54")

        cmd2 = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "chcp 65001 > $null; "
            "git status -sb"
        )
        self._assert_all_three("powershell", {"command": cmd2}, "Checking git status")

    def test_beads_cli_summaries(self) -> None:
        cases = [
            ("bd ready --json", "Checking Beads queue"),
            ("bd show wp-06a.54", "Inspecting Bead wp-06a.54"),
            ("bd update wp-06a.54 --status in_progress", "Updating Bead wp-06a.54"),
            ("bd create --title 'Fix thing'", "Creating Bead"),
            ("bd close wp-06a.54", "Closing Bead wp-06a.54"),
            ("bd list --status open", "Listing Beads"),
            ("bd dep add wp-a wp-b --type blocks", "Updating Bead dependencies"),
        ]
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                self._assert_all_three("run_command", {"CommandLine": cmd}, expected)

    def test_git_cli_summaries(self) -> None:
        cases = [
            ("git status -sb", "Checking git status"),
            ("git -C C:/repo diff --stat", "Inspecting git diff"),
            ("git log -n 5 --oneline", "Checking git history"),
            ("git fetch origin", "Fetching git origin"),
            ("git worktree list", "Managing git worktrees"),
            ("git checkout -b feat/test", "Switching git branch"),
            ("git commit -m 'msg'", "Committing git changes"),
            ("git push origin HEAD", "Pushing git branch"),
            ("git merge origin/main", "Merging git branch"),
        ]
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                self._assert_all_three("Bash", {"command": cmd}, expected)

    def test_python_script_summaries(self) -> None:
        cases = [
            ("python scripts/source-index.py packages/wolfeden/index.html --filter foo", "Indexing index.html"),
            ("python C:/code/wolfepack/scripts/set-preview.py --kind working 'hi'", "Updating thread status"),
            ("python scripts/sync-memory.py", "Syncing standing rules"),
            ("python scripts/sync-skills.py --check", "Syncing WolfePack skills"),
            ("python scripts/check-monolith-freeze.py --strict", "Checking monolith freeze"),
            ("python scripts/bead-attach.py wp-06a.54 report.md", "Attaching file to Bead"),
            ("python3 tools/custom_report.py --json", "Running custom_report.py"),
        ]
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                self._assert_all_three("run_command", {"CommandLine": cmd}, expected)

    def test_test_runners_and_quality_checks(self) -> None:
        cases = [
            ("python -m pytest tests/test_sync_skills.py -q", "Running tests (test_sync_skills.py)"),
            ("python -m pytest -q", "Running tests"),
            ("python -m unittest tests/test_foo.py", "Running tests (test_foo.py)"),
            ("python -m unittest discover -s tests", "Running tests"),
            ("deno task check", "Running Deno checks"),
            ("go test ./...", "Running Go tests"),
            ("ruff check .", "Running linter"),
            ("mypy packages/", "Running type checks"),
            ("node --check packages/wolfeden/js/live-checklists.js", "Checking JS syntax (live-checklists.js)"),
        ]
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                self._assert_all_three("Bash", {"command": cmd}, expected)

    def test_bridge_and_wolfeden_api_summaries(self) -> None:
        cases = [
            ("curl -X POST http://127.0.0.1:4100/api/projects/p1/bridge/dispatch -d '{}'", "Sending Bridge update"),
            ("curl http://127.0.0.1:4100/api/projects/p1/bridge/inbox?status=unread", "Checking Bridge inbox"),
            ("curl -X POST http://127.0.0.1:4100/api/projects/p1/bridge/brg_1/reply", "Replying on Bridge"),
            ("Invoke-RestMethod -Method Post http://127.0.0.1:4100/api/runs/launch", "Launching child agent"),
            ("curl http://127.0.0.1:4100/api/sessions", "Checking WolfeDen sessions"),
            ("curl -X PATCH http://127.0.0.1:4100/api/beads/wp-06a.54", "Updating Beads"),
            ("curl http://127.0.0.1:4100/api/beads", "Checking Beads"),
        ]
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                self._assert_all_three("run_command", {"CommandLine": cmd}, expected)

    def test_explicit_tool_summary_still_wins_over_humanizer(self) -> None:
        self._assert_all_three(
            "run_command",
            {"CommandLine": "git status -sb", "toolSummary": "Verify clean repo"},
            "Verify clean repo",
        )

    def test_progress_meta_tool_labels(self) -> None:
        self._assert_all_three("update_steps", {"steps": []}, "Updating checklist")
        self._assert_all_three("update_plan", {"plan": []}, "Updating checklist")
        self._assert_all_three("TodoWrite", {"todos": []}, "Updating checklist")
        self._assert_all_three("TaskCreate", {"subject": "X"}, "Creating task")
        self._assert_all_three("TaskUpdate", {"taskId": "1"}, "Updating task")


# ---------------------------------------------------------------------------
# 2. _spawn_agy_run_thread summary preservation
# ---------------------------------------------------------------------------


class _FakeProc:
    def __init__(self, pid: int, stdout_text: str) -> None:
        self.pid = pid
        self.stdout = io.StringIO(stdout_text)
        self.stderr = io.StringIO("")

    def wait(self, timeout=None) -> int:
        return 0


class TestAgyRunnerSummaryPreservation(unittest.TestCase):
    def test_preserves_outer_step_update_summary_without_overwriting_param(self) -> None:
        conv_id = "11111111-2222-3333-4444-555555555555"
        stream_events = [
            {"event": "init", "conversation_id": conv_id, "init": {"model": "gemini-4-helium"}},
            {
                "event": "step_update",
                "conversation_id": conv_id,
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 1,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "run_command",
                    "summary": "Check test status",
                    "tool_info": {"parameters": {"CommandLine": "git status"}},
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_id,
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 2,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "run_command",
                    "summary": "Outer fallback ignored",
                    "tool_info": {
                        "parameters": {
                            "CommandLine": "git diff",
                            "toolSummary": "Explicit param wins",
                        }
                    },
                },
            },
            {
                "event": "step_update",
                "conversation_id": conv_id,
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 3,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "run_command",
                    "tool_info": {
                        "description": "Info description fallback",
                        "parameters": {"CommandLine": "pytest -q"},
                    },
                },
            },
            {
                "event": "result",
                "conversation_id": conv_id,
                "result": {"status": "SUCCESS", "response": "ok", "num_turns": 1, "duration_seconds": 0.2},
            },
        ]
        stdout_text = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in stream_events)

        def _fake_popen(cmd_args, **kwargs):
            return _FakeProc(42424, stdout_text)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            runs_dir = pathlib.Path(td) / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            run_id = "test-agy-summary"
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
                    cwd=td,
                    prompt_text="test prompt",
                )
                evt_path = runs_dir / f"{run_id}.events.jsonl"
                meta_path = runs_dir / f"{run_id}.meta.json"
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if meta_path.is_file():
                        try:
                            meta = json.loads(meta_path.read_text(encoding="utf-8"))
                            if meta.get("status") in ("done", "failed"):
                                break
                        except ValueError:
                            pass
                    time.sleep(0.05)

            tool_uses = []
            for raw in evt_path.read_text(encoding="utf-8").splitlines():
                ev = json.loads(raw)
                if ev.get("type") == "assistant":
                    for blk in (ev.get("message") or {}).get("content") or []:
                        if blk.get("type") == "tool_use":
                            tool_uses.append(blk)

            self.assertEqual(len(tool_uses), 3)
            self.assertEqual(tool_uses[0]["input"]["toolSummary"], "Check test status")
            self.assertEqual(tool_uses[1]["input"]["toolSummary"], "Explicit param wins")
            self.assertEqual(tool_uses[2]["input"]["toolSummary"], "Info description fallback")


# ---------------------------------------------------------------------------
# 3. Node JS unit + DOM-stub tests for live-checklists.js & index.html wiring
# ---------------------------------------------------------------------------


class TestLiveChecklistsJSUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.js = _extract_inline_js(cls.html)

    def _run_node(self, script_body: str) -> dict:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            script_path = pathlib.Path(td) / "test.js"
            script_path.write_text(script_body, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(script_path)], capture_output=True, text=True, timeout=30)
            self.assertEqual(
                proc.returncode,
                0,
                f"Node script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            return json.loads(proc.stdout.strip())

    def test_module_helpers_and_codex_update_plan(self) -> None:
        js_path = JS_FILE.as_posix()
        res = self._run_node(
            f"""
            const lc = require({json.dumps(js_path)});
            const out = {{}};
            out.metaTools = [
              lc.isProgressMetaTool('update_steps'),
              lc.isProgressMetaTool('default_api:update_steps'),
              lc.isProgressMetaTool('update_focus'),
              lc.isProgressMetaTool('TodoWrite'),
              lc.isProgressMetaTool('TaskCreate'),
              lc.isProgressMetaTool('TaskUpdate'),
              lc.isProgressMetaTool('update_plan'),
              lc.isProgressMetaTool('run_command'),
              lc.isProgressMetaTool('Read'),
            ];
            out.parsedPlan = lc.parseUpdatePlanSteps({{
              plan: [
                {{ step: 'Read target files', status: 'completed' }},
                {{ step: 'Apply minimal edit', status: 'in_progress' }},
                {{ title: 'Run test suite', status: 'pending' }},
              ]
            }});
            out.parsedPlanStr = lc.parseUpdatePlanSteps({{
              plan: JSON.stringify([{{ step: 'Ship it', status: 'done' }}])
            }});
            out.cardHtml2of3 = lc.buildStepsCardHtml([
              {{ title: 'Step A', status: 'done' }},
              {{ title: 'Step B', status: 'done' }},
              {{ title: 'Step C', status: 'in_progress' }},
            ], false);
            out.cardHtmlAll3 = lc.buildStepsCardHtml([
              {{ title: 'Step A', status: 'done' }},
              {{ title: 'Step B', status: 'done' }},
              {{ title: 'Step C', status: 'done' }},
            ], false);
            out.cardHtml1Done = lc.buildStepsCardHtml([
              {{ title: 'Only step', status: 'in_progress' }},
            ], true);
            out.wgDone = lc.formatWorkGroupDetailsLabel({{ toolCount: 3, skillCount: 1, thoughtCount: 2, pendingTools: 0, errorCount: 0 }}, '4s');
            out.wgOne = lc.formatWorkGroupDetailsLabel({{ toolCount: 1, skillCount: 0, thoughtCount: 0, pendingTools: 0, errorCount: 0 }}, '');
            out.wgRun = lc.formatWorkGroupDetailsLabel({{ toolCount: 2, skillCount: 0, thoughtCount: 0, pendingTools: 1, errorCount: 0 }}, '2s');
            console.log(JSON.stringify(out));
            """
        )
        self.assertEqual(res["metaTools"], [True, True, True, True, True, True, True, False, False])
        self.assertEqual(
            res["parsedPlan"],
            [
                {"title": "Read target files", "activeForm": "", "status": "done"},
                {"title": "Apply minimal edit", "activeForm": "", "status": "in_progress"},
                {"title": "Run test suite", "activeForm": "", "status": "pending"},
            ],
        )
        self.assertEqual(res["parsedPlanStr"], [{"title": "Ship it", "activeForm": "", "status": "done"}])
        self.assertIn("Tasks · 2 of 3", res["cardHtml2of3"])
        self.assertIn('aria-valuenow="67"', res["cardHtml2of3"])
        self.assertIn("All 3 tasks done", res["cardHtmlAll3"])
        self.assertIn("is-complete", res["cardHtmlAll3"])
        self.assertIn("Task done", res["cardHtml1Done"])
        self.assertEqual(res["wgDone"], {"label": "Details · 6 steps", "meta": "· 4s", "isMuted": True})
        self.assertEqual(res["wgOne"], {"label": "Details · 1 step", "meta": "", "isMuted": True})
        self.assertEqual(res["wgRun"]["isMuted"], False)

    def test_index_html_suppresses_meta_tools_and_wires_update_plan(self) -> None:
        needed_fns = [
            "esc",
            "toText",
            "parseItemTs",
            "formatWorkDuration",
            "ensureWorkGroup",
            "updateWorkGroupSummary",
            "renderWorkGroupSkills",
            "closeActiveWorkGroup",
            "normalizeStepStatus",
            "setLiveFocus",
            "applyWorkingPreviewFocus",
            "buildStepsCardInnerHtml",
            "anchorLiveStepsInline",
            "stepStatusIconHtml",
            "renderThreadProgressDock",
            "syncTaskMapToSteps",
            "ingestProgressToolItem",
            "appendItem",
        ]
        extracted = "\n\n".join(_extract_js_function(self.js, fn) for fn in needed_fns)
        js_path = JS_FILE.as_posix()
        harness = (
            f"const lc = require({json.dumps(js_path)});\n"
            "const window = { WolfeDenLiveChecklists: lc };\n"
            "function makeClassList(el) {\n"
            "  const set = new Set();\n"
            "  return {\n"
            "    add: (...cs) => cs.forEach(c => { if (c) set.add(c); el.className = Array.from(set).join(' '); }),\n"
            "    remove: (...cs) => cs.forEach(c => { set.delete(c); el.className = Array.from(set).join(' '); }),\n"
            "    toggle: (c, force) => {\n"
            "      const has = set.has(c);\n"
            "      const next = (typeof force === 'boolean') ? force : !has;\n"
            "      if (next) set.add(c); else set.delete(c);\n"
            "      el.className = Array.from(set).join(' ');\n"
            "      return next;\n"
            "    },\n"
            "    contains: (c) => set.has(c),\n"
            "    _sync: (str) => { set.clear(); String(str || '').split(/\\s+/).filter(Boolean).forEach(c => set.add(c)); },\n"
            "  };\n"
            "}\n"
            "function makeEl(tag) {\n"
            "  const e = { tagName: tag.toUpperCase(), children: [], parentNode: null, attrs: {}, style: {}, textContent: '', _html: '', _cls: '' };\n"
            "  e.classList = makeClassList(e);\n"
            "  Object.defineProperty(e, 'className', {\n"
            "    get: () => e._cls,\n"
            "    set: (v) => { e._cls = String(v || ''); e.classList._sync(e._cls); },\n"
            "  });\n"
            "  Object.defineProperty(e, 'innerHTML', { get: () => e._html, set: (v) => { e._html = String(v || ''); } });\n"
            "  Object.defineProperty(e, 'lastElementChild', { get: () => e.children[e.children.length - 1] || null });\n"
            "  e.setAttribute = (k, v) => { e.attrs[k] = String(v); };\n"
            "  e.appendChild = (ch) => { ch.parentNode = e; e.children.push(ch); return ch; };\n"
            "  e.insertAdjacentElement = (pos, ch) => {\n"
            "    const idx = e.parentNode ? e.parentNode.children.indexOf(e) : -1;\n"
            "    if (idx >= 0 && pos === 'afterend') { ch.parentNode = e.parentNode; e.parentNode.children.splice(idx + 1, 0, ch); }\n"
            "    else if (e.parentNode) e.parentNode.appendChild(ch);\n"
            "  };\n"
            "  e.querySelector = (sel) => {\n"
            "    if (!e._cache) e._cache = {};\n"
            "    if (!e._cache[sel]) e._cache[sel] = makeEl('span');\n"
            "    return e._cache[sel];\n"
            "  };\n"
            "  e.querySelectorAll = () => [];\n"
            "  return e;\n"
            "}\n"
            "const el = { threadInner: makeEl('div'), threadProgressDock: makeEl('div') };\n"
            "const document = { createElement: makeEl, getElementById: () => null, querySelector: () => null };\n"
            "const state = {\n"
            "  view: 'threads', activeCouncilId: null, activeId: 'harness:test',\n"
            "  activeMeta: { status: 'running' }, activeWorkGroup: null,\n"
            "  threadItems: [], toolCards: new Map(), terminalCards: new Map(), terminalEvents: [],\n"
            "  drawerOpen: false, drawerTab: '',\n"
            "  liveSteps: [], liveStepsAnchorEl: null, liveFocus: '', liveFocusExplicit: false,\n"
            "  liveFocusSource: '', liveFocusSince: null, liveFocusTs: 0,\n"
            "  liveTaskMap: new Map(), liveTaskSeq: 0, liveFocusTimer: null,\n"
            "};\n"
            + extracted
            + """
            // 1. Seed a progress-meta call BEFORE any real tool: must NOT create a ghost work-group
            appendItem({ kind: 'tool_use', tool_use_id: 'm0', name: 'update_plan', input: { plan: [
              { step: 'Inspect files', status: 'completed' },
              { step: 'Wire checklist', status: 'in_progress' },
              { step: 'Run tests', status: 'pending' },
            ]}, timestamp: '2026-12-30T10:00:00Z' });
            appendItem({ kind: 'tool_result', tool_use_id: 'm0', content: 'ok', timestamp: '2026-12-30T10:00:01Z' });
            const ghostGroupsAfterMeta = el.threadInner.children.filter(c => c.className.includes('work-group')).length;
            const dockAfterPlan = el.threadProgressDock.innerHTML;
            const focusAfterPlan = state.liveFocus;

            // 2. Real tool call creates a work-group and increments toolCount = 1
            appendItem({ kind: 'tool_use', tool_use_id: 'r1', name: 'read_file', summary: 'Reading server.py', input: { Path: '/repo/server.py' }, timestamp: '2026-12-30T10:00:02Z' });

            // 3. All other progress-meta tools inside the active work-group are suppressed too
            const metaCalls = [
              ['m1', 'default_api:update_steps', { steps: [{ title: 'A', status: 'done' }, { title: 'B', status: 'in_progress' }, { title: 'C', status: 'pending' }] }],
              ['m2', 'update_focus', { focus: 'Polishing checklists' }],
              ['m3', 'TodoWrite', { todos: [{ content: 'Todo 1', status: 'completed' }, { content: 'Todo 2', status: 'in_progress' }, { content: 'Todo 3', status: 'pending' }] }],
              ['m4', 'TaskCreate', { subject: 'Created task', status: 'pending' }],
              ['m5', 'TaskUpdate', { taskId: '1', status: 'in_progress' }],
            ];
            for (const [id, name, inp] of metaCalls) {
              appendItem({ kind: 'tool_use', tool_use_id: id, name, input: inp, timestamp: '2026-12-30T10:00:03Z' });
              appendItem({ kind: 'tool_result', tool_use_id: id, content: 'ok', timestamp: '2026-12-30T10:00:04Z' });
            }

            // Settle real tool call r1
            appendItem({ kind: 'tool_result', tool_use_id: 'r1', content: 'contents', timestamp: '2026-12-30T10:00:06Z' });

            const wg = state.activeWorkGroup;
            const workStepCount = wg.listEl.children.length;
            const wgLabel = wg.labelEl.textContent;
            const wgMuted = wg.rootEl.classList.contains('is-muted-disclosure');
            const wgToolCount = wg.toolCount;
            const wgPending = wg.pendingTools;

            // Anchor live steps inline when done
            anchorLiveStepsInline(true);
            const anchored = el.threadInner.children.find(c => c.className.includes('live-steps-card'));

            if (state.liveFocusTimer) { clearInterval(state.liveFocusTimer); state.liveFocusTimer = null; }
            console.log(JSON.stringify({
              ghostGroupsAfterMeta,
              dockAfterPlan,
              focusAfterPlan,
              workStepCount,
              wgLabel,
              wgMuted,
              wgToolCount,
              wgPending,
              anchoredClass: anchored ? anchored.className : '',
              anchoredHtml: anchored ? anchored.innerHTML : '',
            }));
            """
        )
        res = self._run_node(harness)
        self.assertEqual(res["ghostGroupsAfterMeta"], 0)
        self.assertIn("Tasks · 1 of 3", res["dockAfterPlan"])
        self.assertEqual(res["focusAfterPlan"], "Wire checklist")
        self.assertEqual(res["workStepCount"], 1, "Only the real read_file tool should appear as a work-step row")
        self.assertEqual(res["wgToolCount"], 1)
        self.assertEqual(res["wgPending"], 0)
        self.assertEqual(res["wgLabel"], "Details · 1 step")
        self.assertTrue(res["wgMuted"])
        self.assertIn("live-steps-card anchored", res["anchoredClass"])
        self.assertIn("live-steps-header", res["anchoredHtml"])


# ---------------------------------------------------------------------------
# 4. Asset hygiene, bootstrap contract, and standing-rules template
# ---------------------------------------------------------------------------


class TestLiveChecklistsAssetsAndRules(unittest.TestCase):
    def test_assets_hygiene_and_syntax(self) -> None:
        for path in (JS_FILE, CSS_FILE):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

        css_text = CSS_FILE.read_text(encoding="utf-8")
        self.assertIn(".live-steps-card", css_text)
        self.assertIn('[data-theme="light"]', css_text)
        self.assertIn("is-muted-disclosure", css_text)
        self.assertIn("prefers-reduced-motion", css_text)

        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/live-checklists.css">', html)
        self.assertIn('<script src="/js/live-checklists.js"></script>', html)

        node = shutil.which("node")
        if node is not None:
            proc = subprocess.run([node, "--check", str(JS_FILE)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_bootstrap_and_standing_rules_include_live_checklists(self) -> None:
        for role in _bc.KNOWN_ROLES:
            checklist = _bc.critical_checklist(role)
            self.assertIn(_bc.CHECKLIST_LIVE_STEPS, checklist, f"role {role} missing live_steps checklist item")
        self.assertIn("update_steps", _bc.CHECKLIST_LIVE_STEPS)
        self.assertIn("TodoWrite", _bc.CHECKLIST_LIVE_STEPS)
        self.assertIn("update_plan", _bc.CHECKLIST_LIVE_STEPS)

        rules = TEMPLATE_AGENTS.read_text(encoding="utf-8")
        self.assertIn("## 15. Live Plain-English Task Checklists Across Providers", rules)
        self.assertIn("update_steps", rules)
        self.assertIn("TodoWrite", rules)
        self.assertIn("update_plan", rules)


if __name__ == "__main__":
    unittest.main()
