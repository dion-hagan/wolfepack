"""Hermetic tests for Desktop Tray & Mobile Companion Card plugins (Bead wp-3qi.15, Wave 3C).

Covers:
1. ``TestCompanionCardsDiscovery`` -- bundled + user dir discovery, frozen schema
   ``wolfeden-plugin-companion-cards.v1``, declarative ``open_path`` tray items,
   subprocess ``rpc`` tray items, sandboxed ``mobileCards``, deterministic
   ``(order, pluginId, id)`` and ``(priority, pluginId, id)`` ordering, user
   override for same ``pluginId``, missing/oversized/non-regular/symlink/escape
   entry HTML refusal, symlinked plugin directory & manifest refusal,
   ``MANIFEST_TOO_LARGE``, ``RecursionError`` isolation, path redaction, and the
   100-error cap.
2. ``TestLoadMobileCardEntryHtml`` -- valid load, invalid/traversal ids,
   unknown cards, non-UTF-8 and oversized entry rejection.
3. ``TestHandleGetPluginCompanionCards`` -- real ephemeral loopback HTTP handler
   verifying the JSON discovery endpoint, strict CSP3 entry HTML headers
   (``base-uri 'none'``, ``form-action 'none'``, ``nosniff``, ``no-store``),
   404 on unknown/traversal paths, and ``False`` pass-through for unrelated paths.
4. ``TestPluginSlotsWave3Client`` -- Node.js unit tests exercising all 3 Wave 3
   client registries in ``packages/wolfeden/js/plugin-slots.js``
   (``PluginComputeProviders``, ``PluginGuideExtensions``,
   ``PluginCompanionCards`` + sandboxed ``renderPluginMobileCard``) plus a
   zero-``innerHTML`` guard.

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

import plugin_companion_cards as pcc  # noqa: E402
import plugin_contracts as pc  # noqa: E402


def _mk_open_path_tray(
    item_id: str = "open-den",
    label: str = "Open Den",
    open_path: str = "/den",
    order: int = 100,
    **overrides,
) -> dict:
    item = {
        "id": item_id,
        "label": label,
        "actionKind": "open_path",
        "openPath": open_path,
        "order": order,
    }
    item.update(overrides)
    return item


def _mk_rpc_tray(
    item_id: str = "sync-now",
    label: str = "Sync Now",
    rpc_method: str = "rpc:den.sync",
    order: int = 50,
    **overrides,
) -> dict:
    item = {
        "id": item_id,
        "label": label,
        "actionKind": "rpc",
        "rpcMethod": rpc_method,
        "order": order,
    }
    item.update(overrides)
    return item


def _mk_mobile_card(
    card_id: str = "fleet-status",
    entry: str = "ui/fleet.html",
    title: str = "Fleet Status",
    priority: int = 100,
    refresh_sec: int = 30,
    **overrides,
) -> dict:
    card = {
        "id": card_id,
        "title": title,
        "entry": entry,
        "slot": "mobile.card",
        "priority": priority,
        "refreshSec": refresh_sec,
    }
    card.update(overrides)
    return card


def _mk_manifest(
    plugin_id: str = "local.companion-demo",
    *,
    runtime_kind: str = "subprocess_rpc",
    tray_items: list[dict] | None = None,
    mobile_cards: list[dict] | None = None,
    **overrides,
) -> dict:
    runtime: dict = {"kind": runtime_kind}
    if runtime_kind == "subprocess_rpc":
        runtime["entry"] = "worker.py"
    contributes: dict = {}
    if tray_items is not None:
        contributes["trayItems"] = tray_items
    if mobile_cards is not None:
        contributes["mobileCards"] = mobile_cards
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": "Companion Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": {"ui.companion_cards": "^1.0.0"},
        "runtime": runtime,
        "contributes": contributes,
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


class TestCompanionCardsDiscovery(unittest.TestCase):
    def test_bundled_and_user_discovery_frozen_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"

            # Declarative plugin with open_path tray item (no order -> default 100).
            _write_plugin(
                bundled,
                "local.decl-tray",
                _mk_manifest(
                    "local.decl-tray",
                    runtime_kind="declarative",
                    name="Decl Tray",
                    version="1.2.3",
                    tray_items=[
                        {
                            "id": "open_home",
                            "label": "Open Home",
                            "actionKind": "open_path",
                            "openPath": "/home",
                        }
                    ],
                ),
            )
            # Subprocess plugin with rpc tray item + mobile card (minimal optional fields).
            _write_plugin(
                user,
                "local.sub-companion",
                _mk_manifest(
                    "local.sub-companion",
                    name="Sub Companion",
                    version="0.2.0",
                    tray_items=[
                        _mk_rpc_tray("sync_now", "Sync Now", "rpc:den.sync", order=10),
                        _mk_open_path_tray("open-beads", "Beads", "/beads", order=20),
                    ],
                    mobile_cards=[
                        {
                            "id": "mini_card",
                            "title": "Mini Card",
                            "entry": "ui/mini.html",
                        }
                    ],
                ),
                {"ui/mini.html": "<div>mini</div>"},
            )
            # Unrelated plugin (neither trayItems nor mobileCards): silently ignored.
            _write_plugin(
                bundled,
                "local.other",
                {
                    "schema": pc.MANIFEST_SCHEMA,
                    "id": "local.other",
                    "name": "Other",
                    "version": "1.0.0",
                    "origin": "local",
                    "trustTier": "sandboxed_rpc",
                    "contracts": {"ui.themes": "^1.0.0"},
                    "runtime": {"kind": "declarative"},
                    "contributes": {},
                },
            )

            res = pcc.discover_companion_cards(bundled_dir=bundled, user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual(res["schema"], "wolfeden-plugin-companion-cards.v1")
        self.assertEqual(res["errors"], [])
        self.assertEqual(
            [(t["order"], t["pluginId"], t["id"]) for t in res["trayItems"]],
            [
                (10, "local.sub-companion", "sync_now"),
                (20, "local.sub-companion", "open-beads"),
                (100, "local.decl-tray", "open_home"),
            ],
        )
        self.assertEqual(
            res["trayItems"][0],
            {
                "id": "sync_now",
                "key": "tray:local.sub-companion:sync_now",
                "pluginId": "local.sub-companion",
                "pluginName": "Sub Companion",
                "pluginVersion": "0.2.0",
                "source": "user",
                "label": "Sync Now",
                "actionKind": "rpc",
                "order": 10,
                "openPath": None,
                "rpcMethod": "rpc:den.sync",
            },
        )
        self.assertEqual(
            res["trayItems"][2],
            {
                "id": "open_home",
                "key": "tray:local.decl-tray:open_home",
                "pluginId": "local.decl-tray",
                "pluginName": "Decl Tray",
                "pluginVersion": "1.2.3",
                "source": "bundled",
                "label": "Open Home",
                "actionKind": "open_path",
                "order": 100,
                "openPath": "/home",
                "rpcMethod": None,
            },
        )
        self.assertEqual(
            res["mobileCards"],
            [
                {
                    "id": "mini_card",
                    "key": "mobile-card:local.sub-companion:mini_card",
                    "pluginId": "local.sub-companion",
                    "pluginName": "Sub Companion",
                    "pluginVersion": "0.2.0",
                    "source": "user",
                    "title": "Mini Card",
                    "slot": "mobile.card",
                    "mode": "sandboxed-iframe",
                    "priority": 100,
                    "refreshSec": 60,
                    "entryUrl": "/api/plugins/companion-cards/local.sub-companion/mini_card/entry",
                }
            ],
        )

    def test_deterministic_sorting_and_user_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"

            _write_plugin(
                bundled,
                "local.same",
                _mk_manifest(
                    "local.same",
                    version="1.0.0",
                    tray_items=[_mk_open_path_tray("t-item", "Old", "/old", order=50)],
                    mobile_cards=[_mk_mobile_card("c-item", "ui/v1.html", priority=50)],
                ),
                {"ui/v1.html": "<p>v1</p>"},
            )
            _write_plugin(
                user,
                "local.same",
                _mk_manifest(
                    "local.same",
                    version="2.0.0",
                    tray_items=[_mk_open_path_tray("t-item", "New", "/new", order=5)],
                    mobile_cards=[_mk_mobile_card("c-item", "ui/v2.html", priority=5)],
                ),
                {"ui/v2.html": "<p>v2</p>"},
            )
            _write_plugin(
                bundled,
                "local.a-first",
                _mk_manifest(
                    "local.a-first",
                    tray_items=[_mk_open_path_tray("zeta", "Z", "/z", order=5)],
                    mobile_cards=[
                        _mk_mobile_card("zeta", "ui/z.html", priority=5),
                        _mk_mobile_card("alpha", "ui/a.html", priority=5),
                    ],
                ),
                {"ui/z.html": "<p>z</p>", "ui/a.html": "<p>a</p>"},
            )

            res = pcc.discover_companion_cards(bundled_dir=bundled, user_dir=user)
            html, err = pcc.load_mobile_card_entry_html(
                "local.same", "c-item", bundled_dir=bundled, user_dir=user
            )

        self.assertEqual(res["errors"], [])
        self.assertEqual(
            [(t["order"], t["pluginId"], t["id"]) for t in res["trayItems"]],
            [
                (5, "local.a-first", "zeta"),
                (5, "local.same", "t-item"),
            ],
        )
        self.assertEqual(res["trayItems"][1]["label"], "New")
        self.assertEqual(res["trayItems"][1]["source"], "user")
        self.assertEqual(
            [(c["priority"], c["pluginId"], c["id"]) for c in res["mobileCards"]],
            [
                (5, "local.a-first", "alpha"),
                (5, "local.a-first", "zeta"),
                (5, "local.same", "c-item"),
            ],
        )
        self.assertEqual(res["mobileCards"][2]["pluginVersion"], "2.0.0")
        self.assertIsNone(err)
        self.assertEqual(html, b"<p>v2</p>")

    def test_missing_oversized_and_non_regular_entry_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.entry-checks",
                _mk_manifest(
                    "local.entry-checks",
                    tray_items=[_mk_open_path_tray("still-here", "Still", "/still")],
                    mobile_cards=[
                        _mk_mobile_card("good-card", "ui/good.html"),
                        _mk_mobile_card("missing-card", "ui/missing.html"),
                        _mk_mobile_card("big-card", "ui/big.html"),
                        _mk_mobile_card("dir-card", "ui/fake.html"),
                    ],
                ),
                {
                    "ui/good.html": "<p>ok</p>",
                    "ui/big.html": b"x" * (256 * 1024 + 1),
                },
            )
            (user / "local.entry-checks" / "ui" / "fake.html").mkdir(parents=True)

            res = pcc.discover_companion_cards(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual([t["id"] for t in res["trayItems"]], ["still-here"])
        self.assertEqual([c["id"] for c in res["mobileCards"]], ["good-card"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("MOBILE_CARD_ENTRY_MISSING", codes)
        self.assertIn("MOBILE_CARD_ENTRY_TOO_LARGE", codes)
        self.assertIn("MOBILE_CARD_ENTRY_NOT_FILE", codes)

    def test_entry_symlink_and_resolve_escape_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            secret = base / "secret.html"
            secret.write_text("<p>secret</p>", encoding="utf-8")

            pdir = _write_plugin(
                user,
                "local.sym-entry",
                _mk_manifest(
                    "local.sym-entry",
                    mobile_cards=[_mk_mobile_card("sym-card", "ui/sym.html")],
                ),
                {},
            )
            link_path = pdir / "ui" / "sym.html"
            link_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                link_path.symlink_to(secret)
            except (OSError, NotImplementedError):
                orig_is_symlink = pathlib.Path.is_symlink

                def _fake_is_symlink(self_path):
                    if self_path == link_path:
                        return True
                    return orig_is_symlink(self_path)

                link_path.write_text("<p>placeholder</p>", encoding="utf-8")
                with mock.patch.object(pathlib.Path, "is_symlink", _fake_is_symlink):
                    res = pcc.discover_companion_cards(bundled_dir=base / "bundled", user_dir=user)
            else:
                res = pcc.discover_companion_cards(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual(res["mobileCards"], [])
        self.assertEqual([e["code"] for e in res["errors"]], ["MOBILE_CARD_ENTRY_SYMLINK"])

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            outside = base / "outside.html"
            outside.write_text("<p>escape</p>", encoding="utf-8")

            pdir = _write_plugin(
                user,
                "local.esc-entry",
                _mk_manifest(
                    "local.esc-entry",
                    mobile_cards=[_mk_mobile_card("esc-card", "ui/esc.html")],
                ),
                {"ui/esc.html": "<p>ok</p>"},
            )
            target = pdir / "ui" / "esc.html"
            orig_resolve = pathlib.Path.resolve

            def _fake_resolve(self_path, strict=False):
                if self_path == target:
                    return outside
                return orig_resolve(self_path, strict=strict)

            with mock.patch.object(pathlib.Path, "resolve", _fake_resolve):
                res_esc = pcc.discover_companion_cards(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual(res_esc["mobileCards"], [])
        self.assertEqual([e["code"] for e in res_esc["errors"]], ["MOBILE_CARD_ENTRY_ESCAPE"])

    def test_symlinked_plugin_dir_and_manifest_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            pdir = _write_plugin(
                user,
                "local.sym-dir",
                _mk_manifest(
                    "local.sym-dir",
                    tray_items=[_mk_open_path_tray("t1", "T1", "/t1")],
                ),
            )
            mdir = _write_plugin(
                user,
                "local.sym-manifest",
                _mk_manifest(
                    "local.sym-manifest",
                    tray_items=[_mk_open_path_tray("t2", "T2", "/t2")],
                ),
            )
            manifest_link = mdir / "plugin.json"
            orig_is_symlink = pathlib.Path.is_symlink

            def _fake_is_symlink(self_path):
                if self_path in (pdir, manifest_link):
                    return True
                return orig_is_symlink(self_path)

            with mock.patch.object(pathlib.Path, "is_symlink", _fake_is_symlink):
                res = pcc.discover_companion_cards(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual(res["trayItems"], [])
        err_by_id = {e["pluginId"]: e["code"] for e in res["errors"]}
        self.assertEqual(err_by_id["local.sym-dir"], "PLUGIN_SYMLINK_SKIPPED")
        self.assertEqual(err_by_id["local.sym-manifest"], "MANIFEST_SYMLINK_ESCAPE")

    def test_manifest_too_large_hostile_isolation_and_error_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"

            _write_plugin(
                user,
                "local.survivor",
                _mk_manifest(
                    "local.survivor",
                    tray_items=[_mk_open_path_tray("alive", "Alive", "/alive")],
                    mobile_cards=[_mk_mobile_card("alive-card", "ui/alive.html")],
                ),
                {"ui/alive.html": "<p>alive</p>"},
            )

            huge = user / "local.huge-manifest"
            huge.mkdir(parents=True)
            (huge / "plugin.json").write_bytes(b" " * (1_000_000 + 1))

            deep = user / "local.deep-json"
            deep.mkdir(parents=True)
            (deep / "plugin.json").write_text('{"a":' * 6000 + "1" + "}" * 6000, encoding="utf-8")

            bom = user / "local.bom-json"
            bom.mkdir(parents=True)
            (bom / "plugin.json").write_bytes(
                b"\xef\xbb\xbf" + json.dumps(_mk_manifest("local.bom-json")).encode("utf-8")
            )

            decl_rpc = user / "local.decl-rpc"
            decl_rpc.mkdir(parents=True)
            (decl_rpc / "plugin.json").write_text(
                json.dumps(
                    _mk_manifest(
                        "local.decl-rpc",
                        runtime_kind="declarative",
                        tray_items=[_mk_rpc_tray("bad-rpc", "Bad", "rpc:x.y")],
                    )
                ),
                encoding="utf-8",
            )

            read_err_manifest = _write_plugin(
                user,
                "local.read-err",
                _mk_manifest("local.read-err", tray_items=[_mk_open_path_tray("x", "X", "/x")]),
            ) / "plugin.json"

            rec_err_plugin = _write_plugin(
                user,
                "local.rec-validate",
                _mk_manifest("local.rec-validate", tray_items=[_mk_open_path_tray("r", "R", "/r")]),
            )

            orig_open = pathlib.Path.open
            orig_validate = pc.validate_manifest

            def _fake_open(self_path, *args, **kwargs):
                if self_path == read_err_manifest:
                    raise OSError(r"Denied C:\Users\SecretOwner\plugins\local.read-err\plugin.json")
                return orig_open(self_path, *args, **kwargs)

            def _fake_validate(data, **kwargs):
                if data.get("id") == "local.rec-validate":
                    raise RecursionError("boom")
                return orig_validate(data, **kwargs)

            with (
                mock.patch.object(pathlib.Path, "open", _fake_open),
                mock.patch.object(pc, "validate_manifest", _fake_validate),
            ):
                res = pcc.discover_companion_cards(bundled_dir=base / "bundled", user_dir=user)

            self.assertTrue(rec_err_plugin.exists())

        self.assertTrue(res["ok"])
        self.assertEqual([t["pluginId"] for t in res["trayItems"]], ["local.survivor"])
        self.assertEqual([c["pluginId"] for c in res["mobileCards"]], ["local.survivor"])
        err_by_id = {e["pluginId"]: e for e in res["errors"]}
        self.assertEqual(err_by_id["local.huge-manifest"]["code"], "MANIFEST_TOO_LARGE")
        self.assertEqual(err_by_id["local.deep-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.bom-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.decl-rpc"]["code"], "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED")
        self.assertEqual(err_by_id["local.read-err"]["code"], "MANIFEST_READ_ERROR")
        self.assertEqual(err_by_id["local.rec-validate"]["code"], "PLUGIN_VALIDATION_ERROR")
        for err in res["errors"]:
            self.assertNotIn("C:\\", err["message"])
            self.assertNotIn("SecretOwner", err["message"])
            self.assertNotIn(str(user), err["message"])

    def test_error_cap_at_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            for i in range(115):
                d = user / f"local.bad-{i:03d}"
                d.mkdir(parents=True)
                (d / "plugin.json").write_text("{not-json", encoding="utf-8")
            res = pcc.discover_companion_cards(bundled_dir=base / "bundled", user_dir=user)
        self.assertEqual(len(res["errors"]), 100)


class TestLoadMobileCardEntryHtml(unittest.TestCase):
    def test_load_valid_invalid_and_non_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.loader-demo",
                _mk_manifest(
                    "local.loader-demo",
                    mobile_cards=[
                        _mk_mobile_card("good-entry", "ui/good.html"),
                        _mk_mobile_card("bad-utf8", "ui/bad.html"),
                    ],
                ),
                {
                    "ui/good.html": "<!doctype html><div>hello mobile</div>",
                    "ui/bad.html": b"\xff\xfe\x00\x01",
                },
            )
            html, err = pcc.load_mobile_card_entry_html(
                "local.loader-demo", "good-entry", bundled_dir=base / "bundled", user_dir=user
            )
            self.assertEqual(html, b"<!doctype html><div>hello mobile</div>")
            self.assertIsNone(err)

            bad_html, bad_err = pcc.load_mobile_card_entry_html(
                "local.loader-demo", "bad-utf8", bundled_dir=base / "bundled", user_dir=user
            )
            self.assertIsNone(bad_html)
            self.assertIn("UTF-8", bad_err or "")

            for pid, cid in (
                ("../evil", "good-entry"),
                ("local.loader-demo", "../evil"),
                ("local.loader-demo", "%2e%2e"),
                ("local.loader-demo", "unknown-card"),
            ):
                got, reason = pcc.load_mobile_card_entry_html(
                    pid, cid, bundled_dir=base / "bundled", user_dir=user
                )
                self.assertIsNone(got)
                self.assertIsNotNone(reason)


class TestHandleGetPluginCompanionCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(cls._tmp.name)
        cls._bundled = base / "bundled"
        cls._user = base / "user"
        _write_plugin(
            cls._user,
            "local.http-demo",
            _mk_manifest(
                "local.http-demo",
                tray_items=[_mk_open_path_tray("den-tray", "Den", "/den", order=5)],
                mobile_cards=[_mk_mobile_card("hello-card", "ui/hello.html", title="Hello Card")],
            ),
            {"ui/hello.html": "<!doctype html><html><body>hi companion</body></html>"},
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
                if pcc.handle_get_plugin_companion_cards(self, self.path):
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

    def test_discovery_json_and_entry_csp3_headers(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pcc, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            status, headers, body = self._get("/api/plugins/companion-cards")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("cache-control"), "no-store")
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["schema"], "wolfeden-plugin-companion-cards.v1")
            self.assertEqual(len(payload["trayItems"]), 1)
            self.assertEqual(len(payload["mobileCards"]), 1)
            entry_url = payload["mobileCards"][0]["entryUrl"]

            st2, h2, b2 = self._get(entry_url)
            self.assertEqual(st2, 200)
            self.assertEqual(h2.get("content-type"), "text/html; charset=utf-8")
            self.assertEqual(h2.get("cache-control"), "no-store")
            self.assertEqual(h2.get("x-content-type-options"), "nosniff")
            self.assertEqual(
                h2.get("content-security-policy"),
                "default-src 'none'; base-uri 'none'; form-action 'none'; "
                "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "img-src data:; frame-ancestors 'self'",
            )
            self.assertEqual(b2, b"<!doctype html><html><body>hi companion</body></html>")

    def test_unknown_and_traversal_paths_return_404_and_other_paths_pass_through(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pcc, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            for bad_path in (
                "/api/plugins/companion-cards/local.http-demo/missing-card/entry",
                "/api/plugins/companion-cards/local.http-demo/%2e%2e/entry",
                "/api/plugins/companion-cards/local.http-demo/../../etc/passwd/entry",
                "/api/plugins/companion-cards/%2e%2e/hello-card/entry",
            ):
                with self.subTest(path=bad_path):
                    st, hdrs, body = self._get(bad_path)
                    self.assertEqual(st, 404)
                    self.assertEqual(hdrs.get("cache-control"), "no-store")
                    self.assertFalse(json.loads(body.decode("utf-8"))["ok"])

            for other_path in ("/api/plugins/companion-cards/extra", "/api/plugins/personas"):
                with self.subTest(path=other_path):
                    st, _hdrs, body = self._get(other_path)
                    self.assertEqual(st, 418)
                    self.assertEqual(json.loads(body.decode("utf-8")), {"handled": False})


class TestPluginSlotsWave3Client(unittest.TestCase):
    def test_wave3_client_registries_in_node(self):
        script = r"""
