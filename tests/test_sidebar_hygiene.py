"""Hermetic tests for the sidebar-hygiene feature.

Covers the sidebar-hygiene changes in ``packages/wolfeden/server.py`` and
``packages/wolfeden/index.html`` (spec §3, "Required Test Cases"):

  * ``TestCascadeArchiveBackend`` -- cascade archive/unarchive in
    ``_set_thread_archived`` plus the ``/api/sessions/<id>/archive`` endpoint:
    single-write/single-publish cascades, the cycle guard, running/queued,
    warm-pool, approval and pin skip guards, the ``cascade=false`` opt-out and
    its validation, unarchive-never-cascades, and per-child project fencing
    for agent callers (zero ID leakage).
  * ``TestSidebarHygieneUI`` -- index.html file hygiene (no BOM, LF, node
    --check) plus Node runtime tests for ``maybeAutoArchivePups``,
    ``toggleArchive`` cascade flags, ``collectCascadeArchiveDescendants``
    optimistic skipping, ``openRowMenu`` "Move under..." / ``isLeadSeat``
    (including Alpha sessions with ``alias_ids``), ``reparentThread``, the SSE
    "sessions" listener, and the archived-parent badge guard.
  * ``TestThreadReparenting`` -- the ``/api/sessions/<id>/parent`` endpoint:
    happy path (meta persistence, sidebar rescan, SSE publish, child-done
    callback routing), detach vs fallback re-attachment, validation and cycle
    guards, and the full authorization matrix (human, Den Lead incl.
    human_only projects, alpha, pup, unauthenticated, cross-project fencing).

Conventions: ``install_test_sandbox()`` runs before ``server`` is imported;
every temp dir and monkeypatched global (``DEMO_MODE``, ``RUNS_DIR``, ...) is
restored via ``mock.patch`` / ``addCleanup``. Nothing here touches the live
``~/.claude``, ``~/.wolfepack`` or ``.env``. Node-dependent tests skip when
``node`` is not on PATH.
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
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

import projects as _projects
import providers as _providers
import server as _server

INDEX_HTML = WOLFEDEN_DIR / "index.html"


def _encode_seg(tid):
    """URL-encode a thread id the way the browser does for /api/sessions/<id>/... paths."""
    return urllib.parse.quote(tid, safe="")


class _FakeHandler(_server.WolfeDenHandler):
    """Records ``_json()`` payloads; no socket and no real handler init."""

    def __init__(self, headers=None):
        self.headers = dict(headers or {})
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((int(status), payload))

    @property
    def last(self):
        return self.responses[-1] if self.responses else (None, None)


def _write_harness_meta(runs_dir, run_id, *, role="pup", status="done", cwd="",
                        project_id="", parent_id=None, parent_session_id=None,
                        parent_detached=None, session_id=None, label=None, extra=None):
    """Write a realistic ``<run_id>.meta.json`` (+ empty events file) into runs_dir."""
    meta = {
        "run_id": run_id,
        "label": label or ("Test " + run_id),
        "role": role,
        "model": "claude-sonnet",
        "cwd": str(cwd or ""),
        "status": status,
        "started_at": "2026-12-18T05:00:00Z",
        "updated_at": "2026-12-18T05:05:00Z",
    }
    if status != "running":
        meta["finished_at"] = "2026-12-18T05:06:00Z"
    if session_id:
        meta["session_id"] = session_id
    if project_id:
        meta["project_id"] = project_id
    if parent_id is not None:
        meta["parent_id"] = parent_id
    if parent_session_id is not None:
        meta["parent_session_id"] = parent_session_id
    if parent_detached is not None:
        meta["parent_detached"] = parent_detached
    if extra:
        meta.update(extra)
    (runs_dir / ("%s.meta.json" % run_id)).write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    (runs_dir / ("%s.events.jsonl" % run_id)).write_text("", encoding="utf-8", newline="\n")
    return meta


def _session_row(sid, *, role="pup", status="done", parent_id=None, project_id="",
                 alias_ids=None, **extra):
    """A minimal sidebar session dict for the cascade walk (no enrichment needed)."""
    row = {
        "id": sid,
        "source": "harness",
        "role": role,
        "status": status,
        "parent_id": parent_id,
        "project_id": project_id,
    }
    if alias_ids:
        row["alias_ids"] = list(alias_ids)
    row.update(extra)
    return row


class _WolfeDenTestCase(unittest.TestCase):
    """Points every module-level piece of state the endpoints touch at a temp dir."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sidebar-hygiene-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.repo_a = self.tmp / "repo-a"
        (self.repo_a / ".git").mkdir(parents=True)
        self.repo_b = self.tmp / "repo-b"
        (self.repo_b / ".git").mkdir(parents=True)

        # Env overrides would win over the module constants below; drop them.
        for key in ("WOLFEPACK_RUNTIME_TOKENS_PATH", "WOLFEPACK_PROJECTS_DIR",
                    "WOLFEPACK_DEN_LEAD_PATH", "WOLFEPACK_BRIDGE_LOG_PATH"):
            if key in os.environ:
                old = os.environ[key]
                del os.environ[key]
                self.addCleanup(os.environ.__setitem__, key, old)

        self.cfg_path = self.tmp / "wolfeden.json"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        self.den_lead_path = self.tmp / "den-lead.json"
        self.profiles_path = self.tmp / "profiles.json"

        for patcher in (
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path),
            mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path),
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
            # Deterministic sidebar scan: harness meta files only, no claude/agy/git noise.
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]),
            mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s, *a, **k: s),
            mock.patch.object(_server, "_compute_spend_guard", return_value={}),
            mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, *a, **k: s),
            mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        _server._reset_runtime_tokens_cache()
        self.addCleanup(_server._reset_runtime_tokens_cache)
        _server._reset_parent_wake_state()
        self.addCleanup(_server._reset_parent_wake_state)
        self._invalidate()
        self.addCleanup(self._invalidate)

    def _invalidate(self):
        _server._invalidate_sessions_cache()

    def _seed_config(self, **updates):
        base = {"archived_ids": [], "pinned_ids": []}
        base.update(updates)
        _server._write_wolfeden_config(base)

    def _seed_meta(self, run_id, **kwargs):
        kwargs.setdefault("cwd", self.repo_a)
        _write_harness_meta(self.runs_dir, run_id, **kwargs)
        self._invalidate()

    def _read_meta(self, run_id):
        return json.loads((self.runs_dir / ("%s.meta.json" % run_id)).read_text(encoding="utf-8"))

    def _mk_project(self, name, slug, root):
        project, _state = _projects.create_project(
            {"name": name, "slug": slug, "root_cwd": str(root)})
        return project

    def _agent_headers(self, thread_id, *, project_id=None, tier=None, alpha_handle=None):
        token = _server._issue_thread_token(thread_id, project_id=project_id,
                                            tier=tier, alpha_handle=alpha_handle)
        return {"Authorization": "Bearer " + token}


# ---------------------------------------------------------------------------
# 1. Cascade archive backend
# ---------------------------------------------------------------------------


