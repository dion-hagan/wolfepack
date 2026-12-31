"""Hermetic tests for Custom Chat Cards plugins (Bead wp-3qi.10, Wave 1A).

Covers:
1. ``TestChatCardDiscovery`` -- bundled + user dir discovery, frozen schema
   ``wolfeden-plugin-chat-cards.v1``, user override for same pluginId,
   cross-plugin fence collision refusal (``DUPLICATE_CHAT_CARD_FENCE``),
   missing/oversized/symlink-escaping entry HTML rejection, crash isolation
   (``RecursionError``, malformed/BOM JSON, ``OSError`` with host paths),
   and 100-error cap.
2. ``TestLoadChatCardEntryHtml`` -- valid load, invalid/traversal ids,
   unknown cards, non-UTF-8 and oversized entry rejection.
3. ``TestHandleGetPluginChatCards`` -- real ephemeral loopback HTTP handler
   verifying JSON discovery endpoint, strict CSP entry HTML headers, 404 on
   unknown/traversal paths, and ``False`` return for unrelated paths.
4. ``TestPluginSlotsChatCardClient`` -- Node.js unit tests verifying
   ``plugin-slots.js`` chat-card exports, validation, reserved-fence refusal,
   ``renderPluginChatCard`` sandbox attributes, zero ``innerHTML`` usage,
   ``ui.bridge@1`` init + theme token payload, bounded resize clamping,
   source validation, and no regression to ``isSupportedSlot("thread.card")``.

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

import plugin_chat_cards as pcc  # noqa: E402
import plugin_contracts as pc  # noqa: E402


def _mk_card(
    card_id: str = "deploy-summary",
    fence: str = "deploy-card",
    entry: str = "ui/deploy.html",
    **overrides,
) -> dict:
    card = {
        "id": card_id,
        "fence": fence,
        "slot": "thread.card",
        "mode": "sandboxed-iframe",
        "entry": entry,
        "title": "Deploy Summary",
        "maxHeightPx": 320,
    }
    card.update(overrides)
    return card


def _mk_manifest(
    plugin_id: str = "local.card-demo",
    cards: list[dict] | None = None,
    **overrides,
) -> dict:
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": "Card Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": {"ui.chat_cards": "^1.0.0"},
        "runtime": {"kind": "subprocess_rpc", "entry": "worker.py"},
        "contributes": {
            "chatCards": cards if cards is not None else [_mk_card()],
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


class TestChatCardDiscovery(unittest.TestCase):
    def test_bundled_and_user_discovery_frozen_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.alpha-cards",
                _mk_manifest(
                    "local.alpha-cards",
                    [_mk_card("status-box", "status-box", "ui/status.html", title="Status Box", maxHeightPx=400)],
                    name="Alpha Cards",
                    version="1.2.3",
                ),
                {"ui/status.html": "<div>alpha</div>"},
            )
            minimal = {"id": "mini-box", "fence": "mini-box", "entry": "ui/mini.html"}
            _write_plugin(
                user,
                "local.beta-cards",
                _mk_manifest("local.beta-cards", [minimal], name="Beta Cards", version="0.1.0"),
                {"ui/mini.html": "<div>beta</div>"},
            )

            res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual(res["schema"], "wolfeden-plugin-chat-cards.v1")
        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["cards"]), 2)
        by_fence = {c["fence"]: c for c in res["cards"]}

        alpha = by_fence["status-box"]
        self.assertEqual(
            alpha,
            {
                "id": "status-box",
                "pluginId": "local.alpha-cards",
                "pluginName": "Alpha Cards",
                "pluginVersion": "1.2.3",
                "source": "bundled",
                "fence": "status-box",
                "slot": "thread.card",
                "mode": "sandboxed-iframe",
                "title": "Status Box",
                "maxHeightPx": 400,
                "entryUrl": "/api/plugins/chat-cards/local.alpha-cards/status-box/entry",
            },
        )
        beta = by_fence["mini-box"]
        self.assertEqual(beta["source"], "user")
        self.assertEqual(beta["title"], "mini-box")
        self.assertEqual(beta["maxHeightPx"], 480)
        self.assertEqual(beta["slot"], "thread.card")
        self.assertEqual(beta["mode"], "sandboxed-iframe")
        self.assertEqual(beta["entryUrl"], "/api/plugins/chat-cards/local.beta-cards/mini-box/entry")

    def test_user_overrides_bundled_for_same_plugin_without_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.same-plugin",
                _mk_manifest("local.same-plugin", [_mk_card("card-one", "shared-one", "ui/v1.html")], version="1.0.0"),
                {"ui/v1.html": "<p>v1</p>"},
            )
            _write_plugin(
                user,
                "local.same-plugin",
                _mk_manifest("local.same-plugin", [_mk_card("card-one", "shared-one", "ui/v2.html")], version="2.0.0"),
                {"ui/v2.html": "<p>v2</p>"},
            )

            res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)
            html, err = pcc.load_chat_card_entry_html(
                "local.same-plugin", "card-one", bundled_dir=bundled, user_dir=user
            )

        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["cards"]), 1)
        self.assertEqual(res["cards"][0]["source"], "user")
        self.assertEqual(res["cards"][0]["pluginVersion"], "2.0.0")
        self.assertIsNone(err)
        self.assertEqual(html, b"<p>v2</p>")

    def test_cross_plugin_fence_collision_keeps_first_winner(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.first-owner",
                _mk_manifest("local.first-owner", [_mk_card("card-a", "collide-card", "ui/a.html")]),
                {"ui/a.html": "<p>first</p>"},
            )
            _write_plugin(
                user,
                "local.second-claimer",
                _mk_manifest("local.second-claimer", [_mk_card("card-b", "collide-card", "ui/b.html")]),
                {"ui/b.html": "<p>second</p>"},
            )

            res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)
            winner_html, winner_err = pcc.load_chat_card_entry_html(
                "local.first-owner", "card-a", bundled_dir=bundled, user_dir=user
            )
            loser_html, loser_err = pcc.load_chat_card_entry_html(
                "local.second-claimer", "card-b", bundled_dir=bundled, user_dir=user
            )

        self.assertEqual(len(res["cards"]), 1)
        self.assertEqual(res["cards"][0]["pluginId"], "local.first-owner")
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["code"], "DUPLICATE_CHAT_CARD_FENCE")
        self.assertEqual(res["errors"][0]["pluginId"], "local.second-claimer")
        self.assertEqual(winner_html, b"<p>first</p>")
        self.assertIsNone(winner_err)
        self.assertIsNone(loser_html)
        self.assertIsNotNone(loser_err)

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
                        _mk_card("good-card", "good-card", "ui/good.html"),
                        _mk_card("missing-card", "missing-card", "ui/missing.html"),
                        _mk_card("big-card", "big-card", "ui/big.html"),
                        _mk_card("dir-card", "dir-card", "ui/fake.html"),
                    ],
                ),
                {
                    "ui/good.html": "<p>ok</p>",
                    "ui/big.html": b"x" * (256 * 1024 + 1),
                },
            )
            (user / "local.entry-checks" / "ui" / "fake.html").mkdir(parents=True)

            res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)

        self.assertEqual([c["id"] for c in res["cards"]], ["good-card"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("CHAT_CARD_ENTRY_MISSING", codes)
        self.assertIn("CHAT_CARD_ENTRY_TOO_LARGE", codes)
        self.assertIn("CHAT_CARD_ENTRY_NOT_FILE", codes)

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
                _mk_manifest("local.sym-entry", [_mk_card("sym-card", "sym-card", "ui/sym.html")]),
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
                    res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)
            else:
                res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["cards"], [])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["code"], "CHAT_CARD_ENTRY_SYMLINK")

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
                _mk_manifest("local.escape-entry", [_mk_card("esc-card", "esc-card", "ui/esc.html")]),
                {"ui/esc.html": "<p>ok</p>"},
            )
            target = pdir / "ui" / "esc.html"
            orig_resolve = pathlib.Path.resolve

            def _fake_resolve(self_path, strict=False):
                if self_path == target:
                    return outside
                return orig_resolve(self_path, strict=strict)

            with mock.patch.object(pathlib.Path, "resolve", _fake_resolve):
                res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["cards"], [])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["code"], "CHAT_CARD_ENTRY_ESCAPE")

    def test_hostile_plugins_isolated_sanitized_and_error_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                user,
                "local.survivor",
                _mk_manifest("local.survivor", [_mk_card("live-card", "live-card", "ui/live.html")]),
                {"ui/live.html": "<p>alive</p>"},
            )
            deep = user / "local.deep-json"
            deep.mkdir(parents=True)
            (deep / "plugin.json").write_text('{"a":' * 6000 + "1" + "}" * 6000, encoding="utf-8")

            bom = user / "local.bom-json"
            bom.mkdir(parents=True)
            (bom / "plugin.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(_mk_manifest("local.bom-json")).encode("utf-8"))

            decl = user / "local.decl-card"
            decl.mkdir(parents=True)
            decl_manifest = _mk_manifest(
                "local.decl-card",
                [_mk_card("decl-c", "decl-c", "ui/c.html")],
                runtime={"kind": "declarative"},
            )
            (decl / "plugin.json").write_text(json.dumps(decl_manifest), encoding="utf-8")

            read_err = user / "local.read-err"
            read_err_manifest = _write_plugin(
                user,
                "local.read-err",
                _mk_manifest("local.read-err", [_mk_card("err-c", "err-c", "ui/c.html")]),
                {"ui/c.html": "<p>nope</p>"},
            ) / "plugin.json"

            orig_open = pathlib.Path.open

            def _fake_open(self_path, *args, **kwargs):
                if self_path == read_err_manifest:
                    raise OSError(r"Denied C:\Users\SecretOwner\plugins\local.read-err\plugin.json")
                return orig_open(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "open", _fake_open):
                res = pcc.discover_chat_cards(bundled_dir=bundled, user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual([c["pluginId"] for c in res["cards"]], ["local.survivor"])
        err_by_id = {e["pluginId"]: e for e in res["errors"]}
        self.assertEqual(err_by_id["local.deep-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.bom-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.decl-card"]["code"], "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED")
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
            res = pcc.discover_chat_cards(bundled_dir=base / "bundled", user_dir=user)
        self.assertEqual(len(res["errors"]), 100)


class TestLoadChatCardEntryHtml(unittest.TestCase):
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
                        _mk_card("good-entry", "good-entry", "ui/good.html"),
                        _mk_card("bad-utf8", "bad-utf8", "ui/bad.html"),
                    ],
                ),
                {
                    "ui/good.html": "<!doctype html><div>hello</div>",
                    "ui/bad.html": b"\xff\xfe\x00\x01",
                },
            )
            html, err = pcc.load_chat_card_entry_html(
                "local.loader-demo", "good-entry", bundled_dir=base / "bundled", user_dir=user
            )
            self.assertEqual(html, b"<!doctype html><div>hello</div>")
            self.assertIsNone(err)

            bad_html, bad_err = pcc.load_chat_card_entry_html(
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
                got, reason = pcc.load_chat_card_entry_html(
                    pid, cid, bundled_dir=base / "bundled", user_dir=user
                )
                self.assertIsNone(got)
                self.assertIsNotNone(reason)


class TestHandleGetPluginChatCards(unittest.TestCase):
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
                [_mk_card("hello-card", "hello-card", "ui/hello.html", title="Hello Card")],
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
                if pcc.handle_get_plugin_chat_cards(self, self.path):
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
            mock.patch.object(pcc, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            status, headers, body = self._get("/api/plugins/chat-cards")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("cache-control"), "no-store")
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["schema"], "wolfeden-plugin-chat-cards.v1")
            self.assertEqual(len(payload["cards"]), 1)
            entry_url = payload["cards"][0]["entryUrl"]

            st2, h2, b2 = self._get(entry_url)
            self.assertEqual(st2, 200)
            self.assertEqual(h2.get("content-type"), "text/html; charset=utf-8")
            self.assertEqual(h2.get("cache-control"), "no-store")
            self.assertEqual(h2.get("x-content-type-options"), "nosniff")
            self.assertEqual(
                h2.get("content-security-policy"),
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'",
            )
            self.assertEqual(b2, b"<!doctype html><html><body>hi</body></html>")

    def test_unknown_and_traversal_paths_return_404_and_other_paths_pass_through(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pcc, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            for bad_path in (
                "/api/plugins/chat-cards/local.http-demo/missing-card/entry",
                "/api/plugins/chat-cards/local.http-demo/%2e%2e/entry",
                "/api/plugins/chat-cards/local.http-demo/../../etc/passwd/entry",
                "/api/plugins/chat-cards/%2e%2e/hello-card/entry",
            ):
                with self.subTest(path=bad_path):
                    st, hdrs, body = self._get(bad_path)
                    self.assertEqual(st, 404)
                    self.assertEqual(hdrs.get("cache-control"), "no-store")
                    self.assertFalse(json.loads(body.decode("utf-8"))["ok"])

            for other_path in ("/api/plugins/chat-cards/extra", "/api/plugins/themes"):
                with self.subTest(path=other_path):
                    st, _hdrs, body = self._get(other_path)
                    self.assertEqual(st, 418)
                    self.assertEqual(json.loads(body.decode("utf-8")), {"handled": False})


class TestPluginSlotsChatCardClient(unittest.TestCase):
    def test_chat_card_client_registry_render_and_bridge(self):
        script = r"""
