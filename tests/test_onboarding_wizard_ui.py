"""Static contract + Playwright E2E tests for Guided First-Run Onboarding UI (wp-06a.35 Phase 2B).

Covers:
  1. Static & hygiene contracts:
     - UTF-8, no BOM, LF line endings for CSS, JS, and index.html
     - index.html links /css/onboarding-wizard.css and /js/onboarding-wizard.js (defer)
     - Zero hardcoded hex / rgb() / rgba() / hsl() color literals in onboarding-wizard.css
     - Sable's 4 mandatory contrast & touch rules present in onboarding-wizard.css:
       (1) --den-lead-crown-text used; zero `color: var(--den-lead-gold)`
       (2) --ctx-ok-fg / --ctx-warn-fg / --ctx-danger-fg on --ctx-*-bg
       (3) --muted used for body/helper copy; zero `color: var(--dim)`
       (4) color-mix(in srgb, var(--muted) 55%, var(--border-strong)) & >=44px targets
     - Strict XSS safety in onboarding-wizard.js (no innerHTML / outerHTML /
       insertAdjacentHTML / document.write)
     - `node --check packages/wolfeden/js/onboarding-wizard.js`
     - Node unit checks for pure helpers (makeClientKey, deriveProjectSlug,
       shouldAutoOpen, shouldShowResumePill, summarizeProviders)
  2. Hermetic live-server Playwright E2E across Desktop (1440x900), iPad (820x1180),
     and iPhone (390x844) in Dark & Light themes:
     - Fresh profile (`install_profile=fresh` or `?onboarding=1`) auto-opens
       #onboardingWizardModal with zero console/page errors, zero horizontal
       overflow, and >=44px touch targets on primary CTAs & close button.
     - Stepping through Welcome -> Project -> First Task -> Celebration persists
       `celebration_complete` via PATCH /api/onboarding, Enter WolfeDen cleans
       `?onboarding=1` without reload, and reloading does NOT re-open modal.
     - Dismiss flow persists `dismissed: true` and renders the calm
       #onboardingResumePill (>=44px touch height).
     - Migrated profile (`migrated_complete`) stays completely non-intrusive.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
WIZARD_CSS = WOLFEDEN_DIR / "css" / "onboarding-wizard.css"
WIZARD_JS = WOLFEDEN_DIR / "js" / "onboarding-wizard.js"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, launch_chromium_hermetic  # noqa: E402

install_test_sandbox()

import onboarding as _onboarding  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*[\s\S]*?\*/", "", css)


def _strip_js_comments(js: str) -> str:
    js = re.sub(r"/\*[\s\S]*?\*/", "", js)
    js = re.sub(r"//[^\n]*", "", js)
    return js


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed")
    with tempfile.TemporaryDirectory(prefix="wp-06a35-ui-") as tmpdir:
        run_js = pathlib.Path(tmpdir) / "run.js"
        run_js.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(run_js)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"node failed (rc={proc.returncode})\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


def _write_state(state: dict) -> pathlib.Path:
    target = _onboarding._resolve_onboarding_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8", newline="\n")
    return target


def _fresh_state() -> dict:
    st = _onboarding.default_onboarding_state()
    st["install_profile"] = "fresh"
    st["state"] = "not_started"
    st["dismissed"] = False
    return st


def _migrated_state() -> dict:
    st = _onboarding.default_onboarding_state()
    st["install_profile"] = "existing_complete"
    st["state"] = "migrated_complete"
    st["dismissed"] = False
    return st


class TestOnboardingWizardStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_html = INDEX_HTML.read_text(encoding="utf-8")
        cls.css_raw = WIZARD_CSS.read_text(encoding="utf-8")
        cls.css = _strip_css_comments(cls.css_raw)
        cls.js_raw = WIZARD_JS.read_text(encoding="utf-8")
        cls.js = _strip_js_comments(cls.js_raw)

    def test_files_exist_utf8_no_bom_lf(self) -> None:
        for path in (INDEX_HTML, WIZARD_CSS, WIZARD_JS):
            self.assertTrue(path.is_file(), f"Missing file: {path}")
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path.name}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path.name}")

    def test_index_html_links_assets_cleanly(self) -> None:
        self.assertIn('<link rel="stylesheet" href="/css/onboarding-wizard.css">', self.index_html)
        self.assertIn('<script src="/js/onboarding-wizard.js" defer></script>', self.index_html)

    def test_css_zero_hardcoded_colors_and_sable_rules(self) -> None:
        # Zero hardcoded hex / rgb / rgba / hsl colors
        self.assertIsNone(
            re.search(r"#[0-9a-fA-F]{3,8}\b", self.css),
            "Hardcoded hex color found in onboarding-wizard.css",
        )
        self.assertIsNone(
            re.search(r"\b(?:rgba?|hsla?)\s*\(", self.css, re.IGNORECASE),
            "Hardcoded rgb/rgba/hsl color found in onboarding-wizard.css",
        )

        # Sable Rule 1: --den-lead-crown-text, never color: var(--den-lead-gold)
        self.assertIn("--den-lead-crown-text", self.css)
        self.assertIsNone(
            re.search(r"color\s*:\s*var\(\s*--den-lead-gold\b", self.css),
            "Forbidden `color: var(--den-lead-gold)` found (Rule 1)",
        )

        # Sable Rule 2: --ctx-* foreground/background pairs
        for token in (
            "--ctx-ok-fg",
            "--ctx-ok-bg",
            "--ctx-warn-fg",
            "--ctx-warn-bg",
            "--ctx-danger-fg",
            "--ctx-danger-bg",
        ):
            self.assertIn(token, self.css, f"Missing Sable Rule 2 token: {token}")
        self.assertIsNone(
            re.search(r"color\s*:\s*var\(\s*--danger\b", self.css),
            "Use --ctx-danger-fg instead of raw --danger for text (Rule 2)",
        )

        # Sable Rule 3: --muted for body/helper copy, never color: var(--dim)
        self.assertIn("var(--muted)", self.css)
        self.assertIsNone(
            re.search(r"color\s*:\s*var\(\s*--dim\b", self.css),
            "Use --muted instead of --dim for body/helper copy (Rule 3)",
        )

        # Sable Rule 4: elevated interactive border & 44px touch targets
        self.assertIn("color-mix(in srgb, var(--muted) 55%, var(--border-strong))", self.css)
        self.assertIn("min-height: 44px;", self.css)
        self.assertIn("min-width: 44px;", self.css)

    def test_js_strict_xss_safety_and_public_api(self) -> None:
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(forbidden, self.js, f"Forbidden DOM sink {forbidden} in onboarding-wizard.js")
        for sym in ("WolfeDenOnboarding", "open:", "close:", "refresh:", "getState:"):
            self.assertIn(sym, self.js, f"Missing public API symbol: {sym}")

    def test_js_syntax_via_node_check(self) -> None:
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node is not installed")
        proc = subprocess.run(
            [node, "--check", str(WIZARD_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

    def test_js_pure_helpers(self) -> None:
        out = _run_node(
            "const mod = require(" + json.dumps(str(WIZARD_JS)) + ");\n"
            + """