const assert = require("assert");
const slots = require(process.argv[1]);

// --- Wave 3A: PluginComputeProviders ---
assert.strictEqual(slots.COMPUTE_PROVIDERS_SCHEMA, "wolfeden-plugin-compute-providers.v1");
const badProvidersRes = slots.registerPluginComputeProviders("nope");
assert.strictEqual(badProvidersRes.ok, false);

const cpRes = slots.registerPluginComputeProviders([
  {
    id: "rtx_5090",
    pluginId: "local.compute",
    label: "RTX 5090 Local",
    transport: "http",
    baseUrlPolicy: "localhost_only",
    capabilities: ["build", "review"],
    maxConcurrency: 2,
    healthCheckRpc: "rpc:compute.health",
  },
  {
    id: "m4_pro",
    pluginId: "local.compute",
    label: "M4 Pro LAN",
    transport: "quic",
    capabilities: ["chat"],
    healthCheckRpc: "rpc:compute.ping",
  },
  // Rejections:
  { id: "rtx_5090", pluginId: "local.compute", label: "Dup", transport: "http", capabilities: ["build"], healthCheckRpc: "rpc:x" },
  { id: "bad_t", pluginId: "local.compute", label: "BadT", transport: "grpc", capabilities: ["build"], healthCheckRpc: "rpc:x" },
  { id: "bad_p", pluginId: "local.compute", label: "BadP", transport: "http", baseUrlPolicy: "public_any", capabilities: ["build"], healthCheckRpc: "rpc:x" },
  { id: "bad_c", pluginId: "local.compute", label: "BadC", transport: "http", capabilities: ["deploy"], healthCheckRpc: "rpc:x" },
  { id: "dup_c", pluginId: "local.compute", label: "DupC", transport: "http", capabilities: ["build", "build"], healthCheckRpc: "rpc:x" },
  { id: "bad_n", pluginId: "local.compute", label: "BadN", transport: "http", capabilities: ["build"], maxConcurrency: 99, healthCheckRpc: "rpc:x" },
  { id: "bad_rpc", pluginId: "local.compute", label: "BadRPC", transport: "http", capabilities: ["build"], healthCheckRpc: "http://127.0.0.1/h" },
  { id: "xss", pluginId: "local.compute", label: "<b>X</b>", transport: "http", capabilities: ["build"], healthCheckRpc: "rpc:x" },
]);
assert.strictEqual(cpRes.ok, true);
assert.strictEqual(cpRes.registered.length, 2);
assert.strictEqual(cpRes.rejected.length, 8);
assert.deepStrictEqual(slots.getRegisteredComputeProviders().map((p) => p.id), ["m4_pro", "rtx_5090"]);
assert.deepStrictEqual(slots.getRegisteredComputeProviders({ capability: "review" }).map((p) => p.id), ["rtx_5090"]);
assert.deepStrictEqual(slots.getRegisteredComputeProviders({ capability: "unknown" }), []);
assert.strictEqual(slots.getRegisteredComputeProviders()[0].baseUrlPolicy, "localhost_only");
assert.strictEqual(slots.getRegisteredComputeProviders()[0].maxConcurrency, 2);

