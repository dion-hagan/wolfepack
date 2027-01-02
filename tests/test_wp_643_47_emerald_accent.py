"""Tests for Living Emerald default accent and Founder Mode 4-accent toggle (`wp-643.47`)."""

from __future__ import annotations

import importlib.util
import io
import pathlib
import re
import shutil
import subprocess
import sys
import threading
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
STATIC_DIR = SITE_DIR / "static"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_643_47", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_643_47", SITE_DIR / "server.py")

from tests._isolation import launch_chromium_hermetic  # noqa: E402


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_site_643_47")
    site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=STATIC_DIR,
        out_dir=out_dir,
    )
    return out_dir


def _start_server(dist_dir: pathlib.Path, db_path: pathlib.Path) -> tuple[Any, str]:
    srv = site_server.create_server(
        dist_dir=dist_dir,
        db_path=db_path,
        host="127.0.0.1",
        port=0,
        log_stream=io.StringIO(),
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _extract_block(css_text: str, selector_substr: str) -> str:
    idx = css_text.index(selector_substr)
    brace_open = css_text.index("{", idx)
    depth = 0
    for pos in range(brace_open, len(css_text)):
        ch = css_text[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return css_text[brace_open + 1 : pos]
    raise AssertionError(f"Unclosed CSS block for {selector_substr!r}")


def _strip_copper_rules(css_text: str) -> str:
    """Remove `[data-accent="copper"]` and `@keyframes ticker-pulse-copper` blocks."""
    out: list[str] = []
    i = 0
    n = len(css_text)
    while i < n:
        brace = css_text.find("{", i)
        if brace == -1:
            out.append(css_text[i:])
            break
        header = css_text[i:brace]
        depth = 0
        j = brace
        while j < n:
            if css_text[j] == "{":
                depth += 1
            elif css_text[j] == "}":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        if 'data-accent="copper"' in header or "ticker-pulse-copper" in header:
            pass
        elif header.lstrip().startswith("@media"):
            inner = css_text[brace + 1 : j - 1]
            out.append(header + "{" + _strip_copper_rules(inner) + "}")
        else:
            out.append(header + css_text[brace:j])
        i = j
    return "".join(out)


def _strip_css_comments(css_text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)


def test_styles_default_emerald_and_founder_accent_tokens() -> None:
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")

    # Default Dark (Living Emerald Green)
    dark_default = _extract_block(css, ":root,\n[data-theme=\"dark\"]")
    for token in (
        "--accent: #34d399;",
        "--accent-strong: #5ee3b3;",
        "--accent-ink: #061b14;",
        "--accent-soft: rgba(52, 211, 153, 0.09);",
        "--accent-line: rgba(52, 211, 153, 0.48);",
        "--accent-rgb: 52, 211, 153;",
        "--accent-strong-rgb: 94, 227, 179;",
        "--amber: #34d399;",
        "--amber-soft: rgba(52, 211, 153, 0.12);",
        "--amber-border: rgba(52, 211, 153, 0.42);",
        "rgba(52, 211, 153, 0.085)",
    ):
        assert token in dark_default, f"Missing dark Emerald token {token!r}"

    # Default Light (Living Emerald Green)
    light_default = _extract_block(css, '[data-theme="light"] {')
    for token in (
        "--accent: #0e7a52;",
        "--accent-strong: #0a6040;",
        "--accent-ink: #fdfbf7;",
        "--accent-soft: rgba(14, 122, 82, 0.07);",
        "--accent-line: rgba(14, 122, 82, 0.45);",
        "--accent-rgb: 14, 122, 82;",
        "--accent-strong-rgb: 10, 96, 64;",
        "--amber: #0e7a52;",
        "--amber-soft: rgba(14, 122, 82, 0.09);",
        "--amber-border: rgba(14, 122, 82, 0.36);",
        "rgba(14, 122, 82, 0.065)",
    ):
        assert token in light_default, f"Missing light Emerald token {token!r}"

    # Founder Mode Copper / Cobalt / Violet dark + light blocks
    expected_blocks = {
        ':root[data-accent="copper"],\n[data-theme="dark"][data-accent="copper"]': (
            "--accent: #e8863e;",
            "--accent-strong: #f29a57;",
            "--accent-ink: #140c06;",
            "--accent-soft: rgba(232, 134, 62, 0.08);",
            "--accent-line: rgba(232, 134, 62, 0.48);",
            "--accent-rgb: 232, 134, 62;",
            "--accent-strong-rgb: 242, 154, 87;",
            "--amber: #f59e0b;",
            "--amber-soft: rgba(245, 158, 11, 0.12);",
            "--amber-border: rgba(245, 158, 11, 0.42);",
        ),
        '[data-theme="light"][data-accent="copper"]': (
            "--accent: #bf4f12;",
            "--accent-strong: #9e3f0c;",
            "--accent-ink: #fdfbf7;",
            "--accent-soft: rgba(191, 79, 18, 0.065);",
            "--accent-line: rgba(191, 79, 18, 0.45);",
            "--accent-rgb: 191, 79, 18;",
            "--accent-strong-rgb: 158, 63, 12;",
            "--amber: #b45309;",
            "--amber-soft: rgba(180, 83, 9, 0.09);",
            "--amber-border: rgba(180, 83, 9, 0.36);",
        ),
        ':root[data-accent="cobalt"],\n[data-theme="dark"][data-accent="cobalt"]': (
            "--accent: #5ba8ff;",
            "--accent-strong: #7dbbff;",
            "--accent-ink: #071321;",
            "--accent-soft: rgba(91, 168, 255, 0.09);",
            "--accent-line: rgba(91, 168, 255, 0.48);",
            "--accent-rgb: 91, 168, 255;",
            "--accent-strong-rgb: 125, 187, 255;",
            "--amber: #5ba8ff;",
            "--amber-soft: rgba(91, 168, 255, 0.12);",
            "--amber-border: rgba(91, 168, 255, 0.42);",
        ),
        '[data-theme="light"][data-accent="cobalt"]': (
            "--accent: #1b5fd1;",
            "--accent-strong: #144bb0;",
            "--accent-ink: #fdfbf7;",
            "--accent-soft: rgba(27, 95, 209, 0.07);",
            "--accent-line: rgba(27, 95, 209, 0.45);",
            "--accent-rgb: 27, 95, 209;",
            "--accent-strong-rgb: 20, 75, 176;",
            "--amber: #1b5fd1;",
            "--amber-soft: rgba(27, 95, 209, 0.09);",
            "--amber-border: rgba(27, 95, 209, 0.36);",
        ),
        ':root[data-accent="violet"],\n[data-theme="dark"][data-accent="violet"]': (
            "--accent: #b185ff;",
            "--accent-strong: #c6a5ff;",
            "--accent-ink: #140a24;",
            "--accent-soft: rgba(177, 133, 255, 0.09);",
            "--accent-line: rgba(177, 133, 255, 0.48);",
            "--accent-rgb: 177, 133, 255;",
            "--accent-strong-rgb: 198, 165, 255;",
            "--amber: #b185ff;",
            "--amber-soft: rgba(177, 133, 255, 0.12);",
            "--amber-border: rgba(177, 133, 255, 0.42);",
        ),
        '[data-theme="light"][data-accent="violet"]': (
            "--accent: #6b38d4;",
            "--accent-strong: #5628b5;",
            "--accent-ink: #fdfbf7;",
            "--accent-soft: rgba(107, 56, 212, 0.07);",
            "--accent-line: rgba(107, 56, 212, 0.45);",
            "--accent-rgb: 107, 56, 212;",
            "--accent-strong-rgb: 86, 40, 181;",
            "--amber: #6b38d4;",
            "--amber-soft: rgba(107, 56, 212, 0.09);",
            "--amber-border: rgba(107, 56, 212, 0.36);",
        ),
    }
    for selector, tokens in expected_blocks.items():
        block = _extract_block(css, selector)
        for token in tokens:
            assert token in block, f"Missing token {token!r} in {selector!r}"


def test_styles_zero_orange_amber_leaks_outside_copper() -> None:
    raw = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    non_copper = _strip_css_comments(_strip_copper_rules(raw)).lower()

    forbidden_patterns = (
        r"rgba\(\s*232,\s*134,\s*62",
        r"rgba\(\s*242,\s*154,\s*87",
        r"rgba\(\s*242,\s*161,\s*99",
        r"rgba\(\s*191,\s*79,\s*18",
        r"rgba\(\s*158,\s*63,\s*12",
        r"rgba\(\s*153,\s*60,\s*9",
        r"rgba\(\s*245,\s*158,\s*11",
        r"rgba\(\s*251,\s*191,\s*36",
        r"rgba\(\s*217,\s*119,\s*6",
        r"rgba\(\s*180,\s*83,\s*9",
        r"#e8863e\b",
        r"#f29a57\b",
        r"#f2a163\b",
        r"#bf4f12\b",
        r"#9e3f0c\b",
        r"#993c09\b",
        r"#f59e0b\b",
        r"#fbbf24\b",
        r"#d97706\b",
        r"#b45309\b",
        r"#93460a\b",
        r"#92400e\b",
        r"#e89c52\b",
        r"#f5b36b\b",
    )
    for pat in forbidden_patterns:
        match = re.search(pat, non_copper)
        assert match is None, f"Hardcoded orange/amber leaked outside [data-accent=\"copper\"]: {pat!r}"


def test_scripts_syntax_csp_and_allowlist(built_dist: pathlib.Path) -> None:
    node = shutil.which("node")
    for name in ("theme-init.js", "copy-editor.js"):
        js_path = STATIC_DIR / name
        raw = js_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} must not have UTF-8 BOM"
        assert b"\r" not in raw, f"{name} must use LF line endings"
        if node:
            proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
            assert proc.returncode == 0, f"node --check failed for {name}: {proc.stderr}"

    theme_init = (STATIC_DIR / "theme-init.js").read_text(encoding="utf-8")
    assert "wolfepack-theme" in theme_init
    assert "wolfepack-founder-accent" in theme_init
    assert '"copper"' in theme_init
    assert '"cobalt"' in theme_init
    assert '"violet"' in theme_init
    assert '"emerald"' not in theme_init

    editor_js = (STATIC_DIR / "copy-editor.js").read_text(encoding="utf-8")
    editor_code = re.sub(r"/\*.*?\*/", "", editor_js, flags=re.S)
    assert "<style" not in editor_code.lower()
    assert 'setAttribute("style"' not in editor_code
    accent_start = editor_js.index("function activeFounderAccent()")
    accent_end = editor_js.index("function serializeInline(")
    accent_section = editor_js[accent_start:accent_end]
    assert "innerHTML" not in accent_section
    assert "setAttribute(\"style\"" not in accent_section
    assert "<style" not in accent_section.lower()
    assert "wolfepack-founder-accent" in editor_js
    assert 'role", "group"' in editor_js
    assert "Founder accent preview (Emerald is live default)" in editor_js
    for accent_id in ("emerald", "copper", "cobalt", "violet"):
        assert f'id: "{accent_id}"' in editor_js

    # Normal public HTML must never load copy-editor.js
    landing = (built_dist / "index.html").read_text(encoding="utf-8")
    assert "copy-editor.js" not in landing
    assert "theme-init.js" in landing


def test_emerald_default_and_founder_accent_toggle_e2e(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    srv, base = _start_server(built_dist, tmp_path / "emerald_e2e.db")
    try:
        with playwright.sync_playwright() as p:
            browser = launch_chromium_hermetic(p)
            try:
                # 1. Regular visitor: Emerald default in Dark & Light, zero localStorage writes
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.goto(f"{base}/?mode=nerd", wait_until="domcontentloaded")
                accent_dark = page.evaluate(
                    "() => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()"
                )
                assert accent_dark == "#34d399"
                assert page.evaluate("() => document.documentElement.getAttribute('data-accent')") is None
                assert page.evaluate("() => localStorage.getItem('wolfepack-founder-accent')") is None

                page.evaluate("() => document.documentElement.setAttribute('data-theme', 'light')")
                accent_light = page.evaluate(
                    "() => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()"
                )
                assert accent_light == "#0e7a52"
                ctx.close()

                # 2. Founder Mode: 4-accent swatch switcher, persistence across reload, Dark/Light, Mobile overflow
                fctx = browser.new_context(viewport={"width": 1440, "height": 900})
                fpage = fctx.new_page()
                fpage.goto(f"{base}/?mode=nerd&edit=1", wait_until="networkidle")

                group = fpage.locator('[role="group"][aria-label="Founder accent preview (Emerald is live default)"]')
                group.wait_for(state="visible", timeout=5000)

                expected = {
                    "emerald": ("#34d399", "#0e7a52", None, None),
                    "copper": ("#e8863e", "#bf4f12", "copper", "copper"),
                    "cobalt": ("#5ba8ff", "#1b5fd1", "cobalt", "cobalt"),
                    "violet": ("#b185ff", "#6b38d4", "violet", "violet"),
                }
                for choice in ("copper", "cobalt", "violet"):
                    dark_hex, light_hex, attr_val, store_val = expected[choice]
                    fpage.locator(f'[data-accent-choice="{choice}"]').click()
                    assert fpage.evaluate("() => document.documentElement.getAttribute('data-accent')") == attr_val
                    assert fpage.evaluate("() => localStorage.getItem('wolfepack-founder-accent')") == store_val
                    assert fpage.locator(f'[data-accent-choice="{choice}"]').get_attribute("aria-pressed") == "true"
                    assert fpage.evaluate(
                        "() => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()"
                    ) == dark_hex
                    fpage.evaluate("() => document.documentElement.setAttribute('data-theme', 'light')")
                    assert fpage.evaluate(
                        "() => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()"
                    ) == light_hex
                    fpage.evaluate("() => document.documentElement.removeAttribute('data-theme')")

                # Reload keeps Violet with zero flash via theme-init.js
                fpage.reload(wait_until="domcontentloaded")
                assert fpage.evaluate("() => document.documentElement.getAttribute('data-accent')") == "violet"
                assert fpage.evaluate(
                    "() => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()"
                ) == "#b185ff"

                # Mobile viewport check with Founder Mode bar visible
                fpage.set_viewport_size({"width": 390, "height": 844})
                fpage.wait_for_timeout(150)
                overflow_mobile = fpage.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                assert overflow_mobile <= 1, f"Mobile horizontal overflow: {overflow_mobile}px"

                # Clicking Emerald restores clean live default (removes attr & localStorage key)
                fpage.locator('[data-accent-choice="emerald"]').click()
                assert fpage.evaluate("() => document.documentElement.getAttribute('data-accent')") is None
                assert fpage.evaluate("() => localStorage.getItem('wolfepack-founder-accent')") is None
                assert fpage.evaluate(
                    "() => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()"
                ) == "#34d399"
                assert fpage.locator('[data-accent-choice="emerald"]').get_attribute("aria-pressed") == "true"
                fctx.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
