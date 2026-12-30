"""Hermetic tests for the cross-provider ``/teach-me`` skill (wp-06a.53)."""

from __future__ import annotations

import importlib.util
import pathlib
import re
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "teach-me"
SKILL_MD = SKILL_DIR / "SKILL.md"


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "sync_skills_teach_me_test", REPO_ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


sync_skills_mod = _load_sync_skills()


class TestTeachMeSkill(unittest.TestCase):
    def test_validates_cleanly_with_sync_skills(self):
        self.assertTrue(SKILL_MD.is_file(), f"missing {SKILL_MD}")
        errors = sync_skills_mod.validate_skill_dir(SKILL_DIR)
        self.assertEqual(errors, [], f"validation errors: {errors}")

    def test_encoding_line_endings_frontmatter_and_length(self):
        raw = SKILL_MD.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "SKILL.md must use LF-only line endings")
        self.assertNotIn(b"\r", raw, "SKILL.md must not contain stray CR bytes")

        text = raw.decode("utf-8")
        fm = sync_skills_mod._parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "teach-me")
        desc = fm.get("description", "")
        self.assertTrue(desc.strip(), "frontmatter description must be non-empty")
        for trigger in ("/teach-me", "teach me", "fundamentals-first", "visual diagrams", "roadmap"):
            self.assertIn(trigger, desc.lower(), f"description missing trigger phrase: {trigger}")

        line_count = len(text.splitlines())
        self.assertGreaterEqual(line_count, 100, "SKILL.md looks unexpectedly terse")
        self.assertLessEqual(line_count, 260, "SKILL.md should stay concise for progressive disclosure")

    def test_no_hardcoded_personal_or_checkout_paths(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("<wolfepack-path>/scripts/source-index.py", text)
        self.assertIsNone(re.search(r"(?i)c:[/\\]code[/\\]wolfepack", text))
        self.assertIsNone(re.search(r"(?i)c:[/\\]users[/\\]", text))
        self.assertIsNone(re.search(r"(?i)rtx\s*5090|apple\s*m4", text))

    def test_covers_all_five_teaching_pillars_and_guardrails(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        low = text.lower()

        # Pillar 1: Fundamentals First
        for needle in (
            "### 1. fundamentals first",
            "mental model",
            "what problem exists",
            "invariants",
            "beginner",
            "intermediate",
            "advanced",
        ):
            self.assertIn(needle, low, f"missing Fundamentals First detail: {needle}")

        # Pillar 2: Project-Grounded Examples
        for needle in (
            "### 2. project-grounded examples",
            "source-index.py",
            "line ranges",
            "standalone",
        ):
            self.assertIn(needle, low, f"missing Project-Grounded Examples detail: {needle}")

        # Pillar 3: Visual Diagrams
        for needle in (
            "### 3. visual diagrams",
            "mermaid",
            "flowchart",
            "sequencediagram",
            "statediagram-v2",
            "erdiagram",
            "ascii",
            "inline svg",
            "var(--bg)",
            "var(--surface)",
            "var(--text)",
            "var(--muted)",
            "var(--accent)",
            "var(--ok)",
            "var(--warn)",
            "var(--danger)",
        ):
            self.assertIn(needle, low, f"missing Visual Diagrams detail: {needle}")

        # Pillar 4: Practical Hands-On Exercises
        for needle in (
            "### 4. practical hands-on exercises",
            "**goal:**",
            "**success check:**",
            "**optional hints:**",
            "**reference solution:**",
            "read-only",
        ):
            self.assertIn(needle, low, f"missing Practical Hands-On Exercises detail: {needle}")

        # Pillar 5: Progressive Learning Roadmap
        for needle in (
            "### 5. progressive learning roadmap",
            "[current]",
            "you know you've mastered this when",
            "one focused step/concept at a time",
        ):
            self.assertIn(needle, low, f"missing Progressive Learning Roadmap detail: {needle}")

        # Session loop & guardrails
        for needle in (
            "## session flow (5-step lesson loop)",
            "## quality guardrails",
            "no walls of text",
            "verify before citing",
            "non-destructive",
        ):
            self.assertIn(needle, low, f"missing loop/guardrail detail: {needle}")

    def test_hermetic_sync_and_check_across_all_three_providers(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"

            argv = [
                "--repo", str(REPO_ROOT),
                "--claude-home", str(claude_home),
                "--gemini-config", str(gemini_cfg),
                "--codex-home", str(codex_home),
                "--targets", "claude,antigravity,codex",
                "--skill", "teach-me",
            ]
            self.assertEqual(sync_skills_mod.main(argv), 0)

            installed = [
                claude_home / "skills" / "teach-me" / "SKILL.md",
                gemini_cfg / "plugins" / "wolfepack" / "skills" / "teach-me" / "SKILL.md",
                codex_home / "skills" / "teach-me" / "SKILL.md",
            ]
            canonical = sync_skills_mod.resolve_canonical_repo_root(REPO_ROOT).as_posix()
            for path in installed:
                self.assertTrue(path.is_file(), f"missing synced skill: {path}")
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM written to {path}")
                self.assertNotIn(b"\r\n", raw, f"CRLF written to {path}")
                rendered = raw.decode("utf-8")
                self.assertNotIn("<wolfepack-path>", rendered, f"unrendered placeholder in {path}")
                self.assertIn(f"{canonical}/scripts/source-index.py", rendered)

            # --check passes with exit 0 right after sync.
            self.assertEqual(sync_skills_mod.main(argv + ["--check"]), 0)

            # Drift in one target causes --check to exit 1.
            installed[0].write_text("drifted\n", encoding="utf-8")
            self.assertEqual(sync_skills_mod.main(argv + ["--check"]), 1)


if __name__ == "__main__":
    unittest.main()
