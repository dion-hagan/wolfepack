"""Hermetic tests for declarative theme plugins (Bead wp-3qi.8, Slice 1).

Five groups:

1. ``TestBundledManifests`` -- the flagship ``plugins/local.wolfepack-dev-theme``
   manifest validates + preflights ``READY`` with its two wolfepack.dev themes,
   ``local.hue-alerts`` shows zero regression, and the flagship tokens are
   spot-checked against ``site/static/styles.css``.
2. ``TestDeclarativeRuntime`` -- ``runtime.kind: "declarative"`` makes
   ``runtime.entry`` optional and rejects backend ``contributes.routes`` /
   ``contributes.commands``; ``subprocess_rpc`` behaviour is unchanged.
3. ``TestThemeValidation`` -- strict token allowlist + CSS-injection fuzz:
   ``url()``, ``expression()``, ``var()``, ``@import``, ``javascript:``,
   semicolons, braces, script markup, control characters, keyword colours,
   bad lengths, reserved built-in ids, duplicate ids, unknown token names,
   >16 themes, and the valid counterparts (``--kebab-case`` keys, solid and
   gradient swatches, ``rgb()/rgba()/hsl()`` colours, ``0``/``px``/``rem``).
4. ``TestDiscovery`` -- bundled + isolated user roots, bad plugins isolated
   into ``errors`` without breaking good ones, symlink escapes refused,
   user themes overriding bundled ones by id, env override + absent roots.
5. ``TestThemesHttpEndpoint`` -- a real in-process WolfeDen server on an
   ephemeral loopback port serves ``GET /api/plugins/themes`` with 200,
   ``Cache-Control: no-store`` and the frozen ``wolfeden-plugin-themes.v1``
   contract carrying both wolfepack-dev themes.

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module
load before ``server`` is imported, discovery tests use explicit temp dirs,
the env override is patched per-test, and the HTTP server binds an ephemeral
loopback port (``:4100`` is never touched).
"""

from __future__ import annotations

import http.client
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
REAL_PLUGINS = ROOT / "plugins"
FLAGSHIP_MANIFEST = REAL_PLUGINS / "local.wolfepack-dev-theme" / "plugin.json"
HUE_MANIFEST = REAL_PLUGINS / "local.hue-alerts" / "plugin.json"
SITE_STYLES = ROOT / "site" / "static" / "styles.css"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing the wolfeden server/plugin modules so
# module-level state paths are redirected away from live ~/.wolfepack state.
_isolation.install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_themes as pt  # noqa: E402
import server as _server  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic declarative theme plugin builders
# ---------------------------------------------------------------------------

_MIN_TOKENS = {
    "bg": "#101010",
    "sidebar": "#141414",
    "surface": "#181818",
    "surface2": "#1c1c1c",
    "border": "#2a2a2a",
    "borderStrong": "#3a3a3a",
    "text": "#eeeeee",
    "muted": "#aaaaaa",
    "dim": "#777777",
    "accent": "#e8863e",
    "ok": "#58c285",
    "warn": "#f59e0b",
    "danger": "#eb7368",
}


def _mk_theme(theme_id: str = "test-dark", **overrides) -> dict:
    theme = {
        "id": theme_id,
        "label": f"Test {theme_id}",
        "scheme": "dark",
        "tokens": dict(_MIN_TOKENS),
    }
    theme.update(overrides)
    return theme


def _mk_manifest(themes: list | None = None, **overrides) -> dict:
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": "local.test-theme",
        "name": "Test Theme",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "local_trusted",
        "contracts": {"ui.themes": "^1.0.0"},
        "runtime": {"kind": "declarative"},
        "contributes": {"themes": themes if themes is not None else [_mk_theme()]},
    }
    manifest.update(overrides)
    return manifest


