"""Tests for cross-provider skill sync (create-skill / scripts/sync-skills.py)
and automatic 1-line assistant snippet fallback in WolfeDen sidebar previews.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store  # noqa: E402
import memory_store  # noqa: E402
import server  # noqa: E402

RULE_ONE_SNIPPET = "Alphas Delegate"

# wp-4y0.48 final closure slice: the standing-rules template's section 14
# (universal Lead Alpha specialist delegation + provider-neutral session
# bootstrap) must survive the fan-out into every provider's standing-rules
# copy. Substrings are chosen to survive <wolfepack-path> rendering.
SECTION_14_HEADING = (
    "## 14. Lead Alpha Specialist Delegation & "
    "Provider-Neutral Session Bootstrap"
)
SECTION_14_NEEDLES = (
    SECTION_14_HEADING,
    "delegates domain work to registered specialist Alphas",
    "(`domain_alphas` / label affinity)",
    "provider-neutral bootstrap manifest",
    "durable Beads, commitments, pending decisions, unread inbox count",
    "cite Bead IDs inline",
    "dangling background task",
    "preserve role/seat boundaries on handoff",
    "sync standing-rule changes across all providers",
    "sync-skills.py --check",
)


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
            self.assertFalse((claude_home / "rules" / "wolfepack-standing-rules.md").exists())
            self.assertFalse((codex_home / "AGENTS.md").exists())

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

            # Standing rules fan out to all three providers.
            claude_rules = claude_home / "rules" / "wolfepack-standing-rules.md"
            self.assertTrue(claude_rules.is_file())
            claude_bytes = claude_rules.read_bytes()
            self.assertFalse(claude_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", claude_bytes)
            claude_rules_text = claude_bytes.decode("utf-8")
            self.assertIn(RULE_ONE_SNIPPET, claude_rules_text)
            self.assertNotIn("<wolfepack-path>", claude_rules_text)
            self.assertIn(RULE_ONE_SNIPPET, rules_text)

            codex_agents = codex_home / "AGENTS.md"
            self.assertTrue(codex_agents.is_file())
            codex_text = codex_agents.read_text(encoding="utf-8")
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_START, codex_text)
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_END, codex_text)
            self.assertIn(RULE_ONE_SNIPPET, codex_text)
            self.assertNotIn("<wolfepack-path>", codex_text)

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

            # Introduce drift in the standing rules of all three providers -> check fails on each.
            claude_rules.write_text("# stale claude rules\n", encoding="utf-8")
            (agy_plugin / "rules" / "AGENTS.md").write_text("# stale agy rules\n", encoding="utf-8")
            codex_agents.write_text("User notes stay.\n", encoding="utf-8")
            rules_drift = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                check_only=True,
            )
            self.assertFalse(rules_drift["ok"])
            self.assertEqual(
                rules_drift["results"]["claude"]["standing_rules"]["status"], "drifted"
            )
            self.assertEqual(
                rules_drift["results"]["antigravity"]["plugin_rules"]["status"], "drifted"
            )
            self.assertEqual(
                rules_drift["results"]["codex"]["standing_rules"]["status"], "missing"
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

            # All three standing-rules copies were healed.
            self.assertEqual(heal["results"]["claude"]["standing_rules"]["status"], "updated")
            self.assertEqual(heal["results"]["antigravity"]["plugin_rules"]["status"], "updated")
            self.assertEqual(heal["results"]["codex"]["standing_rules"]["status"], "updated")
            self.assertIn(RULE_ONE_SNIPPET, claude_rules.read_text(encoding="utf-8"))
            self.assertIn(RULE_ONE_SNIPPET, (agy_plugin / "rules" / "AGENTS.md").read_text(encoding="utf-8"))
            healed_codex = codex_agents.read_text(encoding="utf-8")
            self.assertIn("User notes stay.", healed_codex)
            self.assertIn(RULE_ONE_SNIPPET, healed_codex)
            self.assertTrue(
                sync_skills_mod.sync_skills(
                    repo_dir=REPO_ROOT,
                    claude_home=claude_home,
                    gemini_config=gemini_cfg,
                    codex_home=codex_home,
                    check_only=True,
                )["ok"]
            )

    def test_section_14_fans_out_cleanly_to_claude_antigravity_and_codex(self):
        """wp-4y0.48: the standing-rules template's section 14 rules (universal
        Lead Alpha specialist delegation + provider-neutral session bootstrap)
        reach all three provider targets through a hermetic sync, rendered
        cleanly and drift-free."""
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"
            codex_home.mkdir()

            rep = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
            )
            self.assertTrue(rep["ok"], rep.get("validation_errors"))
            self.assertEqual(rep["targets"], ["claude", "antigravity", "codex"])

            standing_rules = (
                ("claude", claude_home / "rules" / "wolfepack-standing-rules.md"),
                (
                    "antigravity",
                    gemini_cfg / "plugins" / "wolfepack" / "rules" / "AGENTS.md",
                ),
                ("codex", codex_home / "AGENTS.md"),
            )
            for name, path in standing_rules:
                with self.subTest(target=name):
                    self.assertTrue(path.is_file(), f"{name} standing rules missing")
                    raw = path.read_bytes()
                    self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{name} copy carries a BOM")
                    self.assertNotIn(b"\r\n", raw, f"{name} copy is not LF-only")
                    text = raw.decode("utf-8")
                    for needle in SECTION_14_NEEDLES:
                        self.assertIn(needle, text, f"section 14 needle missing for {name}")
                    self.assertNotIn("<wolfepack-path>", text)

            # The fresh fan-out is drift-free immediately after the sync.
            post = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                check_only=True,
            )
            self.assertTrue(post["ok"])

    def test_codex_standing_rules_coexists_with_user_notes_and_memory_block(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            fake_home = tmp / "home"
            codex_home = fake_home / ".codex"
            codex_home.mkdir(parents=True)
            mem_dir = tmp / "mem"

            agents_md = codex_home / "AGENTS.md"
            user_notes = "# My Codex Notes\n\n- Keep these lines exactly as written.\n- Path: C:\\code\\wolfepack\\packages\n"
            agents_md.write_text(user_notes, encoding="utf-8")

            # Fan out bounded memory first so the WOLFE_MEMORY block exists alongside user notes.
            memory_store.sync_memory_to_providers(mem_dir=mem_dir, home_dir=fake_home)
            seeded = agents_md.read_text(encoding="utf-8")
            self.assertIn(memory_store.MARKER_START, seeded)
            self.assertIn(memory_store.MARKER_END, seeded)
            self.assertIn("Keep these lines exactly as written.", seeded)

            rep = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=tmp / "claude",
                gemini_config=tmp / "gemini",
                codex_home=codex_home,
                targets=["codex"],
            )
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["results"]["codex"]["standing_rules"]["status"], "updated")

            merged = agents_md.read_text(encoding="utf-8")
            # User content and the memory block survive intact; standing rules are added.
            self.assertIn("Keep these lines exactly as written.", merged)
            self.assertIn("Path: C:\\code\\wolfepack\\packages", merged)
            self.assertIn(memory_store.MARKER_START, merged)
            self.assertIn(memory_store.MARKER_END, merged)
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_START, merged)
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_END, merged)
            self.assertIn(RULE_ONE_SNIPPET, merged)
            self.assertNotIn("<wolfepack-path>", merged)
            # The memory block body itself is untouched by the standing-rules upsert.
            mem_block = memory_store._extract_managed_block(merged)
            self.assertIsNotNone(mem_block)
            self.assertIn("WolfePack Bounded Memory", mem_block)

            # Both checkers agree the file is in sync.
            self.assertTrue(
                sync_skills_mod.sync_skills(
                    repo_dir=REPO_ROOT,
                    claude_home=tmp / "claude",
                    gemini_config=tmp / "gemini",
                    codex_home=codex_home,
                    targets=["codex"],
                    check_only=True,
                )["ok"]
            )
            self.assertTrue(memory_store.check_sync_status(mem_dir, home_dir=fake_home)["in_sync"])

            # Re-syncing memory (after a USER.md edit) keeps the standing-rules block intact.
            memory_store.save_memory_doc(
                "user", "# User Profile\n\n- Prefers terse reports.\n", mem_dir=mem_dir, home_dir=fake_home
            )
            memory_store.sync_memory_to_providers(mem_dir=mem_dir, home_dir=fake_home)
            after = agents_md.read_text(encoding="utf-8")
            self.assertIn("Keep these lines exactly as written.", after)
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_START, after)
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_END, after)
            self.assertIn(RULE_ONE_SNIPPET, after)
            self.assertIn("Prefers terse reports.", after)
            self.assertTrue(memory_store.check_sync_status(mem_dir, home_dir=fake_home)["in_sync"])
            self.assertTrue(
                sync_skills_mod.sync_skills(
                    repo_dir=REPO_ROOT,
                    claude_home=tmp / "claude",
                    gemini_config=tmp / "gemini",
                    codex_home=codex_home,
                    targets=["codex"],
                    check_only=True,
                )["ok"]
            )

    def test_codex_managed_block_repairs_orphan_start_marker_and_writes_atomically(self):
        import memory_store

        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            fake_home = tmp / "home"
            codex_home = fake_home / ".codex"
            codex_home.mkdir(parents=True)
            agents_md = codex_home / "AGENTS.md"

            # Seed an orphaned STANDING_RULES start marker followed by a valid WOLFE_MEMORY block.
            agents_md.write_text(
                "# Personal notes\n\n"
                f"{sync_skills_mod.STANDING_RULES_MARKER_START}\n"
                "corrupted half-written rules\n\n"
                f"{memory_store.MARKER_START}\n"
                "# WolfePack Bounded Memory\n"
                "keep this memory block\n"
                f"{memory_store.MARKER_END}\n",
                encoding="utf-8",
            )

            pre = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=tmp / "claude",
                gemini_config=tmp / "gemini",
                codex_home=codex_home,
                targets=["codex"],
                check_only=True,
            )
            self.assertFalse(pre["ok"])
            self.assertEqual(pre["results"]["codex"]["standing_rules"]["status"], "drifted")

            healed = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=tmp / "claude",
                gemini_config=tmp / "gemini",
                codex_home=codex_home,
                targets=["codex"],
            )
            self.assertTrue(healed["ok"])
            self.assertEqual(healed["results"]["codex"]["standing_rules"]["status"], "updated")

            text = agents_md.read_text(encoding="utf-8")
            self.assertEqual(text.count(sync_skills_mod.STANDING_RULES_MARKER_START), 1)
            self.assertEqual(text.count(sync_skills_mod.STANDING_RULES_MARKER_END), 1)
            self.assertNotIn("corrupted half-written rules", text)
            self.assertIn("# Personal notes", text)
            self.assertIn("keep this memory block", text)
            self.assertEqual(text.count(memory_store.MARKER_START), 1)
            self.assertEqual(text.count(memory_store.MARKER_END), 1)
            # Atomic write leaves no leftover .tmp files behind.
            leftover_tmps = [p.name for p in codex_home.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftover_tmps, [])

            post = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=tmp / "claude",
                gemini_config=tmp / "gemini",
                codex_home=codex_home,
                targets=["codex"],
                check_only=True,
            )
            self.assertTrue(post["ok"])

    def test_sync_from_git_worktree_reads_worktree_sources_and_renders_canonical_main_root(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            main_repo = tmp / "main"
            wt_repo = tmp / "wt"
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"

            main_repo.mkdir()
            (main_repo / "templates").mkdir()
            (main_repo / "skills" / "sample-skill").mkdir(parents=True)
            (main_repo / "VERSION").write_bytes(b"9.9.9\n")
            template_body = (
                "# Standing Rules\n\n"
                "- Sync skills via `<wolfepack-path>/scripts/sync-skills.py`.\n"
                "- Preview via `C:/code/wolfepack/scripts/set-preview.py`.\n"
            )
            (main_repo / "templates" / "antigravity-plugin-AGENTS.md").write_bytes(
                template_body.encode("utf-8")
            )
            skill_body = (
                "---\n"
                "name: sample-skill\n"
                "description: Sample skill fixture for canonical-root resolution tests.\n"
                "---\n\n"
                "Run `python <wolfepack-path>/scripts/set-preview.py`.\n"
                "main-version-marker\n"
            )
            (main_repo / "skills" / "sample-skill" / "SKILL.md").write_bytes(
                skill_body.encode("utf-8")
            )

            def _git(*args: str, cwd: pathlib.Path) -> None:
                proc = subprocess.run(
                    ["git", "-C", str(cwd), *args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    raise AssertionError(
                        f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr}"
                    )

            _git("init", cwd=main_repo)
            _git("config", "user.email", "test@example.com", cwd=main_repo)
            _git("config", "user.name", "Test", cwd=main_repo)
            _git("add", "-A", cwd=main_repo)
            _git("-c", "commit.gpgsign=false", "commit", "-m", "seed", cwd=main_repo)

            try:
                _git("worktree", "add", str(wt_repo), "-b", "feat-wt", cwd=main_repo)

                # Worktree-local edits prove sync reads source files from the worktree.
                (wt_repo / "skills" / "sample-skill" / "SKILL.md").write_bytes(
                    (skill_body + "worktree-only-edit\n").encode("utf-8")
                )
                (wt_repo / "templates" / "antigravity-plugin-AGENTS.md").write_bytes(
                    (template_body + "worktree-only-edit\n").encode("utf-8")
                )

                # A linked worktree resolves to the canonical main checkout; the
                # main checkout itself resolves to itself.
                self.assertEqual(
                    sync_skills_mod.resolve_canonical_repo_root(wt_repo),
                    main_repo.resolve(),
                )
                self.assertEqual(
                    sync_skills_mod.resolve_canonical_repo_root(main_repo),
                    main_repo.resolve(),
                )

                rep = sync_skills_mod.sync_skills(
                    repo_dir=wt_repo,
                    claude_home=claude_home,
                    gemini_config=gemini_cfg,
                    codex_home=codex_home,
                    targets=["claude", "antigravity", "codex"],
                )
                self.assertTrue(rep["ok"], rep.get("validation_errors"))
                self.assertEqual(rep["repo_dir"], str(wt_repo.resolve()))
                self.assertEqual(rep["canonical_repo_dir"], str(main_repo.resolve()))

                main_posix = main_repo.resolve().as_posix()
                wt_posix = wt_repo.resolve().as_posix()
                agy_plugin = gemini_cfg / "plugins" / "wolfepack"
                synced_texts = [
                    (claude_home / "skills" / "sample-skill" / "SKILL.md").read_text(encoding="utf-8"),
                    (agy_plugin / "skills" / "sample-skill" / "SKILL.md").read_text(encoding="utf-8"),
                    (codex_home / "skills" / "sample-skill" / "SKILL.md").read_text(encoding="utf-8"),
                    (claude_home / "rules" / "wolfepack-standing-rules.md").read_text(encoding="utf-8"),
                    (agy_plugin / "rules" / "AGENTS.md").read_text(encoding="utf-8"),
                    (codex_home / "AGENTS.md").read_text(encoding="utf-8"),
                ]
                for text in synced_texts:
                    # Source content came from the worktree...
                    self.assertIn("worktree-only-edit", text)
                    # ...but rendered paths point at the canonical main checkout.
                    self.assertIn(main_posix, text)
                    self.assertNotIn(wt_posix, text)
                    self.assertNotIn("<wolfepack-path>", text)

                rc = sync_skills_mod.main(
                    [
                        "--repo", str(wt_repo),
                        "--claude-home", str(claude_home),
                        "--gemini-config", str(gemini_cfg),
                        "--codex-home", str(codex_home),
                        "--targets", "claude,antigravity,codex",
                        "--check",
                    ]
                )
                self.assertEqual(rc, 0)
            finally:
                # Remove the linked worktree so Windows temp cleanup never fails.
                subprocess.run(
                    ["git", "-C", str(main_repo), "worktree", "remove", "--force", str(wt_repo)],
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_sync_from_non_git_temp_dir_falls_back_to_explicit_repo_dir(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            plain_repo = tmp / "plain"
            (plain_repo / "templates").mkdir(parents=True)
            (plain_repo / "skills" / "temp-skill").mkdir(parents=True)
            (plain_repo / "VERSION").write_bytes(b"8.8.8\n")
            (plain_repo / "templates" / "antigravity-plugin-AGENTS.md").write_bytes(
                b"# Standing Rules\n\n- Sync via `<wolfepack-path>/scripts/sync-skills.py`.\n"
            )
            (plain_repo / "skills" / "temp-skill" / "SKILL.md").write_bytes(
                b"---\nname: temp-skill\ndescription: Temp-dir skill fixture.\n---\n\n"
                b"Preview via `<wolfepack-path>/scripts/set-preview.py`.\n"
            )

            # A plain non-git directory (no `.git` entry) resolves to itself.
            self.assertEqual(
                sync_skills_mod.resolve_canonical_repo_root(plain_repo),
                plain_repo.resolve(),
            )

            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"
            rc = sync_skills_mod.main(
                [
                    "--repo", str(plain_repo),
                    "--claude-home", str(claude_home),
                    "--gemini-config", str(gemini_cfg),
                    "--codex-home", str(codex_home),
                    "--targets", "claude,antigravity,codex",
                ]
            )
            self.assertEqual(rc, 0)

            plain_posix = plain_repo.resolve().as_posix()
            agy_plugin = gemini_cfg / "plugins" / "wolfepack"
            synced_texts = [
                (claude_home / "skills" / "temp-skill" / "SKILL.md").read_text(encoding="utf-8"),
                (claude_home / "rules" / "wolfepack-standing-rules.md").read_text(encoding="utf-8"),
                (agy_plugin / "rules" / "AGENTS.md").read_text(encoding="utf-8"),
                (codex_home / "AGENTS.md").read_text(encoding="utf-8"),
            ]
            for text in synced_texts:
                self.assertIn(plain_posix, text)
                self.assertNotIn("<wolfepack-path>", text)

            # Fallbacks when git cannot run (OSError) or exits non-zero: a
            # directory that does carry a `.git` entry must still resolve safely.
            fake_dir = tmp / "fake-git"
            (fake_dir / ".git").mkdir(parents=True)

            class _BrokenSubprocess:
                SubprocessError = subprocess.SubprocessError

                @staticmethod
                def run(*args, **kwargs):
                    raise OSError("git unavailable")

            class _FailingSubprocess:
                SubprocessError = subprocess.SubprocessError

                @staticmethod
                def run(*args, **kwargs):
                    return subprocess.CompletedProcess(args, 1, "", "fatal: not a git repository")

            with mock.patch.object(sync_skills_mod, "subprocess", _BrokenSubprocess):
                self.assertEqual(
                    sync_skills_mod.resolve_canonical_repo_root(fake_dir),
                    fake_dir.resolve(),
                )
            with mock.patch.object(sync_skills_mod, "subprocess", _FailingSubprocess):
                self.assertEqual(
                    sync_skills_mod.resolve_canonical_repo_root(fake_dir),
                    fake_dir.resolve(),
                )


# ---------------------------------------------------------------------------
# wp-36c.9: the dedicated headless-launch Profile V2 file (wolfeden.config.toml)
# ---------------------------------------------------------------------------

class TestCodexProfileSync(unittest.TestCase):
    """``sync-skills.py`` manages top-level keys (CLAUDE.md project-doc fallback
    + 128 KiB cap) inside ``~/.codex/wolfeden.config.toml`` (Config Profile V2):
    appended or refreshed as a managed comment block, user content preserved,
    ``config.toml`` never touched, and user-defined overrides or malformed TOML
    skipped cleanly (never drift).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.codex_home = self.tmp / "codex"
        self.codex_home.mkdir()
        self.cfg = self.codex_home / "wolfeden.config.toml"
        self.main_cfg = self.codex_home / "config.toml"

    def _sync(self, **kwargs):
        return sync_skills_mod.sync_skills(
            repo_dir=REPO_ROOT,
            claude_home=self.tmp / "claude",
            gemini_config=self.tmp / "gemini",
            codex_home=self.codex_home,
            targets=["codex"],
            **kwargs,
        )

    def _profile_status(self, rep):
        return rep["results"]["codex"]["codex_profile"]["status"]

    def _parse_toml(self, text):
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
            self.skipTest("tomllib (Python 3.11+) required to validate wolfeden.config.toml")
        return tomllib.loads(text)

    def test_fresh_install_lifecycle_and_toml_validity(self):
        # Dry run creates nothing.
        dry = self._sync(dry_run=True)
        self.assertEqual(self._profile_status(dry), "would_install")
        self.assertFalse(self.cfg.exists())
        self.assertFalse(self.main_cfg.exists())

        # Check reports the profile missing before install.
        pre = self._sync(check_only=True)
        self.assertFalse(pre["ok"])
        self.assertEqual(self._profile_status(pre), "missing")
        self.assertFalse(self.cfg.exists())
        self.assertFalse(self.main_cfg.exists())

        # Install: markers, top-level keys, LF bytes, no BOM, valid TOML.
        rep = self._sync()
        self.assertTrue(rep["ok"])
        self.assertEqual(self._profile_status(rep), "installed")
        self.assertFalse(self.main_cfg.exists())
        raw = self.cfg.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw)
        text = raw.decode("utf-8")
        self.assertIn(sync_skills_mod.CODEX_PROFILE_MARKER_START, text)
        self.assertIn(sync_skills_mod.CODEX_PROFILE_MARKER_END, text)
        self.assertNotIn("[profiles.wolfeden]", text)
        parsed = self._parse_toml(text)
        self.assertEqual(parsed["project_doc_max_bytes"], 131072)
        self.assertEqual(parsed["project_doc_fallback_filenames"], ["CLAUDE.md"])

        # Re-run is a no-op; check passes right after.
        again = self._sync()
        self.assertEqual(self._profile_status(again), "up_to_date")
        self.assertTrue(again["ok"])
        self.assertTrue(self._sync(check_only=True)["ok"])

    def test_user_config_is_preserved_and_main_config_untouched(self):
        main_user = 'model = "gpt-5-codex"\n\n[profiles.mine]\nreasoning_effort = "high"\n'
        self.main_cfg.write_text(main_user, encoding="utf-8")
        profile_user = '# User comment: project_doc_max_bytes = 4096\nmodel = "o3"\n'
        self.cfg.write_text(profile_user, encoding="utf-8")

        rep = self._sync()
        self.assertEqual(self._profile_status(rep), "updated")
        self.assertTrue(rep["ok"])
        # User's interactive config.toml is never touched.
        self.assertEqual(self.main_cfg.read_text(encoding="utf-8"), main_user)

        merged = self.cfg.read_text(encoding="utf-8")
        self.assertIn('model = "o3"', merged)
        self.assertIn("# User comment: project_doc_max_bytes = 4096", merged)
        self.assertIn(sync_skills_mod.CODEX_PROFILE_MARKER_START, merged)
        self.assertNotIn("[profiles.wolfeden]", merged)
        parsed = self._parse_toml(merged)
        self.assertEqual(parsed["model"], "o3")
        self.assertEqual(parsed["project_doc_max_bytes"], 131072)
        self.assertEqual(parsed["project_doc_fallback_filenames"], ["CLAUDE.md"])
        self.assertTrue(self._sync(check_only=True)["ok"])

    def test_drift_detected_and_repaired(self):
        self._sync()
        original = self.cfg.read_text(encoding="utf-8")
        tampered = original.replace(
            "project_doc_max_bytes = 131072", "project_doc_max_bytes = 4096")
        self.assertNotEqual(tampered, original)
        self.cfg.write_text(tampered, encoding="utf-8")

        chk = self._sync(check_only=True)
        self.assertFalse(chk["ok"])
        self.assertEqual(self._profile_status(chk), "drifted")
        # --check is strictly non-mutating.
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), tampered)

        rep = self._sync()
        self.assertEqual(self._profile_status(rep), "updated")
        self.assertTrue(rep["ok"])
        healed = self.cfg.read_text(encoding="utf-8")
        self.assertIn("project_doc_max_bytes = 131072", healed)
        self.assertNotIn("project_doc_max_bytes = 4096", healed)
        self.assertEqual(self._parse_toml(healed)["project_doc_max_bytes"], 131072)
        self.assertTrue(self._sync(check_only=True)["ok"])

    def test_user_defined_managed_keys_win_and_file_is_never_touched(self):
        for user in (
            "# My own cap\nproject_doc_max_bytes = 8192\n",
            'project_doc_fallback_filenames = ["AGENTS.md"]\n',
        ):
            with self.subTest(user=user.strip()):
                self.cfg.write_text(user, encoding="utf-8")
                rep = self._sync()
                self.assertEqual(self._profile_status(rep), "skipped_user_defined")
                self.assertTrue(rep["ok"])
                self.assertEqual(self.cfg.read_text(encoding="utf-8"), user)
                chk = self._sync(check_only=True)
                self.assertEqual(self._profile_status(chk), "skipped_user_defined")
                self.assertTrue(chk["ok"])

    def test_malformed_or_table_only_profile_is_skipped_without_corruption(self):
        for user in (
            'model = ["unclosed\n',
            '[features]\nmulti_agent = true\n',
        ):
            with self.subTest(user=user.strip()):
                self.cfg.write_text(user, encoding="utf-8")
                rep = self._sync()
                self.assertEqual(self._profile_status(rep), "skipped_user_defined")
                self.assertTrue(rep["ok"])
                self.assertEqual(self.cfg.read_text(encoding="utf-8"), user)
                chk = self._sync(check_only=True)
                self.assertEqual(self._profile_status(chk), "skipped_user_defined")
                self.assertTrue(chk["ok"])

    def test_orphan_start_marker_is_repaired(self):
        seeded = (
            "# user notes\n"
            f"{sync_skills_mod.CODEX_PROFILE_MARKER_START}\n"
            "half-written block\n"
        )
        self.cfg.write_text(seeded, encoding="utf-8")
        chk = self._sync(check_only=True)
        self.assertFalse(chk["ok"])
        self.assertEqual(self._profile_status(chk), "drifted")

        rep = self._sync()
        self.assertEqual(self._profile_status(rep), "updated")
        text = self.cfg.read_text(encoding="utf-8")
        self.assertEqual(text.count(sync_skills_mod.CODEX_PROFILE_MARKER_START), 1)
        self.assertEqual(text.count(sync_skills_mod.CODEX_PROFILE_MARKER_END), 1)
        self.assertNotIn("half-written block", text)
        self.assertIn("# user notes", text)
        parsed = self._parse_toml(text)
        self.assertEqual(parsed["project_doc_max_bytes"], 131072)
        self.assertEqual(parsed["project_doc_fallback_filenames"], ["CLAUDE.md"])
        self.assertTrue(self._sync(check_only=True)["ok"])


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
