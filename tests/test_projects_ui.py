#!/usr/bin/env python3
"""Track 1 Milestone 4 test suite: Projects UI (rail, context header, drawer, composer).

Two test classes:
1. `TestProjectsUIStructure` — fast static checks on `packages/wolfeden/index.html`
   (file hygiene + `node --check`, M4 markup ids, project modal v2 fields, mobile rail
   CSS + desktop grid invariants).
2. `TestProjectsUIPlaywrightE2E` — live-server Playwright end-to-end tests against a
   hermetic `WolfeDenServer` (100% isolated temp dirs, no real user state). One shared
   headless Chromium browser; every test collects console errors + page errors and
   asserts zero (favicon/service-worker and inline-handled API 4xx resource messages
   excluded — genuine JS exceptions always fail).
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _extract_media_blocks(css: str, query_fragment: str) -> str:
    """Return concatenated bodies of all @media blocks matching query_fragment."""
    out: list[str] = []
    idx = 0
    while True:
        pos = css.find("@media", idx)
        if pos == -1:
            break
        brace = css.find("{", pos)
        if brace == -1:
            break
        header = css[pos:brace]
        depth = 1
        cur = brace + 1
        while cur < len(css) and depth > 0:
            ch = css[cur]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            cur += 1
        body = css[brace + 1 : cur - 1]
        if query_fragment in header:
            out.append(body)
        idx = cur
    return "\n".join(out)


def _extract_inline_js(text: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", text, re.S))


# ---------------------------------------------------------------------------
# 1. Static structure tests
# ---------------------------------------------------------------------------


class TestProjectsUIStructure(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.text = cls.raw.decode("utf-8")
        cls.js = _extract_inline_js(cls.text)
        m = re.search(r"<style[^>]*>(.*?)</style>", cls.text, re.S)
        assert m is not None, "index.html missing <style> block"
        cls.css = m.group(1)

    def test_index_hygiene_and_js_syntax(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir) / "projects_ui_inline.js"
            out.write_text(self.js, encoding="utf-8", newline="\n")
            res = subprocess.run([node, "--check", str(out)], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, "index.html inline JS syntax error:\n" + res.stderr)

    def test_project_rail_and_context_header_markup(self) -> None:
        for dom_id in (
            "projectRail",
            "railAllProjectsBtn",
            "projectRailList",
            "railNewProjectBtn",
            "railBridgeLogBtn",
            "projectContextHeader",
            "stackProposalBanner",
            "projectModal",
            "projectDrawer",
            "composerAutocomplete",
            "composerBridgeStrip",
        ):
            self.assertIn(f'id="{dom_id}"', self.text, f"missing #{dom_id} markup")
        # Drawer pills + composer controls are rendered by JS template strings.
        for dom_id in (
            "projDrawerMemoryBtn",
            "projDrawerPermsBtn",
            "projDrawerFenceBtn",
            "projDrawerBridgeBtn",
            "projMemEditor",
            "fenceAckAllBtn",
            "replyInput",
            "replySend",
        ):
            self.assertIn(f'id="{dom_id}"', self.text, f"missing #{dom_id} in markup/JS")

    def test_project_modal_supports_all_v2_fields(self) -> None:
        for dom_id in (
            "pmNameInput",
            "pmRootCwdInput",
            "pmExtraDirsList",
            "pmAddExtraDirBtn",
            "pmIsolationSelect",
            "pmLeadAlphaSelect",
            "pmModelStackSelect",
            "pmPermModeSelect",
            "pmRepoSlugInput",
            "pmCheckCmdInput",
            "pmColorSelect",
        ):
            self.assertIn(f'id="{dom_id}"', self.text, f"project modal missing #{dom_id}")
        # Extra dir rows carry a path input + ro/rw mode select.
        self.assertIn("pm-extra-path", self.text)
        self.assertIn("pm-extra-mode", self.text)
        self.assertIn('value="ro"', self.text)
        self.assertIn('value="rw"', self.text)
        # Isolation + delegation options cover the v2 spec values.
        for val in ("write_fenced", "strict", "advisory", "beta_delegated", "alpha_auto", "human_only"):
            self.assertIn(f'"{val}"', self.text, f"missing option value {val}")

    def test_mobile_rail_css_and_desktop_invariants(self) -> None:
        # Desktop: 3-column grid with the 58px project rail.
        self.assertRegex(self.css, r"\.app\s*\{[^}]*grid-template-columns:\s*58px 356px 1fr")
        self.assertIn(".project-rail {", self.css)
        css_820 = _extract_media_blocks(self.css, "max-width: 820px")
        # Mobile: rail flips to a horizontal strip and scrolls on x only.
        self.assertRegex(css_820, r"\.project-rail\s*\{[^}]*flex-direction:\s*row")
        self.assertRegex(css_820, r"\.project-rail\s*\{[^}]*overflow-x:\s*auto")
        self.assertRegex(css_820, r"\.project-rail-list\s*\{[^}]*flex-direction:\s*row")
        self.assertRegex(css_820, r"\.app,\s*\n\s*\.app\.sidebar-collapsed\s*\{[^}]*grid-template-columns:\s*1fr")
        # The 640px query must close before the M4 rail block: tablets at 641-820px
        # get the compact rail too (regression guard: rail CSS once leaked into 640px).
        m_640 = re.search(r"@media \(max-width: 640px\)\s*\{", self.css)
        self.assertIsNotNone(m_640)
        body_640 = _extract_media_blocks(self.css, "max-width: 640px")
        self.assertNotIn(".project-rail {", body_640)
        after_640 = self.css[m_640.end() :]
        m_rail = re.search(r"\.project-rail\s*\{", after_640)
        self.assertIsNotNone(m_rail)
        between = after_640[: m_rail.start()]
        self.assertIn("max-width: 820px", between, "M4 rail CSS must live in the 820px query")


# ---------------------------------------------------------------------------
# 2. Hermetic server mixin for Playwright E2E
# ---------------------------------------------------------------------------


class _HermeticM4Mixin:
    """Isolate all WolfeDen state in a TemporaryDirectory and serve it on 127.0.0.1."""

    def _setup_hermetic_server(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"

        self.repo_bs = self.root / "repo_beatstash"
        self.repo_bs.mkdir(parents=True, exist_ok=True)
        self.repo_wp = self.root / "repo_wolfepack"
        self.repo_wp.mkdir(parents=True, exist_ok=True)
        self.repo_gm = self.root / "repo_gamma"
        self.repo_gm.mkdir(parents=True, exist_ok=True)
        self.external_dir = self.root / "external_notes"
        self.external_dir.mkdir(parents=True, exist_ok=True)
        (self.external_dir / "notes.md").write_text("external leak target\n", encoding="utf-8", newline="\n")
        (self.repo_bs / ".wolfepack").mkdir(parents=True, exist_ok=True)
        (self.repo_bs / ".wolfepack" / "MEMORY.md").write_text(
            "# BeatStash in-repo memory\nSample read-only project memory seeded by tests.\n",
            encoding="utf-8",
            newline="\n",
        )

        _write_json(self.config_path, {
            "warm_sessions_enabled": True,
            "archived_ids": ["harness:archived-bs"],
            "pinned_ids": ["harness:sara-bs"],
        })
        _write_json(self.alphas_path, {
            "alphas": [
                {"handle": "sara", "name": "Sara", "gender": "she/her", "traits": [], "model": "claude-opus"},
                {"handle": "wolfe", "name": "Wolfe", "gender": "he/him", "traits": [], "model": "claude-opus"},
            ]
        })
        _write_json(self.profiles_path, {
            "profiles": [
                {"id": "claude", "name": "Claude Pack", "slots": {}},
                {"id": "neon", "name": "Neon Pack", "slots": {}},
                {"id": "codex", "name": "Codex Pack", "slots": {}},
                {"id": "hybrid", "name": "Hybrid Pack", "slots": {}},
            ]
        })

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        if hasattr(_council, "COUNCILS_PATH"):
            self._stack.enter_context(
                mock.patch.object(_council, "COUNCILS_PATH", self.root / "wolfeden-councils.json")
            )
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
            )
        if hasattr(_server, "_fetch_repo_prs_sync"):
            self._stack.enter_context(
                mock.patch.object(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
            )
        self._stack.enter_context(mock.patch.dict(os.environ, {
            "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
            "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
            "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
        }))

        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()

        self.bs, _ = _projects.create_project({
            "name": "BeatStash",
            "slug": "beatstash",
            "root_cwd": str(self.repo_bs),
            "lead_alpha_handle": "sara",
            "model_stack_id": "claude",
            "isolation_mode": "write_fenced",
        })
        self.wp, _ = _projects.create_project({
            "name": "WolfePack",
            "slug": "wolfepack",
            "root_cwd": str(self.repo_wp),
            "lead_alpha_handle": "sara",
            "model_stack_id": "neon",
            "isolation_mode": "write_fenced",
        })

        self._seed_harness_session(
            "sara-bs", label="Sara", role="alpha", cwd=self.repo_bs, project_id=self.bs["id"]
        )
        self._seed_harness_session(
            "beta-bs", label="Beta BS", role="beta", cwd=self.repo_bs, project_id=self.bs["id"],
            parent_session_id="harness:sara-bs",
        )
        self._seed_harness_session(
            "sara-wp", label="Sara", role="alpha", cwd=self.repo_wp, project_id=self.wp["id"]
        )
        self._seed_harness_session(
            "pup-wp", label="Pup WP", role="pup", cwd=self.repo_wp, project_id=self.wp["id"],
            parent_session_id="harness:sara-wp",
        )
        self._seed_harness_session(
            "archived-bs", label="Old Archived BS", role="pup", cwd=self.repo_bs, project_id=self.bs["id"]
        )
        _projects.set_project_lead_seat(
            self.bs["id"], lead_alpha_handle="sara", lead_thread_id="harness:sara-bs"
        )
        _projects.set_project_lead_seat(
            self.wp["id"], lead_alpha_handle="sara", lead_thread_id="harness:sara-wp"
        )

        _projects.propose_model_stack(self.bs["id"], {
            "proposed_stack_id": "neon",
            "proposed_by_alpha": "sara",
            "rationale": "Claude weekly quota at 88%",
            "est_cost_impact": "Saves ~$12/wk",
        })
        _projects.append_fence_event(self.bs["id"], {
            "tool": "Read",
            "target_path": str(self.external_dir / "notes.md"),
            "kind": "read_outside_fence",
        })
        _permissions.add_project_permission_rule(
            self.bs["id"], "Bash(pytest:*)", actor_tier="beta", reason="Unit test runner"
        )
        _bridge.create_bridge_message(
            self.bs,
            {"kind": "question", "subject": "Sync API contract", "body": "Please verify v2 payload"},
            mode="inbox",
            from_project_id=self.wp["id"],
            from_project_name="WolfePack",
            from_alpha_handle="sara",
            from_thread_id="harness:sara-wp",
            to_thread_id="harness:sara-bs",
        )

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _teardown_hermetic_server(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()
        self._stack.close()
        self._tmp.cleanup()

    def _seed_harness_session(
        self,
        run_id: str,
        *,
        label: str,
        role: str,
        cwd: pathlib.Path,
        project_id: str,
        parent_session_id: str = "",
        status: str = "done",
    ) -> str:
        meta = {
            "run_id": run_id,
            "label": label,
            "role": role,
            "model": "deepseek",
            "resolved_model": "OpenRouter/deepseek/deepseek-v4.1-flash",
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "status": status,
            "session_id": f"11111111-1111-4111-8111-{abs(hash(run_id)) % 10**12:012d}",
            "started_at": "2026-12-18T10:00:00Z",
            "updated_at": "2026-12-18T10:01:00Z",
            "project_id": project_id,
        }
        if parent_session_id:
            meta["parent_session_id"] = parent_session_id
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8", newline="\n")
        tid = f"harness:{run_id}"
        _projects.assign_thread_project(tid, project_id)
        return tid

    def _api_get(self, path: str):
        return self.page.evaluate(
            "async (p) => { const r = await fetch(p); return await r.json(); }", path
        )

    def _project_by_slug(self, slug: str):
        data = self._api_get("/api/projects")
        for p in data.get("projects", []):
            if p.get("slug") == slug:
                return p
        return None

    def _sidebar_text(self) -> str:
        return self.page.inner_text("#sessionList")

    def _drain_ui_errors(self, ctx: unittest.TestCase) -> None:
        """Assert zero page errors / console errors (benign resource 404s excluded)."""
        console_bad = []
        for entry in self._console_msgs:
            if entry["type"] != "error":
                continue
            text = entry["text"]
            low = text.lower()
            if "favicon" in low or "sw.js" in low or "service_worker" in low:
                continue
            console_bad.append(text)
        page_errs = list(self._page_errors)
        self._console_msgs.clear()
        self._page_errors.clear()
        ctx.assertEqual(page_errs, [], f"uncaught page errors: {page_errs}")
        ctx.assertEqual(console_bad, [], f"console errors: {console_bad}")

    def _click_rail_project(self, project_id: str) -> None:
        self.page.click(f'#projectRailList [data-rail-project="{project_id}"]')
        self.page.wait_for_selector("#projectContextHeader .ctx-name", timeout=10000)

    def _back_to_all_projects(self) -> None:
        self.page.click("#railAllProjectsBtn")
        self.page.wait_for_function(
            "() => !document.querySelector('#projectContextHeader') ||"
            " document.querySelector('#projectContextHeader').style.display === 'none'",
            timeout=10000,
        )

    def _open_drawer(self, pill_id: str, pane_selector: str) -> None:
        self.page.click(f"#{pill_id}")
        self.page.wait_for_selector("#projectDrawer.open", timeout=10000)
        self.page.wait_for_selector(pane_selector, timeout=10000)


# ---------------------------------------------------------------------------
# 3. Playwright E2E tests
# ---------------------------------------------------------------------------

# --- M4-E2E-PART-A ---


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestProjectsUIPlaywrightE2E(_HermeticM4Mixin, unittest.TestCase):
    """Live-server E2E: one shared Chromium, a fresh hermetic server per test."""

    _pw = None
    _browser = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._browser is not None:
            cls._browser.close()
        if cls._pw is not None:
            cls._pw.stop()

    def setUp(self) -> None:
        self._setup_hermetic_server()
        self._context = self._browser.new_context(viewport={"width": 1440, "height": 900})
        self.page = self._context.new_page()
        self._console_msgs = []
        self._page_errors = []
        self.page.on(
            "console",
            lambda msg: self._console_msgs.append({"type": msg.type, "text": msg.text}),
        )
        self.page.on("pageerror", lambda err: self._page_errors.append(str(err)))

    def tearDown(self) -> None:
        self._drain_ui_errors(self)
        try:
            self._context.close()
        finally:
            self._teardown_hermetic_server()

    def _goto(self) -> None:
        self.page.goto(self.base_url + "/", wait_until="domcontentloaded")
        self.page.wait_for_selector("#sessionList .session-item, #sessionList > div", timeout=20000)
        self.page.wait_for_selector('#projectRailList .rail-tile', timeout=10000)

    # --- 1. Rail scoping, reused-alpha badging, archive/pin persistence ---

    def test_project_rail_scoping_reused_alpha_badging_and_archive_persistence(self) -> None:
        self._goto()
        # All tile + both project tiles with unread badge and alert dot on BeatStash.
        tiles = self.page.locator("#projectRailList .rail-tile")
        tiles.first.wait_for(timeout=10000)
        self.assertEqual(tiles.count(), 2, "expected BeatStash + WolfePack rail tiles")
        bs_tile = self.page.locator(f'[data-rail-project="{self.bs["id"]}"]')
        self.assertEqual(bs_tile.locator(".rail-inbox-badge").inner_text().strip(), "1")
        self.assertEqual(bs_tile.locator(".rail-alert-dot").count(), 1)
        wp_tile = self.page.locator(f'[data-rail-project="{self.wp["id"]}"]')
        self.assertEqual(wp_tile.locator(".rail-inbox-badge").count(), 0)

        # All-Projects view shows BOTH Sara seats with " · Project" badging.
        self.page.wait_for_selector('.session-label[data-reused-alpha="1"]', timeout=10000)
        sidebar_all = self._sidebar_text()
        self.assertIn("Sara · BeatStash", sidebar_all)
        self.assertIn("Sara · WolfePack", sidebar_all)

        # Click BeatStash -> sidebar scopes strictly; Sara label is clean.
        bs_tile.click()
        self.page.wait_for_selector("#projectContextHeader .ctx-name", timeout=10000)
        sidebar_bs = self._sidebar_text()
        self.assertIn("Beta BS", sidebar_bs)
        self.assertNotIn("Pup WP", sidebar_bs)
        self.assertNotIn("Sara · BeatStash", sidebar_bs)
        self.assertRegex(sidebar_bs, r"(^|\s)Sara(\s|$|·)")

        # Context header: name, cwd, stack select, isolation badge, drawer pills.
        self.assertTrue(self.page.is_visible("#projectContextHeader"))
        header_txt = self.page.inner_text("#projectContextHeader")
        self.assertIn("BeatStash", header_txt)
        self.assertIn(str(self.repo_bs), header_txt)
        self.assertEqual(
            self.page.locator("#projStackSelect").input_value(), "claude"
        )
        self.assertIn("Write-Fenced", self.page.inner_text("#projIsolationBadge"))
        for pill in ("projDrawerMemoryBtn", "projDrawerPermsBtn", "projDrawerFenceBtn", "projDrawerBridgeBtn"):
            self.assertTrue(self.page.is_visible(f"#{pill}"), f"#{pill} not visible")

        # Back to All, then BeatStash again: archive + pin survive the rail switch.
        self._back_to_all_projects()
        self._click_rail_project(self.bs["id"])
        sidebar_bs2 = self._sidebar_text()
        self.assertNotIn("Old Archived BS", sidebar_bs2, "archived thread leaked into active list")
        self.assertEqual(self.page.locator(".row-pin-mark").count(), 1, "pinned Sara row lost its pin mark")

        self._back_to_all_projects()

# --- M4-E2E-PART-B ---

    # --- 2. Stack proposal approve -----------------------------------------

    def test_stack_proposal_approve_updates_model_stack(self) -> None:
        self._goto()
        self._click_rail_project(self.bs["id"])
        self.page.wait_for_selector("#stackProposalBanner .sp-body", timeout=10000)
        banner_txt = self.page.inner_text("#stackProposalBanner")
        self.assertIn("Neon Pack", banner_txt)
        self.assertIn("Claude weekly quota at 88%", banner_txt)
        self.assertIn("Saves ~$12/wk", banner_txt)
        self.assertIn("@sara", banner_txt)

        self.page.click('[data-stack-proposal-decision="approve"]')
        self.page.wait_for_function(
            "() => { const b = document.getElementById('stackProposalBanner');"
            " return b && b.style.display === 'none'; }",
            timeout=10000,
        )
        self.assertEqual(self.page.locator("#projStackSelect").input_value(), "neon")
        proj = self._project_by_slug("beatstash")
        self.assertEqual(proj["model_stack_id"], "neon")
        self.assertIsNone(proj.get("pending_stack_proposal"))

    # --- 3. Project create modal + memory drawer ---------------------------

    def test_project_create_modal_and_memory_drawer(self) -> None:
        self._goto()
        self.page.click("#railNewProjectBtn")
        self.page.wait_for_selector("#projectModal.open", timeout=10000)
        self.page.fill("#pmNameInput", "GammaApp")
        self.page.fill("#pmRootCwdInput", str(self.repo_gm))
        self.page.select_option("#pmIsolationSelect", "strict")
        self.page.select_option("#pmLeadAlphaSelect", "wolfe")
        self.page.select_option("#pmModelStackSelect", "codex")
        self.page.select_option("#pmPermModeSelect", "alpha_auto")
        self.page.fill("#pmRepoSlugInput", "org/gamma")
        self.page.fill("#pmCheckCmdInput", "pytest")
        self.page.click("#pmAddExtraDirBtn")
        self.page.fill("#pmExtraDirsList .pm-extra-dir-row .pm-extra-path", str(self.external_dir))
        self.page.select_option("#pmExtraDirsList .pm-extra-dir-row .pm-extra-mode", "ro")
        self.page.click("#saveProjectModalBtn")
        self.page.wait_for_selector("#projectModal.open", state="detached", timeout=10000)

        gamma_tile = self.page.locator(
            '#projectRailList .rail-tile[title^="GammaApp"]'
        )
        gamma_tile.wait_for(timeout=10000)
        gamma = self._project_by_slug("gammaapp")
        self.assertIsNotNone(gamma, "GammaApp not persisted on server")
        self.assertEqual(gamma["isolation_mode"], "strict")
        self.assertEqual(gamma["lead_alpha_handle"], "wolfe")
        self.assertEqual(gamma["model_stack_id"], "codex")
        self.assertEqual(gamma["permission_delegation"]["mode"], "alpha_auto")
        self.assertEqual(gamma["repo_slug"], "org/gamma")
        self.assertEqual(gamma["check_cmd"], "pytest")
        self.assertEqual(os.path.normpath(gamma["extra_dirs"][0]["path"]), os.path.normpath(str(self.external_dir)))
        self.assertEqual(gamma["extra_dirs"][0]["mode"], "ro")

        # Memory drawer on BeatStash: in-repo preview + live tokens + save.
        self._click_rail_project(self.bs["id"])
        self._open_drawer("projDrawerMemoryBtn", "#projDrawerPaneMemory #projMemEditor")
        drawer_txt = self.page.inner_text("#projDrawerPaneMemory")
        self.assertIn("in-repo memory", drawer_txt.lower())
        self.assertIn(".wolfepack/memory.md", drawer_txt.lower().replace("\\", "/"))
        self.assertIn("Sample read-only project memory", drawer_txt)
        mem_body = "Gamma memory body from Playwright test."
        self.page.fill("#projMemEditor", mem_body)
        live = self.page.locator("#projMemLiveTokens").inner_text().strip()
        self.assertEqual(live, str((len(mem_body) + 3) // 4))
        self.page.click("#projMemSaveBtn")
        self.page.wait_for_selector("#projMemStatus:has-text('Saved')", timeout=10000)
        mem = self._api_get(f"/api/projects/{self.bs['id']}/memory")
        self.assertIn("Gamma memory body from Playwright test.", mem["content"])

# --- M4-E2E-PART-C ---

    # --- 4. Fence warning drawer: add RO extra dir + ack clears badge ------

    def test_fence_warning_drawer_add_extra_dir_and_ack_clears_badge(self) -> None:
        self._goto()
        self._click_rail_project(self.bs["id"])
        badge = self.page.locator("#projDrawerFenceBtn .ctx-pill-badge.warn")
        self.assertEqual(badge.inner_text().strip(), "1")

        self._open_drawer("projDrawerFenceBtn", "#projDrawerPaneFence .fence-ev-card")
        pane_txt = self.page.inner_text("#projDrawerPaneFence")
        self.assertIn("read outside fence", pane_txt)
        self.assertIn(str(self.external_dir / "notes.md"), pane_txt)
        self.assertEqual(self.page.locator(".fence-ev-card.unacked").count(), 1)

        ro_btn = self.page.locator("[data-fence-add-ro]")
        ro_btn.click()
        self.page.wait_for_function(
            "() => { const b = document.querySelector('[data-fence-add-ro]');"
            " return b && b.textContent.includes('Added as RO extra dir'); }",
            timeout=10000,
        )
        proj = self._project_by_slug("beatstash")
        ro_dirs = [d for d in proj["extra_dirs"] if d["mode"] == "ro"]
        self.assertTrue(ro_dirs, "RO extra dir not persisted")
        self.assertEqual(os.path.normpath(ro_dirs[0]["path"]), os.path.normpath(str(self.external_dir)))

        self.page.click("#fenceAckAllBtn")
        self.page.wait_for_function(
            "() => { const p = document.getElementById('projDrawerPaneFence');"
            " return p && p.textContent.includes('0 unacked'); }",
            timeout=10000,
        )
        self.assertEqual(self.page.locator("#projDrawerFenceBtn .ctx-pill-badge.warn").count(), 0)

    # --- 5. Permissions drawer: mode switch + rule revoke -------------------

    def test_permissions_drawer_mode_switch_and_rule_revoke(self) -> None:
        self._goto()
        self._click_rail_project(self.bs["id"])
        self._open_drawer("projDrawerPermsBtn", "#projDrawerPanePermissions #projPermModeSelect")
        pane = self.page.locator("#projDrawerPanePermissions")
        expect_txt = pane.inner_text()
        self.assertIn("delegation mode", expect_txt.lower())
        self.assertIn("active", expect_txt.lower())  # preset chips section
        self.assertIn("Bash(pytest:*)", expect_txt)

        self.page.select_option("#projPermModeSelect", "alpha_auto")
        self.page.wait_for_selector("#projPermModeStatus:has-text('Saved')", timeout=10000)
        proj = self._project_by_slug("beatstash")
        self.assertEqual(proj["permission_delegation"]["mode"], "alpha_auto")

        self.page.click("[data-perm-revoke-id]")
        self.page.wait_for_function(
            "() => !document.querySelector('#projDrawerPanePermissions [data-perm-revoke-id]')"
            " || !document.querySelector('#projDrawerPanePermissions').textContent.includes('Bash(pytest:*)')",
            timeout=10000,
        )
        perms = self._api_get(f"/api/projects/{self.bs['id']}/permissions")
        self.assertEqual(
            [r["rule"] for r in perms.get("rules", []) if r["rule"] == "Bash(pytest:*)"], []
        )

# --- M4-E2E-PART-D ---

    # --- 6. Bridge inbox: reply clears badges, global log renders ----------

    def test_bridge_inbox_reply_clears_badge_and_global_log(self) -> None:
        self._goto()
        self._click_rail_project(self.bs["id"])
        pill_badge = self.page.locator("#projDrawerBridgeBtn .ctx-pill-badge.inbox")
        self.assertEqual(pill_badge.inner_text().strip(), "1")
        rail_badge = self.page.locator(
            f'#projectRailList [data-rail-project="{self.bs["id"]}"] .rail-inbox-badge'
        )
        self.assertEqual(rail_badge.inner_text().strip(), "1")

        self._open_drawer("projDrawerBridgeBtn", "#projDrawerPaneBridge .bridge-msg-card")
        card = self.page.locator('.bridge-msg-card[data-bridge-msg-id]').first
        card_txt = card.inner_text()
        self.assertIn("Sync API contract", card_txt)
        self.assertIn("WolfePack", card_txt)
        self.assertIn("unread", card_txt)

        card.locator(".bridge-reply-input").fill("Verified v2 payload, all green.")
        card.locator('[data-bridge-action="reply"]').click()
        self.page.wait_for_function(
            "() => { const b = document.getElementById('projDrawerBridgeBtn');"
            " return b && !b.querySelector('.ctx-pill-badge.inbox'); }",
            timeout=10000,
        )
        self.assertEqual(self.page.locator(
            f'#projectRailList [data-rail-project="{self.bs["id"]}"] .rail-inbox-badge'
        ).count(), 0)
        inbox = self._api_get(f"/api/projects/{self.bs['id']}/bridge/inbox?status=all")
        self.assertEqual(inbox["messages"][0]["status"], "replied")

        # Global CEO Log sub-tab renders bridge entries.
        self.page.click('#projDrawerPaneBridge [data-bridge-subtab="global"]')
        self.page.wait_for_function(
            "() => (document.getElementById('projDrawerPaneBridge')?.innerText || '').toLowerCase().includes('global bridge log')",
            timeout=10000,
        )
        self.page.wait_for_selector("#projDrawerPaneBridge .bridge-msg-card", timeout=10000)
        self.assertIn("global bridge log", self.page.inner_text("#projDrawerPaneBridge").lower())
        self.assertIn("Sync API contract", self.page.inner_text("#projDrawerPaneBridge"))

        # Switch sub-tabs again and send 1 bridge message via the drawer form:
        # verifies no stacked click listeners emit duplicate memos.
        self.page.click('#projDrawerPaneBridge [data-bridge-subtab="inbox"]')
        self.page.wait_for_function(
            "() => (document.getElementById('projDrawerPaneBridge')?.innerText || '').toLowerCase().includes('project inbox')",
            timeout=10000,
        )
        self.page.select_option("#bridgeSendTarget", self.wp["id"])
        self.page.fill("#bridgeSendSubject", "Drawer single-send check")
        self.page.fill("#bridgeSendBody", "Confirming exactly one memo is posted after reloads.")
        self.page.click("#bridgeSendSubmitBtn")
        self.page.wait_for_function(
            "() => (document.getElementById('bridgeSendSubject')?.value || '') === ''",
            timeout=10000,
        )
        wp_inbox = self._api_get(f"/api/projects/{self.wp['id']}/bridge/inbox?status=all")
        matching = [m for m in wp_inbox["messages"] if m["subject"] == "Drawer single-send check"]
        self.assertEqual(len(matching), 1, f"expected strictly 1 memo, got {len(matching)}")

    # --- 7. Composer grouped autocomplete + inline bridge strip -------------

    def test_composer_grouped_autocomplete_and_inline_bridge_strip(self) -> None:
        self._goto()
        self._click_rail_project(self.bs["id"])
        # Focusing Sara's seat activates the composer.
        self.page.locator("#sessionList .session-item").first.click()
        self.page.wait_for_function(
            "() => !document.getElementById('replyInput').disabled", timeout=10000
        )

        reply = self.page.locator("#replyInput")
        reply.click()
        reply.fill("")
        reply.type("@")
        ac = self.page.locator("#composerAutocomplete")
        ac.wait_for(state="visible", timeout=10000)
        ac_txt = ac.inner_text()
        self.assertIn("consult here (council)", ac_txt.lower())
        self.assertIn("@sara", ac_txt)
        self.assertIn("@wolfe", ac_txt)
        self.assertIn("bridge to project (lead alpha seat)", ac_txt.lower())
        self.assertIn("#wolfepack", ac_txt)
        self.assertIn("#beatstash", ac_txt)

        reply.fill("")
        reply.type("#wolf")
        item = self.page.locator('#composerAutocomplete .composer-ac-item:has-text("#wolfepack")').first
        item.wait_for(state="visible", timeout=10000)
        item.click()
        strip = self.page.locator("#composerBridgeStrip")
        strip.wait_for(state="visible", timeout=10000)
        strip_txt = strip.inner_text()
        self.assertIn("#wolfepack", strip_txt)
        self.assertIn("Inbox", strip_txt)
        self.assertIn("Dispatch", strip_txt)

        reply.fill("Cross-project ping from composer")
        self.page.click("#replySend")
        self.page.wait_for_function(
            "() => !document.getElementById('composerBridgeStrip').classList.contains('open')",
            timeout=10000,
        )
        unread = self._api_get("/api/projects/wolfepack/bridge/inbox?status=unread")
        self.assertGreaterEqual(unread["unread_count"], 1)
        self.assertTrue(
            any(m["subject"] == "Cross-project ping from composer" for m in unread["messages"])
        )

# --- M4-E2E-PART-E ---

    # --- 8. Mobile viewport: compact horizontal rail, no overflow ----------

    def test_mobile_viewport_project_rail_no_horizontal_overflow(self) -> None:
        self._context.close()
        self._context = self._browser.new_context(viewport={"width": 375, "height": 812})
        self.page = self._context.new_page()
        self._console_msgs = []
        self._page_errors = []
        self.page.on(
            "console",
            lambda msg: self._console_msgs.append({"type": msg.type, "text": msg.text}),
        )
        self.page.on("pageerror", lambda err: self._page_errors.append(str(err)))
        self.page.goto(self.base_url + "/", wait_until="domcontentloaded")
        self.page.wait_for_selector('#projectRailList .rail-tile', timeout=20000)
        self.assertTrue(self.page.is_visible("#projectRail"))
        rail_display = self.page.evaluate(
            "() => getComputedStyle(document.getElementById('projectRail')).flexDirection"
        )
        self.assertEqual(rail_display, "row")
        overflow = self.page.evaluate(
            "() => ({ sw: document.documentElement.scrollWidth,"
            " cw: document.documentElement.clientWidth })"
        )
        self.assertLessEqual(overflow["sw"], overflow["cw"], "horizontal overflow at 375px")
        self._drain_ui_errors(self)


if __name__ == "__main__":
    unittest.main()
