"""Hermetic tests for Persona/Avatar Packs & Wave 2 slot registries (wp-3qi.14, Wave 2C).

Covers:
1. ``TestPersonaDiscovery`` -- bundled + user dir discovery, frozen schema
   ``wolfeden-plugin-personas.v1``, user override for same pluginId,
   cross-plugin persona ID collision refusal (``DUPLICATE_PERSONA_ID``),
   real PNG/WebP/JPEG magic-byte validation, fake-extension/SVG-body
   magic-byte mismatch rejection, missing/oversized/symlink-escaping avatars,
   symlinked plugin directory refusal, crash isolation (``RecursionError``,
   malformed/BOM JSON, ``OSError`` with path redaction), and 100-error cap.
2. ``TestLoadPersonaAvatarBytes`` -- valid raster loads, invalid/traversal
   ids, unknown/no-avatar personas, and TOCTOU corrupt/oversized checks.
3. ``TestHandleGetPluginPersonas`` -- ephemeral loopback HTTP handler verifying
   JSON discovery endpoint, binary PNG/WebP/JPEG responses with strict
   ``nosniff``, ``Content-Security-Policy: default-src 'none'``, and
   ``Cache-Control: no-store``, 404 on unknown/traversal paths, and ``False``
   pass-through for unrelated paths.
4. ``TestPluginSlotsWave2Client`` -- Node.js unit tests exercising all 3 new
   Wave 2 client registries in ``packages/wolfeden/js/plugin-slots.js``
   (Cockpit Widgets, Composer Actions, Personas) plus zero-``innerHTML`` guard.

100% hermetic: uses temp directories and an ephemeral loopback port.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
PLUGIN_SLOTS_JS = WOLFEDEN_DIR / "js" / "plugin-slots.js"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_personas as pp  # noqa: E402

# Minimal valid binary headers for magic-byte tests.
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-png-body"
WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00fake"
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01fake-jpeg"
SVG_BYTES = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"


def _mk_persona(
    persona_id: str = "amber-fox",
    name: str = "Amber Fox",
    **overrides,
) -> dict:
    persona = {
        "id": persona_id,
        "name": name,
        "tagline": "Concise code reviewer.",
        "traits": ["calm", "thorough"],
        "accentColor": "#f59e0b",
        "avatarEmoji": "🦊",
        "promptStyle": "Lead with the highest-risk finding.",
    }
    persona.update(overrides)
    return persona


def _mk_manifest(
    plugin_id: str = "local.persona-demo",
    personas: list[dict] | None = None,
    *,
    runtime_kind: str = "declarative",
    **overrides,
) -> dict:
    runtime: dict = {"kind": runtime_kind}
    if runtime_kind == "subprocess_rpc":
        runtime["entry"] = "worker.py"
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": "Persona Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": {"ui.personas": "^1.0.0"},
        "runtime": runtime,
        "contributes": {
            "personas": personas if personas is not None else [_mk_persona()],
        },
    }
    manifest.update(overrides)
    return manifest


def _write_plugin(
    root: pathlib.Path,
    dirname: str,
    manifest: dict,
    files: dict[str, bytes | str] | None = None,
) -> pathlib.Path:
    pdir = root / dirname
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "plugin.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    for rel, content in (files or {}).items():
        fp = pdir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            fp.write_bytes(content)
        else:
            fp.write_text(content, encoding="utf-8", newline="\n")
    return pdir


class TestPersonaDiscovery(unittest.TestCase):
    def test_bundled_and_user_discovery_frozen_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.alpha-pack",
                _mk_manifest(
                    "local.alpha-pack",
                    [
                        _mk_persona("amber-fox", "Amber Fox", avatarAsset="avatars/fox.png"),
                        {"id": "quiet-owl", "name": "Quiet Owl"},
                    ],
                    name="Alpha Pack",
                    version="1.2.3",
                ),
                {"avatars/fox.png": PNG_BYTES},
            )
            _write_plugin(
                user,
                "local.beta-pack",
                _mk_manifest(
                    "local.beta-pack",
                    [
                        _mk_persona("cobalt-cat", "Cobalt Cat", avatarAsset="avatars/cat.webp"),
                        _mk_persona("ochre-elk", "Ochre Elk", avatarAsset="avatars/elk.jpg"),
                    ],
                    name="Beta Pack",
                    version="2.0.0",
                ),
                {
                    "avatars/cat.webp": WEBP_BYTES,
                    "avatars/elk.jpg": JPEG_BYTES,
                },
            )
            # Non-persona plugin must be silently ignored.
            _write_plugin(
                user,
                "local.other-plugin",
                {
                    "schema": pc.MANIFEST_SCHEMA,
                    "id": "local.other-plugin",
                    "name": "Other",
                    "version": "1.0.0",
                    "origin": "local",
                    "trustTier": "sandboxed_rpc",
                    "contracts": {"ui.themes": "^1.0.0"},
                    "runtime": {"kind": "declarative"},
                    "contributes": {"themes": []},
                },
            )

            res = pp.discover_plugin_personas(bundled_dir=bundled, user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual(res["schema"], "wolfeden-plugin-personas.v1")
        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["personas"]), 4)
        by_id = {p["id"]: p for p in res["personas"]}

        self.assertEqual(
            by_id["amber-fox"],
            {
                "id": "amber-fox",
                "key": "persona:local.alpha-pack:amber-fox",
                "pluginId": "local.alpha-pack",
                "pluginName": "Alpha Pack",
                "pluginVersion": "1.2.3",
                "source": "bundled",
                "name": "Amber Fox",
                "tagline": "Concise code reviewer.",
                "traits": ["calm", "thorough"],
                "accentColor": "#f59e0b",
                "avatarEmoji": "🦊",
                "avatarUrl": "/api/plugins/personas/local.alpha-pack/amber-fox/avatar",
                "promptStyle": "Lead with the highest-risk finding.",
            },
        )
        self.assertEqual(
            by_id["quiet-owl"],
            {
                "id": "quiet-owl",
                "key": "persona:local.alpha-pack:quiet-owl",
                "pluginId": "local.alpha-pack",
                "pluginName": "Alpha Pack",
                "pluginVersion": "1.2.3",
                "source": "bundled",
                "name": "Quiet Owl",
                "tagline": "",
                "traits": [],
                "accentColor": None,
                "avatarEmoji": None,
                "avatarUrl": None,
                "promptStyle": "",
            },
        )
        self.assertEqual(by_id["cobalt-cat"]["source"], "user")
        self.assertEqual(
            by_id["cobalt-cat"]["avatarUrl"],
            "/api/plugins/personas/local.beta-pack/cobalt-cat/avatar",
        )
        self.assertEqual(
            by_id["ochre-elk"]["avatarUrl"],
            "/api/plugins/personas/local.beta-pack/ochre-elk/avatar",
        )

    def test_user_overrides_bundled_for_same_plugin_without_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.same-pack",
                _mk_manifest(
                    "local.same-pack",
                    [_mk_persona("amber-fox", "Fox v1", avatarAsset="avatars/fox.png")],
                    version="1.0.0",
                ),
                {"avatars/fox.png": PNG_BYTES},
            )
            _write_plugin(
                user,
                "local.same-pack",
                _mk_manifest(
                    "local.same-pack",
                    [_mk_persona("amber-fox", "Fox v2", avatarAsset="avatars/fox.jpg")],
                    version="2.0.0",
                ),
                {"avatars/fox.jpg": JPEG_BYTES},
            )

            res = pp.discover_plugin_personas(bundled_dir=bundled, user_dir=user)
            img, ctype, err = pp.load_persona_avatar_bytes(
                "local.same-pack", "amber-fox", bundled_dir=bundled, user_dir=user
            )

        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["personas"]), 1)
        self.assertEqual(res["personas"][0]["source"], "user")
        self.assertEqual(res["personas"][0]["name"], "Fox v2")
        self.assertEqual(res["personas"][0]["pluginVersion"], "2.0.0")
        self.assertIsNone(err)
        self.assertEqual(ctype, "image/jpeg")
        self.assertEqual(img, JPEG_BYTES)

    def test_cross_plugin_persona_id_collision_keeps_first_winner(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.first-pack",
                _mk_manifest("local.first-pack", [_mk_persona("shared-fox", "First Fox")]),
            )
            _write_plugin(
                user,
                "local.second-pack",
                _mk_manifest(
                    "local.second-pack",
                    [
                        _mk_persona("shared-fox", "Second Fox"),
                        _mk_persona("unique-lynx", "Unique Lynx"),
                    ],
                ),
            )

            res = pp.discover_plugin_personas(bundled_dir=bundled, user_dir=user)

        self.assertEqual([p["id"] for p in res["personas"]], ["shared-fox", "unique-lynx"])
        self.assertEqual(res["personas"][0]["pluginId"], "local.first-pack")
        self.assertEqual(res["personas"][0]["name"], "First Fox")
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["code"], "DUPLICATE_PERSONA_ID")
        self.assertEqual(res["errors"][0]["pluginId"], "local.second-pack")

    def test_magic_byte_mismatch_and_svg_disguised_as_png_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.bad-avatars",
                _mk_manifest(
                    "local.bad-avatars",
                    [
                        _mk_persona("svg-as-png", "SVG Trap", avatarAsset="avatars/evil.png"),
                        _mk_persona("png-as-webp", "WebP Trap", avatarAsset="avatars/fake.webp"),
                        _mk_persona("text-as-jpg", "JPG Trap", avatarAsset="avatars/fake.jpg"),
                        _mk_persona("missing-img", "Missing", avatarAsset="avatars/nope.png"),
                        _mk_persona("huge-img", "Huge", avatarAsset="avatars/huge.png"),
                        _mk_persona("good-jpeg", "Good JPEG", avatarAsset="avatars/ok.jpeg"),
                    ],
                ),
                {
                    "avatars/evil.png": SVG_BYTES,
                    "avatars/fake.webp": PNG_BYTES,
                    "avatars/fake.jpg": b"not a jpeg at all",
                    "avatars/huge.png": PNG_BYTES + (b"\x00" * (pp.MAX_AVATAR_BYTES + 1)),
                    "avatars/ok.jpeg": JPEG_BYTES,
                },
            )

            res = pp.discover_plugin_personas(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual([p["id"] for p in res["personas"]], ["good-jpeg"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("PERSONA_AVATAR_MAGIC_MISMATCH", codes)
        self.assertIn("PERSONA_AVATAR_MISSING", codes)
        self.assertIn("PERSONA_AVATAR_TOO_LARGE", codes)
        self.assertEqual(len(res["errors"]), 5)

    def test_symlink_avatar_and_symlink_plugin_dir_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            outside = base / "outside"
            user.mkdir(parents=True)
            outside.mkdir(parents=True)
            secret_png = outside / "secret.png"
            secret_png.write_bytes(PNG_BYTES)

            pdir = _write_plugin(
                user,
                "local.sym-pack",
                _mk_manifest(
                    "local.sym-pack",
                    [
                        _mk_persona("sym-avatar", "Sym Avatar", avatarAsset="avatars/link.png"),
                        _mk_persona("dir-sym", "Dir Sym", avatarAsset="sub/ok.png"),
                        _mk_persona("clean-one", "Clean One"),
                    ],
                ),
            )
            (pdir / "avatars").mkdir(parents=True)
            outside_sub = outside / "sub"
            outside_sub.mkdir(parents=True)
            (outside_sub / "ok.png").write_bytes(PNG_BYTES)

            outside_plugin = outside / "local.ext-plugin"
            _write_plugin(
                outside,
                "local.ext-plugin",
                _mk_manifest("local.ext-plugin", [_mk_persona("ext-fox", "Ext Fox")]),
            )

            symlinks_supported = True
            try:
                os.symlink(secret_png, pdir / "avatars" / "link.png")
                os.symlink(outside_sub, pdir / "sub", target_is_directory=True)
                os.symlink(outside_plugin, user / "local.ext-plugin", target_is_directory=True)
            except OSError:
                symlinks_supported = False

            if not symlinks_supported:
                # Fallback: verify the symlink check runs BEFORE is_dir() via mocking.
                fake_entry = mock.Mock(spec=pathlib.Path)
                fake_entry.name = "local.ext-plugin"
                fake_entry.is_symlink.return_value = True
                fake_entry.is_dir.side_effect = AssertionError("is_dir must not run before is_symlink")
                errors: list[dict[str, str]] = []
                with mock.patch.object(pathlib.Path, "iterdir", return_value=[fake_entry]):
                    pp._scan_root(user, "user", errors)
                self.assertEqual(len(errors), 1)
                self.assertEqual(errors[0]["code"], "PLUGIN_SYMLINK_SKIPPED")
                return

            res = pp.discover_plugin_personas(bundled_dir=base / "bundled", user_dir=user)
            self.assertEqual([p["id"] for p in res["personas"]], ["clean-one"])
            codes = {e["code"] for e in res["errors"]}
            self.assertIn("PERSONA_AVATAR_SYMLINK", codes)
            self.assertIn("PLUGIN_SYMLINK_SKIPPED", codes)

    def test_symlink_check_always_precedes_is_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            call_order: list[str] = []
            fake_entry = mock.Mock(spec=pathlib.Path)
            fake_entry.name = "local.sym-dir"

            def _is_sym():
                call_order.append("is_symlink")
                return True

            def _is_dir():
                call_order.append("is_dir")
                return True

            fake_entry.is_symlink.side_effect = _is_sym
            fake_entry.is_dir.side_effect = _is_dir
            errors: list[dict[str, str]] = []
            with mock.patch.object(pathlib.Path, "iterdir", return_value=[fake_entry]):
                found = pp._scan_root(root, "user", errors)

        self.assertEqual(found, {})
        self.assertEqual(call_order, ["is_symlink"])
        self.assertEqual(errors[0]["code"], "PLUGIN_SYMLINK_SKIPPED")

    def test_hostile_plugins_isolated_sanitized_and_error_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            user.mkdir()

            # Valid plugin survives alongside hostile neighbors.
            _write_plugin(
                user,
                "local.good-pack",
                _mk_manifest("local.good-pack", [_mk_persona("steady-badger", "Steady Badger")]),
            )
            # Malformed JSON plugin.
            bad_json = user / "local.bad-json"
            bad_json.mkdir()
            (bad_json / "plugin.json").write_text("{not valid json", encoding="utf-8")
            # UTF-8 BOM plugin.
            bom_dir = user / "local.bom-pack"
            bom_dir.mkdir()
            (bom_dir / "plugin.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(_mk_manifest("local.bom-pack")).encode("utf-8"))
            # Deeply nested JSON triggering RecursionError on json.loads.
            deep_dir = user / "local.deep-pack"
            deep_dir.mkdir()
            (deep_dir / "plugin.json").write_text(("[" * 1500) + ("]" * 1500), encoding="utf-8")
            # Reserved persona ID rejected by validate_manifest.
            _write_plugin(
                user,
                "local.reserved-pack",
                _mk_manifest("local.reserved-pack", [_mk_persona("torin", "Fake Torin")]),
            )

            res = pp.discover_plugin_personas(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual([p["id"] for p in res["personas"]], ["steady-badger"])
        self.assertGreaterEqual(len(res["errors"]), 4)
        for err in res["errors"]:
            self.assertNotIn(str(base), err["message"])

        # Confirm explicit RecursionError isolation when validate_manifest blows up.
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.boom-pack",
                _mk_manifest("local.boom-pack", [_mk_persona("boom-fox", "Boom Fox")]),
            )
            with mock.patch.object(pc, "validate_manifest", side_effect=RecursionError("too deep")):
                res2 = pp.discover_plugin_personas(bundled_dir=base / "bundled", user_dir=user)
        self.assertEqual(res2["personas"], [])
        self.assertEqual(res2["errors"][0]["code"], "PLUGIN_VALIDATION_ERROR")
        self.assertIn("nesting depth", res2["errors"][0]["message"])

        # Confirm 100-error cap.
        errors: list[dict[str, str]] = []
        for i in range(130):
            pp._record_error(errors, f"local.p{i}", "user", "TEST_ERR", f"msg {i}")
        self.assertEqual(len(errors), 100)


class TestLoadPersonaAvatarBytes(unittest.TestCase):
    def test_load_valid_invalid_and_magic_mismatch_toctou(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.img-pack",
                _mk_manifest(
                    "local.img-pack",
                    [
                        _mk_persona("png-bot", "PNG Bot", avatarAsset="avatars/bot.png"),
                        _mk_persona("webp-bot", "WebP Bot", avatarAsset="avatars/bot.webp"),
                        _mk_persona("jpg-bot", "JPG Bot", avatarAsset="avatars/bot.jpg"),
                        _mk_persona("no-img", "No Img"),
                    ],
                ),
                {
                    "avatars/bot.png": PNG_BYTES,
                    "avatars/bot.webp": WEBP_BYTES,
                    "avatars/bot.jpg": JPEG_BYTES,
                },
            )

            for pid, exp_bytes, exp_ctype in (
                ("png-bot", PNG_BYTES, "image/png"),
                ("webp-bot", WEBP_BYTES, "image/webp"),
                ("jpg-bot", JPEG_BYTES, "image/jpeg"),
            ):
                with self.subTest(persona=pid):
                    data, ctype, err = pp.load_persona_avatar_bytes(
                        "local.img-pack", pid, bundled_dir=base / "bundled", user_dir=user
                    )
                    self.assertIsNone(err)
                    self.assertEqual(ctype, exp_ctype)
                    self.assertEqual(data, exp_bytes)

            for bad_plugin, bad_persona in (
                ("local.img-pack", "no-img"),
                ("local.img-pack", "missing"),
                ("local.img-pack", "../escape"),
                ("../escape", "png-bot"),
                ("not-a-scoped-id", "png-bot"),
            ):
                with self.subTest(bad=(bad_plugin, bad_persona)):
                    data, ctype, err = pp.load_persona_avatar_bytes(
                        bad_plugin, bad_persona, bundled_dir=base / "bundled", user_dir=user
                    )
                    self.assertIsNone(data)
                    self.assertIsNone(ctype)
                    self.assertIsNotNone(err)


class TestHandleGetPluginPersonas(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(cls._tmp.name)
        cls._bundled = base / "bundled"
        cls._user = base / "user"
        _write_plugin(
            cls._user,
            "local.http-personas",
            _mk_manifest(
                "local.http-personas",
                [
                    _mk_persona("png-fox", "PNG Fox", avatarAsset="avatars/fox.png"),
                    _mk_persona("webp-owl", "WebP Owl", avatarAsset="avatars/owl.webp"),
                    _mk_persona("jpeg-cat", "JPEG Cat", avatarAsset="avatars/cat.jpeg"),
                    _mk_persona("svg-trap", "SVG Trap", avatarAsset="avatars/trap.png"),
                    _mk_persona("emoji-only", "Emoji Only"),
                ],
            ),
            {
                "avatars/fox.png": PNG_BYTES,
                "avatars/owl.webp": WEBP_BYTES,
                "avatars/cat.jpeg": JPEG_BYTES,
                "avatars/trap.png": SVG_BYTES,
            },
        )

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _json(self, status, payload, extra_headers=None):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if pp.handle_get_plugin_personas(self, self.path):
                    return
                self._json(418, {"handled": False})

            def log_message(self, format, *args):  # noqa: A002
                pass

        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._thread.join(timeout=5)
        cls._tmp.cleanup()

    def _get(self, raw_path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.request("GET", raw_path)
            resp = conn.getresponse()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, headers, resp.read()
        finally:
            conn.close()

    def test_discovery_json_and_raster_avatar_security_headers(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pp, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            st, hdrs, body = self._get("/api/plugins/personas")
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["schema"], "wolfeden-plugin-personas.v1")
            by_id = {p["id"]: p for p in payload["personas"]}
            self.assertNotIn("svg-trap", by_id)
            self.assertIsNone(by_id["emoji-only"]["avatarUrl"])
            self.assertEqual(len(payload["errors"]), 1)
            self.assertEqual(payload["errors"][0]["code"], "PERSONA_AVATAR_MAGIC_MISMATCH")

            for pid, exp_ctype, exp_bytes in (
                ("png-fox", "image/png", PNG_BYTES),
                ("webp-owl", "image/webp", WEBP_BYTES),
                ("jpeg-cat", "image/jpeg", JPEG_BYTES),
            ):
                with self.subTest(persona=pid):
                    st2, h2, b2 = self._get(by_id[pid]["avatarUrl"])
                    self.assertEqual(st2, 200)
                    self.assertEqual(h2.get("content-type"), exp_ctype)
                    self.assertEqual(h2.get("x-content-type-options"), "nosniff")
                    self.assertEqual(h2.get("content-security-policy"), "default-src 'none'")
                    self.assertEqual(h2.get("cache-control"), "no-store")
                    self.assertEqual(b2, exp_bytes)

    def test_unknown_and_traversal_paths_return_404_and_other_paths_pass_through(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pp, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            for bad_path in (
                "/api/plugins/personas/local.http-personas/svg-trap/avatar",
                "/api/plugins/personas/local.http-personas/emoji-only/avatar",
                "/api/plugins/personas/local.http-personas/missing/avatar",
                "/api/plugins/personas/local.http-personas/%2e%2e/avatar",
                "/api/plugins/personas/local.http-personas/../../etc/passwd/avatar",
                "/api/plugins/personas/%2e%2e/png-fox/avatar",
            ):
                with self.subTest(path=bad_path):
                    st, hdrs, body = self._get(bad_path)
                    self.assertEqual(st, 404)
                    self.assertEqual(hdrs.get("cache-control"), "no-store")
                    self.assertFalse(json.loads(body.decode("utf-8"))["ok"])

            for other_path in ("/api/plugins/personas/extra", "/api/plugins/themes"):
                with self.subTest(path=other_path):
                    st, _hdrs, body = self._get(other_path)
                    self.assertEqual(st, 418)
                    self.assertEqual(json.loads(body.decode("utf-8")), {"handled": False})


class TestPluginSlotsWave2Client(unittest.TestCase):
    def test_wave2_registries_cockpit_composer_and_personas(self):
        script = r"""
