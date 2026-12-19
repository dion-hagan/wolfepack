"""Hermetic regression suite for the wp-4wo sidebar hygiene changes.

Covers the wp-4wo sidebar hygiene changes in
``packages/wolfeden/server.py`` and ``packages/wolfeden/index.html``:

1. Archived-ids policy: no FIFO cap (``ARCHIVED_IDS_LIMIT is None``), staleness GC
   with alias canonicalization, on-disk and grace-window protection, and fail-safe
   behaviour on empty or partial scans.
2. UI: ``maybeAutoArchivePups`` treats ``failed``/``error`` as terminal for
   pup/reviewer roles while every existing guard still holds, and never touches
   beta/alpha threads.
3. Ghost-running reconciliation: a run whose process is gone (or whose meta lags
   reality) is reported as its inferred terminal status -- never "stopped" when
   terminal evidence exists -- and the completion scanner heals it on disk.
4. Workload Guard: ghost sessions do not count as running, burn rates stay zero
   with no live Claude threads, and fast_burn fires for live Claude threads or
   live paid non-Claude API threads with the right message.

Every test runs against a temporary sandbox (``tests/_isolation.py`` plus
``mock.patch`` and ``addCleanup``): no writes to the live user home, no network
calls, and no leftover state in shared module caches.
"""

from __future__ import annotations

import datetime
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

try:  # the tests folder is a package; fall back to a flat sys.path entry.
    from tests._isolation import install_test_sandbox
except ImportError:  # pragma: no cover - alternate layout
    from _isolation import install_test_sandbox

# Install the sandbox BEFORE importing server so every module-level path
# constant resolves inside the temp sandbox.
install_test_sandbox()

WOLFEDEN_PKG = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_PKG) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_PKG))

import server  # noqa: E402  (imported after the sandbox install, per suite convention)


def _clone_container(obj):
    if isinstance(obj, list):
        return list(obj)
    if isinstance(obj, dict):
        return dict(obj)
    return set(obj)


