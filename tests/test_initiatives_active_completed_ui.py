"""Hermetic verification suite for wp-06a.30: Active/Completed initiatives views
and the ``#initiative=<id>`` detail view.

Covers:
1. Static hygiene (UTF-8 no BOM, LF line endings) on the touched files,
   ``node --check`` on ``js/initiative-detail.js``,
   ``js/beads-initiatives-bar.js`` and the inline ``<script>`` blocks in
   ``index.html``, the thin ``<link>``/``<script>`` hooks, the ``/guide``
   documentation row, and the strict Monolith Freeze gate over the live
   worktree diff.
2. Pure Node.js unit tests: backward-compatible Active|Completed mode filtering
   in ``buildQuickSwitcherOptions``, and every pure helper in
   ``js/initiative-detail.js`` — XSS escaping, completion predicate, partition,
   last-updated sorting, viewer-local ``Intl.DateTimeFormat`` timestamps with an
   explicit ``timeZone``, view-mode storage (including throwing stores), hash
   parsing, the toggle/detail view models, and the Close/Reopen action contract.
3. Hermetic HTTP: ``GET /api/beads`` stamps ``wolfeden.last_updated_at`` /
   ``is_completed`` on epics, and ``GET /api/beads/<id>?view=initiative``
   returns the rollup for an active, a completed (2/2) and a closed epic; an
   unknown id 404s.
4. Full-stack Playwright Chromium E2E (dark & light plus a
   ``timezone_id="America/New_York"`` pass) on an isolated temp-dir server with
   a fake ``bd`` CLI seeding two active initiatives (Kestrel Onboarding updated
   30m ago, Solar Rollout updated 2h ago), one completed initiative (Harbor
   Migration, 2/2 children closed), one closed epic (Legacy Cleanup) and one
   standalone bead: Active default hides completed work, segmented toggle
   counts + last-updated sort + localStorage persistence across reload, quick
   switcher mode sync + stale-filter reset, the pill ID chip opening the
   ``#initiative=`` detail overlay (title/status/children/metrics, Back,
   Escape, child rows routing to ``#bead=``, Copy ID via a granted clipboard),
   Close vs Reopen labels by epic status, the error banner + Retry for an
   unreachable initiative, viewer-local timestamps matching the page's own
   ``Intl`` output, dark/light theme parity, and zero horizontal overflow at
   390px.

E2E scope note: the fake ``bd`` CLI supports only version/list/ready/show, so
Close/Reopen *clicks* are not asserted here — the request contract
(``POST .../close`` vs ``PATCH {status:"open"}``) is covered by the Node unit
tests, and the error-banner path is exercised via an unknown-initiative deep
link.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import server as _server  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    PLAYWRIGHT_AVAILABLE,
    sync_playwright,
)
from tests.test_beads_timeline_ui import (  # noqa: E402
    FAKE_BD_SCRIPT,
    _extract_inline_scripts,
    _iso_utc,
)
from tests.test_collapsible_initiatives_bar import (  # noqa: E402
    _InitiativesBarHermeticMixin,
    _real_console_errors,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
INITIATIVES_BAR_JS = WOLFEDEN_DIR / "js" / "beads-initiatives-bar.js"
INITIATIVE_DETAIL_JS = WOLFEDEN_DIR / "js" / "initiative-detail.js"
INITIATIVE_DETAIL_CSS = WOLFEDEN_DIR / "css" / "initiative-detail.css"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE_AVAILABLE = shutil.which("node") is not None

# Same separator as the page's BEADS_MID_DOT; kept as an escape so this file
# stays pure ASCII.
MID_DOT = "·"

DESKTOP_VIEWPORT = {"width": 1440, "height": 900}
MOBILE_VIEWPORT = {"width": 390, "height": 844}

# Active-mode pill order: newest last_updated first (Kestrel 30m, Solar 2h).
EXPECTED_ACTIVE_PILL_ORDER = ["all", "wp-init-active2", "wp-init-active", "standalone"]
# Completed-mode pill order: Harbor (stamp 3d) ahead of Legacy (stamp 6d).
EXPECTED_COMPLETED_PILL_ORDER = ["all", "wp-init-done", "wp-init-closed", "standalone"]

EXPECTED_ACTIVE_QUICK_OPTIONS = ["all", "wp-init-active2", "wp-init-active", "standalone"]
EXPECTED_COMPLETED_QUICK_OPTIONS = ["all", "wp-init-done", "wp-init-closed", "standalone"]


def _python_executable() -> str:
    """Prefer sys.executable; fall back to PATH resolution (Gate0-safe)."""
    if sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found and os.path.isfile(found):
            return found
    return sys.executable or "python"


def _parse_iso_utc(text: str) -> datetime.datetime:
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc
    )


def _build_seeded_beads(now_utc: datetime.datetime | None = None) -> list[dict]:
    """Seed for the Active/Completed views: two active, two completed epics.

    - Kestrel Onboarding (wp-init-active2): wp-kestrel-1 open
      -> epic updated 30m ago wins the stamp. ACTIVE.
    - Solar Rollout (wp-init-active): wp-solar-1 open, wp-solar-2 in_progress
      -> epic updated 2h ago wins the stamp. ACTIVE.
    - Harbor Migration (wp-init-done): wp-harbor-1 + wp-harbor-2 both closed,
      newest child stamp = closed_at 3d ago. COMPLETED via 2/2 children.
    - Legacy Cleanup (wp-init-closed): epic itself closed, no children.
      COMPLETED via epic status.
    - wp-solo-1 "Solo Cleanup": standalone open task (no parent).
    """
    now = now_utc or datetime.datetime.now(datetime.timezone.utc)

    return [
        {
            "id": "wp-init-active2",
            "title": "Kestrel Onboarding",
            "issue_type": "epic",
            "status": "open",
            "priority": 1,
            "labels": ["initiative"],
            "created_at": _iso_utc(now - datetime.timedelta(days=3)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=30)),
        },
        {
            "id": "wp-kestrel-1",
            "title": "Kestrel kickoff checklist",
            "issue_type": "task",
            "status": "open",
            "priority": 1,
            "parent": "wp-init-active2",
            "estimated_minutes": 30,
            "created_at": _iso_utc(now - datetime.timedelta(days=1)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=5)),
        },
        {
            "id": "wp-init-active",
            "title": "Solar Rollout",
            "issue_type": "epic",
            "status": "open",
            "priority": 1,
            "labels": ["initiative"],
            "created_at": _iso_utc(now - datetime.timedelta(days=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=2)),
        },
        {
            "id": "wp-solar-1",
            "title": "Solar site survey",
            "issue_type": "task",
            "status": "open",
            "priority": 1,
            "parent": "wp-init-active",
            "estimated_minutes": 45,
            "created_at": _iso_utc(now - datetime.timedelta(hours=8)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=3)),
        },
        {
            "id": "wp-solar-2",
            "title": "Solar wiring",
            "issue_type": "task",
            "status": "in_progress",
            "priority": 1,
            "parent": "wp-init-active",
            "estimated_minutes": 30,
            "started_at": _iso_utc(now - datetime.timedelta(hours=5)),
            "created_at": _iso_utc(now - datetime.timedelta(hours=6)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=4)),
        },
        {
            "id": "wp-init-done",
            "title": "Harbor Migration",
            "issue_type": "epic",
            "status": "open",
            "priority": 2,
            "labels": ["initiative"],
            "created_at": _iso_utc(now - datetime.timedelta(days=8)),
            "updated_at": _iso_utc(now - datetime.timedelta(days=5)),
        },
        {
            "id": "wp-harbor-1",
            "title": "Harbor data export",
            "issue_type": "task",
            "status": "closed",
            "priority": 2,
            "parent": "wp-init-done",
            "estimated_minutes": 60,
            "created_at": _iso_utc(now - datetime.timedelta(days=7)),
            "updated_at": _iso_utc(now - datetime.timedelta(days=4)),
            "closed_at": _iso_utc(now - datetime.timedelta(days=3)),
            "close_reason": "Delivered",
        },
        {
            "id": "wp-harbor-2",
            "title": "Harbor cutover",
            "issue_type": "task",
            "status": "closed",
            "priority": 2,
            "parent": "wp-init-done",
            "estimated_minutes": 40,
            "created_at": _iso_utc(now - datetime.timedelta(days=6)),
            "updated_at": _iso_utc(now - datetime.timedelta(days=5)),
            "closed_at": _iso_utc(now - datetime.timedelta(days=4)),
            "close_reason": "Delivered",
        },
        {
            "id": "wp-init-closed",
            "title": "Legacy Cleanup",
            "issue_type": "epic",
            "status": "closed",
            "priority": 2,
            "labels": ["initiative"],
            "created_at": _iso_utc(now - datetime.timedelta(days=9)),
            "updated_at": _iso_utc(now - datetime.timedelta(days=6)),
            "closed_at": _iso_utc(now - datetime.timedelta(days=6)),
            "close_reason": "Superseded",
        },
        {
            "id": "wp-solo-1",
            "title": "Solo Cleanup",
            "issue_type": "task",
            "status": "open",
            "priority": 2,
            "estimated_minutes": 15,
            "created_at": _iso_utc(now - datetime.timedelta(hours=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=1)),
        },
    ]


class _InitiativeViewsHermeticMixin(_InitiativesBarHermeticMixin):
    """Sibling hermetic mixin, re-seeded with the wp-06a.30 fixture set."""

    def setUp(self):
        super().setUp()  # hermetic server + fake bd CLI (sibling seed on disk)
        # Swap in this suite's seed: rewrite fake_bd_data.json and re-point the
        # fleet listing, then drop the read caches so the next request is cold.
        self.seeded_beads = _build_seeded_beads()
        self._write_json(self.fake_bd_data_path, self.seeded_beads)
        self._patch(
            _server, "_list_beads_for_fleet", lambda *a, **kw: list(self.seeded_beads)
        )
        _beads_store.clear_beads_read_cache()
        self._clear_all_caches()
        # Gate0 pup-sandbox workaround: the sandbox redirects HOME/LOCALAPPDATA
        # to a temp dir, so sys.executable can name an interpreter path that
        # does not exist. beads_store would then spawn fake_bd.py under that
        # dead python (WinError 2) and every /api/beads route would answer
        # 503 bd_not_found. When sys.executable is unusable, run the .py fake
        # bd under a spawnable interpreter found on PATH instead. No-op on
        # normal machines and CI, where sys.executable is a real file.
        if not os.path.isfile(sys.executable):
            working = _python_executable()
            if working and working != sys.executable and os.path.isfile(working):
                orig_resolve = _beads_store.resolve_bd_command

                def _resolve_fixed(bd_bin=None, _orig=orig_resolve, _py=working):
                    argv, display = _orig(bd_bin)
                    if argv and argv[0] == sys.executable:
                        argv = [_py, *argv[1:]]
                    return argv, display

                self._patch(_beads_store, "resolve_bd_command", _resolve_fixed)

    # -- HTTP helpers (GET needs the human session header too) ---------------

    def _get_json(self, path: str, timeout: int = 60):
        headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        request = urllib.request.Request(self.base_url + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"raw": raw}
            return exc.code, body


class TestInitiativeViewsStaticFiles(unittest.TestCase):
    """Static hygiene, syntax checks and doc sync for the wp-06a.30 surface."""

    def test_utf8_no_bom_lf_on_touched_files(self):
        for path in (
            INITIATIVE_DETAIL_JS,
            INITIATIVE_DETAIL_CSS,
            INITIATIVES_BAR_JS,
            INDEX_HTML,
            GUIDE_HTML,
        ):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    @unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
    def test_node_check_modules_and_inline_scripts(self):
        for path in (INITIATIVE_DETAIL_JS, INITIATIVES_BAR_JS):
            proc = subprocess.run(
                ["node", "--check", str(path)], capture_output=True, text=True, timeout=20
            )
            self.assertEqual(
                proc.returncode, 0, f"node --check failed on {path.name}:\n{proc.stderr}"
            )

        inline_js = _extract_inline_scripts(INDEX_HTML.read_text(encoding="utf-8"))
        with tempfile.NamedTemporaryFile(
            "w", suffix=".js", encoding="utf-8", newline="\n", delete=False
        ) as tf:
            tf.write(inline_js)
            tmp_path = pathlib.Path(tf.name)
        try:
            proc_idx = subprocess.run(
                ["node", "--check", str(tmp_path)], capture_output=True, text=True, timeout=20
            )
            self.assertEqual(
                proc_idx.returncode,
                0,
                f"node --check failed on index.html inline scripts:\n{proc_idx.stderr}",
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_thin_hooks_present_in_index_html(self):
        src = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/initiative-detail.css">', src)
        self.assertIn('<script src="/js/initiative-detail.js"></script>', src)
        # The three thin integration points: mode-change re-render listener,
        # the project-scope hook, and the delegated partition/sort delegation.
        self.assertIn("wolfeden:initiatives-view-mode-changed", src)
        self.assertIn("window._wolfedenBeadsProjectId", src)
        self.assertIn("initDetailApi.syncViewToggle(info.epics, initDetailMode)", src)

    def test_guide_documents_bar_views_and_detail(self):
        src = GUIDE_HTML.read_text(encoding="utf-8")
        self.assertIn("Initiatives Bar Views", src)
        self.assertIn("Initiative detail view", src)
        self.assertIn("#initiative=", src)
        self.assertIn("Active | Completed", src)


class TestMonolithFreezeLiveDiff(unittest.TestCase):
    def test_freeze_strict_passes_on_working_diff(self) -> None:
        """Run scripts/check-monolith-freeze.py --strict over the live worktree diff.

        Same harness as test_composer_queue_ui.py: the wp-06a.30 changes live in
        extracted js//css modules with only thin hooks in index.html, so the
        strict budget must hold on the working diff.
        """
        if not FREEZE_SCRIPT.is_file():
            self.skipTest("check-monolith-freeze.py not present")
        proc = subprocess.run(
            [_python_executable(), str(FREEZE_SCRIPT), "--strict"],
            capture_output=True,
            cwd=str(ROOT),
            timeout=180,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        self.assertEqual(
            proc.returncode,
            0,
            f"Monolith Freeze --strict failed on the working diff:\n--- stdout ---\n{out}\n--- stderr ---\n{err}",
        )


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestInitiativesBarModeFilterNode(unittest.TestCase):
    """Node unit tests for the wp-06a.30 viewMode param on buildQuickSwitcherOptions."""

    def _run_node(self, body: str) -> None:
        script = (
            'const assert = require("assert");\n'
            "const bar = require(" + json.dumps(str(INITIATIVES_BAR_JS)) + ");\n"
            + body
        )
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"initiatives bar Node unit tests failed:\n{proc.stderr}\n{proc.stdout}")

    def test_legacy_two_arg_call_unfiltered(self):
        self._run_node(
            """
