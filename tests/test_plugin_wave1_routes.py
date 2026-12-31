"""Hermetic end-to-end HTTP route wiring smoke tests for Plugin Wave 1 endpoints (wp-3qi.10-.13)."""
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


class TestPluginWave1RoutesWiring(unittest.TestCase):
    """Prove all 4 Wave 1 GET routes are genuinely wired in WolfeDenHandler."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wp-wave1-routes-")
        cls.user_plugins = pathlib.Path(cls._tmp.name) / "plugins"
        cls.user_plugins.mkdir(parents=True, exist_ok=True)

        # Seed one user plugin contributing a chatCard + schedule + notifier + savedView.
        pdir = cls.user_plugins / "local.wave1-smoke"
        (pdir / "ui").mkdir(parents=True, exist_ok=True)
        (pdir / "backend").mkdir(parents=True, exist_ok=True)
        (pdir / "backend" / "worker.py").write_text("# stub\n", encoding="utf-8")
        (pdir / "ui" / "card.html").write_text(
            "<!doctype html><html><body>wave1-card</body></html>\n", encoding="utf-8"
        )
        manifest = {
            "schema": "wolfeden-plugin.v1",
            "id": "local.wave1-smoke",
            "name": "Wave 1 Smoke Plugin",
            "version": "1.0.0",
            "origin": "local",
            "trustTier": "local_trusted",
            "contracts": {
                "ui.chat_cards": "^1.0.0",
                "schedules.declarative": "^1.0.0",
                "notifier.v1": "^1.0.0",
                "ui.saved_views": "^1.0.0",
            },
            "runtime": {"kind": "subprocess_rpc", "entry": "backend/worker.py"},
            "contributes": {
                "chatCards": [
                    {
                        "id": "smoke-card",
                        "fence": "wave1-smoke",
                        "entry": "ui/card.html",
                        "title": "Smoke Card",
                    }
                ],
                "schedules": [
                    {
                        "id": "smoke-tick",
                        "cron": "*/15 * * * *",
                        "action": "rpc:tick",
                    }
                ],
                "notifiers": [
                    {
                        "id": "smoke-bell",
                        "name": "Smoke Bell",
                        "signals": ["incident", "celebrate"],
                        "action": "rpc:ring",
                    }
                ],
                "savedViews": [
                    {
                        "id": "smoke-view",
                        "label": "Smoke View",
                        "layout": "lanes",
                        "filters": {"status": ["open"], "priority": [0, 1]},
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

    def test_all_four_wave1_catalog_routes_live(self) -> None:
        cases = [
            ("/api/plugins/chat-cards", "wolfeden-plugin-chat-cards.v1", "cards", "smoke-card"),
            ("/api/plugins/schedules", "wolfeden-plugin-schedules.v1", "schedules", "smoke-tick"),
            ("/api/plugins/notifiers", "wolfeden-plugin-notifiers.v1", "notifiers", "smoke-bell"),
            ("/api/plugins/saved-views", "wolfeden-plugin-saved-views.v1", "views", "smoke-view"),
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
                    any(
                        expected_id
                        in (
                            str(it.get("id", "")),
                            str(it.get("shortId", "")),
                            str(it.get("scheduleId", "")),
                        )
                        for it in items
                    ),
                    (path, items),
                )

    def test_chat_card_entry_html_served_with_strict_csp(self) -> None:
        st, hdrs, raw = self._get("/api/plugins/chat-cards/local.wave1-smoke/smoke-card/entry")
        self.assertEqual(st, 200, raw)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn("no-store", hdrs.get("cache-control", ""))
        self.assertIn("default-src 'none'", hdrs.get("content-security-policy", ""))
        self.assertIn(b"wave1-card", raw)

        st404, _, _ = self._get("/api/plugins/chat-cards/local.wave1-smoke/does-not-exist/entry")
        self.assertEqual(st404, 404)


if __name__ == "__main__":
    unittest.main()
