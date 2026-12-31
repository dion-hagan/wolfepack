"""Hermetic tests for Saved Task Views & Board Presets plugins (Bead wp-3qi.13).

Covers:
1. ``TestPluginSavedViewsDiscovery`` -- bundled + user temp roots, both
   ``declarative`` and ``subprocess_rpc`` runtimes (zero plugin code execution),
   namespaced IDs, user-overrides-bundled, env overrides, symlink escapes,
   manifest size/BOM guards, ``RecursionError`` crash isolation, path redaction,
   and 100-error cap.
2. ``TestPluginSavedViewsHandler`` -- exact-match ``handle_get_plugin_saved_views``
   HTTP contract (``200`` + ``Cache-Control: no-store`` + frozen schema).
3. ``TestPluginSavedViewsJS`` -- Node syntax check, LF/no-BOM hygiene,
   ``sanitizePluginSavedView``, ``registerPluginSavedViews``,
   ``getPluginSavedViews``, ``loadPluginSavedViews`` fail-safe behavior,
   DOM ``createElement``/``textContent`` ``Plugin`` badge rendering,
   ``readOnly`` delete/rename/update protection, view application mapping,
   and zero regressions on existing saved-view helpers.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
REAL_PLUGINS = ROOT / "plugins"
SAVED_VIEWS_JS = WOLFEDEN_DIR / "js" / "beads-saved-views.js"
NODE_AVAILABLE = shutil.which("node") is not None

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_saved_views as psv  # noqa: E402


def _mk_view(view_id: str = "p0-fire-drill", **overrides) -> dict:
    view: dict = {
        "id": view_id,
        "label": "P0 Fire Drill",
        "description": "Urgent open and active work.",
        "layout": "lanes",
        "groupBy": "priority",
        "sortBy": "priority",
        "filters": {
            "status": ["open", "in_progress"],
            "priority": [0, 1],
            "labels": ["wave1", "incident:sev1"],
            "issueTypes": ["bug", "task"],
            "search": "fire",
            "hasParent": False,
        },
    }
    view.update(overrides)
    return view


def _mk_manifest(
    plugin_id: str = "local.triage-views",
    *,
    runtime_kind: str = "declarative",
    views: list | None = None,
    **overrides,
) -> dict:
    runtime: dict = {"kind": runtime_kind}
    if runtime_kind == "subprocess_rpc":
        runtime["entry"] = "backend/worker.py"
        runtime["startupTimeoutMs"] = 5000
        runtime["timeoutMs"] = 10000
        runtime["maxRssMb"] = 64
        runtime["maxInFlight"] = 1

    manifest: dict = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": f"Views for {plugin_id}",
        "version": "1.2.3",
        "description": "Test saved views plugin.",
        "origin": "local",
        "trustTier": "local_trusted",
        "contracts": {"ui.saved_views": "^1.0.0"},
        "runtime": runtime,
        "contributes": {
            "savedViews": views if views is not None else [_mk_view()],
        },
    }
    manifest.update(overrides)
    return manifest


def _write_plugin(root: pathlib.Path, dirname: str, manifest: dict | str | bytes) -> pathlib.Path:
    pdir = root / dirname
    pdir.mkdir(parents=True, exist_ok=True)
    mpath = pdir / "plugin.json"
    if isinstance(manifest, bytes):
        mpath.write_bytes(manifest)
    elif isinstance(manifest, str):
        mpath.write_text(manifest, encoding="utf-8")
    else:
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
    return pdir


class _FakeHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[int, dict, dict | None]] = []

    def _json(self, code: int, payload: dict, extra_headers: dict | None = None) -> None:
        self.calls.append((code, payload, extra_headers))


class TestPluginSavedViewsDiscovery(unittest.TestCase):
    def test_discovers_declarative_and_subprocess_without_executing_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundled = pathlib.Path(tmp) / "bundled"
            user = pathlib.Path(tmp) / "user"
            bundled.mkdir()
            user.mkdir()

            _write_plugin(
                bundled,
                "local.triage-views",
                _mk_manifest("local.triage-views", runtime_kind="declarative"),
            )
            sub_dir = _write_plugin(
                user,
                "local.rpc-views",
                _mk_manifest(
                    "local.rpc-views",
                    runtime_kind="subprocess_rpc",
                    views=[_mk_view("epic-board", label="Epic Board", layout="kanban", groupBy="epic", sortBy="updated")],
                ),
            )
            # Sentinel worker that would crash or leave a marker if ever executed.
            worker_dir = sub_dir / "backend"
            worker_dir.mkdir()
            sentinel = sub_dir / "EXECUTED"
            (worker_dir / "worker.py").write_text(
                f"raise RuntimeError('must never execute: {sentinel}')\n",
                encoding="utf-8",
            )

            # Non-savedViews plugin should be ignored silently.
            non_view = _mk_manifest("local.other", runtime_kind="declarative")
            non_view["contributes"] = {}
            non_view["contracts"] = {"ui.themes": "^1.0.0"}
            _write_plugin(bundled, "local.other", non_view)

            res = psv.discover_plugin_saved_views(bundled_dir=bundled, user_dir=user)
            self.assertTrue(res["ok"])
            self.assertEqual(res["schema"], "wolfeden-plugin-saved-views.v1")
            self.assertEqual(res["errors"], [])
            self.assertFalse(sentinel.exists())

            by_id = {v["id"]: v for v in res["views"]}
            self.assertEqual(
                set(by_id.keys()),
                {"plugin:local.triage-views:p0-fire-drill", "plugin:local.rpc-views:epic-board"},
            )

            bview = by_id["plugin:local.triage-views:p0-fire-drill"]
            self.assertEqual(bview["shortId"], "p0-fire-drill")
            self.assertEqual(bview["pluginId"], "local.triage-views")
            self.assertEqual(bview["pluginName"], "Views for local.triage-views")
            self.assertEqual(bview["pluginVersion"], "1.2.3")
            self.assertEqual(bview["source"], "bundled")
            self.assertEqual(bview["label"], "P0 Fire Drill")
            self.assertEqual(bview["layout"], "lanes")
            self.assertEqual(bview["groupBy"], "priority")
            self.assertEqual(bview["sortBy"], "priority")
            self.assertEqual(bview["filters"]["status"], ["open", "in_progress"])
            self.assertEqual(bview["filters"]["priority"], [0, 1])
            self.assertTrue(bview["readOnly"])
            self.assertTrue(bview["isPlugin"])

            uview = by_id["plugin:local.rpc-views:epic-board"]
            self.assertEqual(uview["source"], "user")
            self.assertEqual(uview["layout"], "kanban")
            self.assertEqual(uview["groupBy"], "epic")
            self.assertEqual(uview["sortBy"], "updated")
            self.assertTrue(uview["readOnly"])
            self.assertTrue(uview["isPlugin"])

    def test_user_overrides_bundled_and_preserves_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundled = pathlib.Path(tmp) / "bundled"
            user = pathlib.Path(tmp) / "user"
            _write_plugin(
                bundled,
                "local.shared",
                _mk_manifest(
                    "local.shared",
                    views=[_mk_view("first", label="Bundled First"), _mk_view("second", label="Bundled Second")],
                ),
            )
            _write_plugin(
                user,
                "local.shared",
                _mk_manifest(
                    "local.shared",
                    views=[_mk_view("first", label="User First")],
                ),
            )

            res = psv.discover_plugin_saved_views(bundled_dir=bundled, user_dir=user)
            self.assertEqual(res["errors"], [])
            self.assertEqual([v["shortId"] for v in res["views"]], ["first", "second"])
            self.assertEqual(res["views"][0]["label"], "User First")
            self.assertEqual(res["views"][0]["source"], "user")
            self.assertEqual(res["views"][1]["label"], "Bundled Second")
            self.assertEqual(res["views"][1]["source"], "bundled")

    def test_real_bundled_plugins_yield_no_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = psv.discover_plugin_saved_views(
                bundled_dir=REAL_PLUGINS,
                user_dir=pathlib.Path(tmp) / "absent",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["schema"], psv.SAVED_VIEWS_SCHEMA)
            self.assertEqual(res["errors"], [])

    def test_env_override_and_absent_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user = pathlib.Path(tmp) / "custom-plugins"
            _write_plugin(user, "local.env-views", _mk_manifest("local.env-views"))
            with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(user)}, clear=False):
                self.assertEqual(psv.default_user_plugins_dir(), user)
                res = psv.discover_plugin_saved_views(bundled_dir=pathlib.Path(tmp) / "missing")
            self.assertEqual(res["errors"], [])
            self.assertEqual([v["pluginId"] for v in res["views"]], ["local.env-views"])

    def test_symlink_escape_isolated_without_breaking_good_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            outside = base / "outside"
            bundled.mkdir()
            user.mkdir()
            _write_plugin(outside, "local.evil", _mk_manifest("local.evil"))
            _write_plugin(user, "local.good", _mk_manifest("local.good"))

            # Symlinked plugin directory pointing outside root.
            dir_link = user / "local.evil-link"
            try:
                dir_link.symlink_to(outside / "local.evil", target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable in this environment")

            # Real plugin dir whose plugin.json is a symlink pointing outside.
            manifest_escape_dir = user / "local.file-escape"
            manifest_escape_dir.mkdir()
            (manifest_escape_dir / "plugin.json").symlink_to(outside / "local.evil" / "plugin.json")

            res = psv.discover_plugin_saved_views(bundled_dir=bundled, user_dir=user)
            self.assertEqual([v["pluginId"] for v in res["views"]], ["local.good"])
            err_codes = {e["code"] for e in res["errors"]}
            self.assertIn("PLUGIN_SYMLINK_SKIPPED", err_codes)
            self.assertIn("MANIFEST_SYMLINK_ESCAPE", err_codes)

    def test_crash_recursion_bom_oversized_and_validation_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundled = pathlib.Path(tmp) / "bundled"
            user = pathlib.Path(tmp) / "user"
            bundled.mkdir()
            user.mkdir()

            _write_plugin(user, "local.good", _mk_manifest("local.good"))
            _write_plugin(user, "local.bom", b"\xef\xbb\xbf" + json.dumps(_mk_manifest("local.bom")).encode("utf-8"))
            _write_plugin(user, "local.huge", b"{" + (b" " * 1_000_050) + b"}")
            _write_plugin(
                user,
                "local.bad-filter",
                _mk_manifest("local.bad-filter", views=[_mk_view("bad-f", filters={"sqlWhere": "1=1"})]),
            )
            _write_plugin(
                user,
                "local.reserved",
                _mk_manifest("local.reserved", views=[_mk_view("open")]),
            )
            _write_plugin(user, "local.deep", ("[" * 2500) + ("]" * 2500))
            _write_plugin(user, "local.boom", _mk_manifest("local.boom"))

            orig_validate = pc.validate_manifest

            def _flaky_validate(manifest: dict, **kwargs):
                if manifest.get("id") == "local.boom":
                    raise RecursionError(f"boom in {user}")
                return orig_validate(manifest, **kwargs)

            with mock.patch.object(pc, "validate_manifest", side_effect=_flaky_validate):
                res = psv.discover_plugin_saved_views(bundled_dir=bundled, user_dir=user)

            self.assertEqual([v["pluginId"] for v in res["views"]], ["local.good"])
            by_pid = {e["pluginId"]: e for e in res["errors"]}
            self.assertIn("local.bom", by_pid)
            self.assertEqual(by_pid["local.huge"]["code"], "MANIFEST_TOO_LARGE")
            self.assertEqual(by_pid["local.bad-filter"]["code"], "UNKNOWN_SAVED_VIEW_FILTER_KEY")
            self.assertEqual(by_pid["local.reserved"]["code"], "RESERVED_SAVED_VIEW_ID")
            self.assertIn("local.deep", by_pid)
            self.assertEqual(by_pid["local.boom"]["code"], "PLUGIN_VALIDATION_ERROR")
            # Host paths must be scrubbed from error messages.
            for err in res["errors"]:
                self.assertNotIn(str(user), err["message"])

    def test_error_list_capped_at_100(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundled = pathlib.Path(tmp) / "bundled"
            user = pathlib.Path(tmp) / "user"
            bundled.mkdir()
            user.mkdir()
            for i in range(115):
                _write_plugin(user, f"local.bad-{i:03d}", "{not-json")
            res = psv.discover_plugin_saved_views(bundled_dir=bundled, user_dir=user)
            self.assertEqual(res["views"], [])
            self.assertEqual(len(res["errors"]), 100)


class TestPluginSavedViewsHandler(unittest.TestCase):
    def test_exact_match_returns_200_no_store_and_ignores_other_paths(self) -> None:
        handler = _FakeHandler()
        self.assertFalse(psv.handle_get_plugin_saved_views(handler, "/api/plugins/themes"))
        self.assertFalse(psv.handle_get_plugin_saved_views(handler, "/api/plugins/saved-views/extra"))
        self.assertFalse(psv.handle_get_plugin_saved_views(handler, "/api/beads/views"))
        self.assertEqual(handler.calls, [])

        with tempfile.TemporaryDirectory() as tmp:
            user = pathlib.Path(tmp) / "user"
            _write_plugin(user, "local.http-views", _mk_manifest("local.http-views"))
            with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(user)}, clear=False):
                handled = psv.handle_get_plugin_saved_views(handler, "/api/plugins/saved-views")

        self.assertTrue(handled)
        self.assertEqual(len(handler.calls), 1)
        code, payload, headers = handler.calls[0]
        self.assertEqual(code, 200)
        self.assertEqual(headers, {"Cache-Control": "no-store"})
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "wolfeden-plugin-saved-views.v1")
        self.assertEqual(len(payload["views"]), 1)
        self.assertEqual(payload["views"][0]["id"], "plugin:local.http-views:p0-fire-drill")


@unittest.skipUnless(NODE_AVAILABLE, "node not installed")
class TestPluginSavedViewsJS(unittest.TestCase):
    def test_utf8_no_bom_lf_and_node_check(self) -> None:
        raw = SAVED_VIEWS_JS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "beads-saved-views.js must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "beads-saved-views.js must use LF line endings")
        proc = subprocess.run(
            ["node", "--check", str(SAVED_VIEWS_JS)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_plugin_view_sanitization_registry_and_loader(self) -> None:
        script = f"""
