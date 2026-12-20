#!/usr/bin/env python3
"""Hermetic tests for inline chat images (Bead wp-ya5).

Covers:
1. ``_parse_local_image_path`` unit behaviour: file:// URIs (drive + POSIX,
   percent-decoded), NUL/%00 rejection, remote hosts, UNC/protocol-relative
   and double-encoded network paths, relative paths.
2. ``GET /api/local-image`` over a real ephemeral :0 WolfeDenServer: the six
   allowlisted extensions (+ case-insensitivity) with exact bytes, content
   types, nosniff and Cache-Control headers; the sandboxed SVG CSP; every
   allowlisted root (project root_cwd, extra_dirs, Antigravity brain, the
   sandboxed ~/.claude, CLAUDE_HOME, the repo ROOT); Windows/POSIX path
   formats; 400/403/404/413/DEMO_MODE outcomes; traversal, sibling-prefix,
   UNC and symlink escapes (mocked realpath so it runs without Windows
   symlink privileges, plus real os.symlink when permitted); and a guarantee
   that no allowed root ever references live home state.
3. Frontend statics in packages/wolfeden/index.html: lightbox DOM ids and
   registry, inline-image CSS, 92vw/88vh sizing, Escape-closes-lightbox,
   light-theme overrides, _onChatImgError wiring, img tag attributes, and
   file hygiene (no BOM, LF).
4. Live Node.js execution: ``node --check`` over every inline <script> block
   and a harness that runs the extracted esc/_decodeHtmlEntities/
   _CHAT_IMG_EXT_RE/_chatImgBasename/resolveChatImageSrc/formatInline over
   routing, XSS and file-link/nested-image cases.

All state is sandboxed by tests._isolation.install_test_sandbox() plus a
per-test TemporaryDirectory and a per-test projects store: the live
~/.claude, ~/.wolfepack and ~/.gemini are never read or written.
"""
from __future__ import annotations

import contextlib
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import get_sandbox_root, install_test_sandbox, is_under_live_home_state  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402


# Known-good image payloads: the endpoint serves raw bytes, so exact-equality
# assertions prove no transcoding or truncation.
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"wolfepack-hermetic-png-payload"
JPG_BYTES = b"\xff\xd8\xff\xe0" + b"wolfepack-hermetic-jpg-payload"
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP" + b"wolfepack-hermetic-webp-payload"
GIF_BYTES = b"GIF89a" + b"wolfepack-hermetic-gif-payload"
SVG_BYTES = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8">'
    b'<rect width="8" height="8" fill="#333333"/></svg>'
)


def _img_url(path_str) -> str:
    """Build a /api/local-image URL with the path percent-encoded for the wire."""
    return "/api/local-image?path=" + urllib.parse.quote(str(path_str), safe="")


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


# ---------------------------------------------------------------------------
# Node.js harness assertion blocks (appended to the extracted helpers)
# ---------------------------------------------------------------------------

