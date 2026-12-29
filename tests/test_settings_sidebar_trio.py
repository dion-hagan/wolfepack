"""Hermetic tests for the Settings + Sidebar v1.3.0 trio:

1. ``wp-4y0.3``: Antigravity Desktop thread mirroring explicit opt-in (default OFF)
   while keeping Antigravity CLI / harness-managed runs always visible.
2. ``wp-4y0.6``: Visible-state render-signature guard on ``renderSidebar()`` and
   ``renderDenLeadCard()`` (pure Node.js unit tests + live Playwright DOM-skip tests).
3. ``wp-3vx``: Sticky top search bar in WolfeDen Settings view (pure Node.js
   matcher tests + Dark/Light Playwright E2E tests).

Everything runs hermetically via ``install_test_sandbox()`` and ephemeral temp
dirs/ports; never touches live ``~/.claude``, ``~/.wolfepack``, or ``~/.gemini``.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, reset_server_caches

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import server as _server  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"
NODE_AVAILABLE = shutil.which("node") is not None


def _write_agy_transcript(brain_root: pathlib.Path, conv_id: str, text: str, ts: str = "2026-12-20T08:00:00Z"):
    tdir = brain_root / conv_id / ".system_generated" / "logs"
    tdir.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": ts,
            "content": text,
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": ts,
            "model": "gemini-4-neon-high",
            "content": "Acknowledged: " + text,
        },
    ]
    with (tdir / "transcript.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _extract_inline_js() -> str:
    html = INDEX_HTML.read_text(encoding="utf-8")
    scripts = [
        m.group(1)
        for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
    ]
    return "\n".join(scripts)


def _extract_js_function(source: str, func_name: str) -> str:
    """Extract a top-level JS function declaration by balanced brace scanning."""
    marker = "function " + func_name + "("
    start = source.find(marker)
    if start < 0:
        raise AssertionError(f"Could not locate {marker!r} in index.html")
    brace_start = source.find("{", start)
    if brace_start < 0:
        raise AssertionError(f"Missing opening brace for {func_name}")
    depth = 0
    in_str = None
    escaped = False
    i = brace_start
    n = len(source)
    while i < n:
        ch = source[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "/" and i + 1 < n and source[i + 1] == "/":
                nl = source.find("\n", i)
                i = n if nl < 0 else nl
            elif ch == "/" and i + 1 < n and source[i + 1] == "*":
                end_c = source.find("*/", i + 2)
                i = n if end_c < 0 else end_c + 1
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return source[start : i + 1]
        i += 1
    raise AssertionError(f"Unbalanced braces for {func_name}")


def _run_node(script_body: str) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(script_body)
        tmp_path = pathlib.Path(tf.name)
    try:
        proc = subprocess.run(
            ["node", str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"Node test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return json.loads(proc.stdout.strip())
    finally:
        tmp_path.unlink(missing_ok=True)


def _http_json(url: str, method: str = "GET", payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Part A: wp-4y0.3 — Antigravity Desktop Thread Mirroring Opt-In (Default OFF)
# ---------------------------------------------------------------------------


class TestAntigravityDesktopOptIn(_HermeticE2EServerMixin, unittest.TestCase):
    """Verify Desktop IDE brain scanning is opt-in (default False) while CLI brain stays visible."""

    def setUp(self):
        super().setUp()
        self.ide_brain = self.root / "agy_desktop_brain"
        self.cli_brain = self.root / "agy_cli_brain"
        self.ide_brain.mkdir(parents=True, exist_ok=True)
        self.cli_brain.mkdir(parents=True, exist_ok=True)

        self.desktop_conv = "desktop-1111-2222-3333-444444444444"
        self.cli_conv = "clirun-aaaa-bbbb-cccc-dddddddddddd"
        _write_agy_transcript(self.ide_brain, self.desktop_conv, "Private Desktop IDE chat", "2026-12-20T08:10:00Z")
        _write_agy_transcript(self.cli_brain, self.cli_conv, "CLI managed Antigravity run", "2026-12-20T08:12:00Z")

        for mod_attr, val in (
            ("ANTIGRAVITY_BRAIN_DIR", self.ide_brain),
            ("ANTIGRAVITY_CLI_BRAIN_DIR", self.cli_brain),
        ):
            p = mock.patch.object(_agy_store, mod_attr, val)
            p.start()
            self.addCleanup(p.stop)

    def _with_real_agy_list(self):
        """Restore real list_antigravity_sessions while keeping temp brain dirs."""
        return mock.patch.object(_agy_store, "list_antigravity_sessions", _ORIG_LIST_AGY_SESSIONS)

    def test_store_default_hides_desktop_and_keeps_cli_visible(self):
        with self._with_real_agy_list():
            default_sessions = _agy_store.list_antigravity_sessions(limit=20)
            ids_default = {s["id"] for s in default_sessions}
            self.assertNotIn("antigravity:" + self.desktop_conv, ids_default)
            self.assertIn("antigravity:" + self.cli_conv, ids_default)

            # read_antigravity_items also gates Desktop brain behind include_desktop
            with self.assertRaises(LookupError):
                _agy_store.read_antigravity_items(self.desktop_conv)
            meta_cli, items_cli, _ = _agy_store.read_antigravity_items(self.cli_conv)
            self.assertEqual(meta_cli["id"], "antigravity:" + self.cli_conv)
            self.assertGreaterEqual(len(items_cli), 1)

            # Opt-in include_desktop=True restores Desktop conversations
            optin_sessions = _agy_store.list_antigravity_sessions(limit=20, include_desktop=True)
            ids_optin = {s["id"] for s in optin_sessions}
            self.assertIn("antigravity:" + self.desktop_conv, ids_optin)
            self.assertIn("antigravity:" + self.cli_conv, ids_optin)

            meta_desk, items_desk, _ = _agy_store.read_antigravity_items(self.desktop_conv, include_desktop=True)
            self.assertEqual(meta_desk["id"], "antigravity:" + self.desktop_conv)
            self.assertGreaterEqual(len(items_desk), 1)

            # Explicit brain_dir override continues to scan the given directory directly
            explicit = _agy_store.list_antigravity_sessions(brain_dir=self.ide_brain, limit=20)
            self.assertEqual([s["id"] for s in explicit], ["antigravity:" + self.desktop_conv])

    def test_api_config_and_sessions_gate_desktop_mirroring(self):
        with self._with_real_agy_list():
            reset_server_caches()

            # 1. Default GET /api/config reports mirror_antigravity_desktop: False
            st, cfg = _http_json(f"{self.base_url}/api/config")
            self.assertEqual(st, 200)
            self.assertIs(cfg.get("mirror_antigravity_desktop"), False)

            # 2. Default GET /api/sessions hides Desktop brain, keeps CLI brain visible
            st, data = _http_json(f"{self.base_url}/api/sessions")
            self.assertEqual(st, 200)
            ids = {s["id"] for s in data.get("sessions", [])}
            self.assertNotIn("antigravity:" + self.desktop_conv, ids)
            self.assertIn("antigravity:" + self.cli_conv, ids)

            # 2b. Local image/file allowed roots gate Desktop brain behind opt-in too
            roots_off = [pathlib.Path(r).resolve() for r in _server._local_image_allowed_roots()]
            self.assertNotIn(self.ide_brain.resolve(), roots_off)
            self.assertIn(self.cli_brain.resolve(), roots_off)

            # 3. Direct read of Desktop session returns 404 while disabled
            enc_desk = urllib.parse.quote("antigravity:" + self.desktop_conv, safe="")
            st, _ = _http_json(f"{self.base_url}/api/sessions/{enc_desk}")
            self.assertEqual(st, 404)

            # 4. Non-boolean rejected with 400
            st, err = _http_json(f"{self.base_url}/api/config", method="PATCH", payload={"mirror_antigravity_desktop": "yes"})
            self.assertEqual(st, 400)
            self.assertIn("boolean", err.get("error", "").lower())

            # 5. Opt in via PATCH /api/config -> Desktop brain immediately appears in /api/sessions & /status
            st, cfg2 = _http_json(f"{self.base_url}/api/config", method="PATCH", payload={"mirror_antigravity_desktop": True})
            self.assertEqual(st, 200)
            self.assertIs(cfg2.get("mirror_antigravity_desktop"), True)

            st, data2 = _http_json(f"{self.base_url}/api/sessions")
            self.assertEqual(st, 200)
            ids2 = {s["id"] for s in data2.get("sessions", [])}
            self.assertIn("antigravity:" + self.desktop_conv, ids2)
            self.assertIn("antigravity:" + self.cli_conv, ids2)

            st, detail = _http_json(f"{self.base_url}/api/sessions/{enc_desk}")
            self.assertEqual(st, 200)
            self.assertEqual(detail.get("meta", {}).get("id"), "antigravity:" + self.desktop_conv)

            st, status_res = _http_json(f"{self.base_url}/api/sessions/{enc_desk}/status")
            self.assertEqual(st, 200)
            self.assertEqual(status_res.get("id"), "antigravity:" + self.desktop_conv)

            roots_on = [pathlib.Path(r).resolve() for r in _server._local_image_allowed_roots()]
            self.assertIn(self.ide_brain.resolve(), roots_on)
            self.assertIn(self.cli_brain.resolve(), roots_on)

            # 6. Turning back OFF hides Desktop brain immediately while CLI stays visible
            st, cfg3 = _http_json(f"{self.base_url}/api/config", method="PATCH", payload={"mirror_antigravity_desktop": False})
            self.assertEqual(st, 200)
            self.assertIs(cfg3.get("mirror_antigravity_desktop"), False)

            st, data3 = _http_json(f"{self.base_url}/api/sessions")
            self.assertEqual(st, 200)
            ids3 = {s["id"] for s in data3.get("sessions", [])}
            self.assertNotIn("antigravity:" + self.desktop_conv, ids3)
            self.assertIn("antigravity:" + self.cli_conv, ids3)


_ORIG_LIST_AGY_SESSIONS = _agy_store.list_antigravity_sessions


# ---------------------------------------------------------------------------
# Part B & C Pure JS Unit Tests (Node.js)
# ---------------------------------------------------------------------------


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestPureSidebarSignaturesAndSettingsSearchJS(unittest.TestCase):
    """Hermetic Node.js unit tests for pure signature & settings-search helpers in index.html."""

    def test_index_html_hygiene_and_node_check(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not contain UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must use LF line endings")
        js_src = _extract_inline_js()
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(js_src)
            tmp_path = pathlib.Path(tf.name)
        try:
            proc = subprocess.run(["node", "--check", str(tmp_path)], capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_compute_sidebar_and_den_lead_render_signatures(self):
        js_src = _extract_inline_js()
        helpers = "\n\n".join([
            _extract_js_function(js_src, "_sidebarRowSigEntry"),
            _extract_js_function(js_src, "_sidebarCouncilSigEntry"),
            _extract_js_function(js_src, "computeSidebarRenderSignature"),
            _extract_js_function(js_src, "computeDenLeadCardSignature"),
        ])
        driver = helpers + """