// --- Wave 3B: PluginGuideExtensions ---
assert.strictEqual(slots.GUIDE_EXTENSIONS_SCHEMA, "wolfeden-plugin-guide-extensions.v1");
assert.strictEqual(slots.registerPluginGuideExtensions([]).ok, false);

const geRes = slots.registerPluginGuideExtensions({
  guideSections: [
    {
      id: "faq-items",
      pluginId: "local.docs",
      title: "FAQ Items",
      section: "faq",
      order: 20,
      markdown: "# FAQ\n\nAnswer here.\n",
    },
    {
      id: "beads-glossary",
      pluginId: "local.docs",
      title: "Beads Glossary",
      section: "glossary",
      order: 10,
      entryUrl: "/api/plugins/guide-extensions/local.docs/beads-glossary/entry",
    },
    // Rejections:
    { id: "no-body", pluginId: "local.docs", title: "Empty" },
    { id: "html-md", pluginId: "local.docs", title: "HTML", markdown: "<script>alert(1)</script>" },
    { id: "nul-md", pluginId: "local.docs", title: "NUL", markdown: "a\x00b" },
    { id: "bad-url", pluginId: "local.docs", title: "BadURL", entryUrl: "https://evil.example/x.md" },
    { id: "trav-url", pluginId: "local.docs", title: "TravURL", entryUrl: "/api/plugins/guide-extensions/local.docs/../x/entry" },
    { id: "bad-kind", pluginId: "local.docs", title: "BadKind", section: "wiki", markdown: "hi" },
  ],
  onboardingSteps: [
    {
      id: "open-board",
      pluginId: "local.docs",
      title: "Open board",
      description: "Check ready work.",
      order: 5,
      actionLabel: "Go",
      actionHref: "/beads#ready",
    },
    {
      id: "jump-faq",
      pluginId: "local.docs",
      title: "Jump FAQ",
      description: "Read FAQ.",
      order: 10,
      actionHref: "#faq-items",
    },
    // Unsafe actionHref rejections:
    { id: "js-href", pluginId: "local.docs", title: "Bad", description: "d", actionHref: "javascript:alert(1)" },
    { id: "data-href", pluginId: "local.docs", title: "Bad", description: "d", actionHref: "data:text/html,hi" },
    { id: "http-href", pluginId: "local.docs", title: "Bad", description: "d", actionHref: "https://evil.example/" },
    { id: "proto-href", pluginId: "local.docs", title: "Bad", description: "d", actionHref: "//evil.example/x" },
    { id: "trav-href", pluginId: "local.docs", title: "Bad", description: "d", actionHref: "/../secret" },
    { id: "enc-href", pluginId: "local.docs", title: "Bad", description: "d", actionHref: "/%2e%2e/secret" },
    { id: "bare-hash", pluginId: "local.docs", title: "Bad", description: "d", actionHref: "#" },
  ],
});
assert.strictEqual(geRes.ok, true);
assert.strictEqual(geRes.registeredSections.length, 2);
assert.strictEqual(geRes.rejectedSections.length, 6);
assert.strictEqual(geRes.registeredSteps.length, 2);
assert.strictEqual(geRes.rejectedSteps.length, 7);
assert.deepStrictEqual(slots.getRegisteredGuideSections().map((s) => s.id), ["beads-glossary", "faq-items"]);
assert.deepStrictEqual(slots.getRegisteredGuideSections({ section: "faq" }).map((s) => s.id), ["faq-items"]);
assert.deepStrictEqual(slots.getRegisteredGuideSections({ section: "bogus" }), []);
assert.deepStrictEqual(slots.getRegisteredOnboardingSteps().map((s) => s.id), ["open-board", "jump-faq"]);