const assert = require("assert");
const sv = require({json.dumps(str(SAVED_VIEWS_JS))});

assert.strictEqual(typeof sv.sanitizePluginSavedView, "function");
assert.strictEqual(typeof sv.registerPluginSavedViews, "function");
assert.strictEqual(typeof sv.loadPluginSavedViews, "function");
assert.strictEqual(typeof sv.getPluginSavedViews, "function");

// Valid plugin view is frozen, flagged readOnly + isPlugin, and filters are cloned.
const rawFilters = {{ status: ["open", "in_progress"], priority: [0, 1], labels: ["wave1"], issueTypes: ["bug"], search: "fire", hasParent: false }};
const good = sv.sanitizePluginSavedView({{
  id: "plugin:local.triage-views:p0-fire-drill",
  shortId: "p0-fire-drill",
  pluginId: "local.triage-views",
  pluginName: "Triage Views",
  pluginVersion: "1.0.0",
  source: "bundled",
  label: "P0 Fire Drill",
  description: "Urgent issues",
  layout: "lanes",
  groupBy: "epic",
  sortBy: "created",
  filters: rawFilters,
}});
assert.ok(good);
assert.strictEqual(good.isPlugin, true);
assert.strictEqual(good.readOnly, true);
assert.strictEqual(good.name, "P0 Fire Drill");
assert.strictEqual(good.scope, "plugin");
assert.strictEqual(good.state.view_mode, "board");
assert.strictEqual(good.state.group_by, "initiative");
assert.strictEqual(good.state.sort_by, "newest");
assert.strictEqual(good.state.status, "open");
assert.strictEqual(good.state.priority, "0");
assert.strictEqual(good.state.label, "wave1");
assert.strictEqual(good.state.type, "bug");
assert.strictEqual(good.state.search, "fire");
assert.ok(Object.isFrozen(good));
assert.ok(Object.isFrozen(good.filters));
rawFilters.status.push("closed");
assert.deepStrictEqual(good.filters.status, ["open", "in_progress"]);

