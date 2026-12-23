#!/usr/bin/env python3
"""Hermetic structure, Node pure-function, and Playwright Dark/Light tests for
the Drop Recovery Audit Drawer wiring (wp-06a.18):

1. Per-row Dismiss / Resolve buttons hitting the wp-4y0.25 endpoints
   (/api/task-recovery/drops/<id>/dismiss|resolve) with disabled-while-pending
   states, a live action status line, and clean drawer + KPI refresh.
2. The Bulk Dismiss #den button (scope-based /bulk-dismiss — the #den
   infrastructure queue only, never project work).
3. Separate project_open_drops vs den_pending_cards counts in the Cockpit KPI
   pill, Tasks metrics line and pill tooltip (accessible labels).
4. Error-state handling (server 5xx surfaces a danger status and unlocks the
   buttons), dark/light theme parity (CSS tokens only), and the strict
   Monolith Freeze on index.html.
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
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
UI_JS = WOLFEDEN_DIR / "js" / "task-recovery-ui.js"
UI_CSS = WOLFEDEN_DIR / "css" / "task-recovery-ui.css"
FREEZE_CHECKER = ROOT / "scripts" / "check-monolith-freeze.py"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import server as _srv  # noqa: E402
import task_recovery as _task_recovery  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)


def _iso_hours_ago(hours: float) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _real_profile_ms_playwright() -> str:
    """The per-user ms-playwright cache under the *real* OS profile.

    The Gate0 test sandbox redirects LOCALAPPDATA/USERPROFILE into a
    throwaway temp dir, so env vars alone can point at an empty mirror.
    CSIDL_PROFILE (same trick as tests/test_bead_attachments_browser.py)
    returns the true Windows profile directory regardless of env redirection.
    """
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_PROFILE = 0x0028 — real user profile dir, ignores env vars
        if (ctypes.windll.shell32.SHGetFolderPathW(None, 0x0028, None, 0, buf) == 0
                and buf.value):
            return str(pathlib.Path(buf.value) / "AppData" / "Local" / "ms-playwright")
    except Exception:
        pass
    return ""


def _launch_headless_chromium(pw):
    """Headless chromium launch that survives the pup sandbox.

    wp-ew5.2 test convention (tests/test_bead_attachments_browser.py,
    tests/test_impact_confirm_ui.py): under a redirected LOCALAPPDATA (e.g. a
    Wondershare pup-sandbox) the Playwright managed cache resolves to an empty
    mirror, so the plain launch fails. Fall back to locating an
    already-installed browser via executable_path from the same candidate
    bases. This only finds an already-installed browser; no approval is
    bypassed. When no candidate holds chromium the test skips with the reason.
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
    real_profile = _real_profile_ms_playwright()
    if real_profile:
        bases.append(pathlib.Path(real_profile))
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
        "LOCALAPPDATA and the real OS profile cache were all checked)"
    )


def _ledger_row(ledger_path: pathlib.Path, drop_id: str) -> dict:
    for row in _task_recovery.load_drops_ledger(ledger_path):
        if str(row.get("id") or "") == drop_id:
            return row
    raise AssertionError(f"drop {drop_id} missing from the ledger")


def _status_text(page) -> str:
    return page.evaluate(
        '() => document.getElementById("trActionStatus")?.textContent || ""'
    )


def _status_kind(page) -> str:
    return page.evaluate(
        '() => document.getElementById("trActionStatus")?.className || ""'
    )


def _all_action_buttons_disabled(page) -> bool:
    return page.evaluate("""() => {
        const bulk = document.getElementById("trBulkDenDismissBtn");
        const rows = document.querySelectorAll('#trRecentDropsList [data-tr-action]');
        if (!bulk || bulk.disabled === false) return false;
        if (rows.length === 0) return false;
        for (const b of rows) if (b.disabled === false) return false;
        return true;
    }""")


