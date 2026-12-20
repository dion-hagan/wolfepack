#!/usr/bin/env python3
"""Hermetic tests for the /about page and its wiring (Bead wp-g7v).

The feature spans four surfaces:

* ``packages/wolfeden/about.html`` -- the new "Leading the Pack" page: hero +
  TL;DR card + 4 pillar pills, the interactive 5-station Agent Assembly Line
  (conveyor card, forward/return protocol rails, envelope inspector, Happy
  Path vs Escalation scenarios, playback controls), the adapted Blog 10 prose
  with its diagram, reduced-motion support, 3-selector light-theme parity and
  zero external CDNs;
* ``packages/wolfeden/server.py`` -- the ``/about`` + ``/about.html`` routes
  and the ``/assets/<name>`` static fence (``_serve_asset``);
* ``packages/wolfeden/assets/blog-10-hero.jpg`` and ``blog-10-diagram.svg``
  -- the two new static assets;
* navigation wiring in ``index.html`` (``#hearthCard``,
  ``#mobileSidebarFooter``) and ``guide.html`` (``.mobile-bar-actions``,
  ``.rail-actions``, ``.guide-footer``).

Four groups, mirroring the bead's Done-when list:

1. ``TestAboutRoutesAndAssets`` -- a real in-process WolfeDen server on an
   ephemeral loopback port: ``GET /about`` / ``GET /about.html`` serve the
   page, both blog-10 assets serve with the right content type and bytes, and
   five raw/URL-encoded path-traversal forms against ``/assets/`` are fenced
   (400/403/404, never a source or page leak). Requests go through
   ``http.client`` so the request target reaches the server verbatim -- no
   client-side URL normalization hides the attack.
2. ``TestAboutHtmlInvariants`` -- static gates over ``about.html``: file
   hygiene, hero/TL;DR/pillars, assembly-line ordering and DOM (6 station
   buttons, conveyor card, 4+4 rail packets, 8 controls, both scenarios),
   reduced motion in CSS + JS, light-theme parity + toggle, diagram +
   cross-links, zero external CDNs, and the global time-zone rule (no
   hardcoded zone literals; ``timeZoneName: "short"``).
3. ``TestAboutNavigationLinks`` -- the ``/guide`` and ``/about`` links inside
   the two index.html sidebar blocks and the three guide.html action strips.
4. ``TestExtractedScriptsNodeCheck`` -- ``node --check`` over every inline
   ``<script>`` block of ``about.html`` and ``index.html``.

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module
load before ``server`` is imported, the HTTP server binds an ephemeral
loopback port, every Node run happens in a per-test
``tempfile.TemporaryDirectory``, and no live WolfeDen state is read or
written.
"""

from __future__ import annotations

import http.client
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
ABOUT_HTML = WOLFEDEN_DIR / "about.html"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
ASSETS_DIR = WOLFEDEN_DIR / "assets"
HERO_JPG = ASSETS_DIR / "blog-10-hero.jpg"
DIAGRAM_SVG = ASSETS_DIR / "blog-10-diagram.svg"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing the wolfeden server so module-level
# state paths are redirected away from live ~/.wolfepack / ~/.claude state.
_isolation.install_test_sandbox()

import server as _server  # noqa: E402


# ---------------------------------------------------------------------------
# Shared extraction helpers (house patterns)
# ---------------------------------------------------------------------------


def _inline_scripts(html: str) -> list[str]:
    """Every non-empty inline ``<script>`` body, in document order."""
    return [b for b in re.findall(r"<script[^>]*>(.*?)</script>", html, re.S) if b.strip()]


def _attr_slice(html: str, attr_marker: str) -> str:
    """The full markup of the single element carrying ``attr_marker``.

    ``attr_marker`` is an exact attribute fragment such as ``id="hearthCard"``
    or ``class="mobile-bar-actions"`` and must occur exactly once. The slice
    runs from the opening ``<`` through the matching close tag (depth
    counting -- the sibling suites' ``_element_slice`` recipe, generalized
    from ``id=`` to any attribute).
    """
    assert html.count(attr_marker) == 1, "marker not unique: %r" % attr_marker
    attr_idx = html.index(attr_marker)
    open_start = html.rfind("<", 0, attr_idx)
    tag_match = re.match(r"<([a-zA-Z][a-zA-Z0-9-]*)", html[open_start:])
    assert tag_match, "no opening tag found for marker %r" % attr_marker
    tag = tag_match.group(1)
    pattern = re.compile(r"</?%s\b[^>]*>" % re.escape(tag), re.I)
    depth = 1
    pos = html.index(">", attr_idx) + 1
    while depth > 0:
        match = pattern.search(html, pos)
        assert match, "unbalanced <%s> for marker %r" % (tag, attr_marker)
        depth += -1 if match.group(0).startswith("</") else 1
        pos = match.end()
    return html[open_start:pos]


