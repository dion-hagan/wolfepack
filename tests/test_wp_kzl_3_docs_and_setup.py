"""Hermetic verification suite for wp-kzl.3 Slice 2B docs & setup runbook.

Validates docs/desktop/macos-linux-packaging-matrix.md against the actual
repository files and packaging contracts without network access or credentials:
- Exists as valid UTF-8, uses LF line endings only, and has no UTF-8 BOM.
- Covers all 5 required sections.
- Every repo path referenced in backticks genuinely exists on disk.
- Every npm script referenced matches packages/desktop/package.json exactly.
- Hardened-runtime entitlements, platform.js log/inference behavior, and
  electron-builder.yml targets match the documented matrix.
- Zero real Apple certificates, private keys, real Apple IDs, hardcoded
  Team IDs, or credential assignments appear anywhere in the runbook.
"""

from __future__ import annotations

import json
import pathlib
import plistlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOC_PATH = ROOT / "docs" / "desktop" / "macos-linux-packaging-matrix.md"
DESKTOP_DIR = ROOT / "packages" / "desktop"
PKG_JSON = DESKTOP_DIR / "package.json"
BUILDER_YML = DESKTOP_DIR / "electron-builder.yml"
ENTITLEMENTS_PLIST = DESKTOP_DIR / "build" / "entitlements.mac.plist"
PLATFORM_JS = DESKTOP_DIR / "src" / "platform.js"

REQUIRED_SECTIONS = (
    "## 1. Platform Packaging Matrix",
    "## 2. macOS Universal Signing & Notarization Runbook (Gate G2 — CEO-Gated)",
    "## 3. Apple Silicon Local Inference Integration & Setup",
    "## 4. Linux Desktop Feasibility & Support Matrix",
    "## 5. Remaining External Gates Before M2 Sign-Off",
)

# Backtick-quoted repo paths we expect to resolve on disk.
REPO_PATH_RE = re.compile(
    r"`((?:packages|docs|scripts|tests)/[A-Za-z0-9._/\-]+)`"
)
NPM_RUN_RE = re.compile(r"\bnpm run ([A-Za-z0-9:_\-]+)\b")