// Rejects invalid/malicious definitions.
const badCases = [
  null,
  {{ label: "No ID", filters: {{}} }},
  {{ id: "missing-label", filters: {{}} }},
  {{ id: "bad-filters-null", label: "Bad", filters: null }},
  {{ id: "bad-filters-arr", label: "Bad", filters: [] }},
  {{ id: "unknown-key", label: "Bad", filters: {{ sqlWhere: "1=1" }} }},
  {{ id: "proto-key", label: "Bad", filters: JSON.parse('{{"__proto__":{{"polluted":true}}}}') }},
  {{ id: "all", label: "Reserved bare", filters: {{}} }},
  {{ id: "open", label: "Reserved open", filters: {{}} }},
  {{ id: "plugin:local.bad:ready", shortId: "ready", pluginId: "local.bad", label: "Reserved ns", filters: {{}} }},
  {{ id: "xss-label", label: "<script>alert(1)</script>", filters: {{}} }},
  {{ id: "xss-desc", label: "Ok", description: "<b>hi</b>", filters: {{}} }},
  {{ id: "xss-search", label: "Ok", filters: {{ search: "<img src=x>" }} }},
  {{ id: "bad-status", label: "Ok", filters: {{ status: ["archived"] }} }},
  {{ id: "bad-prio-bool", label: "Ok", filters: {{ priority: [true] }} }},
  {{ id: "bad-prio-range", label: "Ok", filters: {{ priority: [5] }} }},
  {{ id: "bad-label-fmt", label: "Ok", filters: {{ labels: ["bad label!"] }} }},
  {{ id: "bad-type", label: "Ok", filters: {{ issueTypes: ["story"] }} }},
  {{ id: "bad-parent", label: "Ok", filters: {{ hasParent: "yes" }} }},
  {{ id: "bad-layout", label: "Ok", layout: "grid", filters: {{}} }},
  {{ id: "bad-group", label: "Ok", groupBy: "owner", filters: {{}} }},
  {{ id: "bad-sort", label: "Ok", sortBy: "random", filters: {{}} }},
  {{ id: "plugin:local.a:view-one", pluginId: "local.b", label: "Mismatch", filters: {{}} }},
];
for (const c of badCases) {{
  assert.strictEqual(sv.sanitizePluginSavedView(c), null, "expected rejection for " + JSON.stringify(c));
}}

