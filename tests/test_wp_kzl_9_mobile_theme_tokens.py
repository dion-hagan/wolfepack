"""Regression & parity tests for wp-kzl.9 shared WolfeDen theme tokens.

Verifies that Web (`index.html`), Electron desktop shell, and Mobile Companion
(`/mobile`) consume one canonical stylesheet (`css/wolfeden-tokens.css`) with
zero Dark/Light drift, zero broken `var(--...)` references, strict Monolith
Freeze compliance, and Playwright E2E computed-token parity when Chromium is
available.
"""

from __future__ import annotations

import functools
import http.server
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
TOKENS_CSS = WOLFEDEN_DIR / "css" / "wolfeden-tokens.css"
THEMES_CSS = WOLFEDEN_DIR / "css" / "themes.css"
MOBILE_CSS = WOLFEDEN_DIR / "css" / "mobile-companion-shell.css"
MOBILE_HTML = WOLFEDEN_DIR / "mobile.html"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"

CANONICAL_THEMED_TOKENS = (
    "--bg",
    "--bg-rail",
    "--sidebar",
    "--surface",
    "--surface-2",
    "--elevated",
    "--surface-elevated",
    "--hover",
    "--border",
    "--border-strong",
    "--text",
    "--muted",
    "--dim",
    "--accent",
    "--accent-soft",
    "--claude",
    "--deepseek",
    "--glm",
    "--emerald",
    "--codex",
    "--antigravity",
    "--qwen",
    "--ok",
    "--warn",
    "--danger",
    "--ctx-ok-fg",
    "--ctx-ok-bg",
    "--ctx-ok-border",
    "--ctx-warn-fg",
    "--ctx-warn-bg",
    "--ctx-warn-border",
    "--ctx-danger-fg",
    "--ctx-danger-bg",
    "--ctx-danger-border",
    "--zone-rail",
    "--zone-controls",
    "--zone-list",
    "--zone-canvas",
    "--plane-rail",
    "--plane-sidebar",
    "--plane-canvas",
)

CANONICAL_INVARIANT_TOKENS = (
    "--radius-xs",
    "--radius-sm",
    "--radius-md",
    "--radius-lg",
    "--radius-pill",
    "--font-sans",
    "--font-mono",
    "--mono",
)

INDEX_PARITY_KEYS = (
    "--bg",
    "--sidebar",
    "--surface",
    "--surface-2",
    "--elevated",
    "--hover",
    "--border",
    "--border-strong",
    "--text",
    "--muted",
    "--dim",
    "--claude",
    "--deepseek",
    "--glm",
    "--emerald",
    "--codex",
    "--antigravity",
    "--qwen",
    "--ok",
    "--warn",
    "--danger",
    "--zone-rail",
    "--zone-controls",
    "--zone-list",
    "--zone-canvas",
)