const dot = "\\u00b7";
const info = {
  totalTasks: 4, standaloneCount: 1, standaloneActiveCount: 1,
  epics: [
    { id: "e-active", name: "Active One", total: 2, closed: 0, pct: 0, blocked: 0 },
    { id: "e-done", name: "Done One", total: 2, closed: 2, pct: 100, blocked: 0 },
    { id: "e-closed-epic", name: "Closed Epic", total: 0, closed: 0, pct: 0, bead: { status: "closed" } },
  ],
};
const values = (opts) => opts.map((o) => o.value);
// Legacy 2-arg callers (wp-bl9.2 contract) keep the full unfiltered list.
const legacy = bar.buildQuickSwitcherOptions(info, dot);
assert.deepStrictEqual(values(legacy), ["all", "e-active", "e-done", "e-closed-epic", "standalone"]);
assert.strictEqual(legacy[0].label, "All Initiatives (4 beads)");
assert.strictEqual(legacy[1].label, "Active One (0/2 " + dot + " 0%)");
assert.strictEqual(legacy[2].label, "Done One (2/2 " + dot + " 100%)");
assert.strictEqual(legacy[3].label, "Closed Epic (0/0 " + dot + " 0%)");
assert.strictEqual(legacy[4].label, "Standalone (1 active " + dot + " 1)");
// Unknown/missing modes degrade to the legacy list, never throw.
assert.deepStrictEqual(values(bar.buildQuickSwitcherOptions(info, dot, "garbage")), values(legacy));
assert.deepStrictEqual(values(bar.buildQuickSwitcherOptions(info, dot, null)), values(legacy));
assert.deepStrictEqual(values(bar.buildQuickSwitcherOptions(info, dot, undefined)), values(legacy));
assert.deepStrictEqual(values(bar.buildQuickSwitcherOptions(null, dot, "active")), ["all", "standalone"]);
"""
        )

    def test_mode_filters_and_labels(self):
        self._run_node(
            """
const dot = "\\u00b7";
const info = {
  totalTasks: 4, standaloneCount: 1, standaloneActiveCount: 1,
  epics: [
    { id: "e-active", name: "Active One", total: 2, closed: 0, pct: 0, blocked: 0 },
    { id: "e-done", name: "Done One", total: 2, closed: 2, pct: 100, blocked: 0 },
    { id: "e-closed-epic", name: "Closed Epic", total: 0, closed: 0, pct: 0, bead: { status: "closed" } },
  ],
};
const values = (opts) => opts.map((o) => o.value);
const active = bar.buildQuickSwitcherOptions(info, dot, "active");
assert.deepStrictEqual(values(active), ["all", "e-active", "standalone"]);
assert.strictEqual(active[0].label, "All Initiatives (4 beads)");
assert.strictEqual(active[1].label, "Active One (0/2 " + dot + " 0%)");
assert.strictEqual(active[2].label, "Standalone (1 active " + dot + " 1)");
const completed = bar.buildQuickSwitcherOptions(info, dot, "completed");
assert.deepStrictEqual(values(completed), ["all", "e-done", "e-closed-epic", "standalone"]);
assert.strictEqual(completed[1].label, "Done One (2/2 " + dot + " 100%)");
assert.strictEqual(completed[2].label, "Closed Epic (0/0 " + dot + " 0%)");
// Case/space normalization matches the module contract.
assert.deepStrictEqual(values(bar.buildQuickSwitcherOptions(info, dot, " ACTIVE ")), values(active));
// The host page passes a last-updated-sorted list; input order is preserved.
const sortedInfo = { ...info, epics: [info.epics[2], info.epics[1], info.epics[0]] };
assert.deepStrictEqual(values(bar.buildQuickSwitcherOptions(sortedInfo, dot, "completed")),
  ["all", "e-closed-epic", "e-done", "standalone"]);
assert.deepStrictEqual(values(bar.buildQuickSwitcherOptions(sortedInfo, dot, "active")),
  ["all", "e-active", "standalone"]);
"""
        )


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestInitiativeDetailNode(unittest.TestCase):
    """Node unit tests for every pure helper in packages/wolfeden/js/initiative-detail.js."""

    def _run_node(self, body: str) -> None:
        script = (
            'const assert = require("assert");\n'
            "const api = require(" + json.dumps(str(INITIATIVE_DETAIL_JS)) + ");\n"
            + body
        )
        env = dict(os.environ)
        env["TZ"] = "UTC"  # default-TZ independence; assertions pass explicit timeZone
        proc = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, timeout=30, env=env
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"initiative-detail Node unit tests failed:\n{proc.stderr}\n{proc.stdout}",
        )

    def test_constants_esc_html_and_normalize_view_mode(self):
        self._run_node(
            """
