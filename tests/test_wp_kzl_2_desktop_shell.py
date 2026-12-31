"""Hermetic verification suite for wp-kzl.2 Electron thin shell (packages/desktop/)."""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import struct
import subprocess
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
DESKTOP_DIR = ROOT / "packages" / "desktop"
SRC_DIR = DESKTOP_DIR / "src"
PKG_JSON = DESKTOP_DIR / "package.json"
BUILDER_YML = DESKTOP_DIR / "electron-builder.yml"
INSTALLER_NSH = DESKTOP_DIR / "build" / "installer.nsh"
ICON_SCRIPT = DESKTOP_DIR / "scripts" / "generate_icons.py"
ICON_PNG = DESKTOP_DIR / "build" / "icon.png"
ICON_ICO = DESKTOP_DIR / "build" / "icon.ico"
MAIN_JS = SRC_DIR / "main.js"
PRELOAD_JS = SRC_DIR / "preload.js"
SUPERVISOR_JS = SRC_DIR / "supervisor.js"
SPLASH_HTML = SRC_DIR / "splash.html"
SPLASH_JS = SRC_DIR / "splash.js"
SUPERVISOR_TEST = DESKTOP_DIR / "test" / "supervisor.test.js"
VERSION_FILE = ROOT / "VERSION"
TOKENS_CSS = ROOT / "packages" / "wolfeden" / "css" / "wolfeden-tokens.css"


