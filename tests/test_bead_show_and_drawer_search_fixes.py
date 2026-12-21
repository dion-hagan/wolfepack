"""Regression tests for the Bead Show dossier and right-drawer search fixes.

Two bugs, two guards:

* ``wp-e3l.9`` -- the Bead Show dossier used to dump the raw sitrep preamble
  unconditionally above the pretty body, so every bead showed its description
  twice and the card header read "legacy description" even for pretty-rendered
  beads. Both structured PACK-SITREP and plain beads now route through
  ``renderPrettyBeadBodyHtml`` inside ``.bead-show-pretty-legacy``, and the
  header is a ``PACK-SITREP`` / ``Description`` ternary.
* ``wp-e3l.6`` -- the drawer search head laid its input and scope pills out in
  one row, squeezing ``#drawerSearchInput`` to an unusable width, and
  ``.drawer-search-scopes`` painted a second border inside the head. The head
  is now a vertical stack and the scopes row owns no border of its own.

Class 1 asserts the static invariants in ``packages/wolfeden/index.html``
(LF, no BOM, no "legacy description", pretty routing, CSS shape).
Class 2 drives the real UI in headless Chromium (dark then light) against a
hermetic server whose ``bd`` binary is a fake CLI seeded with one plain and
one structured bead: standard rendering, the interactive acceptance checklist
(optimistic progress + PATCH persisted through the fake data file), and the
drawer-search input geometry.

Everything runs inside the ``tests._isolation`` sandbox; no live state and no
real ``bd`` binary is touched.
"""

