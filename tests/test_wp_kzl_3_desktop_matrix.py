"""Hermetic verification suite for wp-kzl.3 desktop packaging matrix (macOS + Linux).

Validates the M2 packaging contracts added on top of the wp-kzl.2 Windows MVP:
- build/entitlements.mac.plist parses as a valid Apple plist with the minimal
  hardened-runtime entitlement set and zero secrets or Team IDs.
- electron-builder.yml gains mac/dmg/linux sections while every Windows M1
  contract (win, nsis, extraResources, publish) is preserved verbatim.
- Notarization stays comment-only: APPLE_ID / APPLE_APP_SPECIFIC_PASSWORD /
  APPLE_TEAM_ID may be named in comments and read from CI env, never committed.
- package.json gains pack/dist scripts for mac and linux without publishing.
- src/platform.js is a pure helper (no child_process, no shell execution).
"""

from __future__ import annotations

import json
import pathlib
import plistlib
import re
import shutil
import subprocess
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
DESKTOP_DIR = ROOT / "packages" / "desktop"
SRC_DIR = DESKTOP_DIR / "src"
TEST_DIR = DESKTOP_DIR / "test"
BUILD_DIR = DESKTOP_DIR / "build"
PKG_JSON = DESKTOP_DIR / "package.json"
BUILDER_YML = DESKTOP_DIR / "electron-builder.yml"
ENTITLEMENTS_PLIST = BUILD_DIR / "entitlements.mac.plist"
PLATFORM_JS = SRC_DIR / "platform.js"
PLATFORM_TEST_JS = TEST_DIR / "platform.test.js"

EXPECTED_ENTITLEMENTS = {
    "com.apple.security.cs.allow-jit",
    "com.apple.security.cs.allow-unsigned-executable-memory",
    "com.apple.security.network.client",
    "com.apple.security.network.server",
    "com.apple.security.files.user-selected.read-write",
}

CREDENTIAL_KEY_RE = re.compile(
    r"(?i)^\s*(apple[_-]?id|apple[_-]?team[_-]?id|apple[_-]?app[_-]?specific[_-]?password"
    r"|team[_-]?id|appleid|teamid)\s*[:=]"
)
SECRET_VALUE_RE = re.compile(
    r"(?i)\b(password|secret|api[_-]?key|access[_-]?token)\b\s*[:=]\s*[\"']?[A-Za-z0-9/+_=.\-]{8,}"
)
FORBIDDEN_CERT_EXTS = {".p12", ".pfx", ".mobileprovision", ".pem", ".key", ".cer", ".der"}


def flatten_targets(section: dict) -> list[tuple[str, list[str] | None]]:
    """Normalize an electron-builder target list into (target, arch|None) pairs."""
    pairs: list[tuple[str, list[str] | None]] = []
    for entry in section.get("target", []) or []:
        if isinstance(entry, str):
            pairs.append((entry, None))
        elif isinstance(entry, dict):
            arch = entry.get("arch")
            pairs.append((str(entry.get("target")), list(arch) if isinstance(arch, list) else None))
    return pairs