function clone(obj) { return JSON.parse(JSON.stringify(obj)); }
function baseSidebarInput() {
  return {
    mode: "tree",
    showArchived: false,
    filter: "all",
    roleFilter: "all",
    search: "",
    activeProject: null,
    activePackId: "",
    packViewMode: "all",
    activeProfileId: "neon",
    activeId: "harness:s1",
    activeCouncilId: "",
    view: "threads",
    loadingSessionId: "",
    openMenuForId: "",
    seededSessions: true,
    modelDisplayMode: "claude",
    visibleThreadTags: { role: true, model: true, preview: true, cost: true, pr: true },
    theme: "dark",
    collapsedNodes: [],
    collapsedProjects: [],
    projects: [{ id: "p1", name: "WolfePack", color: "#e89c52", status: "active", lead_thread_id: "harness:s1", lead_alpha_handle: "torin", lead_alpha: { name: "Torin" } }],
    customTitles: {},
    messageQueues: {},
    groups: [
      {
        kind: "project",
        id: "p1",
        label: "WolfePack",
        color: "#e89c52",
        collapsed: false,
        count: 2,
        rows: [
          {
            session: {
              id: "harness:s1",
              status: "running",
              status_preview: "Working: building",
              status_preview_kind: "working",
              display_title: "Torin",
              label: "Torin",
              role: "alpha",
              model: "claude-opus",
              resolved_model: "claude-opus",
              updated_at: "2026-12-20T08:00:00Z",
              pending_approval_count: 0,
              unread: false,
              pinned: false,
              stats: { total_tokens: 1000, est_cost_usd: 0.05 },
            },
            depth: 0,
            hasKids: true,
            isCollapsed: false,
            kidCount: 1,
          },
          {
            session: {
              id: "harness:s2",
              parent_id: "harness:s1",
              status: "done",
              status_preview: "Done: shipped",
              status_preview_kind: "done",
              display_title: "Rowan",
              label: "Rowan",
              role: "beta",
              model: "antigravity-pro",
              resolved_model: "antigravity-pro",
              updated_at: "2026-12-20T08:01:00Z",
              pending_approval_count: 0,
              unread: false,
              pinned: false,
              stats: { total_tokens: 500, est_cost_usd: 0.0 },
            },
            depth: 1,
            hasKids: false,
            isCollapsed: false,
            kidCount: 0,
          },
        ],
      },
      {
        kind: "councils",
        archivedMode: false,
        totalMatching: 1,
        items: [{ id: "c1", topic: "Release sync", status: "done", archived: false, project_id: "p1", participants: [{ handle: "torin" }], updated_at: "2026-12-20T08:02:00Z" }],
      },
    ],
  };
}

