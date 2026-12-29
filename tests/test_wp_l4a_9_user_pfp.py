#!/usr/bin/env python3
"""Tests for wp-l4a.9: Human / CEO custom profile picture (upload, generate, reset, live DOM).

Uses `tests._isolation` so live `~/.wolfepack` and `~/.claude` are never touched.
"""
from __future__ import annotations

import base64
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
import unittest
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

_STUB_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 28


def _make_tiny_png(width: int = 4, height: int = 4) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + (b"\x44\x77\xaa" * width) for _ in range(height))
    idat = zlib.compress(raw_rows)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_tiny_jpeg() -> bytes:
    try:
        from PIL import Image  # type: ignore[import-not-found]
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), color=(120, 80, 60)).save(buf, format="JPEG")
        return buf.getvalue()
    except Exception:
        # Minimal JPEG SOI/APP0/EOI magic header for environments without Pillow.
        return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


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
        self.raw_body: bytes | None = None
        self.content_type: str | None = None
        self.cache_control: str | None = None
        self.drained = False

    def _drain_unread_body(self, max_bytes: int = 100_000):
        self.drained = True

    def _read_json_body(self, max_bytes: int = 100_000):
        if len(self._body) > max_bytes:
            raise ValueError("body too large")
        if not self._body:
            return {}
        return json.loads(self._body.decode("utf-8"))

    def _require_human_caller(self, agent_code="human_approval_required", agent_msg="forbidden", drain_body=False):
        if self._caller.get("kind") != "human":
            if drain_body:
                self._drain_unread_body()
            self._json(403, {"ok": False, "code": agent_code, "error": agent_msg})
            return None
        return self._caller

    def _require_authenticated_caller(self):
        return self._caller

    def _json(self, status: int, body: dict):
        self.status = status
        self.json_body = body

    def _send(self, status: int, data: bytes, content_type: str = "application/octet-stream", cache_control: str = ""):
        self.status = status
        self.raw_body = data
        self.content_type = content_type
        self.cache_control = cache_control


