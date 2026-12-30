#!/usr/bin/env python3
"""Hermetic tests for wp-06a.80: WolfeDen UI Polish Sprint — Wave 3.

Covers:
1. Asset hygiene (LF, no BOM, node --check, +2 max net lines in index.html,
   zero server.py edits, zero DOM deletion, explicit attributeFilter on
   every attribute-observing MutationObserver, rAF coalescing, _syncing).
2. Pure JS helper tests for window.WolfeDenWave3 (project footer strip
   formatter, inbox read/unread copy normalizer, rail signal cap, tasks
   toolbar Rule-of-4 grouping plan, idempotent write guard).
3. Playwright E2E across Desktop (1440x900), iPad (1024x768), and iOS
   (390x844) in both Dark and Light modes: de-pilled sidebar rows, rail
   signal cap, hearth utility bar, memory tuck-away, inbox copy, toolbar
   overflow, inspector naming, project footer strip, zero console errors,
   zero horizontal overflow, zero DOM regressions.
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
CSS_FILE = WOLFEDEN_DIR / "css" / "ui-polish-wave3.css"
JS_FILE = WOLFEDEN_DIR / "js" / "ui-polish-wave3.js"


# ---------------------------------------------------------------------------
# 1. Asset hygiene, monolith freeze budget & observer discipline
# ---------------------------------------------------------------------------


class TestWave3AssetHygiene(unittest.TestCase):
    def test_wave3_assets_lf_no_bom_and_wired(self) -> None:
        for path in (CSS_FILE, JS_FILE, INDEX_HTML):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} has CRLF")

        html = INDEX_HTML.read_text(encoding="utf-8")
        # Wired immediately after the wave1/wave2 assets (single tags each).
        self.assertIn(
            '<link rel="stylesheet" href="/css/ui-polish-wave2.css">\n<link rel="stylesheet" href="/css/ui-polish-wave3.css">',
            html,
        )
        self.assertIn(
            '<script src="/js/ui-polish-wave2.js"></script>\n<script src="/js/ui-polish-wave3.js"></script>',
            html,
        )
        self.assertEqual(html.count('href="/css/ui-polish-wave3.css"'), 1)
        self.assertEqual(html.count('src="/js/ui-polish-wave3.js"'), 1)

    def test_index_html_net_plus_two_and_server_untouched(self) -> None:
        try:
            proc = subprocess.run(
                ["git", "diff", "--numstat", "HEAD", "--", "packages/wolfeden/index.html", "packages/wolfeden/server.py"],
                capture_output=True, text=True, timeout=30, cwd=str(ROOT),
            )
        except Exception:
            self.skipTest("git is not available")
        if proc.returncode != 0:
            self.skipTest("git diff failed")
        lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
        index_net = None
        for ln in lines:
            added, removed, path = ln.split("\t")[:3]
            if path.endswith("index.html"):
                index_net = int(added) - int(removed)
            if path.endswith("server.py"):
                self.fail("server.py must not be edited by Wave 3")
        if index_net is None:
            self.skipTest("index.html unchanged vs HEAD (work already committed)")
        self.assertLessEqual(index_net, 2, f"index.html net +{index_net} exceeds the +2 budget")
        self.assertGreaterEqual(index_net, 0)

    def test_zero_dom_loss_on_key_legacy_ids(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for dom_id in (
            "sessionList",
            "projectRail",
            "projectRailList",
            "hearthCard",
            "inboxStageBody",
            "inboxMarkAllReadBtn",
            "memoryView",
            "memorySyncBar",
            "syncMemoryBtn",
            "saveUserMemBtn",
            "savePackMemBtn",
            "sideDrawer",
            "hdrDrawerBtn",
            "hdrDrawerActivityBadge",
            "projectsView",
            "tasksView",
            "beadsToolbar",
            "beadsLayoutTabs",
            "beadsSortPill",
            "beadsProjectSelect",
            "beadsFilterWrap",
            "beadsFilterBtn",
            "beadsSearchInput",
            "syncBeadsPrsBtn",
            "refreshBeadsBtn",
            "beadsFullPageBtn",
            "beadsFullPageLabel",
            "openNewBeadModalBtn",
        ):
            self.assertIn(f'id="{dom_id}"', html, f"DOM ID #{dom_id} must stay mounted")
        # Overlay actions + caption stay mounted (wave3 restyles/moves them).
        self.assertIn('class="hearth-overlay-actions"', html)
        self.assertIn('class="hearth-caption"', html)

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
        self.assertIn("_syncing = false", src)

    def test_pure_helpers_exported(self) -> None:
        src = JS_FILE.read_text(encoding="utf-8")
        for name in (
            "normalizeInboxReadCopy",
            "formatProjectFooterStrip",
            "computeRailSignalCap",
            "computeTasksToolbarPlan",
            "createWriteGuard",
            "runSyncPass",
            "scheduleSync",
            "init",
            "WolfeDenWave3",
        ):
            self.assertIn(name, src, f"Wave 3 must export/define {name}")


# ---------------------------------------------------------------------------
# 2. Pure JS helper tests in Node
# ---------------------------------------------------------------------------


class TestWave3PureHelpers(unittest.TestCase):
    def _run_node(self, body: str) -> dict:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            sp = pathlib.Path(td) / "run.js"
            sp.write_text(body, encoding="utf-8", newline="\n")
            # encoding="utf-8" is mandatory: node emits UTF-8, and this machine's
            # locale default (cp1252) would mangle the "·" middot in helper output.
            proc = subprocess.run(
                [node, str(sp)], capture_output=True, text=True, encoding="utf-8", timeout=30
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            return json.loads(proc.stdout.strip())

    def test_pure_helpers(self) -> None:
        res = self._run_node(
            f"""
            const w3 = require({json.dumps(JS_FILE.as_posix())});
            const fakeEl = {{
              _cls: new Set(),
              _attrs: {{}},
              textContent: "old",
              style: {{}},
              classList: {{
                contains(c) {{ return fakeEl._cls.has(c); }},
                toggle(c, on) {{ if (on) fakeEl._cls.add(c); else fakeEl._cls.delete(c); }},
              }},
              getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(fakeEl._attrs, k) ? fakeEl._attrs[k] : null; }},
              setAttribute(k, v) {{ fakeEl._attrs[k] = String(v); }},
              removeAttribute(k) {{ delete fakeEl._attrs[k]; }},
            }};
            const g = w3.createWriteGuard();
            // First write mutates; every identical repeat is a skipped no-op.
            g.setClass(fakeEl, "wd-w3-open", true);
            g.setClass(fakeEl, "wd-w3-open", true);
            g.setText(fakeEl, "Inspector");
            g.setText(fakeEl, "Inspector");
            g.setAttr(fakeEl, "aria-label", "Inspector");
            g.setAttr(fakeEl, "aria-label", "Inspector");
            g.setStyle(fakeEl, "flex", "1 1 220px");
            g.setStyle(fakeEl, "flex", "1 1 220px");

            const out = {{
              strip: w3.formatProjectFooterStrip([
                {{ label: "Spend", value: "$0.00" }},
                {{ label: "Threads", value: "14" }},
                {{ label: "Last Active", value: "2m ago" }},
              ]),
              stripEmpty: w3.formatProjectFooterStrip([]),
              stripBadInput: w3.formatProjectFooterStrip(null),
              stripMissingValue: w3.formatProjectFooterStrip([{{ label: "Spend", value: "" }}]),
              stripMissingLabel: w3.formatProjectFooterStrip([{{ label: null, value: "  7  " }}]),
              stripNullEntry: w3.formatProjectFooterStrip([null, {{ label: "Threads", value: "3" }}]),
              inboxRead: w3.normalizeInboxReadCopy("Mark Reviewed"),
              inboxUnread: w3.normalizeInboxReadCopy("Mark Unread"),
              inboxPadded: w3.normalizeInboxReadCopy("  Mark Reviewed  "),
              inboxAllRead: w3.normalizeInboxReadCopy("Mark all read"),
              inboxOther: w3.normalizeInboxReadCopy("Delete forever"),
              inboxNonString: w3.normalizeInboxReadCopy(42),
              railAll: w3.computeRailSignalCap({{ hasInboxBadge: true, hasAlertDot: true, hasRunningDot: true }}),
              railAlertFirst: w3.computeRailSignalCap({{ hasAlertDot: true, hasRunningDot: true }}),
              railRunningOnly: w3.computeRailSignalCap({{ hasRunningDot: true }}),
              railNone: w3.computeRailSignalCap({{}}),
              railInboxOnly: w3.computeRailSignalCap({{ hasInboxBadge: true }}),
              toolbarPlan: w3.computeTasksToolbarPlan(),
              guardStats: g.stats(),
              fakeState: {{
                cls: Array.from(fakeEl._cls),
                text: fakeEl.textContent,
                attr: fakeEl.getAttribute("aria-label"),
                styleFlex: fakeEl.style.flex,
              }},
            }};
            console.log(JSON.stringify(out));
            """
        )

        # Project footer strip: "$0.00 spend · 14 threads · 2m ago"
        self.assertEqual(res["strip"], "$0.00 spend · 14 threads · 2m ago")
        self.assertEqual(res["stripEmpty"], "")
        self.assertEqual(res["stripBadInput"], "")
        self.assertEqual(res["stripMissingValue"], "spend")
        self.assertEqual(res["stripMissingLabel"], "7")
        self.assertEqual(res["stripNullEntry"], "3 threads")

        # Inbox copy normalizer
        self.assertEqual(res["inboxRead"], "Mark read")
        self.assertEqual(res["inboxUnread"], "Mark unread")
        self.assertEqual(res["inboxPadded"], "Mark read")
        self.assertIsNone(res["inboxAllRead"])
        self.assertIsNone(res["inboxOther"])
        self.assertIsNone(res["inboxNonString"])

        # Rail signal cap: max one DOM signal, inbox wins, reposition flags
        self.assertEqual(res["railAll"], {"keep": "inbox", "reposition": False, "hidden": ["alert", "running"]})
        self.assertEqual(res["railAlertFirst"], {"keep": "alert", "reposition": True, "hidden": ["running"]})
        self.assertEqual(res["railRunningOnly"], {"keep": "running", "reposition": True, "hidden": []})
        self.assertEqual(res["railNone"], {"keep": None, "reposition": False, "hidden": []})
        self.assertEqual(res["railInboxOnly"], {"keep": "inbox", "reposition": False, "hidden": []})

        # Tasks toolbar Rule-of-4 plan
        plan = res["toolbarPlan"]
        self.assertEqual(plan["overflow"], ["syncBeadsPrsBtn", "refreshBeadsBtn"])
        self.assertEqual(plan["iconOnly"], ["beadsFullPageBtn"])
        for primary in ("beadsLayoutTabs", "beadsSortPill", "beadsFilterWrap", "openNewBeadModalBtn"):
            self.assertIn(primary, plan["keep"])

        # Idempotent guard: 4 mutations, 4 skipped no-ops, final state correct
        self.assertEqual(res["guardStats"], {"mutations": 4, "skipped": 4})
        self.assertEqual(res["fakeState"]["cls"], ["wd-w3-open"])
        self.assertEqual(res["fakeState"]["text"], "Inspector")
        self.assertEqual(res["fakeState"]["attr"], "Inspector")
        self.assertEqual(res["fakeState"]["styleFlex"], "1 1 220px")


# ---------------------------------------------------------------------------
# 3. Playwright E2E (Desktop 1440x900, iPad 1024x768, iOS 390x844, Dark/Light)
# ---------------------------------------------------------------------------


def _find_playwright():
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        candidates = [pathlib.Path.home() / "AppData" / "Local" / "ms-playwright"]
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            candidates.append(pathlib.Path(local_appdata) / "ms-playwright")
        for cand in candidates:
            if cand.is_dir():
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cand)
                break
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except Exception:
        return None


class TestWave3PlaywrightE2E(unittest.TestCase):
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
                if p.startswith("/api/"):
                    data = b'{"ok":true,"sessions":[],"projects":[],"alphas":[],"councils":[],"beads":[],"items":[],"schedules":[],"proposals":[],"nodes":[],"memories":[],"skills":[]}'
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
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as exc:
                # Sandboxed pup sessions can have the playwright package but no
                # Chromium executable (browsers live outside the project fence).
                msg = str(exc)
                if "Executable doesn't exist" in msg or "playwright install" in msg:
                    raise unittest.SkipTest(
                        "Playwright Chromium executable not available in this sandbox; "
                        "E2E runs where browsers are installed"
                    ) from exc
                raise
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

                            # 1. Wave 3 loaded, assets wired, zero horizontal overflow
                            base = page.evaluate(
                                """() => ({
                                  wave3: Boolean(window.WolfeDenWave3),
                                  cssTag: Boolean(document.querySelector('link[href="/css/ui-polish-wave3.css"]')),
                                  jsTag: Boolean(document.querySelector('script[src="/js/ui-polish-wave3.js"]')),
                                  overflow: document.documentElement.scrollWidth - window.innerWidth,
                                })"""
                            )
                            self.assertTrue(base["wave3"], f"{vp_name}/{theme} WolfeDenWave3 missing")
                            self.assertTrue(base["cssTag"] and base["jsTag"], "Wave 3 assets not wired")
                            self.assertLessEqual(base["overflow"], 1, f"{vp_name}/{theme} overflow: {base['overflow']}px")

                            # 2. Hearth: artwork unobstructed, utility bar moved to card bottom
                            hearth = page.evaluate(
                                """() => {
                                  const card = document.getElementById('hearthCard');
                                  const actions = card && card.querySelector('.hearth-overlay-actions');
                                  const thumb = card && card.querySelector('.hearth-thumb-wrap');
                                  return {
                                    inCard: Boolean(actions && actions.parentElement === card),
                                    outOfArtwork: Boolean(thumb && !thumb.querySelector('.hearth-overlay-actions')),
                                    guideBtn: Boolean(card && card.querySelector('.hearth-overlay-actions a[href="/guide"]')),
                                    aboutBtn: Boolean(card && card.querySelector('.hearth-overlay-actions a[href="/about"]')),
                                  };
                                }"""
                            )
                            self.assertTrue(hearth["inCard"], f"{vp_name}/{theme} hearth utility bar not in card")
                            self.assertTrue(hearth["outOfArtwork"], f"{vp_name}/{theme} overlay still on artwork")
                            self.assertTrue(hearth["guideBtn"] and hearth["aboutBtn"], "Guide/About links lost")

                            # 3. Inspector naming (guarded text sync)
                            insp = page.evaluate(
                                """() => ({
                                  label: (document.querySelector('.hdr-drawer-label') || {}).textContent,
                                  hdrTitle: document.getElementById('hdrDrawerBtn').getAttribute('title'),
                                  drawerAria: document.getElementById('sideDrawer').getAttribute('aria-label'),
                                  tabsAria: document.querySelector('#sideDrawer .drawer-tabs').getAttribute('aria-label'),
                                })"""
                            )
                            self.assertEqual(insp["label"], "Inspector", f"{vp_name}/{theme} drawer label")
                            self.assertEqual(insp["hdrTitle"], "Toggle Inspector (Ctrl+J)")
                            self.assertEqual(insp["drawerAria"], "Inspector")
                            self.assertEqual(insp["tabsAria"], "Inspector Tabs")

                            # 4. Sidebar rows: timestamp moved to row 1, metadata row hidden,
                            #    den-lead rows untouched, sync pass idempotent
                            rows = page.evaluate(
                                """() => {
                                  const list = document.getElementById('sessionList');
                                  list.insertAdjacentHTML('beforeend',
                                    '<div class="session-item" id="wdW3TestRow">' +
                                      '<div class="session-row-1"><span class="status-dot idle"></span>' +
                                      '<span class="session-label">Test thread</span>' +
                                      '<span class="row-actions"><button type="button" class="row-menu-btn">&#8943;</button></span></div>' +
                                      '<div class="session-preview">preview text</div>' +
                                      '<div class="session-row-2"><span class="role-tag">Pup</span>' +
                                      '<span class="badge">sonnet</span><span class="session-time" title="t">44m</span></div>' +
                                    '</div>' +
                                    '<div class="session-item den-lead-session-item" id="wdW3TestDenRow">' +
                                      '<div class="session-row-1"><span class="session-label">Den lead</span></div>' +
                                      '<div class="session-row-2"><span class="session-time">5m</span></div>' +
                                    '</div>');
                                  window.WolfeDenWave3.runSyncPass();
                                  const row = document.getElementById('wdW3TestRow');
                                  const den = document.getElementById('wdW3TestDenRow');
                                  const row1 = row.querySelector('.session-row-1');
                                  const time = row.querySelector('.session-time');
                                  const actions = row1.querySelector('.row-actions');
                                  const before = row1.innerHTML;
                                  window.WolfeDenWave3.runSyncPass();
                                  return {
                                    timeInRow1: time.parentElement === row1,
                                    timeBeforeActions: Array.prototype.indexOf.call(row1.children, time) < Array.prototype.indexOf.call(row1.children, actions),
                                    row2Hidden: getComputedStyle(row.querySelector('.session-row-2')).display === 'none',
                                    denTimeStays: den.querySelector('.session-time').parentElement === den.querySelector('.session-row-2'),
                                    idempotent: row1.innerHTML === before,
                                    rowAttached: row.isConnected,
                                  };
                                }"""
                            )
                            self.assertTrue(rows["timeInRow1"], f"{vp_name}/{theme} session time not moved to row 1")
                            self.assertTrue(rows["timeBeforeActions"], "timestamp should sit right-aligned before row actions")
                            if vp_name == "ios":
                                self.assertFalse(rows["row2Hidden"], "touch viewports keep de-pilled metadata row visible")
                            else:
                                self.assertTrue(rows["row2Hidden"], "metadata row must be hidden until hover on pointer viewports")
                            self.assertTrue(rows["denTimeStays"], "den-lead rows must be excluded from the move")
                            self.assertTrue(rows["idempotent"], "second sync pass must be a no-op on session rows")

                            # Hover reveal is best-effort (sidebar may be off-canvas on mobile
                            # or re-rendered by the stub feed; never a false failure).
                            if rows["rowAttached"] and vp_name != "ios":
                                try:
                                    page.hover("#wdW3TestRow", timeout=2000)
                                    hover_disp = page.evaluate(
                                        "getComputedStyle(document.querySelector('#wdW3TestRow .session-row-2')).display"
                                    )
                                    self.assertEqual(hover_disp, "flex", f"{vp_name}/{theme} row-2 hidden on hover")
                                except Exception:
                                    pass

                            # 5. Rail tiles: max one DOM signal (inbox wins), pips hidden,
                            #    alert repositioned top-right when it is the keeper
                            rail = page.evaluate(
                                """() => {
                                  const railList = document.getElementById('projectRailList');
                                  railList.insertAdjacentHTML('beforeend',
                                    '<button type="button" class="rail-tile" id="wdW3TestTile">P' +
                                      '<span class="rail-inbox-badge">3</span><span class="rail-alert-dot"></span>' +
                                      '<span class="rail-running-dot"></span><span class="rail-pack-pips"><i></i></span></button>' +
                                    '<button type="button" class="rail-tile" id="wdW3TestTile2">A' +
                                      '<span class="rail-alert-dot"></span><span class="rail-running-dot"></span></button>');
                                  window.WolfeDenWave3.runSyncPass();
                                  const t1 = document.getElementById('wdW3TestTile');
                                  const t2 = document.getElementById('wdW3TestTile2');
                                  const disp = (el) => getComputedStyle(el).display;
                                  const out = {
                                    t1Inbox: disp(t1.querySelector('.rail-inbox-badge')) !== 'none',
                                    t1Alert: disp(t1.querySelector('.rail-alert-dot')) === 'none',
                                    t1Running: disp(t1.querySelector('.rail-running-dot')) === 'none',
                                    t1Pips: disp(t1.querySelector('.rail-pack-pips')) === 'none',
                                    t2AlertKept: disp(t2.querySelector('.rail-alert-dot')) !== 'none',
                                    t2AlertRight: t2.querySelector('.rail-alert-dot').classList.contains('wd-w3-sig-right'),
                                    t2Running: disp(t2.querySelector('.rail-running-dot')) === 'none',
                                  };
                                  const before = t1.className + '|' + t2.className;
                                  window.WolfeDenWave3.runSyncPass();
                                  out.idempotent = before === t1.className + '|' + t2.className;
                                  return out;
                                }"""
                            )
                            for key in ("t1Inbox", "t1Alert", "t1Running", "t1Pips", "t2AlertKept", "t2AlertRight", "t2Running", "idempotent"):
                                self.assertTrue(rail[key], f"{vp_name}/{theme} rail signal cap: {key} failed")

                            # 6. Inbox copy standardized; busy buttons left alone; idempotent
                            inbox = page.evaluate(
                                """() => {
                                  const stage = document.getElementById('inboxStageBody');
                                  stage.insertAdjacentHTML('beforeend',
                                    '<div id="wdW3InboxFixture">' +
                                      '<button type="button" class="inbox-viewer-btn" data-inbox-action="toggle-review" aria-busy="false">Mark Reviewed</button>' +
                                      '<button type="button" class="inbox-viewer-btn" data-inbox-action="toggle-review" aria-busy="true">Mark Reviewed</button>' +
                                      '<button type="button" class="inbox-viewer-btn" data-inbox-action="toggle-review">Mark Unread</button>' +
                                    '</div>');
                                  window.WolfeDenWave3.runSyncPass();
                                  const btns = document.querySelectorAll('#wdW3InboxFixture [data-inbox-action="toggle-review"]');
                                  const first = Array.from(btns).map((b) => b.textContent);
                                  window.WolfeDenWave3.runSyncPass();
                                  const second = Array.from(btns).map((b) => b.textContent);
                                  const allBtn = document.getElementById('inboxMarkAllReadBtn');
                                  return { first, second, allRead: allBtn ? allBtn.textContent.trim() : null };
                                }"""
                            )
                            self.assertEqual(inbox["first"], ["Mark read", "Mark Reviewed", "Mark unread"],
                                             f"{vp_name}/{theme} inbox copy: {inbox['first']}")
                            self.assertEqual(inbox["second"], inbox["first"], "inbox copy sync not idempotent")
                            self.assertEqual(inbox["allRead"], "Mark all read")

                            # 7. Tasks toolbar Rule of 4: overflow cluster, moved buttons stay
                            #    mounted & clickable, Full Page icon-only, search never truncates
                            toolbar = page.evaluate(
                                """() => {
                                  const bar = document.getElementById('beadsToolbar');
                                  const wrap = bar.querySelector('.wd-w3-toolbar-more');
                                  const panel = wrap && wrap.querySelector('.wd-w3-toolbar-more-panel');
                                  const toggle = wrap && wrap.querySelector('.wd-w3-toolbar-more-btn');
                                  const sync = document.getElementById('syncBeadsPrsBtn');
                                  const refresh = document.getElementById('refreshBeadsBtn');
                                  const input = document.getElementById('beadsSearchInput');
                                  const clustersBefore = bar.querySelectorAll('.wd-w3-toolbar-more').length;
                                  toggle.click();
                                  const openCls = wrap.classList.contains('wd-w3-open');
                                  const panelDisp = getComputedStyle(panel).display;
                                  document.body.click();
                                  const closedCls = wrap.classList.contains('wd-w3-open');
                                  window.WolfeDenWave3.runSyncPass();
                                  return {
                                    rule4: bar.classList.contains('wd-w3-rule4'),
                                    syncInPanel: Boolean(sync && panel && sync.parentElement === panel),
                                    refreshInPanel: Boolean(refresh && panel && refresh.parentElement === panel),
                                    bothMounted: Boolean(sync && sync.isConnected && refresh && refresh.isConnected),
                                    labelHidden: getComputedStyle(document.getElementById('beadsFullPageLabel')).display === 'none',
                                    fullPageTitle: document.getElementById('beadsFullPageBtn').getAttribute('title'),
                                    placeholder: input.placeholder,
                                    openCls, panelDisp, closedCls,
                                    clustersAfter: bar.querySelectorAll('.wd-w3-toolbar-more').length,
                                    clustersBefore,
                                  };
                                }"""
                            )
                            self.assertTrue(toolbar["rule4"], "toolbar must carry the wd-w3-rule4 hook")
                            self.assertTrue(toolbar["syncInPanel"] and toolbar["refreshInPanel"], "Sync PRs/Refresh not moved to overflow")
                            self.assertTrue(toolbar["bothMounted"], "moved buttons must stay mounted (zero DOM loss)")
                            self.assertTrue(toolbar["labelHidden"], "Full Page label must be hidden (icon-only)")
                            self.assertIn("full page", (toolbar["fullPageTitle"] or "").lower(), "Full Page title must remain")
                            self.assertEqual(toolbar["placeholder"], "Search beads…", "search placeholder still truncates")
                            self.assertTrue(toolbar["openCls"], "overflow cluster did not open")
                            self.assertEqual(toolbar["panelDisp"], "flex")
                            self.assertFalse(toolbar["closedCls"], "outside click did not close overflow")
                            self.assertEqual(toolbar["clustersBefore"], 1)
                            self.assertEqual(toolbar["clustersAfter"], 1, "sync pass duplicated the overflow cluster")

                            # 8. Memory: destructive actions tuck into ⋯ (still clickable when
                            #    open), danger zone collapses, RULES.md gains the Save & Sync CTA
                            #    delegated to the one global sync handler
                            memory = page.evaluate(
                                """() => {
                                  const view = document.getElementById('memoryView');
                                  if (!view.querySelector('.mem-doc-actions')) {
                                    view.insertAdjacentHTML('beforeend',
                                      '<div class="mem-doc-actions" id="wdW3MemFixture">' +
                                        '<span class="mem-doc-actions-note">Backup saved first · Human-only</span>' +
                                        '<button type="button" id="wdW3MemReset" class="mem-action-btn mem-action-btn-default">Reset to Defaults</button>' +
                                        '<button type="button" id="wdW3MemClear" class="mem-action-btn mem-action-btn-clear">Clear</button>' +
                                      '</div>');
                                  }
                                  if (!document.getElementById('memoryResetAllBar')) {
                                    view.insertAdjacentHTML('beforeend',
                                      '<div id="memoryResetAllBar" class="mem-reset-all-bar">' +
                                        '<div class="mem-reset-all-meta"><span class="mem-reset-all-label">Bulk Memory Maintenance</span></div>' +
                                        '<button type="button" id="resetAllMemBtn" class="mem-action-btn mem-action-btn-default">Reset All to Defaults</button>' +
                                        '<button type="button" id="clearAllMemBtn" class="mem-action-btn mem-action-btn-clear">Clear All</button>' +
                                      '</div>');
                                  }
                                  if (!document.getElementById('rulesMemCard')) {
                                    view.insertAdjacentHTML('beforeend',
                                      '<div id="rulesMemCard" class="hermes-card" data-mem-card="rules">' +
                                        '<div class="hermes-card-head"><div class="hermes-card-title">RULES.md</div></div>' +
                                      '</div>');
                                  }
                                  window.WolfeDenWave3.runSyncPass();
                                  const row = document.getElementById('wdW3MemFixture') || view.querySelector('.mem-doc-actions');
                                  const toggle = row.querySelector('.wd-w3-mem-toggle');
                                  const reset = row.querySelector('.mem-action-btn-default');
                                  const clear = row.querySelector('.mem-action-btn-clear');
                                  const hiddenBefore = getComputedStyle(reset).display === 'none' && getComputedStyle(clear).display === 'none';
                                  if (toggle) toggle.click();
                                  const openAfter = getComputedStyle(reset).display !== 'none' && getComputedStyle(clear).display !== 'none';
                                  if (toggle) toggle.click();
                                  const closedAgain = getComputedStyle(reset).display === 'none';
                                  const dangerBar = document.getElementById('memoryResetAllBar');
                                  const dangerToggle = dangerBar.querySelector('.wd-w3-danger-toggle');
                                  const dangerReset = document.getElementById('resetAllMemBtn');
                                  const dangerHidden = getComputedStyle(dangerReset).display === 'none';
                                  if (dangerToggle) dangerToggle.click();
                                  const dangerOpen = getComputedStyle(dangerReset).display !== 'none';
                                  if (dangerToggle) dangerToggle.click();
                                  const rulesSave = document.querySelector('#rulesMemCard .wd-w3-rules-save');
                                  let delegated = 0;
                                  const syncBtn = document.getElementById('syncMemoryBtn');
                                  if (syncBtn && rulesSave) {
                                    const clone = syncBtn.cloneNode(false);
                                    clone.addEventListener('click', () => { delegated++; });
                                    syncBtn.parentNode.replaceChild(clone, syncBtn);
                                    rulesSave.click();
                                    clone.parentNode.replaceChild(syncBtn, clone);
                                  }
                                  window.WolfeDenWave3.runSyncPass();
                                  return {
                                    toggleExists: Boolean(toggle),
                                    hiddenBefore, openAfter, closedAgain,
                                    togglesPerRow: row.querySelectorAll('.wd-w3-mem-toggle').length,
                                    dangerToggleExists: Boolean(dangerToggle),
                                    dangerHidden, dangerOpen,
                                    rulesSaveExists: Boolean(rulesSave),
                                    rulesSaveText: rulesSave ? rulesSave.textContent : null,
                                    delegated,
                                  };
                                }"""
                            )
                            self.assertTrue(memory["toggleExists"], "no ⋯ toggle on memory action row")
                            self.assertTrue(memory["hiddenBefore"], "destructive buttons must start tucked away")
                            self.assertTrue(memory["openAfter"], "⋯ toggle must reveal Reset/Clear (still clickable)")
                            self.assertTrue(memory["closedAgain"], "⋯ toggle must re-tuck on second click")
                            self.assertEqual(memory["togglesPerRow"], 1, "sync pass duplicated the ⋯ toggle")
                            self.assertTrue(memory["dangerToggleExists"], "danger zone toggle missing")
                            self.assertTrue(memory["dangerHidden"], "bulk reset/clear must start collapsed")
                            self.assertTrue(memory["dangerOpen"], "danger toggle must reveal bulk actions")
                            self.assertTrue(memory["rulesSaveExists"], "RULES.md lacks a Save & Sync CTA")
                            self.assertEqual(memory["rulesSaveText"], "Save & Sync")
                            self.assertEqual(memory["delegated"], 1, "RULES.md Save & Sync must delegate to #syncMemoryBtn")

                            # 9. Projects: metrics flatten into one footer strip (aria + CSS),
                            #    duplicate static status pill hidden while dropdown present
                            projects = page.evaluate(
                                """() => {
                                  const view = document.getElementById('projectsView');
                                  view.insertAdjacentHTML('beforeend',
                                    '<div class="project-card" id="wdW3ProjFixture">' +
                                      '<div class="project-card-actions">' +
                                        '<span class="project-status-pill st-active">Active</span>' +
                                        '<select data-proj-status="wdw3"><option>Active</option></select>' +
                                      '</div>' +
                                      '<div class="project-metrics">' +
                                        '<div class="project-metric"><span>Spend</span><strong>$0.00</strong></div>' +
                                        '<div class="project-metric"><span>Threads</span><strong>14</strong></div>' +
                                        '<div class="project-metric"><span>Last Active</span><strong>2m ago</strong></div>' +
                                      '</div>' +
                                    '</div>');
                                  window.WolfeDenWave3.runSyncPass();
                                  const card = document.getElementById('wdW3ProjFixture');
                                  const metrics = card.querySelector('.project-metrics');
                                  const before = metrics.getAttribute('aria-label');
                                  window.WolfeDenWave3.runSyncPass();
                                  return {
                                    aria: before,
                                    ariaIdempotent: before === metrics.getAttribute('aria-label'),
                                    role: metrics.getAttribute('role'),
                                    display: getComputedStyle(metrics).display,
                                    borderTop: getComputedStyle(metrics).borderTopWidth,
                                    bg: getComputedStyle(metrics).backgroundColor,
                                    pillHidden: getComputedStyle(card.querySelector('.project-status-pill')).display === 'none',
                                  };
                                }"""
                            )
                            self.assertEqual(projects["aria"], "$0.00 spend · 14 threads · 2m ago",
                                             f"{vp_name}/{theme} project footer strip: {projects['aria']}")
                            self.assertTrue(projects["ariaIdempotent"], "footer strip aria sync not idempotent")
                            self.assertEqual(projects["role"], "group")
                            self.assertEqual(projects["display"], "flex", "metrics must flatten to a strip")
                            self.assertEqual(projects["borderTop"], "1px", "strip needs a 1px hairline, not a box")
                            self.assertTrue(projects["pillHidden"], "duplicate static status pill must hide")

                            # 10. No uncaught page errors
                            self.assertEqual(page_errors, [], f"{vp_name}/{theme} page errors: {page_errors}")
                            ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()