class TestCascadeArchiveBackend(_WolfeDenTestCase):

    def _counted_write_patch(self):
        """Wrap the real _write_wolfeden_config so every call is recorded."""
        real = _server._write_wolfeden_config
        calls = []

        def counting(updates):
            calls.append(dict(updates))
            return real(updates)

        return calls, mock.patch.object(_server, "_write_wolfeden_config", side_effect=counting)

    def test_cascade_archives_eligible_descendants_in_one_write_and_one_publish(self):
        sessions = [
            _session_row("harness:alpha-p", role="alpha"),
            _session_row("harness:beta-p", role="beta", parent_id="harness:alpha-p"),
            _session_row("harness:pup-done", parent_id="harness:beta-p", status="done"),
            _session_row("harness:pup-stopped", parent_id="harness:beta-p", status="stopped"),
            _session_row("harness:pup-partial", parent_id="harness:beta-p", status="partial"),
            _session_row("harness:rev-blocked", role="reviewer", parent_id="harness:beta-p",
                         status="blocked"),
        ]
        self._seed_config()
        calls, write_patch = self._counted_write_patch()
        with write_patch, mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            res = _server._set_thread_archived("harness:beta-p", True, sessions=sessions)

        # The whole cascade is ONE atomic config write and ONE "prefs" publish.
        self.assertEqual(len(calls), 1, "expected exactly one _write_wolfeden_config call")
        self.assertEqual(pub.call_count, 1, "expected exactly one SSE publish")
        self.assertEqual(pub.call_args[0][0], "prefs")
        self.assertEqual(pub.call_args[0][1].get("prefs_version"), res["prefs_version"])

        expected_cascaded = {"harness:pup-done", "harness:pup-stopped",
                             "harness:pup-partial", "harness:rev-blocked"}
        self.assertEqual(set(res["cascaded_ids"]), expected_cascaded)
        self.assertEqual(res["skipped_running_ids"], [])
        self.assertEqual(res["skipped_pinned_ids"], [])
        self.assertEqual(res["skipped_approval_ids"], [])
        self.assertIn("harness:beta-p", res["archived_ids"])
        for cid in expected_cascaded:
            self.assertIn(cid, res["archived_ids"])
        # The archived set was persisted, not just returned.
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertIn("harness:beta-p", cfg["archived_ids"])
        self.assertTrue(expected_cascaded.issubset(set(cfg["archived_ids"])))

    def test_cascade_walks_multiple_levels_alpha_beta_pup(self):
        sessions = [
            _session_row("harness:alpha-ml", role="alpha"),
            _session_row("harness:beta-ml", role="beta", parent_id="harness:alpha-ml"),
            _session_row("harness:pup-ml", parent_id="harness:beta-ml"),
            _session_row("harness:pup-ml2", parent_id="harness:pup-ml"),
        ]
        self._seed_config()
        calls, write_patch = self._counted_write_patch()
        with write_patch, mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            res = _server._set_thread_archived("harness:alpha-ml", True, sessions=sessions)

        self.assertEqual(len(calls), 1)
        self.assertEqual(pub.call_count, 1)
        self.assertEqual(set(res["cascaded_ids"]),
                         {"harness:beta-ml", "harness:pup-ml", "harness:pup-ml2"})
        self.assertIn("harness:alpha-ml", res["archived_ids"])
        self.assertNotIn("harness:alpha-ml", res["cascaded_ids"])

    def test_cycle_in_parent_chain_terminates(self):
        # A <-> B mutual cycle plus C under B: the visited-set guard must end the
        # walk. Run it on a thread so a regression fails fast instead of hanging.
        sessions = [
            _session_row("harness:cyc-a", role="beta", parent_id="harness:cyc-b"),
            _session_row("harness:cyc-b", parent_id="harness:cyc-a"),
            _session_row("harness:cyc-c", parent_id="harness:cyc-b"),
        ]
        self._seed_config()
        out = {}

        def run():
            out["res"] = _server._set_thread_archived("harness:cyc-a", True, sessions=sessions)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=15)
        self.assertFalse(worker.is_alive(), "cascade walk did not terminate (cycle guard broken)")
        res = out.get("res")
        self.assertIsNotNone(res)
        self.assertEqual(sorted(res["cascaded_ids"]), ["harness:cyc-b", "harness:cyc-c"])
        self.assertNotIn("harness:cyc-a", res["cascaded_ids"])
        self.assertIn("harness:cyc-a", res["archived_ids"])

    def test_running_queued_and_warm_busy_children_are_skipped(self):
        sessions = [
            _session_row("harness:sp-p", role="beta"),
            _session_row("harness:sp-run", parent_id="harness:sp-p", status="running"),
            _session_row("harness:sp-queue", parent_id="harness:sp-p", status="queued"),
            _session_row("harness:sp-warm", parent_id="harness:sp-p", status="done"),
            _session_row("harness:sp-ok", parent_id="harness:sp-p", status="done"),
        ]
        self._seed_config()
        with mock.patch.object(_server._WARM_POOL, "is_busy",
                               side_effect=lambda key: "warm" in str(key)):
            res = _server._set_thread_archived("harness:sp-p", True, sessions=sessions)

        self.assertEqual(sorted(res["skipped_running_ids"]),
                         ["harness:sp-queue", "harness:sp-run", "harness:sp-warm"])
        self.assertEqual(res["cascaded_ids"], ["harness:sp-ok"])
        for cid in ("harness:sp-run", "harness:sp-queue", "harness:sp-warm"):
            self.assertNotIn(cid, res["archived_ids"])
        self.assertIn("harness:sp-ok", res["archived_ids"])
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("harness:sp-run", cfg["archived_ids"])
        self.assertIn("harness:sp-ok", cfg["archived_ids"])

    def test_pending_approval_children_are_skipped(self):
        sessions = [
            _session_row("harness:sap-p", role="beta"),
            _session_row("harness:sap-count", parent_id="harness:sap-p",
                         pending_approval_count=2),
            _session_row("harness:sap-list", parent_id="harness:sap-p",
                         pending_approvals=[{"id": "a1"}]),
            _session_row("harness:sap-live", parent_id="harness:sap-p"),
            _session_row("harness:sap-ok", parent_id="harness:sap-p"),
        ]
        self._seed_config()

        def fake_list(key):
            return [{"id": "live-approval"}] if "sap-live" in str(key) else []

        with mock.patch.object(_server._APPROVALS, "list_for_session", side_effect=fake_list):
            res = _server._set_thread_archived("harness:sap-p", True, sessions=sessions)

        self.assertEqual(sorted(res["skipped_approval_ids"]),
                         ["harness:sap-count", "harness:sap-list", "harness:sap-live"])
        self.assertEqual(res["cascaded_ids"], ["harness:sap-ok"])
        for cid in ("harness:sap-count", "harness:sap-list", "harness:sap-live"):
            self.assertNotIn(cid, res["archived_ids"])
            self.assertNotIn(cid, res["cascaded_ids"])
        self.assertIn("harness:sap-ok", res["archived_ids"])

    def test_pinned_child_skipped_and_pinned_parent_unpinned(self):
        self._seed_config(pinned_ids=["harness:sp2-child", "harness:sp2-p"])
        sessions = [
            _session_row("harness:sp2-p", role="beta"),
            _session_row("harness:sp2-child", parent_id="harness:sp2-p"),
            _session_row("harness:sp2-ok", parent_id="harness:sp2-p"),
        ]
        res = _server._set_thread_archived("harness:sp2-p", True, sessions=sessions)

        # An explicitly archived pinned parent is unpinned and archived.
        self.assertIn("harness:sp2-p", res["archived_ids"])
        self.assertNotIn("harness:sp2-p", res["pinned_ids"])
        self.assertFalse(res["pinned"])
        # A pinned child is skipped, stays pinned, and is never archived.
        self.assertEqual(res["skipped_pinned_ids"], ["harness:sp2-child"])
        self.assertIn("harness:sp2-child", res["pinned_ids"])
        self.assertNotIn("harness:sp2-child", res["archived_ids"])
        self.assertEqual(res["cascaded_ids"], ["harness:sp2-ok"])
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertIn("harness:sp2-child", cfg["pinned_ids"])
        self.assertNotIn("harness:sp2-child", cfg["archived_ids"])
        self.assertNotIn("harness:sp2-p", cfg["pinned_ids"])

    def test_endpoint_cascade_false_archives_only_parent(self):
        graph = [
            _session_row("harness:ep-p", role="beta"),
            _session_row("harness:ep-c1", parent_id="harness:ep-p"),
            _session_row("harness:ep-c2", parent_id="harness:ep-c1"),
        ]
        h = _FakeHandler()
        with mock.patch.object(_server, "_list_sessions", return_value=graph):
            h._post_session_archive(_encode_seg("harness:ep-p"),
                                    {"archived": True, "cascade": False})
        st, body = h.last
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["cascaded_ids"], [])
        self.assertEqual(body["archived_ids"], ["harness:ep-p"])
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["archived_ids"], ["harness:ep-p"])

    def test_endpoint_archive_defaults_to_cascade_true(self):
        graph = [
            _session_row("harness:ed-p", role="beta"),
            _session_row("harness:ed-c", parent_id="harness:ed-p"),
        ]
        h = _FakeHandler()
        with mock.patch.object(_server, "_list_sessions", return_value=graph):
            h._post_session_archive(_encode_seg("harness:ed-p"), {"archived": True})
        st, body = h.last
        self.assertEqual(st, 200, body)
        self.assertEqual(body["cascaded_ids"], ["harness:ed-c"])

    def test_endpoint_cascade_null_falls_back_to_default(self):
        graph = [
            _session_row("harness:en-p", role="beta"),
            _session_row("harness:en-c", parent_id="harness:en-p"),
        ]
        h = _FakeHandler()
        with mock.patch.object(_server, "_list_sessions", return_value=graph):
            h._post_session_archive(_encode_seg("harness:en-p"),
                                    {"archived": True, "cascade": None})
        st, body = h.last
        self.assertEqual(st, 200, body)
        self.assertEqual(body["cascaded_ids"], ["harness:en-c"])

    def test_endpoint_non_boolean_cascade_returns_400(self):
        for bad in ("yes", 1, 0, [], {"a": 1}, 2.5):
            h = _FakeHandler()
            h._post_session_archive(_encode_seg("harness:nb-p"),
                                    {"archived": True, "cascade": bad})
            st, body = h.last
            self.assertEqual(st, 400, (bad, body))
            self.assertIn("cascade must be a boolean", body.get("error", ""))
        # Nothing was written for the rejected payloads.
        self.assertFalse(self.cfg_path.exists()
                         and "harness:nb-p" in json.loads(
                             self.cfg_path.read_text(encoding="utf-8")).get("archived_ids", []))

    def test_unarchive_never_cascades(self):
        self._seed_config(archived_ids=["harness:ua-p", "harness:ua-c1", "harness:ua-c2"])
        sessions = [
            _session_row("harness:ua-p", role="beta"),
            _session_row("harness:ua-c1", parent_id="harness:ua-p"),
            _session_row("harness:ua-c2", parent_id="harness:ua-c1"),
        ]
        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            res = _server._set_thread_archived("harness:ua-p", False, sessions=sessions)
        self.assertEqual(pub.call_count, 1)
        self.assertEqual(res["cascaded_ids"], [])
        self.assertFalse(res["archived"])
        self.assertNotIn("harness:ua-p", res["archived_ids"])
        # Previously cascaded children stay archived.
        self.assertIn("harness:ua-c1", res["archived_ids"])
        self.assertIn("harness:ua-c2", res["archived_ids"])
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("harness:ua-p", cfg["archived_ids"])
        self.assertIn("harness:ua-c1", cfg["archived_ids"])
        self.assertIn("harness:ua-c2", cfg["archived_ids"])

    def test_agent_cascade_fences_cross_project_child_silently(self):
        # Real meta files let the endpoint's target check resolve projects.
        _write_harness_meta(self.runs_dir, "alpha-a", role="alpha",
                            cwd=self.repo_a, project_id="proj-a")
        _write_harness_meta(self.runs_dir, "beta-a", role="beta",
                            cwd=self.repo_a, project_id="proj-a",
                            parent_id="harness:alpha-a")
        self._invalidate()
        graph = [
            _session_row("harness:alpha-a", role="alpha", project_id="proj-a"),
            _session_row("harness:beta-a", role="beta", parent_id="harness:alpha-a",
                         project_id="proj-a"),
            _session_row("harness:pup-a1", parent_id="harness:beta-a", project_id="proj-a"),
            _session_row("harness:pup-b1", parent_id="harness:beta-a", project_id="proj-b"),
        ]
        headers = self._agent_headers("harness:alpha-a", project_id="proj-a", tier="alpha")
        h = _FakeHandler(headers=headers)
        self._seed_config()
        with mock.patch.object(_server, "_list_sessions", return_value=graph):
            h._post_session_archive(_encode_seg("harness:beta-a"), {"archived": True})
        st, body = h.last
        self.assertEqual(st, 200, body)
        self.assertEqual(body["cascaded_ids"], ["harness:pup-a1"])
        # Zero leakage: the fenced Project-B child appears in NO result list.
        for key in ("cascaded_ids", "skipped_running_ids",
                    "skipped_pinned_ids", "skipped_approval_ids", "archived_ids"):
            self.assertNotIn("harness:pup-b1", body[key], "leak in %s" % key)
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertIn("harness:beta-a", cfg["archived_ids"])
        self.assertIn("harness:pup-a1", cfg["archived_ids"])
        self.assertNotIn("harness:pup-b1", cfg["archived_ids"])

    def test_agent_archiving_cross_project_target_returns_403(self):
        _write_harness_meta(self.runs_dir, "pup-b2", cwd=self.repo_b, project_id="proj-b")
        self._invalidate()
        headers = self._agent_headers("harness:alpha-a3", project_id="proj-a", tier="alpha")
        h = _FakeHandler(headers=headers)
        h._post_session_archive(_encode_seg("harness:pup-b2"), {"archived": True})
        st, body = h.last
        self.assertEqual(st, 403, body)
        self.assertIn("cross_project_denied", json.dumps(body))


