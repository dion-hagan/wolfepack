"""Hermetic contract tests for wp-06a.26 Halo hue-cli Schedule strategy & mockup."""

from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC_PATH = REPO_ROOT / "docs" / "specs" / "halo-hue-schedule-integration-strategy.md"
MOCKUP_PATH = REPO_ROOT / "docs" / "mockups" / "halo-hue-schedule.html"


def _read_utf8_lf(path: pathlib.Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise AssertionError(f"{path} must be UTF-8 without BOM")
    if b"\r\n" in raw:
        raise AssertionError(f"{path} must use LF line endings only")
    return raw.decode("utf-8")


class TestWp06a26HaloScheduleSpec(unittest.TestCase):
    def test_spec_encoding_and_structure(self) -> None:
        self.assertTrue(SPEC_PATH.is_file(), f"Missing spec: {SPEC_PATH}")
        text = _read_utf8_lf(SPEC_PATH)
        # All 3 Council lenses explicitly synthesized
        for lens in ("Lux Lens", "Rook Lens", "Sable Lens"):
            self.assertIn(lens, text)
        # Bead & initiative references
        self.assertIn("wp-06a.26", text)
        self.assertIn("wp-06a", text)
        # Phased Implementation Plan & CEO Decision Ledger
        self.assertIn("Phased Implementation Plan", text)
        self.assertIn("CEO Decision Ledger", text)
        for dec in ("D-1", "D-2", "D-3"):
            self.assertIn(dec, text)

    def test_spec_lux_hardware_guardrails(self) -> None:
        text = _read_utf8_lf(SPEC_PATH)
        for token in (
            "incident",
            "attention",
            "celebrate",
            "calm",
            "--if-on",
            "--cycles",
            "--duration",
            "auto-restore",
            "standby_degraded",
            "Quiet Hours",
        ):
            self.assertIn(token.lower(), text.lower(), f"Missing Lux guardrail: {token}")
        # Never allow unbounded --cycles 0
        self.assertIn("never", text.lower())
        self.assertIn("--cycles 0", text)

    def test_spec_rook_security_and_4zone_invariants(self) -> None:
        text = _read_utf8_lf(SPEC_PATH)
        for token in (
            "Zone A",
            "Zone B",
            "Zone C",
            "Zone D",
            "local.hue-alerts",
            "hue-bridge.json",
            "shell=False",
            "hue_alert",
            "cooldown",
            "Tier-1",
            "Tier-2",
            "Tier-3",
            "hue home --static",
            "hue list",
            "hue pair",
        ):
            self.assertIn(token, text, f"Missing Rook invariant: {token}")

    def test_spec_sable_ux_and_zero_dom_loss(self) -> None:
        text = _read_utf8_lf(SPEC_PATH)
        for token in (
            "Lights & Signals",
            "#command/cron",
            "1360px",
            "1024px",
            "390px",
            "var(--",
            "zero DOM loss",
        ):
            self.assertIn(token.lower(), text.lower(), f"Missing Sable UX requirement: {token}")

    def test_mockup_encoding_no_cdn_tokens_and_viewports(self) -> None:
        self.assertTrue(MOCKUP_PATH.is_file(), f"Missing mockup: {MOCKUP_PATH}")
        html = _read_utf8_lf(MOCKUP_PATH)
        # Zero external CDN / http(s) URLs
        external_urls = re.findall(r"https?://[^\s\"'<>]+", html, flags=re.IGNORECASE)
        self.assertEqual(external_urls, [], f"Mockup must have zero external URLs: {external_urls}")
        # Dark/light theme tokens
        self.assertIn('data-theme="dark"', html)
        self.assertIn('[data-theme="light"]', html)
        for tok in ("--bg", "--surface", "--surface-2", "--text", "--muted", "--accent", "--ok", "--warn", "--danger"):
            self.assertIn(f"var({tok})", html, f"Missing token usage var({tok})")
        # Desktop / iPad / iPhone panels and key UI features
        for marker in (
            'data-panel="desktop"',
            'data-panel="ipad"',
            'data-panel="iphone"',
            "1360px",
            "1024px",
            "390px",
            "Lights &amp; Signals",
            "standby_degraded",
            "Quiet Hours",
            "--if-on",
            "Dry-Run",
        ):
            self.assertIn(marker, html, f"Missing mockup feature: {marker}")


if __name__ == "__main__":
    unittest.main()