class TestWpKzl2DesktopShell(unittest.TestCase):
    def test_expected_files_exist_with_lf_and_no_bom(self) -> None:
        files = [
            PKG_JSON,
            BUILDER_YML,
            INSTALLER_NSH,
            ICON_SCRIPT,
            MAIN_JS,
            PRELOAD_JS,
            SUPERVISOR_JS,
            SPLASH_HTML,
            SPLASH_JS,
            SUPERVISOR_TEST,
        ]
        for path in files:
            self.assertTrue(path.is_file(), f"Missing deliverable: {path}")
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden: {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF forbidden (use LF): {path}")

    def test_package_json_manifest_contract(self) -> None:
        data = json.loads(PKG_JSON.read_text(encoding="utf-8"))
        self.assertEqual(data.get("name"), "wolfeden-desktop")
        self.assertEqual(data.get("main"), "src/main.js")
        self.assertTrue(data.get("private"))

        repo_version = VERSION_FILE.read_text(encoding="utf-8").strip()
        self.assertEqual(data.get("version"), repo_version)

        scripts = data.get("scripts", {})
        self.assertIn("start", scripts)
        self.assertIn("test", scripts)
        self.assertIn("check", scripts)
        self.assertIn("src/splash.js", scripts["check"])
        self.assertIn("pack:win", scripts)
        self.assertIn("electron-builder --win nsis --dir", scripts["pack:win"])

    def test_branded_icon_assets_valid(self) -> None:
        self.assertTrue(ICON_PNG.is_file(), f"Missing icon PNG: {ICON_PNG}")
        png_bytes = ICON_PNG.read_bytes()
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"), "Invalid PNG signature")
        ihdr_len = struct.unpack(">I", png_bytes[8:12])[0]
        self.assertEqual(ihdr_len, 13)
        self.assertEqual(png_bytes[12:16], b"IHDR")
        width, height, bit_depth, color_type = struct.unpack(">IIBB", png_bytes[16:26])
        self.assertEqual((width, height, bit_depth, color_type), (256, 256, 8, 6))

        self.assertTrue(ICON_ICO.is_file(), f"Missing icon ICO: {ICON_ICO}")
        ico_bytes = ICON_ICO.read_bytes()
        self.assertGreaterEqual(len(ico_bytes), 6)
        reserved, ico_type, count = struct.unpack("<HHH", ico_bytes[:6])
        self.assertEqual((reserved, ico_type), (0, 1), "Invalid ICO header")
        self.assertGreaterEqual(count, 4, f"Expected >=4 ICO frames, found {count}")

        sizes_found: set[int] = set()
        for idx in range(count):
            entry_off = 6 + idx * 16
            w, h, _colors, _res, _planes, _bpp, size_bytes, data_off = struct.unpack(
                "<BBBBHHII", ico_bytes[entry_off : entry_off + 16]
            )
            dim_w = 256 if w == 0 else w
            dim_h = 256 if h == 0 else h
            self.assertEqual(dim_w, dim_h, f"ICO frame {idx} is not square: {dim_w}x{dim_h}")
            payload = ico_bytes[data_off : data_off + size_bytes]
            self.assertEqual(len(payload), size_bytes, f"Truncated ICO frame {idx}")
            self.assertTrue(payload.startswith(b"\x89PNG\r\n\x1a\n"), f"ICO frame {idx} is not PNG")
            pw, ph = struct.unpack(">II", payload[16:24])
            self.assertEqual((pw, ph), (dim_w, dim_h), f"ICO frame {idx} IHDR mismatch")
            sizes_found.add(dim_w)

        self.assertTrue(
            {16, 32, 48, 256}.issubset(sizes_found),
            f"Missing expected ICO frame sizes; found {sorted(sizes_found)}",
        )

    def test_electron_builder_yaml_contract(self) -> None:
        cfg = yaml.safe_load(BUILDER_YML.read_text(encoding="utf-8"))
        self.assertIsInstance(cfg, dict)
        self.assertTrue(cfg.get("asar"))
        self.assertEqual(cfg.get("appId"), "dev.wolfepack.desktop")
        self.assertEqual(cfg.get("productName"), "WolfeDen")

        extra = cfg.get("extraResources", [])
        icon_entry = next(
            (e for e in extra if isinstance(e, dict) and e.get("from") == "build"),
            None,
        )
        self.assertIsNotNone(icon_entry, "extraResources missing build icon entry")
        assert icon_entry is not None
        self.assertEqual(icon_entry.get("to"), ".")
        self.assertIn("icon.ico", icon_entry.get("filter", []))
        self.assertIn("icon.png", icon_entry.get("filter", []))

        win = cfg.get("win", {})
        targets = win.get("target", [])
        self.assertTrue(any(t.get("target") == "nsis" for t in targets))
        self.assertFalse(win.get("signAndEditExecutable", True))

        nsis = cfg.get("nsis", {})
        self.assertIn("oneClick", nsis)
        self.assertTrue(nsis.get("allowToChangeInstallationDirectory"))
        self.assertFalse(nsis.get("deleteAppDataOnUninstall", True))
        self.assertEqual(nsis.get("installerIcon"), "build/icon.ico")
        self.assertEqual(nsis.get("uninstallerIcon"), "build/icon.ico")
        self.assertEqual(nsis.get("installerHeaderIcon"), "build/icon.ico")
        self.assertEqual(nsis.get("include"), "build/installer.nsh")
        self.assertTrue((DESKTOP_DIR / nsis["include"]).is_file())

        publish = cfg.get("publish", {})
        self.assertEqual(publish.get("owner"), "dion-hagan")
        self.assertEqual(publish.get("repo"), "wolfepack")

    def test_security_posture_and_shell_invariants(self) -> None:
        main_src = MAIN_JS.read_text(encoding="utf-8")
        preload_src = PRELOAD_JS.read_text(encoding="utf-8")
        supervisor_src = SUPERVISOR_JS.read_text(encoding="utf-8")

        # Strict Electron BrowserWindow hardening
        self.assertRegex(main_src, r"contextIsolation\s*:\s*true")
        self.assertRegex(main_src, r"nodeIntegration\s*:\s*false")
        self.assertRegex(main_src, r"sandbox\s*:\s*true")
        self.assertRegex(main_src, r"webSecurity\s*:\s*true")
        self.assertRegex(main_src, r"webviewTag\s*:\s*false")
        self.assertNotRegex(main_src, r"nodeIntegration\s*:\s*true")
        self.assertNotRegex(main_src, r"contextIsolation\s*:\s*false")
        self.assertNotRegex(main_src, r"sandbox\s*:\s*false")

        # Single-instance lock + navigation & popup guards
        self.assertIn("requestSingleInstanceLock()", main_src)
        self.assertIn("WOLFEDEN_ELECTRON_USER_DATA", main_src)
        user_data_pos = main_src.index("WOLFEDEN_ELECTRON_USER_DATA")
        lock_pos = main_src.index("requestSingleInstanceLock()")
        self.assertLess(
            user_data_pos,
            lock_pos,
            "userData path override must run before requestSingleInstanceLock()",
        )
        self.assertIn("WOLFEDEN_SANDBOX", main_src)
        self.assertIn("WolfeDen (First-Run Sandbox)", main_src)
        self.assertIn("if (isQuitting || IS_SANDBOX)", main_src)
        self.assertIn("if (!isQuitting && !IS_SANDBOX)", main_src)
        self.assertIn("if (IS_SANDBOX)", main_src)
        self.assertIn('"will-navigate"', main_src)
        self.assertIn("setWindowOpenHandler", main_src)
        self.assertIn("isAllowedExternalUrl", main_src)
        self.assertIn("isAllowedInternalUrl", main_src)
        self.assertIn("shell.openExternal", main_src)

        # System tray menu + autostart toggle + branded icon wiring
        self.assertIn("new Tray(", main_src)
        self.assertIn("resolveAppIconPath", main_src)
        self.assertIn("createAppIcon", main_src)
        self.assertRegex(main_src, r"icon\s*:\s*appIcon")
        self.assertIn("createAppIcon()", main_src)
        for label in (
            "Open WolfeDen",
            "Open First-Run Guide",
            "Check Health",
            "Run Diagnostics",
            "Open Logs / Diagnostics",
            "Start on Login",
            "Quit WolfeDen",
        ):
            self.assertIn(label, main_src, f"Missing tray menu label: {label}")
        self.assertIn("setLoginItemSettings", main_src)
        self.assertIn("supervisor.runDiagnostics()", main_src)
        self.assertIn("`${DEN_ORIGIN}/?onboarding=1`", main_src)

        # Narrow contextBridge surface in preload.js (no raw ipcRenderer leak)
        self.assertIn('contextBridge.exposeInMainWorld("wolfedenDesktop"', preload_src)
        bridge_match = re.search(
            r"const desktopBridge = Object\.freeze\((\{.*?\n\}\));",
            preload_src,
            flags=re.S,
        )
        self.assertIsNotNone(bridge_match, "desktopBridge Object.freeze definition missing")
        assert bridge_match is not None
        bridge_body = bridge_match.group(1)
        for api in (
            "notify(",
            "getVersion(",
            "getSupervisorStatus(",
            "toggleAutoStart(",
            "openLogsDir(",
        ):
            self.assertIn(api, bridge_body, f"Missing preload API method: {api}")
        self.assertNotRegex(bridge_body, r"\bipcRenderer\s*[:,}]")
        self.assertNotRegex(bridge_body, r"return\s+ipcRenderer\s*[;,\n}]")

        # Supervisor never uses shell interpolation and exports diagnostics helpers
        self.assertRegex(supervisor_src, r"shell\s*:\s*false")
        self.assertNotRegex(supervisor_src, r"shell\s*:\s*true")
        self.assertIn("runDiagnostics", supervisor_src)
        self.assertIn("buildDiagnosticsSummary", supervisor_src)

    def test_splash_html_matches_dark_obsidian_tokens_and_has_csp(self) -> None:
        splash = SPLASH_HTML.read_text(encoding="utf-8")
        tokens = TOKENS_CSS.read_text(encoding="utf-8")

        self.assertIn('http-equiv="Content-Security-Policy"', splash)
        self.assertIn("script-src 'self'", splash)
        self.assertNotIn("script-src 'unsafe-inline'", splash)
        self.assertIn('<script src="./splash.js" defer></script>', splash)
        self.assertNotRegex(splash, r"<script(?![^>]*\bsrc=)[^>]*>")
        self.assertTrue(SPLASH_JS.is_file(), "Missing extracted splash.js")
        for token in ("--bg", "--surface", "--text", "--accent", "--border"):
            m = re.search(rf"{re.escape(token)}\s*:\s*(#[0-9a-fA-F]{{6}})", tokens)
            self.assertIsNotNone(m, f"Token {token} missing from wolfeden-tokens.css")
            assert m is not None
            self.assertIn(
                m.group(1).lower(),
                splash.lower(),
                f"splash.html missing canonical Dark Obsidian value {m.group(1)} for {token}",
            )

    def test_node_syntax_checks_and_unit_tests(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node must be installed to verify packages/desktop")
        assert node is not None

        for js_file in sorted(SRC_DIR.glob("*.js")):
            res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"node --check failed for {js_file}:\n{res.stderr}")

        test_res = subprocess.run(
            [node, "--test", str(SUPERVISOR_TEST)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            test_res.returncode,
            0,
            f"node --test failed:\n{test_res.stdout}\n{test_res.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