// --- Wave 3C: PluginCompanionCards ---
assert.strictEqual(slots.COMPANION_CARDS_SCHEMA, "wolfeden-plugin-companion-cards.v1");
assert.strictEqual(slots.registerPluginCompanionCards("bad").ok, false);

const ccRes = slots.registerPluginCompanionCards({
  trayItems: [
    {
      id: "open-den",
      pluginId: "local.comp",
      label: "Den",
      actionKind: "open_path",
      order: 20,
      openPath: "/den",
    },
    {
      id: "sync-now",
      pluginId: "local.comp",
      label: "Sync",
      actionKind: "rpc",
      order: 5,
      rpcMethod: "rpc:den.sync",
    },
    // Rejections:
    { id: "frag-open", pluginId: "local.comp", label: "Frag", actionKind: "open_path", openPath: "#nope" },
    { id: "evil-open", pluginId: "local.comp", label: "Evil", actionKind: "open_path", openPath: "https://evil.example" },
    { id: "cross-open", pluginId: "local.comp", label: "Cross", actionKind: "open_path", openPath: "/den", rpcMethod: "rpc:x" },
    { id: "cross-rpc", pluginId: "local.comp", label: "CrossR", actionKind: "rpc", rpcMethod: "rpc:x", openPath: "/den" },
    { id: "bad-rpc", pluginId: "local.comp", label: "BadR", actionKind: "rpc", rpcMethod: "sh:whoami" },
  ],
  mobileCards: [
    {
      id: "fleet_card",
      pluginId: "local.comp",
      title: "Fleet",
      slot: "mobile.card",
      mode: "sandboxed-iframe",
      priority: 10,
      refreshSec: 30,
      entryUrl: "/api/plugins/companion-cards/local.comp/fleet_card/entry",
    },
    {
      id: "alpha-card",
      pluginId: "local.comp",
      title: "Alpha",
      priority: 5,
      entryUrl: "/api/plugins/companion-cards/local.comp/alpha-card/entry",
    },
    // Rejections:
    { id: "bad-prefix", pluginId: "local.comp", title: "Bad", entryUrl: "/api/plugins/cockpit-widgets/local.comp/bad-prefix/entry" },
    { id: "mismatch", pluginId: "local.comp", title: "Bad", entryUrl: "/api/plugins/companion-cards/local.other/mismatch/entry" },
    { id: "query", pluginId: "local.comp", title: "Bad", entryUrl: "/api/plugins/companion-cards/local.comp/query/entry?x=1" },
    { id: "bad-slot", pluginId: "local.comp", title: "Bad", slot: "cockpit.widget", entryUrl: "/api/plugins/companion-cards/local.comp/bad-slot/entry" },
    { id: "bad-mode", pluginId: "local.comp", title: "Bad", mode: "inline", entryUrl: "/api/plugins/companion-cards/local.comp/bad-mode/entry" },
  ],
});
assert.strictEqual(ccRes.ok, true);
assert.strictEqual(ccRes.registeredTrayItems.length, 2);
assert.strictEqual(ccRes.rejectedTrayItems.length, 5);
assert.strictEqual(ccRes.registeredMobileCards.length, 2);
assert.strictEqual(ccRes.rejectedMobileCards.length, 5);
assert.deepStrictEqual(slots.getRegisteredTrayItems().map((t) => t.id), ["sync-now", "open-den"]);
assert.deepStrictEqual(slots.getRegisteredMobileCards().map((c) => c.id), ["alpha-card", "fleet_card"]);

