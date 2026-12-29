#!/usr/bin/env python3
"""Tests for wp-l4a.11: Local ComfyUI provider, SSRF/VRAM guards, and 750-char prompts.

Uses `tests._isolation` so live `~/.wolfepack` and `~/.claude` are never touched.
"""
from __future__ import annotations

import http.server
import io
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import zlib
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import avatar_pipeline as _ap  # noqa: E402
import avatar_routes as _ar  # noqa: E402


def _make_tiny_png(width: int = 8, height: int = 8) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + (b"\x33\x66\x99" * width) for _ in range(height))
    idat = zlib.compress(raw_rows)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _sample_krea_workflow() -> dict:
    return {
        "3": {
            "class_type": "KSampler",
            "inputs": {"seed": 42, "steps": 20, "cfg": 7.0},
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "_meta": {"title": "Positive Prompt"},
            "inputs": {"text": "default positive prompt", "clip": ["4", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "_meta": {"title": "Negative Prompt"},
            "inputs": {"text": "bad anatomy, low quality, blurry", "clip": ["4", 1]},
        },
    }


class _FakeSrv:
    DEMO_MODE = False


class _FakeHandler:
    def __init__(self, body: bytes = b"", headers: dict[str, str] | None = None, caller: dict | None = None):
        self._body = body
        self.headers = dict(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self._caller = caller if caller is not None else {"kind": "human"}
        self.status: int | None = None
        self.json_body: dict | None = None
        self.drained = False

    def _drain_unread_body(self, max_bytes: int = 700_000):
        self.drained = True

    def _read_json_body(self, max_bytes: int = 700_000):
        if len(self._body) > max_bytes:
            raise ValueError("body too large")
        if not self._body:
            return {}
        return json.loads(self._body.decode("utf-8"))

    def _require_human_caller(self, agent_code="human_approval_required", agent_msg="forbidden", drain_body=False):
        if self._caller.get("kind") != "human":
            self._json(403, {"ok": False, "code": agent_code, "error": agent_msg})
            return None
        return self._caller

    def _require_authenticated_caller(self):
        return self._caller

    def _json(self, status: int, body: dict):
        self.status = status
        self.json_body = body


class _MockComfyServer:
    """Thread-backed local HTTP mock implementing /prompt, /history, /view, /free."""

    def __init__(self, *, mode: str = "ok"):
        self.mode = mode
        self.submitted_prompts: list[dict] = []
        self.free_calls: list[dict] = []
        self.png_bytes = _make_tiny_png(16, 16)
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url = ""

    def __enter__(self) -> "_MockComfyServer":
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def _send_json(self, status: int, obj: dict):
                data = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                if self.path == "/prompt":
                    parent.submitted_prompts.append(payload)
                    if parent.mode == "prompt_fail":
                        self._send_json(500, {"error": "boom"})
                        return
                    self._send_json(200, {"prompt_id": "abc-123"})
                    return
                if self.path == "/free":
                    parent.free_calls.append(payload)
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"error": "not found"})

            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path.startswith("/history/"):
                    if parent.mode == "timeout":
                        self._send_json(200, {})
                        return
                    if parent.mode == "exec_error":
                        self._send_json(200, {
                            "abc-123": {
                                "status": {"status_str": "error"},
                                "outputs": {},
                            }
                        })
                        return
                    self._send_json(200, {
                        "abc-123": {
                            "status": {"status_str": "success"},
                            "outputs": {
                                "9": {
                                    "images": [
                                        {"filename": "out_0001.png", "subfolder": "", "type": "output"}
                                    ]
                                }
                            },
                        }
                    })
                    return
                if parsed.path == "/view":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(parent.png_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.png_bytes)
                    return
                self._send_json(404, {"error": "not found"})

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()


class TestWpL4a11ComfyuiAnd750Prompts(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-l4a-11-")
        self.tmp_dir = pathlib.Path(self._tmp.name)
        self.avatars_dir = self.tmp_dir / "avatars"
        self.config_path = self.tmp_dir / "avatar-config.json"
        self.runs_dir = self.tmp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(os.environ, {
            "WOLFEPACK_AVATARS_DIR": str(self.avatars_dir),
            "WOLFEPACK_AVATAR_CONFIG_PATH": str(self.config_path),
            "WOLFEPACK_PACKRUN_RUNS_DIR": str(self.runs_dir),
        }, clear=False)
        self._env_patch.start()
        _ap.reset_rate_limit_state()

    def tearDown(self):
        self._env_patch.stop()
        _ap.reset_rate_limit_state()
        self._tmp.cleanup()

    def test_01_provider_allowlist(self):
        self.assertEqual(
            set(_ap.ALLOWED_IMAGE_PROVIDERS),
            {"antigravity_nano_banana", "local_comfyui"},
        )
        self.assertEqual(_ap.assert_provider_allowed("antigravity_nano_banana"), "antigravity_nano_banana")
        self.assertEqual(_ap.assert_provider_allowed("local_comfyui"), "local_comfyui")
        for forbidden in ("openrouter", "openai", "claude", "anthropic", "dall-e", "flux_api", "", None):
            with self.assertRaises(_ap.AvatarProviderForbiddenError):
                _ap.assert_provider_allowed(forbidden)

        # Route rejects forbidden provider via PATCH.
        bad = json.dumps({"image_provider": "openrouter"}).encode("utf-8")
        h = _FakeHandler(body=bad)
        self.assertTrue(_ar.handle_patch_avatar(h, "/api/alphas/avatar-config", ["api", "alphas", "avatar-config"], {}, srv=_FakeSrv))
        self.assertEqual(h.status, 400)
        self.assertEqual(h.json_body.get("code"), "openrouter_image_gen_forbidden")

    def test_02_ssrf_url_validation(self):
        allowed = [
            "http://127.0.0.1:8188",
            "http://localhost:8188/",
            "http://[::1]:8188",
            "http://[::ffff:127.0.0.1]:8188",
            "http://10.0.0.5:8188",
            "http://172.16.12.34:8188",
            "https://192.168.1.100:8188",
            "http://100.64.0.10:8188",
            "http://100.127.255.254:8188",
        ]
        for url in allowed:
            self.assertTrue(_ap.validate_comfyui_url(url).startswith(("http://", "https://")), url)

        blocked = [
            "http://8.8.8.8:8188",
            "http://169.254.169.254/latest/meta-data",
            "http://169.254.170.2",
            "http://metadata.google.internal",
            "http://[fe80::1]:8188",
            "http://[fc00::1]:8188",
            "http://[fd12:3456::1]:8188",
            "http://0.0.0.0:8188",
            "http://[::]:8188",
            "http://0x7f000001:8188",
            "http://2130706433:8188",
            "http://0177.0.0.1:8188",
            "http://127.1:8188",
            "http://user:pass@127.0.0.1:8188",
            "file:///etc/passwd",
            "gopher://127.0.0.1:8188",
            "http://evil.example.com:8188",
            "http://127.0.0.1:8188?redirect=http://evil.com",
            "http://::ffff:169.254.169.254:8188",
            "http://[::ffff:169.254.169.254]:8188",
            "http://[::ffff:8.8.8.8]:8188",
        ]
        for url in blocked:
            with self.assertRaises(_ap.AvatarPipelineError, msg=f"Should reject {url}"):
                _ap.validate_comfyui_url(url)

    def test_03_workflow_prompt_injection(self):
        # A) {{PROMPT}} placeholder
        wf_ph = {
            "1": {"class_type": "CustomNode", "inputs": {"prompt": "prefix {{PROMPT}} suffix"}},
            "2": {"class_type": "KSampler", "inputs": {"seed": 7}},
        }
        patched, info = _ap.inject_comfyui_prompt(wf_ph, "editorial wolf", seed=999)
        self.assertEqual(info["mode"], "placeholder")
        self.assertEqual(patched["1"]["inputs"]["prompt"], "prefix editorial wolf suffix")
        self.assertEqual(patched["2"]["inputs"]["seed"], 999)

        # B) Explicit node_id.field
        wf_exp = _sample_krea_workflow()
        patched, info = _ap.inject_comfyui_prompt(wf_exp, "warm portrait", prompt_node="6.text", seed=123)
        self.assertEqual(info["mode"], "explicit")
        self.assertEqual(patched["6"]["inputs"]["text"], "warm portrait")
        self.assertIn("bad anatomy", patched["7"]["inputs"]["text"])

        # C) Auto-detect skipping negative prompt node (even if negative appears first)
        wf_auto = {
            "7": wf_exp["7"],
            "6": {"class_type": "CLIPTextEncodeFlux", "_meta": {"title": "Positive"}, "inputs": {"clip_l": "old"}},
            "3": wf_exp["3"],
        }
        patched, info = _ap.inject_comfyui_prompt(wf_auto, "studio headshot", seed=456)
        self.assertEqual(info["mode"], "auto")
        self.assertEqual(info["node_id"], "6")
        self.assertEqual(info["field"], "clip_l")
        self.assertEqual(patched["6"]["inputs"]["clip_l"], "studio headshot")
        self.assertIn("bad anatomy", patched["7"]["inputs"]["text"])
        self.assertEqual(patched["3"]["inputs"]["seed"], 456)

    def test_04_mock_comfyui_e2e_and_always_calls_free(self):
        wf = _sample_krea_workflow()
        with _MockComfyServer(mode="ok") as srv:
            out_path = self.avatars_dir / "flint.webp"
            res = _ap.comfyui_generator(
                "crisp portrait of Flint",
                out_path,
                size=512,
                config={
                    "comfyui_url": srv.url,
                    "comfyui_workflow_json": json.dumps(wf),
                    "comfyui_fallback_to_nano_banana": False,
                },
                is_basalt_busy_fn=lambda: False,
                poll_interval_sec=0.02,
            )
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("provider"), "local_comfyui")
            self.assertTrue(out_path.is_file())
            self.assertEqual(len(srv.submitted_prompts), 1)
            self.assertEqual(len(srv.free_calls), 1)
            self.assertEqual(srv.free_calls[0], {"unload_models": True, "free_memory": True})

        # Failure path: /prompt returns 500 -> /free MUST still be called!
        with _MockComfyServer(mode="prompt_fail") as srv:
            res = _ap.comfyui_generator(
                "test fail",
                self.avatars_dir / "fail.webp",
                config={
                    "comfyui_url": srv.url,
                    "comfyui_workflow_json": json.dumps(wf),
                },
                is_basalt_busy_fn=lambda: False,
                poll_interval_sec=0.02,
            )
            self.assertFalse(res.get("ok"))
            self.assertEqual(len(srv.free_calls), 1)
            self.assertEqual(srv.free_calls[0], {"unload_models": True, "free_memory": True})

        # Timeout path: /history never returns outputs -> /free MUST still be called!
        with _MockComfyServer(mode="timeout") as srv:
            res = _ap.comfyui_generator(
                "test timeout",
                self.avatars_dir / "timeout.webp",
                config={
                    "comfyui_url": srv.url,
                    "comfyui_workflow_json": json.dumps(wf),
                },
                is_basalt_busy_fn=lambda: False,
                timeout_sec=0.5,
                poll_interval_sec=0.05,
            )
            self.assertFalse(res.get("ok"))
            self.assertEqual(res.get("code"), "generation_timeout")
            self.assertEqual(len(srv.free_calls), 1)
            self.assertEqual(srv.free_calls[0], {"unload_models": True, "free_memory": True})

    def test_05_basalt_idle_vram_guard(self):
        wf = _sample_krea_workflow()
        # Running basalt meta file detected by default is_basalt_busy()
        (self.runs_dir / "run-1.meta.json").write_text(
            json.dumps({"status": "running", "model": "local-basalt"}),
            encoding="utf-8",
        )
        self.assertTrue(_ap.is_basalt_busy())

        # fallback=False -> clean comfyui_basalt_busy refusal
        res = _ap.comfyui_generator(
            "busy test",
            self.avatars_dir / "busy.webp",
            config={
                "comfyui_url": "http://127.0.0.1:8188",
                "comfyui_workflow_json": json.dumps(wf),
                "comfyui_fallback_to_nano_banana": False,
            },
        )
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("code"), "comfyui_basalt_busy")

        # HTTP route maps comfyui_basalt_busy -> 409
        _ap.save_config({
            "image_provider": "local_comfyui",
            "comfyui_url": "http://127.0.0.1:8188",
            "comfyui_workflow_json": json.dumps(wf),
            "comfyui_fallback_to_nano_banana": False,
        })
        h = _FakeHandler(body=b"{}")
        _ar.handle_post_avatar(h, "/api/alphas/flint/avatar/regenerate", ["api", "alphas", "flint", "avatar", "regenerate"], {}, srv=_FakeSrv)
        self.assertEqual(h.status, 409)
        self.assertEqual(h.json_body.get("code"), "comfyui_basalt_busy")

        # fallback=True -> falls back to default_generator (Nano Banana)
        with mock.patch.object(_ap, "default_generator", return_value={"ok": True, "provider": "antigravity_nano_banana"}) as m_nb:
            fb_res = _ap.comfyui_generator(
                "fallback test",
                self.avatars_dir / "fb.webp",
                config={
                    "comfyui_url": "http://127.0.0.1:8188",
                    "comfyui_workflow_json": json.dumps(wf),
                    "comfyui_fallback_to_nano_banana": True,
                },
                is_basalt_busy_fn=lambda: True,
            )
            self.assertTrue(fb_res.get("ok"))
            self.assertEqual(fb_res.get("provider"), "antigravity_nano_banana")
            m_nb.assert_called_once()

    def test_06_max_prompt_750_human_and_per_alpha(self):
        self.assertEqual(_ap.MAX_USER_PROMPT_CHARS, 750)
        exact_750 = "a" * 750
        over_900 = "b" * 900

        human_prompt = _ap.derive_human_pfp_prompt(exact_750, ["editorial", "warm"])
        self.assertIn(exact_750, human_prompt)
        self.assertIn("editorial, warm", human_prompt)

        human_clipped = _ap.derive_human_pfp_prompt(over_900, ["minimal"])
        self.assertNotIn("b" * 751, human_clipped)
        self.assertIn("b" * 750, human_clipped)
        self.assertIn("minimal", human_clipped)

        saved = _ap.save_config({
            "alpha_custom_prompts": {
                "Flint": exact_750,
                "Torin": over_900,
                "../evil": "nope",
            }
        })
        self.assertEqual(len(saved["alpha_custom_prompts"]["flint"]), 750)
        self.assertEqual(len(saved["alpha_custom_prompts"]["torin"]), 750)
        self.assertNotIn("../evil", saved["alpha_custom_prompts"])

        alpha_prompt = _ap.derive_alpha_pfp_prompt(
            {"handle": "flint", "name": "Flint"},
            style_words=["bold", "matte"],
            custom_prompt=exact_750,
        )
        self.assertIn(exact_750, alpha_prompt)
        self.assertIn("bold matte", alpha_prompt)

    def test_07_static_and_playwright_ui(self):
        js_path = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"
        css_path = WOLFEDEN_DIR / "css" / "alpha-self-pfp.css"

        # node --check
        if shutil.which("node"):
            proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

        # CSS token purity: zero raw hex / rgb() colors in added rules
        css_text = css_path.read_text(encoding="utf-8")
        marker = "/* --- Provider Switcher, ComfyUI Panel & 750-char Prompt Counters (wp-l4a.11) --- */"
        self.assertIn(marker, css_text)
        added_css = css_text.split(marker, 1)[1].split("/* --- Responsive:", 1)[0]
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", added_css), f"Raw hex found: {added_css}")
        self.assertIsNone(re.search(r"\brgba?\s*\(", added_css), f"Raw rgb found: {added_css}")

        # Playwright E2E
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except Exception:
            self.skipTest("playwright not installed")

        js_src = js_path.read_text(encoding="utf-8")
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><style>{css_text}</style></head>
<body>
  <div id="sec-alpha-self-pfp"></div>
  <script>{js_src}</script>