def _element_slice(html: str, element_id: str) -> str:
    """The full markup of the element carrying ``id="<element_id>"``."""
    return _attr_slice(html, 'id="%s"' % element_id)


def _class_slice(html: str, class_name: str) -> str:
    """The full markup of the single element with ``class="<class_name>"``."""
    return _attr_slice(html, 'class="%s"' % class_name)


# ---------------------------------------------------------------------------
# Group 1: HTTP routes + static asset fence
# ---------------------------------------------------------------------------


class TestAboutRoutesAndAssets(unittest.TestCase):
    """The /about routes and the /assets fence, exercised over real HTTP."""

    @classmethod
    def setUpClass(cls):
        cls._log_patch = mock.patch.object(
            _server.WolfeDenHandler, "log_message", return_value=None)
        cls._log_patch.start()
        cls.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        cls._thread.join(timeout=5)
        cls._log_patch.stop()

    def _get_raw(self, raw_target: str):
        """GET ``raw_target`` verbatim; returns ``(status, content_type, body)``.

        ``http.client`` sends the request target exactly as given, so the
        traversal forms below reach the server un-normalized.
        """
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request("GET", raw_target)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, resp.getheader("Content-Type") or "", body
        finally:
            conn.close()

    def test_about_route_serves_the_about_page(self):
        status, ctype, body = self._get_raw("/about")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"Leading the Pack", body)
        self.assertIn(b'id="assembly-line"', body)
        self.assertEqual(body, ABOUT_HTML.read_bytes())

    def test_about_html_alias_serves_the_same_page(self):
        status, ctype, body = self._get_raw("/about.html")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        _, _, about_body = self._get_raw("/about")
        self.assertEqual(body, about_body)

    def test_hero_jpeg_asset_served(self):
        status, ctype, body = self._get_raw("/assets/blog-10-hero.jpg")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("image/jpeg"), "unexpected Content-Type: %r" % ctype)
        self.assertEqual(body[:3], b"\xff\xd8\xff", "body must start with the JPEG magic bytes")
        self.assertEqual(body, HERO_JPG.read_bytes())

    def test_diagram_svg_asset_served(self):
        status, ctype, body = self._get_raw("/assets/blog-10-diagram.svg")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("image/svg+xml"), "unexpected Content-Type: %r" % ctype)
        self.assertIn(b"<svg", body)
        self.assertEqual(body, DIAGRAM_SVG.read_bytes())

    # Raw and URL-encoded traversal forms: the request target is sent as-is,
    # so each one must be fenced server-side (never a 200, never a leak of
    # the server source or the about page).
    TRAVERSAL_TARGETS = (
        "/assets/../server.py",
        "/assets/%2e%2e/server.py",
        "/assets/..%2Fserver.py",
        "/assets/..%5Cserver.py",
        "/assets/%2e%2e%2fserver.py",
    )

    def test_path_traversal_forms_are_fenced(self):
        for target in self.TRAVERSAL_TARGETS:
            with self.subTest(target=target):
                status, _ctype, body = self._get_raw(target)
                self.assertIn(
                    status, (400, 403, 404),
                    "traversal target must be rejected, got %s: %s" % (status, target))
                self.assertNotIn(b"class WolfeDenHandler", body)
                self.assertNotIn(b"ABOUT_HTML", body)


# ---------------------------------------------------------------------------
# Group 2: about.html DOM / theme / hygiene invariants
# ---------------------------------------------------------------------------


