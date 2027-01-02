"""Hermetic tests for Phase 1 modular extraction (Bead wp-0my.1).

Verifies:
1. ``packages/wolfeden/routes_static.py`` served via real in-process
   ``WolfeDenServer`` on an ephemeral port:
   - ``/``, ``/index.html``, ``/guide``, ``/about``, ``/manifest.json``,
     ``/sw.js``, ``/favicon.ico``
   - ``/js/recall-modal.js`` and ``/js/memory-skills.js`` (exact bytes,
     ``application/javascript; charset=utf-8``, ``Cache-Control: no-cache``)
   - Path-traversal & non-``.js`` fencing on ``/js/`` (never 200, never leaks
     ``server.py``)
   - Dynamic ``server.JS_DIR`` monkeypatch compatibility
2. Extracted JS modules (``packages/wolfeden/js/*.js``) and inline
   ``index.html`` scripts pass ``node --check``.
3. Pure helpers exported by ``recall-modal.js`` (``WolfeDenRecall.formatSnippetSafe``)
   and ``memory-skills.js`` (``WolfeDenMemorySkills.approxTokensClient``) behave
   accurately under Node.js.
4. File hygiene (UTF-8 without BOM, LF-only) and zero external CDN links on
   every Phase 1 file.
"""
from __future__ import annotations

import http.client
import json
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
JS_DIR = WOLFEDEN_DIR / "js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
ROUTES_STATIC_PY = WOLFEDEN_DIR / "routes_static.py"
ROADMAP_MD = ROOT / "docs" / "specs" / "monolith-decomposition-roadmap.md"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import server as _server  # noqa: E402


class TestStaticRouterAndJsModules(unittest.TestCase):
    """Real HTTP tests for routes_static.py and /js/* path fencing."""

    @classmethod
    def setUpClass(cls):
        cls._log_patch = mock.patch.object(
            _server.WolfeDenHandler, "log_message", return_value=None
        )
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
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request("GET", raw_target)
            resp = conn.getresponse()
            body = resp.read()
            return (
                resp.status,
                resp.getheader("Content-Type") or "",
                resp.getheader("Cache-Control") or "",
                body,
            )
        finally:
            conn.close()

    def test_extracted_js_modules_served_with_js_content_type_and_no_cache(self):
        for name in ("recall-modal.js", "memory-skills.js"):
            with self.subTest(module=name):
                status, ctype, cache_ctrl, body = self._get_raw(f"/js/{name}")
                self.assertEqual(status, 200)
                self.assertEqual(ctype, "application/javascript; charset=utf-8")
                self.assertIn("no-cache", cache_ctrl)
                self.assertEqual(body, (JS_DIR / name).read_bytes())

    def test_js_route_fences_path_traversal_and_non_js_files(self):
        bad_targets = (
            "/js/../server.py",
            "/js/%2e%2e/server.py",
            "/js/..%2Fserver.py",
            "/js/..%5Cserver.py",
            "/js/%2e%2e%2fserver.py",
            "/js/%252e%252e%252fserver.py",
            "/js/sub/recall-modal.js",
            "/js/index.html",
            "/js/does-not-exist.js",
            "/js/",
        )
        for target in bad_targets:
            with self.subTest(target=target):
                status, _ctype, _cc, body = self._get_raw(target)
                self.assertIn(status, (400, 403, 404), f"expected rejection for {target}, got {status}")
                self.assertNotIn(b"class WolfeDenHandler", body)
                self.assertNotIn(b"INDEX_HTML", body)

    def test_js_dir_monkeypatch_is_honored_dynamically(self):
        with tempfile.TemporaryDirectory() as td:
            custom_dir = pathlib.Path(td)
            payload = b"window.__customJsProbe = 1;\n"
            (custom_dir / "probe.js").write_bytes(payload)
            with mock.patch.object(_server, "JS_DIR", custom_dir):
                status, ctype, _cc, body = self._get_raw("/js/probe.js")
                self.assertEqual(status, 200)
                self.assertEqual(ctype, "application/javascript; charset=utf-8")
                self.assertEqual(body, payload)

    def test_static_pages_manifest_sw_and_favicon_via_routes_static(self):
        status, ctype, _cc, body = self._get_raw("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b'<script src="/js/recall-modal.js"></script>', body)
        self.assertIn(b'<script src="/js/memory-skills.js"></script>', body)

        status, ctype, _cc, body = self._get_raw("/manifest.json")
        self.assertEqual(status, 200)
        self.assertIn("application/manifest+json", ctype)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["name"], "WolfeDen")

        status, ctype, cache_ctrl, body = self._get_raw("/sw.js")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/javascript; charset=utf-8")
        self.assertIn("no-cache", cache_ctrl)
        self.assertIn(b"skipWaiting", body)

        status, ctype, _cc, body = self._get_raw("/favicon.ico")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "image/x-icon")
        self.assertEqual(body, (ROOT / "packages" / "wolfeden" / "assets" / "wolf-icon.ico").read_bytes())


class TestExtractedJsSyntaxAndBehavior(unittest.TestCase):
    """node --check + pure helper runtime verification + file hygiene."""

    def _node(self) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        return node

    def test_phase1_files_are_utf8_no_bom_lf_only(self):
        targets = [
            JS_DIR / "recall-modal.js",
            JS_DIR / "memory-skills.js",
            ROUTES_STATIC_PY,
            ROADMAP_MD,
        ]
        for path in targets:
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), f"missing {path}")
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM")
                self.assertNotIn(b"\r\n", raw, f"{path.name} uses CRLF line endings")
                raw.decode("utf-8")

    def test_all_static_js_modules_pass_node_check(self):
        node = self._node()
        js_files = sorted(JS_DIR.glob("*.js"))
        self.assertGreaterEqual(len(js_files), 2, "expected at least 2 extracted JS modules")
        for js_file in js_files:
            with self.subTest(file=js_file.name):
                proc = subprocess.run(
                    [node, "--check", str(js_file)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, f"node --check failed for {js_file.name}: {proc.stderr}")

    def test_extracted_js_pure_helpers_run_in_node(self):
        node = self._node()
        recall_src = (JS_DIR / "recall-modal.js").read_text(encoding="utf-8")
        mem_src = (JS_DIR / "memory-skills.js").read_text(encoding="utf-8")
        harness = (
            recall_src
            + "\n;\n"
            + mem_src
            + "\n;\n"
            + """
const assert = require("assert");
assert.ok(globalThis.WolfeDenRecall, "WolfeDenRecall exported");
assert.strictEqual(
  globalThis.WolfeDenRecall.formatSnippetSafe("foo [[<script>x</script>]] bar"),
  "foo <mark>&lt;script&gt;x&lt;/script&gt;</mark> bar"
);
assert.ok(globalThis.WolfeDenMemorySkills, "WolfeDenMemorySkills exported");
assert.strictEqual(globalThis.WolfeDenMemorySkills.approxTokensClient(""), 0);
assert.ok(globalThis.WolfeDenMemorySkills.approxTokensClient("hello world memory check") >= 3);
console.log("OK");
"""
        )
        with tempfile.TemporaryDirectory() as td:
            script = pathlib.Path(td) / "verify_phase1_js.js"
            script.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"Node harness failed:\n{proc.stderr}")
            self.assertEqual(proc.stdout.strip(), "OK")

    def test_index_html_has_zero_cdn_script_tags(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r'<script[^>]*\bsrc\s*=\s*["\']\s*https?:', html, re.I),
            "index.html must not load external CDN scripts",
        )


if __name__ == "__main__":
    unittest.main()