// Minimal DOM harness for renderPluginMobileCard
function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  const children = [];
  const posted = [];
  return {
    tagName: tag.toUpperCase(),
    className: "",
    textContent: "",
    style: {},
    children,
    attrs,
    contentWindow: tag === "iframe" ? { postMessage: (msg, origin) => posted.push({ msg, origin }) } : null,
    _posted: posted,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    appendChild(child) { children.push(child); return child; },
    addEventListener(evt, fn) { (listeners[evt] = listeners[evt] || []).push(fn); },
    removeEventListener(evt, fn) {
      if (!listeners[evt]) return;
      listeners[evt] = listeners[evt].filter((f) => f !== fn);
    },
    _listeners: listeners,
  };
}

const winListeners = {};
const fakeDoc = {
  createElement: mkEl,
  documentElement: { getAttribute: () => "dark" },
};
const themeTokens = { "--bg": "#111", "--surface": "#222", "--text": "#eee" };
const fakeWin = {
  WolfeDenThemes: { getReportThemeTokens: () => themeTokens },
  addEventListener(evt, fn) { (winListeners[evt] = winListeners[evt] || []).push(fn); },
  removeEventListener(evt, fn) {
    if (!winListeners[evt]) return;
    winListeners[evt] = winListeners[evt].filter((f) => f !== fn);
  },
};