import json
import os
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _path in (str(ROOT), str(WOLFEDEN_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from tests._isolation import install_test_sandbox  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module.
install_test_sandbox()

import beads_store as _beads_store  # noqa: E402

# Capture the real client methods before _HermeticE2EServerMixin swaps
# list_beads for its synthetic-row stub during setUp.
_ORIG_LIST_BEADS = _beads_store.BeadsClient.list_beads
_ORIG_GET_BEAD = _beads_store.BeadsClient.get_bead
_ORIG_UPDATE_BEAD = _beads_store.BeadsClient.update_bead

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    LIGHT_THEME_INIT_SCRIPT,
    _HermeticE2EServerMixin,
)

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


INDEX_HTML_PATH = WOLFEDEN_DIR / "index.html"

STD_BEAD_ID = "wp-fix-std"
SITREP_BEAD_ID = "wp-fix-sitrep"

STD_BEAD_DESCRIPTION = (
    "Investigate drawer search width in packages/wolfeden/index.html. "
    "1. Stack .drawer-search-head vertically. "
    "2. Verify #drawerSearchInput bounding box."
)

SITREP_BEAD_DESCRIPTION = (
    "Short sitrep intro touching `renderBeadShowPage` in packages/wolfeden/index.html.\n"
    "\n"
    "### 1. MISSION\n"
    "Route both structured and standard beads through `renderPrettyBeadBodyHtml`.\n"
    "\n"
    "### 2. ACCEPTANCE\n"
    "- [ ] First unchecked acceptance gate\n"
    "- [x] Second completed acceptance gate\n"
    "\n"
    "### 3. FLEET & SCOPE\n"
    "Files: packages/wolfeden/index.html and tests/test_bead_show_and_drawer_search_fixes.py.\n"
    "\n"
    "### 4. RISKS & BLOCKERS\n"
    "None.\n"
)

# A minimal fake `bd` CLI. beads_store resolves a `.py` WOLFEPACK_BD_BIN target
# under sys.executable, so this runs on Windows without a shell. The bead list
# lives in FAKE_BD_DATA_FILE (JSON array); `update --description` persists back
# into that file so a UI PATCH round-trip is observable on disk.
_FAKE_BD_SOURCE = r'''#!/usr/bin/env python3
"""Fake bd CLI: version / list / ready / show / update over a JSON data file."""
import json
import os
import sys

DATA_FILE = os.environ.get("FAKE_BD_DATA_FILE", "")
VERSION_LINE = "bd version 0.42.0-fake"


def _load():
    try:
        with open(DATA_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _save(beads):
    with open(DATA_FILE, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(beads, fh, indent=2)
        fh.write("\n")


def _flag_value(argv, name):
    if name in argv:
        idx = argv.index(name)
        if idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def main():
    argv = sys.argv[1:]
    if not argv:
        sys.stderr.write("fake bd: usage\n")
        return 1
    command = argv[0]
    if command in ("--version", "version"):
        sys.stdout.write(VERSION_LINE + "\n")
        return 0
    beads = _load()
    if command == "list":
        sys.stdout.write(json.dumps(beads) + "\n")
        return 0
    if command == "ready":
        ready = [b for b in beads if str(b.get("status")) == "open"]
        sys.stdout.write(json.dumps(ready) + "\n")
        return 0
    if command == "show":
        bead_id = argv[1] if len(argv) > 1 else ""
        for bead in beads:
            if str(bead.get("id")) == bead_id:
                sys.stdout.write(json.dumps(bead) + "\n")
                return 0
        sys.stderr.write("fake bd: bead " + bead_id + " not found\n")
        return 1
    if command == "update":
        bead_id = argv[1] if len(argv) > 1 else ""
        description = _flag_value(argv, "--description")
        for bead in beads:
            if str(bead.get("id")) == bead_id:
                if description is not None:
                    bead["description"] = description
                _save(beads)
                sys.stdout.write(json.dumps(bead) + "\n")
                return 0
        sys.stderr.write("fake bd: bead " + bead_id + " not found\n")
        return 1
    sys.stderr.write("fake bd: unsupported command: " + command + "\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''


def _seed_beads():
    """Two beads in the row shape beads_store expects from `bd list --json`."""
    return [
        {
            "id": STD_BEAD_ID,
            "title": "Standard non-SITREP bead",
            "status": "open",
            "priority": "2",
            "labels": ["ui", "p1"],
            "assignee": None,
            "description": STD_BEAD_DESCRIPTION,
            "issue_type": "task",
            "depends_on": [],
            "notes": [],
            "created_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T00:00:00Z",
        },
        {
            "id": SITREP_BEAD_ID,
            "title": "Structured PACK-SITREP bead",
            "status": "open",
            "priority": "1",
            "labels": ["sitrep", "p1"],
            "assignee": None,
            "description": SITREP_BEAD_DESCRIPTION,
            "issue_type": "task",
            "depends_on": [],
            "notes": [],
            "created_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T00:00:00Z",
        },
    ]


class TestBeadShowAndDrawerSearchStatic(unittest.TestCase):
    """Static invariants in packages/wolfeden/index.html (no browser needed)."""

    def setUp(self):
        self.raw = INDEX_HTML_PATH.read_bytes()
        self.html = self.raw.decode("utf-8")

    def test_index_html_is_lf_with_no_bom(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html starts with a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html contains CRLF line endings")

    def test_this_test_file_is_lf_with_no_bom(self):
        raw = pathlib.Path(__file__).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "this test file starts with a UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "this test file contains CRLF line endings")

    def _render_bead_show_page_slice(self):
        start = self.html.index("function renderBeadShowPage()")
        nxt = re.compile(r"\n  (?:async )?function \w").search(self.html, start + 10)
        end = nxt.start() if nxt else len(self.html)
        return self.html[start:end]

    def test_render_bead_show_page_dossier_contract(self):
        page_slice = self._render_bead_show_page_slice()
        # The old header suffix must be gone from the function and the file.
        self.assertNotIn("legacy description", page_slice)
        self.assertNotIn("legacy description", self.html)
        # Every bead routes through the pretty body renderer with live checkboxes.
        self.assertIn("renderPrettyBeadBodyHtml(bead.description", page_slice)
        self.assertIn("interactiveCheckboxes: true", page_slice)
        self.assertIn("bead-show-pretty-legacy", page_slice)
        # Card header is a structured/plain ternary, never "legacy description".
        self.assertIn('parsed.structured ? "PACK-SITREP" : "Description"', page_slice)
        # The fallback branch keeps its preamble only for structured beads.
        self.assertIn("if (parsed.structured && parsed.preamble)", page_slice)

    def test_drawer_search_head_stacks_vertically(self):
        m = re.search(r"\.drawer-search-head\s*\{([^}]*)\}", self.html)
        self.assertIsNotNone(m, ".drawer-search-head base rule not found")
        body = m.group(1)
        self.assertIn("flex-direction: column", body)
        self.assertIn("align-items: stretch", body)
        self.assertIn("flex-shrink: 0", body)

    def test_drawer_search_input_wrap_is_full_width(self):
        m = re.search(r"\.drawer-search-input-wrap\s*\{([^}]*)\}", self.html)
        self.assertIsNotNone(m, ".drawer-search-input-wrap base rule not found")
        body = m.group(1)
        self.assertIn("width: 100%", body)
        self.assertIn("min-width: 0", body)
        self.assertIn("box-sizing: border-box", body)

    def test_drawer_search_scopes_has_no_border_of_its_own(self):
        blocks = re.findall(r"\.drawer-search-scopes\s*\{([^}]*)\}", self.html)
        self.assertTrue(blocks, "no .drawer-search-scopes rule found")
        for body in blocks:
            self.assertNotIn("border-bottom", body)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestBeadShowAndDrawerSearchPlaywrightE2E(_HermeticE2EServerMixin, unittest.TestCase):
    """Drive the bead-show dossier and drawer search in headless Chromium."""

    def setUp(self):
        self._setup_hermetic_server()

        # Fake bd CLI + data file: the real BeadsClient subprocess path.
        self.fake_bd_path = self.root / "fake_bd.py"
        self.fake_bd_path.write_text(_FAKE_BD_SOURCE, encoding="utf-8", newline="\n")
        self.fake_bd_data_path = self.root / "fake_bd_data.json"
        self._write_fake_bd_data(_seed_beads())

        for key, value in (
            ("WOLFEPACK_BD_BIN", str(self.fake_bd_path)),
            ("FAKE_BD_DATA_FILE", str(self.fake_bd_data_path)),
        ):
            old = os.environ.get(key)

            def _restore_env(key=key, old=old):
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

            self._stack.callback(_restore_env)
            os.environ[key] = value

        # Undo the mixin's synthetic list_beads stub: this test needs the real
        # client -> fake bd subprocess path for list/show/update. The captures
        # were taken at module import, before any patching.
        for name, orig in (
            ("list_beads", _ORIG_LIST_BEADS),
            ("get_bead", _ORIG_GET_BEAD),
            ("update_bead", _ORIG_UPDATE_BEAD),
        ):
            self._stack.callback(
                lambda name=name, orig=orig: setattr(_beads_store.BeadsClient, name, orig)
            )
            setattr(_beads_store.BeadsClient, name, orig)

        self._stack.callback(_beads_store.clear_beads_read_cache)
        _beads_store.clear_beads_read_cache()
        self._clear_all_caches()

    def _write_fake_bd_data(self, beads):
        self.fake_bd_data_path.write_text(
            json.dumps(beads, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

    # -- one full pass per theme ---------------------------------------------

    def test_bead_show_dossier_and_drawer_search_dark_and_light(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                for theme in ("dark", "light"):
                    with self.subTest(theme=theme):
                        if theme == "light":
                            # The dark pass mutated the sitrep bead via PATCH;
                            # reset the seed so both passes start identically.
                            self._write_fake_bd_data(_seed_beads())
                            _beads_store.clear_beads_read_cache()
                        self._run_theme_pass(browser, theme)
            finally:
                browser.close()

    def _run_theme_pass(self, browser, theme):
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        if theme == "light":
            context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
        page = context.new_page()
        page_errors = []
        console_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        def _on_console(msg):
            if msg.type == "error":
                console_errors.append(msg.text)

        page.on("console", _on_console)
        try:
            page.goto(self.base_url + "/", wait_until="domcontentloaded")
            page.wait_for_selector("#sessionList", state="visible", timeout=20000)
            # Readiness: the app keeps its state in an IIFE-scoped const, so
            # window.state may never appear; a rendered session item proves the
            # server round-trips work either way.
            page.wait_for_function(
                "() => !!(window.state && window.state.activeProjectId)"
                " || !!document.querySelector('#sessionList .session-item')",
                timeout=20000,
            )
            if theme == "light":
                if page.evaluate("() => !!document.body"):
                    page.evaluate(LIGHT_THEME_EVALUATE)

            self._check_standard_bead(page, theme)
            self._check_sitrep_bead_and_toggle(page, theme)
            # Reload before the drawer check: _openBeadShowPage switches the
            # shell to the bead-show page and closing it lands on the "tasks"
            # (command) view, which hides the session sidebar. A fresh load
            # returns to the default threads view so the session-item click
            # finds a visible row, and the open drawer cannot overlap the
            # bead-page controls.
            page.goto(self.base_url + "/", wait_until="domcontentloaded")
            page.wait_for_selector("#sessionList", state="visible", timeout=20000)
            if theme == "light" and page.evaluate("() => !!document.body"):
                page.evaluate(LIGHT_THEME_EVALUATE)
            actual_theme = page.evaluate(
                "() => document.documentElement.getAttribute('data-theme') || 'dark'"
            )
            self.assertEqual(actual_theme, theme, f"[{theme}] expected theme active after reload")
            self._check_drawer_search(page, theme)

            self.assertEqual(page_errors, [], f"[{theme}] unexpected page errors: {page_errors}")
            self.assertEqual(
                console_errors,
                [],
                f"[{theme}] unexpected console errors: {console_errors}",
            )
        finally:
            context.close()

    # -- wp-e3l.9: standard (non-SITREP) bead ---------------------------------

    def _check_standard_bead(self, page, theme):
        page.evaluate("bid => window._openBeadShowPage(bid)", STD_BEAD_ID)
        page.wait_for_selector("#beadShowView.open", state="visible", timeout=20000)
        page.wait_for_function(
            """bid => {
                const chip = document.querySelector('#beadShowIdChip');
                return !!(chip && chip.textContent.indexOf(bid) !== -1);
            }""",
            arg=STD_BEAD_ID,
            timeout=20000,
        )
        page.wait_for_selector("#beadShowView .bead-show-card-head", state="visible", timeout=20000)

        first_head = (page.locator("#beadShowView .bead-show-card-head").first.text_content() or "").strip()
        self.assertEqual(first_head, "Description", f"[{theme}] standard bead card header")

        view_text = page.text_content("#beadShowView") or ""
        self.assertNotIn(
            "legacy description",
            view_text.lower(),
            f"[{theme}] 'legacy description' leaked into the dossier",
        )
        self.assertGreaterEqual(
            page.locator("#beadShowView .bead-pretty-body").count(),
            1,
            f"[{theme}] pretty body not rendered for a standard bead",
        )
        self.assertEqual(
            page.locator("#beadShowView .sitrep-preamble").count(),
            0,
            f"[{theme}] the unconditional preamble dump is back",
        )
        # The old bug duplicated the description; it must appear exactly once.
        self.assertEqual(
            view_text.count("Investigate drawer search width"),
            1,
            f"[{theme}] standard description rendered more than once (or not at all)",
        )

    # -- wp-e3l.9: structured PACK-SITREP bead + interactive checklist ---------

    def _check_sitrep_bead_and_toggle(self, page, theme):
        page.evaluate("bid => window._openBeadShowPage(bid)", SITREP_BEAD_ID)
        page.wait_for_function(
            """() => {
                const chip = document.querySelector('#beadShowIdChip');
                const sections = document.querySelectorAll('#beadShowView .bead-pretty-section');
                return !!(chip && chip.textContent.indexOf('wp-fix-sitrep') !== -1
                          && sections.length >= 4);
            }""",
            timeout=20000,
        )

        first_head = (page.locator("#beadShowView .bead-show-card-head").first.text_content() or "").strip()
        self.assertEqual(first_head, "PACK-SITREP", f"[{theme}] structured bead card header")
        self.assertEqual(
            page.locator("#beadShowView .sitrep-preamble").count(),
            0,
            f"[{theme}] preamble duplicated above the pretty body",
        )
        self.assertEqual(
            page.locator("#beadShowView .bead-pretty-lead").count(),
            1,
            f"[{theme}] sitrep lead missing",
        )
        self.assertGreaterEqual(
            page.locator("#beadShowView code.bead-pretty-code").count(),
            1,
            f"[{theme}] inline code chip missing",
        )
        self.assertGreaterEqual(
            page.locator("#beadShowView .bead-pretty-file-chip").count(),
            1,
            f"[{theme}] file-path chip missing",
        )

        # Exactly one progress fill (the old fallback banner must not double up).
        self.assertEqual(
            page.locator("#beadShowView #beadShowSitrepProgress").count(),
            1,
            f"[{theme}] expected exactly one #beadShowSitrepProgress fill",
        )
        page.wait_for_function(
            """() => {
                const el = document.querySelector('#beadShowSitrepProgress');
                return !!el && el.style.width === '50%';
            }""",
            timeout=10000,
        )
        label = page.text_content("#beadShowSitrepProgressLabel") or ""
        self.assertIn("1/2", label, f"[{theme}] initial progress label: {label!r}")

        # Toggle the one unchecked acceptance gate -> optimistic 100% + PATCH.
        unchecked = page.locator("#beadShowView .sitrep-check-item:not(.is-checked)")
        self.assertEqual(unchecked.count(), 1, f"[{theme}] expected exactly one unchecked gate")
        with page.expect_response(
            lambda resp: "wp-fix-sitrep" in resp.url and resp.request.method == "PATCH",
            timeout=20000,
        ) as resp_info:
            unchecked.first.click()
        resp = resp_info.value
        self.assertEqual(resp.status, 200, f"[{theme}] acceptance PATCH failed: {resp.status}")

        page.wait_for_function(
            """() => {
                const el = document.querySelector('#beadShowSitrepProgress');
                return !!el && el.style.width === '100%';
            }""",
            timeout=10000,
        )
        label = page.text_content("#beadShowSitrepProgressLabel") or ""
        self.assertIn("2/2", label, f"[{theme}] post-toggle progress label: {label!r}")

        disk = json.loads(self.fake_bd_data_path.read_text(encoding="utf-8"))
        sitrep = next(b for b in disk if b.get("id") == SITREP_BEAD_ID)
        self.assertIn(
            "- [x] First unchecked acceptance gate",
            sitrep.get("description", ""),
            f"[{theme}] PATCH was not persisted through the bd CLI",
        )

    # -- wp-e3l.6: drawer search geometry -------------------------------------

    def _check_drawer_search(self, page, theme):
        # The page was just reloaded, so the shell is back on the default
        # threads view and the bead-show page is gone.
        item = page.locator('#sessionList .session-item[data-id="harness:smoke-beta-1"]').first
        item.wait_for(state="visible", timeout=20000)
        item.click()
        btn = page.locator("#hdrSearchBtn")
        btn.wait_for(state="visible", timeout=20000)
        btn.click()
        page.wait_for_selector("#sideDrawer.open", state="visible", timeout=20000)
        search_input = page.locator("#drawerSearchInput")
        search_input.wait_for(state="visible", timeout=20000)

        box = search_input.bounding_box()
        self.assertIsNotNone(box, f"[{theme}] drawer search input has no bounding box")
        self.assertGreaterEqual(
            box["width"],
            140,
            f"[{theme}] drawer search input squeezed to {box['width']:.0f}px",
        )

        scope_border = page.evaluate(
            """() => {
                const el = document.querySelector('#drawerSearchScopes');
                if (!el) return null;
                const cs = getComputedStyle(el);
                return [cs.borderBottomStyle, cs.borderBottomWidth];
            }"""
        )
        self.assertIsNotNone(scope_border, f"[{theme}] #drawerSearchScopes not rendered")
        style, width = scope_border
        self.assertTrue(
            style == "none" or width in ("0px", "0"),
            f"[{theme}] .drawer-search-scopes still paints a border: {scope_border}",
        )


if __name__ == "__main__":  # pragma: no cover
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    unittest.main(verbosity=2)
