#!/usr/bin/env python3
"""Hermetic unit + Playwright (Dark & Light) tests for Bead wp-e3l.16.

Favorite Threads + Pinned Companion Thread in Workspace Side Panel:
1. Static invariants, dark & light CSS parity across all three light-theme
   anchors, narrow-viewport layout guards, DOM-free pure helper block, and
   ``node --check`` across all inline ``<script>`` blocks.
2. Pure JS helpers executed verbatim in Node.js:
   - ``sessionMatchesIdOrAlias``
   - ``resolveSideThreadLineage`` (direct, 1-hop, multi-hop, cycle guard, archived, missing)
   - ``computeSideSwapState`` (swap Main <-> Side while preserving favoriteIds)
   - ``shouldShowInSideBadge``
   - ``shouldOpenDedicatedSideStream`` (zero duplicate SSE when Side == Main or inactive)
   - ``buildSideStreamMessages``
3. Hermetic Playwright Chromium E2E tests in BOTH Dark & Light themes:
   - Row star + Header star toggles persisted server-side (independent of ``pinned_ids``)
   - Left sidebar ``★`` Favorites filter toggle
   - Open in Side View (split button), ``IN SIDE`` badge, scrollable Favorites rail
   - Same-as-Main detection with zero duplicate SSE stream + "Pick next ★"
   - Unfavorable active Side thread stays open with "Not in Favorites — still open here" + re-star
   - 50/50 split toggle (``#drawerExpandBtn``) & Swap with Main (``⇄ Swap``)
   - Beta lock banner + Unlock flow
   - Close/reopen sidebar & full page reload restore saved tab + Side thread
   - Shift-rotation lineage auto-follow on reload (``rot-old`` -> ``rot-live``)
   - WCAG AA contrast (>= 4.5:1) in Dark & Light themes + narrow-viewport (>= 280px Main floor)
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
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import server as _server  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

MARKER_CSS = "/* --- Favorite Threads & Side View Panel (wp-e3l.16) --- */"
MARKER_CSS_END = "/* --- End Favorite Threads & Side View Panel (wp-e3l.16) --- */"
MARKER_HELPERS = "// --- Favorite Threads & Side View Pure Helpers (wp-e3l.16) ---"
MARKER_HELPERS_END = "// --- End Favorite Threads & Side View Pure Helpers (wp-e3l.16) ---"
MARKER_CTL = "// --- Favorite Threads & Side View Controller & Wiring (wp-e3l.16) ---"
MARKER_CTL_END = "// --- End Favorite Threads & Side View Controller & Wiring (wp-e3l.16) ---"

LIGHT_PREFIXES = (
    ':root[data-theme="light"]',
    "body.theme-light",
    "body.light",
)

FORBIDDEN_TZ_LITERALS = (
    "America/Los_Angeles",
    '"PST"',
    '"PDT"',
    '"PT"',
    "'PST'",
    "'PDT'",
    "'PT'",
)


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    assert text.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert text.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


def _run_node(script_text: str, filename: str = "test_wp_e3l_16.js") -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wp-e3l-16-node-", ignore_cleanup_errors=True) as td:
        script_path = pathlib.Path(td) / filename
        script_path.write_text(script_text, encoding="utf-8", newline="\n")
        return subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )


# ---------------------------------------------------------------------------
# Group 1: Static Invariants, Theme Parity & Syntax Check
# ---------------------------------------------------------------------------


class TestFavoriteSidePanelStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        cls.css_src = _extract_block(cls.html, MARKER_CSS, MARKER_CSS_END)
        cls.helpers_src = _extract_block(cls.html, MARKER_HELPERS, MARKER_HELPERS_END)
        cls.ctl_src = _extract_block(cls.html, MARKER_CTL, MARKER_CTL_END)

    def test_file_hygiene_and_node_check(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available on PATH")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreater(len(scripts), 0)
        combined = "\n;\n".join(scripts)
        with tempfile.TemporaryDirectory(prefix="wp-e3l-16-check-", ignore_cleanup_errors=True) as td:
            p = pathlib.Path(td) / "inline_scripts.js"
            p.write_text(combined, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

    def test_markers_unique_and_ordered(self) -> None:
        css_end = self.html.index(MARKER_CSS_END)
        helpers_start = self.html.index(MARKER_HELPERS)
        ctl_start = self.html.index(MARKER_CTL)
        self.assertLess(css_end, helpers_start)
        self.assertLess(helpers_start, ctl_start)

    def test_dom_anchors_and_preserved_controls(self) -> None:
        for dom_id in (
            "favFilterBtn",
            "hdrStarBtn",
            "hdrPinBtn",
            "drawerTabSide",
            "drawerSideBadge",
            "drawerSideActionDot",
            "drawerSideBody",
            "sideFavFilterWrap",
            "sideFavFilterInput",
            "sideFavRailShell",
            "sideFavPrevBtn",
            "sideFavViewport",
            "sideFavRail",
            "sideFavNextBtn",
            "sideThreadContainer",
            "drawerExpandBtn",
            "drawerTabArtifacts",
            "drawerTabSearch",
            "drawerTabChanges",
            "drawerTabTerminal",
        ):
            self.assertEqual(
                self.html.count(f'id="{dom_id}"'),
                1,
                f"expected exactly one id={dom_id!r} in index.html",
            )

    def test_css_light_parity_and_responsive_guards(self) -> None:
        css = self.css_src
        for tok in ("--star:", "--star-text:", "--star-soft:"):
            self.assertIn(tok, css)
        for prefix in LIGHT_PREFIXES:
            self.assertIn(prefix, css)
            for sel in (
                ".fav-chip",
                ".fav-chip.is-active",
                ".in-side-tag",
                ".side-banner.warn",
                ".side-msg",
                ".side-new-msg-pill",
            ):
                self.assertRegex(
                    css,
                    re.escape(prefix) + r"\s+" + re.escape(sel),
                    f"missing light-theme override: {prefix} {sel}",
                )
        self.assertIn("@media (max-width: 1180px)", css)
        self.assertIn(".thread-col { min-width: 280px; }", css)
        self.assertIn("@media (max-width: 960px)", css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)

    def test_pure_helpers_dom_free_and_no_hardcoded_tz(self) -> None:
        for forbidden in ("document.", "window.", "localStorage", "getElementById", "fetch("):
            self.assertNotIn(forbidden, self.helpers_src, f"pure helpers must be DOM-free ({forbidden!r})")
        for tz_lit in FORBIDDEN_TZ_LITERALS:
            self.assertNotIn(tz_lit, self.helpers_src)
            self.assertNotIn(tz_lit, self.ctl_src)

    def test_sse_lifecycle_cleanup_wired(self) -> None:
        self.assertIn("disconnectSideStream()", self.html)
        self.assertIn("syncSideStream()", self.html)
        self.assertIn("shouldOpenDedicatedSideStream(", self.ctl_src)
        self.assertIn('window.addEventListener("beforeunload", disconnectSideStream)', self.ctl_src)


# ---------------------------------------------------------------------------
# Group 2: Pure JS Helpers Executed Verbatim in Node.js
# ---------------------------------------------------------------------------

_JS_HELPER_TESTS = r"""
const assert = require("assert");