_JS_ROUTING = r'''
const assert = require("assert");

// a. file:// URI with alt text -> wrapped img + caption, never a file-link
let html = formatInline("![Frontier Chart](file:///C:/Users/Dion/chart.png)");
assert.ok(html.indexOf('<span class="md-img-wrap">') !== -1, "missing wrap: " + html);
assert.ok(html.indexOf('<img class="md-chat-img" src="/api/local-image?path=file%3A%2F%2F%2FC%3A%2FUsers%2FDion%2Fchart.png"') !== -1, "missing src: " + html);
assert.ok(html.indexOf('alt="Frontier Chart"') !== -1, "missing alt: " + html);
assert.ok(html.indexOf('loading="lazy"') !== -1, "missing lazy: " + html);
assert.ok(html.indexOf('decoding="async"') !== -1, "missing async: " + html);
assert.ok(html.indexOf('<span class="md-img-caption">Frontier Chart</span>') !== -1, "missing caption: " + html);
assert.ok(html.indexOf("md-file-link") === -1, "image must not become a file link: " + html);

// b. raw Windows path with a query string: the underscore must survive (no <em>)
html = formatInline("![Win Raw](C:/code/wolfepack/fig_v1.webp?v=2)");
assert.ok(html.indexOf('src="/api/local-image?path=C%3A%2Fcode%2Fwolfepack%2Ffig_v1.webp"') !== -1, "win raw src: " + html);
assert.ok(html.indexOf("<em>") === -1, "underscore must not be italicised: " + html);
assert.ok(html.indexOf("md-file-link") === -1, "win raw must not become a file link: " + html);

// c. POSIX absolute path with a fragment
html = formatInline("![Posix](/Users/dion/pic.svg#top)");
assert.ok(html.indexOf('src="/api/local-image?path=%2FUsers%2Fdion%2Fpic.svg"') !== -1, "posix src: " + html);

// d. remote https image keeps its query, & re-escaped exactly once
html = formatInline("![Remote](https://example.com/chart.png?a=1&b=2)");
assert.ok(html.indexOf('src="https://example.com/chart.png?a=1&amp;b=2"') !== -1, "remote src: " + html);
assert.ok(html.indexOf('<span class="md-img-caption">Remote</span>') !== -1, "remote caption: " + html);
assert.ok(html.indexOf("md-img-wrap") !== -1, "remote still wrapped: " + html);

// e. empty alt -> no caption span, fallback label from the basename
html = formatInline("![](file:///C:/a/b.png)");
assert.ok(html.indexOf("<img") !== -1, "empty alt still renders img: " + html);
assert.ok(html.indexOf("md-img-caption") === -1, "empty alt must not render a caption: " + html);
assert.ok(html.indexOf('data-img-fallback="b.png"') !== -1, "fallback label: " + html);

// resolver guards: hostile and non-local targets never produce a src
assert.strictEqual(resolveChatImageSrc("javascript:alert(1)"), null);
assert.strictEqual(resolveChatImageSrc("JaVaScRiPt:alert(1)"), null);
assert.strictEqual(resolveChatImageSrc("data:text/html,<script>x</script>"), null);
assert.strictEqual(resolveChatImageSrc("vbscript:msgbox(1)"), null);
assert.strictEqual(resolveChatImageSrc("//evil.example/x.png"), null);
assert.strictEqual(resolveChatImageSrc("relative/path.png"), null);
assert.strictEqual(resolveChatImageSrc(""), null);
assert.strictEqual(resolveChatImageSrc("file:///C:/a/b.png").src, "/api/local-image?path=file%3A%2F%2F%2FC%3A%2Fa%2Fb.png");
assert.strictEqual(resolveChatImageSrc("file:///C:/a/b.png").fallbackLabel, "b.png");
assert.strictEqual(resolveChatImageSrc("/tmp/x.jpeg").src, "/api/local-image?path=%2Ftmp%2Fx.jpeg");
assert.strictEqual(resolveChatImageSrc("C:\\tmp\\x.gif").src, "/api/local-image?path=C%3A%5Ctmp%5Cx.gif");

console.log("INLINE_IMAGE_ROUTING_OK");
'''

_JS_XSS = r'''
const assert = require("assert");

// f. hostile alt text: escaped exactly once, never a live tag
let html = formatInline('![A & "B" <script>](file:///C:/a/b.png)');
assert.ok(html.indexOf('alt="A &amp; &quot;B&quot; &lt;script&gt;"') !== -1, "alt escaped once: " + html);
assert.ok(html.indexOf("&amp;amp;") === -1, "no double escaping: " + html);
assert.ok(html.indexOf("<script>") === -1, "no live script tag: " + html);
assert.ok(html.indexOf('<span class="md-img-caption">A &amp; &quot;B&quot; &lt;script&gt;</span>') !== -1, "caption escaped once: " + html);

// g. javascript: URI emits no img and no anchor at all
html = formatInline("![x](javascript:alert(1))");
assert.strictEqual(html.split("<img").length - 1, 0);
assert.ok(html.indexOf("<a ") === -1, "no anchor for javascript:: " + html);
assert.ok(html.indexOf("<script") === -1, "no script for javascript:: " + html);

// h. data: URI emits no img and no anchor at all
html = formatInline("![x](data:text/html,<script>alert(1)</script>)");
assert.strictEqual(html.split("<img").length - 1, 0);
assert.ok(html.indexOf("<a ") === -1, "no anchor for data:: " + html);
assert.ok(html.indexOf("<script>") === -1, "no live script tag for data:: " + html);

console.log("INLINE_IMAGE_XSS_OK");
'''