# ---------------------------------------------------------------------------
# 2. Sidebar hygiene UI (index.html)
# ---------------------------------------------------------------------------


def _extract_inline_js(text):
    return "\n".join(re.findall(r"<script>(.*?)</script>", text, re.S))


def _function_body(js, name):
    """Extract a full ``function name(...) { ... }`` body via brace counting."""
    m = re.search(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", js)
    if not m:
        return None
    start = m.end() - 1  # the "{"
    depth = 0
    for i in range(start, len(js)):
        ch = js[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return js[m.start():i + 1]
    return None


# Shared Node harness prologue: stubs for every global the extracted functions
# touch that is not itself under test. Function declarations hoist, so stubs and
# extracted code coexist; scenario bodies run last.
_HARNESS_BASE = r"""
var state;
var failures = [];
var capturedBatch = null;
var capturedPersist = null;
var fetchCalls = [];
var localStorage = { getItem: function () { return null; }, setItem: function () {} };
var MANUAL_UNARCHIVE_KEY = "wolfeden.manualUnarchived";
var PINS_LS_KEY = "wolfeden.pins";
var ARCHIVE_LS_KEY = "wolfeden.archived";
var PIN_SVG = "<svg></svg>";
var ARCHIVE_SVG = "<svg></svg>";
var window = { innerWidth: 1280, innerHeight: 900 };
var el = {
  rowActionMenu: {
    innerHTML: "",
    style: {},
    classList: { add: function () {}, remove: function () {} },
    offsetWidth: 156,
    offsetHeight: 110,
  },
};
function syncThreadPrefsStorage() {}
function renderSidebar() {}
function updateHeader() {}
function fetchSessions() { return Promise.resolve(); }
function closeRowMenu() {}
function esc(x) { return String(x == null ? "" : x); }
function displayTitleFor(s) { return (s && s.label) || (s && s.id) || "Session"; }
function sessionTs(x) { return (x && x.ts) || 0; }
function directProjectIdFor(s) { return (s && s.project_id) || ""; }
function effectiveProjectIdFor(s) { return (s && s.project_id) || ""; }
function projectById(pid) {
  var list = state.projects || [];
  for (var i = 0; i < list.length; i++) { if (list[i] && list[i].id === pid) return list[i]; }
  return null;
}
function persistThreadsArchiveBatch(ids, wanted, seq) {
  capturedBatch = { ids: ids.slice(), wanted: wanted, seq: seq };
}
function persistThreadArchive(id, wanted, aliasIds, seq, cascade, cascadedIds) {
  capturedPersist = {
    id: id, wanted: wanted, aliasIds: aliasIds, seq: seq,
    cascade: cascade, cascadedIds: (cascadedIds || []).slice(),
  };
}
function fetch(url, opts) {
  fetchCalls.push({ url: url, opts: opts });
  var body = JSON.parse(opts.body);
  return Promise.resolve({
    ok: true,
    status: 200,
    json: function () { return Promise.resolve({ ok: true, parent_id: body.parent_id }); },
  });
}
function makeState() {
  return {
    configLoaded: true,
    autoArchivePups: true,
    archivedIds: new Set(),
    pinnedIds: new Set(),
    manualUnarchivedIds: new Set(),
    activeId: null,
    activeMeta: null,
    prefOpSeq: 0,
    pendingArchiveOps: new Map(),
    pendingPinOps: new Map(),
    sessions: [],
    projects: [],
    threadProjects: {},
    customTitles: {},
  };
}
function check(cond, msg) { if (!cond) failures.push(msg); }
function finish() {
  if (failures.length) {
    console.log("FAILURES:\n- " + failures.join("\n- "));
    process.exit(1);
  }
  console.log("HARNESS_OK");
}
function row(id, role, status, extra) {
  var s = { id: id, source: "harness", role: role || "pup", status: status || "done" };
  if (extra) { for (var k in extra) s[k] = extra[k]; }
  return s;
}
function fakeAnchor() {
  return {
    classList: { add: function () {}, remove: function () {} },
    getBoundingClientRect: function () { return { left: 10, right: 110, top: 20, bottom: 40 }; },
  };
}
"""

_MAYBE_AUTO_ARCHIVE_BODY = r"""
// 1. Terminal-status pups and reviewers are auto-archived in one batch.
state = makeState();
state.sessions = [
  row("harness:p-done", "pup", "done"),
  row("harness:p-idle", "pup", "idle"),
  row("harness:p-stopped", "pup", "stopped"),
  row("harness:p-partial", "pup", "partial"),
  row("harness:r-done", "reviewer", "done"),
];
capturedBatch = null;
var r1 = maybeAutoArchivePups(state.sessions);
check(r1 === true, "terminal pups/reviewers should trigger archiving");
check(capturedBatch !== null, "batch persist was not called");
check(capturedBatch && capturedBatch.wanted === true, "batch wanted must be true");
check(capturedBatch && capturedBatch.ids.length === 5,
  "expected 5 archived ids, got " + JSON.stringify(capturedBatch && capturedBatch.ids));
["harness:p-done", "harness:p-idle", "harness:p-stopped", "harness:p-partial",
 "harness:r-done"].forEach(function (id) {
  check(state.archivedIds.has(id), "expected archived: " + id);
});

// 2. Blocked pup whose parent (present in the list) is archived.
state = makeState();
state.archivedIds.add("harness:parent-a");
state.sessions = [
  row("harness:parent-a", "beta", "done"),
  row("harness:p-blocked", "pup", "blocked", { parent_id: "harness:parent-a" }),
];
check(maybeAutoArchivePups(state.sessions) === true,
  "blocked pup with archived parent should archive");
check(state.archivedIds.has("harness:p-blocked"),
  "blocked pup (parent in list, archived) was not archived");

// 3. Blocked pup whose parent is archived but absent from the list
//    (parent id only in state.archivedIds).
state = makeState();
state.archivedIds.add("harness:gone-parent");
state.sessions = [
  row("harness:p-blocked2", "pup", "blocked", { parent_id: "harness:gone-parent" }),
];
check(maybeAutoArchivePups(state.sessions) === true,
  "blocked pup with archived-but-absent parent should archive");
check(state.archivedIds.has("harness:p-blocked2"),
  "blocked pup (parent only in archivedIds) was not archived");

// 4. Blocked pup whose parent is terminal (done/idle/stopped/error/failed).
["done", "idle", "stopped", "error", "failed"].forEach(function (pst, idx) {
  state = makeState();
  var pid = "harness:pterm-" + idx;
  state.sessions = [
    row(pid, "beta", pst),
    row("harness:pblock-" + idx, "pup", "blocked", { parent_id: pid }),
  ];
  maybeAutoArchivePups(state.sessions);
  check(state.archivedIds.has("harness:pblock-" + idx),
    "blocked pup with terminal parent (" + pst + ") was not archived");
});

// 5. Blocked pup whose parent is running: preserved.
state = makeState();
state.sessions = [
  row("harness:prun", "beta", "running"),
  row("harness:pkeep", "pup", "blocked", { parent_id: "harness:prun" }),
];
check(maybeAutoArchivePups(state.sessions) === false,
  "running parent must not trigger archiving");
check(!state.archivedIds.has("harness:pkeep"),
  "blocked pup with running parent must be preserved");

// 6. Blocked pup with no parent: preserved.
state = makeState();
state.sessions = [row("harness:porphan", "pup", "blocked", { parent_id: null })];
check(maybeAutoArchivePups(state.sessions) === false,
  "orphan blocked pup should be preserved");
check(!state.archivedIds.has("harness:porphan"),
  "blocked pup without parent must be preserved");

// 7. Guards: activeId, pinned, manualUnarchived (id + alias), pending approvals.
state = makeState();
state.activeId = "harness:p-active";
state.pinnedIds.add("harness:p-pinned");
state.manualUnarchivedIds.add("harness:p-manual");
state.manualUnarchivedIds.add("harness:p-alias-manual");
state.sessions = [
  row("harness:p-active", "pup", "done"),
  row("harness:p-pinned", "pup", "done"),
  row("harness:p-manual", "pup", "done"),
  row("harness:p-alias", "pup", "done", { alias_ids: ["harness:p-alias-manual"] }),
  row("harness:p-approval", "pup", "done", { pending_approval_count: 1 }),
  row("harness:p-approvals", "pup", "done", { pending_approvals: [{ id: "x" }] }),
];
check(maybeAutoArchivePups(state.sessions) === false,
  "guarded pups must not trigger archiving");
["harness:p-active", "harness:p-pinned", "harness:p-manual", "harness:p-alias",
 "harness:p-approval", "harness:p-approvals"].forEach(function (id) {
  check(!state.archivedIds.has(id), "guarded pup must not be archived: " + id);
});

// 8. beta and alpha roles are never auto-archived.
state = makeState();
state.sessions = [
  row("harness:beta-keep", "beta", "done"),
  row("harness:alpha-keep", "alpha", "done"),
  row("harness:beta-blocked", "beta", "blocked", { parent_id: "harness:gone" }),
];
check(maybeAutoArchivePups(state.sessions) === false,
  "beta/alpha must never be auto-archived");
check(!state.archivedIds.has("harness:beta-keep")
  && !state.archivedIds.has("harness:alpha-keep")
  && !state.archivedIds.has("harness:beta-blocked"), "role filter leaked");

// 9. Gates: configLoaded / autoArchivePups / empty and null input.
state = makeState();
state.configLoaded = false;
check(maybeAutoArchivePups([row("harness:gate-1")]) === false,
  "configLoaded=false must no-op");
state = makeState();
state.autoArchivePups = false;
check(maybeAutoArchivePups([row("harness:gate-2")]) === false,
  "autoArchivePups=false must no-op");
check(!state.archivedIds.has("harness:gate-2"), "gate off must not archive");
check(maybeAutoArchivePups([]) === false, "empty list must no-op");
check(maybeAutoArchivePups(null) === false, "null list must no-op");
finish();
"""

_TOGGLE_ARCHIVE_BODY = r"""
// Archive: cascade=true, optimistic set skips running/queued/pinned/approval kids.
state = makeState();
state.sessions = [
  row("harness:ta-p", "beta", "done"),
  row("harness:ta-run", "pup", "running", { parent_id: "harness:ta-p" }),
  row("harness:ta-queue", "pup", "queued", { parent_id: "harness:ta-p" }),
  row("harness:ta-pin", "pup", "done", { parent_id: "harness:ta-p" }),
  row("harness:ta-appr", "pup", "done", { parent_id: "harness:ta-p", pending_approval_count: 2 }),
  row("harness:ta-ok", "pup", "done", { parent_id: "harness:ta-p" }),
];
state.pinnedIds.add("harness:ta-pin");
capturedPersist = null;
toggleArchive("harness:ta-p");
check(capturedPersist !== null, "persistThreadArchive was not called");
check(capturedPersist.wanted === true, "archive must want archived=true");
check(capturedPersist.cascade === true,
  "archive must pass cascade=true, got " + JSON.stringify(capturedPersist.cascade));
var casc = (capturedPersist.cascadedIds || []).slice().sort();
check(JSON.stringify(casc) === JSON.stringify(["harness:ta-ok"]),
  "cascaded set wrong: " + JSON.stringify(casc));
check(state.archivedIds.has("harness:ta-p"), "parent should be optimistically archived");
check(state.archivedIds.has("harness:ta-ok"), "eligible descendant should be optimistically archived");
check(!state.archivedIds.has("harness:ta-run"), "running descendant must be skipped");
check(!state.archivedIds.has("harness:ta-queue"), "queued descendant must be skipped");
check(!state.archivedIds.has("harness:ta-appr"), "pending-approval descendant must be skipped");
check(!state.archivedIds.has("harness:ta-pin"), "pinned descendant must be skipped");

// Unarchive: cascade=false, no cascade, id marked manualUnarchived.
capturedPersist = null;
toggleArchive("harness:ta-p");
check(capturedPersist.wanted === false, "unarchive must want archived=false");
check(capturedPersist.cascade === false,
  "unarchive must pass cascade=false, got " + JSON.stringify(capturedPersist.cascade));
check(JSON.stringify(capturedPersist.cascadedIds) === "[]",
  "unarchive must not cascade, got " + JSON.stringify(capturedPersist.cascadedIds));
check(state.manualUnarchivedIds.has("harness:ta-p"),
  "unarchived id should be recorded as manualUnarchived");
check(state.archivedIds.has("harness:ta-ok"),
  "unarchive must leave the cascaded child archived");

// Archiving a pinned thread unpins it optimistically.
state = makeState();
state.pinnedIds.add("harness:ta-p2");
state.sessions = [row("harness:ta-p2", "beta", "done")];
toggleArchive("harness:ta-p2");
check(!state.pinnedIds.has("harness:ta-p2"), "archiving must unpin the thread");
check(capturedPersist.cascade === true, "single-thread archive still sends cascade=true");
finish();
"""

_OPEN_ROW_MENU_BODY = r"""
// Scenario A: Beta menu; the project's Lead Alpha is identified only via alias_ids
// (exercises the isLeadSeat alias branch). Must not throw; lead sorts first.
state = makeState();
state.projects = [{ id: "proj-a", name: "Proj A", color: "#e89c52",
                    lead_thread_id: "harness:lead-alias" }];
state.threadProjects = { "harness:beta-menu": "proj-a" };
var betaS = row("harness:beta-menu", "beta", "done",
                { parent_id: null, label: "Beta Menu", project_id: "proj-a", ts: 1 });
var leadAlpha = row("harness:alpha-x", "alpha", "done",
                    { label: "Alpha X", alias_ids: ["harness:lead-alias"],
                      project_id: "proj-a", ts: 2 });
var otherAlpha = row("harness:alpha-y", "alpha", "done",
                     { label: "Alpha Y", project_id: "proj-a", ts: 3 });
state.sessions = [betaS, leadAlpha, otherAlpha];
var threw = null;
try { openRowMenu(betaS, fakeAnchor()); } catch (err) { threw = err; }
check(threw === null,
  "openRowMenu threw on beta with alias lead: " + (threw && threw.message));
var html = el.rowActionMenu.innerHTML;
check(html.indexOf("Move under...") !== -1, "missing Move under section");
check(html.indexOf('data-row-act="reparent"') !== -1, "missing reparent buttons");
check(html.indexOf("Detach (top-level)") !== -1, "missing detach button");
check(html.indexOf('data-parent-id="harness:alpha-x"') !== -1, "missing lead alpha button");
check(html.indexOf("(Lead)") !== -1, "lead alpha not marked (Lead)");
check(html.indexOf('data-parent-id="harness:alpha-y"') !== -1, "missing other alpha button");
check(html.indexOf("harness:alpha-x") < html.indexOf("harness:alpha-y"),
  "lead alpha must sort before other alphas");
check(html.indexOf("d71630") === -1, "hardcoded thread id leaked into the menu");

// Scenario B: calling openRowMenu ON an Alpha that carries alias_ids must not
// throw, and an Alpha target gets no "Move under..." section.
state = makeState();
state.projects = [{ id: "proj-b", name: "Proj B", color: "#ffffff",
                    lead_thread_id: "harness:lead-b" }];
var alphaS = row("harness:alpha-self", "alpha", "done",
                 { label: "Alpha Self", alias_ids: ["harness:lead-b"],
                   project_id: "proj-b", ts: 1 });
state.sessions = [alphaS];
threw = null;
try { openRowMenu(alphaS, fakeAnchor()); } catch (err) { threw = err; }
check(threw === null,
  "openRowMenu threw on alpha with alias_ids: " + (threw && threw.message));
check(el.rowActionMenu.innerHTML.indexOf("Move under...") === -1,
  "alpha must not get a Move under section");
check(el.rowActionMenu.innerHTML.indexOf("Archive thread") !== -1,
  "alpha menu should still render the standard items");

// Scenario C: a candidate Alpha WITHOUT alias_ids at all (undefined) - the
// isLeadSeat Array.isArray guard must keep this from throwing.
state = makeState();
state.projects = [{ id: "proj-c", name: "Proj C", color: "#000000",
                    lead_thread_id: "harness:lead-c" }];
var betaC = row("harness:beta-c", "beta", "done",
                { parent_id: null, label: "Beta C", project_id: "proj-c", ts: 1 });
var plainAlpha = row("harness:alpha-plain", "alpha", "done",
                     { label: "Plain Alpha", project_id: "proj-c", ts: 2 });
state.sessions = [betaC, plainAlpha];
threw = null;
try { openRowMenu(betaC, fakeAnchor()); } catch (err) { threw = err; }
check(threw === null,
  "openRowMenu threw when candidate alpha has no alias_ids: " + (threw && threw.message));
check(el.rowActionMenu.innerHTML.indexOf('data-parent-id="harness:alpha-plain"') !== -1,
  "plain alpha missing from the menu");
check(el.rowActionMenu.innerHTML.indexOf("(Lead)") === -1,
  "plain alpha must not be marked lead");
finish();
"""

_REPARENT_THREAD_BODY = r"""
state = makeState();
state.sessions = [row("harness:beta-r", "beta", "done", { parent_id: "harness:alpha-old" })];
state.activeMeta = null;
(async function () {
  try {
    await reparentThread("harness:beta-r", "harness:alpha-new");
    check(fetchCalls.length === 1, "expected one fetch call, got " + fetchCalls.length);
    check(fetchCalls[0].url === "/api/sessions/harness%3Abeta-r/parent",
      "unexpected url: " + fetchCalls[0].url);
    check(fetchCalls[0].opts.method === "POST", "method must be POST");
    var bodyObj = JSON.parse(fetchCalls[0].opts.body);
    check(bodyObj.parent_id === "harness:alpha-new",
      "body parent_id wrong: " + JSON.stringify(bodyObj));
    check(state.sessions[0].parent_id === "harness:alpha-new",
      "local state not patched after reparent");
    check(state.sessions[0].parent_detached === false,
      "parent_detached should be false after attach");

    fetchCalls.length = 0;
    await reparentThread("harness:beta-r", null);
    var body2 = JSON.parse(fetchCalls[0].opts.body);
    check(body2.parent_id === null,
      "detach must send parent_id null, got " + JSON.stringify(body2));
    check(state.sessions[0].parent_id === null,
      "parent_id should be null after detach");
    check(state.sessions[0].parent_detached === true,
      "parent_detached should be true after detach");
  } catch (err) {
    failures.push("reparentThread harness threw: " + (err && err.message));
  }
  finish();
})();
"""


class TestSidebarHygieneUI(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.raw_bytes = INDEX_HTML.read_bytes()
        cls.text = cls.raw_bytes.decode("utf-8")
        cls.js = _extract_inline_js(cls.text)

    def setUp(self):
        self._node_tmp = tempfile.TemporaryDirectory(prefix="sidebar-hygiene-node-")
        self.addCleanup(self._node_tmp.cleanup)

    # -- helpers ---------------------------------------------------------

    def _node(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        return node

    def _run_node(self, script, name):
        node = self._node()
        path = pathlib.Path(self._node_tmp.name) / name
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(script)
        proc = subprocess.run([node, str(path)], capture_output=True,
                              text=True, timeout=120)
        self.assertEqual(proc.returncode, 0,
                         "node harness %s failed:\n%s\n%s" % (name, proc.stdout, proc.stderr))
        self.assertIn("HARNESS_OK", proc.stdout)

    def _harness(self, fn_names, body):
        parts = [_HARNESS_BASE]
        for name in fn_names:
            src = _function_body(self.js, name)
            self.assertIsNotNone(src, "function %s not found in index.html inline JS" % name)
            parts.append(src)
        parts.append(body)
        return "\n".join(parts)

    # -- file hygiene ------------------------------------------------------

    def test_index_html_has_no_bom(self):
        self.assertFalse(self.raw_bytes.startswith(b"\xef\xbb\xbf"),
                         "index.html must not carry a UTF-8 BOM")

    def test_index_html_uses_lf_endings(self):
        self.assertNotIn(b"\r\n", self.raw_bytes,
                         "index.html must use LF line endings")

    def test_index_html_passes_node_check(self):
        node = self._node()
        path = pathlib.Path(self._node_tmp.name) / "vesper-sidebar-hygiene-inline.js"
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(self.js)
        proc = subprocess.run([node, "--check", str(path)], capture_output=True,
                              text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    # -- static checks -----------------------------------------------------

    def test_toggle_archive_passes_cascade_flag(self):
        body = _function_body(self.js, "toggleArchive")
        self.assertIsNotNone(body, "toggleArchive not found")
        self.assertIn(
            "persistThreadArchive(id, wantedArchived, aliasIds, seq, "
            "Boolean(wantedArchived), cascadedIds)", body)
        self.assertIn("collectCascadeArchiveDescendants(id, aliasIds)", body)

    def test_open_row_menu_reparent_items(self):
        body = _function_body(self.js, "openRowMenu")
        self.assertIsNotNone(body, "openRowMenu not found")
        self.assertIn("Move under...", body)
        self.assertIn('data-row-act="reparent"', body)
        self.assertIn("data-parent-id", body)
        self.assertIn("Detach (top-level)", body)
        self.assertIn("lead_thread_id", body)
        self.assertNotIn("d71630", body,
                         "lead thread ids must come from state.projects, never hardcoded")

    def test_reparent_thread_posts_parent_endpoint(self):
        body = _function_body(self.js, "reparentThread")
        self.assertIsNotNone(body, "reparentThread not found")
        self.assertIn('"/api/sessions/" + encodeURIComponent(threadId) + "/parent"', body)
        self.assertIn("parent_id: parentId || null", body)
        self.assertIn('method: "POST"', body)

    def test_sse_sessions_listener_refreshes(self):
        m = re.search(
            r'addEventListener\("sessions",\s*function\s*\(\)\s*\{\s*fetchSessions\(\);\s*\}\)',
            self.js)
        self.assertIsNotNone(m, 'no SSE "sessions" listener calling fetchSessions()')

    def test_archived_parent_badge_guards_missing_parent(self):
        self.assertIn("badge-archived-parent", self.js)
        self.assertIn('let archivedParentHtml = "";', self.js)
        self.assertIn("if (!isThreadArchived(s) && s.parent_id) {", self.js)
        # The lookup tolerates a missing/empty session list ...
        self.assertRegex(self.js, r"\(state\.sessions\s*\|\|\s*\[\]\)\.find")
        # ... and the badge only renders when the parent was actually found.
        self.assertRegex(self.js, r"if\s*\(parentSess\s*&&\s*isThreadArchived\(parentSess\)\)")

    # -- Node runtime checks ------------------------------------------------

    def test_maybe_auto_archive_pups_runtime(self):
        script = self._harness(
            ["normalizeRole", "isThreadArchived", "isThreadPinned", "maybeAutoArchivePups"],
            _MAYBE_AUTO_ARCHIVE_BODY)
        self._run_node(script, "vesper-maybe-auto-archive.js")

    def test_toggle_archive_cascade_runtime(self):
        script = self._harness(
            ["isThreadArchived", "isThreadPinned",
             "collectCascadeArchiveDescendants", "toggleArchive"],
            _TOGGLE_ARCHIVE_BODY)
        self._run_node(script, "vesper-toggle-archive.js")

    def test_open_row_menu_runtime(self):
        script = self._harness(
            ["normalizeRole", "isThreadArchived", "isThreadPinned", "openRowMenu"],
            _OPEN_ROW_MENU_BODY)
        self._run_node(script, "vesper-open-row-menu.js")

    def test_reparent_thread_runtime(self):
        script = self._harness(["reparentThread"], _REPARENT_THREAD_BODY)
        self._run_node(script, "vesper-reparent-thread.js")


# ---------------------------------------------------------------------------
# 3. Thread re-parenting endpoint
# ---------------------------------------------------------------------------


class TestThreadReparenting(_WolfeDenTestCase):

    def _parent(self, run_id, parent_id, headers=None, raw_payload=None):
        h = _FakeHandler(headers=headers)
        payload = {"parent_id": parent_id} if raw_payload is None else raw_payload
        h._post_session_parent(_encode_seg("harness:" + run_id), payload)
        return h.last

    def _session_by_id(self, tid):
        for s in _server._list_sessions(use_cache=False):
            if s.get("id") == tid:
                return s
        return None

    # -- happy path ----------------------------------------------------------

    def test_reparent_happy_path_persists_meta_and_publishes(self):
        self._seed_meta("alpha-a", role="alpha", cwd=self.repo_a, project_id="proj-a")
        self._seed_meta("alpha-b", role="alpha", cwd=self.repo_b, project_id="proj-b",
                        label="Project Lead Alpha B")
        self._seed_meta("beta-x", role="beta", cwd=self.repo_a, project_id="proj-a",
                        parent_id="harness:alpha-a", parent_session_id="stale-sess-123")

        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            st, body = self._parent("beta-x", "harness:alpha-b")

        # Human caller -> 200 with the canonical new parent.
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["id"], "harness:beta-x")
        self.assertEqual(body["parent_id"], "harness:alpha-b")

        # The .meta.json persisted the move: parent swapped, stale session id
        # cleared, parent_detached explicitly False.
        meta = self._read_meta("beta-x")
        self.assertEqual(meta["parent_id"], "harness:alpha-b")
        self.assertFalse(meta["parent_detached"])
        self.assertIsNone(meta["parent_session_id"])

        # A fresh sidebar scan reflects the new parent.
        sess = self._session_by_id("harness:beta-x")
        self.assertIsNotNone(sess, "beta-x missing from _list_sessions")
        self.assertEqual(sess.get("parent_id"), "harness:alpha-b")

        # Exactly one "sessions" SSE publish, carrying the reparent payload.
        sessions_pubs = [c for c in pub.call_args_list
                         if c[0] and c[0][0] == "sessions"]
        self.assertEqual(len(sessions_pubs), 1)
        self.assertEqual(sessions_pubs[0][0][1]["reason"], "reparent")
        self.assertEqual(sessions_pubs[0][0][1]["id"], "harness:beta-x")
        self.assertEqual(sessions_pubs[0][0][1]["parent_id"], "harness:alpha-b")

        # The raw parent resolver now routes Beta X to Alpha B.
        self.assertEqual(_server._resolve_parent_thread_id(meta), "harness:alpha-b")

    def test_child_done_callback_routes_to_new_parent(self):
        self._seed_meta("alpha-na", role="alpha", cwd=self.repo_a, project_id="proj-na")
        self._seed_meta("alpha-nb", role="alpha", cwd=self.repo_b, project_id="proj-nb")
        self._seed_meta("beta-na", role="beta", cwd=self.repo_a, project_id="proj-na",
                        parent_id="harness:alpha-na",
                        extra={"notify_armed": True})

        st, body = self._parent("beta-na", "harness:alpha-nb")
        self.assertEqual(st, 200, body)

        with mock.patch.object(_server, "_enqueue_parent_callback",
                               return_value={"drained": 1, "queued": 0}) as enq:
            result = _server._maybe_notify_parent_on_child_done("beta-na")

        self.assertTrue(result.get("notified"), result)
        self.assertEqual(result.get("parent_id"), "harness:alpha-nb")
        # The completion callback was enqueued for Alpha B, NOT the old Alpha A.
        self.assertEqual(enq.call_count, 1)
        self.assertEqual(enq.call_args[0][0], "harness:alpha-nb")
        self.assertNotEqual(enq.call_args[0][0], "harness:alpha-na")
        # The meta stamp records which parent was notified and disarms the flag.
        stamped = self._read_meta("beta-na")
        self.assertEqual(stamped.get("last_notified_parent_id"), "harness:alpha-nb")
        self.assertFalse(stamped.get("notify_armed"))
        self.assertEqual(_server._resolve_parent_thread_id(stamped), "harness:alpha-nb")

    def test_detach_prevents_fallback_reattachment(self):
        self._seed_meta("alpha-det", role="alpha", cwd=self.repo_a, project_id="proj-det")
        self._seed_meta("beta-det", role="beta", cwd=self.repo_a, project_id="proj-det",
                        parent_id="harness:alpha-det", parent_session_id="sess-old")
        # Control: a non-detached orphan in the same project/cwd.
        self._seed_meta("pup-ctl", role="pup", cwd=self.repo_a, project_id="proj-det")

        h = _FakeHandler()
        h._post_session_parent(_encode_seg("harness:beta-det"), {"parent_id": None})
        st, body = h.last
        self.assertEqual(st, 200, body)
        self.assertIsNone(body["parent_id"])

        meta = self._read_meta("beta-det")
        self.assertIsNone(meta["parent_id"])
        self.assertIsNone(meta["parent_session_id"])
        self.assertTrue(meta["parent_detached"])

        sessions = {s["id"]: s for s in _server._list_sessions(use_cache=False)}
        self.assertIn("harness:beta-det", sessions)
        self.assertIsNone(sessions["harness:beta-det"].get("parent_id"),
                          "detached thread must NOT be re-attached by the fallback picker")
        self.assertTrue(sessions["harness:beta-det"].get("parent_detached"))
        # Control proves the fallback gate is live in this fixture: the same
        # project/cwd orphan without the detach flag still gets the Alpha.
        self.assertEqual(sessions["harness:pup-ctl"].get("parent_id"), "harness:alpha-det",
                         "fallback nesting fixture is not exercising the gate")

    # -- validation & cycle guards ------------------------------------------

    def test_self_parent_is_rejected(self):
        self._seed_meta("beta-s", role="beta")
        st, body = self._parent("beta-s", "harness:beta-s")
        self.assertEqual(st, 400)
        self.assertIn("itself", body.get("error", ""))

    def test_invalid_parent_id_string_is_rejected(self):
        self._seed_meta("beta-s2", role="beta")
        st, body = self._parent("beta-s2", "not valid!!")
        self.assertEqual(st, 400)
        self.assertIn("invalid parent_id", body.get("error", ""))

    def test_missing_parent_id_key_is_rejected(self):
        self._seed_meta("beta-s3", role="beta")
        h = _FakeHandler()
        h._post_session_parent(_encode_seg("harness:beta-s3"), {})
        st, body = h.last
        self.assertEqual(st, 400)
        self.assertIn("parent_id is required", body.get("error", ""))

    def test_non_string_parent_id_is_rejected(self):
        self._seed_meta("beta-s4", role="beta")
        for bad in (123, 2.5, ["harness:alpha-a"], {"id": "x"}, True):
            h = _FakeHandler()
            h._post_session_parent(_encode_seg("harness:beta-s4"), {"parent_id": bad})
            st, body = h.last
            self.assertEqual(st, 400, (bad, body))
            self.assertIn("string or null", body.get("error", ""))

    def test_two_node_cycle_is_rejected(self):
        # alpha-c is beta-c's parent; re-parenting alpha-c under beta-c would
        # close a 2-node cycle in the sidebar tree.
        self._seed_meta("alpha-c", role="alpha", cwd=self.repo_a)
        self._seed_meta("beta-c", role="beta", cwd=self.repo_a,
                        parent_id="harness:alpha-c")
        st, body = self._parent("alpha-c", "harness:beta-c")
        self.assertEqual(st, 400)
        self.assertIn("cycle detected", body.get("error", ""))

    def test_three_node_cycle_is_rejected(self):
        # Chain alpha-d -> beta-d -> pup-d; re-parenting alpha-d under pup-d
        # would close a 3-node cycle.
        self._seed_meta("alpha-d", role="alpha", cwd=self.repo_a)
        self._seed_meta("beta-d", role="beta", cwd=self.repo_a,
                        parent_id="harness:alpha-d")
        self._seed_meta("pup-d", role="pup", cwd=self.repo_a,
                        parent_id="harness:beta-d")
        st, body = self._parent("alpha-d", "harness:pup-d")
        self.assertEqual(st, 400)
        self.assertIn("cycle detected", body.get("error", ""))

    def test_missing_target_is_404(self):
        st, body = self._parent("ghost-thread", None)
        self.assertEqual(st, 404)
        self.assertIn("session not found", body.get("error", ""))

    def test_missing_parent_is_404(self):
        self._seed_meta("beta-e", role="beta")
        st, body = self._parent("beta-e", "harness:no-such-parent")
        self.assertEqual(st, 404)
        self.assertIn("parent session not found", body.get("error", ""))

    def test_non_harness_target_is_rejected(self):
        h = _FakeHandler()
        h._post_session_parent(_encode_seg("claude:abc-123"), {"parent_id": None})
        st, body = h.last
        self.assertEqual(st, 400)
        self.assertIn("Only harness threads", body.get("error", ""))

    def test_demo_mode_blocks_reparent(self):
        self._seed_meta("beta-f", role="beta")
        with mock.patch.object(_server, "DEMO_MODE", True):
            st, body = self._parent("beta-f", None)
        self.assertEqual(st, 403)
        self.assertIn("demo mode", body.get("error", ""))

    # -- authorization & project fencing -------------------------------------

    def test_invalid_bearer_token_is_401(self):
        h = _FakeHandler(headers={"Authorization": "Bearer deadbeefnotatoken"})
        h._post_session_parent(_encode_seg("harness:beta-i"), {"parent_id": None})
        st, body = h.last
        self.assertEqual(st, 401)
        self.assertEqual(body.get("code"), "invalid_thread_token")

    def test_unauthenticated_agent_is_401(self):
        self._seed_meta("beta-g", role="beta")
        self._seed_meta("alpha-g", role="alpha")
        # X-WolfeDen-Thread-Id without a Bearer token: an agent, unauthenticated.
        h = _FakeHandler(headers={"X-WolfeDen-Thread-Id": "harness:some-agent"})
        h._post_session_parent(_encode_seg("harness:beta-g"),
                               {"parent_id": "harness:alpha-g"})
        st, body = h.last
        self.assertEqual(st, 401)
        self.assertEqual(body.get("code"), "auth_token_required")

    def test_pup_caller_is_forbidden(self):
        self._seed_meta("beta-h", role="beta")
        headers = self._agent_headers("harness:pup-h", tier="pup")
        h = _FakeHandler(headers=headers)
        h._post_session_parent(_encode_seg("harness:beta-h"),
                               {"parent_id": "harness:alpha-h"})
        st, body = h.last
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), "pup_forbidden")

    def test_cross_project_target_is_403(self):
        proj_a = self._mk_project("Proj XA", "proj-xa", self.repo_a)
        proj_b = self._mk_project("Proj XB", "proj-xb", self.repo_b)
        self._seed_meta("beta-xp", role="beta", cwd=self.repo_b, project_id=proj_b["id"])
        headers = self._agent_headers("harness:alpha-xa", project_id=proj_a["id"],
                                      tier="alpha")
        h = _FakeHandler(headers=headers)
        h._post_session_parent(_encode_seg("harness:beta-xp"), {"parent_id": None})
        st, body = h.last
        self.assertEqual(st, 403, body)
        self.assertIn("cross_project_denied", json.dumps(body))

    def test_cross_project_new_parent_is_403(self):
        proj_a = self._mk_project("Proj YA", "proj-ya", self.repo_a)
        proj_b = self._mk_project("Proj YB", "proj-yb", self.repo_b)
        self._seed_meta("alpha-ya", role="alpha", cwd=self.repo_a, project_id=proj_a["id"])
        self._seed_meta("beta-ya", role="beta", cwd=self.repo_a, project_id=proj_a["id"])
        self._seed_meta("alpha-yb", role="alpha", cwd=self.repo_b, project_id=proj_b["id"])
        headers = self._agent_headers("harness:alpha-ya", project_id=proj_a["id"],
                                      tier="alpha")
        h = _FakeHandler(headers=headers)
        h._post_session_parent(_encode_seg("harness:beta-ya"),
                               {"parent_id": "harness:alpha-yb"})
        st, body = h.last
        self.assertEqual(st, 403, body)
        self.assertIn("cross_project_denied", json.dumps(body))

    def test_same_project_lead_alpha_adopts_beta(self):
        proj_a = self._mk_project("Proj ZA", "proj-za", self.repo_a)
        self._seed_meta("alpha-za", role="alpha", cwd=self.repo_a, project_id=proj_a["id"])
        self._seed_meta("beta-za", role="beta", cwd=self.repo_a, project_id=proj_a["id"])
        headers = self._agent_headers("harness:alpha-za", project_id=proj_a["id"],
                                      tier="alpha")
        h = _FakeHandler(headers=headers)
        h._post_session_parent(_encode_seg("harness:beta-za"),
                               {"parent_id": "harness:alpha-za"})
        st, body = h.last
        self.assertEqual(st, 200, body)
        self.assertEqual(body["parent_id"], "harness:alpha-za")
        self.assertEqual(self._read_meta("beta-za")["parent_id"], "harness:alpha-za")

    # -- Den Lead -------------------------------------------------------------

    def _bind_den_lead(self, tid):
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": tid,
                                   "model_stack_id": "neon"})
        return _server._issue_thread_token(tid, tier="den_lead")

    def test_den_lead_allowed_on_beta_delegated_project(self):
        proj_a = self._mk_project("Proj DA", "proj-da", self.repo_a)
        self._seed_meta("alpha-dl", role="alpha", cwd=self.repo_a, project_id=proj_a["id"])
        self._seed_meta("beta-dl", role="beta", cwd=self.repo_a, project_id=proj_a["id"])
        headers = {"Authorization": "Bearer " + self._bind_den_lead("harness:den-lead-x")}
        h = _FakeHandler(headers=headers)
        h._post_session_parent(_encode_seg("harness:beta-dl"),
                               {"parent_id": "harness:alpha-dl"})
        st, body = h.last
        self.assertEqual(st, 200, body)
        self.assertEqual(body["parent_id"], "harness:alpha-dl")
        self.assertEqual(self._read_meta("beta-dl")["parent_id"], "harness:alpha-dl")

    def test_den_lead_blocked_by_human_only_target_project(self):
        proj_a = self._mk_project("Proj DH", "proj-dh", self.repo_a)
        _projects.update_project(proj_a["id"],
                                 {"permission_delegation": {"mode": "human_only"}})
        self._seed_meta("alpha-dh", role="alpha", cwd=self.repo_a, project_id=proj_a["id"])
        self._seed_meta("beta-dh", role="beta", cwd=self.repo_a, project_id=proj_a["id"])
        headers = {"Authorization": "Bearer " + self._bind_den_lead("harness:den-lead-h")}
        h = _FakeHandler(headers=headers)
        h._post_session_parent(_encode_seg("harness:beta-dh"),
                               {"parent_id": "harness:alpha-dh"})
        st, body = h.last
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "human_approval_required")

    def test_den_lead_blocked_by_human_only_parent_project(self):
        proj_a = self._mk_project("Proj DP", "proj-dp", self.repo_a)
        proj_b = self._mk_project("Proj DQ", "proj-dq", self.repo_b)
        _projects.update_project(proj_b["id"],
                                 {"permission_delegation": {"mode": "human_only"}})
        self._seed_meta("beta-dp", role="beta", cwd=self.repo_a, project_id=proj_a["id"])
        self._seed_meta("alpha-dp", role="alpha", cwd=self.repo_b, project_id=proj_b["id"])
        headers = {"Authorization": "Bearer " + self._bind_den_lead("harness:den-lead-p")}
        h = _FakeHandler(headers=headers)
        h._post_session_parent(_encode_seg("harness:beta-dp"),
                               {"parent_id": "harness:alpha-dp"})
        st, body = h.last
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "human_approval_required")

    def test_reviewer_tier_cannot_reparent_threads(self):
        proj_a = self._mk_project("Proj Rev", "proj-rev", self.repo_a)
        self._seed_meta("alpha-rv", role="alpha", cwd=self.repo_a, project_id=proj_a["id"])
        self._seed_meta("beta-rv", role="beta", cwd=self.repo_a, project_id=proj_a["id"])
        tok = _server._issue_thread_token("harness:rev-1", tier="reviewer",
                                          project_id=proj_a["id"])
        h = _FakeHandler(headers={"Authorization": "Bearer " + tok})
        h._post_session_parent(_encode_seg("harness:beta-rv"),
                               {"parent_id": "harness:alpha-rv"})
        st, body = h.last
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "tier_forbidden")


if __name__ == "__main__":
    unittest.main()