const baseSig = computeSidebarRenderSignature(baseSidebarInput());
const sameSig = computeSidebarRenderSignature(baseSidebarInput());
if (baseSig !== sameSig) throw new Error("Signature not deterministic for identical state");

const mutations = [
  ["order", (d) => { d.groups[0].rows.reverse(); }],
  ["status", (d) => { d.groups[0].rows[0].session.status = "done"; }],
  ["status_preview", (d) => { d.groups[0].rows[0].session.status_preview = "Working: testing"; }],
  ["status_preview_kind", (d) => { d.groups[0].rows[0].session.status_preview_kind = "action"; }],
  ["display_title", (d) => { d.groups[0].rows[0].session.display_title = "Torin Renamed"; }],
  ["customTitles", (d) => { d.customTitles["harness:s1"] = "Custom Torin"; }],
  ["activeId", (d) => { d.activeId = "harness:s2"; }],
  ["unread", (d) => { d.groups[0].rows[1].session.unread = true; }],
  ["queueCount", (d) => { d.messageQueues["session:harness:s1"] = [{ text: "next" }]; }],
  ["approvalCount", (d) => { d.groups[0].rows[0].session.pending_approval_count = 2; }],
  ["filter", (d) => { d.filter = "claude"; }],
  ["roleFilter", (d) => { d.roleFilter = "beta"; }],
  ["search", (d) => { d.search = "rowan"; }],
  ["showArchived", (d) => { d.showArchived = true; }],
  ["activeProject", (d) => { d.activeProject = { id: "p1", name: "WolfePack", color: "#e89c52" }; }],
  ["activePackId", (d) => { d.activePackId = "neon"; }],
  ["collapsedNodes", (d) => { d.collapsedNodes = ["harness:s1"]; }],
  ["collapsedProjects", (d) => { d.collapsedProjects = ["p1"]; }],
  ["theme", (d) => { d.theme = "light"; }],
  ["visibleThreadTags", (d) => { d.visibleThreadTags.preview = false; }],
  ["councilQueue", (d) => { d.messageQueues["council:c1"] = [{ text: "q" }]; }],
  ["billingSource", (d) => { d.groups[0].rows[0].session.billing_source = "openrouter_api"; }],
  ["costMode", (d) => { d.groups[0].rows[0].session.stats.cost_mode = "plan"; }],
  ["prCi", (d) => { d.groups[0].rows[0].session.pr = { number: 42, state: "OPEN", ci: "pass", is_draft: false, title: "Fix bug", url: "https://example.com/42" }; }],
  ["prTitle", (d) => { d.groups[0].rows[0].session.pr = { number: 42, state: "OPEN", ci: "fail", is_draft: true, title: "Other title", url: "https://example.com/42" }; }],
  ["mismatchDetail", (d) => { d.groups[0].rows[0].session.model_mismatch = true; d.groups[0].rows[0].session.mismatch_detail = "Switched"; }],
];