_JS_LINKS = r'''
const assert = require("assert");

// i. non-image file links render as clickable md-file-link pills (never images)
let html = formatInline("[server.py](file:///C:/code/server.py)");
assert.ok(html.indexOf('class="md-file-link"') !== -1, "file link class: " + html);
assert.ok(html.indexOf('data-local-file-path="file:///C:/code/server.py"') !== -1, "file link path attr: " + html);
assert.ok(html.indexOf('title="file:///C:/code/server.py"') !== -1, "file link title: " + html);
assert.ok(html.indexOf('<span class="md-file-link-label">server.py</span>') !== -1, "file link label: " + html);
assert.ok(html.indexOf("md-img-wrap") === -1, "file link is not an image: " + html);

// j. image syntax over a non-image file emits no <img>
html = formatInline("![code](file:///C:/code/server.py)");
assert.strictEqual(html.split("<img").length - 1, 0);
assert.ok(html.indexOf("md-img-wrap") === -1, "no image wrap: " + html);

// k. linked image resolves cleanly with no leftover token characters
html = formatInline("[![badge](file:///C:/a/b.png)](https://example.com)");
assert.ok(html.indexOf('<a href="https://example.com"') !== -1, "outer anchor: " + html);
assert.ok(html.indexOf("md-img-wrap") !== -1, "inner image wrap: " + html);
assert.ok(html.indexOf("md-chat-img") !== -1, "inner image tag: " + html);
assert.ok(html.indexOf("\u0000") === -1, "no leftover token: " + html);
assert.ok(html.indexOf("md-file-link") === -1, "nested image is not a file link: " + html);

console.log("INLINE_IMAGE_LINKS_OK");
'''


# ---------------------------------------------------------------------------
# 1. _parse_local_image_path unit tests
# ---------------------------------------------------------------------------