class TestAboutHtmlInvariants(unittest.TestCase):
    """Static gates over packages/wolfeden/about.html (no browser needed)."""

    @classmethod
    def setUpClass(cls):
        cls.raw = ABOUT_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        cls.scripts = "\n;\n".join(_inline_scripts(cls.html))

    # -- file hygiene ---------------------------------------------------------

    def test_about_html_is_utf8_without_bom_and_uses_lf(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"),
                         "about.html must not carry a BOM")
        self.assertNotIn(b"\r\n", self.raw, "about.html must use LF line endings only")
        self.raw.decode("utf-8")  # raises when the file is not valid UTF-8

    def test_this_test_file_has_no_bom_and_uses_lf(self):
        raw = pathlib.Path(__file__).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"),
                         "this test file must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "this test file must use LF line endings only")

    # -- hero + TL;DR + pillars ------------------------------------------------

    def test_hero_tldr_card_and_four_pillar_pills(self):
        self.assertIn('<img src="/assets/blog-10-hero.jpg"', self.html)
        self.assertIn('id="tldrCard"', self.html)
        for pillar in ("chain-of-command", "shared-map", "three-tier-keys", "live-logistics"):
            with self.subTest(pillar=pillar):
                self.assertIn('data-pillar="%s"' % pillar, self.html)
        for title in ("Chain of Command", "Shared Map", "3-Tier Keys", "Live Logistics"):
            with self.subTest(title=title):
                self.assertIn(title, self.html)

    # -- assembly line ---------------------------------------------------------

    def test_assembly_line_comes_before_the_blog_prose(self):
        self.assertLess(
            self.html.index('id="assembly-line"'),
            self.html.index('id="vision-prose"'),
            "the assembly line must sit above the Blog 10 prose")

    # (station button id, visible station name)
    STATIONS = (
        ("station-ceo", "Human CEO"),
        ("station-den-lead", "Den Lead"),
        ("station-alpha", "Project Alpha"),
        ("station-beta", "Beta Squad"),
        ("station-pups", "Pups / Reviewer"),
        ("station-shipped", "Shipped"),
    )

    def test_six_station_buttons_carry_their_labels(self):
        for station_id, label in self.STATIONS:
            with self.subTest(station=station_id):
                station = _element_slice(self.html, station_id)
                self.assertIn(">%s<" % label, station)

    def test_conveyor_card_present(self):
        self.assertIn('id="conveyorCard"', self.html)

    # (data-envelope id, visible packet label)
    FORWARD_PACKETS = (
        ("fwd-dispatch", "Dispatch"),
        ("fwd-bridge", "#bridge/inbox"),
        ("fwd-claim", "Claim Bead"),
        ("fwd-howl", "howl run"),
    )
    RETURN_PACKETS = (
        ("ret-blocked-pass", "BLOCKED/PASS"),
        ("ret-beta-done", "[Beta Completed]"),
        ("ret-den-fyi", "#den FYI"),
        ("ret-live-focus", "Live Focus / Tier-3 gate"),
    )

    def _assert_rail_packets(self, rail_id, packets):
        rail = _element_slice(self.html, rail_id)
        for envelope, label in packets:
            with self.subTest(envelope=envelope):
                self.assertIn('data-envelope="%s"' % envelope, rail)
                self.assertIn(">%s<" % label, rail)

    def test_forward_rail_holds_the_four_packets(self):
        self._assert_rail_packets("forwardRail", self.FORWARD_PACKETS)

    def test_return_rail_holds_the_four_packets(self):
        self._assert_rail_packets("returnRail", self.RETURN_PACKETS)

    CONTROLS = (
        "assemblyPlayPauseBtn", "assemblyStepBtn", "assemblyResetBtn",
        "scenarioHappyBtn", "scenarioEscalationBtn", "envelopeInspector",
        "envelopeJson", "envelopeCopyBtn",
    )

    def test_interactive_controls_present(self):
        for control in self.CONTROLS:
            with self.subTest(control=control):
                self.assertIn('id="%s"' % control, self.html)

    def test_both_scenarios_live_in_the_script(self):
        self.assertIn('data-scenario="happy"', self.html)
        self.assertIn('data-scenario="escalation"', self.html)
        # The escalation flow: the Pup raises STATUS: BLOCKED instead of
        # guessing, and the Beta resumes the same session with howl --resume.
        self.assertIn("STATUS: BLOCKED", self.scripts)
        self.assertIn("howl run --resume", self.scripts)

    # -- accessibility + theme parity -------------------------------------------

    def test_reduced_motion_supported_in_css_and_js(self):
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.html)
        self.assertIn('matchMedia("(prefers-reduced-motion: reduce)")', self.scripts)

    def test_light_theme_parity_and_toggle(self):
        for selector in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            with self.subTest(selector=selector):
                self.assertIn(selector, self.html)
        self.assertIn('id="aboutThemeToggle"', self.html)
        self.assertIn('getElementById("aboutThemeToggle")', self.scripts)

    # -- diagram + cross-links ---------------------------------------------------

    def test_blog10_diagram_and_cross_links(self):
        self.assertIn('<img src="/assets/blog-10-diagram.svg"', self.html)
        self.assertIn('href="/"', self.html)
        self.assertIn('href="/guide"', self.html)

    # -- zero external CDNs -------------------------------------------------------

    ZERO_CDN_PATTERNS = (
        ("script src=http", r'<script[^>]*\bsrc\s*=\s*["\']\s*https?:'),
        ("link href=http", r'<link[^>]*\bhref\s*=\s*["\']\s*https?:'),
        ("img src=http", r'<img[^>]*\bsrc\s*=\s*["\']\s*https?:'),
        ("css @import url(http", r'@import\s+url\(\s*["\']?\s*https?:'),
    )

    def test_zero_external_cdns(self):
        for label, pattern in self.ZERO_CDN_PATTERNS:
            with self.subTest(source=label):
                self.assertIsNone(
                    re.search(pattern, self.html),
                    "external CDN reference found in about.html: %s" % label)

    # -- global time-zone rule ----------------------------------------------------

    def test_global_timezone_rule(self):
        self.assertIsNone(
            re.search(r"\b(?:PT|PST|PDT)\b", self.html),
            "hardcoded time-zone literal found; the page must format in the "
            "viewer's own zone")
        self.assertIn("Intl.DateTimeFormat", self.scripts)
        self.assertIsNotNone(
            re.search(r'timeZoneName\s*:\s*["\']short["\']', self.scripts),
            'the page must format with timeZoneName: "short"')