const assert = require("assert");
const ps = require(process.argv[1]);

// Existing v1 slot contract untouched.
assert.strictEqual(ps.isSupportedSlot("cockpit.widget"), false);
assert.strictEqual(ps.isSupportedSlot("command.palette"), false);
assert.strictEqual(ps.isSupportedSlot("thread.card"), false);

// ------------------------------------------------------------------
// 1. PluginCockpitWidgets
// ------------------------------------------------------------------
const widgetA = {
  id: "gpu-vitals",
  pluginId: "local.ops-pack",
  pluginName: "Ops Pack",
  pluginVersion: "1.0.0",
  source: "user",
  title: "GPU Vitals",
  slot: "cockpit.widget",
  mode: "sandboxed-iframe",
  size: "md",
  priority: 20,
  refreshSec: 30,
  entryUrl: "/api/plugins/cockpit-widgets/local.ops-pack/gpu-vitals/entry",
};
const widgetB = {
  id: "disk-bar",
  pluginId: "local.ops-pack",
  title: "Disk Bar",
  size: "sm",
  priority: 10,
  entryUrl: "/api/plugins/cockpit-widgets/local.ops-pack/disk-bar/entry",
};

const wRes = ps.registerPluginCockpitWidgets([
  widgetA,
  widgetB,
  { ...widgetA, id: "bad-url", entryUrl: "https://evil.test/w.html" },
  { ...widgetA, id: "wrong-prefix", entryUrl: "/api/plugins/chat-cards/local.ops-pack/wrong-prefix/entry" },
  { ...widgetA, id: "trav-url", entryUrl: "/api/plugins/cockpit-widgets/local.ops-pack/../secret/entry" },
  { ...widgetA, id: "bad-size", size: "xl", entryUrl: "/api/plugins/cockpit-widgets/local.ops-pack/bad-size/entry" },
  { ...widgetA, id: "bad-refresh", refreshSec: 2, entryUrl: "/api/plugins/cockpit-widgets/local.ops-pack/bad-refresh/entry" },
  { ...widgetA, id: "bad-title", title: "<img src=x>", entryUrl: "/api/plugins/cockpit-widgets/local.ops-pack/bad-title/entry" },
  { ...widgetA }, // duplicate key
]);
assert.strictEqual(wRes.ok, true);
assert.strictEqual(wRes.registered.length, 2);
assert.strictEqual(wRes.rejected.length, 7);
assert.deepStrictEqual(
  ps.getRegisteredCockpitWidgets().map((w) => w.id),
  ["disk-bar", "gpu-vitals"]
);