assert.strictEqual(slots.renderPluginMobileCard("missing", { document: fakeDoc, window: fakeWin }), null);

const wrapper = slots.renderPluginMobileCard("fleet_card", { document: fakeDoc, window: fakeWin });
assert.ok(wrapper);
assert.strictEqual(wrapper.getAttribute("data-card-slot"), "mobile.card");
const header = wrapper.children[0];
const iframe = wrapper.children[1];
assert.strictEqual(header.textContent, "Fleet");
assert.strictEqual(iframe.getAttribute("sandbox"), "allow-scripts");
assert.strictEqual(iframe.getAttribute("referrerpolicy"), "no-referrer");
assert.strictEqual(iframe.getAttribute("src"), "/api/plugins/companion-cards/local.comp/fleet_card/entry");

// Ready handshake sends init message with WolfeDenThemes.getReportThemeTokens()
const onMsg = winListeners.message[0];
onMsg({ source: {}, data: { type: "wolfeden:mobile-card:ready" } });
assert.strictEqual(iframe._posted.length, 0, "untrusted source must be ignored");

onMsg({ source: iframe.contentWindow, data: { type: "wolfeden:mobile-card:ready" } });
assert.strictEqual(iframe._posted.length, 1);
assert.strictEqual(iframe._posted[0].msg.type, "wolfeden:mobile-card:init");
assert.strictEqual(iframe._posted[0].msg.protocol, "ui.bridge.v1");
assert.strictEqual(iframe._posted[0].msg.cardKey, "mobile-card:local.comp:fleet_card");
assert.deepStrictEqual(iframe._posted[0].msg.theme, themeTokens);