# Pre-existing, unrelated page noise: packages/wolfeden/js/bead-attachments.js:84
# carries a malformed paperclip SVG path ("...L3.6 7.a5.3 ..." — Chromium rejects
# the "7.a" token, "Expected number"). Verified on a plain hermetic page load with
# zero task-recovery interaction (bisected), so it is not this feature's doing;
# a follow-up Bead is filed for that module. Filtered here so the console
# assertions catch only errors involving the drawer work.
_PREEXISTING_SVG_NOISE = "<path> attribute d: Expected number"
# The deliberate phase-D 500 route makes Chromium log the failed resource load.
_EXPECTED_5XX_NOISE = ("Failed to load resource", "status of 500")


def _python_exe() -> str:
    """A spawnable interpreter for subprocesses.

    Under the Gate0 pup sandbox ``sys.executable`` can be a redirected path
    that no longer exists (WinError 2 on spawn), so fall back to PATH.
    """
    exe = sys.executable or ""
    if exe and os.path.exists(exe):
        return exe
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found:
            return found
    return exe or "python"


def _unexpected_console_errors(messages: list[str]) -> list[str]:
    out = []
    for m in messages:
        if _PREEXISTING_SVG_NOISE in m:
            continue
        if any(s in m for s in _EXPECTED_5XX_NOISE):
            continue
        out.append(m)
    return out


CONTRAST_JS = """() => {
    function parseRgb(s) {
        const m = String(s || "").match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
        return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
    }
    function relLum(rgb) {
        const a = rgb.map(v => {
            const c = v / 255;
            return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
    }
    const panel = document.querySelector("#taskRecoveryDrawer .tr-drawer-panel");
    const btn = document.getElementById("trBulkDenDismissBtn");
    if (!panel || !btn) return 0;
    const bg = parseRgb(getComputedStyle(panel).backgroundColor);
    const fg = parseRgb(getComputedStyle(btn).color);
    if (!bg || !fg) return 0;
    const l1 = Math.max(relLum(bg), relLum(fg));
    const l2 = Math.min(relLum(bg), relLum(fg));
    return (l1 + 0.05) / (l2 + 0.05);
}"""


