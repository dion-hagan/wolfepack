"""Hermetic tests for Health Cockpit widget plugins (Bead wp-3qi.14, Wave 2A).

Covers:
1. ``TestCockpitWidgetDiscovery`` -- bundled + user dir discovery, frozen schema
   ``wolfeden-plugin-cockpit-widgets.v1``, deterministic ``(priority, pluginId, id)``
   ordering, user override for same pluginId, missing/oversized/symlink-escaping
   entry HTML rejection, symlinked plugin-directory refusal, crash isolation
   (``RecursionError``, malformed/BOM JSON, ``OSError`` with host paths), and
   the 100-error cap.
2. ``TestLoadCockpitWidgetEntryHtml`` -- valid load, invalid/traversal ids,
   unknown widgets, non-UTF-8 and oversized entry rejection.
3. ``TestHandleGetPluginCockpitWidgets`` -- real ephemeral loopback HTTP handler
   verifying the JSON discovery endpoint, strict CSP entry HTML headers
   (``base-uri 'none'``, ``form-action 'none'``, ``nosniff``, ``no-store``),
   404 on unknown/traversal paths, and ``False`` return for unrelated paths.

100% hermetic: uses temp directories and an ephemeral loopback port.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import plugin_cockpit_widgets as pcw  # noqa: E402
import plugin_contracts as pc  # noqa: E402


def _mk_widget(
    widget_id: str = "gpu-vitals",
    entry: str = "ui/gpu-vitals.html",
    title: str = "GPU Vitals",
    size: str = "md",
    priority: int = 100,
    refresh_sec: int = 30,
    **overrides,
) -> dict:
    widget = {
        "id": widget_id,
        "slot": "cockpit.widget",
        "mode": "sandboxed-iframe",
        "entry": entry,
        "title": title,
        "size": size,
        "priority": priority,
        "refreshSec": refresh_sec,
    }
    widget.update(overrides)
    return widget


def _mk_manifest(
    plugin_id: str = "local.widget-demo",
    widgets: list[dict] | None = None,
    **overrides,
) -> dict:
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": "Widget Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": {"ui.cockpit_widgets": "^1.0.0"},
        "runtime": {"kind": "subprocess_rpc", "entry": "worker.py"},
        "contributes": {
            "cockpitWidgets": widgets if widgets is not None else [_mk_widget()],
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


class TestCockpitWidgetDiscovery(unittest.TestCase):
    def test_bundled_and_user_discovery_frozen_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.alpha-widgets",
                _mk_manifest(
                    "local.alpha-widgets",
                    [
                        _mk_widget(
                            "status-box",
                            "ui/status.html",
                            title="Status Box",
                            size="lg",
                            priority=10,
                            refresh_sec=30,
                        )
                    ],
                    name="Alpha Widgets",
                    version="1.2.3",
                ),
                {"ui/status.html": "<div>alpha</div>"},
            )
            minimal = {"id": "mini-stat", "title": "Mini Stat", "entry": "ui/mini.html"}
            _write_plugin(
                user,
                "local.beta-widgets",
                _mk_manifest(
                    "local.beta-widgets",
                    [minimal],
                    name="Beta Widgets",
                    version="0.1.0",
                ),
                {"ui/mini.html": "<div>beta</div>"},
            )

            res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual(res["schema"], "wolfeden-plugin-cockpit-widgets.v1")
        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["widgets"]), 2)
        # Lower priority value sorts first.
        self.assertEqual([w["id"] for w in res["widgets"]], ["status-box", "mini-stat"])

        alpha = res["widgets"][0]
        self.assertEqual(
            alpha,
            {
                "id": "status-box",
                "key": "widget:local.alpha-widgets:status-box",
                "pluginId": "local.alpha-widgets",
                "pluginName": "Alpha Widgets",
                "pluginVersion": "1.2.3",
                "source": "bundled",
                "title": "Status Box",
                "slot": "cockpit.widget",
                "mode": "sandboxed-iframe",
                "size": "lg",
                "priority": 10,
                "refreshSec": 30,
                "entryUrl": "/api/plugins/cockpit-widgets/local.alpha-widgets/status-box/entry",
            },
        )
        beta = res["widgets"][1]
        self.assertEqual(beta["source"], "user")
        self.assertEqual(beta["title"], "Mini Stat")
        self.assertEqual(beta["size"], "md")
        self.assertEqual(beta["priority"], 100)
        self.assertEqual(beta["refreshSec"], 60)
        self.assertEqual(beta["slot"], "cockpit.widget")
        self.assertEqual(beta["mode"], "sandboxed-iframe")
        self.assertEqual(
            beta["key"], "widget:local.beta-widgets:mini-stat"
        )
        self.assertEqual(
            beta["entryUrl"], "/api/plugins/cockpit-widgets/local.beta-widgets/mini-stat/entry"
        )

    def test_priority_ordering_is_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.a-first",
                _mk_manifest("local.a-first", [_mk_widget("top-cross", "ui/a.html", priority=5)]),
                {"ui/a.html": "<p>a</p>"},
            )
            _write_plugin(
                user,
                "local.sort-demo",
                _mk_manifest(
                    "local.sort-demo",
                    [
                        _mk_widget("zeta", "ui/z.html", priority=5),
                        _mk_widget("alpha-stat", "ui/al.html", priority=5),
                        _mk_widget("later", "ui/la.html", priority=20),
                    ],
                ),
                {
                    "ui/z.html": "<p>z</p>",
                    "ui/al.html": "<p>al</p>",
                    "ui/la.html": "<p>la</p>",
                },
            )

            res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["errors"], [])
        # (priority, pluginId, id): cross-plugin priority tie goes to the
        # lexicographically smaller pluginId; same-plugin ties go to the id.
        self.assertEqual(
            [(w["priority"], w["pluginId"], w["id"]) for w in res["widgets"]],
            [
                (5, "local.a-first", "top-cross"),
                (5, "local.sort-demo", "alpha-stat"),
                (5, "local.sort-demo", "zeta"),
                (20, "local.sort-demo", "later"),
            ],
        )

    def test_user_overrides_bundled_for_same_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.same-plugin",
                _mk_manifest(
                    "local.same-plugin",
                    [_mk_widget("widget-one", "ui/v1.html")],
                    version="1.0.0",
                ),
                {"ui/v1.html": "<p>v1</p>"},
            )
            _write_plugin(
                user,
                "local.same-plugin",
                _mk_manifest(
                    "local.same-plugin",
                    [_mk_widget("widget-one", "ui/v2.html")],
                    version="2.0.0",
                ),
                {"ui/v2.html": "<p>v2</p>"},
            )

            res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)
            html, err = pcw.load_cockpit_widget_entry_html(
                "local.same-plugin", "widget-one", bundled_dir=bundled, user_dir=user
            )

        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["widgets"]), 1)
        self.assertEqual(res["widgets"][0]["source"], "user")
        self.assertEqual(res["widgets"][0]["pluginVersion"], "2.0.0")
        self.assertIsNone(err)
        self.assertEqual(html, b"<p>v2</p>")

    def test_missing_oversized_and_non_regular_entry_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                user,
                "local.entry-checks",
                _mk_manifest(
                    "local.entry-checks",
                    [
                        _mk_widget("good-widget", "ui/good.html"),
                        _mk_widget("missing-widget", "ui/missing.html"),
                        _mk_widget("big-widget", "ui/big.html"),
                        _mk_widget("dir-widget", "ui/fake.html"),
                    ],
                ),
                {
                    "ui/good.html": "<p>ok</p>",
                    "ui/big.html": b"x" * (256 * 1024 + 1),
                },
            )
            (user / "local.entry-checks" / "ui" / "fake.html").mkdir(parents=True)

            res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)

        self.assertEqual([w["id"] for w in res["widgets"]], ["good-widget"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("COCKPIT_WIDGET_ENTRY_MISSING", codes)
        self.assertIn("COCKPIT_WIDGET_ENTRY_TOO_LARGE", codes)
        self.assertIn("COCKPIT_WIDGET_ENTRY_NOT_FILE", codes)

    def test_entry_symlink_and_escape_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            secret = base / "secret.html"
            secret.write_text("<p>secret</p>", encoding="utf-8")

            pdir = _write_plugin(
                user,
                "local.sym-entry",
                _mk_manifest("local.sym-entry", [_mk_widget("sym-widget", "ui/sym.html")]),
                {},
            )
            link_path = pdir / "ui" / "sym.html"
            link_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                link_path.symlink_to(secret)
            except (OSError, NotImplementedError):
                # Windows without Developer Mode / symlink privilege: simulate symlink refusal.
                orig_is_symlink = pathlib.Path.is_symlink

                def _fake_is_symlink(self_path):
                    if self_path == link_path:
                        return True
                    return orig_is_symlink(self_path)

                link_path.write_text("<p>placeholder</p>", encoding="utf-8")
                with mock.patch.object(pathlib.Path, "is_symlink", _fake_is_symlink):
                    res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)
            else:
                res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["widgets"], [])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["code"], "COCKPIT_WIDGET_ENTRY_SYMLINK")

    def test_entry_resolve_escape_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            outside = base / "outside.html"
            outside.write_text("<p>escape</p>", encoding="utf-8")

            pdir = _write_plugin(
                user,
                "local.escape-entry",
                _mk_manifest("local.escape-entry", [_mk_widget("esc-widget", "ui/esc.html")]),
                {"ui/esc.html": "<p>ok</p>"},
            )
            target = pdir / "ui" / "esc.html"
            orig_resolve = pathlib.Path.resolve

            def _fake_resolve(self_path, strict=False):
                if self_path == target:
                    return outside
                return orig_resolve(self_path, strict=strict)

            with mock.patch.object(pathlib.Path, "resolve", _fake_resolve):
                res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["widgets"], [])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["code"], "COCKPIT_WIDGET_ENTRY_ESCAPE")

    def test_symlinked_plugin_directory_refused(self):
        # is_symlink() must be checked BEFORE is_dir() (which follows links), so
        # a symlinked plugin directory is refused even though it looks like a dir.
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            pdir = _write_plugin(
                user,
                "local.sym-dir",
                _mk_manifest("local.sym-dir", [_mk_widget("sym-dir-widget", "ui/s.html")]),
                {"ui/s.html": "<p>ok</p>"},
            )
            orig_is_symlink = pathlib.Path.is_symlink

            def _fake_is_symlink(self_path):
                if self_path == pdir:
                    return True
                return orig_is_symlink(self_path)

            with mock.patch.object(pathlib.Path, "is_symlink", _fake_is_symlink):
                res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["widgets"], [])
        self.assertEqual([e["code"] for e in res["errors"]], ["PLUGIN_SYMLINK_SKIPPED"])

    def test_hostile_plugins_isolated_sanitized_and_error_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                user,
                "local.survivor",
                _mk_manifest("local.survivor", [_mk_widget("live-widget", "ui/live.html")]),
                {"ui/live.html": "<p>alive</p>"},
            )
            deep = user / "local.deep-json"
            deep.mkdir(parents=True)
            (deep / "plugin.json").write_text('{"a":' * 6000 + "1" + "}" * 6000, encoding="utf-8")

            bom = user / "local.bom-json"
            bom.mkdir(parents=True)
            (bom / "plugin.json").write_bytes(
                b"\xef\xbb\xbf" + json.dumps(_mk_manifest("local.bom-json")).encode("utf-8")
            )

            decl = user / "local.decl-widget"
            decl.mkdir(parents=True)
            decl_manifest = _mk_manifest(
                "local.decl-widget",
                [_mk_widget("decl-w", "ui/w.html")],
                runtime={"kind": "declarative"},
            )
            (decl / "plugin.json").write_text(json.dumps(decl_manifest), encoding="utf-8")

            read_err = user / "local.read-err"
            read_err_manifest = _write_plugin(
                user,
                "local.read-err",
                _mk_manifest("local.read-err", [_mk_widget("err-w", "ui/w.html")]),
                {"ui/w.html": "<p>nope</p>"},
            ) / "plugin.json"

            orig_open = pathlib.Path.open

            def _fake_open(self_path, *args, **kwargs):
                if self_path == read_err_manifest:
                    raise OSError(r"Denied C:\Users\SecretOwner\plugins\local.read-err\plugin.json")
                return orig_open(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "open", _fake_open):
                res = pcw.discover_cockpit_widgets(bundled_dir=bundled, user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual([w["pluginId"] for w in res["widgets"]], ["local.survivor"])
        err_by_id = {e["pluginId"]: e for e in res["errors"]}
        self.assertEqual(err_by_id["local.deep-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.bom-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.decl-widget"]["code"], "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED")
        self.assertEqual(err_by_id["local.read-err"]["code"], "MANIFEST_READ_ERROR")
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
            res = pcw.discover_cockpit_widgets(bundled_dir=base / "bundled", user_dir=user)
        self.assertEqual(len(res["errors"]), 100)


class TestLoadCockpitWidgetEntryHtml(unittest.TestCase):
    def test_load_valid_invalid_and_non_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.loader-demo",
                _mk_manifest(
                    "local.loader-demo",
                    [
                        _mk_widget("good-entry", "ui/good.html"),
                        _mk_widget("bad-utf8", "ui/bad.html"),
                    ],
                ),
                {
                    "ui/good.html": "<!doctype html><div>hello</div>",
                    "ui/bad.html": b"\xff\xfe\x00\x01",
                },
            )
            html, err = pcw.load_cockpit_widget_entry_html(
                "local.loader-demo", "good-entry", bundled_dir=base / "bundled", user_dir=user
            )
            self.assertEqual(html, b"<!doctype html><div>hello</div>")
            self.assertIsNone(err)

            bad_html, bad_err = pcw.load_cockpit_widget_entry_html(
                "local.loader-demo", "bad-utf8", bundled_dir=base / "bundled", user_dir=user
            )
            self.assertIsNone(bad_html)
            self.assertIn("UTF-8", bad_err or "")

            for pid, wid in (
                ("../evil", "good-entry"),
                ("local.loader-demo", "../evil"),
                ("local.loader-demo", "%2e%2e"),
                ("local.loader-demo", "unknown-widget"),
            ):
                got, reason = pcw.load_cockpit_widget_entry_html(
                    pid, wid, bundled_dir=base / "bundled", user_dir=user
                )
                self.assertIsNone(got)
                self.assertIsNotNone(reason)


class TestHandleGetPluginCockpitWidgets(unittest.TestCase):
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
                [_mk_widget("hello-widget", "ui/hello.html", title="Hello Widget")],
            ),
            {"ui/hello.html": "<!doctype html><html><body>hi</body></html>"},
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
                if pcw.handle_get_plugin_cockpit_widgets(self, self.path):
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

    def test_discovery_json_and_entry_csp_headers(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pcw, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            status, headers, body = self._get("/api/plugins/cockpit-widgets")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("cache-control"), "no-store")
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["schema"], "wolfeden-plugin-cockpit-widgets.v1")
            self.assertEqual(len(payload["widgets"]), 1)
            entry_url = payload["widgets"][0]["entryUrl"]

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
            self.assertEqual(b2, b"<!doctype html><html><body>hi</body></html>")

    def test_unknown_and_traversal_paths_return_404_and_other_paths_pass_through(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pcw, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            for bad_path in (
                "/api/plugins/cockpit-widgets/local.http-demo/missing-widget/entry",
                "/api/plugins/cockpit-widgets/local.http-demo/%2e%2e/entry",
                "/api/plugins/cockpit-widgets/local.http-demo/../../etc/passwd/entry",
                "/api/plugins/cockpit-widgets/%2e%2e/hello-widget/entry",
            ):
                with self.subTest(path=bad_path):
                    st, hdrs, body = self._get(bad_path)
                    self.assertEqual(st, 404)
                    self.assertEqual(hdrs.get("cache-control"), "no-store")
                    self.assertFalse(json.loads(body.decode("utf-8"))["ok"])

            for other_path in ("/api/plugins/cockpit-widgets/extra", "/api/plugins/themes"):
                with self.subTest(path=other_path):
                    st, _hdrs, body = self._get(other_path)
                    self.assertEqual(st, 418)
                    self.assertEqual(json.loads(body.decode("utf-8")), {"handled": False})


if __name__ == "__main__":
    unittest.main()