// Resize clamping (60..1200)
onMsg({ source: iframe.contentWindow, data: { type: "wolfeden:mobile-card:resize", height: 9999 } });
assert.strictEqual(iframe.style.height, "1200px");
onMsg({ source: iframe.contentWindow, data: { type: "wolfeden:mobile-card:resize", height: 10 } });
assert.strictEqual(iframe.style.height, "60px");

// JSON-RPC 2.0 theme.read + resize
onMsg({
  source: iframe.contentWindow,
  data: { jsonrpc: "2.0", protocol: "ui.bridge.v1", id: 7, method: "theme.read", params: {} },
});
assert.strictEqual(iframe._posted.length, 2);
assert.strictEqual(iframe._posted[1].msg.id, 7);
assert.deepStrictEqual(iframe._posted[1].msg.result.tokens, themeTokens);

onMsg({
  source: iframe.contentWindow,
  data: { jsonrpc: "2.0", protocol: "ui.bridge.v1", id: 8, method: "resize", params: { height: 420 } },
});
assert.strictEqual(iframe.style.height, "420px");
assert.deepStrictEqual(iframe._posted[2].msg.result, { height: 420 });

wrapper._wdMobileCardDestroy();
assert.strictEqual(winListeners.message.length, 0);

console.log("WAVE3_CLIENT_NODE_OK");
"""
        proc = subprocess.run(
            ["node", "-e", script, str(PLUGIN_SLOTS_JS)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("WAVE3_CLIENT_NODE_OK", proc.stdout)

    def test_plugin_slots_wave3_sections_have_no_inner_html(self):
        src = PLUGIN_SLOTS_JS.read_text(encoding="utf-8")
        marker = "Wave 3 Shared Safety Helpers"
        self.assertIn(marker, src)
        tail = src.split(marker, 1)[1]
        self.assertNotIn("innerHTML", tail)


if __name__ == "__main__":
    unittest.main()
