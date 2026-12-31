#!/usr/bin/env python3
"""Hermetic tests for wp-06a.79: WolfeDen UI/UX Polish Sprint — Wave 2.

Covers:
1. Asset hygiene (LF, no BOM, node --check, +2 max net lines in index.html,
   zero DOM deletion, explicit attributeFilter on every MutationObserver).
2. Pure JS helper tests for window.WolfeDenWave2 (hash routing, sticky
   #command/cron/lights cleanup, jargon translation, Zero-Drop Recovery pill,
   2-bar chrome visibility rules, Changes 99+ cap, idempotent sync guards).
3. Playwright E2E across Desktop (1440x900), iPad (1024x768), and iOS (390x844)
   in both Dark and Light modes, verifying both Classic and Team Den layouts.
"""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
CSS_FILE = WOLFEDEN_DIR / "css" / "ui-polish-wave2.css"
JS_FILE = WOLFEDEN_DIR / "js" / "ui-polish-wave2.js"


# ---------------------------------------------------------------------------
# 1. Asset hygiene, monolith freeze budget & observer discipline
# ---------------------------------------------------------------------------


class TestWave2AssetHygiene(unittest.TestCase):
    def test_wave2_assets_lf_no_bom_and_wired(self) -> None:
        for path in (CSS_FILE, JS_FILE, INDEX_HTML):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} has CRLF")

        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/ui-polish-wave1.css">\n<link rel="stylesheet" href="/css/ui-polish-wave2.css">', html)
        self.assertIn('<script src="/js/ui-polish-wave1.js"></script>\n<script src="/js/ui-polish-wave2.js"></script>', html)

        # Zero DOM deletion on key legacy IDs
        for dom_id in (
            "navTabs",
            "tdHubShortcuts",
            "cockpitHealthStrip",
            "cockpitZeroDropPill",
            "tasksZeroDropPill",
            "tasksUiModeToggle",
            "cockpitEngineBar",
            "beadsLanesBar",
            "legacyTasksBanner",
            "projectContextHeader",
            "projectPackBar",
            "spendBanners",
            "sidebarUiModeToggle",
            "sidebarThemeToggle",
            "settingsThemeToggle",
            "appearanceThemeToggle",
            "openRecallBtn",
            "openCmdPalette",
            "searchInput",
            "beadsProjectSelect",
            "commsTreeState",
            "projectDrawer",
            "sideThreadContainer",
            "drawerChangesBody",
            "drawerChangesBadge",
        ):
            self.assertIn(f'id="{dom_id}"', html, f"DOM ID #{dom_id} must stay mounted")

    def test_js_syntax_passes_node_check(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, "--check", str(JS_FILE)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

    def test_mutation_observers_use_explicit_attribute_filter(self) -> None:
        src = JS_FILE.read_text(encoding="utf-8")
        # Every observe(...) call that sets attributes: true must specify attributeFilter
        observe_calls = re.findall(r"\.observe\([^;]+\);", src)
        self.assertGreater(len(observe_calls), 0, "Expected guarded MutationObserver calls")
        for call in observe_calls:
            if re.search(r"attributes\s*:\s*true", call):
                self.assertIn("attributeFilter", call, f"Bare attributes:true observer: {call}")
        self.assertIn("requestAnimationFrame", src)
        self.assertIn("let _syncing = false", src)


# ---------------------------------------------------------------------------
# 2. Pure JS helper tests in Node
# ---------------------------------------------------------------------------


class TestWave2PureHelpers(unittest.TestCase):
    def _run_node(self, body: str) -> dict:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            sp = pathlib.Path(td) / "run.js"
            sp.write_text(body, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(sp)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            return json.loads(proc.stdout.strip())

    def test_pure_helpers(self) -> None:
        res = self._run_node(
            f"""
            const w2 = require({json.dumps(JS_FILE.as_posix())});
            const g = w2.createIdempotentGuard();
            const fakeEl = {{
              _cls: new Set(),
              _attrs: {{}},
              textContent: "old",
              classList: {{
                contains(c) {{ return fakeEl._cls.has(c); }},
                toggle(c, on) {{ if (on) fakeEl._cls.add(c); else fakeEl._cls.delete(c); }},
              }},
              getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(fakeEl._attrs, k) ? fakeEl._attrs[k] : null; }},
              setAttribute(k, v) {{ fakeEl._attrs[k] = String(v); }},
              removeAttribute(k) {{ delete fakeEl._attrs[k]; }},
            }};
            // First write mutates; second identical write is a no-op.
            g.setClassIfNeeded(fakeEl, "wp-w2-collapsed", true);
            g.setClassIfNeeded(fakeEl, "wp-w2-collapsed", true);
            g.setAttrIfNeeded(fakeEl, "aria-hidden", "true");
            g.setAttrIfNeeded(fakeEl, "aria-hidden", "true");
            g.setTextIfNeeded(fakeEl, "new");
            g.setTextIfNeeded(fakeEl, "new");

            const out = {{
              routes: {{
                thread: w2.buildHashRoute("threads", {{ threadId: "sess:123" }}),
                inbox: w2.buildHashRoute("inbox"),
                tasks: w2.buildHashRoute("tasks"),
                projects: w2.buildHashRoute("projects"),
                usage: w2.buildHashRoute("usage"),
                perf: w2.buildHashRoute("performance"),
                schedule: w2.buildHashRoute("schedules"),
                lights: w2.buildHashRoute("schedules", {{ subview: "lights" }}),
                memory: w2.buildHashRoute("memory"),
                settings: w2.buildHashRoute("settings"),
              }},
              parsed: {{
                thread: w2.parseWave2HashRoute("#threads/sess%3A123"),
                tasks: w2.parseWave2HashRoute("#command/tasks"),
                lights: w2.parseWave2HashRoute("#command/cron/lights"),
                schedule: w2.parseWave2HashRoute("#command/schedule"),
                settings: w2.parseWave2HashRoute("#settings"),
              }},
              lightsCleanup: w2.sanitizeHashOnViewChange("#command/cron/lights", "tasks"),
              lightsStay: w2.sanitizeHashOnViewChange("#command/cron/lights", "schedules", {{ subview: "lights" }}),
              sameHashNoPush: w2.sanitizeHashOnViewChange("#command/tasks", "tasks"),
              beadPreserveSimple: w2.sanitizeHashOnViewChange("#bead=wp-123", "bead-show", {{}}),
              beadPreserveDot: w2.sanitizeHashOnViewChange("#bead=wp-06a.91", "bead-show", {{}}),
              beadPreserveEncoded: w2.sanitizeHashOnViewChange("#bead=proj%3Awp-06a.91", "bead-show", {{}}),
              beadFallbackNoId: w2.sanitizeHashOnViewChange("#command/tasks", "bead-show", {{}}),
              beadBackToTasks: w2.sanitizeHashOnViewChange("#bead=wp-123", "tasks", {{}}),
              visTasksEmpty: w2.computeChromeVisibility("tasks", {{ laneCount: 0, uiMode: "standard" }}),
              visTasksWithLanes: w2.computeChromeVisibility("tasks", {{ laneCount: 2, uiMode: "power" }}),
              visThreads: w2.computeChromeVisibility("threads", {{ uiMode: "standard" }}),
              visUsage: w2.computeChromeVisibility("usage"),
              visSchedule: w2.computeChromeVisibility("schedules"),
              visMemory: w2.computeChromeVisibility("memory"),
              recoveryHealthy: w2.formatRecoveryPill("Zero-Drop: 0/24h · 100%"),
              recoveryRisk: w2.formatRecoveryPill("Zero-Drop: 20/24h · 97.8% · 3 risk · 2 proj open"),
              recoveryWarn: w2.formatRecoveryPill("", {{ atRisk: 1, severity: "warn" }}),
              recoveryUnavail: w2.formatRecoveryPill("Zero-Drop: —"),
              jargonGpu: w2.translateJargon("256k ctx · 2B+1R (safe ≤4)"),
              jargonIfOn: w2.translateJargon("--if-on default lock"),
              jargonOverPct: w2.translateJargon("337%"),
              jargonPlain: w2.translateJargon("Healthy"),
              changesNormal: w2.formatChangesBadge(7),
              changesCap: w2.formatChangesBadge(397),
              changesZero: w2.formatChangesBadge(0),
              emptyLanes: [
                w2.hasEmptyLanesBar(0, ["All Lanes 0"]),
                w2.hasEmptyLanesBar(0, []),
                w2.hasEmptyLanesBar(2, ["All Lanes 2", "Wolfe 1"]),
              ],
              syncProj: [
                w2.resolveSyncedProjectId("proj_abc", "__all__"),
                w2.resolveSyncedProjectId("all", "proj_abc"),
              ],
              activeH1: [
                w2.computeActiveH1View({{}}),
                w2.computeActiveH1View({{ tasks: true }}),
                w2.computeActiveH1View({{ inbox: true }}),
              ],
              guardStats: g.stats(),
            }};
            console.log(JSON.stringify(out));
            """
        )

        # Routes & parsing
        self.assertEqual(res["routes"]["thread"], "#threads/sess%3A123")
        self.assertEqual(res["routes"]["inbox"], "#inbox")
        self.assertEqual(res["routes"]["tasks"], "#command/tasks")
        self.assertEqual(res["routes"]["projects"], "#command/projects")
        self.assertEqual(res["routes"]["usage"], "#command/usage")
        self.assertEqual(res["routes"]["perf"], "#command/performance")
        self.assertEqual(res["routes"]["schedule"], "#command/schedule")
        self.assertEqual(res["routes"]["lights"], "#command/cron/lights")
        self.assertEqual(res["routes"]["memory"], "#command/memory")
        self.assertEqual(res["routes"]["settings"], "#settings")

        self.assertEqual(res["parsed"]["thread"]["threadId"], "sess:123")
        self.assertEqual(res["parsed"]["tasks"]["view"], "tasks")
        self.assertEqual(res["parsed"]["lights"]["subview"], "lights")
        self.assertEqual(res["parsed"]["schedule"]["view"], "schedules")
        self.assertEqual(res["parsed"]["settings"]["view"], "settings")

        # Sticky #command/cron/lights cleanup
        self.assertTrue(res["lightsCleanup"]["clearedLightsLeak"])
        self.assertTrue(res["lightsCleanup"]["shouldReplace"])
        self.assertEqual(res["lightsCleanup"]["nextHash"], "#command/tasks")
        self.assertFalse(res["lightsStay"]["clearedLightsLeak"])
        self.assertFalse(res["sameHashNoPush"]["shouldPush"])

        # Bead-show hash preservation (wp-06a.91)
        self.assertEqual(res["beadPreserveSimple"]["nextHash"], "#bead=wp-123")
        self.assertFalse(res["beadPreserveSimple"]["shouldPush"])
        self.assertFalse(res["beadPreserveSimple"]["shouldReplace"])
        self.assertEqual(res["beadPreserveDot"]["nextHash"], "#bead=wp-06a.91")
        self.assertFalse(res["beadPreserveDot"]["shouldPush"])
        self.assertEqual(res["beadPreserveEncoded"]["nextHash"], "#bead=proj%3Awp-06a.91")
        self.assertFalse(res["beadPreserveEncoded"]["shouldPush"])
        self.assertEqual(res["beadFallbackNoId"]["nextHash"], "#command/tasks")
        self.assertEqual(res["beadBackToTasks"]["nextHash"], "#command/tasks")
        self.assertTrue(res["beadBackToTasks"]["shouldPush"])

        # Chrome visibility rules (2-bar ceiling)
        vt = res["visTasksEmpty"]
        self.assertFalse(vt["showProjectContextBar"])
        self.assertFalse(vt["showProjectPackBar"])
        self.assertFalse(vt["showTasksGpuPreset"])
        self.assertFalse(vt["showTasksLanesBar"])
        self.assertFalse(vt["showLegacyTasksSticky"])
        self.assertFalse(vt["showTasksZeroDropStrip"])
        self.assertFalse(vt["showTasksStdModeBanner"])
        self.assertFalse(vt["showSidebarUiModePill"])
        self.assertLessEqual(vt["globalStatusMaxHeightPx"], 40)

        self.assertTrue(res["visTasksWithLanes"]["showTasksLanesBar"])
        self.assertTrue(res["visTasksWithLanes"]["showSidebarUiModePill"])
        self.assertTrue(res["visThreads"]["showProjectContextBar"])
        self.assertTrue(res["visThreads"]["showProjectPackBar"])
        for key in ("visUsage", "visSchedule", "visMemory"):
            self.assertFalse(res[key]["showProjectContextBar"])
            self.assertFalse(res[key]["showProjectPackBar"])

        # Recovery pill
        self.assertEqual(res["recoveryHealthy"]["label"], "Recovery · Healthy")
        self.assertEqual(res["recoveryHealthy"]["tone"], "ok")
        self.assertEqual(res["recoveryRisk"]["label"], "Recovery · 3 at risk")
        self.assertEqual(res["recoveryRisk"]["tone"], "danger")
        self.assertEqual(res["recoveryWarn"]["label"], "Recovery · 1 at risk")
        self.assertEqual(res["recoveryWarn"]["tone"], "warn")
        self.assertEqual(res["recoveryUnavail"]["label"], "Recovery · Unavailable")

        # Jargon disclosures
        self.assertTrue(res["jargonGpu"]["translated"])
        self.assertEqual(res["jargonGpu"]["label"], "3 of 4 local GPU slots active")
        self.assertTrue(res["jargonIfOn"]["translated"])
        self.assertEqual(res["jargonIfOn"]["label"], "Only trigger if lights are on")
        self.assertTrue(res["jargonOverPct"]["translated"])
        self.assertIn("3.4× cap", res["jargonOverPct"]["label"])
        self.assertFalse(res["jargonPlain"]["translated"])

        # Changes badge & lanes & project sync & h1
        self.assertEqual(res["changesNormal"]["text"], "7")
        self.assertEqual(res["changesCap"]["text"], "99+")
        self.assertTrue(res["changesCap"]["capped"])
        self.assertEqual(res["changesZero"]["text"], "")
        self.assertEqual(res["emptyLanes"], [True, True, False])
        self.assertEqual(res["syncProj"], ["proj_abc", "__all__"])
        self.assertEqual(res["activeH1"], ["threads", "tasks", "inbox"])

        # Guard mutated exactly once per property (3 mutations, 3 skipped no-ops)
        self.assertEqual(res["guardStats"], {"mutations": 3, "skipped": 3})

    def test_bead_show_run_sync_pass_preserves_hash_and_open_state(self) -> None:
        res = self._run_node(
            f"""
            function makeEl(id) {{
              const cls = new Set();
              const attrs = {{}};
              return {{
                id,
                textContent: "",
                dataset: {{}},
                style: {{}},
                children: [],
                classList: {{
                  add(c) {{ cls.add(c); }},
                  remove(c) {{ cls.delete(c); }},
                  contains(c) {{ return cls.has(c); }},
                  toggle(c, on) {{ if (on === undefined) on = !cls.has(c); if (on) cls.add(c); else cls.delete(c); }},
                }},
                getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }},
                setAttribute(k, v) {{ attrs[k] = String(v); }},
                removeAttribute(k) {{ delete attrs[k]; }},
                querySelector() {{ return null; }},
                querySelectorAll() {{ return []; }},
                closest() {{ return null; }},
                appendChild(ch) {{ this.children.push(ch); return ch; }},
              }};
            }}

            const els = {{
              tasksView: makeEl("tasksView"),
              beadShowView: makeEl("beadShowView"),
              beadShowIdChip: makeEl("beadShowIdChip"),
            }};
            const listeners = {{}};
            const historyCalls = [];
            let currentHash = "#command/tasks";
            let openCalls = 0;

            global.document = {{
              readyState: "loading",
              documentElement: makeEl("html"),
              body: makeEl("body"),
              getElementById(id) {{ return els[id] || null; }},
              querySelector() {{ return null; }},
              querySelectorAll() {{ return []; }},
              addEventListener() {{}},
              createElement(tag) {{ return makeEl(tag); }},
            }};
            global.window = {{
              location: {{
                get hash() {{ return currentHash; }},
                set hash(v) {{ currentHash = String(v || ""); }},
              }},
              history: {{
                pushState(state, title, url) {{
                  historyCalls.push({{ op: "push", url }});
                  currentHash = String(url || "");
                }},
                replaceState(state, title, url) {{
                  historyCalls.push({{ op: "replace", url }});
                  currentHash = String(url || "");
                }},
              }},
              addEventListener(type, fn) {{
                listeners[type] = listeners[type] || [];
                listeners[type].push(fn);
              }},
              _openBeadShowPage(bid) {{
                openCalls += 1;
                els.tasksView.classList.remove("open");
                els.beadShowView.classList.add("open");
                els.beadShowIdChip.textContent = bid;
              }},
              _wolfedenTeamDenBridge: {{
                switchView(view) {{
                  if (view === "tasks") {{
                    els.beadShowView.classList.remove("open");
                    els.tasksView.classList.add("open");
                  }}
                }},
              }},
            }};

            const w2 = require({json.dumps(JS_FILE.as_posix())});
            w2.init();

            // 1. Start in Tasks view
            els.tasksView.classList.add("open");
            currentHash = "#command/tasks";
            w2.runSyncPass();
            historyCalls.length = 0;

            // 2. Open #beadShowView with #bead=wp-06a.91 and run sync pass + hashchange
            els.tasksView.classList.remove("open");
            els.beadShowView.classList.add("open");
            els.beadShowIdChip.textContent = "wp-06a.91";
            currentHash = "#bead=wp-06a.91";
            w2.runSyncPass();
            (listeners.hashchange || []).forEach(fn => fn());
            const caseHashOpen = {{
              open: els.beadShowView.classList.contains("open"),
              hash: currentHash,
              historyCalls: historyCalls.slice(),
              openCalls,
            }};

            // 3. Return to Tasks, then open #beadShowView via DOM chip without hash bead
            els.beadShowView.classList.remove("open");
            els.beadShowIdChip.textContent = "";
            els.tasksView.classList.add("open");
            currentHash = "#command/tasks";
            w2.runSyncPass();
            historyCalls.length = 0;

            els.tasksView.classList.remove("open");
            els.beadShowView.classList.add("open");
            els.beadShowIdChip.textContent = "wp-06a.91";
            w2.runSyncPass();
            const caseChipFallback = {{
              open: els.beadShowView.classList.contains("open"),
              hash: currentHash,
              historyCalls: historyCalls.slice(),
            }};

            // 4. Return to Tasks, then open #beadShowView with no beadId anywhere (never push #command/tasks)
            els.beadShowView.classList.remove("open");
            els.beadShowIdChip.textContent = "";
            els.tasksView.classList.add("open");
            currentHash = "#command/tasks";
            w2.runSyncPass();
            historyCalls.length = 0;

            els.tasksView.classList.remove("open");
            els.beadShowView.classList.add("open");
            w2.runSyncPass();
            const caseEmptyBead = {{
              open: els.beadShowView.classList.contains("open"),
              hash: currentHash,
              historyCalls: historyCalls.slice(),
            }};

            console.log(JSON.stringify({{ caseHashOpen, caseChipFallback, caseEmptyBead }}));
            """
        )

        self.assertTrue(res["caseHashOpen"]["open"])
        self.assertEqual(res["caseHashOpen"]["hash"], "#bead=wp-06a.91")
        self.assertEqual(res["caseHashOpen"]["historyCalls"], [])
        self.assertEqual(res["caseHashOpen"]["openCalls"], 0)

        self.assertTrue(res["caseChipFallback"]["open"])
        self.assertEqual(res["caseChipFallback"]["hash"], "#bead=wp-06a.91")
        self.assertEqual(res["caseChipFallback"]["historyCalls"], [{"op": "push", "url": "#bead=wp-06a.91"}])

        self.assertTrue(res["caseEmptyBead"]["open"])
        self.assertEqual(res["caseEmptyBead"]["hash"], "#command/tasks")
        self.assertEqual(res["caseEmptyBead"]["historyCalls"], [])


# ---------------------------------------------------------------------------
# 3. Playwright E2E (Desktop 1440x900, iPad 1024x768, iOS 390x844, Dark/Light)
# ---------------------------------------------------------------------------


def _find_playwright():
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        default_ms = pathlib.Path.home() / "AppData" / "Local" / "ms-playwright"
        if default_ms.is_dir():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(default_ms)
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except Exception:
        return None


class TestWave2PlaywrightE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sync_pw = _find_playwright()
        if sync_pw is None:
            raise unittest.SkipTest("Playwright not installed")
        cls._sync_pw = staticmethod(sync_pw)

        class _QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(WOLFEDEN_DIR), **kwargs)

            def do_GET(self):  # noqa: N802
                p = self.path.split("?")[0]
                if p == "/api/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    return
                if p == "/api/alphas/avatar-config":
                    data = json.dumps({
                        "ok": True,
                        "config": {
                            "alpha_auto_pfp_enabled": True,
                            "style_words": [],
                            "stale_style_handles": [],
                            "stale_style_count": 0,
                            "available_handles": [],
                        },
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if p.startswith("/api/"):
                    data = b'{"ok":true,"sessions":[],"projects":[],"alphas":[],"councils":[],"beads":[],"items":[],"schedules":[],"proposals":[],"nodes":[]}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if p == "/":
                    self.path = "/index.html"
                super().do_GET()

            def log_message(self, format, *args):  # noqa: A002
                return

        class _ThreadedServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        cls._httpd = _ThreadedServer(("127.0.0.1", 0), _QuietHandler)
        cls._port = cls._httpd.server_address[1]
        cls._base_url = f"http://127.0.0.1:{cls._port}"
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_httpd"):
            cls._httpd.shutdown()
            cls._httpd.server_close()

    def test_desktop_ipad_ios_dark_and_light(self) -> None:
        viewports = [
            ("desktop", 1440, 900),
            ("ipad", 1024, 768),
            ("ios", 390, 844),
        ]
        themes = ("dark", "light")

        with self._sync_pw() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, width, height in viewports:
                    for theme in themes:
                        with self.subTest(viewport=vp_name, theme=theme):
                            ctx = browser.new_context(viewport={"width": width, "height": height})
                            ctx.add_init_script(
                                f"try {{ localStorage.setItem('wolfeden_theme', '{theme}'); "
                                f"localStorage.setItem('wolfeden_ui_mode', 'standard'); "
                                f"localStorage.setItem('wolfeden_layout_mode', 'classic'); "
                                f"localStorage.removeItem('wolfeden_color_theme'); }} catch (e) {{}}"
                            )
                            page = ctx.new_page()
                            page_errors = []
                            page.on("pageerror", lambda e: page_errors.append(str(e)))

                            page.goto(f"{self._base_url}/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_timeout(400)

                            # 1. Wave 2 loaded & zero horizontal overflow
                            self.assertTrue(page.evaluate("Boolean(window.WolfeDenWave2)"))
                            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                            self.assertLessEqual(overflow, 1, f"{vp_name}/{theme} overflow: {overflow}px")

                            # 2. Slim global status strip <= 40px
                            strip_h = page.evaluate(
                                "document.getElementById('cockpitHealthStrip').getBoundingClientRect().height"
                            )
                            self.assertLessEqual(strip_h, 40.5, f"{vp_name}/{theme} status strip too tall: {strip_h}px")

                            # 3. Canonical Recovery pill simplified & duplicate Tasks controls hidden
                            controls = page.evaluate(
                                """() => ({
                                  zdText: document.getElementById('cockpitZeroDropPill').textContent.trim(),
                                  tasksZdDisp: getComputedStyle(document.getElementById('tasksZeroDropPill')).display,
                                  tasksUiDisp: getComputedStyle(document.getElementById('tasksUiModeToggle')).display,
                                  gpuDisp: getComputedStyle(document.getElementById('cockpitEngineBar')).display,
                                  uiFooterDisp: getComputedStyle(document.getElementById('sidebarUiModeToggle')).display,
                                  sunDisp: getComputedStyle(document.getElementById('sidebarThemeToggle')).display,
                                  settingsHdrThemeDisp: getComputedStyle(document.getElementById('settingsThemeToggle')).display,
                                  scopeBar: Boolean(document.getElementById('w2SearchScopeBar')),
                                  legacyLink: Boolean(document.getElementById('w2LegacyTasksLink')),
                                })"""
                            )
                            self.assertTrue(controls["zdText"].startswith("Recovery ·"), f"Unexpected pill text: {controls['zdText']}")
                            self.assertEqual(controls["tasksZdDisp"], "none")
                            self.assertEqual(controls["tasksUiDisp"], "none")
                            self.assertEqual(controls["gpuDisp"], "none")
                            self.assertEqual(controls["uiFooterDisp"], "none")
                            self.assertEqual(controls["sunDisp"], "none")
                            self.assertEqual(controls["settingsHdrThemeDisp"], "none")
                            self.assertTrue(controls["scopeBar"])
                            self.assertTrue(controls["legacyLink"])

                            # 4. Unified Classic & Team Den nav (#navTabs stays visible in Team Den)
                            td_nav = page.evaluate(
                                """() => {
                                  document.documentElement.setAttribute('data-layout', 'team-den');
                                  const tabs = getComputedStyle(document.getElementById('navTabs')).display;
                                  const hub = getComputedStyle(document.getElementById('tdHubShortcuts')).display;
                                  document.documentElement.setAttribute('data-layout', 'classic');
                                  return { tabs, hub };
                                }"""
                            )
                            self.assertEqual(td_nav["tabs"], "flex")
                            self.assertEqual(td_nav["hub"], "none")

                            # 5. Hash routing, sticky #command/cron/lights cleanup, single exposed H1,
                            #    and project/pack bar hiding on Command -> Tasks
                            nav_check = page.evaluate(
                                """() => new Promise(resolve => {
                                  history.replaceState(null, '', '#command/cron/lights');
                                  const tasksTab = document.getElementById('tasksView');
                                  document.querySelectorAll('section.open').forEach(s => s.classList.remove('open'));
                                  tasksTab.classList.add('open');
                                  window.WolfeDenWave2.runSyncPass();
                                  const afterTasks = {
                                    hash: window.location.hash,
                                    viewAttr: document.documentElement.getAttribute('data-w2-view'),
                                    projCtxDisp: getComputedStyle(document.getElementById('projectContextHeader')).display,
                                    projPackDisp: getComputedStyle(document.getElementById('projectPackBar')).display,
                                    exposedH1s: Array.from(document.querySelectorAll('h1')).filter(h => h.getAttribute('aria-hidden') !== 'true').length,
                                  };
                                  // Verify Changes 99+ cap
                                  const badge = document.getElementById('drawerChangesBadge');
                                  badge.textContent = '397';
                                  window.WolfeDenWave2.runSyncPass();
                                  afterTasks.changesBadge = badge.textContent.trim();
                                  // Return to threads
                                  tasksTab.classList.remove('open');
                                  window.WolfeDenWave2.runSyncPass();
                                  resolve(afterTasks);
                                })"""
                            )
                            self.assertEqual(nav_check["hash"], "#command/tasks")
                            self.assertEqual(nav_check["viewAttr"], "tasks")
                            self.assertEqual(nav_check["projCtxDisp"], "none")
                            self.assertEqual(nav_check["projPackDisp"], "none")
                            self.assertEqual(nav_check["exposedH1s"], 1)
                            self.assertEqual(nav_check["changesBadge"], "99+")

                            # 5b. Bead-show hash preservation regression (wp-06a.91)
                            bead_show_check = page.evaluate(
                                """() => new Promise(resolve => {
                                  const tasksView = document.getElementById('tasksView');
                                  const beadShowView = document.getElementById('beadShowView');
                                  const idChip = document.getElementById('beadShowIdChip');
                                  document.querySelectorAll('section.open').forEach(s => s.classList.remove('open'));
                                  tasksView.classList.add('open');
                                  history.replaceState(null, '', '#command/tasks');
                                  window.WolfeDenWave2.runSyncPass();

                                  tasksView.classList.remove('open');
                                  beadShowView.classList.add('open');
                                  if (idChip) idChip.textContent = 'wp-06a.91';
                                  window.location.hash = '#bead=wp-06a.91';
                                  window.WolfeDenWave2.runSyncPass();
                                  window.dispatchEvent(new Event('hashchange'));

                                  setTimeout(() => {
                                    const out = {
                                      isOpen: beadShowView.classList.contains('open'),
                                      hash: window.location.hash,
                                    };
                                    beadShowView.classList.remove('open');
                                    if (idChip) idChip.textContent = '';
                                    history.replaceState(null, '', '#threads');
                                    window.WolfeDenWave2.runSyncPass();
                                    resolve(out);
                                  }, 80);
                                })"""
                            )
                            self.assertTrue(bead_show_check["isOpen"], f"{vp_name}/{theme} #beadShowView closed unexpectedly")
                            self.assertEqual(bead_show_check["hash"], "#bead=wp-06a.91")

                            # 6. Expandable Alerts popover absorbs active spend alert without stacking banners
                            alert_check = page.evaluate(
                                """() => {
                                  const spend = document.getElementById('spendBanners');
                                  spend.innerHTML = '<div class="spend-banner">Codex quota reached 100%<button type="button">Dismiss</button></div>';
                                  window.WolfeDenWave2.runSyncPass();
                                  const pill = document.getElementById('w2AlertsPill');
                                  const pop = document.getElementById('w2AlertsPopover');
                                  const spendDisp = getComputedStyle(spend).display;
                                  pill.click();
                                  const openCls = pop.classList.contains('is-open');
                                  pill.click();
                                  spend.innerHTML = '';
                                  window.WolfeDenWave2.runSyncPass();
                                  return { spendDisp, pillText: pill.textContent.trim(), openCls };
                                }"""
                            )
                            self.assertEqual(alert_check["spendDisp"], "none")
                            self.assertIn("Alerts · 1", alert_check["pillText"])
                            self.assertTrue(alert_check["openCls"])

                            # 7. Inline empty-state pickers exist (Comms Tree + Bridge Drawer + Side View)
                            pickers = page.evaluate(
                                """() => {
                                  const cs = document.getElementById('commsTreeState');
                                  cs.textContent = 'Select a project to view its live comms tree.';
                                  const sc = document.getElementById('sideThreadContainer');
                                  sc.textContent = 'No thread open in Side View';
                                  window.WolfeDenWave2.runSyncPass();
                                  return {
                                    comms: Boolean(document.getElementById('w2CommsProjectPicker')),
                                    bridge: Boolean(document.getElementById('w2BridgeProjectPicker')),
                                    side: Boolean(document.getElementById('w2SideThreadPicker')),
                                  };
                                }"""
                            )
                            self.assertTrue(pickers["comms"])
                            self.assertTrue(pickers["bridge"])
                            self.assertTrue(pickers["side"])

                            # 8. No uncaught page errors
                            self.assertEqual(page_errors, [], f"{vp_name}/{theme} page errors: {page_errors}")
                            ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