assert.strictEqual(api.VIEW_MODE_LS_KEY, "wolfeden.initiativesViewMode");
assert.strictEqual(api.DEFAULT_VIEW_MODE, "active");
assert.deepStrictEqual(api.VIEW_MODES, ["active", "completed"]);
// XSS: every HTML-significant character is escaped.
assert.strictEqual(api.escHtml('<img src=x onerror="alert(1)">'), '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;');
assert.strictEqual(api.escHtml("a & b 'c' \\"d\\" <e>"), 'a &amp; b &#39;c&#39; &quot;d&quot; &lt;e&gt;');
assert.strictEqual(api.escHtml(null), "");
assert.strictEqual(api.escHtml(undefined), "");
assert.strictEqual(api.escHtml(42), "42");
assert.strictEqual(api.normalizeViewMode("COMPLETED"), "completed");
assert.strictEqual(api.normalizeViewMode(" active "), "active");
assert.strictEqual(api.normalizeViewMode("Active"), "active");
assert.strictEqual(api.normalizeViewMode("garbage"), "active");
assert.strictEqual(api.normalizeViewMode(""), "active");
assert.strictEqual(api.normalizeViewMode(null), "active");
assert.strictEqual(api.normalizeViewMode(undefined), "active");
"""
        )

    def test_view_mode_storage_including_throwing_stores(self):
        self._run_node(
            """
const store = { values: {} };
const fake = {
  getItem(k) { return Object.prototype.hasOwnProperty.call(store.values, k) ? store.values[k] : null; },
  setItem(k, v) { store.values[k] = String(v); },
};
assert.strictEqual(api.readViewModeOverride(fake), null);
store.values[api.VIEW_MODE_LS_KEY] = "completed";
assert.strictEqual(api.readViewModeOverride(fake), "completed");
store.values[api.VIEW_MODE_LS_KEY] = "  ACTIVE  ";
assert.strictEqual(api.readViewModeOverride(fake), "active");
store.values[api.VIEW_MODE_LS_KEY] = "garbage";
assert.strictEqual(api.readViewModeOverride(fake), null);
assert.strictEqual(api.writeViewModeOverride("completed", fake), true);
assert.strictEqual(store.values[api.VIEW_MODE_LS_KEY], "completed");
assert.strictEqual(api.writeViewModeOverride("Active", fake), true);
assert.strictEqual(store.values[api.VIEW_MODE_LS_KEY], "active");
// Private-mode / denied stores degrade silently.
const throwing = { getItem() { throw new Error("denied"); }, setItem() { throw new Error("denied"); } };
assert.strictEqual(api.readViewModeOverride(throwing), null);
assert.strictEqual(api.writeViewModeOverride("active", throwing), false);
assert.strictEqual(api.readViewModeOverride(null), null);
assert.strictEqual(typeof api.writeViewModeOverride("active", null), "boolean");
"""
        )

    def test_hash_parsing_and_id_validation(self):
        self._run_node(
            """
assert.strictEqual(api.parseInitiativeHash("#initiative=wp-1"), "wp-1");
assert.strictEqual(api.parseInitiativeHash("#initiative=wp.init_a-2"), "wp.init_a-2");
assert.strictEqual(api.parseInitiativeHash("#initiative=%77%70-1"), "wp-1");
assert.strictEqual(api.parseInitiativeHash("#initiative="), "");
assert.strictEqual(api.parseInitiativeHash("#initiative=bad id"), "");
assert.strictEqual(api.parseInitiativeHash("#initiative=%zz"), "");
assert.strictEqual(api.parseInitiativeHash("#initiative=<script>"), "");
assert.strictEqual(api.parseInitiativeHash("#bead=wp-1"), "");
assert.strictEqual(api.parseInitiativeHash("#initiative"), "");
assert.strictEqual(api.parseInitiativeHash(""), "");
assert.strictEqual(api.parseInitiativeHash(null), "");
assert.strictEqual(api.isValidInitiativeId("wp-init-active2"), true);
assert.strictEqual(api.isValidInitiativeId("a"), true);
assert.strictEqual(api.isValidInitiativeId("-x"), false);
assert.strictEqual(api.isValidInitiativeId("a".repeat(128)), true);
assert.strictEqual(api.isValidInitiativeId("a".repeat(129)), false);
assert.strictEqual(api.isValidInitiativeId(""), false);
assert.strictEqual(api.isValidInitiativeId(null), false);
"""
        )

    def test_completion_predicate_and_partition(self):
        self._run_node(
            """
assert.strictEqual(api.isInitiativeCompleted(null), false);
assert.strictEqual(api.isInitiativeCompleted({ total: 2, closed: 0 }), false);
assert.strictEqual(api.isInitiativeCompleted({ total: 2, closed: 1 }), false);
assert.strictEqual(api.isInitiativeCompleted({ total: 2, closed: 2 }), true);
assert.strictEqual(api.isInitiativeCompleted({ total: 2, closed: 3 }), true);
assert.strictEqual(api.isInitiativeCompleted({ total: 0, closed: 0, bead: { status: "closed" } }), true);
assert.strictEqual(api.isInitiativeCompleted({ total: 0, closed: 0, bead: { status: "CLOSED" } }), true);
assert.strictEqual(api.isInitiativeCompleted({ total: 0, closed: 0, bead: { status: "open" } }), false);
assert.strictEqual(api.isInitiativeCompleted({ total: 0, closed: 0 }), false);
const eps = [
  { id: "e-active", total: 2, closed: 0 },
  { id: "e-done", total: 2, closed: 2 },
  { id: "e-closed-epic", bead: { status: "closed" } },
  { id: "e-open-epic", bead: { status: "open" } },
  { id: "e-partial", total: 3, closed: 1 },
  { id: "e-exact", total: 1, closed: 1 },
];
const parts = api.partitionInitiatives(eps);
assert.deepStrictEqual(parts.active.map((e) => e.id), ["e-active", "e-open-epic", "e-partial"]);
assert.deepStrictEqual(parts.completed.map((e) => e.id), ["e-done", "e-closed-epic", "e-exact"]);
assert.deepStrictEqual(api.partitionInitiatives(null), { active: [], completed: [] });
assert.deepStrictEqual(api.partitionInitiatives([null, "x", 5]), { active: [], completed: [] });
"""
        )

    def test_sort_by_last_updated_is_deterministic_and_non_mutating(self):
        self._run_node(
            """
const rows = [
  { id: "b", bead: { wolfeden: { last_updated_at: "2026-01-02T00:00:00Z" } } },
  { id: "a", bead: { updated_at: "2026-01-03T00:00:00Z" } },
  { id: "c", bead: { wolfeden: { last_updated_at: "bad" }, updated_at: "2026-01-01T00:00:00Z" } },
  { id: "d" },
  { id: "e", bead: { wolfeden: { last_updated_at: "2026-01-03T00:00:00Z" } } },
];
// Newest first; ties break by id ascending; missing stamps sort last.
assert.deepStrictEqual(api.sortInitiativesByLastUpdated(rows).map((e) => e.id), ["a", "e", "b", "c", "d"]);
assert.deepStrictEqual(rows.map((e) => e.id), ["b", "a", "c", "d", "e"], "input must not be mutated");
// Stamp precedence: backend wolfeden stamp wins, malformed values fall through.
assert.strictEqual(api.initiativeLastUpdatedIso(rows[0]), "2026-01-02T00:00:00Z");
assert.strictEqual(api.initiativeLastUpdatedIso(rows[2]), "2026-01-01T00:00:00Z");
assert.strictEqual(api.initiativeLastUpdatedIso(rows[3]), null);
assert.strictEqual(api.initiativeLastUpdatedIso(null), null);
assert.strictEqual(
  api.initiativeLastUpdatedIso({ bead: { wolfeden: { last_updated_at: "2026-03-01T00:00:00Z" }, updated_at: "2026-01-01T00:00:00Z" } }),
  "2026-03-01T00:00:00Z");
assert.strictEqual(api.initiativeLastUpdatedMs(rows[0]), Date.parse("2026-01-02T00:00:00Z"));
assert.strictEqual(api.initiativeLastUpdatedMs(rows[3]), null);
assert.deepStrictEqual(api.sortInitiativesByLastUpdated(null), []);
assert.deepStrictEqual(api.sortInitiativesByLastUpdated([null, 3]), []);
assert.deepStrictEqual(
  api.sortInitiativesByLastUpdated([
    { id: "s1", bead: { created_at: "2026-01-05T00:00:00Z" } },
    { id: "s2", bead: { updated_at: "2026-01-06T00:00:00Z" } },
  ]).map((e) => e.id),
  ["s2", "s1"]);
"""
        )

    def test_viewer_local_timestamp_formatting(self):
        self._run_node(
            """
const iso = "2026-01-15T17:30:00Z";
// Explicit timeZone renders the viewer-local string with the zone name.
const full = api.formatLastUpdatedLocal(iso, { locale: "en-US", timeZone: "America/New_York" });
assert.ok(full.includes("Jan"), full);
assert.ok(full.includes("2026"), full);
assert.ok(full.includes("12:30 PM"), full);
assert.ok(full.includes("EST"), full);
const utc = api.formatLastUpdatedLocal(iso, { locale: "en-US", timeZone: "UTC" });
assert.ok(utc.includes("UTC"), utc);
assert.ok(!utc.includes("EST"), utc);
// Short style: compact, no year, no zone name.
const short = api.formatLastUpdatedLocal(iso, { locale: "en-US", timeZone: "America/New_York", style: "short" });
assert.ok(short.includes("Jan"), short);
assert.ok(short.includes("12:30 PM"), short);
assert.ok(!short.includes("EST"), short);
assert.ok(!short.includes("2026"), short);
// Invalid input degrades to ""; an invalid timeZone degrades to the raw ISO.
assert.strictEqual(api.formatLastUpdatedLocal("nope", {}), "");
assert.strictEqual(api.formatLastUpdatedLocal(null, {}), "");
assert.strictEqual(api.formatLastUpdatedLocal(undefined, {}), "");
assert.strictEqual(api.formatLastUpdatedLocal(iso, { timeZone: "Mars/Olympus_Mons" }), iso);
const label = api.initiativeUpdatedLabel(
  { bead: { wolfeden: { last_updated_at: iso } } },
  { locale: "en-US", timeZone: "America/New_York" });