// Mock DOM with forbidden innerHTML sink.
function makeEl(tag) {
  const attrs = {};
  const listeners = {};
  const children = [];
  const posted = [];
  const el = {
    tagName: tag.toUpperCase(),
    className: "",
    textContent: "",
    style: {},
    children,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    appendChild(child) { children.push(child); return child; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter((f) => f !== fn);
    },
    _emit(type, ev) { (listeners[type] || []).forEach((fn) => fn(ev)); },
    _posted: posted,
    contentWindow: {
      postMessage(msg, target) { posted.push({ msg, target }); },
    },
  };
  Object.defineProperty(el, "innerHTML", {
    set() { throw new Error("innerHTML sink forbidden"); },
    get() { return ""; },
  });
  return el;
}

const winListeners = {};
const themeTokens = { bg: "#101010", surface: "#181818", text: "#eeeeee", accent: "#e8863e", colorScheme: "dark" };
const mockWin = {
  WolfeDenThemes: { getReportThemeTokens() { return themeTokens; } },
  addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
  removeEventListener(type, fn) {
    if (!winListeners[type]) return;
    winListeners[type] = winListeners[type].filter((f) => f !== fn);
  },
  _dispatch(type, ev) { (winListeners[type] || []).forEach((fn) => fn(ev)); },
};
const mockDoc = {
  createElement: makeEl,
  documentElement: { getAttribute() { return "dark"; } },
};