class _UserPfpBase(unittest.TestCase):
    def setUp(self):
        self._saved_avatars = os.environ.get("WOLFEPACK_AVATARS_DIR")
        self._saved_cfg = os.environ.get("WOLFEPACK_AVATAR_CONFIG_PATH")
        tmp = tempfile.TemporaryDirectory(prefix="wp-l4a-9-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(self.tmp / "avatars")
        os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = str(self.tmp / "avatar-config.json")
        self.addCleanup(self._restore_env)
        _ap.reset_rate_limit_state()
        self.addCleanup(_ap.reset_rate_limit_state)

    def _restore_env(self):
        if self._saved_avatars is None:
            os.environ.pop("WOLFEPACK_AVATARS_DIR", None)
        else:
            os.environ["WOLFEPACK_AVATARS_DIR"] = self._saved_avatars
        if self._saved_cfg is None:
            os.environ.pop("WOLFEPACK_AVATAR_CONFIG_PATH", None)
        else:
            os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = self._saved_cfg


class TestUserPfpBackend(_UserPfpBase):
    def _upload_handler(self, payload: dict, *, caller: dict | None = None):
        body = json.dumps(payload).encode("utf-8")
        h = _FakeHandler(body=body, caller=caller)
        handled = _ar.handle_post_avatar(
            h, "/api/alphas/human/avatar/upload", ["api", "alphas", "human", "avatar", "upload"], {}, srv=_FakeSrv()
        )
        self.assertTrue(handled)
        return h

    def _fake_encode_ok(self, raw_path: pathlib.Path, out_path: pathlib.Path, size: int):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(_STUB_WEBP)
        return {"ok": True, "encoder": "mock"}

    def test_upload_valid_webp_png_jpeg_and_get(self):
        # 1. Valid WebP passthrough (works without any external encoder).
        webp_b64 = base64.b64encode(_STUB_WEBP).decode("ascii")
        h = self._upload_handler({"data_url": f"data:image/webp;base64,{webp_b64}"})
        self.assertEqual(h.status, 200, h.json_body)
        self.assertTrue(h.json_body["ok"])
        self.assertEqual(h.json_body["handle"], "human")

        # GET image/webp
        gh = _FakeHandler()
        handled = _ar.handle_get_avatar(
            gh, "/api/alphas/human/avatar", ["api", "alphas", "human", "avatar"], {}, srv=_FakeSrv()
        )
        self.assertTrue(handled)
        self.assertEqual(gh.status, 200)
        self.assertEqual(gh.content_type, "image/webp")
        self.assertEqual(gh.raw_body[:4], b"RIFF")
        self.assertEqual(gh.raw_body[8:12], b"WEBP")

        # 2. Valid PNG (real encoder if Pillow/ffmpeg available, else mocked).
        png_bytes = _make_tiny_png(4, 4)
        png_b64 = base64.b64encode(png_bytes).decode("ascii")
        if shutil.which("ffmpeg"):
            hp = self._upload_handler({"data_url": f"data:image/png;base64,{png_b64}"})
        else:
            with mock.patch.object(_ap, "_encode_webp", side_effect=self._fake_encode_ok):
                hp = self._upload_handler({"data_url": f"data:image/png;base64,{png_b64}"})
        self.assertEqual(hp.status, 200, hp.json_body)
        self.assertEqual(_ap.get_avatar_path("human").read_bytes()[:4], b"RIFF")

        # 3. Valid JPEG (via mocked encoder so synthetic minimal JPEG works everywhere).
        jpeg_b64 = base64.b64encode(_make_tiny_jpeg()).decode("ascii")
        with mock.patch.object(_ap, "_encode_webp", side_effect=self._fake_encode_ok):
            hj = self._upload_handler({"data": jpeg_b64, "mime": "image/jpeg"})
        self.assertEqual(hj.status, 200, hj.json_body)

    def test_reject_svg_html_corrupt_malformed_and_oversized(self):
        # SVG data URL
        svg_b64 = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>").decode("ascii")
        h_svg = self._upload_handler({"data_url": f"data:image/svg+xml;base64,{svg_b64}"})
        self.assertEqual(h_svg.status, 400)
        self.assertEqual(h_svg.json_body["code"], "unsupported_image_type")

        # SVG disguised with PNG MIME header (magic-byte check catches it!)
        h_fake_png = self._upload_handler({"data_url": f"data:image/png;base64,{svg_b64}"})
        self.assertEqual(h_fake_png.status, 400)
        self.assertEqual(h_fake_png.json_body["code"], "unsupported_image_type")

        # HTML payload
        html_b64 = base64.b64encode(b"<html><script>alert(1)</script></html>").decode("ascii")
        h_html = self._upload_handler({"data": html_b64, "mime": "image/png"})
        self.assertEqual(h_html.status, 400)

        # Corrupted magic bytes
        bad_b64 = base64.b64encode(b"NOTANIMAGE123456").decode("ascii")
        h_bad = self._upload_handler({"data": bad_b64, "mime": "image/jpeg"})
        self.assertEqual(h_bad.status, 400)

        # Malformed base64
        h_b64 = self._upload_handler({"data_url": "data:image/png;base64,!!!not-base64!!!"})
        self.assertEqual(h_b64.status, 400)
        self.assertEqual(h_b64.json_body["code"], "invalid_image_data")

        # Oversized (> 5 MB)
        big_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (_ap.MAX_UPLOAD_IMAGE_BYTES + 64))
        big_b64 = base64.b64encode(big_bytes).decode("ascii")
        h_big = self._upload_handler({"data_url": f"data:image/png;base64,{big_b64}"})
        self.assertEqual(h_big.status, 413)
        self.assertEqual(h_big.json_body["code"], "image_too_large")

        # Nothing written on disk after all rejections.
        self.assertFalse(_ap.avatar_exists("human"))

    def test_generate_user_portrait_and_forbidden_provider_guard(self):
        captured = {}

        def _fake_gen(prompt: str, out_path: pathlib.Path, size: int = 512):
            captured["prompt"] = prompt
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(_STUB_WEBP)
            return {"ok": True, "provider": _ap.PROVIDER_NANO_BANANA}

        body = json.dumps({"prompt": "warm studio lighting, glasses", "style_words": ["editorial", "warm"]}).encode("utf-8")
        h = _FakeHandler(body=body)
        with mock.patch.object(_ap, "default_generator", side_effect=_fake_gen):
            handled = _ar.handle_post_avatar(
                h, "/api/alphas/human/avatar/regenerate",
                ["api", "alphas", "human", "avatar", "regenerate"], {}, srv=_FakeSrv()
            )
        self.assertTrue(handled)
        self.assertEqual(h.status, 200, h.json_body)
        self.assertIn("warm studio lighting", captured["prompt"])
        self.assertIn("editorial, warm", captured["prompt"])
        self.assertTrue(_ap.avatar_exists("human"))

        # Paid provider rejected!
        def _bad_gen(prompt: str, out_path: pathlib.Path, size: int = 512):
            out_path.write_bytes(_STUB_WEBP)
            return {"ok": True, "provider": "openrouter"}

        h2 = _FakeHandler(body=b"{}")
        with mock.patch.object(_ap, "default_generator", side_effect=_bad_gen):
            _ar.handle_post_avatar(
                h2, "/api/alphas/human/avatar/regenerate",
                ["api", "alphas", "human", "avatar", "regenerate"], {}, srv=_FakeSrv()
            )
        self.assertEqual(h2.status, 400)
        self.assertEqual(h2.json_body["code"], "openrouter_image_gen_forbidden")

    def test_reset_deletes_avatar_and_get_returns_404(self):
        webp_b64 = base64.b64encode(_STUB_WEBP).decode("ascii")
        h_up = self._upload_handler({"data_url": f"data:image/webp;base64,{webp_b64}"})
        self.assertEqual(h_up.status, 200)
        self.assertTrue(_ap.avatar_exists("human"))

        # DELETE /api/alphas/human/avatar
        h_del = _FakeHandler()
        handled = _ar.handle_delete_avatar(
            h_del, "/api/alphas/human/avatar", ["api", "alphas", "human", "avatar"], {}, srv=_FakeSrv()
        )
        self.assertTrue(handled)
        self.assertEqual(h_del.status, 200)
        self.assertTrue(h_del.json_body["deleted"])
        self.assertFalse(_ap.avatar_exists("human"))

        # GET now returns 404
        gh = _FakeHandler()
        _ar.handle_get_avatar(gh, "/api/alphas/human/avatar", ["api", "alphas", "human", "avatar"], {}, srv=_FakeSrv())
        self.assertEqual(gh.status, 404)

        # POST /api/alphas/human/avatar/reset also works idempotently
        h_rst = _FakeHandler()
        _ar.handle_post_avatar(
            h_rst, "/api/alphas/human/avatar/reset",
            ["api", "alphas", "human", "avatar", "reset"], {}, srv=_FakeSrv()
        )
        self.assertEqual(h_rst.status, 200)
        self.assertFalse(h_rst.json_body["deleted"])

    def test_demo_mode_and_agent_caller_refused(self):
        demo_srv = _FakeSrv()
        demo_srv.DEMO_MODE = True

        for action in ("upload", "regenerate", "reset"):
            h = _FakeHandler(body=b"{}")
            _ar.handle_post_avatar(
                h, f"/api/alphas/human/avatar/{action}",
                ["api", "alphas", "human", "avatar", action], {}, srv=demo_srv
            )
            self.assertEqual(h.status, 403, f"demo mode should block {action}")

        h_del_demo = _FakeHandler()
        _ar.handle_delete_avatar(
            h_del_demo, "/api/alphas/human/avatar", ["api", "alphas", "human", "avatar"], {}, srv=demo_srv
        )
        self.assertEqual(h_del_demo.status, 403)

        # Agent caller blocked even if alpha_handle == "human".
        agent = {"kind": "agent", "alpha_handle": "human"}
        for action in ("upload", "regenerate", "reset"):
            h = _FakeHandler(body=b"{}", caller=agent)
            _ar.handle_post_avatar(
                h, f"/api/alphas/human/avatar/{action}",
                ["api", "alphas", "human", "avatar", action], {}, srv=_FakeSrv()
            )
            self.assertEqual(h.status, 403, f"agent should not call {action}")