assert.ok(label, "label present");
assert.strictEqual(label.iso, iso);
assert.ok(label.full.includes("EST"), label.full);
assert.ok(label.short.includes("Jan"), label.short);
assert.ok(!label.short.includes("EST"), label.short);
assert.strictEqual(api.initiativeUpdatedLabel({}), null);
assert.strictEqual(api.initiativeUpdatedLabel(null), null);
assert.strictEqual(api.initiativeUpdatedLabel({ bead: { updated_at: "bad" } }), null);
"""
        )

    def test_toggle_model_and_small_formatters(self):
        self._run_node(
            """
const eps = [
  { id: "e1", total: 2, closed: 0 },
  { id: "e2", total: 1, closed: 1 },
  { id: "e3", bead: { status: "open" } },
];
const model = api.buildViewToggleModel(eps);
assert.strictEqual(model.activeCount, 2);
assert.strictEqual(model.completedCount, 1);
assert.strictEqual(model.total, 3);
assert.strictEqual(model.activeLabel, "Active (2)");
assert.strictEqual(model.completedLabel, "Completed (1)");
assert.deepStrictEqual(api.buildViewToggleModel(null), {
  activeCount: 0, completedCount: 0, total: 0,
  activeLabel: "Active (0)", completedLabel: "Completed (0)",
});
assert.strictEqual(api.formatCount(0), "0");
assert.strictEqual(api.formatCount(999), "999");
assert.strictEqual(api.formatCount(1000), "1,000");
assert.strictEqual(api.formatCount(1234567), "1,234,567");
assert.strictEqual(api.formatCount("abc"), "0");
assert.strictEqual(api.formatCount(-5), "0");
assert.strictEqual(api.formatCycleTime(0), "");
assert.strictEqual(api.formatCycleTime(null), "");
assert.strictEqual(api.formatCycleTime("abc"), "");
assert.strictEqual(api.formatCycleTime(45), "45s");
assert.strictEqual(api.formatCycleTime(59), "59s");
assert.strictEqual(api.formatCycleTime(60), "1m");
assert.strictEqual(api.formatCycleTime(3599), "59m");
assert.strictEqual(api.formatCycleTime(3725), "1h 2m");
assert.strictEqual(api.formatCycleTime(172799), "47h 59m");
assert.strictEqual(api.formatCycleTime(172800), "2d 0h");
assert.strictEqual(api.statusLabel("in_progress"), "In Progress");
assert.strictEqual(api.statusLabel("BLOCKED"), "Blocked");
assert.strictEqual(api.statusLabel("closed"), "Closed");
assert.strictEqual(api.statusLabel("open"), "Open");
assert.strictEqual(api.statusLabel(""), "Open");
assert.strictEqual(api.statusLabel(null), "Open");
assert.strictEqual(api.statusLabel("weird_state"), "Weird_state");
assert.strictEqual(api.isSafeHttpUrl("https://github.com/o/r/pull/1"), true);
assert.strictEqual(api.isSafeHttpUrl("http://x.dev"), true);
assert.strictEqual(api.isSafeHttpUrl("HTTPS://X.dev"), true);
assert.strictEqual(api.isSafeHttpUrl("javascript:alert(1)"), false);
assert.strictEqual(api.isSafeHttpUrl("data:text/html,x"), false);
assert.strictEqual(api.isSafeHttpUrl("//x.dev"), false);
assert.strictEqual(api.isSafeHttpUrl(""), false);
assert.strictEqual(api.isSafeHttpUrl(null), false);
assert.strictEqual(api.formatPrLabel({ repo: "o/r", pr_number: 9 }), "o/r#9");
assert.strictEqual(api.formatPrLabel({ pr_number: 3 }), "#3");
assert.strictEqual(api.formatPrLabel({ repo: "o/r" }), "o/r");
assert.strictEqual(api.formatPrLabel({ branch: "feat/x" }), "feat/x");
assert.strictEqual(api.formatPrLabel({}), "");
assert.strictEqual(api.formatPrLabel(null), "");
"""
        )

    def test_detail_view_model(self):
        self._run_node(
            """
const rollup = {
  epic_id: "wp-init-active", title: "Solar Rollout", display_title: "Solar Rollout",
  description: "Ship <b>solar</b> panels", status: "open", priority: 1,
  labels: ["initiative", ""],
  created_at: "2026-01-01T00:00:00Z", closed_at: null, close_reason: null,
  is_completed: false, last_updated_at: "2026-01-15T17:30:00Z",
  progress: { total: 2, closed: 0, in_progress: 1, blocked: 0, open: 1, pct: 0 },
  metrics: {
    pup_runs: 3, total_tokens: 1234, total_cost_usd: 0.5, local_zero_cost_runs: 2,
    cycle_time_s: 3725, participating_agents: ["  ", "wolverine"],
    packs: ["claude-code", ""],
    linked_prs: [
      { repo: "o/r", pr_number: 9, url: "https://github.com/o/r/pull/9", branch: "b", ci_status: "passing" },
      { repo: "o/x", pr_number: 3, url: "javascript:alert(1)", branch: "bx", ci_status: "" },
      { repo: "", pr_number: null, url: "", branch: "", ci_status: "" },
    ],
    attachment_count: 2,
  },
  children: [
    { id: "wp-solar-1", title: "Site survey", status: "open", priority: 1,
      updated_at: "2026-01-14T00:00:00Z", closed_at: null, close_reason: null,
      assignee: "pup-1", pr: { repo: "o/r", pr_number: 9, url: "https://github.com/o/r/pull/9" },
      attachment_count: 1 },
    { id: "wp-solar-2", title: "Wiring", status: "in_progress" },
  ],
};
const m = api.buildDetailViewModel(rollup, { locale: "en-US", timeZone: "America/New_York" });
assert.strictEqual(m.id, "wp-init-active");
assert.strictEqual(m.displayTitle, "Solar Rollout");
assert.strictEqual(m.description, "Ship <b>solar</b> panels");
assert.ok(!api.escHtml(m.description).includes("<b>"), "renderer escape must neutralize markup");
assert.strictEqual(m.status, "open");
assert.strictEqual(m.statusLabel, "Open");
assert.strictEqual(m.isClosed, false);
assert.strictEqual(m.closeLabel, "Close");
assert.deepStrictEqual(m.labels, ["initiative"]);
assert.strictEqual(m.progress.total, 2);
assert.strictEqual(m.progress.pct, 0);
assert.strictEqual(m.metrics.pupRuns, 3);
assert.strictEqual(m.metrics.totalTokensLabel, "1,234");
assert.strictEqual(m.metrics.costLabel, "$0.5000");
assert.strictEqual(m.metrics.cycleTimeLabel, "1h 2m");
assert.strictEqual(m.metrics.localZeroCostRuns, 2);
assert.strictEqual(m.metrics.attachmentCount, 2);
assert.deepStrictEqual(m.metrics.agents, ["wolverine"]);
assert.deepStrictEqual(m.metrics.packs, ["claude-code"]);
assert.ok(m.lastUpdatedLocal.includes("EST"), m.lastUpdatedLocal);
assert.strictEqual(m.children.length, 2);
assert.strictEqual(m.children[0].statusLabel, "Open");
assert.strictEqual(m.children[0].pr, "o/r#9");
assert.strictEqual(m.children[0].prUrl, "https://github.com/o/r/pull/9");
assert.ok(m.children[0].updatedLocal.includes("Jan"), m.children[0].updatedLocal);
assert.strictEqual(m.children[1].statusLabel, "In Progress");
assert.strictEqual(m.children[1].pr, "");
// Unsafe PR urls degrade to label-only pills; empty PRs are dropped.
assert.strictEqual(m.linkedPrs.length, 2);
assert.strictEqual(m.linkedPrs[0].label, "o/r#9");
assert.strictEqual(m.linkedPrs[0].url, "https://github.com/o/r/pull/9");
assert.strictEqual(m.linkedPrs[0].ciStatus, "passing");
assert.strictEqual(m.linkedPrs[1].label, "o/x#3");
assert.strictEqual(m.linkedPrs[1].url, "");
// Closed rollups flip the action to Reopen; missing metrics degrade to zeros.
const cm = api.buildDetailViewModel(
  { epic_id: "e", status: "closed", closed_at: "2026-02-01T00:00:00Z", progress: { total: 0, closed: 0 }, metrics: {} },
  {});
assert.strictEqual(cm.closeLabel, "Reopen");
assert.strictEqual(cm.isClosed, true);
assert.strictEqual(cm.metrics.costLabel, "$0.0000");
assert.strictEqual(cm.metrics.cycleTimeLabel, "");
assert.strictEqual(cm.metrics.attachmentCount, null);
// pct clamps to [0,100] and falls back to closed/total when absent.
assert.strictEqual(api.buildDetailViewModel({ epic_id: "e", status: "open", progress: { total: 2, closed: 2, pct: 150 } }, {}).progress.pct, 100);
assert.strictEqual(api.buildDetailViewModel({ epic_id: "e", status: "open", progress: { total: 4, closed: 1 } }, {}).progress.pct, 25);
assert.strictEqual(api.buildDetailViewModel({ epic_id: "e", status: "open" }, {}).progress.pct, 0);
assert.strictEqual(api.buildDetailViewModel(null, {}).id, "");
assert.strictEqual(api.buildDetailViewModel(null, {}).closeLabel, "Close");
"""
        )

    def test_close_reopen_action_contract(self):
        self._run_node(
            """
