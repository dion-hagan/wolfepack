"""Tests for the beads-tasks skill, Standing Rule #9, and the Trello retirement.

Covers the "activate beads-tasks, retire the Trello board" change set:

1. ``skills/beads-tasks/SKILL.md`` — frontmatter, UTF-8-no-BOM/LF encoding,
   ``<wolfepack-path>`` portability, and documented ``bd`` CLI / WolfeDen HTTP
   API / status-lifecycle coverage.
2. Standing Rule #9 (``Track Work in Beads / WolfeDen Tasks``) in
   ``templates/antigravity-plugin-AGENTS.md``: size cap, encoding, and hermetic
   fan-out to Claude, Antigravity, and Codex.
3. Retirement of ``skills/trello-card/``, ``skills/trello-dispatch/`` and
   ``docs/trello-board.md``, plus the new ``docs/beads-tasks.md``.
4. ``scripts/sync-skills.py`` ``RETIRED_SKILLS`` pruning across all three
   provider targets — strictly hermetic ``TemporaryDirectory`` fixtures with
   explicit ``claude_home`` / ``gemini_config`` / ``codex_home`` overrides, so
   live ``~/.claude``, ``~/.gemini`` and ``~/.codex`` are never touched.
5. Zero ``trello`` / ``BOARD_URL`` / ``OPS_BOARD_URL`` references across every
   updated doc, template, agent brief, setup file, skill, and wiki page.
6. ``scripts/publish-wiki.py`` ``validate_wiki_tree()`` passes on ``docs/wiki/``.
7. Zero private-app leaks in every created/updated file — the forbidden tokens
   are imported from ``tests.test_no_private_app_leaks`` and never re-embedded
   here, so this file itself cannot become a leak.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.test_no_private_app_leaks import _FORBIDDEN_RE  # noqa: E402


def _load_script_module(script_name: str, mod_name: str):
    """Load a hyphenated script from ``scripts/`` by file location
    (same pattern as ``tests/test_sync_skills.py``)."""
    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / "scripts" / script_name)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


sync_skills_mod = _load_script_module("sync-skills.py", "bts_sync_skills_mod")
publish_wiki_mod = _load_script_module("publish-wiki.py", "bts_publish_wiki_mod")

SKILL_DIR = REPO_ROOT / "skills" / "beads-tasks"
SKILL_MD = SKILL_DIR / "SKILL.md"
RULES_TEMPLATE = REPO_ROOT / "templates" / "antigravity-plugin-AGENTS.md"
BEADS_DOC = REPO_ROOT / "docs" / "beads-tasks.md"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"

RULE_NINE_HEADING = "## 9. Track Work in Beads / WolfeDen Tasks (`beads-tasks`)"

# The two skill folders the sync pruning block must remove from every target.
RETIRED_SKILL_NAMES = ("trello-card", "trello-dispatch")

# Every doc / template / agent brief / setup file / skill / wiki page touched by
# the Trello retirement; each must exist and carry zero stale references.
UPDATED_FILES: tuple[str, ...] = (
    "CLAUDE.md",
    "README.md",
    "config.example.yaml",
    "setup.py",
    "agents/wolfe.md",
    "agents/worker-brief.md",
    "agents/reviewer-briefs.md",
    "templates/pull_request_template.md",
    "docs/workflow.md",
    "docs/levels.md",
    "docs/merging.md",
    "docs/desktop-app-settings.md",
    "docs/beads-tasks.md",
    "skills/delegate-worker/SKILL.md",
    "skills/beads-tasks/SKILL.md",
    "templates/antigravity-plugin-AGENTS.md",
    "docs/wiki/Getting-Started.md",
    "docs/wiki/Alphas-and-The-Council.md",
    "docs/wiki/Git‐Native-Task-Graphs-and-the-Health-Cockpit.md",
    "docs/wiki/_Sidebar.md",
    "docs/wiki/Blog.md",
)

# Case-insensitive sweep tokens for the retirement (OPS_BOARD_URL contains
# BOARD_URL, but all three are listed explicitly to document the intent).
_TRELLO_RE = re.compile(r"trello|board_url|ops_board_url", re.IGNORECASE)


def _provider_targets(tmp: pathlib.Path) -> dict[str, pathlib.Path]:
    """Hermetic temp-dir stand-ins for the three provider homes.

    Every sync test passes these explicit overrides so nothing ever resolves to
    the live ``~/.claude``, ``~/.gemini`` or ``~/.codex`` (Standing Rule #7).
    ``codex_home`` is created up front so codex auto-detection includes it.
    """
    claude_home = tmp / "claude"
    gemini_config = tmp / "gemini-config"
    codex_home = tmp / "codex"
    codex_home.mkdir()
    return {"claude_home": claude_home, "gemini_config": gemini_config, "codex_home": codex_home}


def _provider_skill_roots(targets: dict[str, pathlib.Path]) -> dict[str, pathlib.Path]:
    """The per-provider directory where skill folders are installed."""
    return {
        "claude": targets["claude_home"] / "skills",
        "antigravity": targets["gemini_config"] / "plugins" / "wolfepack" / "skills",
        "codex": targets["codex_home"] / "skills",
    }


class TestBeadsTasksSkill(unittest.TestCase):
    def test_skill_dir_validates_cleanly(self):
        errs = sync_skills_mod.validate_skill_dir(SKILL_DIR)
        self.assertEqual(errs, [])

    def test_frontmatter_name_matches_folder_and_has_description(self):
        text = SKILL_MD.read_bytes().decode("utf-8")
        fm = sync_skills_mod._parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "beads-tasks")
        self.assertTrue(fm.get("description", "").strip(), "empty frontmatter description")

    def test_utf8_without_bom_and_lf_endings(self):
        raw = SKILL_MD.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md has a UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "SKILL.md has CRLF line endings")
        raw.decode("utf-8")  # raises on invalid UTF-8

    def test_uses_wolfepack_path_placeholder_not_hardcoded_checkout_paths(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("<wolfepack-path>", text, "skill must stay portable via <wolfepack-path>")
        lowered = text.lower()
        self.assertNotIn("c:\\code\\wolfepack", lowered)
        self.assertNotIn("c:/code/wolfepack", lowered)

    def test_documents_bd_cli_commands(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        for token in (
            "bd ready",
            "bd list",
            "bd show",
            "bd create",
            "bd update",
            "bd dep add",
            "bd dep remove",
            "bd close",
        ):
            self.assertIn(token, text, f"missing documented bd CLI command: {token}")

    def test_documents_wolfeden_http_api(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        for token in (
            "/api/beads/status",
            "POST /api/beads",
            "PATCH /api/beads",
            "/api/beads/<bead_id>/close",
            "/api/beads/<bead_id>/deps",
            "/api/beads/<bead_id>/links",
            "/api/cockpit/health",
        ):
            self.assertIn(token, text, f"missing documented WolfeDen route: {token}")

    def test_documents_status_lifecycle(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("open -> in_progress -> blocked -> closed", text)
        for status in ("`open`", "`in_progress`", "`blocked`", "`closed`"):
            self.assertIn(status, text, f"missing lifecycle status in table: {status}")


class TestStandingRuleNine(unittest.TestCase):
    def test_rule_heading_and_key_content_present(self):
        text = RULES_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn(RULE_NINE_HEADING, text)
        for token in ("bd ready --json", "bd dep add", "/api/cockpit/health", "beads-tasks"):
            self.assertIn(token, text, f"Standing Rule #9 is missing: {token}")

    def test_template_under_size_cap_and_utf8_lf(self):
        raw = RULES_TEMPLATE.read_bytes()
        self.assertLess(len(raw), 24 * 1024, f"rules template grew past 24 KB: {len(raw)} bytes")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "rules template has a UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "rules template has CRLF line endings")
        raw.decode("utf-8")  # raises on invalid UTF-8

    def test_rule_nine_fans_out_to_all_three_providers_hermetically(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            targets = _provider_targets(tmp)

            rep = sync_skills_mod.sync_skills(repo_dir=REPO_ROOT, **targets)
            self.assertTrue(rep["ok"], rep.get("validation_errors"))
            self.assertEqual(rep["targets"], ["claude", "antigravity", "codex"])
            self.assertIn("beads-tasks", rep["skills"])

            claude_rules = (targets["claude_home"] / "rules" / "wolfepack-standing-rules.md").read_text(
                encoding="utf-8"
            )
            agy_rules = (
                targets["gemini_config"] / "plugins" / "wolfepack" / "rules" / "AGENTS.md"
            ).read_text(encoding="utf-8")
            codex_rules = (targets["codex_home"] / "AGENTS.md").read_text(encoding="utf-8")

            for label, text in (
                ("claude", claude_rules),
                ("antigravity", agy_rules),
                ("codex", codex_rules),
            ):
                self.assertIn("Track Work in Beads / WolfeDen Tasks", text, f"rule #9 missing in {label}")
                self.assertIn("beads-tasks", text, f"beads-tasks skill reference missing in {label}")
                self.assertNotIn("<wolfepack-path>", text, f"unrendered placeholder in {label} rules")
                self.assertIsNone(_TRELLO_RE.search(text), f"stale Trello reference in {label} rules")

            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_START, codex_rules)
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_END, codex_rules)

            # The beads-tasks skill itself landed (rendered) in every provider.
            for skill_root in _provider_skill_roots(targets).values():
                rendered = (skill_root / "beads-tasks" / "SKILL.md").read_text(encoding="utf-8")
                self.assertNotIn("<wolfepack-path>", rendered)
                self.assertIn("bd ready --json", rendered)


class TestTrelloRetirement(unittest.TestCase):
    def test_retired_skill_dirs_removed(self):
        skills_dir = REPO_ROOT / "skills"
        for name in RETIRED_SKILL_NAMES:
            self.assertFalse((skills_dir / name).exists(), f"retired skill folder still present: {name}")
        lingering = [p.name for p in skills_dir.iterdir() if p.is_dir() and "trello" in p.name.lower()]
        self.assertEqual(lingering, [], f"unexpected trello skill folder(s): {lingering}")

    def test_retired_doc_removed(self):
        self.assertFalse((REPO_ROOT / "docs" / "trello-board.md").exists(), "docs/trello-board.md still present")

    def test_beads_tasks_doc_present_and_covers_core_workflow(self):
        raw = BEADS_DOC.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "docs/beads-tasks.md has a UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "docs/beads-tasks.md has CRLF line endings")
        text = raw.decode("utf-8")
        for token in (
            "bd ready",
            "bd dep add",
            "bd close",
            "/api/beads",
            "/api/cockpit/health",
            "open -> in_progress",
        ):
            self.assertIn(token, text, f"docs/beads-tasks.md is missing: {token}")

    def test_retired_skills_constant_matches_retirement(self):
        self.assertEqual(tuple(sync_skills_mod.RETIRED_SKILLS), RETIRED_SKILL_NAMES)


class TestZeroTrelloReferences(unittest.TestCase):
    def test_zero_trello_board_url_references_in_updated_files(self):
        hits: list[str] = []
        for rel in UPDATED_FILES:
            path = REPO_ROOT / rel
            self.assertTrue(path.is_file(), f"missing updated file: {rel}")
            text = path.read_text(encoding="utf-8", errors="ignore")
            for match in _TRELLO_RE.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                hits.append(f"{rel}:{line_no}")
        self.assertEqual(hits, [], f"stale Trello reference(s) found: {hits[:20]}")


class TestRetiredSkillsPruning(unittest.TestCase):
    """RETIRED_SKILLS pruning in scripts/sync-skills.py — fully hermetic.

    Each test seeds stale ``trello-card`` / ``trello-dispatch`` copies into
    temp-dir provider targets and exercises the check / dry-run / live-sync
    cycle. Live home directories are never touched.
    """

    def _seed_stale(self, targets: dict[str, pathlib.Path]) -> dict[str, pathlib.Path]:
        roots = _provider_skill_roots(targets)
        for root in roots.values():
            for name in RETIRED_SKILL_NAMES:
                stale = root / name
                stale.mkdir(parents=True)
                (stale / "SKILL.md").write_text(
                    f"---\nname: {name}\ndescription: stale retired copy\n---\n",
                    encoding="utf-8",
                )
        return roots

    def test_check_dry_run_and_live_sync_prune_retired_copies(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            targets = _provider_targets(tmp)
            roots = self._seed_stale(targets)

            # 1) check_only flags every stale retired copy as drift.
            check = sync_skills_mod.sync_skills(repo_dir=REPO_ROOT, check_only=True, **targets)
            self.assertFalse(check["ok"])
            for target in ("claude", "antigravity", "codex"):
                retired = check["results"][target].get("retired_skills", {})
                for name in RETIRED_SKILL_NAMES:
                    self.assertEqual(retired[name]["status"], "stale", f"{target}/{name}")

            # 2) dry_run reports would_remove but deletes nothing.
            dry = sync_skills_mod.sync_skills(repo_dir=REPO_ROOT, dry_run=True, **targets)
            self.assertTrue(dry["ok"])
            for target in ("claude", "antigravity", "codex"):
                retired = dry["results"][target].get("retired_skills", {})
                for name in RETIRED_SKILL_NAMES:
                    self.assertEqual(retired[name]["status"], "would_remove", f"{target}/{name}")
            for root in roots.values():
                for name in RETIRED_SKILL_NAMES:
                    self.assertTrue((root / name).exists(), f"dry run deleted {name}")

            # 3) A real sync removes the stale copies and installs beads-tasks.
            rep = sync_skills_mod.sync_skills(repo_dir=REPO_ROOT, **targets)
            self.assertTrue(rep["ok"], rep.get("validation_errors"))
            for target in ("claude", "antigravity", "codex"):
                trep = rep["results"][target]
                retired = trep.get("retired_skills", {})
                for name in RETIRED_SKILL_NAMES:
                    self.assertEqual(retired[name]["status"], "removed", f"{target}/{name}")
                self.assertEqual(trep["skills"]["beads-tasks"]["status"], "installed")
            for root in roots.values():
                for name in RETIRED_SKILL_NAMES:
                    self.assertFalse((root / name).exists(), f"{name} survived the sync")
                self.assertTrue((root / "beads-tasks" / "SKILL.md").is_file())

            # 4) The follow-up check passes cleanly with nothing stale left.
            post = sync_skills_mod.sync_skills(repo_dir=REPO_ROOT, check_only=True, **targets)
            self.assertTrue(post["ok"])
            for target in ("claude", "antigravity", "codex"):
                self.assertNotIn("retired_skills", post["results"][target])

    def test_skill_filter_run_never_prunes(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            targets = _provider_targets(tmp)

            # Full sync first so everything else is already up to date.
            rep = sync_skills_mod.sync_skills(repo_dir=REPO_ROOT, **targets)
            self.assertTrue(rep["ok"], rep.get("validation_errors"))
            roots = self._seed_stale(targets)

            # A --skill run skips pruning entirely: stale copies are ignored
            # (not reported, not removed) and the check stays green.
            filtered = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT, skill_filter="beads-tasks", check_only=True, **targets
            )
            self.assertTrue(filtered["ok"])
            self.assertEqual(filtered["skills"], ["beads-tasks"])
            for target in ("claude", "antigravity", "codex"):
                self.assertNotIn("retired_skills", filtered["results"][target])
            for root in roots.values():
                for name in RETIRED_SKILL_NAMES:
                    self.assertTrue((root / name).exists(), f"--skill run pruned {name}")


class TestWikiTreeValidation(unittest.TestCase):
    def test_validate_wiki_tree_zero_errors(self):
        errors = publish_wiki_mod.validate_wiki_tree(WIKI_DIR)
        self.assertEqual(errors, [])

    def test_updated_wiki_pages_present(self):
        for rel in (
            "Getting-Started.md",
            "Alphas-and-The-Council.md",
            "Git‐Native-Task-Graphs-and-the-Health-Cockpit.md",
            "_Sidebar.md",
            "Blog.md",
        ):
            self.assertTrue((WIKI_DIR / rel).is_file(), f"missing wiki page: {rel}")


class TestNoPrivateAppLeaksOnUpdatedFiles(unittest.TestCase):
    def test_updated_files_have_zero_private_app_references(self):
        leaks: list[str] = []
        for rel in UPDATED_FILES:
            path = REPO_ROOT / rel
            self.assertTrue(path.is_file(), f"missing updated file: {rel}")
            text = path.read_text(encoding="utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), 1):
                if _FORBIDDEN_RE.search(line):
                    leaks.append(f"{rel}:{lineno}")
        self.assertEqual(leaks, [], f"forbidden private app reference(s): {leaks[:20]}")

    def test_tracked_repo_leak_guard_passes(self):
        # Invoke the canonical repo-wide guard verbatim (its forbidden tokens
        # live only in tests/test_no_private_app_leaks.py). Imported here, not
        # at module level, so unittest does not auto-collect the class twice.
        from tests.test_no_private_app_leaks import TestNoPrivateAppLeaks

        TestNoPrivateAppLeaks().test_zero_private_app_references_in_tracked_files()


if __name__ == "__main__":
    unittest.main()