def _write_manifest(path: pathlib.Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")


def _codes(result: dict) -> set:
    return {e["code"] for e in result.get("errors", [])}


# ---------------------------------------------------------------------------
# 1. Bundled manifests: flagship theme plugin + hue-alerts regression
# ---------------------------------------------------------------------------


class TestBundledManifests(unittest.TestCase):
    def test_flagship_theme_manifest_ready(self):
        result = pc.validate_manifest_file(FLAGSHIP_MANIFEST)
        self.assertTrue(result["ok"], result["errors"])
        manifest = json.loads(FLAGSHIP_MANIFEST.read_text(encoding="utf-8"))
        preflight = pc.preflight_plugin(manifest)
        self.assertEqual(preflight["verdict"], "READY")
        self.assertEqual(manifest["id"], "local.wolfepack-dev-theme")
        self.assertEqual(manifest["contracts"], {"ui.themes": "^1.0.0"})
        self.assertEqual(manifest["runtime"], {"kind": "declarative"})
        themes = manifest["contributes"]["themes"]
        self.assertEqual([t["id"] for t in themes], ["wolfepack-dev", "wolfepack-dev-light"])
        self.assertEqual(themes[0]["scheme"], "dark")
        self.assertEqual(themes[1]["scheme"], "light")
        self.assertEqual(themes[0]["pairId"], "wolfepack-dev-light")
        self.assertEqual(themes[1]["pairId"], "wolfepack-dev")

    def test_hue_alerts_no_regression(self):
        result = pc.validate_manifest_file(HUE_MANIFEST)
        self.assertTrue(result["ok"], result["errors"])
        manifest = json.loads(HUE_MANIFEST.read_text(encoding="utf-8"))
        preflight = pc.preflight_plugin(manifest)
        self.assertEqual(preflight["verdict"], "READY")

    def test_flagship_tokens_match_site_styles(self):
        css = SITE_STYLES.read_text(encoding="utf-8")
        manifest = json.loads(FLAGSHIP_MANIFEST.read_text(encoding="utf-8"))
        dark, light = manifest["contributes"]["themes"]
        anchors = [
            ("--accent: #e8863e;", dark, "accent", "#e8863e"),
            ("--accent: #bf4f12;", light, "accent", "#bf4f12"),
            ("--bg: #0b0a09;", dark, "bg", "#0b0a09"),
            ("--bg: #f8f5ef;", light, "bg", "#f8f5ef"),
            ("--text: #f4eee5;", dark, "text", "#f4eee5"),
            ("--text: #171310;", light, "text", "#171310"),
            ("--danger: #eb7368;", dark, "danger", "#eb7368"),
            ("--danger: #b42b23;", light, "danger", "#b42b23"),
        ]
        for css_line, theme, token, value in anchors:
            with self.subTest(css_line=css_line):
                self.assertIn(css_line, css)
                self.assertEqual(theme["tokens"][token], value)


# ---------------------------------------------------------------------------
# 2. Declarative runtime rules (subprocess_rpc unchanged)
# ---------------------------------------------------------------------------


class TestDeclarativeRuntime(unittest.TestCase):
    def test_declarative_entry_optional(self):
        result = pc.validate_manifest(_mk_manifest())
        self.assertTrue(result["ok"], result["errors"])

    def test_declarative_rejects_backend_contributions(self):
        manifest = _mk_manifest()
        manifest["contributes"]["routes"] = ["/api/plugins/local.test-theme/status"]
        manifest["contributes"]["commands"] = ["local.test-theme:go"]
        result = pc.validate_manifest(manifest)
        self.assertFalse(result["ok"])
        self.assertIn("DECLARATIVE_CONTRIBUTION_NOT_ALLOWED", _codes(result))
        fields = {e["field"] for e in result["errors"]}
        self.assertIn("contributes.routes", fields)
        self.assertIn("contributes.commands", fields)

    def test_declarative_rejects_all_executable_contributions(self):
        cases = {
            "contributes.coreRoutes": lambda m: m["contributes"].__setitem__(
                "coreRoutes", ["/api/hue/status"]
            ),
            "contributes.hooks": lambda m: m["contributes"].__setitem__(
                "hooks", [{"target": "custom-hook.py", "priority": 10}]
            ),
            "contributes.uiSlots": lambda m: m["contributes"].__setitem__(
                "uiSlots",
                [
                    {
                        "id": "evil-panel",
                        "slot": "header.status",
                        "mode": "sandboxed-iframe",
                        "entry": "ui/panel.html",
                    }
                ],
            ),
            "contributes.l4Patches": lambda m: m["contributes"].__setitem__(
                "l4Patches",
                [
                    {
                        "targetFile": "packages/wolfeden/server.py",
                        "anchorType": "func",
                        "anchorSymbol": "main",
                        "intent": "override",
                        "expectedAnchorSha256": "a" * 64,
                        "ttlReleases": 1,
                    }
                ],
            ),
            "runtime.entry": lambda m: m["runtime"].__setitem__(
                "entry", "backend/worker.py"
            ),
        }
        for expected_field, mutate in cases.items():
            with self.subTest(field=expected_field):
                manifest = _mk_manifest()
                mutate(manifest)
                result = pc.validate_manifest(manifest)
                self.assertFalse(result["ok"])
                self.assertIn("DECLARATIVE_CONTRIBUTION_NOT_ALLOWED", _codes(result))
                self.assertIn(expected_field, {e["field"] for e in result["errors"]})
                preflight = pc.preflight_plugin(manifest)
                self.assertEqual(preflight["verdict"], "BLOCKED")

    def test_bad_l4_ttl_types_blocked_cleanly(self):
        for bad_ttl in ("abc", [], True):
            with self.subTest(ttl=bad_ttl):
                manifest = _mk_manifest(
                    runtime={"kind": "subprocess_rpc", "entry": "backend/worker.py"}
                )
                manifest["contributes"]["l4Patches"] = [
                    {
                        "targetFile": "packages/wolfeden/foo.py",
                        "anchorType": "func",
                        "anchorSymbol": "bar",
                        "intent": "test",
                        "expectedAnchorSha256": "a" * 64,
                        "ttlReleases": bad_ttl,
                        "releasesSinceAdded": "bad",
                    }
                ]
                result = pc.validate_manifest(manifest)
                self.assertFalse(result["ok"])
                self.assertIn("INVALID_L4_TTL", _codes(result))
                preflight = pc.preflight_plugin(manifest)
                self.assertEqual(preflight["verdict"], "BLOCKED")

    def test_subprocess_rpc_entry_still_required(self):
        manifest = _mk_manifest(runtime={"kind": "subprocess_rpc"})
        self.assertIn("INVALID_RUNTIME_ENTRY", _codes(pc.validate_manifest(manifest)))
        manifest["runtime"]["entry"] = "backend/worker.py"
        self.assertTrue(pc.validate_manifest(manifest)["ok"])

    def test_invalid_runtime_kind_rejected(self):
        manifest = _mk_manifest(runtime={"kind": "in_process_python"})
        self.assertIn("INVALID_RUNTIME_KIND", _codes(pc.validate_manifest(manifest)))


# ---------------------------------------------------------------------------
# 3. Theme validation: allowlist + CSS-injection fuzz
# ---------------------------------------------------------------------------


class TestThemeValidation(unittest.TestCase):
    def test_minimal_valid_theme_ok(self):
        result = pc.validate_manifest(_mk_manifest())
        self.assertTrue(result["ok"], result["errors"])
        self.assertTrue(pc.is_safe_css_color("#abc"))
        self.assertTrue(pc.is_safe_css_color("#aabbcc"))
        self.assertTrue(pc.is_safe_css_color("#aabbccdd"))
        self.assertTrue(pc.is_safe_css_color("rgb(1, 2, 3)"))
        self.assertTrue(pc.is_safe_css_color("rgba(1, 2, 3, 0.5)"))
        self.assertTrue(pc.is_safe_css_color("hsl(120, 50%, 40%)"))
        self.assertTrue(pc.is_safe_theme_length("0"))
        self.assertTrue(pc.is_safe_theme_length("6px"))
        self.assertTrue(pc.is_safe_theme_length("1.5rem"))
        self.assertTrue(pc.is_safe_theme_length("0.75em"))

    def test_injection_values_rejected_in_color_tokens(self):
        bad_values = [
            "url(https://evil.test/x.png)",
            "expression(alert(1))",
            "#000; background: url(x)",
            "var(--evil)",
            "@import 'evil.css';",
            "</style><script>alert(1)</script>",
            "#000\n--x: red",
            "rgba(1, 2, 3)) ; {",
            "javascript:alert(1)",
            "red",             # keyword colours are not allowlisted
            "#12345",          # 5-digit hex
            "#1234567",        # 7-digit hex
            "rgb(1px, 2, 3)",
            "rgb(alert(1), 2, 3)",
            "rgb(1, 2, 3) !important",
        ]
        for bad in bad_values:
            with self.subTest(value=bad):
                result = pc.validate_manifest(
                    _mk_manifest([_mk_theme(tokens=dict(_MIN_TOKENS, bg=bad))])
                )
                self.assertFalse(result["ok"], bad)
                self.assertIn("INVALID_THEME_TOKEN_VALUE", _codes(result))

    def test_label_and_blurb_reject_markup(self):
        result = pc.validate_manifest(_mk_manifest([_mk_theme(label="</style><script>alert(1)</script>")]))
        self.assertIn("INVALID_THEME_LABEL", _codes(result))
        result = pc.validate_manifest(_mk_manifest([_mk_theme(blurb="<b>bold</b>")]))
        self.assertIn("INVALID_THEME_BLURB", _codes(result))
        result = pc.validate_manifest(_mk_manifest([_mk_theme(label="x" * 65)]))
        self.assertIn("INVALID_THEME_LABEL", _codes(result))

    def test_swatch_injection_rejected(self):
        bad_swatches = [
            "url(https://evil.test/x.png)",
            "linear-gradient(135deg, url(https://evil.test/x.png) 0%, #fff 100%)",
            "linear-gradient(135deg, #000 0%; #fff 100%)",
            "linear-gradient(expression(alert(1)), #000, #fff)",
            "linear-gradient(135deg, var(--x) 0%, #fff 100%)",
            "linear-gradient(135deg, #000 0%, #fff 100%)) ; {",
            "linear-gradient(evil, #000, #fff)",
            "red",
            "linear-gradient(135deg, red 0%, #fff 100%)",
        ]
        for bad in bad_swatches:
            with self.subTest(swatch=bad):
                result = pc.validate_manifest(_mk_manifest([_mk_theme(swatch=bad)]))
                self.assertFalse(result["ok"], bad)
                self.assertIn("INVALID_THEME_SWATCH", _codes(result))

    def test_valid_swatches_accepted(self):
        good_swatches = [
            "#e8863e",
            "rgb(232, 134, 62)",
            "rgba(232, 134, 62, 0.5)",
            "linear-gradient(135deg, #0b0a09 0%, #191613 52%, #e8863e 100%)",
            "linear-gradient(to bottom, rgba(24, 20, 16, 0.11) 0%, #fdfbf7 100%)",
            "linear-gradient(to top left, #000 0px, #fff 100%)",
        ]
        for good in good_swatches:
            with self.subTest(swatch=good):
                result = pc.validate_manifest(_mk_manifest([_mk_theme(swatch=good)]))
                self.assertTrue(result["ok"], result["errors"])

    def test_reserved_ids_and_duplicates_rejected(self):
        for reserved_id in sorted(pc.RESERVED_THEME_IDS):
            with self.subTest(id=reserved_id):
                result = pc.validate_manifest(_mk_manifest([_mk_theme(id=reserved_id)]))
                self.assertIn("RESERVED_THEME_ID", _codes(result))
        dup = _mk_manifest([_mk_theme(id="same-one"), _mk_theme(id="same-one")])
        self.assertIn("DUPLICATE_THEME_ID", _codes(pc.validate_manifest(dup)))

    def test_unknown_token_name_rejected(self):
        result = pc.validate_manifest(
            _mk_manifest([_mk_theme(tokens=dict(_MIN_TOKENS, evilToken="#fff"))])
        )
        self.assertIn("INVALID_THEME_TOKEN_NAME", _codes(result))

    def test_kebab_case_token_keys_accepted(self):
        tokens = dict(_MIN_TOKENS)
        tokens.pop("surface2")
        tokens["--surface-2"] = "#1c1c1c"
        result = pc.validate_manifest(_mk_manifest([_mk_theme(tokens=tokens)]))
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(pc.normalize_theme_token_key("--border-strong"), "borderStrong")
        self.assertEqual(pc.normalize_theme_token_key("cardRadius"), "cardRadius")

    def test_missing_required_token_rejected(self):
        tokens = dict(_MIN_TOKENS)
        tokens.pop("accent")
        result = pc.validate_manifest(_mk_manifest([_mk_theme(tokens=tokens)]))
        self.assertIn("MISSING_THEME_TOKEN", _codes(result))

    def test_bad_length_values_rejected(self):
        for bad_len in ("12pc", "calc(1px)", "6px !important", "-4px", "6PX", ""):
            with self.subTest(length=bad_len):
                result = pc.validate_manifest(
                    _mk_manifest([_mk_theme(tokens=dict(_MIN_TOKENS, radiusSm=bad_len))])
                )
                self.assertFalse(result["ok"], bad_len)
                self.assertIn("INVALID_THEME_TOKEN_VALUE", _codes(result))

    def test_meta_scheme_pair_validation(self):
        result = pc.validate_manifest(_mk_manifest([_mk_theme(metaColor="#gggggg")]))
        self.assertIn("INVALID_THEME_META_COLOR", _codes(result))
        result = pc.validate_manifest(_mk_manifest([_mk_theme(scheme="solarized")]))
        self.assertIn("INVALID_THEME_SCHEME", _codes(result))
        result = pc.validate_manifest(_mk_manifest([_mk_theme(pairId="Not Kebab")]))
        self.assertIn("INVALID_THEME_PAIR_ID", _codes(result))

    def test_theme_count_limits(self):
        themes = [_mk_theme(id=f"theme-{i:02d}") for i in range(17)]
        self.assertIn("TOO_MANY_THEMES", _codes(pc.validate_manifest(_mk_manifest(themes))))
        themes = [_mk_theme(id=f"theme-{i:02d}") for i in range(16)]
        self.assertTrue(pc.validate_manifest(_mk_manifest(themes))["ok"])

    def test_empty_or_malformed_themes_rejected(self):
        self.assertIn("INVALID_THEMES", _codes(pc.validate_manifest(_mk_manifest(themes=[]))))
        self.assertIn("INVALID_THEMES", _codes(pc.validate_manifest(_mk_manifest(themes="nope"))))
        self.assertIn("INVALID_THEME", _codes(pc.validate_manifest(_mk_manifest(themes=["nope"]))))


# ---------------------------------------------------------------------------
# 4. Discovery: bundled + user roots, isolation, symlink defence
# ---------------------------------------------------------------------------


class TestDiscovery(unittest.TestCase):
    def test_bundled_flagship_discovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = pt.discover_themes(bundled_dir=REAL_PLUGINS, user_dir=pathlib.Path(tmp))
            ref = pt.discover_themes(
                bundled_dir=REAL_PLUGINS,
                user_dir=pathlib.Path(tmp),
                include_graduated=True,
            )
        self.assertTrue(live["ok"])
        self.assertEqual(live["schema"], "wolfeden-plugin-themes.v1")
        self.assertEqual(live["errors"], [])
        self.assertEqual(
            live["themes"],
            [],
            "Graduated local.wolfepack-dev-theme must not duplicate Core default in live discovery",
        )
        self.assertTrue(ref["ok"])
        self.assertEqual(ref["errors"], [])
        self.assertEqual(
            [t["id"] for t in ref["themes"]], ["wolfepack-dev", "wolfepack-dev-light"]
        )
        for theme in ref["themes"]:
            self.assertEqual(theme["source"], "bundled")
            self.assertEqual(theme["pluginId"], "local.wolfepack-dev-theme")
            self.assertEqual(theme["pluginName"], "WolfePack.dev Theme")
            self.assertEqual(theme["pluginVersion"], "1.0.0")
        dark = ref["themes"][0]
        self.assertEqual(dark["tokens"]["accent"], "#e8863e")
        self.assertEqual(dark["cssVars"]["--accent"], "#e8863e")
        self.assertEqual(dark["cssVars"]["--surface-2"], "#1c1814")
        self.assertEqual(dark["cssVars"]["--theme-card-radius"], "7px")
        self.assertEqual(dark["swatch"], "linear-gradient(135deg, #0b0a09 0%, #191613 52%, #e8863e 100%)")

    def test_bad_user_plugins_isolated_into_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            good = root / "local.good-theme"
            good.mkdir()
            _write_manifest(good / "plugin.json", _mk_manifest([_mk_theme(id="good-one")], id="local.good-theme"))
            bad = root / "local.bad-theme"
            bad.mkdir()
            (bad / "plugin.json").write_text("{not json", encoding="utf-8")
            reserved = root / "local.reserved-theme"
            reserved.mkdir()
            _write_manifest(
                reserved / "plugin.json",
                _mk_manifest([_mk_theme(id="hacker")], id="local.reserved-theme"),
            )
            payload = pt.discover_themes(bundled_dir=root / "absent", user_dir=root)
        self.assertTrue(payload["ok"])
        self.assertEqual([t["id"] for t in payload["themes"]], ["good-one"])
        self.assertEqual(payload["themes"][0]["source"], "user")
        err_map = {e["pluginId"]: e["code"] for e in payload["errors"]}
        self.assertEqual(err_map.get("local.bad-theme"), "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_map.get("local.reserved-theme"), "RESERVED_THEME_ID")

    def test_discovery_normalizes_token_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plugin = root / "local.norm-theme"
            plugin.mkdir()
            tokens = dict(_MIN_TOKENS)
            tokens.pop("surface2")
            tokens["--surface-2"] = "#1c1c1c"
            _write_manifest(
                plugin / "plugin.json",
                _mk_manifest([_mk_theme(tokens=tokens)], id="local.norm-theme"),
            )
            payload = pt.discover_themes(bundled_dir=root / "absent", user_dir=root)
        theme = payload["themes"][0]
        self.assertEqual(theme["tokens"]["surface2"], "#1c1c1c")
        self.assertEqual(theme["cssVars"]["--surface-2"], "#1c1c1c")

    def test_user_theme_overrides_bundled_by_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bundled = root / "bundle"
            bundled.mkdir()
            bp = bundled / "local.bundle-theme"
            bp.mkdir()
            _write_manifest(
                bp / "plugin.json",
                _mk_manifest([_mk_theme(id="dupe-theme")], id="local.bundle-theme", name="Bundle Theme"),
            )
            user = root / "user"
            user.mkdir()
            up = user / "local.user-theme"
            up.mkdir()
            _write_manifest(
                up / "plugin.json",
                _mk_manifest([_mk_theme(id="dupe-theme", label="User wins")], id="local.user-theme", name="User Theme"),
            )
            payload = pt.discover_themes(bundled_dir=bundled, user_dir=user)
        self.assertEqual(len(payload["themes"]), 1)
        self.assertEqual(payload["themes"][0]["source"], "user")
        self.assertEqual(payload["themes"][0]["label"], "User wins")
        self.assertEqual(payload["themes"][0]["pluginId"], "local.user-theme")

    def test_symlinked_plugin_dir_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            user_root = root / "user-plugins"
            user_root.mkdir()
            outside = root / "outside"
            plugin = outside / "local.evil-theme"
            plugin.mkdir(parents=True)
            _write_manifest(plugin / "plugin.json", _mk_manifest([_mk_theme(id="evil-one")], id="local.evil-theme"))
            try:
                (user_root / "local.evil-theme").symlink_to(plugin, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation not permitted in this environment")
            payload = pt.discover_themes(bundled_dir=root / "absent", user_dir=user_root)
        self.assertEqual(payload["themes"], [])
        self.assertIn("PLUGIN_SYMLINK_SKIPPED", {e["code"] for e in payload["errors"]})

    def test_absent_roots_yield_empty_payload(self):
        payload = pt.discover_themes(
            bundled_dir=pathlib.Path("Z:/definitely-absent-plugins"),
            user_dir=pathlib.Path("Z:/also-absent-plugins"),
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["themes"], [])
        self.assertEqual(payload["errors"], [])

    def test_user_dir_env_override(self):
        with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": r"Z:\elsewhere\plugins"}):
            self.assertEqual(str(pt.default_user_plugins_dir()), r"Z:\elsewhere\plugins")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WOLFEPACK_USER_PLUGINS_DIR", None)
            os.environ.pop("WOLFEPACK_HOME", None)
            fallback = pt.default_user_plugins_dir()
            self.assertEqual(fallback.name, "plugins")
            self.assertEqual(fallback.parent.name, ".wolfepack")

    def test_error_list_capped_at_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for idx in range(120):
                bad = root / f"local.bad-{idx:03d}"
                bad.mkdir()
                (bad / "plugin.json").write_text("{bad", encoding="utf-8")
            good = root / "local.zzz-good-theme"
            good.mkdir()
            _write_manifest(
                good / "plugin.json",
                _mk_manifest([_mk_theme(id="survived-cap")], id="local.zzz-good-theme"),
            )
            payload = pt.discover_themes(bundled_dir=root / "absent", user_dir=root)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["errors"]), 100)
        self.assertEqual([t["id"] for t in payload["themes"]], ["survived-cap"])


# ---------------------------------------------------------------------------
# 5. Live hermetic HTTP endpoint
# ---------------------------------------------------------------------------


class TestThemesHttpEndpoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log_patch = mock.patch.object(
            _server.WolfeDenHandler, "log_message", return_value=None
        )
        cls._log_patch.start()
        cls.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        cls._thread.join(timeout=5)
        cls._log_patch.stop()

    def _get(self, raw_target: str):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=10
        )
        try:
            conn.request("GET", raw_target)
            resp = conn.getresponse()
            status = resp.status
            headers = {k.lower(): v for k, v in resp.getheaders()}
            body = resp.read()
        finally:
            conn.close()
        return status, headers, body

    def test_get_plugin_themes_frozen_contract(self):
        with tempfile.TemporaryDirectory() as empty_user:
            with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": empty_user}):
                status, headers, body = self._get("/api/plugins/themes")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        empty_payload = json.loads(body.decode("utf-8"))
        self.assertTrue(empty_payload["ok"])
        self.assertEqual(empty_payload["schema"], "wolfeden-plugin-themes.v1")
        self.assertEqual(empty_payload["errors"], [])
        self.assertEqual(
            empty_payload["themes"],
            [],
            "Live /api/plugins/themes must omit graduated local.wolfepack-dev-theme",
        )

        # Verify the frozen v1 payload contract using an active paired user theme plugin.
        with tempfile.TemporaryDirectory() as user_dir:
            plugin_dir = pathlib.Path(user_dir) / "local.studio-ember-theme"
            plugin_dir.mkdir()
            dark_tokens = dict(_MIN_TOKENS, accent="#e8863e", surface2="#1c1814", cardRadius="7px")
            light_tokens = dict(
                _MIN_TOKENS,
                bg="#f8f5ef",
                surface="#fdfbf7",
                text="#171310",
                accent="#bf4f12",
                accentLine="rgba(191, 79, 18, 0.45)",
            )
            _write_manifest(
                plugin_dir / "plugin.json",
                _mk_manifest(
                    [
                        _mk_theme(
                            id="studio-ember",
                            label="Studio Ember · Dark",
                            scheme="dark",
                            pairId="studio-ember-light",
                            metaColor="#0b0a09",
                            tokens=dark_tokens,
                        ),
                        _mk_theme(
                            id="studio-ember-light",
                            label="Studio Ember · Light",
                            scheme="light",
                            pairId="studio-ember",
                            metaColor="#f8f5ef",
                            tokens=light_tokens,
                        ),
                    ],
                    id="local.studio-ember-theme",
                    name="Studio Ember Theme",
                ),
            )
            with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": user_dir}):
                status, headers, body = self._get("/api/plugins/themes")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        payload = json.loads(body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "wolfeden-plugin-themes.v1")
        self.assertEqual(payload["errors"], [])
        by_id = {t["id"]: t for t in payload["themes"]}
        self.assertIn("studio-ember", by_id)
        self.assertIn("studio-ember-light", by_id)
        self.assertNotIn("wolfepack-dev", by_id)
        self.assertNotIn("wolfepack-dev-light", by_id)
        dark = by_id["studio-ember"]
        self.assertEqual(dark["pluginId"], "local.studio-ember-theme")
        self.assertEqual(dark["source"], "user")
        self.assertEqual(dark["scheme"], "dark")
        self.assertEqual(dark["pairId"], "studio-ember-light")
        self.assertEqual(dark["metaColor"], "#0b0a09")
        self.assertEqual(dark["tokens"]["accent"], "#e8863e")
        self.assertEqual(dark["cssVars"]["--accent"], "#e8863e")
        self.assertEqual(dark["cssVars"]["--surface-2"], "#1c1814")
        self.assertEqual(dark["cssVars"]["--theme-card-radius"], "7px")
        light = by_id["studio-ember-light"]
        self.assertEqual(light["scheme"], "light")
        self.assertEqual(light["pairId"], "studio-ember")
        self.assertEqual(light["tokens"]["accent"], "#bf4f12")
        self.assertEqual(light["cssVars"]["--accent-line"], "rgba(191, 79, 18, 0.45)")

    def test_hostile_plugins_isolated_sanitized_no_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            good = root / "local.good-theme"
            good.mkdir()
            _write_manifest(
                good / "plugin.json",
                _mk_manifest([_mk_theme(id="good-survivor")], id="local.good-theme"),
            )
            deep = root / "local.deep-json"
            deep.mkdir()
            (deep / "plugin.json").write_text(
                '{"a":' * 6000 + "1" + "}" * 6000, encoding="utf-8"
            )
            bad_l4 = root / "local.bad-l4"
            bad_l4.mkdir()
            l4_manifest = _mk_manifest(
                [_mk_theme(id="bad-l4-theme")],
                id="local.bad-l4",
                runtime={"kind": "subprocess_rpc", "entry": "backend/worker.py"},
            )
            l4_manifest["contributes"]["l4Patches"] = [
                {
                    "targetFile": "packages/wolfeden/foo.py",
                    "anchorType": "func",
                    "anchorSymbol": "bar",
                    "intent": "x",
                    "expectedAnchorSha256": "a" * 64,
                    "ttlReleases": "abc",
                }
            ]
            _write_manifest(bad_l4 / "plugin.json", l4_manifest)
            read_err = root / "local.read-error"
            read_err.mkdir()
            read_err_manifest = read_err / "plugin.json"
            _write_manifest(read_err_manifest, _mk_manifest([_mk_theme(id="unreadable")], id="local.read-error"))

            orig_read_bytes = pathlib.Path.read_bytes

            def _fake_read_bytes(path_self):
                if path_self == read_err_manifest:
                    raise OSError(
                        r"Permission denied: 'C:\Users\SecretOwner\plugins\local.read-error\plugin.json'"
                    )
                return orig_read_bytes(path_self)

            with (
                mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(root)}),
                mock.patch.object(pathlib.Path, "read_bytes", _fake_read_bytes),
            ):
                status, headers, body = self._get("/api/plugins/themes")

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        payload = json.loads(body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        theme_ids = {t["id"] for t in payload["themes"]}
        self.assertIn("good-survivor", theme_ids)
        self.assertNotIn("bad-l4-theme", theme_ids)
        self.assertNotIn("unreadable", theme_ids)
        err_by_id = {e["pluginId"]: e for e in payload["errors"]}
        self.assertIn("local.deep-json", err_by_id)
        self.assertEqual(err_by_id["local.deep-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertIn("local.bad-l4", err_by_id)
        self.assertEqual(err_by_id["local.bad-l4"]["code"], "INVALID_L4_TTL")
        self.assertIn("local.read-error", err_by_id)
        self.assertEqual(err_by_id["local.read-error"]["code"], "MANIFEST_READ_ERROR")
        for err in payload["errors"]:
            msg = err["message"]
            self.assertNotIn("C:\\", msg)
            self.assertNotIn("/Users/", msg)
            self.assertNotIn("SecretOwner", msg)
            self.assertNotIn(str(root), msg)

    def test_get_plugin_themes_extra_does_not_match(self):
        status, _headers, body = self._get("/api/plugins/themes/extra")
        self.assertNotEqual(status, 200)
        self.assertNotIn(b"wolfeden-plugin-themes.v1", body)


if __name__ == "__main__":
    unittest.main()