const changedResults = {};
for (const [name, mutate] of mutations) {
  const inp = baseSidebarInput();
  mutate(inp);
  const next = computeSidebarRenderSignature(inp);
  if (next === baseSig) throw new Error("Sidebar signature failed to bust on: " + name);
  changedResults[name] = true;
}

// Den Lead card signature checks
function baseDenInput() {
  return {
    activeProjectId: null,
    denLead: { alpha_handle: "wolfe", thread_id: "harness:dl1", seat_status: "running", unread_inbox_count: 1, alpha: { name: "Wolfe" } },
    liveSession: {
      id: "harness:dl1",
      status: "running",
      status_preview: "Working: triage",
      status_preview_kind: "working",
      display_title: "Wolfe",
      label: "Wolfe",
      role: "alpha",
      model: "claude-opus",
      updated_at: "2026-12-20T08:05:00Z",
      pending_approval_count: 0,
      stats: { total_tokens: 200, est_cost_usd: 0.01 },
    },
    appCount: 0,
    unreadDen: 1,
    hasKids: true,
    isCollapsed: false,
    kidCount: 1,
    childRows: [{ session: { id: "harness:dl-pup", status: "running", status_preview: "Working: scan", status_preview_kind: "working", display_title: "Scout Pup", role: "pup", model: "local-basalt", updated_at: "2026-12-20T08:06:00Z" }, depth: 1, hasKids: false, isCollapsed: false, kidCount: 0 }],
    activeId: "harness:dl1",
    view: "threads",
    theme: "dark",
  };
}