// Register replaces by default and supports merge + dedup.
const registered = sv.registerPluginSavedViews([good, {{ id: "all", label: "Skip", filters: {{}} }}]);
assert.strictEqual(registered.length, 1);
assert.strictEqual(sv.getPluginSavedViews().length, 1);
sv.registerPluginSavedViews([{{ id: "extra-view", label: "Extra", filters: {{}} }}], {{ merge: true }});
assert.strictEqual(sv.getPluginSavedViews().length, 2);
sv.registerPluginSavedViews([]);
assert.strictEqual(sv.getPluginSavedViews().length, 0);

// Existing helper regression checks.
const norm = sv.normalizeViewState({{ layout: "kanban", priority: "P1", search: " ok " }});
assert.strictEqual(norm.view_mode, "board");
assert.strictEqual(norm.priority, "1");
assert.strictEqual(norm.search, "ok");
assert.strictEqual(sv.statesEqual(norm, norm), true);
assert.ok(sv.summarizeViewState(norm).includes("Board"));
const mem = new Map();
const store = {{ getItem: (k) => mem.get(k) || null, setItem: (k, v) => mem.set(k, String(v)), removeItem: (k) => mem.delete(k) }};
sv.writeActiveViewId("p1", "v1", store);
assert.strictEqual(sv.readActiveViewId("p1", store), "v1");