MOBILE_REQUIRED_IDS = (
    "mcApp",
    "mcConnStatus",
    "mcSearchInput",
    "mcRefreshBtn",
    "mcThemeToggle",
    "mcContractBanner",
    "mcContractBannerText",
    "mcStaleBanner",
    "mcStaleBannerText",
    "mcMain",
    "mcListPane",
    "mcDetailPane",
    "mcBottomBar",
    "mcModalBackdrop",
    "mcModalTitle",
    "mcModalClose",
    "mcModalBody",
)


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _parse_blocks(css: str) -> list[tuple[str, str]]:
    clean = _strip_comments(css)
    return [(m.group(1).strip(), m.group(2)) for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", clean)]


def _parse_custom_props(body: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for m in re.finditer(r"(--[a-zA-Z0-9-]+)\s*:\s*([^;]+);", body):
        props[m.group(1)] = m.group(2).strip()
    return props


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        clean_path = self.path.split("?", 1)[0]
        if clean_path == "/mobile":
            self.path = "/mobile.html"
        elif clean_path == "/":
            self.path = "/index.html"
        elif clean_path == "/api/mobile/contract":
            payload = b'{"contract_version":"1.0.0","min_client_version":"1.0.0","features":{"tier3_grantable":false}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        elif clean_path == "/api/mobile/notifications/prefs":
            payload = b'{"prefs":{"enabled":false,"incidents_p0":false,"approvals_tier2":false,"milestone_ships":false,"quiet_hours_respect":true}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        elif clean_path == "/api/mobile/events/replay":
            payload = b'{"events":[],"latest_event_id":0,"resync_required":false}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        elif clean_path.startswith("/api/"):
            payload = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        super().do_GET()


class TestMobileThemeTokens(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tokens_css = TOKENS_CSS.read_text(encoding="utf-8")
        cls.themes_css = THEMES_CSS.read_text(encoding="utf-8")
        cls.mobile_css = MOBILE_CSS.read_text(encoding="utf-8")
        cls.mobile_html = MOBILE_HTML.read_text(encoding="utf-8")
        cls.index_html = INDEX_HTML.read_text(encoding="utf-8")

        blocks = _parse_blocks(cls.tokens_css)
        dark_props: dict[str, str] = {}
        light_props: dict[str, str] = {}
        for sel, body in blocks:
            if "data-theme=\"light\"" in sel or "body.light" in sel:
                light_props.update(_parse_custom_props(body))
            elif sel == ":root" or "data-theme=\"dark\"" in sel:
                dark_props.update(_parse_custom_props(body))
        cls.dark_props = dark_props
        cls.light_props = light_props

    def test_file_hygiene_utf8_no_bom_and_lf(self) -> None:
        for path in (TOKENS_CSS, MOBILE_CSS, MOBILE_HTML, INDEX_HTML):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_tokens_sheet_linked_in_both_shells_in_order(self) -> None:
        tokens_link = '<link rel="stylesheet" href="/css/wolfeden-tokens.css">'
        self.assertIn(tokens_link, self.index_html)
        self.assertIn(tokens_link, self.mobile_html)

        self.assertLess(
            self.index_html.index(tokens_link),
            self.index_html.index('<link rel="stylesheet" href="/css/ui-polish-wave1.css">'),
            "index.html must load wolfeden-tokens.css before ui-polish-wave1.css",
        )
        self.assertLess(
            self.mobile_html.index(tokens_link),
            self.mobile_html.index('<link rel="stylesheet" href="/css/mobile-companion-shell.css">'),
            "mobile.html must load wolfeden-tokens.css before mobile-companion-shell.css",
        )
        self.assertIn('<link rel="stylesheet" href="/css/themes.css">', self.mobile_html)
        self.assertLess(
            self.mobile_html.index(tokens_link),
            self.mobile_html.index('<link rel="stylesheet" href="/css/themes.css">'),
            "mobile.html must load wolfeden-tokens.css before themes.css",
        )

    def test_mobile_html_has_no_duplicate_inline_palette_and_keeps_dom_ids(self) -> None:
        style_blocks = re.findall(r"<style[^>]*>(.*?)</style>", self.mobile_html, flags=re.S)
        for block in style_blocks:
            self.assertNotIn(":root", block, "mobile.html must not hardcode an inline :root token block")
            self.assertNotRegex(block, r"#[0-9a-fA-F]{3,8}", "mobile.html must not hardcode inline palette hex colors")

        for dom_id in MOBILE_REQUIRED_IDS:
            self.assertIn(f'id="{dom_id}"', self.mobile_html, f"Missing required DOM id={dom_id}")

        self.assertIn("wolfeden_theme", self.mobile_html)
        self.assertIn("wolfeden_color_theme", self.mobile_html)

    def test_canonical_tokens_exist_in_both_dark_and_light(self) -> None:
        missing_dark = [k for k in CANONICAL_THEMED_TOKENS if k not in self.dark_props]
        missing_light = [k for k in CANONICAL_THEMED_TOKENS if k not in self.light_props]
        self.assertEqual(missing_dark, [], f"Dark block missing canonical tokens: {missing_dark}")
        self.assertEqual(missing_light, [], f"Light block missing canonical tokens: {missing_light}")

        missing_inv = [k for k in CANONICAL_INVARIANT_TOKENS if k not in self.dark_props]
        self.assertEqual(missing_inv, [], f"Root block missing invariant tokens: {missing_inv}")

        self.assertNotIn(
            "data-color-theme",
            _strip_comments(self.tokens_css),
            "wolfeden-tokens.css must not override custom themes",
        )
        self.assertIn(":root[data-theme][data-color-theme=", self.themes_css)

    def test_tokens_match_index_html_dark_and_light_values(self) -> None:
        idx_dark: dict[str, str] = {}
        idx_light: dict[str, str] = {}
        for style_body in re.findall(r"<style[^>]*>(.*?)</style>", self.index_html, flags=re.S):
            for sel, body in _parse_blocks(style_body):
                norm_sel = re.sub(r"\s+", " ", sel).strip()
                if norm_sel == ":root":
                    idx_dark.update(_parse_custom_props(body))
                elif norm_sel == ':root[data-theme="light"], body.theme-light, body.light':
                    idx_light.update(_parse_custom_props(body))

        for key in INDEX_PARITY_KEYS:
            self.assertEqual(
                self.dark_props.get(key),
                idx_dark.get(key),
                f"Dark token drift for {key}: tokens.css={self.dark_props.get(key)} vs index.html={idx_dark.get(key)}",
            )
            self.assertEqual(
                self.light_props.get(key),
                idx_light.get(key),
                f"Light token drift for {key}: tokens.css={self.light_props.get(key)} vs index.html={idx_light.get(key)}",
            )

    def test_mobile_companion_shell_css_uses_valid_tokens_only(self) -> None:
        clean = _strip_comments(self.mobile_css)
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", clean), [], "No hardcoded hex colors allowed")
        self.assertEqual(re.findall(r"\brgba?\(", clean), [], "No hardcoded rgb/rgba colors allowed")
        self.assertEqual(re.findall(r"\bhsla?\(", clean), [], "No hardcoded hsl/hsla colors allowed")

        used_vars = set(re.findall(r"var\((--[a-zA-Z0-9-]+)", clean))
        defined_vars = set(self.dark_props) | set(self.light_props)
        broken = sorted(used_vars - defined_vars)
        self.assertEqual(broken, [], f"mobile-companion-shell.css references undefined tokens: {broken}")

    def test_mobile_boot_script_syntax_with_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.mobile_html, flags=re.S)
        inline_scripts = [s for s in scripts if s.strip()]
        self.assertTrue(inline_scripts, "mobile.html expected inline theme-boot script")
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "mobile_boot.js"
            out.write_text("\n;\n".join(inline_scripts), encoding="utf-8")
            res = subprocess.run([node, "--check", str(out)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"mobile.html JS syntax error:\n{res.stderr}")

    def test_monolith_freeze_strict_passes(self) -> None:
        res = subprocess.run(
            [sys.executable, str(FREEZE_SCRIPT), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"monolith-freeze --strict failed:\n{res.stdout}\n{res.stderr}")

    def test_playwright_dark_and_light_parity_iphone_and_ipad(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed in sandbox")

        handler = functools.partial(_QuietStaticHandler, directory=str(WOLFEDEN_DIR))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch()
                except Exception as exc:
                    self.skipTest(f"Chromium binary unavailable in sandbox: {exc}")

                try:
                    base = f"http://127.0.0.1:{port}"
                    token_keys = ("--bg", "--surface", "--text", "--accent")
                    read_tokens_js = """
                        (keys) => {
                            const cs = getComputedStyle(document.documentElement);
                            const out = {};
                            for (const k of keys) out[k] = cs.getPropertyValue(k).trim();
                            return out;
                        }
                    """

                    for theme in ("dark", "light"):
                        ctx_desk = browser.new_context(viewport={"width": 1280, "height": 800})
                        ctx_desk.add_init_script(f"localStorage.setItem('wolfeden_theme', '{theme}');")
                        page_desk = ctx_desk.new_page()
                        page_desk.goto(f"{base}/", wait_until="domcontentloaded")
                        page_desk.wait_for_load_state("networkidle")
                        desk_tokens = page_desk.evaluate(read_tokens_js, list(token_keys))
                        ctx_desk.close()

                        for label, vp in (("iphone", {"width": 390, "height": 844}), ("ipad", {"width": 1024, "height": 768})):
                            ctx_mob = browser.new_context(viewport=vp)
                            ctx_mob.add_init_script(f"localStorage.setItem('wolfeden_theme', '{theme}');")
                            page_mob = ctx_mob.new_page()
                            errors: list[str] = []
                            page_mob.on("pageerror", lambda err: errors.append(str(err)))
                            page_mob.on(
                                "console",
                                lambda msg: errors.append(msg.text) if msg.type == "error" else None,
                            )
                            page_mob.goto(f"{base}/mobile", wait_until="domcontentloaded")
                            page_mob.wait_for_load_state("networkidle")

                            mob_tokens = page_mob.evaluate(read_tokens_js, list(token_keys))
                            self.assertEqual(
                                mob_tokens,
                                desk_tokens,
                                f"Token parity mismatch ({theme}, {label}): mobile={mob_tokens} vs desktop={desk_tokens}",
                            )
                            overflow = page_mob.evaluate(
                                "() => document.documentElement.scrollWidth > window.innerWidth + 1"
                            )
                            self.assertFalse(overflow, f"Horizontal overflow detected on /mobile ({theme}, {label})")
                            self.assertEqual(errors, [], f"Console/page errors on /mobile ({theme}, {label}): {errors}")
                            ctx_mob.close()
                finally:
                    browser.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
