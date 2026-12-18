"""Tests for WolfeDen archive persistence: alias-aware archive checks and the
startup config boot gate.

Covers two bugs:
1. Archive state was checked via ``state.archivedIds.has(s.id)`` only, missing
   ``s.alias_ids``, so renamed threads (whose canonical id changes but keep
   alias ids) could lose archive state.
2. ``fetchSessions()`` raced ahead of ``fetchConfig()`` at startup, so
   ``auto_archive_pups`` and server-side ``archived_ids`` were not yet applied
   when the first sidebar render and auto-selection happened.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"


def extract_inline_js(text: str) -> str:
    """Concatenate all inline <script> blocks from index.html."""
    return "\n".join(re.findall(r"<script>(.*?)</script>", text, re.S))


class TestArchivePersistenceUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_bytes = INDEX_HTML.read_bytes()
        cls.text = cls.raw_bytes.decode("utf-8")
        cls.js = extract_inline_js(cls.text)

    # --- file hygiene -----------------------------------------------------

    def test_file_hygiene_utf8_no_bom_and_lf(self) -> None:
        self.assertFalse(self.raw_bytes.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw_bytes, "index.html must use LF line endings")

    def test_inline_js_passes_node_check(self) -> None:
        node = shutil_which("node")
        if node is None:
            self.skipTest("node is not installed")
        tmp = ROOT / ".pup-scratch" / "archive_ui_inline.js"
        tmp.parent.mkdir(exist_ok=True)
        tmp.write_text(self.js, encoding="utf-8", newline="\n")
        try:
            proc = subprocess.run(
                [node, "--check", str(tmp)],
                capture_output=True,
                text=True,
                timeout=60,
            )
        finally:
            tmp.unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, "inline JS must pass node --check:\n" + proc.stderr)

    # --- isThreadArchived helper ------------------------------------------

    def test_is_thread_archived_helper_exists_and_checks_aliases(self) -> None:
        m = re.search(
            r"function\s+isThreadArchived\(s\)\s*\{(.*?)\n\s*\}",
            self.js,
            re.S,
        )
        self.assertIsNotNone(m, "isThreadArchived(s) helper must be defined")
        body = m.group(1)
        self.assertIn("if (!s) return false;", body, "must guard against falsy sessions")
        self.assertIn("state.archivedIds.has(s.id)", body, "must check the canonical id")
        self.assertIn("s.alias_ids", body, "must check alias_ids")

    def test_no_stale_direct_archive_checks_remain(self) -> None:
        for fn in [
            "isUnread",
            "updateWindowTitle",
            "maybeAutoArchivePups",
            "updateHeader",
            "openRowMenu",
        ]:
            body = _function_body(self.js, fn)
            self.assertNotIn("state.archivedIds.has(s.id)", body, f"{fn} must use isThreadArchived")
            self.assertNotIn("state.archivedIds.has(meta.id)", body, f"{fn} must use isThreadArchived")
        # Ctrl+K command palette: the renderCommandEntries-style body is not a
        # named function; scan the whole JS for palette-specific patterns.
        self.assertNotIn("state.archivedIds.has(state.activeId)", self.js, "command palette must use isThreadArchived")
        self.assertNotIn("if (!q) return !state.archivedIds.has(s.id);", self.js, "palette session filter must use isThreadArchived")

    def test_archive_toggle_and_sidebar_use_helper(self) -> None:
        body = _function_body(self.js, "toggleArchive")
        self.assertIn("isThreadArchived(matched)", body, "toggleArchive must consult isThreadArchived")
        self.assertIn("aliasIds", body, "toggleArchive must compute alias ids")
        for fn in ["togglePin", "toggleArchive"]:
            body = _function_body(self.js, fn)
            self.assertIn("state.pendingArchiveOps.set(id, { wanted:", body)
            self.assertIn("aliasIds: aliasIds", body, f"{fn} must store aliasIds on the pending op")
        # renderSidebar's four archive call sites use the helper.
        body = _function_body(self.js, "renderSidebar")
        self.assertIn("isThreadArchived(s)", body)
        self.assertNotIn("state.archivedIds.has(s.id)", body)

    # --- runtime behaviour of the helper ----------------------------------

    def test_is_thread_archived_runtime(self) -> None:
        node = shutil_which("node")
        if node is None:
            self.skipTest("node is not installed")
        m = re.search(r"function\s+isThreadArchived\(s\)\s*\{.*?\n\s*\}", self.js, re.S)
        self.assertIsNotNone(m, "isThreadArchived must be extractable")
        helper = m.group(0)
        harness = (
            helper
            + """
        const state = { archivedIds: new Set(["a1", "x-alias-2"]) };
        const canonical = { id: "a1" };
        const byAlias = { id: "b2", alias_ids: ["x-alias-1", "x-alias-2"] };
        const plain = { id: "c3" };
        const r = [
          isThreadArchived(null),
          isThreadArchived(canonical),
          isThreadArchived(byAlias),
          isThreadArchived(plain),
        ];
        if (JSON.stringify(r) !== JSON.stringify([false, true, true, false])) {
          throw new Error("isThreadArchived results wrong: " + JSON.stringify(r));
        }
        console.log("OK");
        """
        )
        proc = subprocess.run(
            ["node", "-e", harness],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, "runtime harness must pass:\n" + proc.stderr)
        self.assertIn("OK", proc.stdout)

    # --- configLoaded boot gate --------------------------------------------

    def test_config_loaded_initialized_false(self) -> None:
        m = re.search(r"configLoaded:\s*(\w+)", self.text)
        self.assertIsNotNone(m, "state.configLoaded must be initialized")
        self.assertEqual(m.group(1), "false", "state.configLoaded must start as false")

    def test_fetch_config_sets_config_loaded(self) -> None:
        body = _function_body(self.js, "fetchConfig")
        self.assertIn("state.configLoaded = true;", body, "fetchConfig success must set state.configLoaded")
        self.assertLess(
            body.index("state.configLoaded = true;"),
            body.index("applyConfigPayload(data)"),
            "configLoaded must be set before applying the payload",
        )

    def test_maybe_auto_archive_pups_gated_on_config(self) -> None:
        body = _function_body(self.js, "maybeAutoArchivePups")
        self.assertLess(
            body.index("state.configLoaded"),
            body.index("state.autoArchivePups"),
            "config gate must come before the autoArchivePups check",
        )

    def test_fetch_sessions_and_config_payload_gate_auto_select(self) -> None:
        for fn in ["fetchSessions", "applyConfigPayload"]:
            body = _function_body(self.js, fn)
            self.assertGreaterEqual(
                body.count("state.configLoaded"),
                1,
                f"{fn} must gate auto-selection on state.configLoaded",
            )
        sel = re.search(
            r"if \(state\.configLoaded && !state\.activeId && !state\.activeCouncilId"
            r" && !state\.userClearedActive && state\.sessions\.length > 0 && state\.view === \"threads\"\)",
            self.js,
        )
        self.assertIsNotNone(sel, "auto-select condition must include the configLoaded gate")

    def test_startup_chains_fetch_config_before_fetch_sessions(self) -> None:
        m = re.search(
            r"fetchConfig\(\)\.then\(function \(\) \{\s*\n\s*fetchSessions\(\);",
            self.js,
        )
        self.assertIsNotNone(m, "startup must chain fetchSessions after fetchConfig().then(...)")
        # No bare unconditional fetchSessions() between updateNotifyButton() and fetchConfig().then(...).
        startup_idx = m.start()
        boot_start = self.js.rfind("updateNotifyButton();", 0, startup_idx)
        self.assertGreater(boot_start, 0, "expected updateNotifyButton() before startup fetchConfig()")
        prologue = self.js[boot_start:startup_idx]
        self.assertNotIn("fetchSessions()", prologue)

    def test_poll_timer_retries_fetch_config_until_loaded(self) -> None:
        m = re.search(r"state\.pollTimer = setInterval\(function \(\) \{(.*?)\}, 1200\);", self.js, re.S)
        self.assertIsNotNone(m, "poll timer must exist")
        self.assertIn("if (!state.configLoaded) fetchConfig();", m.group(1), "poll tick must retry fetchConfig while config is missing")

    # --- applyServerThreadPrefs re-renders on change ------------------------

    def test_apply_server_thread_prefs_renders_on_change(self) -> None:
        body = _function_body(self.js, "applyServerThreadPrefs")
        self.assertIn("let changed = false;", body)
        self.assertIn("syncThreadPrefsStorage();", body)
        self.assertIn("renderSidebar()", body)
        self.assertIn("updateHeader(state.activeMeta)", body)
        self.assertLess(
            body.index("syncThreadPrefsStorage();"),
            body.index("renderSidebar()"),
            "storage sync must run before the re-render",
        )

    def test_apply_server_thread_prefs_honors_alias_removals(self) -> None:
        body = _function_body(self.js, "applyServerThreadPrefs")
        self.assertIn("op.aliasIds", body, "pending ops must carry alias ids")
        self.assertGreaterEqual(
            body.count("for (const aid of op.aliasIds)"),
            2,
            "both pin and archive reconciliation must delete alias ids",
        )

    def test_apply_server_thread_prefs_returns_changed_bool(self) -> None:
        body = _function_body(self.js, "applyServerThreadPrefs")
        self.assertIn("return changed;", body)
        self.assertIn("return false;", body)

    def test_toggle_archive_clears_aliases_on_unarchive(self) -> None:
        body = _function_body(self.js, "toggleArchive")
        self.assertIn(
            "for (const aid of aliasIds) state.archivedIds.delete(aid);",
            body,
            "unarchive must clear every alias from archivedIds",
        )
        self.assertIn("state.manualUnarchivedIds.add(id);", body)


def _function_body(js: str, name: str) -> str:
    """Return the body of ``function name(...) { ... }`` matched by brace count."""
    m = re.search(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", js)
    if m is None:
        raise AssertionError(f"function {name} not found in inline JS")
    start = m.end()
    depth = 1
    i = start
    while i < len(js) and depth > 0:
        ch = js[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return js[start : i - 1]


def shutil_which(name: str):
    import shutil

    return shutil.which(name)


if __name__ == "__main__":
    unittest.main()