class TestParseLocalImagePathUnit(unittest.TestCase):
    def test_posix_file_uri_percent_decoded(self) -> None:
        with mock.patch("os.path.isabs", return_value=True):
            self.assertEqual(
                _server._parse_local_image_path("file:///Users/alice/my%20chart.png"),
                "/Users/alice/my chart.png",
            )

    def test_windows_drive_file_uri_strips_leading_slash(self) -> None:
        with mock.patch("os.path.isabs", return_value=True):
            self.assertEqual(
                _server._parse_local_image_path("file:///C:/code/my%20chart.png"),
                "C:/code/my chart.png",
            )

    def test_raw_drive_letter_paths_are_absolute(self) -> None:
        # The drive-letter regex makes C:/... and C:\... absolute on any platform.
        self.assertEqual(_server._parse_local_image_path("C:/code/x.png"), "C:/code/x.png")
        self.assertEqual(_server._parse_local_image_path("C:\\code\\x.png"), "C:\\code\\x.png")

    def test_nul_and_percent00_rejected(self) -> None:
        for bad in ("\x00pic.png", "C:/a\x00b.png", "C:/a%00b.png", "file:///C:/a%00b.png"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    _server._parse_local_image_path(bad)

    def test_empty_and_whitespace_rejected(self) -> None:
        for bad in ("", "   ", "\t\n "):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    _server._parse_local_image_path(bad)

    def test_remote_file_host_rejected(self) -> None:
        with self.assertRaises(PermissionError):
            _server._parse_local_image_path("file://evil-host/share/a.png")

    def test_unc_and_protocol_relative_rejected(self) -> None:
        for bad in ("\\\\evil\\share\\a.png", "//evil/share/a.png"):
            with self.subTest(bad=bad):
                with self.assertRaises(PermissionError):
                    _server._parse_local_image_path(bad)

    def test_relative_paths_rejected(self) -> None:
        for bad in ("../pic.png", "pic.png", "./pic.png", "sub/pic.png"):
            with self.subTest(bad=bad):
                with self.assertRaises(PermissionError):
                    _server._parse_local_image_path(bad)

    def test_double_encoded_unc_rejected(self) -> None:
        # One decode leaves //evil/... which the post-unquote re-check must catch.
        with self.assertRaises(PermissionError):
            _server._parse_local_image_path("%2F%2Fevil/share/a.png")

    def test_localhost_double_slash_network_path_rejected(self) -> None:
        with self.assertRaises(PermissionError):
            _server._parse_local_image_path("file://localhost//evil/share/a.png")


# ---------------------------------------------------------------------------
# 2. GET /api/local-image over a real ephemeral server
# ---------------------------------------------------------------------------


class _InlineImageHTTPMixin:
    """Per-test sandbox dirs, an isolated projects store and a :0 server."""

    def _setup_hermetic_server(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name).resolve()
        self.proj_root = self.root / "proj"
        self.proj_root.mkdir(parents=True)
        self.extra_dir = self.root / "extra"
        self.extra_dir.mkdir(parents=True)
        self.default_cwd = self.root / "default_cwd"
        self.default_cwd.mkdir(parents=True)

        self._stack = contextlib.ExitStack()
        # Keep every allowed root deterministic and inside this tempdir.
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "DEFAULT_CWD_OVERRIDE", str(self.default_cwd)))
        # A per-test projects store so registrations never leak between tests.
        self._stack.enter_context(mock.patch.object(
            _projects, "PROJECTS_PATH", str(self.root / "wolfeden-projects.json")))
        self._stack.enter_context(mock.patch.object(
            _projects, "PROJECTS_DIR", str(self.root / "projects-manifests")))
        self._stack.enter_context(mock.patch.dict(os.environ, {
            "WOLFEPACK_PROJECTS_DIR": str(self.root / "projects-manifests"),
        }))

        self.project, _ = _projects.create_project({
            "name": "InlineImagesHTTP",
            "root_cwd": str(self.proj_root),
            "extra_dirs": [{"path": str(self.extra_dir)}],
        })

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.base_url = "http://127.0.0.1:%d" % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _teardown_hermetic_server(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._thread.join(timeout=5)
        finally:
            self._stack.close()
            self._tmp.cleanup()

    def _get_raw(self, url_path: str):
        """Issue a GET; return (status, headers, body_bytes)."""
        req = urllib.request.Request(self.base_url + url_path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def _get_img(self, path_str):
        return self._get_raw(_img_url(path_str))


class TestLocalImageHTTP(_InlineImageHTTPMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_hermetic_server()

    def tearDown(self) -> None:
        self._teardown_hermetic_server()

    # -- extensions, content types, headers ----------------------------------

    _EXT_CASES = (
        ("pic.png", "image/png", PNG_BYTES),
        ("pic.jpg", "image/jpeg", JPG_BYTES),
        ("pic.jpeg", "image/jpeg", JPG_BYTES),
        ("pic.webp", "image/webp", WEBP_BYTES),
        ("pic.gif", "image/gif", GIF_BYTES),
        ("pic.svg", "image/svg+xml", SVG_BYTES),
        ("PIC.PNG", "image/png", PNG_BYTES),  # extension case-insensitivity
    )

    def test_allowed_extensions_serve_exact_bytes_and_headers(self) -> None:
        for name, ctype, payload in self._EXT_CASES:
            with self.subTest(name=name):
                target = self.proj_root / name
                target.write_bytes(payload)
                status, headers, body = self._get_img(str(target))
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("Content-Type"), ctype)
                self.assertEqual(body, payload)
                self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(headers.get("Cache-Control"), "private, max-age=60")

    def test_svg_response_carries_sandbox_csp(self) -> None:
        svg = self.proj_root / "box.svg"
        svg.write_bytes(SVG_BYTES)
        status, headers, body = self._get_img(str(svg))
        self.assertEqual(status, 200)
        csp = headers.get("Content-Security-Policy") or ""
        for frag in ("default-src 'none'", "img-src data:", "style-src 'unsafe-inline'", "sandbox"):
            self.assertIn(frag, csp)

    def test_non_svg_response_has_no_sandbox_csp(self) -> None:
        png = self.proj_root / "plain.png"
        png.write_bytes(PNG_BYTES)
        status, headers, body = self._get_img(str(png))
        self.assertEqual(status, 200)
        csp = headers.get("Content-Security-Policy") or ""
        self.assertNotIn("sandbox", csp)

    # -- allowlisted roots ----------------------------------------------------

    def test_project_root_cwd_is_allowed(self) -> None:
        pic = self.proj_root / "project-pic.png"
        pic.write_bytes(PNG_BYTES)
        status, headers, body = self._get_img(str(pic))
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_BYTES)
        self.assertEqual(headers.get("Content-Type"), "image/png")

    def test_project_extra_dirs_is_allowed(self) -> None:
        pic = self.extra_dir / "extra-pic.png"
        pic.write_bytes(PNG_BYTES)
        status, _, body = self._get_img(str(pic))
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_BYTES)

    def test_antigravity_brain_root_is_allowed(self) -> None:
        brain = pathlib.Path(_agy_store.ANTIGRAVITY_CLI_BRAIN_DIR)
        brain.mkdir(parents=True, exist_ok=True)
        pic = brain / "brain-pic.png"
        pic.write_bytes(PNG_BYTES)
        status, _, body = self._get_img(str(pic))
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_BYTES)

    def test_sandboxed_claude_dir_is_allowed(self) -> None:
        claude_dir = pathlib.Path(_server.WOLFEDEN_CONFIG_PATH).parent
        sandbox = get_sandbox_root()
        self.assertIsNotNone(sandbox)
        self.assertEqual(claude_dir, pathlib.Path(sandbox) / ".claude")
        self.assertFalse(is_under_live_home_state(claude_dir))
        claude_dir.mkdir(parents=True, exist_ok=True)
        pic = claude_dir / "claude-dir-pic.png"
        pic.write_bytes(PNG_BYTES)
        status, _, body = self._get_img(str(pic))
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_BYTES)

    def test_claude_home_env_override_is_allowed(self) -> None:
        home_dir = self.root / "claude_home"
        home_dir.mkdir(parents=True)
        pic = home_dir / "env-pic.png"
        pic.write_bytes(PNG_BYTES)
        # Without CLAUDE_HOME the directory is not an allowed root.
        with mock.patch.dict(os.environ, {"CLAUDE_HOME": ""}):
            status, _, _ = self._get_img(str(pic))
        self.assertEqual(status, 403)
        # With CLAUDE_HOME pointing at it, the same image serves.
        with mock.patch.dict(os.environ, {"CLAUDE_HOME": str(home_dir)}):
            status, _, body = self._get_img(str(pic))
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_BYTES)

    def test_repo_root_asset_is_served(self) -> None:
        # Read-only: real repo assets under ROOT, never writes into the repo.
        candidates = (
            _server.ASSETS_DIR / "wolf-icon-192.png",
            _server.DOCS_ASSETS_DIR / "guide-usage.png",
            _server.ASSETS_DIR / "wolfeden-cover.jpg",
        )
        asset = next((c for c in candidates if c.is_file()), None)
        if asset is None:
            self.skipTest("no repo asset fixtures present")
        status, headers, body = self._get_img(str(asset))
        self.assertEqual(status, 200)
        self.assertEqual(
            headers.get("Content-Type"),
            _server.LOCAL_IMAGE_CONTENT_TYPES[asset.suffix.lower()],
        )
        self.assertEqual(body, asset.read_bytes())

    # -- path formats ----------------------------------------------------------

    @unittest.skipIf(os.name != "nt", "Windows drive-letter file URIs")
    def test_file_uri_with_windows_drive(self) -> None:
        pic = self.proj_root / "drive-pic.png"
        pic.write_bytes(PNG_BYTES)
        uri = "file:///" + str(pic).replace("\\", "/")
        status, _, body = self._get_img(uri)
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_BYTES)

    def test_percent_encoded_uri_with_spaces_and_parens(self) -> None:
        pic = self.proj_root / "my chart (1).png"
        pic.write_bytes(PNG_BYTES)
        uri = "file:///" + str(pic).replace("\\", "/")
        status, _, body = self._get_img(uri)
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_BYTES)

    @unittest.skipIf(os.name != "nt", "raw Windows absolute paths")
    def test_raw_windows_paths_forward_and_backslashes(self) -> None:
        pic = self.proj_root / "raw-pic.png"
        pic.write_bytes(PNG_BYTES)
        for p in (str(pic), str(pic).replace("\\", "/")):
            with self.subTest(path=p):
                status, _, body = self._get_img(p)
                self.assertEqual(status, 200)
                self.assertEqual(body, PNG_BYTES)

    # -- bad requests (400) ------------------------------------------------------

    def test_bad_requests_return_400(self) -> None:
        cases = {
            "missing_param": "/api/local-image",
            "empty_value": "/api/local-image?path=",
            "whitespace_value": "/api/local-image?path=%20",
            "nul_byte": "/api/local-image?path=%00",
            "double_encoded_nul": "/api/local-image?path=" + urllib.parse.quote("a%00b.png", safe=""),
            "tab_newline_value": "/api/local-image?path=" + urllib.parse.quote("\t\n ", safe=""),
        }
        for label, url in cases.items():
            with self.subTest(case=label):
                status, _, body = self._get_raw(url)
                self.assertEqual(status, 400)
                self.assertIn(b"error", body)

    # -- blocked extensions (403) ------------------------------------------------

    def test_blocked_extensions_return_403(self) -> None:
        names = (
            "secret.env", "script.py", "page.html", "app.js",
            "data.json", "notes.txt", "chart.png.html",
        )
        for name in names:
            with self.subTest(name=name):
                target = self.proj_root / name
                target.write_bytes(b"blocked-payload")
                status, _, body = self._get_img(str(target))
                self.assertEqual(status, 403)
                self.assertIn(b"allowed", body)

    # -- traversal / sibling / relative / network escapes (403) ------------------

    def test_traversal_to_existing_outside_file_is_403(self) -> None:
        outside = self.root / "outside.png"
        outside.write_bytes(PNG_BYTES)
        probe = self.proj_root / ".." / "outside.png"
        status, _, _ = self._get_img(str(probe))
        self.assertEqual(status, 403)

    def test_traversal_to_missing_outside_file_is_403_not_404(self) -> None:
        # No existence oracle: outside-the-root paths are 403 whether or not
        # the target exists (the root check runs before any stat).
        probe = self.proj_root / ".." / "definitely-missing.png"
        status, _, _ = self._get_img(str(probe))
        self.assertEqual(status, 403)

    def test_sibling_prefix_escape_is_403(self) -> None:
        # "<root>/proj-evil" shares the exact string prefix of the allowed
        # root "<root>/proj" but is a different directory.
        evil_dir = self.root / (self.proj_root.name + "-evil")
        evil_dir.mkdir(parents=True)
        pic = evil_dir / "pic.png"
        pic.write_bytes(PNG_BYTES)
        status, _, _ = self._get_img(str(pic))
        self.assertEqual(status, 403)

    def test_relative_paths_are_403(self) -> None:
        for rel in ("../pic.png", "pic.png"):
            with self.subTest(rel=rel):
                status, _, _ = self._get_img(rel)
                self.assertEqual(status, 403)

    def test_remote_and_network_paths_are_403(self) -> None:
        cases = (
            "file://evil-host/share/a.png",
            "\\\\evil\\share\\a.png",
            "//evil/share/a.png",
            "%2F%2Fevil/share/a.png",  # double-encoded on the wire
            "file://localhost//evil/share/a.png",
        )
        for raw in cases:
            with self.subTest(path=raw):
                status, _, _ = self._get_img(raw)
                self.assertEqual(status, 403)

    # -- symlink escapes -----------------------------------------------------------

    def _mocked_realpath(self, mapping):
        """realpath stand-in that rewrites mapped paths and delegates the rest.

        Makes the symlink-escape tests deterministic on Windows, where
        os.symlink usually requires elevated privileges.
        """
        real_fn = os.path.realpath
        norm_map = {os.path.normcase(str(k)): str(v) for k, v in mapping.items()}

        def fake(path, *args, **kwargs):
            try:
                key = os.path.normcase(os.fspath(path))
            except TypeError:
                key = os.path.normcase(str(path))
            if key in norm_map:
                return norm_map[key]
            return real_fn(path, *args, **kwargs)

        return fake

    def test_symlink_to_outside_image_is_403_mocked(self) -> None:
        outside = self.root / "outside.png"
        outside.write_bytes(PNG_BYTES)
        link = self.proj_root / "link.png"
        fake = self._mocked_realpath({str(link): str(outside)})
        with mock.patch("os.path.realpath", fake):
            status, _, _ = self._get_img(str(link))
        self.assertEqual(status, 403)

    def test_symlink_image_to_env_file_is_403_mocked(self) -> None:
        secret = self.proj_root / "secret.env"
        secret.write_text("API_KEY=do-not-serve\n", encoding="utf-8")
        link = self.proj_root / "ok.png"
        fake = self._mocked_realpath({str(link): str(secret)})
        with mock.patch("os.path.realpath", fake):
            status, _, body = self._get_img(str(link))
        self.assertEqual(status, 403)
        self.assertIn(b"allowed", body)

    def test_symlink_escapes_with_real_os_symlink(self) -> None:
        outside = self.root / "real-outside.png"
        outside.write_bytes(PNG_BYTES)
        secret = self.proj_root / "real-secret.env"
        secret.write_text("API_KEY=do-not-serve\n", encoding="utf-8")
        link_out = self.proj_root / "real-out.png"
        link_env = self.proj_root / "real-ok.png"
        try:
            os.symlink(str(outside), str(link_out))
            os.symlink(str(secret), str(link_env))
        except OSError as exc:
            self.skipTest("os.symlink not permitted on this system: %s" % exc)
        try:
            status, _, _ = self._get_img(str(link_out))
            self.assertEqual(status, 403)
            status, _, _ = self._get_img(str(link_env))
            self.assertEqual(status, 403)
        finally:
            for link in (link_out, link_env):
                try:
                    link.unlink()
                except OSError:
                    pass

    # -- missing / directory / size cap / demo mode --------------------------------

    def test_missing_file_inside_root_is_404(self) -> None:
        status, _, _ = self._get_img(str(self.proj_root / "nope.png"))
        self.assertEqual(status, 404)

    def test_directory_named_like_image_is_403(self) -> None:
        folder = self.proj_root / "folder.png"
        folder.mkdir()
        status, _, _ = self._get_img(str(folder))
        self.assertEqual(status, 403)

    def test_size_cap_returns_413_when_exceeded(self) -> None:
        big = self.proj_root / "big.png"
        big.write_bytes(PNG_BYTES + b"\x00" * (128 - len(PNG_BYTES)))
        # Under the real 25 MB cap the same file serves fine.
        status, _, _ = self._get_img(str(big))
        self.assertEqual(status, 200)
        with mock.patch.object(_server, "MAX_LOCAL_IMAGE_BYTES", 64):
            status, _, body = self._get_img(str(big))
        self.assertEqual(status, 413)
        self.assertIn(b"exceeds", body)

    def test_demo_mode_returns_403(self) -> None:
        pic = self.proj_root / "demo.png"
        pic.write_bytes(PNG_BYTES)
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, _, body = self._get_img(str(pic))
        self.assertEqual(status, 403)
        self.assertIn(b"demo", body)

    # -- hermetic guarantee ---------------------------------------------------------

    def test_allowed_roots_never_reference_live_home(self) -> None:
        claude_home = self.root / "claude_home"
        claude_home.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"CLAUDE_HOME": str(claude_home)}):
            roots = _server._local_image_allowed_roots()
        self.assertTrue(roots)
        norm_roots = [os.path.normcase(str(r)) for r in roots]
        for r in roots:
            self.assertFalse(
                is_under_live_home_state(r),
                "live home state leaked into allowed roots: %s" % r,
            )
        # The registered project root and the sandboxed ~/.claude are present.
        self.assertIn(os.path.normcase(str(self.proj_root)), norm_roots)
        self.assertIn(
            os.path.normcase(str(pathlib.Path(_server.WOLFEDEN_CONFIG_PATH).parent)),
            norm_roots,
        )