const openAction = api.closeReopenAction({ epic_id: "wp-1", status: "open" }, "p1");
assert.deepStrictEqual(openAction, {
  method: "POST", path: "/api/beads/wp-1/close",
  body: { project_id: "p1" }, label: "Close",
});
const reopenAction = api.closeReopenAction({ epic_id: "wp-1", status: "CLOSED" }, "p1");
assert.deepStrictEqual(reopenAction, {
  method: "PATCH", path: "/api/beads/wp-1",
  body: { project_id: "p1", status: "open" }, label: "Reopen",
});
const encoded = api.closeReopenAction({ epic_id: "a b/c", status: "open" }, "p 1");
assert.strictEqual(encoded.path, "/api/beads/a%20b%2Fc/close");
assert.strictEqual(encoded.body.project_id, "p 1");
// Null when the ids needed are unknown (nothing half-formed is ever sent).
assert.strictEqual(api.closeReopenAction({ epic_id: "", status: "open" }, "p1"), null);
assert.strictEqual(api.closeReopenAction({ epic_id: "wp-1", status: "open" }, ""), null);
assert.strictEqual(api.closeReopenAction(null, null), null);
"""
        )

    def test_init_boot_state_and_idempotence(self):
        self._run_node(
            """
const store = { values: {} };
const fake = {
  getItem(k) { return Object.prototype.hasOwnProperty.call(store.values, k) ? store.values[k] : null; },
  setItem(k, v) { store.values[k] = String(v); },
};
store.values["wolfeden.initiativesViewMode"] = "completed";
const st = api.init({ storage: fake });
assert.strictEqual(st.viewMode, "completed", "init must load the stored mode");
assert.strictEqual(api.getViewMode(), "completed");
assert.strictEqual(api.getState().openId, "");
assert.strictEqual(api.isOpen(), false);
api.setViewMode("active");
assert.strictEqual(api.getViewMode(), "active");
assert.strictEqual(store.values["wolfeden.initiativesViewMode"], "active");
api.setViewMode("active");  // no-op: same mode, no rewrite needed
api.setViewMode("garbage"); // normalizes to active: still a no-op
assert.strictEqual(api.getViewMode(), "active");
// Booted guard: a second init() must not re-read storage or re-wire.
store.values["wolfeden.initiativesViewMode"] = "completed";
api.init({ storage: fake });
assert.strictEqual(api.getViewMode(), "active");
assert.strictEqual(api.isOpen(), false);
assert.deepStrictEqual(api.getState().viewMode !== undefined ? ["viewMode"] : [], ["viewMode"]);
"""
        )


class TestInitiativeViewsHermeticHTTP(_InitiativeViewsHermeticMixin, unittest.TestCase):
    """HTTP-level checks: static serving, list stamps, and the ?view=initiative rollup."""

    def test_static_route_serves_detail_js_and_css(self):
        req = urllib.request.Request(
            f"{self.base_url}/js/initiative-detail.js", method="GET"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/javascript", resp.headers.get("Content-Type", ""))
            body = resp.read().decode("utf-8")
        self.assertIn("WolfeDenInitiativeDetail", body)

        req = urllib.request.Request(
            f"{self.base_url}/css/initiative-detail.css", method="GET"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/css", resp.headers.get("Content-Type", ""))
            body = resp.read().decode("utf-8")
        self.assertIn("#initiativeDetailView", body)

    def test_list_route_stamps_wolfeden_sort_keys(self):
        status, body = self._get_json("/api/beads?project_id=proj_smoke&enriched=1")
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        rows = body.get("beads") or []
        self.assertIsInstance(rows, list)
        by_id = {str(row.get("id") or ""): row for row in rows if isinstance(row, dict)}
        for epic_id in ("wp-init-active2", "wp-init-active", "wp-init-done", "wp-init-closed"):
            self.assertIn(epic_id, by_id, f"seeded epic {epic_id} must be listed")

        kestrel = by_id["wp-init-active2"]
        solar = by_id["wp-init-active"]
        harbor = by_id["wp-init-done"]
        legacy = by_id["wp-init-closed"]

        # Stamps equal the newest seeded timestamp for each initiative.
        self.assertEqual(kestrel["wolfeden"]["last_updated_at"], kestrel["updated_at"])
        self.assertEqual(solar["wolfeden"]["last_updated_at"], solar["updated_at"])
        self.assertEqual(
            harbor["wolfeden"]["last_updated_at"], by_id["wp-harbor-1"]["closed_at"]
        )
        self.assertEqual(legacy["wolfeden"]["last_updated_at"], legacy["updated_at"])

        # Newest-first ordering across initiatives: Kestrel > Solar > Harbor > Legacy.
        stamps = [
            _parse_iso_utc(by_id[eid]["wolfeden"]["last_updated_at"])
            for eid in ("wp-init-active2", "wp-init-active", "wp-init-done", "wp-init-closed")
        ]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

        # Completion flags: 2/2-closed children and the closed epic are completed.
        self.assertFalse(kestrel["wolfeden"]["is_completed"])
        self.assertFalse(solar["wolfeden"]["is_completed"])
        self.assertTrue(harbor["wolfeden"]["is_completed"])
        self.assertTrue(legacy["wolfeden"]["is_completed"])

    def test_initiative_view_rollup_active(self):
        status, body = self._get_json(
            "/api/beads/wp-init-active?view=initiative&project_id=proj_smoke"
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body.get("view"), "initiative")
        self.assertEqual(body.get("project_id"), "proj_smoke")
        rollup = body.get("initiative") or {}
        self.assertEqual(rollup.get("epic_id"), "wp-init-active")
        self.assertEqual(rollup.get("title"), "Solar Rollout")
        self.assertEqual(rollup.get("status"), "open")
        self.assertFalse(rollup.get("is_completed"))
        progress = rollup.get("progress") or {}
        self.assertEqual(progress.get("total"), 2)
        self.assertEqual(progress.get("closed"), 0)
        self.assertEqual(progress.get("in_progress"), 1)
        self.assertEqual(progress.get("open"), 1)
        self.assertEqual(progress.get("pct"), 0)
        children = rollup.get("children") or []
        self.assertEqual(sorted(c.get("id") for c in children), ["wp-solar-1", "wp-solar-2"])
        self.assertEqual(
            sorted((c.get("status") for c in children)), ["in_progress", "open"]
        )
        self.assertTrue(rollup.get("last_updated_at"))
        metrics = rollup.get("metrics") or {}
        for key in (
            "pup_runs",
            "total_tokens",
            "total_cost_usd",
            "local_zero_cost_runs",
            "cycle_time_s",
            "participating_agents",
            "packs",
            "linked_prs",
            "attachment_count",
        ):
            self.assertIn(key, metrics)

    def test_initiative_view_rollup_completed_and_closed_epic(self):
        status, body = self._get_json(
            "/api/beads/wp-init-done?view=initiative&project_id=proj_smoke"
        )
        self.assertEqual(status, 200)
        rollup = body.get("initiative") or {}
        self.assertEqual(rollup.get("epic_id"), "wp-init-done")
        self.assertEqual(rollup.get("progress", {}).get("total"), 2)
        self.assertEqual(rollup.get("progress", {}).get("closed"), 2)
        self.assertEqual(rollup.get("progress", {}).get("pct"), 100)
        self.assertTrue(rollup.get("is_completed"))
        self.assertEqual(
            sorted(c.get("status") for c in rollup.get("children") or []),
            ["closed", "closed"],
        )

        status, body = self._get_json(
            "/api/beads/wp-init-closed?view=initiative&project_id=proj_smoke"
        )
        self.assertEqual(status, 200)
        rollup = body.get("initiative") or {}
        self.assertEqual(rollup.get("epic_id"), "wp-init-closed")
        self.assertEqual(rollup.get("status"), "closed")
        self.assertTrue(rollup.get("is_completed"))
        self.assertEqual(rollup.get("progress", {}).get("total"), 0)

    def test_unknown_initiative_returns_404(self):
        status, body = self._get_json(
            "/api/beads/wp-init-nope?view=initiative&project_id=proj_smoke"
        )
        self.assertEqual(status, 404)
        self.assertEqual(body.get("code"), "not_found")


def _launch_chromium(pw):
    """Launch headless chromium, falling back to an already-installed browser.

    Playwright's managed cache can resolve under a redirected LOCALAPPDATA
    (e.g. a Wondershare pup-sandbox) where no browser is installed. In that
    case locate the workstation's real ms-playwright install (the reviewer-
    verified binary) via executable_path. This only finds an already-installed
    browser; no approval is bypassed. (Same convention as
    tests/test_impact_confirm_ui.py / tests/test_task_recovery_drawer_ui.py.)
    """
    try:
        return pw.chromium.launch(headless=True)
    except Exception:
        pass
    bases = []
    env_dir = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_dir:
        p = pathlib.Path(env_dir)
        bases.append(p if p.name == "ms-playwright" else p / "ms-playwright")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        bases.append(pathlib.Path(local_appdata) / "ms-playwright")
    bases.append(pathlib.Path(r"C:\Users\Dion\AppData\Local\ms-playwright"))
    seen = set()
    for base in bases:
        for pattern in (
            "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe",
            "chromium-*/chrome-win/chrome.exe",
        ):
            for exe in sorted(base.glob(pattern)):
                if str(exe) in seen:
                    continue
                seen.add(str(exe))
                try:
                    return pw.chromium.launch(headless=True, executable_path=str(exe))
                except Exception:
                    continue
    raise unittest.SkipTest(
        "no installed chromium found (default Playwright cache, PLAYWRIGHT_BROWSERS_PATH, "
        r"LOCALAPPDATA and C:\Users\Dion\AppData\Local\ms-playwright all checked)"
    )


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestInitiativeViewsPlaywright(_InitiativeViewsHermeticMixin, unittest.TestCase):
    """Chromium E2E verification of the Active/Completed views and detail overlay."""

    # -- shared helpers ---------------------------------------------------

    def _track_page_errors(self, page):
        """Collect pageerror, console-error and HTTP >= 400 events for one page."""
        page_errors: list[str] = []
        console_errors: list[str] = []
        bad_http: list[str] = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.on(
            "console",
            lambda msg: console_errors.append(
                f"{msg.type}: {msg.text} @ {msg.location.get('url', '')}"
            )
            if msg.type == "error"
            else None,
        )
        page.on(
            "response",
            lambda resp: bad_http.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
        )
        return page_errors, console_errors, bad_http

    def _open_tasks_view(self, page, wait_filter: str = "wp-init-active2") -> None:
        """Navigate to the Tasks view via JS clicks and wait for one pill.

        Pills are waited for in the ``attached`` state: on auto-collapsed
        viewports the collapsible body is ``visibility: hidden``, so they are
        present in the DOM but never "visible" to Playwright.
        """
        page.evaluate(
            """() => {
                const cmd = document.querySelector('#navTabs [data-view="command"]');
                if (cmd) cmd.click();
                const t = document.querySelector('#commandSidebar [data-view="tasks"]');
                if (t) t.click();
            }"""
        )
        page.wait_for_selector(
            f'#beadsInitPills .beads-init-pill[data-epic-filter="{wait_filter}"]',
            state="attached",
            timeout=20000,
        )

    def _pill_order(self, page):
        return page.evaluate(
            "() => Array.from(document.querySelectorAll('#beadsInitPills .beads-init-pill[data-epic-filter]'))"
            ".map((el) => el.getAttribute('data-epic-filter'))"
        )

    def _wait_pill_order(self, page, expected, timeout: int = 10000) -> None:
        expected = list(expected)
        page.wait_for_function(
            """(expected) => {
                const els = document.querySelectorAll('#beadsInitPills .beads-init-pill[data-epic-filter]');
                const got = Array.from(els).map((el) => el.getAttribute('data-epic-filter'));
                return JSON.stringify(got) === JSON.stringify(expected);
            }""",
            arg=expected,
            timeout=timeout,
        )

    def _pill_text(self, page, epic_filter: str):
        return page.evaluate(
            """(fid) => {
                const el = document.querySelector('#beadsInitPills [data-epic-filter="' + fid + '"]');
                return el ? el.textContent : null;
            }""",
            epic_filter,
        )

    def _pill_active(self, page, epic_filter: str):
        return page.evaluate(
            """(fid) => {
                const el = document.querySelector('#beadsInitPills [data-epic-filter="' + fid + '"]');
                return el ? el.classList.contains('active') : null;
            }""",
            epic_filter,
        )

    def _toggle_state(self, page):
        return page.evaluate(
            """() => {
                const wrap = document.querySelector('#beadsInitHeader .beads-init-view-toggle');
                const btns = wrap ? Array.from(wrap.querySelectorAll('.beads-init-toggle-btn')) : [];
                let ls = null;
                try { ls = localStorage.getItem('wolfeden.initiativesViewMode'); } catch (_) {}
                return {
                    present: !!wrap,
                    modes: btns.map((b) => b.getAttribute('data-view-mode')),
                    labels: btns.map((b) => b.textContent.trim()),
                    pressed: btns.map((b) => b.getAttribute('aria-pressed')),
                    activeClasses: btns.map((b) => b.classList.contains('is-active')),
                    lsValue: ls,
                };
            }"""
        )

    def _wait_mode(self, page, mode: str, timeout: int = 10000) -> None:
        page.wait_for_function(
            """(mode) => {
                const btn = document.querySelector('#beadsInitHeader .beads-init-toggle-btn[data-view-mode="' + mode + '"]');
                return !!btn && btn.getAttribute('aria-pressed') === 'true';
            }""",
            arg=mode,
            timeout=timeout,
        )

    def _set_mode(self, page, mode: str) -> None:
        page.evaluate(
            """(mode) => {
                const btn = document.querySelector('#beadsInitHeader .beads-init-view-toggle .beads-init-toggle-btn[data-view-mode="' + mode + '"]');
                if (btn) btn.click();
            }""",
            mode,
        )

    def _open_detail_via_chip(self, page, epic_id: str) -> None:
        page.evaluate(
            """(id) => {
                const pill = document.querySelector('#beadsInitPills [data-epic-filter="' + id + '"]');
                const chip = pill ? pill.querySelector('.beads-init-pill-id') : null;
                if (chip) chip.click();
            }""",
            epic_id,
        )

    def _wait_overlay(self, page, timeout: int = 20000) -> None:
        page.wait_for_selector("#initiativeDetailView.open", state="visible", timeout=timeout)

    def _overlay_state(self, page):
        return page.evaluate(
            """() => {
                const root = document.getElementById('initiativeDetailView');
                if (!root) return { present: false };
                const text = (sel) => { const el = root.querySelector(sel); return el ? el.textContent.trim() : null; };
                const act = root.querySelector('[data-act="close-reopen"]');
                const pb = root.querySelector('[role="progressbar"]');
                const err = root.querySelector('.initiative-detail-error');
                const chips = Array.from(root.querySelectorAll('.initiative-detail-chip'));
                const upd = chips.find((c) => c.textContent.includes('Updated'));
                return {
                    present: true,
                    open: root.classList.contains('open') && !root.hidden,
                    hash: location.hash,
                    crumb: text('.initiative-detail-crumb'),
                    title: text('.initiative-detail-title'),
                    statusChip: text('.initiative-detail-status-chip'),
                    bodyText: text('.initiative-detail-body'),
                    progressAria: pb ? pb.getAttribute('aria-valuenow') : null,
                    childIds: Array.from(root.querySelectorAll('[data-initiative-child]')).map((el) => el.getAttribute('data-initiative-child')),
                    childTitles: Array.from(root.querySelectorAll('.initiative-detail-child-title')).map((el) => el.textContent.trim()),
                    tileCount: root.querySelectorAll('.initiative-detail-tile').length,
                    actLabel: act ? act.textContent.trim() : null,
                    actHidden: act ? act.hidden : null,
                    actDanger: act ? act.classList.contains('danger') : null,
                    chipText: text('.initiative-detail-id-chip'),
                    errHidden: err ? err.hidden : null,
                    errText: err ? err.textContent.trim() : null,
                    hasRetry: !!root.querySelector('[data-act="retry"]'),
                    updatedChip: upd ? upd.textContent.trim() : null,
                };
            }"""
        )

    def _assert_clean(self, page_errors, console_errors, label: str, bad_http=None) -> None:
        self.assertEqual(page_errors, [], f"{label}: page errors")
        self.assertEqual(
            _real_console_errors(console_errors),
            [],
            f"{label}: console errors (raw: {console_errors})",
        )
        if bad_http is not None:
            self.assertEqual(bad_http, [], f"{label}: unexpected HTTP >= 400: {bad_http}")

    def _wait_collapsed(self, page, collapsed: bool, timeout: int = 10000) -> None:
        want = "true" if collapsed else "false"
        page.wait_for_function(
            """(want) => {
                const b = document.getElementById('beadsInitiativeBar');
                return !!b && b.getAttribute('data-collapsed') === want;
            }""",
            arg=want,
            timeout=timeout,
        )

    def _toggle_collapse(self, page) -> None:
        """JS click: at <= 540px the drawer overlaps pointer hit-tests."""
        page.evaluate("() => document.getElementById('beadsInitCollapseBtn').click()")

    def _overflow_metrics(self, page):
        return page.evaluate(
            """() => {
                const bar = document.getElementById('beadsInitiativeBar');
                const toggle = document.querySelector('#beadsInitHeader .beads-init-view-toggle');
                return {
                    docScroll: document.documentElement.scrollWidth,
                    innerWidth: window.innerWidth,
                    barRight: bar ? bar.getBoundingClientRect().right : 0,
                    toggleRight: toggle ? toggle.getBoundingClientRect().right : 0,
                    toggleWidth: toggle ? toggle.getBoundingClientRect().width : 0,
                };
            }"""
        )

    # -- 1. Active default: completed work hidden, toggle counts ------------

    def test_active_default_hides_completed_and_toggle_counts(self):
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                ctx = browser.new_context(viewport=dict(DESKTOP_VIEWPORT))
                page = ctx.new_page()
                page_errors, console_errors, bad_http = self._track_page_errors(page)
                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self._open_tasks_view(page)

                    # The segmented toggle exists inside #beadsInitHeader with
                    # mode-independent counts over ALL epics.
                    state = self._toggle_state(page)
                    self.assertTrue(state["present"], "toggle must be injected into the bar header")
                    self.assertEqual(state["modes"], ["active", "completed"])
                    self.assertEqual(state["labels"], ["Active (2)", "Completed (2)"])
                    self.assertEqual(state["pressed"], ["true", "false"])
                    self.assertEqual(state["activeClasses"], [True, False])
                    self.assertIsNone(state["lsValue"], "default mode must not write localStorage")

                    # Badge counts every initiative; the pill list shows only
                    # active ones, sorted newest last-updated first.
                    badge = page.evaluate(
                        "() => document.getElementById('beadsInitCountBadge').textContent"
                    )
                    self.assertEqual(badge, "4")
                    self.assertEqual(self._pill_order(page), EXPECTED_ACTIVE_PILL_ORDER)
                    all_text = self._pill_text(page, "all")
                    self.assertIn("6 beads", all_text)
                    kestrel_text = self._pill_text(page, "wp-init-active2")
                    self.assertIn("Kestrel Onboarding", kestrel_text)
                    self.assertIn("0/1 " + MID_DOT + " 0%", kestrel_text)
                    solar_text = self._pill_text(page, "wp-init-active")
                    self.assertIn("0/2 " + MID_DOT + " 0%", solar_text)

                    # Viewer-local last-updated stamps ride along on every pill.
                    for fid in ("wp-init-active2", "wp-init-active"):
                        stamp = page.evaluate(
                            """(fid) => {
                                const el = document.querySelector('#beadsInitPills [data-epic-filter="' + fid + '"] .beads-init-pill-updated');
                                return el ? { text: el.textContent.trim(), title: el.getAttribute('title') } : null;
                            }""",
                            fid,
                        )
                        self.assertIsNotNone(stamp, f"{fid}: pill must carry a last-updated stamp")
                        self.assertTrue(stamp["text"], f"{fid}: stamp text must not be empty")
                        self.assertTrue(
                            (stamp["title"] or "").startswith("Last updated "),
                            f"{fid}: stamp tooltip must be 'Last updated ...', got {stamp['title']!r}",
                        )

                    # The quick switcher lists the same active-mode order.
                    quick = page.evaluate(
                        "() => Array.from(document.querySelectorAll('#beadsInitQuickSelect option')).map((o) => o.value)"
                    )
                    self.assertEqual(quick, EXPECTED_ACTIVE_QUICK_OPTIONS)

                    self._assert_clean(page_errors, console_errors, "active-default", bad_http)
                finally:
                    ctx.close()
            finally:
                browser.close()

    # -- 2. Completed toggle: swap, persistence, stale-filter reset ----------

    def test_completed_toggle_swaps_lists_persists_and_resets_stale_filter(self):
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                ctx = browser.new_context(viewport=dict(DESKTOP_VIEWPORT))
                page = ctx.new_page()
                page_errors, console_errors, bad_http = self._track_page_errors(page)
                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self._open_tasks_view(page)

                    # Filter the board onto Solar first, so the mode swap has a
                    # stale initiative filter to reset.
                    page.evaluate(
                        "() => document.querySelector('#beadsInitPills [data-epic-filter=\"wp-init-active\"]').click()"
                    )
                    page.wait_for_function(
                        """() => {
                            const el = document.querySelector('#beadsInitPills [data-epic-filter="wp-init-active"]');
                            return !!el && el.classList.contains('active');
                        }""",
                        timeout=10000,
                    )

                    # One click swaps to the completed list (sorted by stamp).
                    self._set_mode(page, "completed")
                    self._wait_mode(page, "completed")
                    self._wait_pill_order(page, EXPECTED_COMPLETED_PILL_ORDER)
                    harbor_text = self._pill_text(page, "wp-init-done")
                    self.assertIn("Harbor Migration", harbor_text)
                    self.assertIn("2/2 " + MID_DOT + " 100%", harbor_text)
                    legacy_text = self._pill_text(page, "wp-init-closed")
                    self.assertIn("Legacy Cleanup", legacy_text)
                    # The active pills are gone, and the stale Solar filter fell
                    # back to "all".
                    self.assertIsNone(
                        page.evaluate(
                            "() => document.querySelector('#beadsInitPills [data-epic-filter=\"wp-init-active\"]')"
                        ),
                        "active pills must not render in completed mode",
                    )
                    self.assertTrue(self._pill_active(page, "all"), "stale filter must reset to all")
                    select_value = page.evaluate(
                        "() => document.getElementById('beadsInitQuickSelect').value"
                    )
                    self.assertEqual(select_value, "all")
                    quick = page.evaluate(
                        "() => Array.from(document.querySelectorAll('#beadsInitQuickSelect option')).map((o) => o.value)"
                    )
                    self.assertEqual(quick, EXPECTED_COMPLETED_QUICK_OPTIONS)

                    state = self._toggle_state(page)
                    self.assertEqual(state["pressed"], ["false", "true"])
                    self.assertEqual(state["activeClasses"], [False, True])
                    self.assertEqual(
                        state["lsValue"], "completed", "mode choice must persist to localStorage"
                    )

                    # Reload: the stored mode wins and the completed list renders.
                    page.reload(wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self._open_tasks_view(page, wait_filter="wp-init-done")
                    self._wait_pill_order(page, EXPECTED_COMPLETED_PILL_ORDER)
                    state = self._toggle_state(page)
                    self.assertEqual(state["pressed"], ["false", "true"])
                    self.assertEqual(state["lsValue"], "completed")

                    # And back to active: the active list returns, in stamp order.
                    self._set_mode(page, "active")
                    self._wait_mode(page, "active")
                    self._wait_pill_order(page, EXPECTED_ACTIVE_PILL_ORDER)
                    self.assertEqual(self._toggle_state(page)["lsValue"], "active")

                    self._assert_clean(page_errors, console_errors, "toggle-swap", bad_http)
                finally:
                    ctx.close()
            finally:
                browser.close()

    # -- 3. Chip click: detail overlay, children routing, Back ---------------

    def test_chip_opens_detail_view_with_children_and_back(self):
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                ctx = browser.new_context(viewport=dict(DESKTOP_VIEWPORT))
                page = ctx.new_page()
                page_errors, console_errors, bad_http = self._track_page_errors(page)
                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self._open_tasks_view(page)

                    # The pill ID chip opens the detail view (the pill body
                    # still filters the board, which this click must not do).
                    self._open_detail_via_chip(page, "wp-init-active2")
                    self._wait_overlay(page)
                    # Wait for the rollup fetch to land before reading state:
                    # the crumb/title show the id fallback while loading.
                    page.wait_for_function(
                        "() => { const el = document.querySelector('#initiativeDetailView .initiative-detail-title');"
                        " return !!el && el.textContent.trim() === 'Kestrel Onboarding'; }",
                        timeout=20000,
                    )
                    state = self._overlay_state(page)
                    self.assertTrue(state["open"])
                    self.assertEqual(state["hash"], "#initiative=wp-init-active2")
                    self.assertEqual(state["crumb"], "Initiatives / Kestrel Onboarding")
                    self.assertEqual(state["title"], "Kestrel Onboarding")
                    self.assertEqual(state["statusChip"], "Open")
                    self.assertEqual(state["progressAria"], "0")
                    self.assertEqual(state["childIds"], ["wp-kestrel-1"])
                    self.assertEqual(state["childTitles"], ["Kestrel kickoff checklist"])
                    self.assertGreater(state["tileCount"], 0, "metrics tiles must render")
                    self.assertEqual(state["actLabel"], "Close")
                    self.assertFalse(state["actHidden"])
                    self.assertTrue(state["actDanger"], "Close must carry the danger class")
                    self.assertEqual(state["chipText"], "wp-init-active…", "chip shows the truncated id")
                    self.assertTrue(
                        (state["updatedChip"] or "").startswith("Updated "),
                        f"rollup must show the local Updated stamp, got {state['updatedChip']!r}",
                    )
                    # The board filter must NOT have changed (chip click is
                    # intercepted before the bar's filter listener).
                    self.assertEqual(
                        self._pill_active(page, "wp-init-active2"), False,
                        "chip click must not activate the pill filter",
                    )

                    # Back closes the overlay and clears the hash.
                    page.evaluate(
                        "() => document.querySelector('#initiativeDetailView [data-act=\"back\"]').click()"
                    )
                    page.wait_for_function(
                        "() => { const r = document.getElementById('initiativeDetailView');"
                        " return !!r && !r.classList.contains('open'); }",
                        timeout=10000,
                    )
                    page.wait_for_function("() => location.hash === ''", timeout=10000)

                    # A child row routes to the bead deep link and closes the overlay.
                    self._open_detail_via_chip(page, "wp-init-active2")
                    self._wait_overlay(page)
                    page.wait_for_function(
                        "() => document.querySelector('#initiativeDetailView [data-initiative-child=\"wp-kestrel-1\"]')",
                        timeout=10000,
                    )
                    page.evaluate(
                        "() => document.querySelector('#initiativeDetailView [data-initiative-child=\"wp-kestrel-1\"]').click()"
                    )
                    page.wait_for_function("() => location.hash === '#bead=wp-kestrel-1'", timeout=10000)
                    page.wait_for_function(
                        "() => { const r = document.getElementById('initiativeDetailView');"
                        " return !!r && !r.classList.contains('open'); }",
                        timeout=10000,
                    )

                    self._assert_clean(page_errors, console_errors, "detail-chip", bad_http)
                finally:
                    ctx.close()
            finally:
                browser.close()

    # -- 4. Deep link on load, Escape, Copy ID -------------------------------

    def test_deep_link_escape_and_copy_id(self):
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                ctx = browser.new_context(viewport=dict(DESKTOP_VIEWPORT))
                ctx.grant_permissions(["clipboard-read", "clipboard-write"])
                page = ctx.new_page()
                page_errors, console_errors, bad_http = self._track_page_errors(page)
                try:
                    page.goto(
                        self.base_url + "/#initiative=wp-init-active",
                        wait_until="domcontentloaded",
                    )
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    # The deep link opens the overlay during page load.
                    self._wait_overlay(page)
                    page.wait_for_function(
                        "() => { const el = document.querySelector('#initiativeDetailView .initiative-detail-title');"
                        " return !!el && el.textContent.trim() === 'Solar Rollout'; }",
                        timeout=20000,
                    )
                    state = self._overlay_state(page)
                    self.assertEqual(state["statusChip"], "Open")
                    self.assertEqual(
                        sorted(state["childIds"]), ["wp-solar-1", "wp-solar-2"]
                    )
                    self.assertEqual(state["progressAria"], "0")

                    # The bar behind still renders (toggle injected, active mode).
                    self._open_tasks_view(page)
                    self._wait_pill_order(page, EXPECTED_ACTIVE_PILL_ORDER)

                    # Copy ID: granted clipboard gets the full (untruncated) id.
                    page.evaluate(
                        "() => document.querySelector('#initiativeDetailView [data-act=\"copy-id\"]').click()"
                    )
                    page.wait_for_function(
                        "() => { const el = document.querySelector('#initiativeDetailView [data-act=\"copy-id\"]');"
                        " return !!el && el.textContent === 'Copied'; }",
                        timeout=5000,
                    )
                    clip = page.evaluate("() => navigator.clipboard.readText()")
                    self.assertEqual(clip, "wp-init-active")

                    # Escape closes the overlay and clears the hash.
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => { const r = document.getElementById('initiativeDetailView');"
                        " return !!r && !r.classList.contains('open'); }",
                        timeout=10000,
                    )
                    page.wait_for_function("() => location.hash === ''", timeout=10000)

                    self._assert_clean(page_errors, console_errors, "deep-link", bad_http)
                finally:
                    ctx.close()
            finally:
                browser.close()

    # -- 5. Completed-mode Reopen label + unknown-initiative error banner ----

    def test_completed_mode_reopen_label_and_unknown_error_banner(self):
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                ctx = browser.new_context(viewport=dict(DESKTOP_VIEWPORT))
                page = ctx.new_page()
                page_errors, console_errors, bad_http = self._track_page_errors(page)
                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self._open_tasks_view(page)
                    self._set_mode(page, "completed")
                    self._wait_mode(page, "completed")
                    self._wait_pill_order(page, EXPECTED_COMPLETED_PILL_ORDER)

                    # Closed epic: the action flips to Reopen (not danger-styled).
                    self._open_detail_via_chip(page, "wp-init-closed")
                    self._wait_overlay(page)
                    page.wait_for_function(
                        "() => { const el = document.querySelector('#initiativeDetailView .initiative-detail-title');"
                        " return !!el && el.textContent.trim() === 'Legacy Cleanup'; }",
                        timeout=20000,
                    )
                    state = self._overlay_state(page)
                    self.assertEqual(state["statusChip"], "Closed")
                    self.assertEqual(state["actLabel"], "Reopen")
                    self.assertFalse(state["actDanger"], "Reopen must not carry the danger class")
                    self.assertEqual(state["childIds"], [])
                    self.assertIn("No child beads yet.", state["bodyText"])
                    self.assertIn("0/0 children", state["bodyText"])

                    # Back, then an unknown deep link shows the error banner + Retry.
                    page.evaluate(
                        "() => document.querySelector('#initiativeDetailView [data-act=\"back\"]').click()"
                    )
                    page.wait_for_function(
                        "() => { const r = document.getElementById('initiativeDetailView');"
                        " return !!r && !r.classList.contains('open'); }",
                        timeout=10000,
                    )
                    page.evaluate("() => { location.hash = '#initiative=wp-init-nope'; }")
                    page.wait_for_function(
                        "() => { const el = document.querySelector('#initiativeDetailView .initiative-detail-error');"
                        " return !!el && !el.hidden; }",
                        timeout=20000,
                    )
                    state = self._overlay_state(page)
                    self.assertEqual(state["errText"].split("Retry")[0].strip(), "Initiative not found.")
                    self.assertTrue(state["hasRetry"], "the error banner must offer Retry")
                    self.assertTrue(
                        bad_http and all("wp-init-nope" in entry for entry in bad_http),
                        f"only the expected 404 for wp-init-nope may appear: {bad_http}",
                    )

                    # The intentional 404 deep link logs the browser's generic
                    # "Failed to load resource" console error. The bad_http
                    # assertion above pins every 4xx to wp-init-nope; keep only
                    # that expected resource noise out of the clean-console check.
                    unexpected_console = [
                        c for c in console_errors
                        if not ("Failed to load resource" in c and "wp-init-nope" in c)
                    ]
                    self._assert_clean(page_errors, unexpected_console, "reopen-label")
                finally:
                    ctx.close()
            finally:
                browser.close()

    # -- 6. Viewer-local TZ, dark/light parity, 390px overflow ----------------

    def test_viewer_local_timezone_theme_parity_and_mobile_overflow(self):
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                # (a) America/New_York: the pill tooltip must equal what the
                # page's own Intl produces from the backend stamp.
                ctx = browser.new_context(
                    viewport=dict(DESKTOP_VIEWPORT), timezone_id="America/New_York"
                )
                page = ctx.new_page()
                page_errors, console_errors, bad_http = self._track_page_errors(page)
                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self._open_tasks_view(page)
                    tz_result = page.evaluate(
                        """async () => {
                            const res = await fetch('/api/beads?project_id=proj_smoke&enriched=1');
                            const data = await res.json();
                            const rows = (data && data.beads) || [];
                            const row = rows.find((b) => b && b.id === 'wp-init-active2');
                            const iso = row && row.wolfeden ? row.wolfeden.last_updated_at : null;
                            if (!iso) return { iso: null };
                            const fmt = new Intl.DateTimeFormat(undefined, {
                                month: 'short', day: 'numeric', year: 'numeric',
                                hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
                            });
                            const expectedFull = 'Last updated ' + fmt.format(new Date(iso));
                            const chip = document.querySelector('#beadsInitPills [data-epic-filter="wp-init-active2"] .beads-init-pill-updated');
                            return {
                                iso,
                                expectedFull,
                                chipTitle: chip ? chip.getAttribute('title') : null,
                                chipText: chip ? chip.textContent.trim() : null,
                            };
                        }"""
                    )
                    self.assertIsNotNone(tz_result.get("iso"), "in-page fetch must expose the stamp")
                    self.assertEqual(
                        tz_result["chipTitle"], tz_result["expectedFull"],
                        "pill tooltip must match the page's own viewer-local Intl output",
                    )
                    self.assertTrue(tz_result["chipText"], "pill stamp text must not be empty")

                    # (b) Dark/light parity: the overlay restyles from tokens only.
                    self._open_detail_via_chip(page, "wp-init-active2")
                    self._wait_overlay(page)
                    page.wait_for_function(
                        "() => { const el = document.querySelector('#initiativeDetailView .initiative-detail-title');"
                        " return !!el && el.textContent.trim() === 'Kestrel Onboarding'; }",
                        timeout=20000,
                    )
                    dark = page.evaluate(
                        """() => {
                            const shell = document.querySelector('#initiativeDetailView .initiative-detail-shell');
                            const title = document.querySelector('#initiativeDetailView .initiative-detail-title');
                            return {
                                shell: getComputedStyle(shell).backgroundColor,
                                title: getComputedStyle(title).color,
                            };
                        }"""
                    )
                    page.evaluate(LIGHT_THEME_EVALUATE)
                    light = page.evaluate(
                        """() => {
                            const shell = document.querySelector('#initiativeDetailView .initiative-detail-shell');
                            const title = document.querySelector('#initiativeDetailView .initiative-detail-title');
                            return {
                                shell: getComputedStyle(shell).backgroundColor,
                                title: getComputedStyle(title).color,
                            };
                        }"""
                    )
                    self.assertNotEqual(
                        dark["shell"], light["shell"], "overlay shell must restyle in light theme"
                    )
                    self.assertNotEqual(
                        dark["title"], light["title"], "overlay title must restyle in light theme"
                    )
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => { const r = document.getElementById('initiativeDetailView');"
                        " return !!r && !r.classList.contains('open'); }",
                        timeout=10000,
                    )
                    self._assert_clean(page_errors, console_errors, "tz+theme", bad_http)
                finally:
                    ctx.close()

                # (c) Phone width: the header wraps (no overflow) and the
                # overlay sheet fits the viewport.
                ctx = browser.new_context(viewport=dict(MOBILE_VIEWPORT))
                page = ctx.new_page()
                page_errors, console_errors, bad_http = self._track_page_errors(page)
                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self._open_tasks_view(page)
                    # <= 1180px auto-collapses; expand so the header row (with
                    # the toggle) is measured in its widest state.
                    self._toggle_collapse(page)
                    self._wait_collapsed(page, False)
                    metrics = self._overflow_metrics(page)
                    self.assertLessEqual(
                        metrics["docScroll"], metrics["innerWidth"] + 1,
                        f"[mobile-header] document overflow: {metrics}",
                    )
                    self.assertLessEqual(
                        metrics["barRight"], metrics["innerWidth"] + 1,
                        f"[mobile-header] bar overflow: {metrics}",
                    )
                    self.assertLessEqual(
                        metrics["toggleRight"], metrics["innerWidth"] + 1,
                        f"[mobile-header] toggle overflow: {metrics}",
                    )
                    self.assertGreater(metrics["toggleWidth"], 0, "toggle must be visible at 390px")

                    page.evaluate("() => { location.hash = '#initiative=wp-init-active'; }")
                    self._wait_overlay(page)
                    shell_metrics = page.evaluate(
                        """() => {
                            const shell = document.querySelector('#initiativeDetailView .initiative-detail-shell');
                            const r = shell.getBoundingClientRect();
                            return {
                                width: r.width, right: r.right,
                                scrollWidth: shell.scrollWidth, clientWidth: shell.clientWidth,
                                docScroll: document.documentElement.scrollWidth,
                                innerWidth: window.innerWidth,
                            };
                        }"""
                    )
                    self.assertLessEqual(
                        shell_metrics["width"], shell_metrics["innerWidth"] + 1,
                        f"[mobile-overlay] shell wider than viewport: {shell_metrics}",
                    )
                    self.assertLessEqual(
                        shell_metrics["scrollWidth"], shell_metrics["clientWidth"] + 1,
                        f"[mobile-overlay] shell content overflows: {shell_metrics}",
                    )
                    self.assertLessEqual(
                        shell_metrics["docScroll"], shell_metrics["innerWidth"] + 1,
                        f"[mobile-overlay] document overflow: {shell_metrics}",
                    )
                    self._assert_clean(page_errors, console_errors, "mobile", bad_http)
                finally:
                    ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)