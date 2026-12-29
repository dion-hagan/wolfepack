"""Hermetic tests for wp-e1k.2: legacy ngrok removal from WolfeDen UI & Guide."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"

INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
UI_MODE_JS = WOLFEDEN_DIR / "js" / "ui-mode.js"

TARGET_FILES = (INDEX_HTML, GUIDE_HTML, GUIDE_APP_JS, UI_MODE_JS)


class TestWpE1k2NgrokUiGuideRemoval(unittest.TestCase):
    """Ensure legacy ngrok UI/guide artifacts are removed while LAN/Tailscale/Mobile stay intact."""

    def test_zero_ngrok_references_in_ui_and_guide_files(self) -> None:
        for path in TARGET_FILES:
            with self.subTest(file=str(path.relative_to(REPO_ROOT))):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("ngrok", text.lower(), f"Found legacy ngrok reference in {path.name}")

    def test_index_html_retains_lan_hub_tailscale_and_mobile_companion(self) -> None:
        text = INDEX_HTML.read_text(encoding="utf-8")
        for landmark in (
            'id="sec-lan-hub"',
            'id="lanHubStatusPill"',
            'id="lanHubEnabledToggle"',
            'id="lanHubHostInput"',
            'id="saveLanHubBtn"',
            'id="lanHubUrlInput"',
            'id="lanHubPairUrlInput"',
            'id="rotateLanHubTokenBtn"',
            'id="lanHubQrContainer"',
            'id="sec-mobile-companion"',
            'data-settings-jump="sec-lan-hub"',
            'data-settings-jump="sec-mobile-companion"',
            'data-settings-jump="sec-updates"',
        ):
            with self.subTest(landmark=landmark):
                self.assertIn(landmark, text)

        self.assertIn("Tailscale", text)
        self.assertIn("12. Auto-Updates", text)

        for removed in (
            'id="sec-ngrok"',
            "renderNgrokStatus",
            "saveNgrokConfig",
            "settings.ngrok_static_domain",
            "settings.ngrok_oauth_gate",
        ):
            with self.subTest(removed=removed):
                self.assertNotIn(removed, text)

    def test_guide_retains_lan_hub_anchor_and_remote_updates_content(self) -> None:
        guide_text = GUIDE_HTML.read_text(encoding="utf-8")
        self.assertIn('id="page-feature-remote-updates"', guide_text)
        self.assertIn('id="lan-hub"', guide_text)
        self.assertIn("LAN / Tailscale", guide_text)
        self.assertIn("Mobile Companion", guide_text)
        self.assertIn("lan_hub_host", guide_text)
        self.assertIn("updateChannelSelect", guide_text)

        guide_app_text = GUIDE_APP_JS.read_text(encoding="utf-8")
        self.assertIn('"lan-hub": "feature/remote-updates"', guide_app_text)
        self.assertIn("Remote Access (LAN / Tailscale), Mobile & Auto-Updates", guide_app_text)

        ui_mode_text = UI_MODE_JS.read_text(encoding="utf-8")
        self.assertIn('"sec-lan-hub"', ui_mode_text)
        self.assertIn('"sec-updates"', ui_mode_text)

    def test_guide_and_ui_mode_js_pass_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node executable not available on PATH")
        for js_path in (GUIDE_APP_JS, UI_MODE_JS):
            with self.subTest(js=str(js_path.relative_to(REPO_ROOT))):
                proc = subprocess.run(
                    [node, "--check", str(js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"node --check failed for {js_path.name}:\n{proc.stderr or proc.stdout}",
                )


if __name__ == "__main__":
    unittest.main()