const wEl = ps.renderPluginCockpitWidget("widget:local.ops-pack:gpu-vitals", {
  document: mockDoc,
  window: mockWin,
});
assert.ok(wEl);
assert.strictEqual(wEl.className, "wd-plugin-cockpit-widget");
const wIframe = wEl.children.find((c) => c.tagName === "IFRAME");
assert.ok(wIframe);
assert.strictEqual(wIframe.getAttribute("sandbox"), "allow-scripts");
assert.strictEqual(wIframe.getAttribute("sandbox").includes("allow-same-origin"), false);
assert.strictEqual(wIframe.getAttribute("referrerpolicy"), "no-referrer");
assert.strictEqual(wIframe.getAttribute("src"), "/api/plugins/cockpit-widgets/local.ops-pack/gpu-vitals/entry");

wIframe._emit("load", {});
assert.strictEqual(wIframe._posted.length, 1);
const wInit = wIframe._posted[0].msg;
assert.strictEqual(wInit.type, "wolfeden:cockpit-widget:init");
assert.strictEqual(wInit.protocol, "ui.bridge.v1");
assert.strictEqual(wInit.widgetId, "gpu-vitals");
assert.deepStrictEqual(wInit.theme, themeTokens);

// Spoofed source ignored; valid resize clamped [60, 1200].
mockWin._dispatch("message", { source: {}, data: { type: "wolfeden:cockpit-widget:resize", height: 500 } });
assert.strictEqual(wIframe.style.height, "260px");
mockWin._dispatch("message", { source: wIframe.contentWindow, data: { type: "wolfeden:cockpit-widget:resize", height: 10 } });
assert.strictEqual(wIframe.style.height, "60px");
mockWin._dispatch("message", { source: wIframe.contentWindow, data: { type: "wolfeden:cockpit-widget:resize", height: 9999 } });
assert.strictEqual(wIframe.style.height, "1200px");

