"""Hermetic end-to-end HTTP route wiring smoke tests for Plugin Wave 3 endpoints (wp-3qi.15)."""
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


class TestPluginWave3RoutesWiring(unittest.TestCase):
    """Prove all Wave 3 GET routes are genuinely wired in WolfeDenHandler."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wp-wave3-routes-")
        cls.user_plugins = pathlib.Path(cls._tmp.name) / "plugins"
        cls.user_plugins.mkdir(parents=True, exist_ok=True)

        pdir = cls.user_plugins / "local.wave3-smoke"
        (pdir / "docs").mkdir(parents=True, exist_ok=True)
        (pdir / "ui").mkdir(parents=True, exist_ok=True)
        (pdir / "backend").mkdir(parents=True, exist_ok=True)
        (pdir / "backend" / "worker.py").write_text("# stub\n", encoding="utf-8")
        (pdir / "docs" / "extra-guide.md").write_text("# Wave 3 Guide\n\nAll good.\n", encoding="utf-8")
        (pdir / "ui" / "mobile-card.html").write_text(
            "<!doctype html><html><body>wave3-mobile-card</body></html>\n", encoding="utf-8"
        )

        manifest = {
            "schema": "wolfeden-plugin.v1",
            "id": "local.wave3-smoke",
            "name": "Wave 3 Smoke Plugin",
            "version": "1.0.0",
            "origin": "local",
            "trustTier": "local_trusted",
            "contracts": {
                "compute.provider": "^1.0.0",
                "ui.guide_extensions": "^1.0.0",
                "ui.companion_cards": "^1.0.0",
            },
            "runtime": {"kind": "subprocess_rpc", "entry": "backend/worker.py"},
            "contributes": {
                "computeProviders": [
                    {
                        "id": "smoke-gpu",
                        "label": "Smoke Local GPU",
                        "transport": "http",
                        "baseUrlPolicy": "localhost_only",
                        "capabilities": ["build", "review"],
                        "maxConcurrency": 2,
                        "healthCheckRpc": "rpc:health",
                    }
                ],
                "guideSections": [
                    {
                        "id": "smoke-guide",
                        "title": "Wave 3 Smoke Guide",
                        "section": "guide",
                        "order": 10,
                        "summary": "Live route verification guide",
                        "entry": "docs/extra-guide.md",
                    }
                ],
                "onboardingSteps": [
                    {
                        "id": "smoke-step",
                        "title": "Connect Local GPU",
                        "description": "Verify your local GPU adapter is healthy.",
                        "order": 20,
                        "actionLabel": "Open Settings",
                        "actionHref": "/#settings",
                    }
                ],
                "trayItems": [
                    {
                        "id": "smoke-tray",
                        "label": "Open Smoke View",
                        "actionKind": "open_path",
                        "order": 5,
                        "openPath": "/guide",
                    }
                ],
                "mobileCards": [
                    {
                        "id": "smoke-mobile",
                        "title": "Smoke Mobile Card",
                        "entry": "ui/mobile-card.html",
                        "priority": 15,
                        "refreshSec": 30,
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

    def test_all_three_wave3_catalog_routes_live(self) -> None:
        cases = [
            ("/api/plugins/compute-providers", "wolfeden-plugin-compute-providers.v1", "providers", "smoke-gpu"),
            ("/api/plugins/guide-extensions", "wolfeden-plugin-guide-extensions.v1", "guideSections", "smoke-guide"),
            ("/api/plugins/guide-extensions", "wolfeden-plugin-guide-extensions.v1", "onboardingSteps", "smoke-step"),
            ("/api/plugins/companion-cards", "wolfeden-plugin-companion-cards.v1", "trayItems", "smoke-tray"),
            ("/api/plugins/companion-cards", "wolfeden-plugin-companion-cards.v1", "mobileCards", "smoke-mobile"),
        ]
        for path, schema, key, expected_id in cases:
            with self.subTest(path=path, key=key):
                st, hdrs, raw = self._get(path)
                self.assertEqual(st, 200, (path, raw))
                self.assertIn("no-store", hdrs.get("cache-control", ""))
                data = json.loads(raw.decode("utf-8"))
                self.assertTrue(data.get("ok"), data)
                self.assertEqual(data.get("schema"), schema)
                items = data.get(key) or []
                self.assertTrue(
                    any(str(it.get("id", "")) == expected_id for it in items),
                    (path, key, items),
                )

    def test_mobile_card_entry_html_served_with_strict_csp3(self) -> None:
        st, hdrs, raw = self._get("/api/plugins/companion-cards/local.wave3-smoke/smoke-mobile/entry")
        self.assertEqual(st, 200, raw)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("form-action 'none'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertIn(b"wave3-mobile-card", raw)

        st404, _, _ = self._get("/api/plugins/companion-cards/local.wave3-smoke/missing/entry")
        self.assertEqual(st404, 404)


if __name__ == "__main__":
    unittest.main()
