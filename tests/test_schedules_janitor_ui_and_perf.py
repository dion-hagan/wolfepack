"""Hermetic tests for wp-rig: Schedules & Safe Janitor UI tidy-up, backend
worktree performance bounds, cached session reuse, and rotated/ad-hoc Beta
thread archiving.

All tests run under ``tests._isolation.install_test_sandbox()`` using temporary
directories and mocked git/session adapters. Zero live home state is read or
mutated.
"""

from __future__ import annotations

import json
import os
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
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import janitor as _jan  # noqa: E402
import server as _srv  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
HOUR = 3600.0


def _write_json(path: pathlib.Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _extract_schedules_janitor_js(html: str) -> str:
    start_marker = "/* --- 2. Built-in Cron Schedules & Zero-Token Watchers --- */"
    end_marker = "/* --- 3. Bounded Memory"
    assert start_marker in html, f"missing marker {start_marker!r}"
    assert end_marker in html, f"missing marker {end_marker!r}"
    return html[html.index(start_marker) : html.index(end_marker)]


def _extract_schedules_view_html(html: str) -> str:
    start = html.index('<section class="settings-view" id="schedulesView">')
    end = html.index("</section>", start) + len("</section>")
    return html[start:end]


class _BatchAwareFakeGit:
    """Mock git runner supporting batch for-each-ref / branch --merged as well as
    optional simulated latency and prunable/locked porcelain entries."""

    def __init__(
        self,
        porcelain_text: str = "",
        *,
        existing_main_refs=("main", "origin/main"),
        merged_branches=(),
        branch_commit_ts=None,
        dirty=None,
        support_batch: bool = True,
        fallback_merged: bool = True,
        fallback_commit_ts: float | None = None,
        status_delay_s: float = 0.0,
    ) -> None:
        self.porcelain_text = porcelain_text
        self.existing_main_refs = tuple(existing_main_refs)
        self.merged_branches = set(merged_branches)
        self.branch_commit_ts = dict(branch_commit_ts or {})
        self.dirty = dict(dirty or {})
        self.support_batch = support_batch
        self.fallback_merged = fallback_merged
        self.fallback_commit_ts = fallback_commit_ts
        self.status_delay_s = status_delay_s
        self.calls: list[tuple[list[str], str]] = []
        self.removed: list[str] = []

    def __call__(self, args, cwd, timeout):
        args = [str(a) for a in args]
        cwd_key = _jan._norm_cwd_key(cwd)
        self.calls.append((list(args), cwd_key))
        if args[:2] == ["worktree", "list"]:
            return subprocess.CompletedProcess(args, 0, self.porcelain_text, "")
        if args[:2] == ["status", "--porcelain"]:
            if self.status_delay_s > 0:
                time.sleep(self.status_delay_s)
            return subprocess.CompletedProcess(args, 0, self.dirty.get(cwd_key, ""), "")
        if args[:1] == ["for-each-ref"]:
            if not self.support_batch:
                return subprocess.CompletedProcess(args, 1, "", "unsupported")
            if "refs/heads/" in args:
                lines = [f"{b}\t{int(ts)}" for b, ts in self.branch_commit_ts.items()]
                return subprocess.CompletedProcess(args, 0, "\n".join(lines) + ("\n" if lines else ""), "")
            return subprocess.CompletedProcess(args, 0, "\n".join(self.existing_main_refs) + "\n", "")
        if args[:2] == ["branch", "--merged"]:
            if not self.support_batch:
                return subprocess.CompletedProcess(args, 1, "", "unsupported")
            lines = sorted(self.merged_branches)
            return subprocess.CompletedProcess(args, 0, "\n".join(lines) + ("\n" if lines else ""), "")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(args, 0 if self.fallback_merged else 1, "", "")
        if args[:2] == ["log", "-1"]:
            ts = "" if self.fallback_commit_ts is None else str(int(self.fallback_commit_ts))
            return subprocess.CompletedProcess(args, 0, ts, "")
        if args[:2] == ["worktree", "remove"]:
            self.removed.append(str(args[2]))
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected git call")

    def count_cmd(self, prefix: tuple[str, ...]) -> int:
        return sum(1 for args, _ in self.calls if tuple(args[: len(prefix)]) == prefix)


# ---------------------------------------------------------------------------
# 1. Schedules & Safe Janitor UI static + live Node.js behavior tests
# ---------------------------------------------------------------------------


class TestSchedulesAndJanitorUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.sched_html = _extract_schedules_view_html(cls.html)
        cls.sched_js = _extract_schedules_janitor_js(cls.html)

    def _run_node(self, script_body: str):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-wprig-node-"))
        self.addCleanup(shutil.rmtree, str(tmp_dir), ignore_errors=True)
        script_path = tmp_dir / "runner.js"
        script_path.write_text(script_body, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return json.loads(proc.stdout.strip())

    def test_section_headers_and_subtitles_in_schedules_view(self):
        for sid, title in (
            ("schedSectionJanitor", "Built-in Workspace Hygiene (Safe Janitor)"),
            ("schedSectionPresets", "Quick-Start Watcher Presets"),
            ("schedSectionCustom", "Custom Cron Schedules"),
        ):
            self.assertIn(f'id="{sid}"', self.sched_html)
            self.assertIn(title, self.sched_html)
        self.assertGreaterEqual(self.sched_html.count('class="sched-section-sub"'), 3)

    def test_janitor_card_scannable_subsection_headers(self):
        for heading in (
            "Schedule &amp; Thresholds",
            "Safety Mode &amp; Guardrails",
            "Latest Run &amp; Dry-Run Preview",
            "Recent Audit Log",
        ):
            self.assertIn(f'<div class="janitor-subhead">{heading}</div>', self.sched_html)

    def test_cta_emphasis_and_dark_light_theme_parity(self):
        self.assertRegex(
            self.sched_html,
            r'<button[^>]*class="[^"]*btn-send[^"]*janitor-btn-primary[^"]*"[^>]*id="janitorDryRunBtn"',
        )
        self.assertRegex(
            self.sched_html,
            r'<button[^>]*class="[^"]*janitor-btn-caution[^"]*"[^>]*id="janitorRunNowBtn"[^>]*>Run Live Now</button>',
        )
        # Light-mode overrides exist under BOTH :root[data-theme="light"] and body.light twins,
        # with pill overrides scoped to #schedulesView.
        for selector in (
            ':root[data-theme="light"] .janitor-btn-primary',
            'body.light .janitor-btn-primary',
            ':root[data-theme="light"] .janitor-btn-caution',
            'body.light .janitor-btn-caution',
            ':root[data-theme="light"] .janitor-status-stale',
            'body.light .janitor-status-stale',
            ':root[data-theme="light"] .janitor-cron-hint',
            'body.light .janitor-cron-hint',
            ':root[data-theme="light"] .sched-janitor-crosslink',
            'body.light .sched-janitor-crosslink',
            ':root[data-theme="light"] #schedulesView .hermes-pill.ok',
            'body.light #schedulesView .hermes-pill.ok',
        ):
            self.assertIn(selector, self.html, f"missing light-theme CSS rule {selector}")

    def test_global_tz_rule_no_hardcoded_pt_in_schedules_and_janitor(self):
        combined = self.sched_html + "\n" + self.sched_js
        for forbidden in ("America/Los_Angeles", "US/Pacific", "PST", "PDT"):
            self.assertNotIn(forbidden, combined, f"hardcoded timezone token {forbidden!r} found")
        self.assertIsNone(re.search(r'\bPT\b', combined), "hardcoded PT abbreviation found")
        self.assertIn("Intl.DateTimeFormat", self.sched_js)
        self.assertIn('timeZoneName: "short"', self.sched_js)

    def test_cron_cadence_and_local_tz_helpers_in_node(self):
        js_code = self.sched_js
        harness = f"""
const elements = new Map();
function makeEl(id) {{
  const el = {{
    id,
    value: "",
    checked: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    className: "",
    style: {{}},
    dataset: {{}},
    listeners: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      contains(c) {{ return this._set.has(c); }},
    }},
    addEventListener(ev, fn) {{ this.listeners[ev] = fn; }},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
    scrollIntoView() {{}},
  }};
  elements.set(id, el);
  return el;
}}
const document = {{
  activeElement: null,
  getElementById(id) {{ return elements.get(id) || makeEl(id); }},
}};
const window = {{}};
const state = {{ defaultCwd: "" }};
function esc(s) {{ return String(s == null ? "" : s); }}
globalThis.fetch = async () => ({{ ok: true, status: 200, json: async () => ({{ schedules: [], presets: [] }}) }});

{js_code}

const out = {{
  every6h15: window._formatCronCadence("15 */6 * * *"),
  every4h00: window._formatCronCadence("0 */4 * * *"),
  every10m: window._formatCronCadence("*/10 * * * *"),
  everyMin: window._formatCronCadence("* * * * *"),
  hourly: window._formatCronCadence("@hourly"),
  at30: window._formatCronCadence("30 * * * *"),
  daily: window._formatCronCadence("@daily"),
  weekdays: window._formatCronCadence("30 8 * * 1-5"),
  weekly: window._formatCronCadence("@weekly"),
  monthly: window._formatCronCadence("@monthly"),
  every10mAlias: window._formatCronCadence("@every_10m"),
  every15mAlias: window._formatCronCadence("@every_15m"),
  every30mAlias: window._formatCronCadence("@every_30m"),
  empty: window._formatCronCadence(""),
  invalid: window._formatCronCadence("not a cron"),
  tzUtc: window._formatScheduleLocalTime("2026-12-20T12:30:00Z", {{ locale: "en-US", timeZone: "UTC" }}),
  tzTokyo: window._formatScheduleLocalTime("2026-12-20T12:30:00Z", {{ locale: "en-US", timeZone: "Asia/Tokyo" }}),
  tzDefault: window._formatScheduleLocalTime("2026-12-20T12:30:00Z"),
  tzPaused: window._formatScheduleLocalTime("paused"),
  tzEmpty: window._formatScheduleLocalTime(""),
}};
console.log(JSON.stringify(out));
"""
        res = self._run_node(harness)
        self.assertEqual(res["every6h15"], "Every 6 hours at :15")
        self.assertEqual(res["every4h00"], "Every 4 hours at :00")
        self.assertEqual(res["every10m"], "Every 10 minutes")
        self.assertEqual(res["everyMin"], "Every minute")
        self.assertEqual(res["hourly"], "Every hour at :00")
        self.assertEqual(res["at30"], "Every hour at :30")
        self.assertEqual(res["daily"], "Daily at 09:00")
        self.assertEqual(res["weekdays"], "Weekdays at 08:30")
        self.assertEqual(res["weekly"], "Weekly on Monday at 09:00")
        self.assertEqual(res["monthly"], "Monthly on day 1 at 09:00")
        self.assertEqual(res["every10mAlias"], "Every 10 minutes")
        self.assertEqual(res["every15mAlias"], "Every 15 minutes")
        self.assertEqual(res["every30mAlias"], "Every 30 minutes")
        self.assertEqual(res["empty"], "")
        self.assertEqual(res["invalid"], "")
        self.assertIn("UTC", res["tzUtc"])
        self.assertNotEqual(res["tzUtc"], "2026-12-20T12:30:00Z")
        self.assertNotEqual(res["tzTokyo"], res["tzUtc"])
        self.assertNotEqual(res["tzDefault"], "2026-12-20T12:30:00Z")
        self.assertEqual(res["tzPaused"], "Paused")
        self.assertEqual(res["tzEmpty"], "\u2014")

    def test_builtin_janitor_dedup_and_404_error_banner_in_node(self):
        js_code = self.sched_js
        harness = f"""
const elements = new Map();
function makeEl(id) {{
  const el = {{
    id,
    value: "",
    checked: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    className: "",
    style: {{}},
    dataset: {{}},
    listeners: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      contains(c) {{ return this._set.has(c); }},
    }},
    addEventListener(ev, fn) {{ this.listeners[ev] = fn; }},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
    scrollIntoView() {{}},
  }};
  elements.set(id, el);
  return el;
}}
const document = {{
  activeElement: null,
  getElementById(id) {{ return elements.get(id) || makeEl(id); }},
}};
const window = {{}};
const state = {{ defaultCwd: "" }};
function esc(s) {{ return String(s == null ? "" : s); }}

let nextJanitorResp = {{ ok: false, status: 404, json: async () => ({{ error: "not found" }}) }};
let nextSchedResp = {{
  ok: true,
  status: 200,
  json: async () => ({{
    presets: [],
    schedules: [
      {{ id: "builtin-janitor", name: "Safe Janitor Hygiene", cron: "15 */6 * * *", enabled: true, builtin: true, action_type: "janitor", next_run_at: "2026-12-20T18:15:00Z", runs: [] }},
      {{ id: "custom-watch-1", name: "Alert Watch", cron: "*/10 * * * *", enabled: true, builtin: false, action_type: "run_pup", model: "deepseek", next_run_at: "2026-12-20T12:10:00Z", runs: [{{ status: "ok", summary: "all clear", finished_at: "2026-12-20T12:00:00Z" }}] }},
    ],
  }}),
}};

globalThis.fetch = async (url) => {{
  if (String(url).startsWith("/api/janitor/status")) {{
    if (typeof nextJanitorResp === "function") return nextJanitorResp();
    return nextJanitorResp;
  }}
  if (String(url).startsWith("/api/schedules")) return nextSchedResp;
  return {{ ok: true, status: 200, json: async () => ({{}}) }};
}};

{js_code}

(async () => {{
  // 1. Stale-server 404 on fetchJanitorStatus
  await window._fetchJanitorStatus();
  const s404 = {{
    errShown: elements.get("janitorError").classList.contains("show"),
    errText: elements.get("janitorError").textContent,
    pill: elements.get("janitorEnabledPill").textContent,
    lastBox: elements.get("janitorLastRunBox").innerHTML,
    dryDisabled: elements.get("janitorDryRunBtn").disabled,
    runDisabled: elements.get("janitorRunNowBtn").disabled,
  }};

  // 2. Network error on fetchJanitorStatus
  nextJanitorResp = () => {{ throw new Error("ECONNREFUSED"); }};
  await window._fetchJanitorStatus();
  const sNet = {{
    errShown: elements.get("janitorError").classList.contains("show"),
    errText: elements.get("janitorError").textContent,
    pill: elements.get("janitorEnabledPill").textContent,
    lastBox: elements.get("janitorLastRunBox").innerHTML,
    dryDisabled: elements.get("janitorDryRunBtn").disabled,
  }};

  // 3. Recovery on 200 OK
  nextJanitorResp = {{
    ok: true,
    status: 200,
    json: async () => ({{
      ok: true,
      enabled: true,
      config: {{ cron: "15 */6 * * *", dry_run_default: true, min_idle_hours: 24, min_closed_bead_days: 14, max_items_per_tick: 50, prune_merged_worktrees: false }},
      schedule: {{ next_run_at: "2026-12-20T18:15:00Z" }},
      last_run: {{ run_id: "janitor-abc", dry_run: true, finished_at: "2026-12-20T12:15:00Z", summary: {{ actions: 2, skipped: 1 }} }},
      recent_audit: [{{ dry_run: true, elapsed_ms: 42.5, ts: "2026-12-20T12:15:00Z", summary: {{ actions: 2, skipped: 1 }} }}],
    }}),
  }};
  await window._fetchJanitorStatus();
  const s200 = {{
    errShown: elements.get("janitorError").classList.contains("show"),
    pill: elements.get("janitorEnabledPill").textContent,
    cronHint: elements.get("janitorCronHint").textContent,
    lastBox: elements.get("janitorLastRunBox").innerHTML,
    auditHtml: elements.get("janitorAuditList").innerHTML,
    dryDisabled: elements.get("janitorDryRunBtn").disabled,
  }};

  // 4. Schedules dedupe: builtin-janitor filtered out, custom-watch-1 kept, cross-link shown
  await window._fetchSchedules();
  const schedHtml = elements.get("schedulesList").innerHTML;
  const dedupeWithCustom = {{
    hasBuiltinCard: schedHtml.includes('data-sched-id="builtin-janitor"'),
    hasCustomCard: schedHtml.includes('data-sched-id="custom-watch-1"'),
    hasCrosslink: schedHtml.includes('id="schedJanitorCrosslink"'),
    hasCadence: schedHtml.includes("Every 10 minutes"),
    hasRawIsoNext: schedHtml.includes("2026-12-20T12:10:00Z"),
    countPill: elements.get("schedulesCountPill").textContent,
  }};

  // 5. Schedules dedupe when ONLY builtin-janitor exists
  nextSchedResp = {{
    ok: true,
    status: 200,
    json: async () => ({{
      presets: [],
      schedules: [
        {{ id: "builtin-janitor", name: "Safe Janitor Hygiene", cron: "15 */6 * * *", enabled: false, builtin: true, action_type: "janitor", runs: [] }},
      ],
    }}),
  }};
  await window._fetchSchedules();
  const schedOnlyBuiltin = elements.get("schedulesList").innerHTML;
  const dedupeOnlyBuiltin = {{
    hasBuiltinCard: schedOnlyBuiltin.includes('data-sched-id="builtin-janitor"'),
    hasCrosslink: schedOnlyBuiltin.includes('id="schedJanitorCrosslink"'),
    hasEmptyMsg: schedOnlyBuiltin.includes("No schedules yet"),
  }};

  console.log(JSON.stringify({{ s404, sNet, s200, dedupeWithCustom, dedupeOnlyBuiltin }}));
}})();
"""
        res = self._run_node(harness)
        # 404 check
        self.assertTrue(res["s404"]["errShown"])
        self.assertIn("404", res["s404"]["errText"])
        self.assertIn("Restart", res["s404"]["pill"])
        self.assertNotIn("Loading janitor status", res["s404"]["lastBox"])
        self.assertTrue(res["s404"]["dryDisabled"])
        self.assertTrue(res["s404"]["runDisabled"])
        # Network error check
        self.assertTrue(res["sNet"]["errShown"])
        self.assertIn("ECONNREFUSED", res["sNet"]["errText"])
        self.assertNotIn("Loading janitor status", res["sNet"]["lastBox"])
        self.assertTrue(res["sNet"]["dryDisabled"])
        # Recovery check
        self.assertFalse(res["s200"]["errShown"])
        self.assertEqual(res["s200"]["pill"], "Enabled")
        self.assertEqual(res["s200"]["cronHint"], "Every 6 hours at :15")
        self.assertNotIn("2026-12-20T18:15:00Z", res["s200"]["lastBox"])
        self.assertNotIn("2026-12-20T12:15:00Z", res["s200"]["auditHtml"])
        self.assertIn("janitor-audit-row", res["s200"]["auditHtml"])
        self.assertFalse(res["s200"]["dryDisabled"])
        # Dedupe checks
        self.assertFalse(res["dedupeWithCustom"]["hasBuiltinCard"])
        self.assertTrue(res["dedupeWithCustom"]["hasCustomCard"])
        self.assertTrue(res["dedupeWithCustom"]["hasCrosslink"])
        self.assertTrue(res["dedupeWithCustom"]["hasCadence"])
        self.assertFalse(res["dedupeWithCustom"]["hasRawIsoNext"])
        self.assertEqual(res["dedupeWithCustom"]["countPill"], "2")
        self.assertFalse(res["dedupeOnlyBuiltin"]["hasBuiltinCard"])
        self.assertTrue(res["dedupeOnlyBuiltin"]["hasCrosslink"])
        self.assertTrue(res["dedupeOnlyBuiltin"]["hasEmptyMsg"])

    def test_index_html_lf_no_bom_and_node_check(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw)
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        blocks = re.findall(r"<script>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(blocks)
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-wprig-check-"))
        self.addCleanup(shutil.rmtree, str(tmp_dir), ignore_errors=True)
        for i, block in enumerate(blocks):
            p = tmp_dir / f"script-{i}.js"
            p.write_text(block, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, f"node --check failed on block {i}: {proc.stderr[:1000]}")


# ---------------------------------------------------------------------------
# 2. Backend worktree perf & bounds + cached session reuse
# ---------------------------------------------------------------------------


class TestJanitorWorktreePerfAndSessionCache(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-wprig-perf-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.now = time.time()
        self.old = self.now - (48.0 * HOUR)
        self.cfg_path = self.tmp / "janitor.json"
        self.audit_path = self.tmp / "janitor-audit.jsonl"

    def _make_svc(self, *, repo, fake_git, sessions=None):
        conf = {"archived_ids": []}
        return _jan.JanitorService(
            config_path=self.cfg_path,
            audit_path=self.audit_path,
            adapters={
                "list_sessions": lambda: list(sessions or []),
                "read_config": lambda: dict(conf),
                "write_config": lambda patch: (conf.update(patch) or True),
                "load_projects_state": lambda: {"proj-1": {"root_cwd": str(repo)}},
                "git_runner": fake_git,
            },
        )

    def test_config_validation_for_worktree_bounds(self):
        self.assertEqual(_jan.DEFAULT_JANITOR_CONFIG["max_worktrees_per_tick"], 50)
        self.assertEqual(_jan.DEFAULT_JANITOR_CONFIG["phase_budget_s"], 10.0)
        cleaned = _jan.validate_config_patch({"max_worktrees_per_tick": 25, "phase_budget_s": 5.5})
        self.assertEqual(cleaned["max_worktrees_per_tick"], 25)
        self.assertEqual(cleaned["phase_budget_s"], 5.5)
        for bad in (
            {"max_worktrees_per_tick": 0},
            {"max_worktrees_per_tick": 1001},
            {"max_worktrees_per_tick": True},
            {"phase_budget_s": 0.01},
            {"phase_budget_s": 500.0},
            {"phase_budget_s": False},
        ):
            with self.assertRaises(ValueError):
                _jan.validate_config_patch(bad)
        norm = _jan.normalize_config({"max_worktrees_per_tick": -1, "phase_budget_s": "nope"})
        self.assertEqual(norm["max_worktrees_per_tick"], 50)
        self.assertEqual(norm["phase_budget_s"], 10.0)

    def test_porcelain_parses_prunable_and_locked_and_skips_without_git_calls(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        wt_prunable = self.tmp / "wt-prunable"
        wt_locked = self.tmp / "wt-locked"
        wt_locked.mkdir()
        wt_missing = self.tmp / "wt-missing-dir"  # intentionally not created
        wt_bound = self.tmp / "wt-bound"
        wt_bound.mkdir()
        wt_clean = self.tmp / "wt-clean"
        wt_clean.mkdir()

        porcelain = "\n".join([
            f"worktree {repo}",
            "HEAD aaa000",
            "branch refs/heads/main",
            "",
            f"worktree {wt_prunable}",
            "HEAD bbb111",
            "branch refs/heads/feat/prunable",
            "prunable gitdir file points to non-existent location",
            "",
            f"worktree {wt_locked}",
            "HEAD ccc222",
            "branch refs/heads/feat/locked",
            "locked manual lock",
            "",
            f"worktree {wt_missing}",
            "HEAD ddd333",
            "branch refs/heads/feat/missing",
            "",
            f"worktree {wt_bound}",
            "HEAD eee444",
            "branch refs/heads/feat/bound",
            "",
            f"worktree {wt_clean}",
            "HEAD fff555",
            "branch refs/heads/feat/clean",
            "",
        ])
        parsed = _jan._parse_worktree_porcelain(porcelain)
        self.assertTrue(parsed[1]["prunable"])
        self.assertTrue(parsed[2]["locked"])

        fake = _BatchAwareFakeGit(
            porcelain_text=porcelain,
            merged_branches={"feat/clean"},
            branch_commit_ts={"feat/clean": self.old},
        )
        svc = self._make_svc(
            repo=repo,
            fake_git=fake,
            sessions=[{"id": "sess-1", "role": "beta", "status": "running", "cwd": str(wt_bound)}],
        )
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        self.assertTrue(res["ok"])
        # Only 1 worktree (wt_clean) should have invoked `git status --porcelain`!
        self.assertEqual(fake.count_cmd(("status", "--porcelain")), 1)
        # Batched merge & commit-ts eliminated per-worktree merge-base & log -1 calls!
        self.assertEqual(fake.count_cmd(("merge-base", "--is-ancestor")), 0)
        self.assertEqual(fake.count_cmd(("log", "-1")), 0)

        skips = {(s.get("path"), s.get("reason")) for s in res["skipped"] if s.get("phase") == "worktrees"}
        self.assertIn((str(wt_prunable), "worktree_prunable"), skips)
        self.assertIn((str(wt_locked), "worktree_locked"), skips)
        self.assertIn((str(wt_missing), "worktree_missing"), skips)
        self.assertIn((str(wt_bound), "worktree_bound_to_session"), skips)
        self.assertEqual(len(res["worktrees_report"]), 1)
        self.assertEqual(res["worktrees_report"][0]["path"], str(wt_clean))
        scan = res["worktrees_scan"]
        self.assertEqual(scan["total_worktrees"], 5)
        self.assertEqual(scan["inspected_count"], 1)
        self.assertEqual(scan["skipped_fast_count"], 4)
        self.assertFalse(scan["truncated"])

    def test_batch_merge_check_avoids_per_worktree_merge_base_and_log(self):
        repo = self.tmp / "repo-batch"
        repo.mkdir()
        entries = [f"worktree {repo}", "HEAD aaa000", "branch refs/heads/main", ""]
        merged = set()
        ts_map = {}
        for i in range(8):
            wt = self.tmp / f"wt-b-{i}"
            wt.mkdir()
            b = f"feat/b-{i}"
            entries.extend([f"worktree {wt}", f"HEAD 11100{i}", f"branch refs/heads/{b}", ""])
            if i % 2 == 0:
                merged.add(b)
            ts_map[b] = self.old
        fake = _BatchAwareFakeGit(
            porcelain_text="\n".join(entries),
            merged_branches=merged,
            branch_commit_ts=ts_map,
        )
        svc = self._make_svc(repo=repo, fake_git=fake)
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        self.assertEqual(len(res["worktrees_report"]), 4)
        # wp-4y0.37 fast-skip: the 4 unmerged worktrees never reach git status;
        # only the merged+old ones are inspected.
        self.assertEqual(fake.count_cmd(("status", "--porcelain")), 4)
        self.assertEqual(fake.count_cmd(("merge-base", "--is-ancestor")), 0)
        self.assertEqual(fake.count_cmd(("log", "-1")), 0)
        self.assertEqual(res["summary"]["worktrees_inspected"], 4)
        self.assertEqual(res["worktrees_scan"]["skipped_fast_count"], 4)
        self.assertEqual(res["summary"]["worktrees_total"], 8)
        self.assertFalse(res["summary"]["worktrees_truncated"])

    def test_max_worktrees_per_tick_caps_scan_and_reports_truncated(self):
        repo = self.tmp / "repo-cap"
        repo.mkdir()
        entries = [f"worktree {repo}", "HEAD aaa000", "branch refs/heads/main", ""]
        merged = set()
        ts_map = {}
        for i in range(6):
            wt = self.tmp / f"wt-cap-{i}"
            wt.mkdir()
            b = f"feat/cap-{i}"
            entries.extend([f"worktree {wt}", f"HEAD 22200{i}", f"branch refs/heads/{b}", ""])
            merged.add(b)
            ts_map[b] = self.old
        fake = _BatchAwareFakeGit(
            porcelain_text="\n".join(entries),
            merged_branches=merged,
            branch_commit_ts=ts_map,
        )
        svc = self._make_svc(repo=repo, fake_git=fake)
        res = svc.run_tick(dry_run=True, now_ts=self.now, overrides={"max_worktrees_per_tick": 2})
        self.assertEqual(fake.count_cmd(("status", "--porcelain")), 2)
        scan = res["worktrees_scan"]
        self.assertTrue(scan["truncated"])
        self.assertEqual(scan["truncated_reason"], "max_worktrees_per_tick")
        self.assertEqual(scan["inspected_count"], 2)
        self.assertEqual(scan["total_worktrees"], 6)
        self.assertTrue(res["summary"]["worktrees_truncated"])
        self.assertTrue(res["summary"]["truncated"])
        self.assertTrue(res["truncated"])
        self.assertEqual(res["truncated"], res["summary"]["truncated"])

    def test_fallback_when_batch_git_commands_unsupported(self):
        repo = self.tmp / "repo-fallback"
        repo.mkdir()
        wt = self.tmp / "wt-fb-1"
        wt.mkdir()
        porcelain = "\n".join([
            f"worktree {repo}",
            "HEAD aaa000",
            "branch refs/heads/main",
            "",
            f"worktree {wt}",
            "HEAD bbb111",
            "branch refs/heads/feat/fb-1",
            "",
        ])
        fake = _BatchAwareFakeGit(
            porcelain_text=porcelain,
            support_batch=False,
            fallback_merged=True,
            fallback_commit_ts=self.old,
        )
        svc = self._make_svc(repo=repo, fake_git=fake)
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        self.assertTrue(res["ok"])
        self.assertFalse(res["truncated"])
        self.assertEqual(len(res["worktrees_report"]), 1)
        self.assertGreaterEqual(fake.count_cmd(("merge-base", "--is-ancestor")), 1)
        self.assertEqual(fake.count_cmd(("log", "-1")), 1)

    def test_phase_budget_s_bounds_slow_worktree_scan(self):
        repo = self.tmp / "repo-budget"
        repo.mkdir()
        entries = [f"worktree {repo}", "HEAD aaa000", "branch refs/heads/main", ""]
        merged = set()
        ts_map = {}
        for i in range(6):
            wt = self.tmp / f"wt-slow-{i}"
            wt.mkdir()
            b = f"feat/slow-{i}"
            entries.extend([f"worktree {wt}", f"HEAD 33300{i}", f"branch refs/heads/{b}", ""])
            merged.add(b)
            ts_map[b] = self.old
        fake = _BatchAwareFakeGit(
            porcelain_text="\n".join(entries),
            merged_branches=merged,
            branch_commit_ts=ts_map,
            status_delay_s=0.06,
        )
        svc = self._make_svc(repo=repo, fake_git=fake)
        res = svc.run_tick(dry_run=True, now_ts=self.now, overrides={"phase_budget_s": 0.1})
        scan = res["worktrees_scan"]
        self.assertTrue(scan["truncated"])
        self.assertEqual(scan["truncated_reason"], "phase_budget_s")
        self.assertLess(scan["inspected_count"], 6)
        self.assertEqual(scan["total_worktrees"], 6)

    def test_list_sessions_for_janitor_reuses_fresh_cache_and_respects_invalidation(self):
        calls = {"uncached": 0}
        sample = [{"id": "harness:cached-1", "role": "pup", "status": "done"}]

        def fake_uncached():
            calls["uncached"] += 1
            return [dict(s) for s in sample]

        _srv._invalidate_sessions_cache()
        self.addCleanup(_srv._invalidate_sessions_cache)
        with mock.patch.object(_srv, "_list_sessions_uncached", side_effect=fake_uncached):
            first = _srv._list_sessions_for_janitor(max_age_s=30.0)
            self.assertEqual(len(first), 1)
            self.assertEqual(calls["uncached"], 1)

            # Simulate 5 seconds elapsed: past the default 3s TTL, still inside 30s janitor window.
            with _srv._SESSIONS_CACHE_LOCK:
                _srv._SESSIONS_CACHE["ts"] = time.monotonic() - 5.0
            second = _srv._list_sessions_for_janitor(max_age_s=30.0)
            self.assertEqual(second[0]["id"], "harness:cached-1")
            self.assertEqual(calls["uncached"], 1, "expected janitor to reuse valid _SESSIONS_CACHE snapshot")

            # After invalidation, janitor must refresh from disk.
            _srv._invalidate_sessions_cache()
            third = _srv._list_sessions_for_janitor(max_age_s=30.0)
            self.assertEqual(len(third), 1)
            self.assertEqual(calls["uncached"], 2)


# ---------------------------------------------------------------------------
# 3. Backend _phase_threads: rotated shifts & ad-hoc worktree Betas
# ---------------------------------------------------------------------------


class TestJanitorRotatedAndAdhocBetaArchiving(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-wprig-threads-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.now = time.time()
        self.old = self.now - (48.0 * HOUR)
        self.recent = self.now - (1.0 * HOUR)
        self.cfg_path = self.tmp / "janitor.json"
        self.audit_path = self.tmp / "janitor-audit.jsonl"
        self.root = self.tmp / "proj-root"
        self.root.mkdir()
        self.wt_dir = self.tmp / "wolfepack-wt" / "adhoc-feat"
        self.wt_dir.mkdir(parents=True)

    def _run_threads(self, sessions, *, projects=None, den_lead=None, conf=None, pid_alive=None, warm_busy=None, beads_links=None, beads=None):
        conf_state = dict(conf or {"archived_ids": []})
        archived_calls = []

        def set_archived(ids, flag, sessions=None):
            archived_calls.append(list(ids))
            cur = set(conf_state.get("archived_ids") or [])
            cur.update(ids)
            conf_state["archived_ids"] = sorted(cur)

        projects_dir = self.tmp / "projects"
        projects_dir.mkdir(exist_ok=True)
        if beads_links is not None:
            _write_json(projects_dir / "proj-1" / "beads-links.json", {"project_id": "proj-1", "links": beads_links})

        proj_state = projects if projects is not None else {
            "proj-1": {"root_cwd": str(self.root), "lead_thread_id": "alpha-active-lead"}
        }
        adapters = {
            "list_sessions": lambda: [dict(s) for s in sessions],
            "read_config": lambda: json.loads(json.dumps(conf_state)),
            "write_config": lambda patch: (conf_state.update(patch) or True),
            "set_threads_archived": set_archived,
            "load_projects_state": lambda: proj_state,
            "projects_dir": lambda: projects_dir,
        }
        if den_lead is not None:
            adapters["load_den_lead"] = lambda: den_lead
        if pid_alive is not None:
            adapters["pid_alive"] = pid_alive
        if warm_busy is not None:
            adapters["is_warm_busy"] = warm_busy
        if beads is not None:
            adapters["list_beads_for_project"] = lambda _cwd: beads

        svc = _jan.JanitorService(config_path=self.cfg_path, audit_path=self.audit_path, adapters=adapters)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        return res, conf_state, archived_calls

    def test_archives_superseded_rotated_alpha_and_beta_and_stale_adhoc_worktree_beta(self):
        sessions = [
            # 1. Superseded old Alpha shift (no longer lead_thread_id) -> ARCHIVE
            {
                "id": "harness:alpha-old-shift",
                "role": "alpha",
                "status": "done",
                "rotated_to": "alpha-active-lead",
                "rotated_at": _jan._utc_now_iso(self.old),
                "cwd": str(self.root),
            },
            # 2. Superseded old named Beta shift -> ARCHIVE
            {
                "id": "harness:beta-old-shift",
                "role": "beta",
                "display_title": "Rowan " + chr(0x00B7) + " Hearthworks",
                "status": "done",
                "rotated_to": "harness:beta-new-shift",
                "last_activity": self.old,
                "cwd": str(self.wt_dir),
            },
            # 3. Stale terminal ad-hoc worktree Beta -> ARCHIVE
            {
                "id": "harness:beta-adhoc-wt",
                "role": "beta",
                "display_title": "Fix flaky schedule test",
                "status": "done",
                "last_activity": self.old,
                "cwd": str(self.wt_dir),
            },
            # 4. Stale terminal explicitly ad_hoc Beta -> ARCHIVE
            {
                "id": "harness:beta-adhoc-flag",
                "role": "beta",
                "ad_hoc": True,
                "status": "stopped",
                "last_activity": self.old,
                "cwd": str(self.root),
            },
            # 5. Active Lead Alpha seat -> SPARED
            {
                "id": "alpha-active-lead",
                "role": "alpha",
                "status": "done",
                "last_activity": self.old,
                "cwd": str(self.root),
            },
            # 6. Live unrotated Named Betas idle in worktree -> SPARED (lowercase team, Unicode name, bullet sep)
            {
                "id": "harness:beta-new-shift",
                "role": "beta",
                "display_title": "Rowan " + chr(0x00B7) + " Hearthworks",
                "status": "done",
                "last_activity": self.old,
                "cwd": str(self.wt_dir),
            },
            {
                "id": "harness:beta-named-lowercase",
                "role": "beta",
                "display_title": "Rowan " + chr(0x00B7) + " api-platform",
                "parent_id": "alpha-active-lead",
                "status": "done",
                "last_activity": self.old,
                "cwd": str(self.wt_dir),
            },
            {
                "id": "harness:beta-named-unicode-bullet",
                "role": "beta",
                "display_title": chr(0x00C9) + "lodie " + chr(0x2022) + " core-api",
                "status": "done",
                "last_activity": self.old,
                "cwd": str(self.wt_dir),
            },
            # 7. Plain project-root unrotated Beta & non-worktree parent_id Beta -> SPARED
            {
                "id": "harness:beta-root",
                "role": "beta",
                "status": "done",
                "last_activity": self.old,
                "cwd": str(self.root),
            },
            {
                "id": "harness:beta-other-dir-with-parent",
                "role": "beta",
                "parent_id": "alpha-active-lead",
                "status": "done",
                "last_activity": self.old,
                "cwd": str(self.tmp / "unregistered-dir"),
            },
        ]
        res, conf_state, _calls = self._run_threads(sessions)
        archived_actions = {
            a["thread_id"]: a.get("archive_reason")
            for a in res["actions"]
            if a.get("action") == "archived_thread"
        }
        self.assertEqual(archived_actions.get("harness:alpha-old-shift"), "superseded_rotated")
        self.assertEqual(archived_actions.get("harness:beta-old-shift"), "superseded_rotated")
        self.assertEqual(archived_actions.get("harness:beta-adhoc-wt"), "adhoc_worktree_beta")
        self.assertEqual(archived_actions.get("harness:beta-adhoc-flag"), "adhoc_worktree_beta")
        # Protected / reusable threads stayed untouched!
        for spared in (
            "alpha-active-lead",
            "harness:beta-new-shift",
            "harness:beta-named-lowercase",
            "harness:beta-named-unicode-bullet",
            "harness:beta-root",
            "harness:beta-other-dir-with-parent",
        ):
            self.assertNotIn(spared, archived_actions)
            self.assertNotIn(spared, conf_state["archived_ids"])

    def test_spares_running_pinned_active_lead_den_lead_recent_and_open_bead_threads(self):
        sessions = [
            # Running rotated thread -> SPARED
            {
                "id": "rot-running",
                "role": "beta",
                "status": "running",
                "rotated_to": "rot-next",
                "last_activity": self.old,
            },
            # Pinned rotated thread -> SPARED
            {
                "id": "rot-pinned",
                "role": "beta",
                "status": "done",
                "pinned": True,
                "rotated_to": "rot-next",
                "last_activity": self.old,
            },
            # Active Lead Alpha seat even if rotated_to were set -> SPARED
            {
                "id": "alpha-active-lead",
                "role": "alpha",
                "status": "done",
                "rotated_to": "alpha-other",
                "last_activity": self.old,
            },
            # Den Lead seat even if rotated_to were set -> SPARED
            {
                "id": "den-lead-seat",
                "role": "alpha",
                "status": "done",
                "rotated_to": "den-other",
                "last_activity": self.old,
            },
            # Recent ad-hoc worktree Beta (below min_idle_hours) -> SPARED
            {
                "id": "adhoc-recent",
                "role": "beta",
                "status": "done",
                "cwd": str(self.wt_dir),
                "last_activity": self.recent,
            },
            # Ad-hoc worktree Beta linked to an open bead -> SPARED
            {
                "id": "adhoc-open-bead",
                "role": "beta",
                "status": "done",
                "cwd": str(self.wt_dir),
                "last_activity": self.old,
            },
            # Ad-hoc worktree Beta with live PID -> SPARED
            {
                "id": "adhoc-live-pid",
                "role": "beta",
                "status": "done",
                "pid": 54321,
                "cwd": str(self.wt_dir),
                "last_activity": self.old,
            },
        ]
        res, conf_state, _calls = self._run_threads(
            sessions,
            den_lead={"thread_id": "den-lead-seat", "cwd": str(self.root)},
            pid_alive=lambda pid: pid == 54321,
            beads_links={"wp-open": {"thread_ids": ["adhoc-open-bead"]}},
            beads=[{"id": "wp-open", "status": "in_progress"}],
        )
        self.assertEqual(res["actions"], [])
        self.assertEqual(conf_state["archived_ids"], [])
        skip_map = {s.get("thread_id"): s.get("reason") for s in res["skipped"] if s.get("phase") == "threads"}
        self.assertEqual(skip_map.get("rot-pinned"), "pinned")
        self.assertEqual(skip_map.get("alpha-active-lead"), "lead_alpha")
        self.assertEqual(skip_map.get("den-lead-seat"), "den_lead")
        self.assertEqual(skip_map.get("adhoc-recent"), "below_idle_threshold")
        self.assertEqual(skip_map.get("adhoc-open-bead"), "linked_open_bead")
        self.assertEqual(skip_map.get("adhoc-live-pid"), "active_thread")


if __name__ == "__main__":
    unittest.main(verbosity=2)