# ---------------------------------------------------------------------------
# 3. Frontend static assertions (index.html)
# ---------------------------------------------------------------------------


class TestInlineImageFrontendStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")

    def test_file_hygiene(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"), "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")

    def test_lightbox_dom_elements_and_registry(self) -> None:
        self.assertIn(
            '<div class="modal-backdrop img-lightbox-backdrop" id="imgLightboxModal" role="dialog" aria-modal="true"',
            self.html,
        )
        for elem_id in ("imgLightboxModal", "imgLightboxImg", "imgLightboxCaption",
                        "imgLightboxOpenLink", "imgLightboxCloseBtn"):
            self.assertIn('id="%s"' % elem_id, self.html)
            self.assertIn(
                '%s: document.getElementById("%s")' % (elem_id, elem_id),
                self.html,
                "el registry is missing %s" % elem_id,
            )
        self.assertIn(
            '<a class="img-lightbox-open" id="imgLightboxOpenLink" href="#" target="_blank" rel="noopener noreferrer">',
            self.html,
        )

    def test_inline_image_css_selectors(self) -> None:
        for frag in (
            ".md-img-wrap {",
            ".md-chat-img {",
            ".md-img-caption {",
            ".md-img-fallback {",
            ".md-img-wrap.is-broken .md-chat-img { display: none; }",
            ".modal-backdrop.img-lightbox-backdrop {",
            ".img-lightbox-dialog {",
            ".img-lightbox-toolbar {",
            ".img-lightbox-stage {",
            ".img-lightbox-img {",
        ):
            self.assertIn(frag, self.html)

    def test_lightbox_sizing_css(self) -> None:
        self.assertIn("max-width: 92vw;", self.html)
        self.assertIn("max-height: 88vh;", self.html)

    def test_escape_closes_lightbox_first(self) -> None:
        pattern = (
            r'if \(ev\.key === "Escape"\) \{\s*'
            r'if \(el\.imgLightboxModal && el\.imgLightboxModal\.classList\.contains\("open"\)\) '
            r'\{ closeImgLightbox\(\); return; \}'
        )
        self.assertIsNotNone(
            re.search(pattern, self.html),
            "Escape must close the image lightbox before any other modal",
        )

    def test_light_theme_overrides(self) -> None:
        for frag in (
            ':root[data-theme="light"] .md-chat-img',
            ':root[data-theme="light"] .md-img-fallback',
            ':root[data-theme="light"] .img-lightbox-backdrop',
            ':root[data-theme="light"] .img-lightbox-caption',
            ':root[data-theme="light"] .img-lightbox-img',
        ):
            self.assertIn(frag, self.html)

    def test_on_chat_img_error_wiring(self) -> None:
        self.assertIn("window._onChatImgError = function (img) {", self.html)
        self.assertIn('onerror="window._onChatImgError&&window._onChatImgError(this)"', self.html)
        self.assertIn('wrap.classList.add("is-broken");', self.html)
        self.assertIn('label.className = "md-img-fallback";', self.html)
        self.assertIn("(image unavailable)", self.html)

    def test_img_tag_template_attributes(self) -> None:
        self.assertIn("""'<span class="md-img-wrap">'""", self.html)
        self.assertIn("""'<img class="md-chat-img" src="'""", self.html)
        self.assertIn("""' loading="lazy" decoding="async"'""", self.html)
        self.assertIn("""' data-img-fallback="'""", self.html)
        self.assertIn("""'<span class="md-img-caption">'""", self.html)


# ---------------------------------------------------------------------------
# 4. Node-executed JS units
# ---------------------------------------------------------------------------


class TestInlineImageJSUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        for marker in (
            "function esc(str) {",
            "function toText(",
            "function _decodeHtmlEntities(s) {",
            "window._onChatImgError = function",
        ):
            if marker not in cls.html:
                raise AssertionError("index.html no longer contains %r" % marker)
        esc_start = cls.html.index("function esc(str) {")
        esc_end = cls.html.index("function toText(", esc_start)
        blk_start = cls.html.index("function _decodeHtmlEntities(s) {")
        blk_end = cls.html.index("window._onChatImgError = function", blk_start)
        # esc() first, then the contiguous resolver + formatter block.
        cls.helper_src = cls.html[esc_start:esc_end] + "\n" + cls.html[blk_start:blk_end]

    def _run_js_block(self, js_block: str, ok_marker: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        harness = self.helper_src + "\n" + js_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_inline_image_units.js"
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS unit test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_node_check_on_all_inline_scripts(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        joined = _extract_inline_js(self.html)
        self.assertTrue(joined.strip(), "no inline <script> blocks found in index.html")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            js_path = pathlib.Path(tmpdir) / "index_inline.js"
            js_path.write_text(joined, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)

    def test_format_inline_routing_units(self) -> None:
        self._run_js_block(_JS_ROUTING, "INLINE_IMAGE_ROUTING_OK")

    def test_format_inline_xss_units(self) -> None:
        self._run_js_block(_JS_XSS, "INLINE_IMAGE_XSS_OK")

    def test_format_inline_file_link_units(self) -> None:
        self._run_js_block(_JS_LINKS, "INLINE_IMAGE_LINKS_OK")


if __name__ == "__main__":
    unittest.main()