class TestDrawerActionsStaticStructure(unittest.TestCase):
    """Static hygiene, wiring markers, and the strict Monolith Freeze check."""

    def test_css_file_hygiene_and_theme_tokens(self) -> None:
        raw = UI_CSS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "task-recovery-ui.css must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "task-recovery-ui.css must use LF endings")
        text = raw.decode("utf-8")

        for selector in (
            ".tr-section-head",
            ".tr-action-status",
            ".tr-bulk-den-btn",
            ".tr-drop-actions",
            ".tr-drop-action-btn",
            ".tr-chip-den",
            ".tr-status-badge.status-closed",
            "@media (max-width: 520px)",
        ):
            self.assertIn(selector, text, f"missing {selector} in task-recovery-ui.css")

        self.assertIn("var(--", text, "drawer action styles must use theme tokens")
        self.assertNotRegex(
            text, r"#[0-9a-fA-F]{3,8}\b",
            "drawer action styles must never hardcode hex colors (dark/light parity)",
        )

    def test_js_file_hygiene_and_action_wiring(self) -> None:
        raw = UI_JS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "task-recovery-ui.js must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "task-recovery-ui.js must use LF endings")
        text = raw.decode("utf-8")

        # Browser-local timezone rule (wp-ynv.3) must survive the wp-06a.18 edit.
        self.assertIn("Intl.DateTimeFormat", text)
        self.assertNotIn("America/Los_Angeles", text, "must never hardcode PT timezone")

        # wp-4y0.25 endpoint wiring + KPI separation keys.
        for marker in (
            '"/api/task-recovery/drops"',
            '"/bulk-dismiss"',
            "data-tr-action",
            "data-drop-id",
            "trBulkDenDismissBtn",
            "trActionStatus",
            "project_open_drops_count",
            "den_pending_cards_count",
            'project_id: "den"',
            "only_open: true",
            "ACTIONABLE_DROP_STATUSES",
        ):
            self.assertIn(marker, text, f"missing {marker} in task-recovery-ui.js")

        node = shutil.which("node")
        if node:
            res = subprocess.run([node, "--check", str(UI_JS)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, f"node --check failed: {res.stderr}")

    def test_index_html_markers_and_markup(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for marker in (
            '<link rel="stylesheet" href="/css/task-recovery-ui.css">',
            'class="tr-section-head"',
            'id="trActionStatus"',
            'id="trBulkDenDismissBtn"',
            "Bulk Dismiss #den",
            # Pre-existing wp-ynv.3 markers must survive the wp-06a.18 edit.
            'id="trRecentDropsList"',
            'id="cockpitZeroDropPill"',
            '<script src="/js/task-recovery-ui.js"></script>',
        ):
            self.assertIn(marker, html, f"missing {marker} in index.html")

    def test_monolith_freeze_strict(self) -> None:
        """index.html stays inside the Monolith Freeze budget (CLAUDE.md section 22)."""
        if not FREEZE_CHECKER.exists():
            self.skipTest("check-monolith-freeze.py not present")

        # Working-diff mode: covers uncommitted edits during development.
        res = subprocess.run(
            [_python_exe(), str(FREEZE_CHECKER), "--strict"],
            capture_output=True, text=True, timeout=300, cwd=str(ROOT),
        )
        self.assertEqual(
            res.returncode, 0,
            f"monolith freeze (working diff) failed:\n{res.stdout}\n{res.stderr}",
        )

        # Committed-diff mode: covers the branch against its merge-base with main.
        base = self._merge_base_ref()
        if base:
            res2 = subprocess.run(
                [_python_exe(), str(FREEZE_CHECKER), "--strict", "--base", base],
                capture_output=True, text=True, timeout=300, cwd=str(ROOT),
            )
            self.assertEqual(
                res2.returncode, 0,
                f"monolith freeze (--base {base}) failed:\n{res2.stdout}\n{res2.stderr}",
            )

    @staticmethod
    def _git(*args: str) -> str:
        try:
            res = subprocess.run(
                ["git", *args], capture_output=True, text=True, timeout=60, cwd=str(ROOT),
            )
            if res.returncode == 0:
                return res.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        return ""

    def _merge_base_ref(self) -> str:
        for ref in ("main", "origin/main"):
            if self._git("rev-parse", "--verify", "--quiet", ref + "^{commit}"):
                sha = self._git("merge-base", "HEAD", ref)
                if sha:
                    return sha
        return ""


class TestDrawerActionsNodePureFunctions(unittest.TestCase):
    """Pure-function checks on the shipped module (no DOM, no server)."""

    def _run_node(self, script: str) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        tmp = tempfile.mkdtemp(prefix="wp-06a18-node-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        js_path = pathlib.Path(tmp) / "harness.js"
        js_path.write_text(script, encoding="utf-8", newline="\n")
        res = subprocess.run([node, str(js_path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, f"node harness failed:\n{res.stdout}\n{res.stderr}")
        return res.stdout

    def test_split_kpi_pure_functions(self) -> None:
        script = f"""
const assert = require("assert");
const ui = require({json.dumps(str(UI_JS))});

// --- Split KPI normalization: project drops vs #den pending cards -----------
const k = ui.normalizeKpis({{
    dropped_24h: 1, recovery_rate_pct: 50, active_at_risk_count: 1, unrecovered: 1,
    project_open_drops_count: 3, den_pending_cards_count: 2,
}});
assert.strictEqual(k.projectOpenDrops, 3);
assert.strictEqual(k.denPendingCards, 2);

// Pill, metrics line and tooltip all carry both queues.
assert.ok(ui.buildCockpitPillText(k).includes("3 proj open · 2 #den"), "cockpit pill split segment");
assert.strictEqual(ui.buildOpenSplitSegment(k), "3 proj open · 2 #den");
assert.ok(ui.buildTasksMetricsText(k).includes("3 proj open · 2 #den cards"), "tasks metrics split");
const tip = ui.buildPillTooltip(k);
assert.ok(tip.includes("Project open drops: 3"), "tooltip project line");
assert.ok(tip.includes("#den pending cards: 2"), "tooltip den line");

// --- Backward compat: payloads predating the split keys degrade silently ----
const legacy = ui.normalizeKpis({{
    dropped_24h: 0, recovery_rate_pct: 100, active_at_risk_count: 0, unrecovered: 0,
}});
assert.strictEqual(legacy.projectOpenDrops, null, "unknown must not read as 0");
assert.strictEqual(legacy.denPendingCards, null);
assert.strictEqual(ui.buildCockpitPillText(legacy), "Zero-Drop: 0/24h · 100%");
assert.ok(!ui.buildTasksMetricsText(legacy).includes("proj open"), "legacy metrics stay unchanged");
assert.strictEqual(ui.buildOpenSplitSegment(legacy), "");
assert.ok(!ui.buildPillTooltip(legacy).includes("Project open drops"));

// --- Zero counts still print: a clean queue is information ------------------
const zeros = ui.normalizeKpis({{
    dropped_24h: 0, recovery_rate_pct: 100, active_at_risk_count: 0, unrecovered: 0,
    project_open_drops_count: 0, den_pending_cards_count: 0,
}});
assert.ok(ui.buildTasksMetricsText(zeros).includes("0 proj open · 0 #den cards"));
assert.strictEqual(ui.buildOpenSplitSegment(zeros), "", "both-zero adds no pill segment");
assert.ok(ui.buildPillTooltip(zeros).includes("Project open drops: 0"));

// --- #den row detection mirrors task_recovery._row_is_den --------------------
assert.strictEqual(ui.normalizeDropRow({{ project_id: "den" }}).isDen, true);
assert.strictEqual(ui.normalizeDropRow({{ project_id: "" }}).isDen, true);
assert.strictEqual(ui.normalizeDropRow({{ project_id: "proj_smoke", project_slug: "smoke" }}).isDen, false);

assert.deepStrictEqual(ui.ACTIONABLE_DROP_STATUSES, ["open", "recovering"]);
assert.deepStrictEqual(ui.DEN_PROJECT_IDS, ["", "den"]);

console.log("OK");
"""
        out = self._run_node(script)
        self.assertIn("OK", out)


class TestDrawerActionsPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """Hermetic HTTP + Playwright Dark & Light flows for the drawer actions."""

    def setUp(self) -> None:
        super().setUp()
        self._tr_dir = tempfile.mkdtemp(prefix="wp-06a18-drawer-")
        self._env_keys = (
            _task_recovery.DROPS_LEDGER_PATH_ENV,
            _task_recovery.DROPS_SUMMARY_PATH_ENV,
            _task_recovery.RECOVERY_CONFIG_PATH_ENV,
            _task_recovery.INTAKE_PATH_ENV,
        )
        self._env_backup = {k: os.environ.get(k) for k in self._env_keys}
        self._ledger_path = pathlib.Path(self._tr_dir) / "drops.jsonl"
        self._summary_path = pathlib.Path(self._tr_dir) / "summary.json"
        self._config_path = pathlib.Path(self._tr_dir) / "config.json"
        self._intake_path = pathlib.Path(self._tr_dir) / "intake.jsonl"

        os.environ[_task_recovery.DROPS_LEDGER_PATH_ENV] = str(self._ledger_path)
        os.environ[_task_recovery.DROPS_SUMMARY_PATH_ENV] = str(self._summary_path)
        os.environ[_task_recovery.RECOVERY_CONFIG_PATH_ENV] = str(self._config_path)
        os.environ[_task_recovery.INTAKE_PATH_ENV] = str(self._intake_path)
        _task_recovery._reset_task_recovery_state()

        # Seed: 2 open project drops, 1 open #den decision card, 1 open #den
        # non-card row, 1 recovered project row (read-only audit record).
        seeded_rows = [
            {
                "id": "drop_proj_open_1",
                "dedup_key": "bridge:brg_drawer_p1",
                "status": "open",
                "drop_cause": "bridge_unfiled",
                "summary": "Unfiled P1 handoff for deploy review",
                "project_slug": "smoke",
                "project_id": "proj_smoke",
                "source_thread_id": "harness:drawer-shift7",
                "source_shift": 7,
                "origin_at": _iso_hours_ago(3.0),
                "detected_at": _iso_hours_ago(2.8),
            },
            {
                "id": "drop_proj_open_2",
                "dedup_key": "bridge:brg_drawer_p2",
                "status": "open",
                "drop_cause": "bridge_unfiled",
                "summary": "Second unfiled handoff for the drawer flow",
                "project_slug": "smoke",
                "project_id": "proj_smoke",
                "source_thread_id": "harness:drawer-shift6",
                "source_shift": 6,
                "origin_at": _iso_hours_ago(3.4),
                "detected_at": _iso_hours_ago(3.2),
            },
            {
                "id": "drop_den_card_1",
                "dedup_key": "card:den-card-1",
                "status": "open",
                "is_card": True,
                "card_kind": "decision_card",
                "drop_cause": "unclicked_decision_card",
                "summary": "Orphaned #den decision card awaiting a click",
                "project_slug": "den",
                "project_id": "den",
                "source_thread_id": "",
                "origin_at": _iso_hours_ago(2.9),
                "detected_at": _iso_hours_ago(2.8),
            },
            {
                "id": "drop_den_open_2",
                "dedup_key": "bridge:den-open-2",
                "status": "open",
                "drop_cause": "bridge_unfiled",
                "summary": "Unfiled #den infrastructure handoff",
                "project_slug": "",
                "project_id": "",
                "source_thread_id": "",
                "origin_at": _iso_hours_ago(2.6),
                "detected_at": _iso_hours_ago(2.5),
            },
            {
                "id": "drop_recovered_1",
                "dedup_key": "card:card_drawer_rec",
                "status": "recovered",
                "drop_cause": "shift_rotation",
                "summary": "Orphaned rollout card auto-filed across rotation",
                "project_slug": "smoke",
                "project_id": "proj_smoke",
                "source_thread_id": "harness:drawer-shift5",
                "source_shift": 5,
                "recovery_mode": "auto",
                "recovered_bead_id": "wp-auto99",
                "origin_at": _iso_hours_ago(6.0),
                "detected_at": _iso_hours_ago(5.5),
                "recovered_at": _iso_hours_ago(5.2),
                "latency_min": 18.0,
            },
        ]
        _task_recovery.save_drops_ledger(seeded_rows, self._ledger_path)
        _task_recovery.save_config(dict(_task_recovery.DEFAULT_RECOVERY_CONFIG), self._config_path)

    def tearDown(self) -> None:
        _task_recovery._reset_task_recovery_state()
        for k, prev in self._env_backup.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        shutil.rmtree(self._tr_dir, ignore_errors=True)
        super().tearDown()

    def _add_human_cookie(self, context) -> None:
        """Mutations need a human session: cookie auth mirrors the owner browser."""
        context.add_cookies([{
            "name": _srv.HUMAN_SESSION_COOKIE_NAME,
            "value": _srv._human_session_cookie_value(),
            "url": self.base_url,
        }])

    def _open_drawer_with_rows(self, page) -> None:
        page.evaluate("() => window.WolfeTaskRecoveryUI.openDrawer()")
        page.wait_for_function(
            '() => document.getElementById("taskRecoveryDrawer")?.getAttribute("aria-hidden") === "false"',
            timeout=10000,
        )
        page.wait_for_function(
            '() => (document.getElementById("trRecentDropsList")?.textContent || "")'
            '.includes("Unfiled P1 handoff for deploy review")',
            timeout=15000,
        )

    @staticmethod
    def _row_action_button(drop_id: str, action: str) -> str:
        return (
            '#trRecentDropsList .tr-drop-row[data-drop-id="' + drop_id + '"]'
            + ' button[data-tr-action="' + action + '"]'
        )

    def _wait_action_status(self, page, *, contains: str, kind: str | None = None) -> None:
        predicate = (
            '() => { const s = document.getElementById("trActionStatus");'
            + ' if (!s) return false;'
            + (f' if (!s.classList.contains("{kind}")) return false;' if kind else "")
            + f' return (s.textContent || "").includes({json.dumps(contains)}); }}'
        )
        page.wait_for_function(predicate, timeout=15000)

    def test_dark_flow_per_row_and_bulk_actions(self) -> None:
        if not PLAYWRIGHT_AVAILABLE:
            self.skipTest("playwright not installed")

        console_errors: list[str] = []
        page_errors: list[str] = []

        with sync_playwright() as pw:
            browser = _launch_headless_chromium(pw)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            context.add_init_script('try { localStorage.setItem("wolfeden_theme", "dark"); } catch (_) {}')
            self._add_human_cookie(context)
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            try:
                page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_function("() => Boolean(window.WolfeTaskRecoveryUI)", timeout=15000)

                # -- Phase A: drawer wiring, row buttons, chips, split KPI -----
                self._open_drawer_with_rows(page)

                actionable = page.evaluate("""() => {
                    const rows = Array.from(document.querySelectorAll("#trRecentDropsList .tr-drop-row"));
                    return rows.map(r => ({
                        id: r.getAttribute("data-drop-id"),
                        actions: Array.from(r.querySelectorAll("[data-tr-action]")).map(b => b.getAttribute("data-tr-action")),
                    }));
                }""")
                by_id = {row["id"]: sorted(row["actions"]) for row in actionable}
                for drop_id in ("drop_proj_open_1", "drop_proj_open_2", "drop_den_card_1", "drop_den_open_2"):
                    self.assertEqual(by_id.get(drop_id), ["dismiss", "resolve"], f"row {drop_id} action buttons")
                self.assertEqual(by_id.get("drop_recovered_1"), [], "recovered rows stay read-only")

                # #den rows carry the infrastructure chip; project rows do not.
                den_chip = page.locator(
                    '#trRecentDropsList .tr-drop-row[data-drop-id="drop_den_card_1"] .tr-chip-den')
                self.assertEqual(den_chip.count(), 1)
                self.assertEqual(den_chip.inner_text(), "#den")
                proj_chip = page.locator(
                    '#trRecentDropsList .tr-drop-row[data-drop-id="drop_proj_open_1"] .tr-chip-den')
                self.assertEqual(proj_chip.count(), 0)

                bulk = page.locator("#trBulkDenDismissBtn")
                bulk.wait_for(state="visible", timeout=10000)
                self.assertFalse(bulk.is_disabled())

                # Tasks metrics + cockpit pill split: 2 project opens, 1 den card.
                page.wait_for_function(
                    '() => (document.getElementById("tasksZeroDropMetrics")?.textContent || "")'
                    '.includes("2 proj open · 1 #den cards")',
                    timeout=15000,
                )
                page.wait_for_function(
                    '() => { const p = document.getElementById("cockpitZeroDropPill");'
                    ' const t = p?.getAttribute("aria-label") || "";'
                    ' return t.includes("Project open drops: 2") && t.includes("#den pending cards: 1"); }',
                    timeout=15000,
                )

                # -- Phase B1: per-row Dismiss on a project drop ---------------
                page.locator(self._row_action_button("drop_proj_open_1", "dismiss")).click()
                self._wait_action_status(page, contains="Dismissed drop drop_proj_open_1", kind="is-ok")

                row1 = _ledger_row(self._ledger_path, "drop_proj_open_1")
                self.assertEqual(row1["status"], "dismissed")
                self.assertEqual(row1["resolution_via"], "manual_dismissed")
                self.assertIn("Dismissed from the Drop Recovery Audit drawer", row1["resolution_reason"])

                # The row re-renders as a closed audit record: no buttons, neutral badge.
                page.wait_for_function(
                    """() => {
                        const r = document.querySelector('#trRecentDropsList .tr-drop-row[data-drop-id="drop_proj_open_1"]');
                        if (!r) return false;
                        if (r.querySelectorAll("[data-tr-action]").length !== 0) return false;
                        return (r.querySelector(".tr-status-badge")?.textContent || "") === "dismissed";
                    }""",
                    timeout=15000,
                )

                # -- Phase B2: per-row Resolve on the #den decision card ------
                page.locator(self._row_action_button("drop_den_card_1", "resolve")).click()
                self._wait_action_status(page, contains="Resolved drop drop_den_card_1", kind="is-ok")

                card_row = _ledger_row(self._ledger_path, "drop_den_card_1")
                self.assertEqual(card_row["status"], "resolved")
                self.assertEqual(card_row["resolution_via"], "manual_resolved")

                # -- Phase B3: Bulk Dismiss #den (scope-based, server-side) ----
                bulk.click()
                self._wait_action_status(
                    page, contains="Bulk-dismissed 1 open #den drop (1 skipped)", kind="is-ok")

                den_row = _ledger_row(self._ledger_path, "drop_den_open_2")
                self.assertEqual(den_row["status"], "dismissed")
                # The server prefixes the status constant: via = "bulk_" + "dismissed".
                self.assertEqual(den_row["resolution_via"], "bulk_dismissed")
                self.assertIn("Bulk-dismissed open #den drops", den_row["resolution_reason"])
                # The already-resolved card is skipped, never reopened.
                self.assertEqual(
                    _ledger_row(self._ledger_path, "drop_den_card_1")["status"], "resolved")
                # Project rows were never in the bulk scope.
                self.assertEqual(
                    _ledger_row(self._ledger_path, "drop_proj_open_2")["status"], "open")

                # KPI split refreshed: 1 project open, 0 den pending cards.
                page.wait_for_function(
                    '() => (document.getElementById("tasksZeroDropMetrics")?.textContent || "")'
                    '.includes("1 proj open · 0 #den cards")',
                    timeout=15000,
                )
                page.wait_for_function(
                    '() => { const p = document.getElementById("cockpitZeroDropPill");'
                    ' const t = p?.getAttribute("aria-label") || "";'
                    ' return t.includes("Project open drops: 1") && t.includes("#den pending cards: 0"); }',
                    timeout=15000,
                )

                self.assertEqual(
                    _unexpected_console_errors(console_errors), [],
                    f"Console errors (dark A-C): {console_errors}",
                )

                # -- Phase C: disabled-while-pending on a delayed POST ---------
                page.evaluate("""() => {
                    const realFetch = window.fetch;
                    window.__realFetch = realFetch;
                    window.fetch = function (url, opts) {
                        const u = String(url || "");
                        if (u.indexOf("/api/task-recovery/drops/") !== -1 && opts && opts.method === "POST") {
                            return new Promise((resolve) => setTimeout(() => resolve(
                                new Response(JSON.stringify({ ok: true, action: "resolved", count: 1, changed: [], skipped: [] }),
                                    { status: 200, headers: { "Content-Type": "application/json" } })
                            ), 600));
                        }
                        return realFetch.apply(this, arguments);
                    };
                }""")
                page.locator(self._row_action_button("drop_proj_open_2", "resolve")).click()
                self.assertTrue(
                    _all_action_buttons_disabled(page),
                    "every action button must lock while a closure is in flight",
                )
                self._wait_action_status(page, contains="Resolved drop drop_proj_open_2", kind="is-ok")
                self.assertFalse(bulk.is_disabled(), "buttons must unlock after the in-flight POST settles")
                page.evaluate("() => { if (window.__realFetch) window.fetch = window.__realFetch; }")

                self.assertEqual(
                    _unexpected_console_errors(console_errors), [],
                    f"Console errors (dark A-C): {console_errors}",
                )

                # -- Phase D: server 5xx surfaces a danger status --------------
                err_route = re.compile(r".*/api/task-recovery/drops/.*")
                page.route(err_route, lambda route: route.fulfill(
                    status=500,
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"ok": False, "error": "ledger write failed"}),
                ))
                console_before = len(console_errors)
                page.locator(self._row_action_button("drop_proj_open_2", "dismiss")).click()
                self._wait_action_status(
                    page, contains="Could not dismiss drop drop_proj_open_2", kind="is-danger")
                self.assertIn("ledger write failed", _status_text(page))
                self.assertFalse(bulk.is_disabled(), "buttons must unlock after a failed closure")
                page.unroute(err_route)

                self.assertEqual(
                    _unexpected_console_errors(console_errors[console_before:]), [],
                    f"Unexpected console errors (error phase): {console_errors[console_before:]}",
                )

                # -- Retry against the live server succeeds: UI not wedged -----
                page.locator(self._row_action_button("drop_proj_open_2", "dismiss")).click()
                self._wait_action_status(page, contains="Dismissed drop drop_proj_open_2", kind="is-ok")
                row2 = _ledger_row(self._ledger_path, "drop_proj_open_2")
                self.assertEqual(row2["status"], "dismissed")
                self.assertEqual(row2["resolution_via"], "manual_dismissed")

                self.assertEqual(page_errors, [], f"Page errors (dark): {page_errors}")
            finally:
                browser.close()

    def test_light_theme_actions_and_contrast(self) -> None:
        if not PLAYWRIGHT_AVAILABLE:
            self.skipTest("playwright not installed")

        console_errors: list[str] = []
        page_errors: list[str] = []

        with sync_playwright() as pw:
            browser = _launch_headless_chromium(pw)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            self._add_human_cookie(context)
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            try:
                page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_function("() => Boolean(window.WolfeTaskRecoveryUI)", timeout=15000)
                theme_attr = page.evaluate('document.documentElement.getAttribute("data-theme")')
                self.assertEqual(theme_attr, "light")

                self._open_drawer_with_rows(page)

                # Bulk button and per-row buttons visible, enabled, readable.
                bulk = page.locator("#trBulkDenDismissBtn")
                bulk.wait_for(state="visible", timeout=10000)
                self.assertFalse(bulk.is_disabled())
                dismiss_btn = page.locator(self._row_action_button("drop_proj_open_1", "dismiss"))
                dismiss_btn.wait_for(state="visible", timeout=10000)
                self.assertFalse(dismiss_btn.is_disabled())

                # WCAG AA contrast on the new bulk button vs the drawer panel.
                contrast = page.evaluate(CONTRAST_JS)
                self.assertGreaterEqual(contrast, 4.5, f"Bulk button contrast {contrast:.2f} below WCAG AA 4.5:1")

                # One real dismissal works in light theme too.
                dismiss_btn.click()
                self._wait_action_status(page, contains="Dismissed drop drop_proj_open_1", kind="is-ok")
                self.assertEqual(_ledger_row(self._ledger_path, "drop_proj_open_1")["status"], "dismissed")

                # Desktop / iPad / iOS: the header row stays usable at phone width.
                page.set_viewport_size({"width": 390, "height": 844})
                bulk.wait_for(state="visible", timeout=10000)
                self.assertTrue(bulk.is_visible())
                page.set_viewport_size({"width": 834, "height": 1112})
                bulk.wait_for(state="visible", timeout=10000)
                self.assertTrue(bulk.is_visible())

                self.assertEqual(
                    _unexpected_console_errors(console_errors), [],
                    f"Console errors (light): {console_errors}",
                )
                self.assertEqual(page_errors, [], f"Page errors (light): {page_errors}")
            finally:
                browser.close()

    def test_cockpit_pill_split_counts_and_healthy_case(self) -> None:
        if not PLAYWRIGHT_AVAILABLE:
            self.skipTest("playwright not installed")

        with sync_playwright() as pw:
            browser = _launch_headless_chromium(pw)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            page = context.new_page()
            try:
                page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_function("() => Boolean(window.WolfeTaskRecoveryUI)", timeout=15000)

                pill_text = page.evaluate("""() => {
                    window.WolfeTaskRecoveryUI.updateFromCockpit({
                        project: { id: "proj_smoke", slug: "smoke" },
                        task_recovery: {
                            dropped_24h: 1, recovery_rate_pct: 50.0, active_at_risk_count: 1,
                            unrecovered: 1, project_open_drops_count: 4, den_pending_cards_count: 2,
                            enabled: true,
                        },
                    });
                    return document.getElementById("cockpitZeroDropPill")?.textContent || "";
                }""")
                self.assertIn("4 proj open · 2 #den", pill_text)

                aria = page.evaluate(
                    'document.getElementById("cockpitZeroDropPill")?.getAttribute("aria-label") || ""')
                self.assertIn("Project open drops: 4", aria)
                self.assertIn("#den pending cards: 2", aria)

                # Healthy zero case: no split segment at all.
                healthy = page.evaluate("""() => {
                    window.WolfeTaskRecoveryUI.updateFromCockpit({
                        project: { id: "proj_smoke", slug: "smoke" },
                        task_recovery: {
                            dropped_24h: 0, recovery_rate_pct: 100, active_at_risk_count: 0,
                            unrecovered: 0, enabled: true,
                        },
                    });
                    return document.getElementById("cockpitZeroDropPill")?.textContent || "";
                }""")
                self.assertEqual(healthy, "Zero-Drop: 0/24h · 100%")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)