# ---------------------------------------------------------------------------
# Group 3: navigation link wiring
# ---------------------------------------------------------------------------


class TestAboutNavigationLinks(unittest.TestCase):
    """The /guide + /about links in the index.html and guide.html nav strips."""

    @classmethod
    def setUpClass(cls):
        cls.index = INDEX_HTML.read_text(encoding="utf-8")
        cls.guide = GUIDE_HTML.read_text(encoding="utf-8")

    def test_index_hearth_card_links_guide_and_about(self):
        hearth = _element_slice(self.index, "hearthCard")
        self.assertIn('href="/guide"', hearth)
        self.assertIn('href="/about"', hearth)

    def test_index_mobile_sidebar_footer_links_guide_and_about(self):
        footer = _element_slice(self.index, "mobileSidebarFooter")
        self.assertIn('href="/guide"', footer)
        self.assertIn('href="/about"', footer)

    def test_guide_action_strips_link_about(self):
        for class_name in ("mobile-bar-actions", "rail-actions", "guide-footer"):
            with self.subTest(container=class_name):
                block = _class_slice(self.guide, class_name)
                self.assertIn('href="/about"', block)


# ---------------------------------------------------------------------------
# Group 4: node --check over every inline <script>
# ---------------------------------------------------------------------------


class TestExtractedScriptsNodeCheck(unittest.TestCase):
    """Every inline <script> block must pass ``node --check``."""

    def _node(self) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        return node

    def _check_scripts(self, path: pathlib.Path) -> int:
        html = path.read_text(encoding="utf-8")
        blocks = _inline_scripts(html)
        self.assertGreaterEqual(
            len(blocks), 1,
            "%s must contain at least one inline script" % path.name)
        node = self._node()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for i, block in enumerate(blocks):
                script = pathlib.Path(tmp) / ("inline-script-%02d.js" % i)
                script.write_text(block, encoding="utf-8", newline="\n")
                proc = subprocess.run(
                    [node, "--check", str(script)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    "node --check failed for %s block %d:\nstdout:\n%s\nstderr:\n%s"
                    % (path.name, i, proc.stdout, proc.stderr))
        return len(blocks)

    def test_about_html_scripts_pass_node_check(self):
        self.assertGreaterEqual(self._check_scripts(ABOUT_HTML), 1)

    def test_index_html_scripts_pass_node_check(self):
        self.assertGreaterEqual(self._check_scripts(INDEX_HTML), 1)


if __name__ == "__main__":
    unittest.main()