const assert = require("assert");
const ps = require(process.argv[1]);

// Existing v1 slot contract untouched.
assert.strictEqual(ps.isSupportedSlot("thread.card"), false);

const validA = {
  id: "deploy-box",
  pluginId: "local.deploy-viz",
  pluginName: "Deploy Viz",
  pluginVersion: "1.0.0",
  source: "user",
  fence: "deploy-box",
  slot: "thread.card",
  mode: "sandboxed-iframe",
  title: "Deploy Box",
  maxHeightPx: 400,
  entryUrl: "/api/plugins/chat-cards/local.deploy-viz/deploy-box/entry",
};

const regRes = ps.registerPluginChatCards([
  validA,
  { ...validA, id: "evil-html", fence: "html", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/evil-html/entry" },
  { ...validA, id: "evil-mermaid", fence: "mermaid", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/evil-mermaid/entry" },
  { ...validA, id: "evil-dispatch", fence: "dispatch-card", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/evil-dispatch/entry" },
  { ...validA, id: "evil-action", fence: "action-card", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/evil-action/entry" },
  { ...validA, id: "evil-decision", fence: "decision-card", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/evil-decision/entry" },
  { ...validA, id: "evil-svg", fence: "svg", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/evil-svg/entry" },
  { ...validA, id: "bad-url", fence: "bad-url", entryUrl: "https://evil.test/card.html" },
  { ...validA, id: "trav-url", fence: "trav-url", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/../secret/entry" },
  { ...validA, id: "bad-fence", fence: "Bad_Fence!", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/bad-fence/entry" },
  { ...validA, id: "dup-box", pluginId: "local.other-viz", fence: "deploy-box", entryUrl: "/api/plugins/chat-cards/local.other-viz/dup-box/entry" },
]);

assert.strictEqual(regRes.ok, true);
assert.strictEqual(regRes.registered.length, 1);
assert.strictEqual(regRes.rejected.length, 10);
assert.strictEqual(ps.getRegisteredChatCards().length, 1);
assert.strictEqual(ps.matchChatCardFence("deploy-box").pluginId, "local.deploy-viz");
assert.strictEqual(ps.matchChatCardFence("html"), null);
assert.strictEqual(ps.matchChatCardFence("HTML"), null);
assert.strictEqual(ps.matchChatCardFence("missing-fence"), null);

// Minimal mock DOM with NO innerHTML sink.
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
    set() { throw new Error("innerHTML sink is forbidden in renderPluginChatCard"); },
    get() { return ""; },
  });
  return el;
}

const winListeners = {};
const themeTokens = { bg: "#101010", surface: "#181818", text: "#eeeeee", accent: "#e8863e", colorScheme: "dark" };
const mockWin = {
  WolfeDenThemes: {
    getReportThemeTokens() { return themeTokens; },
  },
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

// Render with default entryUrl src.
const cardEl = ps.renderPluginChatCard("deploy-box", "{\"ok\":true}", { document: mockDoc, window: mockWin });
assert.ok(cardEl);
assert.strictEqual(cardEl.className, "wd-plugin-chat-card");
assert.strictEqual(cardEl.getAttribute("data-plugin-id"), "local.deploy-viz");
assert.strictEqual(cardEl.getAttribute("data-card-fence"), "deploy-box");
const iframe = cardEl.children.find((c) => c.tagName === "IFRAME");
assert.ok(iframe);
assert.strictEqual(iframe.getAttribute("sandbox"), "allow-scripts");
assert.strictEqual(iframe.getAttribute("sandbox").includes("allow-same-origin"), false);
assert.strictEqual(iframe.getAttribute("referrerpolicy"), "no-referrer");
assert.strictEqual(iframe.getAttribute("loading"), "lazy");
assert.strictEqual(iframe.getAttribute("src"), "/api/plugins/chat-cards/local.deploy-viz/deploy-box/entry");

// Trigger iframe load -> sends init handshake with theme tokens.
iframe._emit("load", {});
assert.strictEqual(iframe._posted.length, 1);
const initMsg = iframe._posted[0].msg;
assert.strictEqual(initMsg.type, "wolfeden:chat-card:init");
assert.strictEqual(initMsg.bridgeVersion, "1.0.0");
assert.strictEqual(initMsg.protocol, "ui.bridge.v1");
assert.strictEqual(initMsg.fence, "deploy-box");
assert.strictEqual(initMsg.payload, "{\"ok\":true}");
assert.deepStrictEqual(initMsg.theme, themeTokens);

// Spoofed source is ignored.
mockWin._dispatch("message", { source: {}, data: { type: "wolfeden:chat-card:resize", height: 350 } });
assert.strictEqual(iframe.style.height, "200px");

// Bounded resize clamping: min 60, max maxHeightPx (400).
mockWin._dispatch("message", { source: iframe.contentWindow, data: { type: "wolfeden:chat-card:resize", height: 10 } });
assert.strictEqual(iframe.style.height, "60px");
mockWin._dispatch("message", { source: iframe.contentWindow, data: { type: "wolfeden:chat-card:resize", height: 9999 } });
assert.strictEqual(iframe.style.height, "400px");

// JSON-RPC ui.bridge.v1 resize & ready handshake.
mockWin._dispatch("message", {
  source: iframe.contentWindow,
  data: { jsonrpc: "2.0", protocol: "ui.bridge.v1", id: "r1", method: "resize", params: { height: 280 } },
});
assert.strictEqual(iframe.style.height, "280px");
assert.strictEqual(iframe._posted[iframe._posted.length - 1].msg.result.height, 280);

mockWin._dispatch("message", { source: iframe.contentWindow, data: { type: "wolfeden:chat-card:ready" } });
assert.strictEqual(iframe._posted[iframe._posted.length - 1].msg.type, "wolfeden:chat-card:init");

cardEl._wdChatCardDestroy();

// Render with srcdoc fallback and missing WolfeDenThemes -> theme: null.
const noThemeWin = { addEventListener() {}, removeEventListener() {} };
const srcdocCard = ps.renderPluginChatCard("deploy-box", "hello", {
  document: mockDoc,
  window: noThemeWin,
  srcdoc: "<p>test</p>",
});
const srcdocIframe = srcdocCard.children.find((c) => c.tagName === "IFRAME");
assert.strictEqual(srcdocIframe.srcdoc, "<p>test</p>");
assert.strictEqual(srcdocIframe.getAttribute("src"), null);
srcdocIframe._emit("load", {});
assert.strictEqual(srcdocIframe._posted[0].msg.theme, null);

// Unknown/reserved fence returns null.
assert.strictEqual(ps.renderPluginChatCard("html", "<b>x</b>", { document: mockDoc, window: mockWin }), null);

// loadPluginChatCards fetches discovery endpoint and replaces registry.
(async () => {
  const loaded = await ps.loadPluginChatCards({
    fetchImpl: async (url, init) => {
      assert.strictEqual(url, "/api/plugins/chat-cards");
      assert.strictEqual(init.cache, "no-store");
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          schema: "wolfeden-plugin-chat-cards.v1",
          cards: [{ ...validA, id: "loaded-box", fence: "loaded-box", entryUrl: "/api/plugins/chat-cards/local.deploy-viz/loaded-box/entry" }],
          errors: [],
        }),
      };
    },
  });
  assert.strictEqual(loaded.ok, true);
  assert.strictEqual(loaded.registered.length, 1);
  assert.strictEqual(ps.matchChatCardFence("deploy-box"), null);
  assert.strictEqual(ps.matchChatCardFence("loaded-box").id, "loaded-box");
  console.log("CHAT_CARDS_NODE_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", script, str(PLUGIN_SLOTS_JS)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("CHAT_CARDS_NODE_OK", proc.stdout)

    def test_plugin_slots_chat_card_section_has_no_inner_html(self):
        src = PLUGIN_SLOTS_JS.read_text(encoding="utf-8")
        marker = "Wave 1A: Custom Chat Cards Registry"
        self.assertIn(marker, src)
        tail = src.split(marker, 1)[1]
        self.assertNotIn("innerHTML", tail)


if __name__ == "__main__":
    unittest.main()