class _Wp4woTestCase(unittest.TestCase):
    """Sandboxed base: temp runs/config/projects dirs, neutral warm pool, cleared shared state."""

    def setUp(self):
        install_test_sandbox()
        self.server = server
        tmp = tempfile.mkdtemp(prefix="wp4wo-test-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.tmp_path = pathlib.Path(tmp)
        self.runs_dir = self.tmp_path / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.cfg_path = self.tmp_path / "wolfeden.json"
        s = self.server
        self._patch_attr(s, "RUNS_DIR", self.runs_dir)
        self._patch_attr(s, "EXTRA_RUNS_DIRS", [])
        self._patch_attr(s, "PROJECTS_DIR", self.projects_dir)
        self._patch_attr(s, "WOLFEDEN_CONFIG_PATH", self.cfg_path)
        self._patch_attr(s, "DEMO_MODE", False)
        self._patch_attr(s._WARM_POOL, "is_busy", lambda cid: False)
        self._patch_attr(s, "_list_claude_sessions", lambda *a, **k: [])
        agy = getattr(s, "_agy_store", None)
        if agy is not None and hasattr(agy, "list_antigravity_sessions"):
            self._patch_attr(agy, "list_antigravity_sessions", lambda *a, **k: [])
        self._patch_attr(s, "_compute_spend_guard", lambda *a, **k: {
            "daily_limit_usd": 0.0,
            "weekly_limit_usd": 0.0,
            "effective_low_spend": False,
            "daily_claude_usd": 0.0,
            "peak_pct": 0.0,
        })
        self._reset_shared("_harness_last_result_cache", "_HARNESS_FILE_CACHE_LOCK")
        self._reset_shared("_ALIAS_TO_CANONICAL", "_ALIAS_MAP_LOCK")
        self._reset_shared("_ACTIVE_PROVIDER_RUNS", "_PARENT_WAKE_LOCK")
        self._reset_shared("_OBSERVED_RUNNING_CHILDREN", "_PARENT_WAKE_LOCK")
        self._reset_shared("_PARENT_WAKE_QUEUES", "_PARENT_WAKE_LOCK")
        self._reset_shared("_RECENT_LAUNCH_TS", "_RECENT_LAUNCH_LOCK")

    def _patch_attr(self, obj, name, value):
        patcher = mock.patch.object(obj, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _reset_shared(self, attr_name, lock_name):
        s = self.server
        obj = getattr(s, attr_name)
        lock = getattr(s, lock_name)
        with lock:
            saved = _clone_container(obj)
            obj.clear()

        def restore():
            with lock:
                obj.clear()
                if isinstance(obj, list):
                    obj.extend(saved)
                else:
                    obj.update(saved)

        self.addCleanup(restore)

    def _read_cfg(self):
        return json.loads(self.cfg_path.read_text(encoding="utf-8"))


class TestArchivedIdsGcAndCap(_Wp4woTestCase):
    """wp-4wo: archived_ids has no FIFO cap; staleness GC protects anything live."""

    def test_archived_ids_limit_is_none_and_grace_is_300s(self):
        self.assertIsNone(self.server.ARCHIVED_IDS_LIMIT)
        self.assertEqual(self.server.ARCHIVED_GC_GRACE_SECONDS, 300.0)

    def test_over_500_active_archives_never_evicted(self):
        s = self.server
        sessions = [{"id": f"harness:bulk-{i:04d}", "source": "harness"} for i in range(520)]
        batch1 = [x["id"] for x in sessions[:260]]
        batch2 = [x["id"] for x in sessions[260:]]
        s._set_threads_archived(batch1, True, sessions=sessions)
        s._set_threads_archived(batch2, True, sessions=sessions)
        last_id = "harness:bulk-0520"  # the 521st id, not itself a live session row
        s._set_thread_archived(last_id, True, sessions=sessions)
        ids = self._read_cfg()["archived_ids"]
        self.assertEqual(len(ids), 521)
        self.assertIn("harness:bulk-0000", ids)
        self.assertIn(last_id, ids)
        self.assertEqual(ids[0], "harness:bulk-0000")
        self.assertEqual(ids[-1], last_id)
        ui_ids = s._get_ui_config()["archived_ids"]
        self.assertEqual(len(ui_ids), 521)
        self.assertIn("harness:bulk-0000", ui_ids)
        self.assertIn(last_id, ui_ids)

    def test_stale_ids_gc_keeps_active(self):
        s = self.server
        stale = [f"harness:20250101-000000-stale{i:03d}" for i in range(200)]
        active = [f"harness:active-{i:04d}" for i in range(6)]
        sessions = [{"id": aid, "source": "harness"} for aid in active]
        # Seed 200 stale + 5 active ids (empty scan is fail-safe: nothing dropped).
        s._set_threads_archived(stale + active[:5], True, sessions=[])
        self.assertEqual(len(self._read_cfg()["archived_ids"]), 205)
        # Archiving the 6th active run GCs the stale ids against the live snapshot.
        s._set_thread_archived(active[5], True, sessions=sessions)
        ids = self._read_cfg()["archived_ids"]
        self.assertEqual(len(ids), 6)
        self.assertEqual(sorted(ids), sorted(active))

    def test_alias_ids_canonicalized_without_duplicates(self):
        s = self.server
        alias1 = "antigravity:conv-uuid-1"
        alias2 = "claude:sid-uuid-2"
        sessions = [
            {"id": "harness:live-1", "source": "harness", "agy_conversation_id": "conv-uuid-1"},
            {"id": "harness:live-2", "source": "harness", "alias_ids": ["claude:sid-uuid-2"]},
        ]
        res = s._gc_archived_ids([alias1, alias2, alias1], sessions=sessions, now_ts=time.time())
        self.assertEqual(res, ["harness:live-1", "harness:live-2"])
        # Same canonicalization through the archive write path.
        s._set_threads_archived([alias1, alias2], True, sessions=[])
        s._set_thread_archived("harness:live-1", True, sessions=sessions)
        ids = self._read_cfg()["archived_ids"]
        self.assertEqual(sorted(ids), ["harness:live-1", "harness:live-2"])

    def test_brand_new_session_race(self):
        s = self.server
        now = time.time()
        # Case A: a real meta on disk that the session scan missed must be kept.
        ondisk_run = "20250101-000000-ondisk"
        (self.runs_dir / f"{ondisk_run}.meta.json").write_text(
            json.dumps({"run_id": ondisk_run, "status": "done"}), encoding="utf-8"
        )
        sessions = [{"id": "harness:some-live", "source": "harness"}]
        res = s._gc_archived_ids([f"harness:{ondisk_run}"], sessions=sessions, now_ts=now)
        self.assertEqual(res, [f"harness:{ondisk_run}"])
        # Case B: a timestamp inside the grace window is kept; one outside is dropped.
        fmt = "%Y%m%d-%H%M%S"
        fresh = "harness:" + datetime.datetime.fromtimestamp(now - 60, tz=datetime.timezone.utc).strftime(fmt) + "-fresh1"
        old = "harness:" + datetime.datetime.fromtimestamp(now - 600, tz=datetime.timezone.utc).strftime(fmt) + "-old1"
        res2 = s._gc_archived_ids([fresh, old], sessions=sessions, now_ts=now)
        self.assertEqual(res2, [fresh])

    def test_empty_scan_never_wipes_archive(self):
        s = self.server
        existing = ["harness:20200101-000000-old", "claude:sess-1", "antigravity:conv-9"]
        self.assertEqual(s._gc_archived_ids(existing, sessions=[]), existing)

    def test_partial_source_scan_protection(self):
        s = self.server
        now = time.time()
        # A harness-only scan must not touch claude:/antigravity: archive entries.
        sessions_h = [{"id": "harness:only-1", "source": "harness"}]
        archived = ["claude:stale-1", "antigravity:stale-2", "harness:20200101-000000-gone"]
        res = s._gc_archived_ids(archived, sessions=sessions_h, now_ts=now)
        self.assertIn("claude:stale-1", res)
        self.assertIn("antigravity:stale-2", res)
        self.assertNotIn("harness:20200101-000000-gone", res)
        # With a live claude row present, a stale claude: id drops but the live one stays.
        sessions_c = sessions_h + [{"id": "claude:sess-live", "source": "claude", "session_id": "sess-live"}]
        res2 = s._gc_archived_ids(["claude:stale-1", "claude:sess-live"], sessions=sessions_c, now_ts=now)
        self.assertEqual(res2, ["claude:sess-live"])


_NODE_PROLOGUE = """
function makeState() {
  return {
    configLoaded: true,
    autoArchivePups: true,
    archivedIds: new Set(),
    pinnedIds: new Set(),
    manualUnarchivedIds: new Set(),
    activeId: null,
    prefOpSeq: 0,
    pendingArchiveOps: new Map(),
  };
}
let state = makeState();
let capturedBatch = null;
let batchCalls = 0;
function resetHarness() {
  state = makeState();
  capturedBatch = null;
  batchCalls = 0;
}
function syncThreadPrefsStorage() {}
function persistThreadsArchiveBatch(ids, wanted, seq) {
  batchCalls++;
  capturedBatch = { ids: Array.isArray(ids) ? ids.slice() : [], wanted: wanted, seq: seq };
  return true;
}
function row(id, role, status, extra) {
  const r = { id: id, role: role, status: status };
  if (extra) { Object.assign(r, extra); }
  return r;
}
let failures = 0;
function check(name, cond) {
  if (!cond) { failures++; console.error("FAIL: " + name); }
}
function finish() {
  if (failures > 0) { console.error("HARNESS_FAILED"); process.exit(1); }
  console.log("HARNESS_OK");
}
"""


class TestFailedPupAutoArchiveUI(unittest.TestCase):
    """wp-4wo: failed/error pup+reviewer threads auto-archive; every guard still holds."""

    INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="wp4wo-ui-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.tmp_path = pathlib.Path(tmp)

    def _node(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not on PATH")
        return node

    def _inline_js(self):
        text = self.INDEX_HTML.read_text(encoding="utf-8")
        return "\n".join(re.findall(r"<script>(.*?)</script>", text, re.S))

    @staticmethod
    def _function_body(js, name):
        m = re.search(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", js)
        if m is None:
            return None
        start = m.end() - 1
        depth = 0
        i = start
        in_str = None
        while i < len(js):
            ch = js[i]
            if in_str:
                if ch == "\\":
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
            elif ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "/" and i + 1 < len(js) and js[i + 1] == "/":
                while i < len(js) and js[i] != "\n":
                    i += 1
                continue
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    # Return the full declaration (signature + body), not just the braces.
                    return js[m.start():i + 1]
            i += 1
        return None

    def _run_harness(self, scenario_js):
        node = self._node()
        js = self._inline_js()
        self.assertTrue(js.strip(), "no inline <script> found in index.html")
        bodies = []
        for fname in ("normalizeRole", "isThreadArchived", "isThreadPinned", "maybeAutoArchivePups"):
            body = self._function_body(js, fname)
            self.assertIsNotNone(body, f"function {fname} not found in index.html")
            bodies.append(body)
        script = "\n".join([_NODE_PROLOGUE] + bodies + [scenario_js, "finish();"])
        js_path = self.tmp_path / "harness.js"
        with open(js_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(script)
        proc = subprocess.run([node, str(js_path)], capture_output=True, text=True, timeout=120)
        self.assertEqual(
            proc.returncode, 0,
            f"node harness failed:\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}",
        )
        self.assertIn("HARNESS_OK", proc.stdout)

    def test_index_html_no_bom_and_lf_only(self):
        raw = self.INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not carry a UTF-8 BOM")
        self.assertNotIn(b"\r", raw, "index.html must use LF line endings only")

    def test_inline_script_passes_node_check(self):
        node = self._node()
        js = self._inline_js()
        self.assertTrue(js.strip(), "no inline <script> found in index.html")
        js_path = self.tmp_path / "check_index.js"
        with open(js_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(js)
        proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_terminal_status_includes_failed_and_error(self):
        js = self._inline_js()
        body = self._function_body(js, "maybeAutoArchivePups")
        self.assertIsNotNone(body, "maybeAutoArchivePups not found in index.html")
        self.assertIn('st === "failed"', body)
        self.assertIn('st === "error"', body)

    def test_failed_and_error_pups_archived_in_single_batch(self):
        scenario = """
resetHarness();
const s1 = [
  row("harness:p1", "pup", "done"),
  row("harness:p2", "pup", "failed"),
  row("harness:p3", "pup", "error"),
  row("harness:r1", "reviewer", "failed"),
  row("harness:r2", "reviewer", "error"),
  row("harness:p4", "pup", "stopped"),
  row("harness:p5", "pup", "partial"),
];
const changed = maybeAutoArchivePups(s1);
check("returns true", changed === true);
check("single batch", batchCalls === 1);
check("all seven archived", capturedBatch && capturedBatch.ids.length === 7);
for (const id of ["harness:p1", "harness:p2", "harness:p3", "harness:r1", "harness:r2", "harness:p4", "harness:p5"]) {
  check("archived " + id, capturedBatch && capturedBatch.ids.indexOf(id) !== -1);
}
check("wanted flag true", capturedBatch && capturedBatch.wanted === true);
"""
        self._run_harness(scenario)

    def test_guards_still_hold_for_failed_and_error(self):
        scenario = """
resetHarness();
state.activeId = "harness:g1";
state.pinnedIds.add("harness:g2");
state.manualUnarchivedIds.add("harness:g3");
state.manualUnarchivedIds.add("claude:al-4");
const gs = [
  row("harness:g1", "pup", "failed"),
  row("harness:g2", "pup", "error"),
  row("harness:g3", "pup", "failed"),
  row("harness:g4", "pup", "error", { alias_ids: ["claude:al-4"] }),
  row("harness:g5", "pup", "failed", { pending_approval_count: 1 }),
  row("harness:g6", "pup", "error", { pending_approvals: [{ id: "pa-1" }] }),
  row("harness:g7", "pup", "failed"),
];
const changed = maybeAutoArchivePups(gs);
check("returns true for the clean one", changed === true);
check("only the clean failed pup archived",
  capturedBatch && capturedBatch.ids.length === 1 && capturedBatch.ids[0] === "harness:g7");
const guarded = ["harness:g1", "harness:g2", "harness:g3", "harness:g4", "harness:g5", "harness:g6"];
for (const id of guarded) {
  check("guard holds for " + id, !capturedBatch || capturedBatch.ids.indexOf(id) === -1);
  check("not archived locally: " + id, !state.archivedIds.has(id));
}
"""
        self._run_harness(scenario)

    def test_beta_and_alpha_never_auto_archived(self):
        scenario = """
resetHarness();
const leads = [
  row("harness:b1", "beta", "failed"),
  row("harness:a1", "alpha", "error"),
  row("harness:b2", "manager", "error"),
  row("harness:a2", "wolfe", "failed"),
];
const changed = maybeAutoArchivePups(leads);
check("no batch for leads", changed === false && batchCalls === 0);
check("nothing archived for leads", state.archivedIds.size === 0);
resetHarness();
const mixed = [row("harness:b3", "beta", "failed"), row("harness:p9", "pup", "error")];
const changed2 = maybeAutoArchivePups(mixed);
check("mixed: only pup archived",
  changed2 === true && capturedBatch && capturedBatch.ids.length === 1 && capturedBatch.ids[0] === "harness:p9");
check("mixed: beta untouched", !state.archivedIds.has("harness:b3"));
"""
        self._run_harness(scenario)


class TestGhostRunningReconciliation(_Wp4woTestCase):
    """wp-4wo: a run with terminal evidence is never reported as running/stopped."""

    def _write_run(self, run_id, *, status="running", pid=None, exit_code=None, usage=None,
                   finished_at=None, events=(), extra=None):
        s = self.server
        now_iso = s._iso(s._utcnow())
        meta = {"run_id": run_id, "status": status, "started_at": now_iso, "updated_at": now_iso}
        if pid is not None:
            meta["pid"] = pid
        if exit_code is not None:
            meta["exit_code"] = exit_code
        if usage is not None:
            meta["usage"] = usage
        if finished_at:
            meta["finished_at"] = finished_at
        if extra:
            meta.update(extra)
        meta_path = self.runs_dir / f"{run_id}.meta.json"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        events_path = self.runs_dir / f"{run_id}.events.jsonl"
        lines = [json.dumps(e) for e in events]
        with open(events_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(("\n".join(lines) + "\n") if lines else "")
        return meta, meta_path, events_path

    def test_ghost_done_when_pid_missing_and_success_evidence(self):
        s = self.server
        meta, _, _ = self._write_run(
            "ghost-done", status="running", pid=None, exit_code=0,
            usage={"subtype": "success", "is_error": False},
        )
        entry = s._enrich_harness_entry(meta, "ghost-done")
        self.assertEqual(entry["status"], "done")
        self.assertFalse(entry["can_stop"])

    def test_ghost_done_when_pid_mocked_alive_with_success_evidence(self):
        s = self.server
        meta, _, _ = self._write_run(
            "ghost-alive", status="running", pid=424242, exit_code=0,
            usage={"subtype": "success", "is_error": False},
        )
        with mock.patch.object(s, "_pid_alive", lambda pid: True):
            entry = s._enrich_harness_entry(meta, "ghost-alive")
        self.assertEqual(entry["status"], "done")
        self.assertFalse(entry["can_stop"])

    def test_error_evidence_maps_to_error(self):
        s = self.server
        cases = (("dead", None), ("alive", 424242))
        for suffix, pid in cases:
            run_id = f"ghost-err-{suffix}"
            meta, _, _ = self._write_run(
                run_id, status="running", pid=pid, exit_code=1,
                usage={"subtype": "error", "is_error": True},
            )
            if pid is None:
                entry = s._enrich_harness_entry(meta, run_id)
            else:
                with mock.patch.object(s, "_pid_alive", lambda p: True):
                    entry = s._enrich_harness_entry(meta, run_id)
            self.assertEqual(entry["status"], "error", run_id)
            self.assertFalse(entry["can_stop"])

    def test_result_event_decides_without_meta_evidence(self):
        s = self.server
        cases = (
            ("ev-ok", [{"type": "result", "subtype": "success", "is_error": False}], "done"),
            ("ev-err", [{"type": "result", "subtype": "error", "is_error": True}], "error"),
            ("ev-flag", [{"type": "result", "subtype": "success", "is_error": True}], "error"),
        )
        for suffix, events, expected in cases:
            run_id = f"ghost-{suffix}"
            _, meta_path, events_path = self._write_run(run_id, status="running", pid=None, events=events)
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(s._reconcile_harness_status(raw, events_path), expected, run_id)

    def test_no_evidence_dead_pid_is_stopped(self):
        s = self.server
        meta, _, _ = self._write_run("ghost-bare", status="running", pid=None)
        self.assertEqual(s._reconcile_harness_status(meta), "stopped")
        entry = s._enrich_harness_entry(meta, "ghost-bare")
        self.assertEqual(entry["status"], "stopped")

    def test_genuine_running_followup_stays_running(self):
        s = self.server
        events = [
            {"type": "result", "subtype": "success", "is_error": False},
            {"type": "harness_user", "text": "second turn prompt"},
        ]
        meta, _, _ = self._write_run("ghost-followup", status="running", pid=424242, events=events)
        with mock.patch.object(s, "_pid_alive", lambda p: True):
            entry = s._enrich_harness_entry(meta, "ghost-followup")
            busy = s._is_session_busy("harness:ghost-followup")
        self.assertEqual(entry["status"], "running")
        self.assertTrue(entry["can_stop"])
        self.assertTrue(busy)

    def test_is_session_busy_false_for_ghost_finished_run(self):
        s = self.server
        self._write_run(
            "ghost-busy", status="running", pid=424242, exit_code=0,
            usage={"subtype": "success", "is_error": False},
        )
        with mock.patch.object(s, "_pid_alive", lambda p: True):
            self.assertFalse(s._is_session_busy("harness:ghost-busy"))
        with mock.patch.object(s, "_pid_alive", lambda p: False):
            self.assertFalse(s._is_session_busy("harness:ghost-busy"))

    def test_scan_heals_ghost_to_done_preserving_finished_at(self):
        s = self.server
        kept_iso = "2026-12-19T09:30:00.000Z"
        old_updated = "2020-01-01T00:00:00.000Z"
        _, meta_path, _ = self._write_run(
            "heal-ghost", status="running", pid=None, exit_code=0,
            usage={"subtype": "success", "is_error": False},
            finished_at=kept_iso, extra={"updated_at": old_updated},
        )
        s._scan_child_completions_and_drain_once()
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["status"], "done")
        self.assertNotEqual(raw["status"], "stopped")
        self.assertEqual(raw["finished_at"], kept_iso)
        self.assertNotEqual(raw.get("updated_at"), old_updated)

    def test_scan_leaves_bare_stopped_ghost_unwatched(self):
        s = self.server
        _, meta_path, _ = self._write_run("heal-bare", status="running", pid=None)
        s._scan_child_completions_and_drain_once()
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        # A bare "stopped" with no evidence and no watcher keeps the old rule: untouched.
        self.assertEqual(raw["status"], "running")

    def test_cold_redispatch_ignores_prior_result_until_new_turn_event(self):
        s = self.server
        now = time.time()
        dispatch_iso = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")
        events = [{"type": "result", "subtype": "success", "is_error": False}]
        _, meta_path, events_path = self._write_run(
            "cold-redispatch",
            status="running",
            pid=424242,
            exit_code=None,
            usage={"subtype": "success", "is_error": False},
            finished_at=None,
            events=events,
            extra={
                "turn_started_at": dispatch_iso,
                "updated_at": dispatch_iso,
                "notify_armed": True,
            },
        )
        # Turn 1's events.jsonl was last modified 30s before Turn 2's cold dispatch.
        prior_mtime = now - 30.0
        os.utime(events_path, (prior_mtime, prior_mtime))
        with s._HARNESS_FILE_CACHE_LOCK:
            s._harness_last_result_cache.clear()
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        with mock.patch.object(s, "_pid_alive", lambda p: True), \
             mock.patch.object(s, "_maybe_notify_parent_on_child_done") as m_notify:
            self.assertEqual(s._reconcile_harness_status(raw, events_path, now_ts=now + 0.5), "running")
            self.assertEqual(s._enrich_harness_entry(raw, "cold-redispatch")["status"], "running")
            self.assertTrue(s._is_session_busy("harness:cold-redispatch"))
            s._scan_child_completions_and_drain_once()
            m_notify.assert_not_called()
        disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_meta["status"], "running")

        # Once Turn 2 actually writes a fresh result event after turn_started_at,
        # reconciliation recognizes it as terminal after the settle window.
        new_mtime = now + 2.0
        os.utime(events_path, (new_mtime, new_mtime))
        with s._HARNESS_FILE_CACHE_LOCK:
            s._harness_last_result_cache.clear()
        with mock.patch.object(s, "_pid_alive", lambda p: True):
            self.assertEqual(s._reconcile_harness_status(raw, events_path, now_ts=new_mtime + 6.0), "done")


class TestWorkloadGuardGhostAndFastBurn(_Wp4woTestCase):
    """wp-4wo: ghosts do not count toward the guard; fast_burn splits Claude vs paid API."""

    def _guard(self, sessions, spend_guard=None, now=None):
        s = self.server
        return s._compute_workload_guard(
            cfg={},
            sessions=sessions,
            tasks_payload={"tasks": []},
            spend_guard=spend_guard or {
                "daily_claude_usd": 0.0,
                "peak_pct": 0.0,
                "effective_low_spend": False,
            },
            now_epoch=now if now is not None else time.time(),
        )

    @staticmethod
    def _iso_ts(epoch):
        return datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_ghost_session_not_counted_as_running(self):
        now = time.time()
        ghost = {
            "id": "harness:wg-ghost", "status": "running", "exit_code": 0,
            "usage": {"subtype": "success", "is_error": False}, "model": "claude-opus",
            "role": "pup", "updated_at": self._iso_ts(now - 1800),
        }
        res = self._guard([ghost], now=now)
        self.assertEqual(res["counts"]["running_agents"], 0)
        self.assertEqual(res["counts"]["running_claude"], 0)
        self.assertEqual(res["level"], "ok")

    def test_idle_history_and_daily_pace_do_not_trip_fast_burn(self):
        now = time.time()
        sessions = [{
            "id": f"harness:wg-idle-{i}", "status": "done", "model": "claude-opus",
            "role": "pup", "started_at": self._iso_ts(now - 7200),
            "updated_at": self._iso_ts(now - 1800), "stats": {"est_cost_usd": 25.0},
        } for i in range(3)]
        sg = {"daily_claude_usd": 360.0, "peak_pct": 92.0, "effective_low_spend": False}
        res = self._guard(sessions, spend_guard=sg, now=now)
        self.assertEqual(res["counts"]["running_claude"], 0)
        self.assertEqual(res["counts"]["burn_rate_usd_hr"], 0.0)
        codes = [r["code"] for r in res["reasons"]]
        self.assertNotIn("fast_burn", codes)
        self.assertEqual(res["level"], "ok")

    def test_plan_and_local_threads_never_trip_fast_burn(self):
        now = time.time()
        sessions = [
            {
                "id": "antigravity:wg-plan", "status": "running", "model": "gemini-2.5-pro",
                "role": "pup", "billing_source": "subscription",
                "started_at": self._iso_ts(now - 7200), "updated_at": self._iso_ts(now - 1800),
                "stats": {"est_cost_usd": 50.0},
            },
            {
                "id": "harness:wg-local", "status": "running", "model": "local-vllm/qwen-32b",
                "role": "pup", "billing_source": "subscription",
                "started_at": self._iso_ts(now - 7200), "updated_at": self._iso_ts(now - 1800),
                "stats": {"est_cost_usd": 40.0},
            },
        ]
        res = self._guard(sessions, now=now)
        self.assertEqual(res["counts"]["running_claude"], 0)
        self.assertEqual(res["counts"]["burn_rate_usd_hr"], 0.0)
        codes = [r["code"] for r in res["reasons"]]
        self.assertNotIn("fast_burn", codes)
        self.assertEqual(res["level"], "ok")

    def test_fast_burn_with_live_claude_thread(self):
        now = time.time()
        live = {
            "id": "harness:wg-claude-1", "status": "running", "model": "claude-opus",
            "role": "pup", "started_at": self._iso_ts(now - 7200),
            "updated_at": self._iso_ts(now - 60), "stats": {"est_cost_usd": 9.0},
        }
        res = self._guard([live], now=now)
        self.assertEqual(res["counts"]["running_claude"], 1)
        self.assertTrue(res["overloaded"])
        fb = [r for r in res["reasons"] if r["code"] == "fast_burn"]
        self.assertEqual(len(fb), 1)
        msg = fb[0]["message"]
        self.assertIn("concurrent Claude threads", msg)
        self.assertIn("$9.00/hr", msg)
        self.assertNotIn("paid API", msg)

    def test_fast_burn_quota_pressure_with_three_claude_threads(self):
        now = time.time()
        sessions = [{
            "id": f"harness:wg-c{i}", "status": "running", "model": "claude-sonnet",
            "role": "pup", "started_at": self._iso_ts(now - 7200),
            "updated_at": self._iso_ts(now - 120), "stats": {"est_cost_usd": 1.0},
        } for i in range(3)]
        sg = {"daily_claude_usd": 0.0, "peak_pct": 80.0, "effective_low_spend": False}
        res = self._guard(sessions, spend_guard=sg, now=now)
        self.assertEqual(res["counts"]["running_claude"], 3)
        fb = [r for r in res["reasons"] if r["code"] == "fast_burn"]
        self.assertEqual(len(fb), 1)
        self.assertIn("3 concurrent Claude threads", fb[0]["message"])
        self.assertIn("80% quota", fb[0]["message"])

    def test_fast_burn_paid_non_claude_api_thread(self):
        now = time.time()
        api = {
            "id": "harness:wg-api-1", "status": "running", "model": "openrouter/some-model",
            "role": "pup", "billing_source": "openrouter_api", "provider_id": "openrouter",
            "started_at": self._iso_ts(now - 7200), "updated_at": self._iso_ts(now - 120),
            "stats": {"est_cost_usd": 15.0},
        }
        res = self._guard([api], now=now)
        self.assertEqual(res["counts"]["running_claude"], 0)
        fb = [r for r in res["reasons"] if r["code"] == "fast_burn"]
        self.assertEqual(len(fb), 1)
        msg = fb[0]["message"]
        self.assertIn("concurrent paid API threads", msg)
        self.assertIn("$15.00/hr", msg)
        self.assertNotIn("Claude threads", msg)


class TestSymbolBasics(_Wp4woTestCase):
    """Direct checks on the smaller wp-4wo symbols."""

    def test_clean_archived_ids_keeps_over_500(self):
        s = self.server
        raw = [f"harness:id-{i:05d}" for i in range(600)]
        cleaned = s._clean_archived_ids(raw)
        self.assertEqual(len(cleaned), 600)
        self.assertEqual(cleaned[0], raw[0])
        self.assertEqual(cleaned[-1], raw[-1])
        self.assertEqual(s._clean_archived_ids(None), [])

    def test_harness_last_turn_result_shapes(self):
        s = self.server
        self.assertEqual(s._harness_last_turn_result(None), (None, False, None))
        missing = self.tmp_path / "missing.events.jsonl"
        self.assertEqual(s._harness_last_turn_result(missing), (None, False, None))
        empty = self.tmp_path / "empty.events.jsonl"
        empty.write_text("", encoding="utf-8")
        self.assertEqual(s._harness_last_turn_result(empty), (None, False, None))
        ok = self.tmp_path / "ok.events.jsonl"
        with open(ok, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"type": "result", "subtype": "success", "is_error": False}) + "\n")
        ev, open_turn, mtime = s._harness_last_turn_result(ok)
        self.assertEqual(ev, {"subtype": "success", "is_error": False})
        self.assertFalse(open_turn)
        self.assertIsInstance(mtime, float)
        # A new user prompt after the result reopens the turn.
        with open(ok, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"type": "harness_user", "text": "again"}) + "\n")
        ev2, open_turn2, _ = s._harness_last_turn_result(ok)
        self.assertIsNone(ev2)
        self.assertTrue(open_turn2)

    def test_reconcile_passthrough_and_warm_busy(self):
        s = self.server
        self.assertEqual(s._reconcile_harness_status({"status": "done"}), "done")
        self.assertEqual(
            s._reconcile_harness_status({"status": "running"}, warm_info={"busy": True}),
            "running",
        )

    def test_is_session_actively_running_ghost_filter(self):
        s = self.server
        self.assertTrue(s._is_session_actively_running({"status": "running", "model": "claude-opus"}))
        self.assertFalse(s._is_session_actively_running({
            "status": "running", "exit_code": 0,
            "usage": {"subtype": "success", "is_error": False},
        }))
        self.assertFalse(s._is_session_actively_running({"status": "running", "finished_at": "2026-12-19T00:00:00.000Z"}))
        self.assertFalse(s._is_session_actively_running({"status": "done"}))
        self.assertFalse(s._is_session_actively_running(None))


if __name__ == "__main__":
    unittest.main()
