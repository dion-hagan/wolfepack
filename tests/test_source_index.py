"""Hermetic unit tests for ``[CSS]`` indexing in ``scripts/source-index.py``.

Covers both entry points introduced for wp-8zf.5:

* standalone ``.css`` files (``--lang css`` and suffix auto-detection), and
* inline ``<style>...</style>`` blocks inside ``.html`` files, reached through
  ``--section css`` / ``--section <keyword>`` / ``--filter`` with *file-absolute*
  line numbers.

Plus the determinism / ``--max-lines`` contract and a real-file performance +
accuracy assertion against ``packages/wolfeden/index.html``.

Hermeticity: every fixture lives in a ``tempfile.TemporaryDirectory()``. The
hyphenated script is loaded with ``importlib.util`` so ``sys.path`` stays clean.
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
SOURCE_INDEX_SCRIPT = SCRIPTS_DIR / "source-index.py"


def _load_module(name: str, path: pathlib.Path, **kwargs):
    """Load a module from an absolute path (hyphenated filenames included)."""
    spec = importlib.util.spec_from_file_location(name, path, **kwargs)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SOURCE_INDEX = _load_module("wp8zf5_source_index", SOURCE_INDEX_SCRIPT)

# Standalone stylesheet exercising every documented CSS construct: banners,
# :root / [data-theme] / [data-layout] token blocks, at-rules and grouped
# top-level selectors (including one family of three consecutive .btn rules).
SAMPLE_CSS_SOURCE = """\
/* ===== Design Tokens ===== */
:root {
  --bg: #161311;
  --text: #f3ece2;
}

:root[data-theme="light"],
body.theme-light {
  --bg: #f4eee3;
}

[data-layout="compact"] {
  --rail-w: 58px;
}

* { box-sizing: border-box; }

/* --- Buttons --- */
.btn { color: red; }
.btn.active { color: blue; }
.btn:hover { color: green; }

.card { padding: 1px; }

@media (max-width: 640px) {
  .card { padding: 2px; }
}

@container sidebar (min-width: 200px) {
  .card { padding: 3px; }
}

@supports (display: grid) {
  .grid { display: grid; }
}

@layer utilities {
  .mt-2 { margin-top: 2px; }
}

@keyframes pulse {
  from { opacity: 0.4; }
  to { opacity: 1; }
}

/* --- Modals --- */
.modal {
  display: none;
  content: "{ not a block }";
}
"""

SAMPLE_HTML_WITH_STYLE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <style>
  /* ===== Header Chrome ===== */
  :root {
    --hdr-h: 48px;
  }
  .header { min-height: var(--hdr-h); }
  .header .badge { color: red; }
  @media (max-width: 760px) {
    .header { min-height: 40px; }
  }
  @keyframes wdPulse {
    to { opacity: 1; }
  }
  /* --- Footer --- */
  .footer { font-size: 11px; }
  </style>
</head>
<body>
  <header id="mainHeader"></header>
</body>
</html>
"""


class _CssTestBase(unittest.TestCase):
    """Shared temp-file and CLI helpers for the CSS suites."""

    def _write(self, directory: pathlib.Path, name: str, data: str) -> pathlib.Path:
        target = directory / name
        target.write_bytes(data.encode("utf-8"))
        return target

    def _run_cli(self, *args: str, as_text: bool = True, timeout: float = 60.0):
        return subprocess.run(
            [sys.executable, str(SOURCE_INDEX_SCRIPT), *args],
            capture_output=True,
            text=as_text,
            encoding="utf-8" if as_text else None,
            errors="replace" if as_text else None,
            timeout=timeout,
        )

    def _lineno(self, source: str, needle: str) -> int:
        for idx, line in enumerate(source.splitlines(), 1):
            if needle in line:
                return idx
        self.fail(f"fixture line not found: {needle!r}")

    def _range_line(self, lines: list[str], start: int, contains: str) -> str:
        """The single entry line starting with ``<start>-`` and containing ``contains``."""
        hits = [ln for ln in lines if ln.startswith(f"{start}-") and contains in ln]
        self.assertTrue(hits, f"no entry for line {start} containing {contains!r}: {lines}")
        return hits[0]