const dlBase = computeDenLeadCardSignature(baseDenInput());
if (dlBase !== computeDenLeadCardSignature(baseDenInput())) {
  throw new Error("DenLead signature not deterministic");
}
const dlMutations = [
  // wp-06a.9: activeProjectId no longer busts the pinned card signature (the
  // card renders identically in every view); selection switch still does.
  ["activeRowSwitch", (d) => { d.activeId = "harness:other"; }],
  ["offlineFallback", (d) => { d.liveSession = null; }],
  ["appCount", (d) => { d.appCount = 3; }],
  ["unreadDen", (d) => { d.denLead.unread_inbox_count = 4; d.unreadDen = 4; }],
  ["rootStatus", (d) => { d.liveSession.status = "done"; }],
  ["rootPreview", (d) => { d.liveSession.status_preview = "Done: triaged"; }],
  ["collapsed", (d) => { d.isCollapsed = true; }],
  ["childPreview", (d) => { d.childRows[0].session.status_preview = "Done: scanned"; }],
  ["theme", (d) => { d.theme = "light"; }],
];
for (const [name, mutate] of dlMutations) {
  const inp = baseDenInput();
  mutate(inp);
  if (computeDenLeadCardSignature(inp) === dlBase) {
    throw new Error("DenLead signature failed to bust on: " + name);
  }
}

console.log(JSON.stringify({ ok: true, sidebarMutations: Object.keys(changedResults).length, denLeadMutations: dlMutations.length }));
"""
        res = _run_node(driver)
        self.assertTrue(res["ok"])
        self.assertEqual(res["sidebarMutations"], 26)
        self.assertEqual(res["denLeadMutations"], 9)

    def test_match_settings_search_pure_logic(self):
        js_src = _extract_inline_js()
        fn = _extract_js_function(js_src, "matchSettingsSearch")
        driver = fn + """
const sections = [
  {
    id: "sec-workspace",
    headerText: "sec-workspace Workspace & Notifications Default directory pre-filled",
    rows: [
      { id: "default-cwd", text: "Default project path save path cwd" },
      { id: "mirror-antigravity-desktop", text: "Mirror Antigravity Desktop conversations in sidebar opt-in cli" },
      { id: "pulse-checkpoints", text: "Pulse release-window checkpoints wind-down grace drain" },
    ],
  },
  {
    id: "sec-lan-hub",
    headerText: "sec-lan-hub LAN Hub Tailscale Remote Access Phone Private Network",
    rows: [
      { id: "lan-bind-host", text: "LAN bind host tailscale address interface" },
      { id: "lan-hub-port", text: "LAN hub port private network phone" },
    ],
  },
];