// 1. sessionMatchesIdOrAlias
assert.strictEqual(sessionMatchesIdOrAlias({ id: "harness:a", alias_ids: ["claude:a1"] }, "harness:a"), true);
assert.strictEqual(sessionMatchesIdOrAlias({ id: "harness:a", alias_ids: ["claude:a1"] }, "claude:a1"), true);
assert.strictEqual(sessionMatchesIdOrAlias({ id: "harness:a", alias_ids: ["claude:a1"] }, "harness:b"), false);
assert.strictEqual(sessionMatchesIdOrAlias(null, "harness:a"), false);
assert.strictEqual(sessionMatchesIdOrAlias({ id: "harness:a" }, ""), false);

// 2. resolveSideThreadLineage
{
  const sessions = [
    { id: "harness:s1", rotated_to: "harness:s2" },
    { id: "harness:s2", rotated_to: "harness:s3" },
    { id: "harness:s3" },
    { id: "harness:cyc1", rotated_to: "harness:cyc2" },
    { id: "harness:cyc2", rotated_to: "harness:cyc1" },
    { id: "harness:arch", alias_ids: ["claude:arch-old"] },
  ];
  const arch = new Set(["harness:arch"]);

  const empty = resolveSideThreadLineage("", sessions, arch);
  assert.strictEqual(empty.resolvedId, "");
  assert.strictEqual(empty.missing, false);

  const direct = resolveSideThreadLineage("harness:s3", sessions, arch);
  assert.strictEqual(direct.resolvedId, "harness:s3");
  assert.strictEqual(direct.rotatedFrom, "");
  assert.strictEqual(direct.archived, false);
  assert.strictEqual(direct.missing, false);

  const multiHop = resolveSideThreadLineage("harness:s1", sessions, arch);
  assert.strictEqual(multiHop.resolvedId, "harness:s3");
  assert.strictEqual(multiHop.rotatedFrom, "harness:s1");
  assert.strictEqual(multiHop.session.id, "harness:s3");

  const cyc = resolveSideThreadLineage("harness:cyc1", sessions, arch);
  assert.strictEqual(cyc.resolvedId, "harness:cyc2");
  assert.strictEqual(cyc.rotatedFrom, "harness:cyc1");

  const archivedViaAlias = resolveSideThreadLineage("claude:arch-old", sessions, arch);
  assert.strictEqual(archivedViaAlias.archived, true);

  const missing = resolveSideThreadLineage("harness:nope", sessions, arch);
  assert.strictEqual(missing.missing, true);
  assert.strictEqual(missing.session, null);

  // Empty sessions list (initial boot before fetch) must NOT falsely report missing
  const preBoot = resolveSideThreadLineage("harness:s3", [], arch);
  assert.strictEqual(preBoot.missing, false);
}