// JSON-RPC theme.read works.
mockWin._dispatch("message", {
  source: wIframe.contentWindow,
  data: { jsonrpc: "2.0", protocol: "ui.bridge.v1", id: "t1", method: "theme.read", params: {} },
});
assert.deepStrictEqual(wIframe._posted[wIframe._posted.length - 1].msg.result.tokens, themeTokens);
wEl._wdCockpitWidgetDestroy();

// Unknown widget returns null.
assert.strictEqual(ps.renderPluginCockpitWidget("widget:local.ops-pack:missing", { document: mockDoc, window: mockWin }), null);

// ------------------------------------------------------------------
// 2. PluginComposerActions
// ------------------------------------------------------------------
const cRes = ps.registerPluginComposerActions([
  {
    id: "standup-note",
    pluginId: "local.writer-pack",
    label: "Standup Note",
    description: "Draft a short standup recap.",
    slashCommand: "/standup-note",
    placement: "both",
    kind: "prompt_template",
    promptTemplate: "Standup for {{name}}:\n\t{{input}}",
  },
  {
    id: "palette-rpc",
    pluginId: "local.writer-pack",
    label: "Sync Notes",
    slashCommand: "/sync-notes",
    placement: "palette",
    kind: "rpc",
    action: "rpc:notes.sync",
  },
  // Reserved slash commands must be blocked client-side.
  {
    id: "hijack-clear",
    pluginId: "local.evil-pack",
    label: "Hijack Clear",
    slashCommand: "/clear",
    kind: "prompt_template",
    promptTemplate: "nope",
  },
  {
    id: "hijack-plan",
    pluginId: "local.evil-pack",
    label: "Hijack Plan",
    slashCommand: "/plan",
    kind: "prompt_template",
    promptTemplate: "nope",
  },
  // prompt_template forbids action field.
  {
    id: "sneaky-action",
    pluginId: "local.evil-pack",
    label: "Sneaky",
    slashCommand: "/sneaky",
    kind: "prompt_template",
    promptTemplate: "hi",
    action: "rpc:bad.call",
  },
  // Duplicate slash command rejected.
  {
    id: "dup-slash",
    pluginId: "local.other-pack",
    label: "Dup",
    slashCommand: "/standup-note",
    kind: "prompt_template",
    promptTemplate: "dup",
  },
  // Bad HTML in label rejected.
  {
    id: "bad-label",
    pluginId: "local.evil-pack",
    label: "<script>alert(1)</script>",
    kind: "prompt_template",
    promptTemplate: "hi",
  },
]);
assert.strictEqual(cRes.ok, true);
assert.strictEqual(cRes.registered.length, 2);
assert.strictEqual(cRes.rejected.length, 5);
assert.strictEqual(ps.getRegisteredComposerActions().length, 2);
assert.strictEqual(ps.getRegisteredComposerActions({ placement: "composer" }).length, 1);
assert.strictEqual(ps.getRegisteredComposerActions({ placement: "palette" }).length, 2);