// 1. Empty query -> all visible, not filtered
const rEmpty = matchSettingsSearch("   ", sections);
if (rEmpty.isFiltered !== false || rEmpty.matchedSections !== 2 || rEmpty.matchedRows !== 5) {
  throw new Error("Empty query mismatch: " + JSON.stringify(rEmpty));
}

// 2. Row-specific query -> only matching row visible, non-matching section hidden
const rMirror = matchSettingsSearch("Antigravity DESKTOP", sections);
if (!rMirror.isFiltered || rMirror.matchedSections !== 1 || rMirror.matchedRows !== 1) {
  throw new Error("Row query mismatch: " + JSON.stringify(rMirror));
}
if (!rMirror.sectionResults["sec-workspace"].visible || rMirror.sectionResults["sec-workspace"].showAllRows) {
  throw new Error("Workspace should narrow to matched rows");
}
if (rMirror.sectionResults["sec-workspace"].matchedRowIds[0] !== "mirror-antigravity-desktop") {
  throw new Error("Wrong matched row id");
}
if (rMirror.sectionResults["sec-lan-hub"].visible) {
  throw new Error("sec-lan-hub should be hidden");
}

// 3. Section-header query -> whole section & all its rows visible
const rTailscale = matchSettingsSearch("tailscale", sections);
if (rTailscale.matchedSections !== 1 || rTailscale.matchedRows !== 2 || !rTailscale.sectionResults["sec-lan-hub"].showAllRows) {
  throw new Error("Header query mismatch: " + JSON.stringify(rTailscale));
}

// 4. Cross-token query spanning section header + row text
const rCross = matchSettingsSearch("workspace pulse", sections);
if (rCross.matchedSections !== 1 || rCross.matchedRows !== 1 || rCross.sectionResults["sec-workspace"].matchedRowIds[0] !== "pulse-checkpoints") {
  throw new Error("Cross-token query mismatch: " + JSON.stringify(rCross));
}

// 5. Zero matches
const rZero = matchSettingsSearch("nonexistent-xyz-token", sections);
if (!rZero.isFiltered || rZero.matchedSections !== 0 || rZero.matchedRows !== 0) {
  throw new Error("Zero-match query mismatch: " + JSON.stringify(rZero));
}