(async () => {{
  // loadPluginSavedViews fetches with no-store and populates registry.
  let seenUrl = "";
  let seenOpts = null;
  const loaded = await sv.loadPluginSavedViews({{
    fetchImpl: async (url, opts) => {{
      seenUrl = url;
      seenOpts = opts;
      return {{
        ok: true,
        json: async () => ({{
          ok: true,
          schema: "wolfeden-plugin-saved-views.v1",
          views: [{{
            id: "plugin:local.demo:hot-bugs",
            shortId: "hot-bugs",
            pluginId: "local.demo",
            pluginName: "Demo",
            label: "Hot Bugs",
            layout: "lanes",
            filters: {{ status: ["open"], issueTypes: ["bug"] }},
          }}],
        }}),
      }};
    }},
  }});
  assert.strictEqual(seenUrl, "/api/plugins/saved-views");
  assert.strictEqual(seenOpts.cache, "no-store");
  assert.strictEqual(loaded.length, 1);
  assert.strictEqual(loaded[0].id, "plugin:local.demo:hot-bugs");

  // Silent fail-safe on HTTP error, bad schema, and network rejection.
  assert.strictEqual((await sv.loadPluginSavedViews({{ fetchImpl: async () => ({{ ok: false, status: 404 }}) }})).length, 1);
  assert.strictEqual((await sv.loadPluginSavedViews({{ fetchImpl: async () => ({{ ok: true, json: async () => ({{ ok: true, schema: "wrong.v0", views: [] }}) }}) }})).length, 1);
  assert.strictEqual((await sv.loadPluginSavedViews({{ fetchImpl: async () => {{ throw new Error("offline"); }} }})).length, 1);
  console.log("OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}")
        self.assertIn("OK", proc.stdout)

    def test_controller_renders_plugin_badge_safely_and_protects_readonly(self) -> None:
        script = f"""
const assert = require("assert");

function makeEl(tag, id) {{
  const listeners = {{}};
  const attrs = {{}};
  const children = [];
  let _innerHTML = "";
  const el = {{
    tagName: String(tag || "div").toUpperCase(),
    id: id || "",
    className: "",
    textContent: "",
    hidden: false,
    disabled: false,
    value: "",
    children,
    setAttribute(k, v) {{ attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }},
    appendChild(child) {{ children.push(child); return child; }},
    addEventListener(type, fn) {{ (listeners[type] = listeners[type] || []).push(fn); }},
    dispatch(type, ev) {{ (listeners[type] || []).forEach((fn) => fn(ev)); }},
    closest() {{ return null; }},
    contains() {{ return false; }},
    querySelectorAll() {{ return []; }},
  }};
  Object.defineProperty(el, "innerHTML", {{
    get() {{ return _innerHTML; }},
    set(v) {{ _innerHTML = String(v); children.length = 0; }},
  }});
  return el;
}}

const bar = makeEl("div", "beadsSavedViewsBar");
const list = makeEl("div", "beadsSavedViewsList");
const modBadge = makeEl("span", "beadsSavedViewModifiedBadge");
const updateBtn = makeEl("button", "beadsUpdateSavedViewBtn");
const confirmEl = makeEl("div", "beadsSavedViewDeleteConfirm");
const toastEl = makeEl("div", "beadsSavedViewsToast");
const byId = {{
  beadsSavedViewsBar: bar,
  beadsSavedViewsList: list,
  beadsSavedViewModifiedBadge: modBadge,
  beadsUpdateSavedViewBtn: updateBtn,
  beadsSavedViewDeleteConfirm: confirmEl,
  beadsSavedViewsToast: toastEl,
}};
const createdEls = [];
global.document = {{
  activeElement: null,
  visibilityState: "visible",
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => {{
    const el = makeEl(tag, "");
    createdEls.push(el);
    return el;
  }},
  addEventListener: () => {{}},
}};
global.window = {{ addEventListener: () => {{}} }};
const fetchCalls = [];
global.fetch = async (url, opts) => {{
  fetchCalls.push({{ url, method: (opts && opts.method) || "GET" }});
  if (url.indexOf("/api/beads/views") === 0) {{
    return {{ ok: true, status: 200, json: async () => ({{ ok: true, views: [{{ id: "bv_user1", name: "My User View", scope: "project", state: {{ view_mode: "timeline" }} }}] }}) }};
  }}
  return {{ ok: false, status: 404, json: async () => ({{}}) }};
}};

const sv = require({json.dumps(str(SAVED_VIEWS_JS))});
let applied = [];
const ctrl = sv.createController({{
  autoLoadPluginViews: false,
  getProjectId: () => "proj_1",
  getCurrentState: () => ({{ view_mode: "timeline", status: "closed" }}),
  applyState: (st, rawView) => {{ applied.push({{ st, rawView }}); }},
}});

(async () => {{
  await ctrl.loadViews({{ skipApplyState: true }});
  sv.registerPluginSavedViews([{{
    id: "plugin:local.triage-views:p0-fire-drill",
    shortId: "p0-fire-drill",
    pluginId: "local.triage-views",
    pluginName: "Triage Plugin",
    source: "bundled",
    label: "P0 Fire Drill",
    description: "Urgent queue",
    layout: "lanes",
    groupBy: "epic",
    sortBy: "created",
    filters: {{ status: ["open"], priority: [0] }},
  }}]);

  // Plugin pill was appended via createElement/textContent (never innerHTML).
  assert.strictEqual(list.innerHTML.includes("P0 Fire Drill"), false, "plugin view must not be interpolated into innerHTML");
  assert.strictEqual(list.children.length, 1);
  const pill = list.children[0];
  assert.strictEqual(pill.getAttribute("data-plugin-view"), "true");
  assert.strictEqual(pill.getAttribute("data-saved-view-id"), "plugin:local.triage-views:p0-fire-drill");
  const selectBtn = pill.children[0];
  assert.strictEqual(selectBtn.children[1].textContent, "P0 Fire Drill");
  assert.strictEqual(selectBtn.children[2].textContent, "Plugin");
  // No rename/delete tool buttons on plugin pill.
  assert.strictEqual(pill.children.length, 1);

  // Clicking select applies mapped state and marks plugin view active.
  list.dispatch("click", {{
    target: {{
      closest: (sel) => sel === "[data-sv-action]" ? selectBtn : null,
    }},
    stopPropagation() {{}},
  }});
  assert.strictEqual(applied.length, 1);
  assert.strictEqual(applied[0].st.view_mode, "board");
  assert.strictEqual(applied[0].st.group_by, "initiative");
  assert.strictEqual(applied[0].st.sort_by, "newest");
  assert.strictEqual(applied[0].st.status, "open");
  assert.strictEqual(applied[0].st.priority, "0");
  assert.strictEqual(applied[0].rawView.isPlugin, true);
  assert.strictEqual(ctrl.getActiveView().id, "plugin:local.triage-views:p0-fire-drill");

  // Read-only: modified badge & update button stay hidden even when board state differs.
  ctrl.notifyStateChanged();
  assert.strictEqual(modBadge.hidden, true);
  assert.strictEqual(updateBtn.hidden, true);

  // Read-only: deleteView & renameView refuse without hitting network.
  const beforeFetches = fetchCalls.length;
  await ctrl.deleteView("plugin:local.triage-views:p0-fire-drill");
  await ctrl.renameView("plugin:local.triage-views:p0-fire-drill");
  assert.strictEqual(fetchCalls.length, beforeFetches);
  assert.strictEqual(sv.getPluginSavedViews().length, 1);
  assert.strictEqual(ctrl.getViews().length, 2);

  // User view reload does not wipe plugin views.
  await ctrl.loadViews({{ skipApplyState: true }});
  assert.strictEqual(sv.getPluginSavedViews().length, 1);
  assert.strictEqual(ctrl.getActiveView().id, "plugin:local.triage-views:p0-fire-drill");
  console.log("OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}")
        self.assertIn("OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