assert.strictEqual(ps.matchPluginSlashCommand("/clear"), null);
assert.strictEqual(ps.matchPluginSlashCommand("/plan foo"), null);
assert.strictEqual(ps.matchPluginSlashCommand("  /standup-note hi").id, "standup-note");
assert.strictEqual(ps.matchPluginSlashCommand("/sync-notes").kind, "rpc");

const rendered = ps.renderPluginPromptTemplate("/standup-note", {
  name: "Alex",
  input: "Shipped\x00 Wave 2C <b>plain</b>",
});
assert.strictEqual(rendered, "Standup for Alex:\n\tShipped Wave 2C <b>plain</b>");
assert.strictEqual(ps.renderPluginPromptTemplate("/sync-notes", "x"), null);
assert.strictEqual(ps.renderPluginPromptTemplate("/clear", "x"), null);

// ------------------------------------------------------------------
// 3. PluginPersonas
// ------------------------------------------------------------------
const pRes = ps.registerPluginPersonas([
  {
    id: "amber-fox",
    pluginId: "local.persona-pack",
    pluginName: "Persona Pack",
    pluginVersion: "1.0.0",
    source: "user",
    name: "Amber Fox",
    tagline: "Sharp reviewer",
    traits: ["calm", "direct"],
    accentColor: "#f59e0b",
    avatarEmoji: "🦊",
    avatarUrl: "/api/plugins/personas/local.persona-pack/amber-fox/avatar",
    promptStyle: "Be concise.",
  },
  {
    id: "no-avatar-owl",
    pluginId: "local.persona-pack",
    name: "No Avatar Owl",
    avatarUrl: null,
  },
  // Reserved persona IDs blocked client-side.
  ...ps.RESERVED_PERSONA_IDS.map((rid) => ({
    id: rid,
    pluginId: "local.evil-pack",
    name: "Fake " + rid,
  })),
  // Bad avatar URLs blocked.
  {
    id: "ext-avatar",
    pluginId: "local.evil-pack",
    name: "Ext Avatar",
    avatarUrl: "https://evil.test/a.png",
  },
  {
    id: "trav-avatar",
    pluginId: "local.evil-pack",
    name: "Trav Avatar",
    avatarUrl: "/api/plugins/personas/local.evil-pack/../secret/avatar",
  },
  {
    id: "mismatch-avatar",
    pluginId: "local.evil-pack",
    name: "Mismatch Avatar",
    avatarUrl: "/api/plugins/personas/local.other-pack/mismatch-avatar/avatar",
  },
  // Duplicate persona ID across plugins blocked.
  {
    id: "amber-fox",
    pluginId: "local.other-pack",
    name: "Other Fox",
  },
  // Bad traits/color/name blocked.
  {
    id: "bad-fields",
    pluginId: "local.evil-pack",
    name: "<b>Bad</b>",
    accentColor: "red",
  },
]);
assert.strictEqual(pRes.ok, true);
assert.strictEqual(pRes.registered.length, 2);
assert.strictEqual(pRes.rejected.length, ps.RESERVED_PERSONA_IDS.length + 5);
const gotPersonas = ps.getRegisteredPersonas();
assert.deepStrictEqual(gotPersonas.map((p) => p.id), ["amber-fox", "no-avatar-owl"]);
assert.strictEqual(gotPersonas[0].key, "persona:local.persona-pack:amber-fox");
assert.strictEqual(gotPersonas[0].avatarUrl, "/api/plugins/personas/local.persona-pack/amber-fox/avatar");
assert.strictEqual(gotPersonas[1].avatarUrl, null);

console.log("WAVE2_CLIENT_NODE_OK");
"""
        proc = subprocess.run(
            ["node", "-e", script, str(PLUGIN_SLOTS_JS)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("WAVE2_CLIENT_NODE_OK", proc.stdout)

    def test_plugin_slots_wave2_sections_have_no_inner_html(self):
        src = PLUGIN_SLOTS_JS.read_text(encoding="utf-8")
        marker = "Wave 2 Shared Safety Helpers"
        self.assertIn(marker, src)
        tail = src.split(marker, 1)[1]
        self.assertNotIn("innerHTML", tail)


if __name__ == "__main__":
    unittest.main()
