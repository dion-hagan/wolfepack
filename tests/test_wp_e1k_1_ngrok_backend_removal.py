#!/usr/bin/env python3
"""Hermetic unit tests for Bead wp-e1k.1: remove legacy ngrok backend & launcher."""
from __future__ import annotations

import json
import pathlib
import re
import sys
import threading
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
SERVER_PY = WOLFEDEN_DIR / "server.py"
ROUTES_STATIC_PY = WOLFEDEN_DIR / "routes_static.py"
LAUNCH_PS1 = WOLFEDEN_DIR / "launch-wolfeden.ps1"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import routes_static as _routes_static  # noqa: E402
import server as _server  # noqa: E402


class TestNgrokBackendRemoval(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cfg_path = _server.WOLFEDEN_CONFIG_PATH
        self._tmp_cfg = pathlib.Path(self._orig_cfg_path)
        self._orig_content = (
            self._tmp_cfg.read_text(encoding="utf-8") if self._tmp_cfg.exists() else None
        )

    def tearDown(self) -> None:
        if self._orig_content is None:
            if self._tmp_cfg.exists():
                self._tmp_cfg.unlink()
        else:
            self._tmp_cfg.write_text(self._orig_content, encoding="utf-8")

    def _start_server(self) -> tuple[_server.WolfeDenServer, str, threading.Thread]:
        httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, f"http://127.0.0.1:{port}", thread

    def _http_json(
        self,
        url: str,
        *,
        method: str = "GET",
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"raw": raw}
            return exc.code, body

    def test_legacy_wolfeden_json_loads_and_strips_ngrok_keys(self) -> None:
        self._tmp_cfg.parent.mkdir(parents=True, exist_ok=True)
        legacy = {
            "ngrok_enabled": True,
            "ngrok_domain": "foo.ngrok-free.app",
            "ngrok_authtoken": "secret",
            "ngrok_auth_token": "secret-alt",
            "ngrok_region": "us",
            "ngrok_oauth_provider": "google",
            "ngrok_oauth_email": "owner@example.com",
            "ngrok_allow_unauthenticated": False,
            "ngrok": {"enabled": True},
            "lan_hub_enabled": False,
            "auto_archive_pups": False,
        }
        self._tmp_cfg.write_text(json.dumps(legacy), encoding="utf-8")

        loaded = _server._read_wolfeden_config()
        self.assertEqual(loaded.get("lan_hub_enabled"), False)
        self.assertEqual(loaded.get("auto_archive_pups"), False)
        for key in list(loaded.keys()):
            self.assertFalse(key == "ngrok" or key.startswith("ngrok_"), f"leaked key: {key}")

        saved = _server._write_wolfeden_config(
            {"ngrok_enabled": True, "ngrok_domain": "bar.ngrok-free.app", "auto_archive_pups": True}
        )
        self.assertTrue(saved.get("auto_archive_pups"))
        for key in list(saved.keys()):
            self.assertFalse(key == "ngrok" or key.startswith("ngrok_"), f"saved leaked key: {key}")

        on_disk = json.loads(self._tmp_cfg.read_text(encoding="utf-8"))
        for key in list(on_disk.keys()):
            self.assertFalse(key == "ngrok" or key.startswith("ngrok_"), f"disk leaked key: {key}")

    def test_api_config_and_legacy_ngrok_routes(self) -> None:
        self._tmp_cfg.parent.mkdir(parents=True, exist_ok=True)
        self._tmp_cfg.write_text(
            json.dumps(
                {
                    "ngrok_enabled": True,
                    "ngrok_domain": "foo.ngrok-free.app",
                    "ngrok_authtoken": "secret",
                    "auto_archive_pups": True,
                }
            ),
            encoding="utf-8",
        )
        httpd, base_url, thread = self._start_server()
        try:
            human_headers = {
                _server.HUMAN_SESSION_HEADER: _server.get_human_session_token(),
            }
            code, cfg_body = self._http_json(f"{base_url}/api/config", headers=human_headers)
            self.assertEqual(code, 200)
            self.assertIn("lan_hub_enabled", cfg_body)
            self.assertIn("lan_hub_status", cfg_body)
            for key in cfg_body:
                self.assertFalse(key == "ngrok" or key.startswith("ngrok_"), f"GET leaked: {key}")

            # PATCH with only legacy ngrok_* keys must not 400/500.
            code, patch_only = self._http_json(
                f"{base_url}/api/config",
                method="PATCH",
                payload={
                    "ngrok_enabled": True,
                    "ngrok_domain": "bad domain with spaces!!!",
                    "ngrok_authtoken": "secret",
                    "ngrok_oauth_provider": "invalid-provider",
                    "ngrok": {"enabled": True},
                },
                headers=human_headers,
            )
            self.assertEqual(code, 200)
            for key in patch_only:
                self.assertFalse(key == "ngrok" or key.startswith("ngrok_"), f"PATCH leaked: {key}")

            # PATCH mixing legacy ngrok_* keys with a valid key updates only the valid key.
            code, patch_mixed = self._http_json(
                f"{base_url}/api/config",
                method="PATCH",
                payload={
                    "ngrok_enabled": True,
                    "ngrok_domain": "foo.ngrok-free.app",
                    "auto_archive_pups": False,
                },
                headers=human_headers,
            )
            self.assertEqual(code, 200)
            self.assertEqual(patch_mixed.get("auto_archive_pups"), False)
            on_disk = json.loads(self._tmp_cfg.read_text(encoding="utf-8"))
            self.assertEqual(on_disk.get("auto_archive_pups"), False)
            for key in on_disk:
                self.assertFalse(key == "ngrok" or key.startswith("ngrok_"), f"disk leaked: {key}")

            # All legacy /api/ngrok/* endpoints return 404.
            for method, path in (
                ("GET", "/api/ngrok"),
                ("GET", "/api/ngrok/status"),
                ("POST", "/api/ngrok/start"),
                ("POST", "/api/ngrok/stop"),
            ):
                code, _ = self._http_json(
                    f"{base_url}{path}",
                    method=method,
                    payload={} if method == "POST" else None,
                    headers=human_headers,
                )
                self.assertEqual(code, 404, f"{method} {path} returned {code}")
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_routes_static_has_no_ngrok_cross_site_bypass(self) -> None:
        nav_headers = {
            "Accept": "text/html",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Site": "cross-site",
        }
        self.assertFalse(_routes_static._is_browser_navigation_request(nav_headers))
        same_origin = dict(nav_headers, **{"Sec-Fetch-Site": "same-origin"})
        self.assertTrue(_routes_static._is_browser_navigation_request(same_origin))

    def test_no_active_ngrok_supervision_or_routes_remain(self) -> None:
        for removed_attr in (
            "_start_ngrok",
            "_stop_ngrok",
            "_get_ngrok_status",
            "_watch_ngrok_loop",
            "_spawn_ngrok_process",
            "_sync_proxy_ngrok",
            "WOLFEDEN_NGROK_PID_PATH",
            "WOLFEDEN_NGROK_LOG_PATH",
            "ALLOWED_NGROK_OAUTH_PROVIDERS",
        ):
            self.assertFalse(hasattr(_server, removed_attr), f"server still has {removed_attr}")

        server_src = SERVER_PY.read_text(encoding="utf-8")
        allowed_ngrok_pattern = re.compile(r"ngrok", re.IGNORECASE)
        unexpected_server_lines = [
            (i, line.strip())
            for i, line in enumerate(server_src.splitlines(), start=1)
            if allowed_ngrok_pattern.search(line)
            and "_strip_legacy_ngrok_keys" not in line
            and "legacy ngrok config keys" not in line
            and 'k == "ngrok" or k.startswith("ngrok_")' not in line
        ]
        self.assertEqual(unexpected_server_lines, [], f"unexpected server.py ngrok refs: {unexpected_server_lines}")

        routes_src = ROUTES_STATIC_PY.read_text(encoding="utf-8")
        self.assertNotIn("ngrok", routes_src.lower())

        launch_src = LAUNCH_PS1.read_text(encoding="utf-8")
        self.assertNotIn("ngrok", launch_src.lower())


if __name__ == "__main__":
    unittest.main()
