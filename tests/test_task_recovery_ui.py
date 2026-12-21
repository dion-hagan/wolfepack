#!/usr/bin/env python3
"""Hermetic unit, HTTP, and Playwright Dark/Light tests for Zero-Drop Health KPI UI & Audit Drawer (wp-ynv.3)."""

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
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
UI_JS = WOLFEDEN_DIR / "js" / "task-recovery-ui.js"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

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


class TestTaskRecoveryUIStructure(unittest.TestCase):
    """Static syntax, hygiene, theme-safety, and timezone-rule checks."""

    def test_js_file_hygiene_and_syntax(self) -> None:
        raw = UI_JS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "task-recovery-ui.js must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "task-recovery-ui.js must use LF endings")
        text = raw.decode("utf-8")

        self.assertIn("Intl.DateTimeFormat", text)
        self.assertIn("timeZoneName", text)
        self.assertNotIn("America/Los_Angeles", text, "must never hardcode PT timezone")
        self.assertNotRegex(text, r"\bPST\b|\bPDT\b", "must never hardcode PT abbreviations")

        node = shutil.which("node")
        if node:
            res = subprocess.run([node, "--check", str(UI_JS)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, f"node --check failed: {res.stderr}")

    def test_index_html_markers_and_markup(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn("/* Zero-Drop Health KPI & Drop Recovery Audit Drawer (wp-ynv.3) */", html)
        self.assertIn("/* End Zero-Drop Health KPI & Drop Recovery Audit Drawer (wp-ynv.3) */", html)
        for elem_id in (
            'id="cockpitZeroDropPill"',
            'id="tasksZeroDropPill"',
            'id="taskRecoveryDrawer"',
            'id="trDryRunScanBtn"',
            'id="trLiveScanBtn"',
            'id="trCfgEnabled"',
            'id="trCfgInterval"',
            'id="trSaveConfigBtn"',
            'id="trShiftAttribution"',
            'id="trRecentDropsList"',
            '<script src="/js/task-recovery-ui.js"></script>',
        ):
            self.assertIn(elem_id, html, f"missing {elem_id} in index.html")
        self.assertIn("WolfeTaskRecoveryUI.updateFromCockpit", html)


class TestTaskRecoveryUIPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """Hermetic HTTP + Playwright Dark & Light smoke tests for KPI pill and Audit Drawer."""

    def setUp(self) -> None:
        super().setUp()
        self._tr_dir = tempfile.mkdtemp(prefix="wp-ynv3-ui-")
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

        # Seed realistic open + auto-recovered drops with an XSS probe in summary.
        seeded_rows = [
            {
                "id": "drop_open_1",
                "dedup_key": "bridge:brg_demo_open_1",
                "status": "open",
                "drop_cause": "bridge_unfiled",
                "summary": "Review P1 handoff <img src=x onerror=window.__xssHit=1> before deploy",
                "project_slug": "smoke",
                "project_id": "proj_smoke",
                "source_thread_id": "harness:shift7-demo",
                "source_shift": 7,
                "origin_at": _iso_hours_ago(3.5),
                "detected_at": _iso_hours_ago(3.2),
            },
            {
                "id": "drop_rec_2",
                "dedup_key": "card:card_demo_rec_2",
                "status": "recovered",
                "drop_cause": "shift_rotation",
                "summary": "Orphaned rollout decision card auto-filed across rotation",
                "project_slug": "smoke",
                "project_id": "proj_smoke",
                "source_thread_id": "harness:shift6-demo",
                "source_shift": 6,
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

    def test_static_js_and_status_endpoint(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/js/task-recovery-ui.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("javascript", resp.headers.get("Content-Type", "").lower())
            body = resp.read().decode("utf-8")
            self.assertIn("WolfeTaskRecoveryUI", body)

        with urllib.request.urlopen(f"{self.base_url}/api/task-recovery/status?limit=10", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["dropped_24h"], 2)
            self.assertEqual(data["active_at_risk_count"], 1)
            self.assertEqual(data["recovery_rate_pct"], 50.0)

    def _run_theme_flow(self, *, light: bool) -> None:
        if not PLAYWRIGHT_AVAILABLE:
            self.skipTest("playwright not installed")

        console_errors: list[str] = []
        page_errors: list[str] = []

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            if light:
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            else:
                context.add_init_script('try { localStorage.setItem("wolfeden_theme", "dark"); } catch (_) {}')
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            try:
                page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_function("() => Boolean(window.WolfeTaskRecoveryUI)", timeout=15000)

                if light:
                    theme_attr = page.evaluate('document.documentElement.getAttribute("data-theme")')
                    self.assertEqual(theme_attr, "light")

                # Wait for initial hydration of the KPI pills from seeded drops.
                page.wait_for_function(
                    '() => (document.getElementById("tasksZeroDropMetrics")?.textContent || "").includes("2 drops/24h")',
                    timeout=15000,
                )

                # Switch to Tasks view via four-page nav or DOM helper.
                page.evaluate("""() => {
                    const btn = document.querySelector('[data-nav-page="tasks"], [data-view="tasks"], #navTasksBtn');
                    if (btn) btn.click();
                    else {
                        const tv = document.getElementById("tasksView");
                        if (tv) tv.style.display = "block";
                    }
                }""")

                tasks_pill = page.locator("#tasksZeroDropPill")
                tasks_pill.wait_for(state="visible", timeout=10000)
                pill_text = tasks_pill.inner_text()
                self.assertIn("2 drops/24h", pill_text)
                self.assertIn("50% rec", pill_text)
                self.assertIn("1 at risk", pill_text)
                self.assertRegex(pill_text, r"\d+(?:\.\d+)?h streak")
                self.assertIn("state-danger", tasks_pill.get_attribute("class") or "")

                cockpit_pill_cls = page.locator("#cockpitZeroDropPill").get_attribute("class") or ""
                self.assertIn("has-alert", cockpit_pill_cls)
                self.assertIn("state-danger", cockpit_pill_cls)

                # Open Drop Recovery Audit Drawer by clicking KPI pill.
                tasks_pill.click()
                drawer = page.locator("#taskRecoveryDrawer")
                page.wait_for_function(
                    '() => document.getElementById("taskRecoveryDrawer")?.getAttribute("aria-hidden") === "false"',
                    timeout=10000,
                )
                self.assertTrue(drawer.is_visible())

                # Verify KPI grid, Shift Attribution, Recent Drops, and XSS safety.
                page.wait_for_function(
                    '() => (document.getElementById("trRecentDropsList")?.textContent || "").includes("Orphaned rollout decision card")',
                    timeout=10000,
                )
                self.assertFalse(page.evaluate("Boolean(window.__xssHit)"), "XSS payload must not execute")
                shift_text = page.locator("#trShiftAttribution").inner_text()
                self.assertIn("Shift #7", shift_text)
                self.assertIn("Shift #6", shift_text)
                drops_text = page.locator("#trRecentDropsList").inner_text()
                self.assertIn("wp-auto99", drops_text)
                self.assertIn("Bridge Unfiled", drops_text)
                self.assertIn("Shift Rotation", drops_text)

                # WCAG AA contrast check on drawer heading/body text vs panel background.
                contrast = page.evaluate("""() => {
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
                    const title = document.getElementById("taskRecoveryDrawerTitle");
                    const bg = parseRgb(getComputedStyle(panel).backgroundColor);
                    const fg = parseRgb(getComputedStyle(title).color);
                    if (!bg || !fg) return 0;
                    const l1 = Math.max(relLum(bg), relLum(fg));
                    const l2 = Math.min(relLum(bg), relLum(fg));
                    return (l1 + 0.05) / (l2 + 0.05);
                }""")
                self.assertGreaterEqual(contrast, 4.5, f"Drawer contrast {contrast:.2f} below WCAG AA 4.5:1")

                if not light:
                    # Exercise Dry-Run Scan, Live Scan Now, and Watchdog Config update in Dark flow.
                    page.locator("#trDryRunScanBtn").click()
                    page.wait_for_function(
                        '() => { const b = document.getElementById("trScanResultBanner"); return b && !b.hidden && (b.textContent || "").toLowerCase().includes("dry-run"); }',
                        timeout=10000,
                    )
                    self.assertFalse(page.locator("#trDryRunScanBtn").is_disabled())

                    page.locator("#trLiveScanBtn").click()
                    page.wait_for_function(
                        '() => { const b = document.getElementById("trScanResultBanner"); return b && !b.hidden && (b.textContent || "").toLowerCase().includes("live scan"); }',
                        timeout=10000,
                    )
                    self.assertFalse(page.locator("#trLiveScanBtn").is_disabled())

                    page.select_option("#trCfgInterval", "30")
                    page.locator("#trSaveConfigBtn").click()
                    page.wait_for_function(
                        '() => (document.getElementById("trConfigStatus")?.textContent || "").includes("saved")',
                        timeout=10000,
                    )
                    cfg_after = _task_recovery.load_config(self._config_path)
                    self.assertEqual(cfg_after["interval_minutes"], 30)

                # Escape closes drawer cleanly.
                page.keyboard.press("Escape")
                page.wait_for_function(
                    '() => document.getElementById("taskRecoveryDrawer")?.getAttribute("aria-hidden") === "true"',
                    timeout=5000,
                )

                self.assertEqual(console_errors, [], f"Console errors ({'light' if light else 'dark'}): {console_errors}")
                self.assertEqual(page_errors, [], f"Page errors ({'light' if light else 'dark'}): {page_errors}")
            finally:
                browser.close()

    def test_playwright_dark_theme_kpi_and_drawer(self) -> None:
        self._run_theme_flow(light=False)

    def test_playwright_light_theme_kpi_and_drawer(self) -> None:
        self._run_theme_flow(light=True)

    def test_two_project_scope_pill_and_drawer_match(self) -> None:
        """Pill and drawer share the exact active project scope across two projects."""
        # Replace ledger with 1 open drop ONLY in project "other" ("proj_other");
        # project "smoke" ("proj_smoke") has zero drops.
        two_proj_rows = [
            {
                "id": "drop_other_only",
                "dedup_key": "bridge:brg_other_only",
                "status": "open",
                "drop_cause": "bridge_unfiled",
                "summary": "Unfiled handoff belonging exclusively to other project",
                "project_slug": "other",
                "project_id": "proj_other",
                "source_thread_id": "harness:other-shift3",
                "source_shift": 3,
                "origin_at": _iso_hours_ago(2.0),
                "detected_at": _iso_hours_ago(1.8),
            }
        ]
        _task_recovery.save_drops_ledger(two_proj_rows, self._ledger_path)

        # Verify HTTP /api/task-recovery/status filters by project_id / project_slug.
        with urllib.request.urlopen(
            f"{self.base_url}/api/task-recovery/status?limit=20&project_slug=smoke", timeout=5
        ) as resp:
            smoke_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(smoke_data["ok"])
            self.assertEqual(smoke_data["dropped_24h"], 0)
            self.assertEqual(smoke_data["active_at_risk_count"], 0)
            self.assertEqual(smoke_data["recent_drops"], [])

        with urllib.request.urlopen(
            f"{self.base_url}/api/task-recovery/status?limit=20&project_id=proj_other", timeout=5
        ) as resp:
            other_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(other_data["ok"])
            self.assertEqual(other_data["dropped_24h"], 1)
            self.assertEqual(other_data["active_at_risk_count"], 1)
            self.assertEqual(len(other_data["recent_drops"]), 1)

        if not PLAYWRIGHT_AVAILABLE:
            return

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            page = context.new_page()
            try:
                page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_function("() => Boolean(window.WolfeTaskRecoveryUI)", timeout=15000)

                # Scope cockpit to clean project "smoke" while "other" has an open drop.
                page.evaluate("""() => {
                    window.WolfeTaskRecoveryUI.updateFromCockpit({
                        project: { id: "proj_smoke", slug: "smoke" },
                        task_recovery: {
                            project_slug: "smoke",
                            dropped_24h: 0,
                            recovery_rate_pct: 100.0,
                            zero_drop_streak_hours: 12.0,
                            active_at_risk_count: 0,
                            unrecovered: 0,
                            enabled: true
                        }
                    });
                }""")
                self.assertIn("state-ok", page.locator("#cockpitZeroDropPill").get_attribute("class") or "")
                self.assertIn("state-ok", page.locator("#tasksZeroDropPill").get_attribute("class") or "")

                # Open drawer: must fetch scoped to "smoke" and agree with the clean pill.
                page.evaluate("() => window.WolfeTaskRecoveryUI.openDrawer()")
                page.wait_for_function(
                    '() => (document.getElementById("trRecentDropsList")?.textContent || "").includes("Zero dropped tasks")',
                    timeout=10000,
                )
                self.assertIn("Zero-Drop Healthy", page.locator("#trDrawerHealthBadge").inner_text())
                self.assertNotIn("exclusively to other project", page.locator("#trRecentDropsList").inner_text())

                # Switch scope to "other": both pill and open drawer must switch to danger and show the drop.
                page.evaluate("""() => {
                    window.WolfeTaskRecoveryUI.updateFromCockpit({
                        project: { id: "proj_other", slug: "other" },
                        task_recovery: {
                            project_slug: "other",
                            dropped_24h: 1,
                            recovery_rate_pct: 0.0,
                            zero_drop_streak_hours: 0.0,
                            active_at_risk_count: 1,
                            unrecovered: 1,
                            enabled: true
                        }
                    });
                }""")
                page.wait_for_function(
                    '() => (document.getElementById("trRecentDropsList")?.textContent || "").includes("exclusively to other project")',
                    timeout=10000,
                )
                self.assertIn("state-danger", page.locator("#cockpitZeroDropPill").get_attribute("class") or "")
                self.assertIn("has-alert", page.locator("#cockpitZeroDropPill").get_attribute("class") or "")
                self.assertIn("At-Risk Drops Open", page.locator("#trDrawerHealthBadge").inner_text())
            finally:
                browser.close()

    def test_failed_status_load_marks_pills_unknown(self) -> None:
        """A failing /api/task-recovery/status response must never leave pills in state-ok."""
        if not PLAYWRIGHT_AVAILABLE:
            self.skipTest("playwright not installed")

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            page = context.new_page()
            # Fail both status and cockpit health so pills cannot fall back to stale healthy state.
            page.route("**/api/task-recovery/status*", lambda route: route.fulfill(status=503, body='{"ok":false,"error":"unavailable"}', content_type="application/json"))
            page.route("**/api/cockpit/health*", lambda route: route.fulfill(status=503, body='{"ok":false,"error":"unavailable"}', content_type="application/json"))
            try:
                page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_function("() => Boolean(window.WolfeTaskRecoveryUI)", timeout=15000)
                page.wait_for_function(
                    '() => !document.getElementById("trDrawerError")?.hidden',
                    timeout=10000,
                )
                cockpit_cls = page.locator("#cockpitZeroDropPill").get_attribute("class") or ""
                tasks_cls = page.locator("#tasksZeroDropPill").get_attribute("class") or ""
                self.assertIn("state-unknown", cockpit_cls)
                self.assertNotIn("state-ok", cockpit_cls)
                self.assertIn("state-unknown", tasks_cls)
                self.assertNotIn("state-ok", tasks_cls)
                self.assertEqual(page.locator("#cockpitZeroDropPill").inner_text().strip(), "Zero-Drop: \u2014")
                self.assertEqual(page.locator("#tasksZeroDropMetrics").inner_text().strip(), "Status unavailable")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