// 3. computeSideSwapState
{
  const favSet = new Set(["harness:a", "harness:b"]);
  const swapped = computeSideSwapState("harness:a", "harness:b", favSet);
  assert.strictEqual(swapped.swapped, true);
  assert.strictEqual(swapped.mainId, "harness:b");
  assert.strictEqual(swapped.sideId, "harness:a");
  assert.deepStrictEqual(swapped.favoriteIds, ["harness:a", "harness:b"]);
  assert.deepStrictEqual(Array.from(favSet), ["harness:a", "harness:b"], "input Set untouched");

  const same = computeSideSwapState("harness:a", "harness:a", ["harness:a"]);
  assert.strictEqual(same.swapped, false);
  assert.strictEqual(same.mainId, "harness:a");
  assert.strictEqual(same.sideId, "harness:a");

  const emptySide = computeSideSwapState("harness:a", "", ["harness:a"]);
  assert.strictEqual(emptySide.swapped, false);
}

// 4. shouldShowInSideBadge
{
  const sess = { id: "harness:b", alias_ids: ["claude:b-alias"] };
  assert.strictEqual(shouldShowInSideBadge(true, "side", "harness:b", sess), true);
  assert.strictEqual(shouldShowInSideBadge(true, "companion", "claude:b-alias", sess), true);
  assert.strictEqual(shouldShowInSideBadge(false, "side", "harness:b", sess), false);
  assert.strictEqual(shouldShowInSideBadge(true, "artifacts", "harness:b", sess), false);
  assert.strictEqual(shouldShowInSideBadge(true, "side", "harness:other", sess), false);
}

// 5. shouldOpenDedicatedSideStream (zero duplicate SSE!)
{
  assert.strictEqual(shouldOpenDedicatedSideStream(true, "side", "harness:b", "harness:a", "threads"), true);
  assert.strictEqual(shouldOpenDedicatedSideStream(true, "side", "harness:a", "harness:a", "threads"), false, "same as Main must not open duplicate SSE");
  assert.strictEqual(shouldOpenDedicatedSideStream(false, "side", "harness:b", "harness:a", "threads"), false, "closed drawer must not open SSE");
  assert.strictEqual(shouldOpenDedicatedSideStream(true, "artifacts", "harness:b", "harness:a", "threads"), false, "other drawer tab must not open SSE");
  assert.strictEqual(shouldOpenDedicatedSideStream(true, "side", "harness:b", "harness:a", "settings"), false, "non-threads view must not open SSE");
  assert.strictEqual(shouldOpenDedicatedSideStream(true, "side", "", "harness:a", "threads"), false);
}

// 6. buildSideStreamMessages
{
  const items = [
    { kind: "user", text: "Hello from human", timestamp: "2026-12-21T16:00:00Z" },
    { kind: "user", sender: "Wolfe", sender_type: "agent", text: "Relay note" },
    { kind: "assistant", text: "Reply from **Alpha**", timestamp: "2026-12-21T16:01:00Z" },
    { kind: "tool_use", name: "Bash" },
    { kind: "assistant", text: "   " },
    null,
  ];
  const out = buildSideStreamMessages(items);
  assert.strictEqual(out.length, 4);
  assert.strictEqual(out[0].kind, "user");
  assert.strictEqual(out[0].isHuman, true);
  assert.strictEqual(out[1].kind, "user");
  assert.strictEqual(out[1].isHuman, false);
  assert.strictEqual(out[1].sender, "Wolfe");
  assert.strictEqual(out[2].kind, "assistant");
  assert.strictEqual(out[3].kind, "tool");
  assert.strictEqual(out[3].text, "Bash");
}

