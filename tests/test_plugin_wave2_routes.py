"""Hermetic end-to-end HTTP route wiring smoke tests for Plugin Wave 2 endpoints (wp-3qi.14)."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "wolfeden"))

import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import server as _server  # noqa: E402

# Minimal valid 1x1 PNG (valid PNG magic bytes + IHDR + IDAT + IEND)
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestPluginWave2RoutesWiring(unittest.TestCase):
    """Prove all Wave 2 GET routes are genuinely wired in WolfeDenHandler."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wp-wave2-routes-")
        cls.user_plugins = pathlib.Path(cls._tmp.name) / "plugins"
        cls.user_plugins.mkdir(parents=True, exist_ok=True)

        pdir = cls.user_plugins / "local.wave2-smoke"
        (pdir / "ui").mkdir(parents=True, exist_ok=True)
        (pdir / "assets").mkdir(parents=True, exist_ok=True)
        (pdir / "backend").mkdir(parents=True, exist_ok=True)
        (pdir / "backend" / "worker.py").write_text("# stub\n", encoding="utf-8")
        (pdir / "ui" / "widget.html").write_text(
            "<!doctype html><html><body>wave2-widget</body></html>\n", encoding="utf-8"
        )
        (pdir / "assets" / "scout.png").write_bytes(_TINY_PNG)

        manifest = {
            "schema": "wolfeden-plugin.v1",
            "id": "local.wave2-smoke",
            "name": "Wave 2 Smoke Plugin",
            "version": "1.0.0",
            "origin": "local",
            "trustTier": "local_trusted",
            "contracts": {
                "ui.cockpit_widgets": "^1.0.0",
                "ui.composer_actions": "^1.0.0",
                "ui.personas": "^1.0.0",
            },
            "runtime": {"kind": "subprocess_rpc", "entry": "backend/worker.py"},
            "contributes": {
                "cockpitWidgets": [
                    {
                        "id": "smoke-widget",
                        "title": "Smoke Cockpit Widget",
                        "entry": "ui/widget.html",
                        "size": "md",
                        "priority": 25,
                        "refreshSec": 45,
                    }
                ],
                "composerActions": [
                    {
                        "id": "smoke-cmd",
                        "label": "Smoke Ship Check",
                        "description": "Runs a quick check",
                        "slashCommand": "/smoke-check",
                        "placement": "both",
                        "kind": "prompt_template",
                        "promptTemplate": "Run smoke check on {{target}}",
                    }
                ],
                "personas": [
                    {
                        "id": "smoke-scout",
                        "name": "Smoke Scout",
                        "tagline": "Fast smoke-test verifier",
                        "traits": ["concise", "thorough"],
                        "accentColor": "#e8863e",
                        "avatarEmoji": "🦊",
                        "avatarAsset": "assets/scout.png",
                        "promptStyle": "Keep responses crisp and verified.",
                    }
                ],
            },
        }
        (pdir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        cls._old_env = os.environ.get("WOLFEPACK_USER_PLUGINS_DIR")
        os.environ["WOLFEPACK_USER_PLUGINS_DIR"] = str(cls.user_plugins)

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        if cls._old_env is None:
            os.environ.pop("WOLFEPACK_USER_PLUGINS_DIR", None)
        else:
            os.environ["WOLFEPACK_USER_PLUGINS_DIR"] = cls._old_env
        cls._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict[str, str], bytes]:
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.read()
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, hdrs, exc.read()

    def test_all_three_wave2_catalog_routes_live(self) -> None:
        cases = [
            ("/api/plugins/cockpit-widgets", "wolfeden-plugin-cockpit-widgets.v1", "widgets", "smoke-widget"),
            ("/api/plugins/composer-actions", "wolfeden-plugin-composer-actions.v1", "actions", "smoke-cmd"),
            ("/api/plugins/personas", "wolfeden-plugin-personas.v1", "personas", "smoke-scout"),
        ]
        for path, schema, key, expected_id in cases:
            with self.subTest(path=path):
                st, hdrs, raw = self._get(path)
                self.assertEqual(st, 200, (path, raw))
                self.assertIn("no-store", hdrs.get("cache-control", ""))
                data = json.loads(raw.decode("utf-8"))
                self.assertTrue(data.get("ok"), data)
                self.assertEqual(data.get("schema"), schema)
                items = data.get(key) or []
                self.assertTrue(
                    any(str(it.get("id", "")) == expected_id for it in items),
                    (path, items),
                )

    def test_cockpit_widget_entry_html_served_with_strict_csp3(self) -> None:
        st, hdrs, raw = self._get("/api/plugins/cockpit-widgets/local.wave2-smoke/smoke-widget/entry")
        self.assertEqual(st, 200, raw)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("form-action 'none'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertIn(b"wave2-widget", raw)

        st404, _, _ = self._get("/api/plugins/cockpit-widgets/local.wave2-smoke/missing/entry")
        self.assertEqual(st404, 404)

    def test_persona_avatar_binary_served_with_hardened_headers(self) -> None:
        st, hdrs, raw = self._get("/api/plugins/personas/local.wave2-smoke/smoke-scout/avatar")
        self.assertEqual(st, 200, raw)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn("default-src 'none'", hdrs.get("content-security-policy", ""))
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        self.assertEqual(raw, _TINY_PNG)

        st404, _, _ = self._get("/api/plugins/personas/local.wave2-smoke/missing/avatar")
        self.assertEqual(st404, 404)


if __name__ == "__main__":
    unittest.main()