console.log(JSON.stringify({ ok: true }));
"""
        res = _run_node(driver)
        self.assertTrue(res["ok"])


# ---------------------------------------------------------------------------
# Playwright Dark + Light E2E Tests (wp-3vx, wp-4y0.6, wp-4y0.3 UI toggle)
# ---------------------------------------------------------------------------


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestSettingsSearchAndSidebarSignaturePlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """Real Chromium E2E across Dark & Light themes for Settings search, Desktop toggle & Sidebar skip guard."""

    def _run_theme_pass(self, theme: str):
        page_errors = []
        console_errors = []
        http_errors = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport={"width": 1360, "height": 900})
                if theme == "light":
                    context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                page = context.new_page()
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text)
                    if msg.type == "error"
                    else None,
                )
                page.on(
                    "response",
                    lambda resp: http_errors.append(f"{resp.status} {resp.url}")
                    if resp.status >= 400 and "/api/" in resp.url
                    else None,
                )

                page.goto(self.base_url, wait_until="domcontentloaded", timeout=20000)
                if theme == "light":
                    page.evaluate(LIGHT_THEME_EVALUATE)
                page.wait_for_selector("#sessionList .session-item", timeout=15000)

                # --- wp-4y0.6: Verify unchanged polls skip .replaceChildren() ---
                skip_res = page.evaluate("""() => {
                    const list = document.getElementById("sessionList");
                    const card = document.getElementById("denLeadCard");
                    let listReplaces = 0;
                    let cardReplaces = 0;
                    const origListReplace = list.replaceChildren.bind(list);
                    list.replaceChildren = function (...args) {
                        listReplaces += 1;
                        return origListReplace(...args);
                    };
                    const origCardReplace = card.replaceChildren.bind(card);
                    card.replaceChildren = function (...args) {
                        cardReplaces += 1;
                        return origCardReplace(...args);
                    };

                    // Ensure initial baseline rendered
                    window._renderSidebar();
                    window._renderDenLeadCard();
                    const baselineList = listReplaces;
                    const baselineCard = cardReplaces;

                    // 5 unchanged re-renders must skip DOM replacement completely
                    for (let i = 0; i < 5; i += 1) {
                        window._renderSidebar();
                        window._renderDenLeadCard();
                    }
                    const afterUnchangedList = listReplaces - baselineList;
                    const afterUnchangedCard = cardReplaces - baselineCard;

                    // Mutate visible filter state -> must immediately bust signature & re-render
                    const searchEl = document.getElementById("searchInput");
                    searchEl.value = "Smoke";
                    searchEl.dispatchEvent(new Event("input", { bubbles: true }));
                    const afterFilterList = listReplaces - baselineList;

                    // Clear filter -> must bust signature & re-render back to tree
                    searchEl.value = "";
                    searchEl.dispatchEvent(new Event("input", { bubbles: true }));
                    const afterClearList = listReplaces - baselineList;

                    return {
                        afterUnchangedList,
                        afterUnchangedCard,
                        afterFilterList,
                        afterClearList,
                        hasComputeSidebar: typeof window.computeSidebarRenderSignature === "function",
                        hasComputeDenLead: typeof window.computeDenLeadCardSignature === "function",
                    };
                }""")
                self.assertTrue(skip_res["hasComputeSidebar"], f"[{theme}] computeSidebarRenderSignature missing")
                self.assertTrue(skip_res["hasComputeDenLead"], f"[{theme}] computeDenLeadCardSignature missing")
                self.assertEqual(skip_res["afterUnchangedList"], 0, f"[{theme}] unchanged renderSidebar must skip replaceChildren")
                self.assertEqual(skip_res["afterUnchangedCard"], 0, f"[{theme}] unchanged renderDenLeadCard must skip replaceChildren")
                self.assertGreaterEqual(skip_res["afterFilterList"], 1, f"[{theme}] filter change must immediately re-render sidebar")
                self.assertGreater(skip_res["afterClearList"], skip_res["afterFilterList"], f"[{theme}] clearing filter must re-render sidebar")

                # --- Open Settings view ---
                page.click('[data-view="settings"]')
                page.wait_for_selector("#settingsView.open", timeout=10000)

                # --- wp-3vx: Sticky top search bar checks ---
                sticky_pos = page.evaluate("getComputedStyle(document.getElementById('settingsSearchBar')).position")
                self.assertEqual(sticky_pos, "sticky", f"[{theme}] #settingsSearchBar must be sticky")

                initial_count = page.locator("#settingsSearchCount").inner_text().strip()
                self.assertRegex(initial_count, r"^\d+\s+settings?$", f"[{theme}] bad initial count: {initial_count!r}")
                total_num = int(initial_count.split()[0])
                self.assertGreater(total_num, 10, f"[{theme}] expected >10 total settings rows")
                self.assertFalse(page.locator("#settingsSearchClearBtn").is_visible())
                self.assertFalse(page.locator("#settingsSearchEmpty").is_visible())

                # Real-time filtering for "antigravity"
                search_input = page.locator("#settingsSearchInput")
                search_input.fill("antigravity")
                filtered_count = page.locator("#settingsSearchCount").inner_text().strip()
                self.assertRegex(filtered_count, r"^\d+\s+settings?$")
                filtered_num = int(filtered_count.split()[0])
                self.assertGreater(filtered_num, 0)
                self.assertLess(filtered_num, total_num)
                self.assertTrue(page.locator("#settingsSearchClearBtn").is_visible())

                # Inside #sec-workspace, mirror-antigravity-desktop row is visible, while pulse row is hidden!
                self.assertTrue(page.locator('[data-setting-row="mirror-antigravity-desktop"]').is_visible())
                self.assertFalse(page.locator('[data-setting-row="pulse-checkpoints"]').is_visible())
                # Unrelated section #sec-updates is hidden
                self.assertFalse(page.locator("#sec-updates").is_visible())

                # --- wp-4y0.3: Toggle mirrorAntigravityDesktopToggle (default OFF -> ON -> OFF) ---
                mirror_cb = page.locator("#mirrorAntigravityDesktopToggle")
                self.assertFalse(mirror_cb.is_checked(), f"[{theme}] Desktop mirroring must default OFF")
                with page.expect_response(lambda r: "/api/config" in r.url and r.request.method == "PATCH"):
                    mirror_cb.check()
                self.assertTrue(mirror_cb.is_checked())
                st, cfg_on = _http_json(f"{self.base_url}/api/config")
                self.assertEqual(st, 200)
                self.assertIs(cfg_on.get("mirror_antigravity_desktop"), True)
                with page.expect_response(lambda r: "/api/config" in r.url and r.request.method == "PATCH"):
                    mirror_cb.uncheck()
                self.assertFalse(mirror_cb.is_checked())

                # --- wp-3vx: Empty state + Clear search button ---
                search_input.fill("zzz-definitely-no-setting-match")
                self.assertEqual(page.locator("#settingsSearchCount").inner_text().strip(), "0 settings")
                self.assertTrue(page.locator("#settingsSearchEmpty").is_visible())
                empty_text = page.locator("#settingsSearchEmpty").inner_text()
                self.assertIn("No settings match", empty_text)
                self.assertIn("zzz-definitely-no-setting-match", empty_text)
                self.assertFalse(page.locator("#sec-workspace").is_visible())

                page.click("#settingsSearchEmptyClearBtn")
                self.assertEqual(search_input.input_value(), "")
                self.assertFalse(page.locator("#settingsSearchEmpty").is_visible())
                self.assertFalse(page.locator("#settingsSearchClearBtn").is_visible())
                self.assertEqual(page.locator("#settingsSearchCount").inner_text().strip(), initial_count)
                self.assertTrue(page.locator("#sec-updates").is_visible())
                # Standard UI mode (wp-06a.21): everyday rows stay visible on clear,
                # while power-tier rows like pulse-checkpoints snap back hidden until searched.
                self.assertTrue(page.locator('[data-setting-row="desktop-notifications"]').is_visible())
                self.assertFalse(page.locator('[data-setting-row="pulse-checkpoints"]').is_visible())

                # --- wp-3vx: Escape key resets instantly ---
                search_input.fill("pulse")
                self.assertTrue(page.locator('[data-setting-row="pulse-checkpoints"]').is_visible())
                self.assertFalse(page.locator("#sec-updates").is_visible())
                search_input.press("Escape")
                self.assertEqual(search_input.input_value(), "")
                self.assertTrue(page.locator("#sec-updates").is_visible())
                self.assertEqual(page.locator("#settingsSearchCount").inner_text().strip(), initial_count)

                # --- wp-3vx: Clear (x) button resets instantly ---
                search_input.fill("tailscale")
                self.assertTrue(page.locator("#sec-lan-hub").is_visible())
                self.assertFalse(page.locator("#sec-updates").is_visible())
                page.click("#settingsSearchClearBtn")
                self.assertEqual(search_input.input_value(), "")
                self.assertTrue(page.locator("#sec-updates").is_visible())
                self.assertEqual(page.locator("#settingsSearchCount").inner_text().strip(), initial_count)

                # Snapshot errors before closing context (closing aborts open SSE streams)
                captured_page_errors = list(page_errors)
                captured_console_errors = list(console_errors)
                captured_http_errors = list(http_errors)
                context.close()
            finally:
                browser.close()

        self.assertEqual(captured_page_errors, [], f"[{theme}] page errors: {captured_page_errors}")
        self.assertEqual(captured_console_errors, [], f"[{theme}] console errors: {captured_console_errors}")
        self.assertEqual(captured_http_errors, [], f"[{theme}] HTTP >=400 errors: {captured_http_errors}")

    def test_dark_theme_e2e(self):
        self._run_theme_pass("dark")

    def test_light_theme_e2e(self):
        self._run_theme_pass("light")


if __name__ == "__main__":
    unittest.main()