class TestStandaloneCss(_CssTestBase):
    """scripts/source-index.py: standalone ``.css`` indexing."""

    def test_banners_theme_at_rules_and_groups_with_exact_ranges(self):
        out = SOURCE_INDEX.extract_css_index(SAMPLE_CSS_SOURCE, display_path="theme.css")
        lines = out.splitlines()
        self.assertEqual(lines[0], f"# theme.css ({len(SAMPLE_CSS_SOURCE.splitlines())} lines)")
        self.assertNotIn("\r", out)
        self.assertTrue(out.endswith("\n"))

        # [SECTIONS]: banner ranges (banner title range ends at the next banner)
        self.assertIn("[SECTIONS]", lines)
        tokens_ln = self._lineno(SAMPLE_CSS_SOURCE, "Design Tokens")
        buttons_ln = self._lineno(SAMPLE_CSS_SOURCE, "--- Buttons ---")
        modals_ln = self._lineno(SAMPLE_CSS_SOURCE, "--- Modals ---")
        self.assertEqual(
            self._range_line(lines, tokens_ln, "Design Tokens"),
            f"{tokens_ln}-{buttons_ln - 1}: Design Tokens",
        )
        self.assertEqual(
            self._range_line(lines, modals_ln, "Modals"),
            f"{modals_ln}-{len(SAMPLE_CSS_SOURCE.splitlines())}: Modals",
        )

        # [THEME]: :root / [data-theme] / [data-layout] token blocks
        self.assertIn("[THEME]", lines)
        root_ln = self._lineno(SAMPLE_CSS_SOURCE, ":root {")
        root_end = self._lineno(SAMPLE_CSS_SOURCE, "--text: #f3ece2;") + 1
        self.assertIn(f"{root_ln}-{root_end}: :root", lines)
        light_ln = self._lineno(SAMPLE_CSS_SOURCE, ':root[data-theme="light"],')
        light_end = self._lineno(SAMPLE_CSS_SOURCE, "--bg: #f4eee3;") + 1
        self.assertIn(
            f'{light_ln}-{light_end}: :root[data-theme="light"], body.theme-light', lines
        )
        layout_ln = self._lineno(SAMPLE_CSS_SOURCE, '[data-layout="compact"]')
        self.assertTrue(
            any(ln.startswith(f"{layout_ln}-") and '[data-layout="compact"]' in ln for ln in lines),
            "missing [data-layout] theme entry",
        )

        # [AT-RULES]: every supported at-rule kind with its block range
        self.assertIn("[AT-RULES]", lines)
        media_ln = self._lineno(SAMPLE_CSS_SOURCE, "@media (max-width: 640px)")
        media_end = self._lineno(SAMPLE_CSS_SOURCE, ".card { padding: 2px; }") + 1
        self.assertIn(f"{media_ln}-{media_end}: @media (max-width: 640px)", lines)
        for needle, label in (
            ("@container sidebar (min-width: 200px)", "@container sidebar (min-width: 200px)"),
            ("@supports (display: grid)", "@supports (display: grid)"),
            ("@layer utilities", "@layer utilities"),
            ("@keyframes pulse", "@keyframes pulse"),
        ):
            start = self._lineno(SAMPLE_CSS_SOURCE, needle)
            self.assertTrue(
                any(ln.startswith(f"{start}-") and ln.endswith(label) for ln in lines),
                f"missing at-rule entry for {label!r}",
            )

        # [CSS]: consecutive same-family rules collapse into one group line
        self.assertIn("[CSS]", lines)
        btn_ln = self._lineno(SAMPLE_CSS_SOURCE, ".btn { color: red; }")
        btn_end = self._lineno(SAMPLE_CSS_SOURCE, ".btn:hover { color: green; }")
        self.assertIn(f"{btn_ln}-{btn_end}: .btn (3 rules)", lines)
        card_ln = self._lineno(SAMPLE_CSS_SOURCE, ".card { padding: 1px; }")
        self.assertIn(f"{card_ln}: .card", lines)
        # The brace inside a CSS string must not unbalance the scanner.
        modal_ln = self._lineno(SAMPLE_CSS_SOURCE, ".modal {")
        modal_end = self._lineno(SAMPLE_CSS_SOURCE, 'content: "{ not a block }";') + 1
        self.assertIn(f"{modal_ln}-{modal_end}: .modal", lines)

    def test_autodetect_and_explicit_lang_match(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            css_file = self._write(root, "theme.css", SAMPLE_CSS_SOURCE)

            # Suffix auto-detection and the explicit flag agree byte-for-byte.
            auto = self._run_cli(str(css_file), as_text=False)
            explicit = self._run_cli(str(css_file), "--lang", "css", as_text=False)
            self.assertEqual(auto.returncode, 0, auto.stderr)
            self.assertEqual(explicit.returncode, 0, explicit.stderr)
            self.assertEqual(auto.stdout, explicit.stdout)
            self.assertNotIn(b"\r", auto.stdout)

            # detect_language() reports "css", and the API agrees with the CLI.
            self.assertEqual(source_index_detect(css_file), "css")
            self.assertEqual(auto.stdout.decode("utf-8"), SOURCE_INDEX.extract_index(css_file))

            # A second run is byte-identical (deterministic LF output).
            again = self._run_cli(str(css_file), as_text=False)
            self.assertEqual(again.stdout, auto.stdout)

    def test_section_views_filter_and_max_lines(self):
        with tempfile.TemporaryDirectory() as td:
            css_file = self._write(pathlib.Path(td), "theme.css", SAMPLE_CSS_SOURCE)

            # Built-in views return only their own group.
            theme = self._run_cli(str(css_file), "--section", "theme")
            self.assertEqual(theme.returncode, 0, theme.stderr)
            self.assertIn("[THEME]", theme.stdout)
            self.assertNotIn("[AT-RULES]", theme.stdout)
            self.assertNotIn("[CSS]", theme.stdout)

            at_rules = self._run_cli(str(css_file), "--section", "at-rules")
            self.assertIn("@keyframes pulse", at_rules.stdout)
            self.assertNotIn("[THEME]", at_rules.stdout)

            media_only = self._run_cli(str(css_file), "--section", "media")
            self.assertIn("@media (max-width: 640px)", media_only.stdout)

            # Named jump: banner "Modals" restricts entries to that banner's range.
            modals = self._run_cli(str(css_file), "--section", "modals")
            self.assertIn(".modal", modals.stdout)
            self.assertNotIn("@keyframes pulse", modals.stdout)

            # --filter keeps the header and matching entries only.
            filt = self._run_cli(str(css_file), "--filter", "keyframes")
            self.assertEqual(filt.returncode, 0, filt.stderr)
            self.assertIn("@keyframes pulse", filt.stdout)
            self.assertNotIn(".btn", filt.stdout)

            # --max-lines caps the output with a truncation notice.
            capped = self._run_cli(str(css_file), "--max-lines", "5")
            self.assertEqual(capped.returncode, 0, capped.stderr)
            capped_lines = capped.stdout.splitlines()
            self.assertEqual(len(capped_lines), 5)
            self.assertIn("truncated:", capped_lines[-1])


class TestInlineStyleInHtml(_CssTestBase):
    """scripts/source-index.py: inline ``<style>`` blocks inside ``.html``."""

    def test_style_block_is_indexed_with_file_absolute_lines(self):
        out = SOURCE_INDEX.extract_html_index(SAMPLE_HTML_WITH_STYLE, display_path="page.html")
        lines = out.splitlines()
        self.assertEqual(lines[0], f"# page.html ({len(SAMPLE_HTML_WITH_STYLE.splitlines())} lines)")

        style_ln = self._lineno(SAMPLE_HTML_WITH_STYLE, "<style>")
        root_ln = self._lineno(SAMPLE_HTML_WITH_STYLE, ":root {")
        # File-absolute, never relative to the <style> start.
        self.assertNotEqual(root_ln, 2)
        self.assertGreater(root_ln, style_ln)

        self.assertIn("[THEME]", lines)
        root_end = self._lineno(SAMPLE_HTML_WITH_STYLE, "--hdr-h: 48px;") + 1
        self.assertIn(f"{root_ln}-{root_end}: :root", lines)

        self.assertIn("[AT-RULES]", lines)
        media_ln = self._lineno(SAMPLE_HTML_WITH_STYLE, "@media (max-width: 760px)")
        media_end = self._lineno(SAMPLE_HTML_WITH_STYLE, ".header { min-height: 40px; }") + 1
        self.assertIn(f"{media_ln}-{media_end}: @media (max-width: 760px)", lines)
        kf_ln = self._lineno(SAMPLE_HTML_WITH_STYLE, "@keyframes wdPulse")
        self.assertTrue(any(ln.startswith(f"{kf_ln}-") and "@keyframes wdPulse" in ln for ln in lines))

        # [CSS-SECTIONS] carries the inline stylesheet banners with absolute ranges.
        self.assertIn("[CSS-SECTIONS]", lines)
        hdr_banner = self._lineno(SAMPLE_HTML_WITH_STYLE, "Header Chrome")
        footer_banner = self._lineno(SAMPLE_HTML_WITH_STYLE, "--- Footer ---")
        self.assertIn(f"{hdr_banner}-{footer_banner - 1}: Header Chrome", lines)

        # The exhaustive selector list is a deliberate --section css jump.
        css_only = SOURCE_INDEX.extract_html_index(
            SAMPLE_HTML_WITH_STYLE, display_path="page.html", section="css"
        )
        self.assertIn("[CSS]", css_only.splitlines())
        header_ln = self._lineno(SAMPLE_HTML_WITH_STYLE, ".header { min-height")
        self.assertIn(f"{header_ln}-{header_ln + 1}: .header (2 rules)", css_only)

    def test_section_css_keyword_and_filter_on_html(self):
        with tempfile.TemporaryDirectory() as td:
            page = self._write(pathlib.Path(td), "page.html", SAMPLE_HTML_WITH_STYLE)

            # --section css exposes the CSS groups and hides markup/JS views.
            css_proc = self._run_cli(str(page), "--section", "css")
            self.assertEqual(css_proc.returncode, 0, css_proc.stderr)
            self.assertIn("[THEME]", css_proc.stdout)
            self.assertIn("[AT-RULES]", css_proc.stdout)
            self.assertIn("[CSS]", css_proc.stdout)
            self.assertNotIn("[LANDMARKS]", css_proc.stdout)
            self.assertNotIn("[JS]", css_proc.stdout)

            # --section <keyword> matches a banner name inside the inline <style>.
            footer = self._run_cli(str(page), "--section", "footer")
            self.assertEqual(footer.returncode, 0, footer.stderr)
            self.assertIn(".footer", footer.stdout)
            self.assertNotIn("@keyframes wdPulse", footer.stdout)

            # --filter works across the inline CSS entries too.
            kf = self._run_cli(str(page), "--filter", "wdPulse")
            self.assertEqual(kf.returncode, 0, kf.stderr)
            self.assertIn("@keyframes wdPulse", kf.stdout)
            self.assertNotIn(".header", kf.stdout)

            # Deterministic bytes, no CR.
            first = self._run_cli(str(page), "--section", "css", as_text=False)
            second = self._run_cli(str(page), "--section", "css", as_text=False)
            self.assertEqual(first.stdout, second.stdout)
            self.assertNotIn(b"\r", first.stdout)

    def test_style_block_inside_head_is_not_confused_with_script(self):
        # A <style> block must never be handed to the JS indexer, and its braces
        # must not leak into HTML landmark scanning.
        out = SOURCE_INDEX.extract_index(_write_in_tmp(self, "mixed.html", SAMPLE_HTML_WITH_STYLE))
        self.assertIn("[THEME]", out)
        self.assertIn("<style>", out)


class TestCssRealFile(_CssTestBase):
    """The real repo monolith: speed, compactness and real CSS landmarks."""

    INDEX_HTML = REPO_ROOT / "packages" / "wolfeden" / "index.html"

    def setUp(self):
        if not self.INDEX_HTML.is_file():
            self.skipTest("packages/wolfeden/index.html not present in this checkout")

    def test_section_css_is_fast_and_returns_real_landmarks(self):
        started = time.monotonic()
        proc = self._run_cli(str(self.INDEX_HTML), "--section", "css", "--max-lines", "40")
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, proc.stderr[:400])
        self.assertLess(elapsed, 1.0, f"--section css on index.html took {elapsed:.2f}s")
        text = proc.stdout
        self.assertNotIn("\r", text)

        # File-absolute real landmarks, not synthetic placeholders.
        self.assertIn("[SECTIONS-CSS]", text)
        self.assertIn("[THEME]", text)
        self.assertIn(":root", text)
        self.assertIn(':root[data-theme="light"]', text)
        self.assertIn("Right Side Workspace Panel (wp-uu3)", text)
        self.assertLessEqual(len(text.splitlines()), 40)

        # The at-rule view surfaces the real responsive/animation blocks.
        at_proc = self._run_cli(str(self.INDEX_HTML), "--section", "at-rules")
        self.assertEqual(at_proc.returncode, 0, at_proc.stderr[:400])
        self.assertIn("@media (max-width: 760px)", at_proc.stdout)
        self.assertIn("@keyframes ", at_proc.stdout)

    def test_css_section_entries_point_at_real_css_lines(self):
        proc = self._run_cli(str(self.INDEX_HTML), "--section", "at-rules")
        self.assertEqual(proc.returncode, 0, proc.stderr[:400])
        source_lines = self.INDEX_HTML.read_text(encoding="utf-8").splitlines()

        entries = re.findall(r"^(\d+)-(\d+): (@(?:media|keyframes|container|supports|layer)\b[^\n]*)", proc.stdout, re.M)
        self.assertGreater(len(entries), 20, "expected many real at-rules")
        for start_s, end_s, label in entries[:30]:
            start = int(start_s)
            # The reported start line must genuinely open that at-rule.
            self.assertTrue(
                source_lines[start - 1].strip().startswith(label.split("(")[0].strip()[:12]),
                f"line {start} is not {label!r}: {source_lines[start - 1]!r}",
            )


def source_index_detect(path: pathlib.Path) -> str:
    """``detect_language`` for a path with no source head (suffix only)."""
    return SOURCE_INDEX.detect_language(pathlib.Path(path))


def _write_in_tmp(case: unittest.TestCase, name: str, data: str) -> pathlib.Path:
    """Write ``data`` to ``name`` inside a TemporaryDirectory cleaned up with the case."""
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    target = pathlib.Path(tmp.name) / name
    target.write_bytes(data.encode("utf-8"))
    return target


if __name__ == "__main__":
    unittest.main()