const h = mod._internal;
const key1 = h.makeClientKey();
const key2 = h.makeClientKey();
const slug = h.deriveProjectSlug("ABCDEF1234567890");
const provEmpty = h.summarizeProviders(null);
const provReady = h.summarizeProviders({
  providers: {
    claude: { id: "claude", name: "Claude", available: true },
    "local-basalt": { id: "local-basalt", name: "Local Basalt", available: true },
    codex: { id: "codex", name: "Codex", available: false }
  }
});
console.log(JSON.stringify({
  hasApi: ["open", "close", "refresh", "getState"].every(k => typeof mod[k] === "function"),
  keysDistinct: key1.length >= 16 && key1 !== key2,
  slug,
  autoFresh: h.shouldAutoOpen({ install_profile: "fresh", state: "not_started", dismissed: false }, false),
  autoFreshDismissed: h.shouldAutoOpen({ install_profile: "fresh", state: "welcome", dismissed: true }, false),
  autoMigrated: h.shouldAutoOpen({ install_profile: "existing_complete", state: "migrated_complete", dismissed: false }, false),
  autoPreview: h.shouldAutoOpen({ install_profile: "existing_complete", state: "migrated_complete", dismissed: false }, true),
  pillDismissedFresh: h.shouldShowResumePill({ install_profile: "fresh", state: "welcome", dismissed: true }, false),
  pillMigrated: h.shouldShowResumePill({ install_profile: "existing_complete", state: "migrated_complete", dismissed: true }, false),
  provEmptyTone: provEmpty.tone,
  provReadyCount: provReady.availableCount,
  provReadyGpu: provReady.localGpuReady,
}));
"""
        )
        self.assertTrue(out["hasApi"])
        self.assertTrue(out["keysDistinct"])
        self.assertEqual(out["slug"], "first-project-abcdef12")
        self.assertTrue(out["autoFresh"])
        self.assertFalse(out["autoFreshDismissed"])
        self.assertFalse(out["autoMigrated"])
        self.assertTrue(out["autoPreview"])
        self.assertTrue(out["pillDismissedFresh"])
        self.assertFalse(out["pillMigrated"])
        self.assertEqual(out["provEmptyTone"], "warn")
        self.assertEqual(out["provReadyCount"], 2)
        self.assertTrue(out["provReadyGpu"])


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestOnboardingWizardE2E(_HermeticE2EServerMixin, unittest.TestCase):
    VIEWPORTS = (
        ("desktop", 1440, 900),
        ("ipad", 820, 1180),
        ("ios", 390, 844),
    )

    def _new_context(self, browser, width: int, height: int, theme: str):
        context = browser.new_context(viewport={"width": width, "height": height})
        context.add_init_script(
            f"""try {{
              localStorage.setItem("wolfeden_theme", "{theme}");
              localStorage.removeItem("wolfeden_color_theme");
            }} catch (_) {{}}"""
        )
        page = context.new_page()
        page_errors: list[str] = []
        console_errors: list[str] = []
        failed_requests: list[str] = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("requestfailed", lambda req: failed_requests.append(f"{req.method} {req.url} ({req.failure})"))
        return context, page, page_errors, console_errors, failed_requests

    def test_fresh_auto_open_full_flow_and_no_reopen_after_reload(self) -> None:
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for vp_name, width, height in self.VIEWPORTS:
                    for theme in ("dark", "light"):
                        label = f"full-flow/{theme}/{vp_name}"
                        _write_state(_fresh_state())
                        ctx, page, page_errors, console_errors, failed_reqs = self._new_context(browser, width, height, theme)
                        try:
                            page.goto(self.base_url + "/?onboarding=1", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_selector("#onboardingWizardBackdrop.is-open #onboardingWizardModal", state="visible", timeout=15000)
                            page.wait_for_timeout(250)

                            metrics = page.evaluate(
                                """() => {
                                  const modal = document.getElementById("onboardingWizardModal");
                                  const closeBtn = modal.querySelector(".ob-close-btn");
                                  const primaryBtn = modal.querySelector(".ob-btn-primary");
                                  return {
                                    role: modal.getAttribute("role"),
                                    ariaModal: modal.getAttribute("aria-modal"),
                                    hasLabelledBy: Boolean(modal.getAttribute("aria-labelledby")),
                                    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                    modalOverflow: modal.scrollWidth - modal.clientWidth,
                                    closeH: closeBtn ? closeBtn.getBoundingClientRect().height : 0,
                                    primaryH: primaryBtn ? primaryBtn.getBoundingClientRect().height : 0,
                                    hasHook: Boolean(
                                      window.WolfeDenOnboarding
                                      && typeof window.WolfeDenOnboarding.open === "function"
                                      && typeof window.WolfeDenOnboarding.close === "function"
                                      && typeof window.WolfeDenOnboarding.refresh === "function"
                                      && typeof window.WolfeDenOnboarding.getState === "function"
                                    ),
                                  };
                                }"""
                            )
                            self.assertEqual(metrics["role"], "dialog", label)
                            self.assertEqual(metrics["ariaModal"], "true", label)
                            self.assertTrue(metrics["hasLabelledBy"], label)
                            self.assertTrue(metrics["hasHook"], label)
                            self.assertLessEqual(metrics["overflow"], 1, f"[{label}] doc overflow: {metrics['overflow']}px")
                            self.assertLessEqual(metrics["modalOverflow"], 1, f"[{label}] modal overflow: {metrics['modalOverflow']}px")
                            self.assertGreaterEqual(metrics["closeH"], 44, f"[{label}] close btn < 44px: {metrics['closeH']}")
                            self.assertGreaterEqual(metrics["primaryH"], 44, f"[{label}] primary btn < 44px: {metrics['primaryH']}")

                            # Step 1 -> Step 2 (Project)
                            page.click('#onboardingWizardModal [data-ob-action="next"]')
                            page.wait_for_selector("#onboardingWizardModal [data-ob-action='skip-project']", state="visible", timeout=10000)

                            # Step 2 -> Step 3 (First Task) via Skip for now
                            page.click('#onboardingWizardModal [data-ob-action="skip-project"]')
                            page.wait_for_selector('#onboardingWizardModal [data-ob-action="complete"]', state="visible", timeout=10000)

                            # Step 3 -> Step 4 (Celebration)
                            page.click('#onboardingWizardModal [data-ob-action="complete"]')
                            page.wait_for_selector('#onboardingWizardModal [data-ob-action="enter"]', state="visible", timeout=10000)
                            page.wait_for_timeout(150)

                            persisted = json.loads(_onboarding._resolve_onboarding_path().read_text(encoding="utf-8"))
                            self.assertEqual(persisted["state"], "celebration_complete", label)
                            self.assertEqual(persisted["steps"]["first_task_launch"]["status"], "done", label)

                            # Enter WolfeDen strips ?onboarding=1 without reload
                            page.click('#onboardingWizardModal [data-ob-action="enter"]')
                            page.wait_for_selector("#onboardingWizardBackdrop.is-open", state="hidden", timeout=10000)
                            self.assertNotIn("onboarding=1", page.url, label)

                            # Reload does NOT re-open modal
                            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_timeout(500)
                            still_closed = page.evaluate(
                                """() => {
                                  const b = document.getElementById("onboardingWizardBackdrop");
                                  return !b || !b.classList.contains("is-open");
                                }"""
                            )
                            self.assertTrue(still_closed, f"[{label}] wizard unexpectedly re-opened after completion")
                            self.assertEqual(page_errors, [], f"[{label}] pageerrors: {page_errors}")
                            self.assertEqual(console_errors, [], f"[{label}] console errors: {console_errors} failed={failed_reqs}")
                        finally:
                            ctx.close()
            finally:
                browser.close()

    def test_dismiss_persists_and_shows_resume_pill_44px(self) -> None:
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for vp_name, width, height in self.VIEWPORTS:
                    for theme in ("dark", "light"):
                        label = f"dismiss/{theme}/{vp_name}"
                        _write_state(_fresh_state())
                        ctx, page, page_errors, console_errors, failed_reqs = self._new_context(browser, width, height, theme)
                        try:
                            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_selector("#onboardingWizardBackdrop.is-open", state="visible", timeout=15000)
                            page.click("#onboardingWizardModal .ob-close-btn")
                            page.wait_for_selector("#onboardingResumePill:not(.is-hidden)", state="visible", timeout=10000)
                            page.wait_for_timeout(150)

                            persisted = json.loads(_onboarding._resolve_onboarding_path().read_text(encoding="utf-8"))
                            self.assertTrue(persisted["dismissed"], label)
                            self.assertNotEqual(persisted["state"], "celebration_complete", label)

                            pill_info = page.evaluate(
                                """() => {
                                  const pill = document.getElementById("onboardingResumePill");
                                  const action = pill.querySelector(".ob-resume-action");
                                  const closeBtn = pill.querySelector(".ob-resume-dismiss");
                                  return {
                                    pillH: pill.getBoundingClientRect().height,
                                    actionH: action.getBoundingClientRect().height,
                                    closeH: closeBtn.getBoundingClientRect().height,
                                    text: action.textContent || "",
                                    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                  };
                                }"""
                            )
                            self.assertGreaterEqual(pill_info["pillH"], 44, f"[{label}] pill < 44px: {pill_info['pillH']}")
                            self.assertGreaterEqual(pill_info["actionH"], 44, f"[{label}] action < 44px: {pill_info['actionH']}")
                            self.assertGreaterEqual(pill_info["closeH"], 44, f"[{label}] dismiss < 44px: {pill_info['closeH']}")
                            self.assertIn("Resume Setup", pill_info["text"], label)
                            self.assertLessEqual(pill_info["overflow"], 1, f"[{label}] overflow: {pill_info['overflow']}px")
                            self.assertEqual(page_errors, [], f"[{label}] pageerrors: {page_errors}")
                            self.assertEqual(console_errors, [], f"[{label}] console errors: {console_errors} failed={failed_reqs}")
                        finally:
                            ctx.close()
            finally:
                browser.close()

    def test_migrated_profile_is_non_intrusive(self) -> None:
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for vp_name, width, height in self.VIEWPORTS:
                    for theme in ("dark", "light"):
                        label = f"migrated/{theme}/{vp_name}"
                        _write_state(_migrated_state())
                        ctx, page, page_errors, console_errors, failed_reqs = self._new_context(browser, width, height, theme)
                        try:
                            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_timeout(600)
                            info = page.evaluate(
                                """() => {
                                  const backdrop = document.getElementById("onboardingWizardBackdrop");
                                  const pill = document.getElementById("onboardingResumePill");
                                  return {
                                    modalOpen: Boolean(backdrop && backdrop.classList.contains("is-open")),
                                    pillVisible: Boolean(pill && !pill.classList.contains("is-hidden")),
                                    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                  };
                                }"""
                            )
                            self.assertFalse(info["modalOpen"], f"[{label}] migrated install opened modal")
                            self.assertFalse(info["pillVisible"], f"[{label}] migrated install showed resume pill")
                            self.assertLessEqual(info["overflow"], 1, f"[{label}] overflow: {info['overflow']}px")
                            self.assertEqual(page_errors, [], f"[{label}] pageerrors: {page_errors}")
                            self.assertEqual(console_errors, [], f"[{label}] console errors: {console_errors} failed={failed_reqs}")
                        finally:
                            ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