class TestUserPfpStaticAndCss(unittest.TestCase):
    def test_js_syntax_node_check(self):
        js_path = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"
        res = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_css_token_purity_no_literal_colors_or_urls(self):
        css_text = (WOLFEDEN_DIR / "css" / "alpha-self-pfp.css").read_text(encoding="utf-8")
        # Strip comments before checking.
        stripped = re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "hardcoded hex color found")
        self.assertIsNone(re.search(r"\brgba?\s*\(", stripped, re.I), "hardcoded rgb/rgba color found")
        self.assertIsNone(re.search(r"url\s*\(", stripped, re.I), "external url() found")


class TestUserPfpPlaywrightE2E(unittest.TestCase):
    def test_user_pfp_controls_and_live_hydration_and_reset(self):
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except Exception:
            self.skipTest("playwright not installed")

        js_src = (WOLFEDEN_DIR / "js" / "alpha-self-pfp.js").read_text(encoding="utf-8")
        css_src = (WOLFEDEN_DIR / "css" / "alpha-self-pfp.css").read_text(encoding="utf-8")
        html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<style>.epfp-user-avatar,.td-user-avatar{{position:relative;width:38px;height:38px;}}{css_src}</style></head><body>"
            "<div id='sec-alpha-self-pfp'></div>"
            "<div class='epfp-user-avatar'>Y</div>"
            "<div class='td-user-avatar'>D</div>"
            f"<script>{js_src}</script>"
            "</body></html>"
        )
        png_bytes = _make_tiny_png()

        with sync_playwright() as p:
            try:
                browser = _isolation.launch_chromium_hermetic(p, headless=True)
            except Exception as exc:
                self.skipTest(f"playwright chromium unavailable in sandbox: {exc}")
            page = browser.new_page()
            try:
                page.route("http://127.0.0.1/test-user-pfp", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
                page.route("**/api/alphas/human/avatar*", lambda r: r.fulfill(status=200, content_type="image/png", body=png_bytes))
                page.goto("http://127.0.0.1/test-user-pfp")
                # Stub fetch inside the page for upload/meta/delete.
                page.evaluate("""() => {
                    window.__fakeUserAvatar = false;
                    window.__fakeFetch = function(url, opts) {
                        const method = (opts && opts.method) || 'GET';
                        if (url.includes('/api/alphas/avatar-config')) {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, config: { alpha_auto_pfp_enabled: false, style_words: [] } }) });
                        }
                        if (url.includes('/api/alphas/human/avatar/upload') && method === 'POST') {
                            window.__fakeUserAvatar = true;
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, handle: 'human', meta: { source: 'upload', generated_at: '2026-12-29T00:00:00Z' } }) });
                        }
                        if (url.includes('/api/alphas/human/avatar') && method === 'DELETE') {
                            window.__fakeUserAvatar = false;
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, handle: 'human', deleted: true }) });
                        }
                        if (url.includes('/api/alphas/human/avatar?meta=1')) {
                            if (window.__fakeUserAvatar) {
                                return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, handle: 'human', meta: { source: 'upload' } }) });
                            }
                            return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ ok: false }) });
                        }
                        return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ ok: false }) });
                    };
                    window.WolfeDenAlphaSelfPfp.reset();
                    window.WolfeDenAlphaSelfPfp.init({ doc: document, win: window, fetchImpl: window.__fakeFetch, skipFetch: false });
                }""")

                page.wait_for_selector("#aspfpUserCard")
                self.assertIn("Your Profile Picture", page.locator("#aspfpUserCard").inner_text())
                self.assertEqual(page.locator("#aspfpUserFileInput").get_attribute("accept"), "image/png,image/jpeg,image/webp")
                self.assertTrue(page.locator("#aspfpUserUploadBtn").is_visible())
                self.assertTrue(page.locator("#aspfpUserGenBtn").is_visible())
                self.assertTrue(page.locator("#aspfpUserResetBtn").is_visible())

                # Upload -> hydrates .epfp-user-avatar and .td-user-avatar
                page.evaluate("() => window.WolfeDenAlphaSelfPfp.uploadUserAvatar('data:image/webp;base64,UklGRiQAAABXRUJQVlA4')")
                page.wait_for_selector(".epfp-user-avatar img.aspfp-user-img")
                page.wait_for_selector(".td-user-avatar img.aspfp-user-img")
                self.assertEqual(page.locator(".epfp-user-avatar img.aspfp-user-img").get_attribute("loading"), "lazy")
                self.assertEqual(page.locator(".epfp-user-avatar img.aspfp-user-img").get_attribute("decoding"), "async")

                # Reset -> clears both live avatars cleanly
                page.evaluate("() => window.WolfeDenAlphaSelfPfp.resetUserAvatar()")
                page.wait_for_function("() => !document.querySelector('.epfp-user-avatar img.aspfp-user-img') && !document.querySelector('.td-user-avatar img.aspfp-user-img')")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