# Secret / credential hygiene patterns (mirroring test_wp_kzl_3_desktop_matrix.py).
CREDENTIAL_KEY_RE = re.compile(
    r"(?i)^\s*(apple[_-]?id|apple[_-]?team[_-]?id|apple[_-]?app[_-]?specific[_-]?password"
    r"|team[_-]?id|appleid|teamid|csc[_-]?link|csc[_-]?key[_-]?password)\s*[:=]"
)
SECRET_VALUE_RE = re.compile(
    r"(?i)\b(password|secret|api[_-]?key|access[_-]?token)\b\s*[:=]\s*[\"']?[A-Za-z0-9/+_=.\-]{8,}"
)
PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(PRIVATE KEY|CERTIFICATE)-----"
)
# Hardcoded 10-character Apple Team ID assigned to an env/config key.
TEAM_ID_ASSIGN_RE = re.compile(
    r"(?i)\b(apple[_-]?team[_-]?id|team[_-]?id|teamid)\b\s*[:=]\s*[\"']?[A-Z0-9]{10}\b"
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
ALLOWED_EMAILS = {"hello@wolfepack.dev"}


class TestWpKzl3DocsAndSetup(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = DOC_PATH.read_bytes()
        self.text = self.raw.decode("utf-8")

    def test_doc_exists_utf8_lf_no_bom(self) -> None:
        self.assertTrue(DOC_PATH.is_file(), f"Missing deliverable: {DOC_PATH}")
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM forbidden")
        self.assertNotIn(b"\r\n", self.raw, "CRLF forbidden (use LF)")
        self.assertTrue(self.text.endswith("\n"), "File should end with a trailing newline")

    def test_all_five_required_sections_present(self) -> None:
        positions: list[int] = []
        for heading in REQUIRED_SECTIONS:
            idx = self.text.find(heading)
            self.assertNotEqual(idx, -1, f"Missing required section heading: {heading!r}")
            positions.append(idx)
        self.assertEqual(
            positions,
            sorted(positions),
            "Required sections must appear in canonical 1..5 order",
        )

    def test_all_referenced_repo_paths_exist(self) -> None:
        # Mandatory core references from the Slice 2B brief (using real repo paths).
        for required_rel in (
            "packages/desktop/electron-builder.yml",
            "packages/desktop/build/entitlements.mac.plist",
            "packages/desktop/package.json",
            "packages/desktop/src/platform.js",
            "packages/desktop/test/platform.test.js",
            "tests/test_wp_kzl_3_desktop_matrix.py",
            "tests/test_wp_kzl_3_docs_and_setup.py",
        ):
            self.assertIn(
                required_rel,
                self.text,
                f"Required repo path not referenced in doc: {required_rel}",
            )

        referenced = sorted(set(REPO_PATH_RE.findall(self.text)))
        self.assertGreater(len(referenced), 0, "Expected repo path references in doc")
        missing: list[str] = []
        for rel in referenced:
            target = ROOT / rel
            if not target.exists():
                missing.append(rel)
        self.assertEqual(missing, [], f"Doc references non-existent repo paths: {missing}")

    def test_all_referenced_npm_scripts_exist_in_package_json(self) -> None:
        pkg = json.loads(PKG_JSON.read_text(encoding="utf-8"))
        scripts = pkg.get("scripts", {})
        self.assertIsInstance(scripts, dict)

        referenced_scripts = sorted(set(NPM_RUN_RE.findall(self.text)))
        self.assertGreater(len(referenced_scripts), 0, "Expected npm run references in doc")
        unknown = [s for s in referenced_scripts if s not in scripts]
        self.assertEqual(unknown, [], f"Doc references unknown npm scripts: {unknown}")

        # Every packaging script defined in package.json must be documented.
        for script_name in (
            "start",
            "test",
            "check",
            "pack:win",
            "dist:win",
            "pack:mac",
            "dist:mac",
            "pack:linux",
            "dist:linux",
        ):
            self.assertIn(script_name, scripts, f"package.json missing expected script: {script_name}")
            self.assertIn(f"`{script_name}`", self.text, f"Script not documented: {script_name}")

        # Never claim unimplemented script aliases exist.
        for phantom in ("dist:mac:unsigned", "dist:linux:appimage", "dist:linux:deb"):
            self.assertNotIn(phantom, self.text, f"Doc must not claim missing script {phantom!r}")

    def test_entitlements_and_builder_contracts_match_doc(self) -> None:
        entitlements = plistlib.loads(ENTITLEMENTS_PLIST.read_bytes())
        for key in entitlements:
            self.assertIn(key, self.text, f"Entitlement not documented: {key}")

        cfg = yaml.safe_load(BUILDER_YML.read_text(encoding="utf-8"))
        mac = cfg.get("mac", {})
        self.assertEqual(mac.get("entitlements"), "build/entitlements.mac.plist")
        self.assertIn("hardenedRuntime: true", self.text)
        self.assertIn("gatekeeperAssess", self.text)
        self.assertIn("dmg.internetEnabled: false", self.text)

        for token in ("universal", "arm64", "x64", "dmg", "zip", "AppImage", ".deb", "NSIS"):
            self.assertIn(token, self.text, f"Packaging matrix missing token: {token}")

    def test_platform_js_paths_and_inference_engines_match_doc(self) -> None:
        platform_src = PLATFORM_JS.read_text(encoding="utf-8")
        for needle in (
            "resolvePlatformLogsDir",
            "detectLocalInferenceHint",
            "shouldKeepAliveOnAllWindowsClosed",
            "formatHowlBinaryCandidates",
            "apple-silicon-metal",
            "mlx / llama.cpp Metal",
            "nvidia-cuda",
            "basalt / vLLM CUDA",
            "cpu-fallback",
            "cloud-or-cpu",
        ):
            self.assertIn(needle, platform_src, f"platform.js missing expected contract: {needle}")
            self.assertIn(needle, self.text, f"Doc missing platform.js contract: {needle}")

        for path_token in ("~/Library/Logs/WolfeDen", "$XDG_STATE_HOME/wolfepack/logs", "~/.wolfepack/logs"):
            self.assertIn(path_token, self.text, f"Doc missing logs path: {path_token}")

    def test_required_runbook_and_feasibility_details_present(self) -> None:
        required_tokens = (
            "Gate G2",
            "APPLE_ID",
            "APPLE_TEAM_ID",
            "APPLE_APP_SPECIFIC_PASSWORD",
            "CSC_LINK",
            "xcrun notarytool submit",
            "xcrun stapler staple",
            "spctl --assess -vv",
            "16 GB",
            "24–36 GB",
            "48 GB",
            "96–128 GB",
            "mlx-lm",
            "llama.cpp",
            "Ollama",
            "PackWire",
            "libayatana-appindicator3",
            "SNI",
            "Wayland",
            "X11",
            "nvidia-smi",
            "systemd --user",
            "Flatpak",
            "M4 Pro",
        )
        for token in required_tokens:
            self.assertIn(token, self.text, f"Runbook missing required detail: {token!r}")

    def test_zero_real_apple_credentials_keys_or_team_ids(self) -> None:
        self.assertIsNone(
            PRIVATE_KEY_RE.search(self.text),
            "Private key or certificate PEM block forbidden in runbook",
        )
        self.assertIsNone(
            TEAM_ID_ASSIGN_RE.search(self.text),
            "Hardcoded Apple Team ID assignment forbidden in runbook",
        )

        offenders: list[str] = []
        for idx, line in enumerate(self.text.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#") or stripped.startswith("<!--"):
                continue
            if CREDENTIAL_KEY_RE.match(line):
                offenders.append(f"line {idx}: credential assignment: {line.strip()!r}")
            if SECRET_VALUE_RE.search(line):
                offenders.append(f"line {idx}: secret-like value: {line.strip()!r}")
            for email in EMAIL_RE.findall(line):
                if email not in ALLOWED_EMAILS:
                    offenders.append(f"line {idx}: unexpected email / Apple ID: {email!r}")
        self.assertEqual(offenders, [], "Credential hygiene violations:\n" + "\n".join(offenders))

    def test_doc_does_not_reference_placeholder_certs_as_committed_files(self) -> None:
        for ext in (".p12", ".pfx", ".mobileprovision", ".pem", ".key", ".cer", ".der"):
            matches = re.findall(rf"`[^`]*\{ext}`", self.text)
            self.assertEqual(
                matches,
                [],
                f"Doc must not reference committed certificate/key files ({ext}): {matches}",
            )


if __name__ == "__main__":
    unittest.main()