</body>
</html>"""

        cfg_state = {
            "alpha_auto_pfp_enabled": True,
            "style_words": ["editorial"],
            "max_concurrent": 2,
            "min_interval_sec": 15,
            "size": 512,
            "image_provider": "antigravity_nano_banana",
            "comfyui_url": "http://127.0.0.1:8188",
            "comfyui_workflow_json": "",
            "comfyui_workflow_path": "",
            "comfyui_prompt_node": "",
            "comfyui_fallback_to_nano_banana": False,
            "alpha_custom_prompts": {},
            "stale_style_handles": [],
            "stale_style_count": 0,
        }

        with sync_playwright() as p:
            browser = _isolation.launch_chromium_hermetic(p)
            page = browser.new_page()
            try:
                def _route_handler(route):
                    req = route.request
                    url = req.url
                    if url.endswith("/test-comfyui-pfp"):
                        route.fulfill(status=200, content_type="text/html", body=html)
                        return
                    if "/api/alphas/avatar-config" in url:
                        if req.method == "PATCH":
                            body = json.loads(req.post_data or "{}")
                            cfg_state.update(body)
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "config": cfg_state}))
                        return
                    if "/api/alphas/human/avatar" in url:
                        route.fulfill(status=404, content_type="application/json", body=json.dumps({"ok": False}))
                        return
                    route.fulfill(status=404, content_type="application/json", body=json.dumps({"ok": False}))

                page.route("**/*", _route_handler)
                page.goto("http://127.0.0.1/test-comfyui-pfp", wait_until="domcontentloaded")
                page.wait_for_selector("#aspfpProviderSelect")
                page.evaluate("window.WolfeDenAlphaSelfPfp.init({ getState: () => ({ alphas: [{ handle: 'flint', name: 'Flint' }] }) })")
                page.wait_for_selector("#aspfpUserPromptCount")
                self.assertEqual(page.locator("#aspfpUserPromptCount").text_content(), "0 / 750")

                # Type 12 chars into Human PFP prompt -> live counter updates to 12 / 750
                page.fill("#aspfpUserPromptInput", "Warm lighting")
                self.assertEqual(page.locator("#aspfpUserPromptCount").text_content(), "13 / 750")

                # Switch provider to Local ComfyUI -> panel appears
                page.select_option("#aspfpProviderSelect", "local_comfyui")
                page.wait_for_selector("#aspfpComfyPanel")
                self.assertTrue(page.locator("#aspfpComfyUrlInput").is_visible())
                self.assertTrue(page.locator("#aspfpComfyWorkflowInput").is_visible())
                self.assertTrue(page.locator("#aspfpComfyFallbackChk").is_visible())
                self.assertTrue(page.locator("#aspfpComfyVramNote").is_visible())

                # Per-Alpha custom prompt counter updates live
                page.wait_for_selector("#aspfpAlphaPromptCount")
                page.fill("#aspfpAlphaPromptInput", "Editorial portrait")
                self.assertEqual(page.locator("#aspfpAlphaPromptCount").text_content(), "18 / 750")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