class TestWpKzl3DesktopMatrix(unittest.TestCase):
    def test_matrix_files_exist_with_lf_and_no_bom(self) -> None:
        files = [
            BUILDER_YML,
            PKG_JSON,
            ENTITLEMENTS_PLIST,
            PLATFORM_JS,
            PLATFORM_TEST_JS,
        ]
        for path in files:
            self.assertTrue(path.is_file(), f"Missing deliverable: {path}")
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden: {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF forbidden (use LF): {path}")

    def test_entitlements_plist_is_valid_minimal_and_secret_free(self) -> None:
        parsed = plistlib.loads(ENTITLEMENTS_PLIST.read_bytes())
        self.assertIsInstance(parsed, dict)
        self.assertEqual(set(parsed.keys()), EXPECTED_ENTITLEMENTS)
        for key, value in parsed.items():
            self.assertIs(value, True, f"Entitlement {key} must be <true/>")
        for key in parsed:
            lowered = key.lower()
            self.assertNotIn("team", lowered, f"Team ID-like entitlement key: {key}")
            self.assertNotIn("apple-id", lowered)
            self.assertNotIn("password", lowered)

    def test_mac_section_contract(self) -> None:
        cfg = yaml.safe_load(BUILDER_YML.read_text(encoding="utf-8"))
        mac = cfg.get("mac", {})
        self.assertEqual(mac.get("category"), "public.app-category.developer-tools")
        self.assertTrue(mac.get("hardenedRuntime"))
        self.assertFalse(mac.get("gatekeeperAssess", True))
        self.assertEqual(mac.get("entitlements"), "build/entitlements.mac.plist")
        self.assertEqual(mac.get("entitlementsInherit"), "build/entitlements.mac.plist")
        self.assertEqual(mac.get("icon"), "build/icon.png")
        self.assertEqual(
            mac.get("artifactName"), "${productName}-${version}-mac-${arch}.${ext}"
        )
        self.assertNotIn("notarize", mac, "Legacy notarize key must not be used")

        pairs = flatten_targets(mac)
        names = {name for name, _arch in pairs}
        self.assertEqual(names, {"dmg", "zip"})
        for _name, arch in pairs:
            self.assertEqual(arch, ["universal"], f"mac target must be universal: {pairs}")

        # Referenced entitlements file must exist on disk.
        self.assertTrue((DESKTOP_DIR / mac["entitlements"]).is_file())
        self.assertTrue((DESKTOP_DIR / mac["entitlementsInherit"]).is_file())

    def test_dmg_section_contract(self) -> None:
        cfg = yaml.safe_load(BUILDER_YML.read_text(encoding="utf-8"))
        dmg = cfg.get("dmg", {})
        self.assertEqual(dmg.get("title"), "WolfeDen ${version}")
        self.assertFalse(dmg.get("internetEnabled", True))

    def test_linux_section_contract(self) -> None:
        cfg = yaml.safe_load(BUILDER_YML.read_text(encoding="utf-8"))
        linux = cfg.get("linux", {})
        self.assertEqual(linux.get("category"), "Development")
        self.assertEqual(linux.get("icon"), "build/icon.png")
        self.assertEqual(linux.get("maintainer"), "WolfePack <hello@wolfepack.dev>")
        self.assertEqual(
            linux.get("artifactName"), "${productName}-${version}-linux-${arch}.${ext}"
        )

        pairs = flatten_targets(linux)
        by_name: dict[str, list[str] | None] = {}
        for name, arch in pairs:
            by_name[name] = arch
        self.assertEqual(set(by_name), {"AppImage", "deb"})
        for name, arch in by_name.items():
            self.assertEqual(arch, ["x64", "arm64"], f"linux target {name} arch matrix wrong")

    def test_windows_m1_contracts_preserved_verbatim(self) -> None:
        cfg = yaml.safe_load(BUILDER_YML.read_text(encoding="utf-8"))

        self.assertEqual(cfg.get("appId"), "dev.wolfepack.desktop")
        self.assertEqual(cfg.get("productName"), "WolfeDen")
        self.assertTrue(cfg.get("asar"))
        self.assertEqual(cfg.get("compression"), "normal")
        self.assertEqual(cfg.get("directories"), {"output": "dist", "buildResources": "build"})
        self.assertEqual(
            cfg.get("files"), ["src/**/*", "package.json", "!test/**/*"]
        )

        win = cfg.get("win", {})
        self.assertEqual(win.get("target"), [{"target": "nsis", "arch": ["x64"]}])
        self.assertFalse(win.get("signAndEditExecutable", True))
        self.assertFalse(win.get("verifyUpdateCodeSignature", True))
        self.assertEqual(win.get("requestedExecutionLevel"), "asInvoker")
        self.assertEqual(
            win.get("artifactName"), "${productName}-${version}-win-${arch}-unsigned.${ext}"
        )

        nsis = cfg.get("nsis", {})
        self.assertFalse(nsis.get("oneClick", True))
        self.assertFalse(nsis.get("perMachine", True))
        self.assertFalse(nsis.get("allowElevation", True))
        self.assertTrue(nsis.get("allowToChangeInstallationDirectory"))
        self.assertTrue(nsis.get("createDesktopShortcut"))
        self.assertTrue(nsis.get("createStartMenuShortcut"))
        self.assertEqual(nsis.get("shortcutName"), "WolfeDen")
        self.assertEqual(nsis.get("uninstallDisplayName"), "WolfeDen")
        self.assertTrue(nsis.get("runAfterFinish"))
        self.assertFalse(nsis.get("deleteAppDataOnUninstall", True))
        self.assertEqual(nsis.get("installerIcon"), "build/icon.ico")
        self.assertEqual(nsis.get("uninstallerIcon"), "build/icon.ico")
        self.assertEqual(nsis.get("installerHeaderIcon"), "build/icon.ico")
        self.assertEqual(nsis.get("include"), "build/installer.nsh")

        extra = cfg.get("extraResources", [])
        self.assertEqual(len(extra), 3, f"extraResources must keep all 3 M1 entries: {extra}")
        by_from = {e.get("from"): e for e in extra if isinstance(e, dict)}
        self.assertEqual(set(by_from), {"../howl/bin", "../wolfeden", "build"})
        howl_entry = by_from["../howl/bin"]
        self.assertEqual(howl_entry.get("to"), "bin")
        self.assertEqual(howl_entry.get("filter"), ["howl.exe", "howl"])
        wolfeden_entry = by_from["../wolfeden"]
        self.assertEqual(wolfeden_entry.get("to"), "wolfeden")
        self.assertIn("**/*", wolfeden_entry.get("filter", []))
        build_entry = by_from["build"]
        self.assertEqual(build_entry.get("to"), ".")
        self.assertIn("icon.ico", build_entry.get("filter", []))
        self.assertIn("icon.png", build_entry.get("filter", []))

        publish = cfg.get("publish", {})
        self.assertEqual(publish.get("provider"), "github")
        self.assertEqual(publish.get("owner"), "dion-hagan")
        self.assertEqual(publish.get("repo"), "wolfepack")
        self.assertEqual(publish.get("releaseType"), "draft")

    def test_notarization_is_env_only_and_gate_g1_commented(self) -> None:
        raw = BUILDER_YML.read_text(encoding="utf-8")
        lowered = raw.lower()
        self.assertIn("notariz", lowered, "Notarization guidance comment missing")
        for env_name in ("APPLE_ID", "APPLE_APP_SPECIFIC_PASSWORD", "APPLE_TEAM_ID"):
            self.assertIn(env_name, raw, f"Notarization env var {env_name} not documented")
        self.assertIn("G1", raw, "CEO Gate G1 gating note missing")

        # Credentials may be NAMED in comments, never assigned as config values.
        for line in raw.splitlines():
            if line.lstrip().startswith("#"):
                continue
            self.assertIsNone(
                CREDENTIAL_KEY_RE.match(line),
                f"Committed credential assignment forbidden: {line!r}",
            )
        cfg = yaml.safe_load(raw)
        mac = cfg.get("mac", {})
        for forbidden_key in ("appleId", "appleTeamId", "teamId", "appleAppSpecificPassword"):
            self.assertNotIn(forbidden_key, mac)

    def test_package_json_script_contracts(self) -> None:
        data = json.loads(PKG_JSON.read_text(encoding="utf-8"))
        scripts = data.get("scripts", {})

        # M1 Windows scripts preserved verbatim.
        self.assertEqual(
            scripts.get("pack:win"),
            "electron-builder --win nsis --dir --publish never --config electron-builder.yml",
        )
        self.assertEqual(
            scripts.get("dist:win"),
            "electron-builder --win nsis --publish never --config electron-builder.yml",
        )

        for name, platform_flag, wants_dir in (
            ("pack:mac", "--mac", True),
            ("dist:mac", "--mac", False),
            ("pack:linux", "--linux", True),
            ("dist:linux", "--linux", False),
        ):
            script = scripts.get(name)
            self.assertIsInstance(script, str, f"Missing script: {name}")
            assert script is not None
            self.assertIn("electron-builder", script)
            self.assertIn(platform_flag, script)
            self.assertIn("--publish never", script, f"{name} must never publish")
            self.assertIn("--config electron-builder.yml", script)
            if wants_dir:
                self.assertIn("--dir", script, f"{name} should build unpacked")
            else:
                self.assertNotIn("--dir", script, f"{name} must build full artifacts")

        # The test script must run ALL test/*.test.js files, not just one.
        test_script = scripts.get("test", "")
        self.assertIn("node --test", test_script)
        self.assertIn("test/", test_script)

        # Syntax check covers the new platform helper alongside the M1 files.
        check_script = scripts.get("check", "")
        for src_name in ("src/main.js", "src/preload.js", "src/supervisor.js", "src/splash.js", "src/platform.js"):
            self.assertIn(src_name, check_script)

    def test_platform_js_is_pure_and_exports_contract(self) -> None:
        source = PLATFORM_JS.read_text(encoding="utf-8")
        # Zero shell execution: no child_process require, no spawn/exec calls.
        self.assertNotRegex(source, r"require\(\s*[\"'][^\"']*child_process")
        self.assertNotRegex(source, r"\b(spawn|exec|execSync|execFile|fork)\s*\(")
        for fn in (
            "resolvePlatformLogsDir",
            "detectLocalInferenceHint",
            "shouldKeepAliveOnAllWindowsClosed",
            "formatHowlBinaryCandidates",
        ):
            self.assertIn(fn, source, f"Missing helper: {fn}")
            self.assertRegex(source, rf"module\.exports[\s\S]*{fn}")

    def test_zero_apple_credentials_or_certificates_anywhere_in_desktop_pkg(self) -> None:
        skip_dirs = {"node_modules", "dist", "out", "__pycache__", ".git"}
        offenders: list[str] = []
        for path in sorted(DESKTOP_DIR.rglob("*")):
            if skip_dirs & set(path.relative_to(DESKTOP_DIR).parts):
                continue
            if not path.is_file():
                continue
            if path.suffix.lower() in FORBIDDEN_CERT_EXTS:
                offenders.append(f"certificate/key material committed: {path}")
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for idx, line in enumerate(text.splitlines(), start=1):
                if line.lstrip().startswith("#") or line.lstrip().startswith("<!--"):
                    continue
                if CREDENTIAL_KEY_RE.match(line):
                    offenders.append(f"{path}:{idx}: credential assignment: {line.strip()!r}")
                elif SECRET_VALUE_RE.search(line):
                    offenders.append(f"{path}:{idx}: secret-like value: {line.strip()!r}")
        self.assertEqual(offenders, [], "Secret hygiene violations:\n" + "\n".join(offenders))

    def test_node_syntax_and_test_runner_integration(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node must be installed to verify packages/desktop")
        assert node is not None

        check = subprocess.run(
            [node, "--check", str(PLATFORM_JS)], capture_output=True, text=True
        )
        self.assertEqual(check.returncode, 0, f"node --check failed:\n{check.stderr}")

        platform_tests = subprocess.run(
            [node, "--test", str(PLATFORM_TEST_JS)],
            cwd=str(DESKTOP_DIR),
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            platform_tests.returncode,
            0,
            f"node --test platform.test.js failed:\n{platform_tests.stdout}\n{platform_tests.stderr}",
        )

        # The package.json "test" script form must discover ALL test files.
        all_tests = subprocess.run(
            [node, "--test", "test/"],
            cwd=str(DESKTOP_DIR),
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            all_tests.returncode,
            0,
            f"node --test test/ failed:\n{all_tests.stdout}\n{all_tests.stderr}",
        )
        # Both test files must contribute: their top-level suite labels appear
        # in the runner output (reporter-independent).
        combined_output = all_tests.stdout + all_tests.stderr
        self.assertIn("WolfeDen platform helpers", combined_output)
        self.assertIn("WolfeDen supervisor", combined_output)


if __name__ == "__main__":
    unittest.main()