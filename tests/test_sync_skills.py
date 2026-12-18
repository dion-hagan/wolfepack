"""Tests for cross-provider skill sync (create-skill / scripts/sync-skills.py)
and automatic 1-line assistant snippet fallback in WolfeDen sidebar previews.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "sync_skills_mod", REPO_ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


sync_skills_mod = _load_sync_skills()
import antigravity_store  # noqa: E402
import server  # noqa: E402


class TestSyncSkills(unittest.TestCase):
    def test_all_repo_skills_validate_cleanly(self):
        skills_dir = REPO_ROOT / "skills"
        found = sorted(p for p in skills_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        names = {p.name for p in found}
        self.assertIn("create-skill", names)
        self.assertIn("thread-preview", names)
        self.assertIn("delegate-worker", names)
        for sdir in found:
            errs = sync_skills_mod.validate_skill_dir(sdir)
            self.assertEqual(errs, [], f"Validation failed for {sdir.name}: {errs}")

    def test_validate_skill_rejects_bad_frontmatter_bom_crlf_and_name_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            bad_dir = root / "BadName"
            bad_dir.mkdir()
            (bad_dir / "SKILL.md").write_bytes(b"---\nname: BadName\ndescription: hi\n---\nBody\n")
            errs = sync_skills_mod.validate_skill_dir(bad_dir)
            self.assertTrue(any("kebab-case" in e for e in errs))

            bom_dir = root / "bom-skill"
            bom_dir.mkdir()
            (bom_dir / "SKILL.md").write_bytes(
                b"\xef\xbb\xbf---\r\nname: other-name\r\ndescription: hi\r\n---\r\nBody\r\n"
            )
            errs2 = sync_skills_mod.validate_skill_dir(bom_dir)
            self.assertTrue(any("BOM" in e for e in errs2))
            self.assertTrue(any("CRLF" in e for e in errs2))
            self.assertTrue(any("does not match" in e for e in errs2))

    def test_sync_fans_out_to_claude_antigravity_and_codex_and_detects_drift(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"
            codex_home.mkdir()

            # Dry run creates nothing.
            dry = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                dry_run=True,
            )
            self.assertTrue(dry["ok"])
            self.assertFalse((claude_home / "skills").exists())
            self.assertFalse((gemini_cfg / "plugins" / "wolfepack").exists())

            # Check detects missing targets before sync.
            pre_check = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                check_only=True,
            )
            self.assertFalse(pre_check["ok"])

            # Real sync installs across all 3 targets.
            rep = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
            )
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["targets"], ["claude", "antigravity", "codex"])

            # Verify Claude, Antigravity plugin (manifest + rules + skills), and Codex files exist.
            self.assertTrue((claude_home / "skills" / "create-skill" / "SKILL.md").is_file())
            self.assertTrue((claude_home / "skills" / "thread-preview" / "SKILL.md").is_file())
            agy_plugin = gemini_cfg / "plugins" / "wolfepack"
            self.assertTrue((agy_plugin / "plugin.json").is_file())
            self.assertTrue((agy_plugin / "rules" / "AGENTS.md").is_file())
            self.assertTrue((agy_plugin / "skills" / "create-skill" / "SKILL.md").is_file())
            self.assertTrue((agy_plugin / "skills" / "thread-preview" / "SKILL.md").is_file())
            self.assertTrue((codex_home / "skills" / "create-skill" / "SKILL.md").is_file())

            # Verify <wolfepack-path> placeholder was rendered cleanly.
            tp_text = (agy_plugin / "skills" / "thread-preview" / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("<wolfepack-path>", tp_text)
            self.assertIn("scripts/set-preview.py", tp_text)
            rules_text = (agy_plugin / "rules" / "AGENTS.md").read_text(encoding="utf-8")
            self.assertNotIn("<wolfepack-path>", rules_text)
            self.assertIn("scripts/sync-skills.py", rules_text)

            # Check passes immediately after sync.
            post_check = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                check_only=True,
            )
            self.assertTrue(post_check["ok"])

            # Introduce drift in Antigravity target -> check fails; re-sync backs up & heals.
            (agy_plugin / "skills" / "thread-preview" / "SKILL.md").write_text("stale\n", encoding="utf-8")
            drift_check = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                check_only=True,
            )
            self.assertFalse(drift_check["ok"])
            self.assertEqual(
                drift_check["results"]["antigravity"]["skills"]["thread-preview"]["status"],
                "drifted",
            )

            heal = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
            )
            self.assertTrue(heal["ok"])
            self.assertEqual(
                heal["results"]["antigravity"]["skills"]["thread-preview"]["status"],
                "updated",
            )
            self.assertTrue(heal["results"]["antigravity"]["skills"]["thread-preview"].get("backup"))


class TestAssistantSnippetFallback(unittest.TestCase):
    def test_extract_assistant_snippet_strips_markdown_code_ansi_and_bidi(self):
        raw = (
            "\x1b[32m### Summary\x1b[0m\n"
            "```python\nprint('ignore code block')\n```\n"
            "- **Landed** [PR #42](https://example.com) with \u202e`136/136` tests green.\n"
        )
        s_srv = server._extract_assistant_snippet(raw)
        s_agy = antigravity_store._extract_assistant_snippet(raw)
        for s in (s_srv, s_agy):
            self.assertIn("Summary", s)
            self.assertIn("Landed PR #42 with 136/136 tests green.", s)
            self.assertNotIn("ignore code block", s)
            self.assertNotIn("\x1b", s)
            self.assertNotIn("\u202e", s)
            self.assertNotIn("\n", s)

    def test_harness_last_assistant_snippet_extracts_latest_reply(self):
        with tempfile.TemporaryDirectory() as td:
            ev_path = pathlib.Path(td) / "run.events.jsonl"
            lines = [
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "First step done."}]}}),
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "## Final Update\n- Ready for restart on `v1.1.2`."}]}}),
            ]
            ev_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            server._harness_snippet_cache.clear()
            snippet = server._harness_last_assistant_snippet(ev_path)
            self.assertEqual(snippet, "Final Update Ready for restart on v1.1.2.")

    def test_antigravity_transcript_populates_last_assistant_snippet(self):
        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td) / "transcript.jsonl"
            lines = [
                json.dumps({"type": "USER_INPUT", "content": "check status", "created_at": "2026-12-18T08:00:00Z"}),
                json.dumps({"type": "PLANNER_RESPONSE", "content": "**All green** — 136 tests passed.", "created_at": "2026-12-18T08:01:00Z"}),
            ]
            tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
            summary, _items = antigravity_store._parse_transcript_full(tpath, "conv-123")
            self.assertEqual(summary["last_assistant_snippet"], "All green — 136 tests passed.")

    def test_assistant_text_of_ignores_thinking_and_tool_use_blocks(self):
        msg = {
            "content": [
                {"type": "thinking", "thinking": "secret chain of thought"},
                {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
                {"type": "text", "text": "## Done\nShipped `v1.1.2` cleanly."},
            ]
        }
        snippet = server._extract_assistant_snippet(server._assistant_text_of(msg))
        self.assertEqual(snippet, "Done Shipped v1.1.2 cleanly.")
        self.assertNotIn("secret chain", snippet)
        self.assertNotIn("Bash", snippet)

    def test_explicit_preview_overrides_fallback_snippet(self):
        orig_cfg_path = server.WOLFEDEN_CONFIG_PATH
        try:
            with tempfile.TemporaryDirectory() as td:
                server.WOLFEDEN_CONFIG_PATH = pathlib.Path(td) / "wolfeden.json"
                server._write_wolfeden_config({})
                sample_session = {
                    "id": "harness:20261218-111111-abc123",
                    "last_assistant_snippet": "Fallback assistant reply text.",
                    "updated_at": "2026-12-18T08:10:00Z",
                }
                # No explicit preview -> fallback wins.
                previews = server._clean_status_previews(server._read_wolfeden_config().get("status_previews"))
                resolved = server._resolve_preview_for_session(sample_session, previews)
                self.assertIsNone(resolved)

                # Set explicit preview -> explicit wins.
                server._set_thread_preview(sample_session["id"], "Action needed: confirm rollout", kind="action")
                previews2 = server._clean_status_previews(server._read_wolfeden_config().get("status_previews"))
                resolved2 = server._resolve_preview_for_session(sample_session, previews2)
                self.assertIsNotNone(resolved2)
                self.assertEqual(resolved2["text"], "Action needed: confirm rollout")
                self.assertEqual(resolved2["kind"], "action")

                # Clear explicit preview -> resolves to None (falls back to snippet).
                server._set_thread_preview(sample_session["id"], "")
                previews3 = server._clean_status_previews(server._read_wolfeden_config().get("status_previews"))
                self.assertIsNone(server._resolve_preview_for_session(sample_session, previews3))
        finally:
            server.WOLFEDEN_CONFIG_PATH = orig_cfg_path

    def test_completed_checklist_anchors_inline_instead_of_bottom_dock(self):
        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn(".live-steps-card.anchored", html)
        self.assertIn("function areStepsAllTerminal(", html)
        self.assertIn("function anchorLiveStepsInline(", html)
        self.assertIn("const hasSteps = isRunning && steps.length > 0;", html)


if __name__ == "__main__":
    unittest.main()