console.log("WP_E3L_16_HELPERS_OK");
"""


class TestFavoriteSidePanelNodeUnit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        # normalizeDrawerTab lives in the wp-uu3 pure helpers block and is referenced by wp-e3l.16 helpers
        uu3_helpers = _extract_block(
            html,
            "// --- Right Side Panel Pure Helpers (wp-uu3) ---",
            "// --- End Right Side Panel Pure Helpers (wp-uu3) ---",
        )
        cls.uu3_helpers = uu3_helpers
        cls.helpers_src = _extract_block(html, MARKER_HELPERS, MARKER_HELPERS_END)

    def test_pure_helpers_in_node(self) -> None:
        proc = _run_node(self.uu3_helpers + "\n" + self.helpers_src + "\n" + _JS_HELPER_TESTS, "wp_e3l_16_helpers.js")
        self.assertEqual(
            proc.returncode,
            0,
            f"Node unit test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("WP_E3L_16_HELPERS_OK", proc.stdout)


# ---------------------------------------------------------------------------
# Group 3: Hermetic Playwright E2E Suite (Dark & Light Themes)
# ---------------------------------------------------------------------------

_JS_CONTRAST_FN = """
function computeEffectiveContrast(el) {
  function parseRgba(str) {
    const m = /rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/.exec(str || '');
    if (!m) return [0, 0, 0, 0];
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
  }
  function blend(fg, bg) {
    const a = fg[3];
    return [
      fg[0] * a + bg[0] * (1 - a),
      fg[1] * a + bg[1] * (1 - a),
      fg[2] * a + bg[2] * (1 - a),
      1,
    ];
  }
  const chain = [];
  let cur = el;
  while (cur && cur.nodeType === 1) {
    const bg = parseRgba(getComputedStyle(cur).backgroundColor);
    if (bg[3] > 0) chain.push(bg);
    if (bg[3] >= 0.999) break;
    cur = cur.parentElement;
  }
  let effBg = [18, 15, 13, 1];
  for (let i = chain.length - 1; i >= 0; i--) {
    effBg = blend(chain[i], effBg);
  }
  const fg = parseRgba(getComputedStyle(el).color);
  const effFg = fg[3] < 0.999 ? blend(fg, effBg) : fg;
  function relLum(rgb) {
    const a = [rgb[0], rgb[1], rgb[2]].map((v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
  }
  const l1 = relLum(effFg);
  const l2 = relLum(effBg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}
"""


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestFavoriteSidePanelPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """End-to-end Chromium verification in both Dark & Light themes."""

    def setUp(self) -> None:
        super().setUp()
        self._seed_threads()

    def _write_thread(self, run_id: str, meta: dict, messages: list[tuple[str, str]]) -> None:
        runs = pathlib.Path(self.runs_dir)
        full_meta = {
            "run_id": run_id,
            "session_id": f"{run_id}-uuid",
            "label": meta.get("label", run_id),
            "display_title": meta.get("display_title", meta.get("label", run_id)),
            "role": meta.get("role", "alpha"),
            "status": meta.get("status", "idle"),
            "model": meta.get("model", "claude-opus-4-6"),
            "cwd": str(self.repo_dir),
            "started_at": "2026-12-21T16:00:00Z",
            "updated_at": meta.get("updated_at", "2026-12-21T16:05:00Z"),
        }
        full_meta.update(meta)
        (runs / f"{run_id}.meta.json").write_text(json.dumps(full_meta, indent=2), encoding="utf-8", newline="\n")
        events = [{"type": "system", "subtype": "init", "session_id": full_meta["session_id"]}]
        for idx, (role, text) in enumerate(messages):
            ts = f"2026-12-21T16:0{min(idx + 1, 9)}:00Z"
            if role == "user":
                events.append({
                    "type": "user",
                    "timestamp": ts,
                    "message": {"role": "user", "content": text},
                })
            else:
                events.append({
                    "type": "assistant",
                    "timestamp": ts,
                    "message": {
                        "role": "assistant",
                        "model": full_meta["model"],
                        "content": [{"type": "text", "text": text}],
                    },
                })
        (runs / f"{run_id}.events.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def _seed_threads(self) -> None:
        self._write_thread(
            "alpha-main",
            {
                "label": "Alpha Main",
                "display_title": "Alpha Main",
                "role": "alpha",
                "status": "idle",
                "updated_at": "2026-12-21T16:10:00Z",
            },
            [
                ("user", "Status check on Main Alpha"),
                ("assistant", "Main Alpha is ready for dual-thread split view."),
            ],
        )
        self._write_thread(
            "alpha-fav",
            {
                "label": "Alpha Companion",
                "display_title": "Alpha Companion",
                "role": "alpha",
                "status": "idle",
                "status_preview": "Waiting on review handoff",
                "updated_at": "2026-12-21T16:09:00Z",
            },
            [
                ("user", "Prep companion thread notes"),
                ("assistant", "Companion Alpha transcript live inside Side View."),
            ],
        )
        self._write_thread(
            "beta-side",
            {
                "label": "Beta Builder",
                "display_title": "Beta Builder",
                "role": "beta",
                "status": "idle",
                "updated_at": "2026-12-21T16:08:00Z",
            },
            [
                ("user", "Run unit checks"),
                ("assistant", "Beta builder transcript ready."),
            ],
        )
        self._write_thread(
            "rot-old",
            {
                "label": "Rotated Old Shift",
                "display_title": "Rotated Shift Thread",
                "role": "alpha",
                "status": "done",
                "rotated_to": "harness:rot-live",
                "updated_at": "2026-12-21T16:01:00Z",
            },
            [("assistant", "Old shift before rotation.")],
        )
        self._write_thread(
            "rot-live",
            {
                "label": "Live Shift Companion",
                "display_title": "Live Shift Companion",
                "role": "alpha",
                "status": "idle",
                "rotated_from": "harness:rot-old",
                "updated_at": "2026-12-21T16:07:00Z",
            },
            [("assistant", "Auto-followed live shift companion content.")],
        )
        self._write_thread(
            "empty-side",
            {
                "label": "Empty Companion",
                "display_title": "Empty Companion",
                "role": "alpha",
                "status": "idle",
                "updated_at": "2026-12-21T16:06:00Z",
            },
            [],
        )
        _server._invalidate_sessions_cache()

    def _http_get_json(self, path: str) -> dict:
        with urllib.request.urlopen(f"{self.base_url}{path}", timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _run_theme_suite(self, theme: str) -> None:
        page_errors: list[str] = []
        console_errors: list[str] = []
        stream_requests: list[str] = []
        session_fetches: list[str] = []
        side_reply_bodies: list[dict] = []
        reply_attempt = {"count": 0}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1360, "height": 860})
            if theme == "light":
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )
            page.on(
                "request",
                lambda req: (
                    stream_requests.append(req.url)
                    if "/stream" in req.url and "/api/sessions/" in req.url
                    else (
                        session_fetches.append(req.url)
                        if "/api/sessions/" in req.url and "?after=0" in req.url
                        else None
                    )
                ),
            )

            def _handle_side_reply(route) -> None:
                req = route.request
                if req.method == "POST":
                    body = json.loads(req.post_data or "{}")
                    side_reply_bodies.append(body)
                    reply_attempt["count"] += 1
                    if reply_attempt["count"] == 1:
                        route.fulfill(
                            status=500,
                            content_type="application/json",
                            body=json.dumps({"error": "simulated failure"}),
                        )
                        return
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "queued": False}),
                    )
                    return
                route.continue_()

            page.route("**/api/sessions/harness%3Aalpha-fav/reply", _handle_side_reply)

            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_selector("button.session-item[data-id='harness:alpha-main']", timeout=15000)
            page.wait_for_selector("button.session-item[data-id='harness:alpha-fav']", timeout=15000)

            # 1. Select alpha-main in Main, star alpha-fav via row button & alpha-main via header button
            page.click("button.session-item[data-id='harness:alpha-main']")
            page.wait_for_selector("#hdrStarBtn", state="visible", timeout=10000)

            with page.expect_response(
                lambda r: "/favorite" in r.url and r.request.method == "POST" and r.status == 200,
                timeout=8000,
            ):
                page.click("button.row-star-btn[data-fav-id='harness:alpha-fav']")

            with page.expect_response(
                lambda r: "/favorite" in r.url and r.request.method == "POST" and r.status == 200,
                timeout=8000,
            ):
                page.click("#hdrStarBtn")

            cfg = self._http_get_json("/api/config")
            self.assertEqual(
                set(cfg.get("favorite_ids") or []),
                {"harness:alpha-fav", "harness:alpha-main"},
                f"[{theme}] server favorite_ids must contain both starred threads",
            )
            self.assertEqual(cfg.get("pinned_ids") or [], [], f"[{theme}] starring must not mutate pinned_ids")

            # Verify sidebar ★ Favorites filter button hides non-favorited beta-side, then restores
            page.click("#favFilterBtn")
            page.wait_for_function(
                "() => document.getElementById('favFilterBtn').classList.contains('active')"
                " && !document.querySelector(\"button.session-item[data-id='harness:beta-side']\")",
                timeout=5000,
            )
            page.click("#favFilterBtn")
            page.wait_for_selector("button.session-item[data-id='harness:beta-side']", timeout=5000)

            # 2. Open alpha-fav in Side View via split button -> verify Side tab, rail chips, IN SIDE tag & live messages
            page.locator("button.row-split-btn[data-side-open-id='harness:alpha-fav']").click(force=True)
            page.wait_for_function(
                """() => {
                  const dr = document.getElementById('sideDrawer');
                  const tab = document.getElementById('drawerTabSide');
                  const txt = (document.querySelector('#sideThreadContainer .side-thread-stream') || {}).textContent || '';
                  return dr && dr.classList.contains('open')
                    && tab && tab.classList.contains('active')
                    && txt.includes('Companion Alpha transcript live inside Side View.');
                }""",
                timeout=10000,
            )
            in_side_ok = page.evaluate(
                """() => {
                  const row = document.querySelector("button.session-item[data-id='harness:alpha-fav']");
                  const tag = row && row.querySelector('.in-side-tag');
                  const chips = document.querySelectorAll('#sideFavRail .fav-chip');
                  return {
                    hasClass: Boolean(row && row.classList.contains('is-in-side')),
                    tagText: tag ? tag.textContent.trim() : '',
                    chipCount: chips.length,
                    badgeText: (document.getElementById('drawerSideBadge') || {}).textContent || '',
                  };
                }"""
            )
            self.assertTrue(in_side_ok["hasClass"], f"[{theme}] alpha-fav row must have .is-in-side")
            self.assertEqual(in_side_ok["tagText"], "IN SIDE")
            self.assertEqual(in_side_ok["chipCount"], 2)
            self.assertEqual(in_side_ok["badgeText"].strip(), "2")

            # 3. Same-as-Main detection: click alpha-main chip in Favorites rail -> shows info banner & zero duplicate SSE!
            stream_requests.clear()
            page.click("#sideFavRail .fav-chip[data-fav-chip-id='harness:alpha-main']")
            page.wait_for_function(
                """() => {
                  const b = document.querySelector('#sideThreadContainer .side-banner.info');
                  return b && b.textContent.includes('Viewing the same thread as Main');
                }""",
                timeout=8000,
            )
            dup_streams = [u for u in stream_requests if "alpha-main" in u]
            self.assertEqual(
                dup_streams,
                [],
                f"[{theme}] viewing same thread in Side must NOT open duplicate SSE stream: {dup_streams}",
            )

            # Click "Pick next ★" -> switches Side back to alpha-fav
            page.click('#sideThreadContainer [data-side-act="pick-next"]')
            page.wait_for_function(
                """() => {
                  const cont = document.getElementById('sideThreadContainer');
                  const txt = (cont && cont.querySelector('.side-thread-stream') || {}).textContent || '';
                  return cont && cont.dataset.renderedSideId === 'harness:alpha-fav'
                    && txt.includes('Companion Alpha transcript live inside Side View.');
                }""",
                timeout=8000,
            )

            # 4. Unfavorable active Side thread stays open with soft warn banner + re-star recovery
            with page.expect_response(
                lambda r: "/favorite" in r.url and r.request.method == "POST" and r.status == 200,
                timeout=8000,
            ):
                page.locator("#sideFavRail .fav-chip[data-fav-chip-id='harness:alpha-fav'] .fav-chip-rm").click(force=True)
            page.wait_for_function(
                """() => {
                  const b = document.querySelector('#sideThreadContainer .side-banner.warn');
                  return b && b.textContent.includes('Not in Favorites');
                }""",
                timeout=8000,
            )

            # Check WCAG AA contrast in Dark & Light themes while warn banner + IN SIDE + composer are live
            page.fill("#sideThreadContainer .side-composer-input", "Quick companion check")
            page.focus("#sideThreadContainer .side-composer-input")
            contrasts = page.evaluate(
                "() => {\n"
                + _JS_CONTRAST_FN
                + """
                  const inSideTag = document.querySelector("button.session-item[data-id='harness:alpha-fav'] .in-side-tag");
                  const headTitle = document.querySelector('#sideThreadContainer .side-head-title');
                  const msg = document.querySelector('#sideThreadContainer .side-msg');
                  const warnBanner = document.querySelector('#sideThreadContainer .side-banner.warn');
                  const sendBtn = document.querySelector('#sideThreadContainer .side-send-btn');
                  return {
                    inSideTag: inSideTag ? computeEffectiveContrast(inSideTag) : 0,
                    headTitle: headTitle ? computeEffectiveContrast(headTitle) : 0,
                    msg: msg ? computeEffectiveContrast(msg) : 0,
                    warnBanner: warnBanner ? computeEffectiveContrast(warnBanner) : 0,
                    sendBtn: sendBtn ? computeEffectiveContrast(sendBtn) : 0,
                  };
                }"""
            )
            for label, ratio in contrasts.items():
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"[{theme}] WCAG AA contrast failed for {label}: {ratio:.2f} ({contrasts})",
                )

            # Re-star via banner button -> warn banner clears cleanly
            with page.expect_response(
                lambda r: "/favorite" in r.url and r.request.method == "POST" and r.status == 200,
                timeout=8000,
            ):
                page.click('#sideThreadContainer [data-side-act="restar"]')
            page.wait_for_function(
                "() => !document.querySelector('#sideThreadContainer .side-banner.warn')",
                timeout=8000,
            )

            # 4b. Side composer submit regression (Must-Fix #1):
            #     1st attempt fails (500) -> draft restored; 2nd attempt succeeds (200) -> posts { message, client_msg_id }
            page.fill("#sideThreadContainer .side-composer-input", "Quick companion check")
            page.click("#sideThreadContainer .side-send-btn")
            page.wait_for_function(
                """() => {
                  const ta = document.querySelector('#sideThreadContainer .side-composer-input');
                  const btn = document.querySelector('#sideThreadContainer .side-send-btn');
                  return ta && ta.value === 'Quick companion check' && btn && !btn.classList.contains('is-stop');
                }""",
                timeout=8000,
            )
            self.assertEqual(len(side_reply_bodies), 1, f"[{theme}] first submit must POST /reply")
            page.click("#sideThreadContainer .side-send-btn")
            page.wait_for_function(
                """() => {
                  const ta = document.querySelector('#sideThreadContainer .side-composer-input');
                  const btn = document.querySelector('#sideThreadContainer .side-send-btn');
                  return ta && ta.value === '' && btn && !btn.classList.contains('is-stop');
                }""",
                timeout=8000,
            )
            self.assertEqual(len(side_reply_bodies), 2)
            self.assertEqual(side_reply_bodies[1].get("message"), "Quick companion check")
            self.assertNotIn("prompt", side_reply_bodies[1])
            self.assertTrue(str(side_reply_bodies[1].get("client_msg_id") or "").startswith("side-"))

            # 4c. Empty 0-message companion thread must NOT re-fetch on tab switch (Must-Fix #2)
            session_fetches.clear()
            page.locator("button.row-split-btn[data-side-open-id='harness:empty-side']").click(force=True)
            page.wait_for_function(
                "() => (document.getElementById('sideThreadContainer') || {}).dataset.renderedSideId === 'harness:empty-side'"
                " && ((document.querySelector('#sideThreadContainer .side-thread-stream') || {}).textContent || '').includes('No messages yet')",
                timeout=8000,
            )
            initial_empty_fetches = len([u for u in session_fetches if "empty-side" in u])
            self.assertEqual(initial_empty_fetches, 1, f"[{theme}] empty thread should fetch once on initial load")
            page.click("#drawerTabArtifacts")
            page.click("#drawerTabSide")
            page.wait_for_function(
                "() => document.getElementById('drawerTabSide').classList.contains('active')",
                timeout=5000,
            )
            after_tab_empty_fetches = len([u for u in session_fetches if "empty-side" in u])
            self.assertEqual(
                after_tab_empty_fetches,
                initial_empty_fetches,
                f"[{theme}] empty thread must NOT refetch on tab switch: {session_fetches}",
            )

            # Switch Side back to alpha-fav for Swap test
            page.click("#sideFavRail .fav-chip[data-fav-chip-id='harness:alpha-fav']")
            page.wait_for_function(
                "() => (document.getElementById('sideThreadContainer') || {}).dataset.renderedSideId === 'harness:alpha-fav'",
                timeout=8000,
            )

            # 5. 50/50 Split toggle (#drawerExpandBtn) + Swap with Main (⇄ Swap)
            page.click("#drawerExpandBtn")
            page.wait_for_function(
                "() => document.getElementById('sideDrawer').classList.contains('is-expanded')"
                " && document.getElementById('sideDrawer').getBoundingClientRect().width >= 600",
                timeout=5000,
            )
            page.click("#drawerExpandBtn")
            page.wait_for_function(
                "() => !document.getElementById('sideDrawer').classList.contains('is-expanded')",
                timeout=5000,
            )

            # Swap Main (alpha-main) <-> Side (alpha-fav)
            page.click('#sideThreadContainer [data-side-act="swap"]')
            page.wait_for_function(
                """() => {
                  const cont = document.getElementById('sideThreadContainer');
                  const mainActive = document.querySelector("button.session-item.active[data-id='harness:alpha-fav']");
                  return cont && cont.dataset.renderedSideId === 'harness:alpha-main' && Boolean(mainActive);
                }""",
                timeout=10000,
            )
            # Favorites must remain intact after Swap
            self.assertEqual(
                page.locator("#sideFavRail .fav-chip").count(),
                2,
                f"[{theme}] Swap must preserve Favorites list",
            )

            # 6. Beta lock banner + Unlock flow
            page.locator("button.row-split-btn[data-side-open-id='harness:beta-side']").click(force=True)
            page.wait_for_function(
                """() => {
                  const b = document.querySelector('#sideThreadContainer .side-banner.info');
                  const ta = document.querySelector('#sideThreadContainer .side-composer-input');
                  return b && b.textContent.includes('Beta thread') && ta && ta.disabled;
                }""",
                timeout=10000,
            )
            page.click('#sideThreadContainer [data-side-act="unlock-beta"]')
            page.wait_for_function(
                """() => {
                  const ta = document.querySelector('#sideThreadContainer .side-composer-input');
                  return ta && !ta.disabled;
                }""",
                timeout=5000,
            )

            # 7. Narrow viewport (1024px) graceful layout: Main >= 280px & Side stays in viewport
            page.set_viewport_size({"width": 1024, "height": 800})
            layout = page.evaluate(
                """() => {
                  const mainRect = document.querySelector('.thread-col').getBoundingClientRect();
                  const drawerRect = document.getElementById('sideDrawer').getBoundingClientRect();
                  return {
                    mainWidth: mainRect.width,
                    drawerWidth: drawerRect.width,
                    drawerRight: drawerRect.right,
                    winWidth: window.innerWidth,
                  };
                }"""
            )
            self.assertGreaterEqual(layout["mainWidth"], 280, f"[{theme}] Main pane must preserve >=280px floor: {layout}")
            self.assertLessEqual(layout["drawerRight"], layout["winWidth"] + 2, f"[{theme}] Side drawer must not overflow viewport: {layout}")
            page.set_viewport_size({"width": 1360, "height": 860})

            # 8. Close/reopen sidebar & full page reload restore saved tab + Side thread
            page.click("#sideFavRail .fav-chip[data-fav-chip-id='harness:alpha-main']")
            page.wait_for_function(
                "() => (document.getElementById('sideThreadContainer') || {}).dataset.renderedSideId === 'harness:alpha-main'",
                timeout=8000,
            )
            # Close drawer via header Panel button -> reopen -> Side tab & Alpha Main restored
            page.click("#hdrDrawerBtn")
            page.wait_for_function(
                "() => !document.getElementById('sideDrawer').classList.contains('open')",
                timeout=5000,
            )
            page.click("#hdrDrawerBtn")
            page.wait_for_function(
                """() => {
                  const dr = document.getElementById('sideDrawer');
                  const tab = document.getElementById('drawerTabSide');
                  const cont = document.getElementById('sideThreadContainer');
                  return dr.classList.contains('open') && tab.classList.contains('active')
                    && cont && cont.dataset.renderedSideId === 'harness:alpha-main';
                }""",
                timeout=8000,
            )

            # Full browser reload restores open drawer, ★ Side tab, Favorites, and Alpha Main in Side View
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function(
                """() => {
                  const dr = document.getElementById('sideDrawer');
                  const tab = document.getElementById('drawerTabSide');
                  const cont = document.getElementById('sideThreadContainer');
                  const chips = document.querySelectorAll('#sideFavRail .fav-chip').length;
                  return dr && dr.classList.contains('open')
                    && tab && tab.classList.contains('active')
                    && cont && cont.dataset.renderedSideId === 'harness:alpha-main'
                    && chips === 2;
                }""",
                timeout=15000,
            )

            # 9. Shift-rotation lineage auto-follow on reload (rot-old -> rot-live)
            page.evaluate("() => localStorage.setItem('wolfeden.sideThreadId', 'harness:rot-old')")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function(
                """() => {
                  const cont = document.getElementById('sideThreadContainer');
                  const stream = (cont && cont.querySelector('.side-thread-stream') || {}).textContent || '';
                  return cont && cont.dataset.renderedSideId === 'harness:rot-live'
                    && stream.includes('Auto-followed live shift companion content.')
                    && localStorage.getItem('wolfeden.sideThreadId') === 'harness:rot-live';
                }""",
                timeout=15000,
            )

            # 10. Archiving the active Side thread disconnects its SSE stream cleanly (Must-Fix #3)
            page.evaluate(
                """async () => {
                  await fetch('/api/sessions/harness%3Arot-live/archive', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ archived: true }),
                  });
                }"""
            )
            page.wait_for_function(
                """() => {
                  const txt = (document.getElementById('sideThreadContainer') || {}).textContent || '';
                  return txt.includes('Saved Side thread was archived or removed');
                }""",
                timeout=10000,
            )

            browser.close()

        self.assertEqual(page_errors, [], f"[{theme}] unexpected pageerror(s): {page_errors}")
        self.assertEqual(console_errors, [], f"[{theme}] unexpected console error(s): {console_errors}")

    def test_favorite_side_panel_e2e_dark_theme(self) -> None:
        self._run_theme_suite("dark")

    def test_favorite_side_panel_e2e_light_theme(self) -> None:
        self._run_theme_suite("light")


if __name__ == "__main__":
    unittest.main()
