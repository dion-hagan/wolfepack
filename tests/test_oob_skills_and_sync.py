"""Hermetic tests for the generalized ``<wolfepack-path>`` rendering in
``scripts/sync-skills.py`` plus out-of-the-box (OOB) skill/template parity
with the live WolfeDen schemas: dispatch cards, fleet guardrails, janitor
hygiene, local file preview, and multi-pack bridge addressing.

Every sync invocation here targets temporary provider directories
(``--claude-home`` / ``--gemini-config`` / ``--codex-home`` or the matching
``sync_skills`` kwargs); the live ``~/.claude``, ``~/.gemini`` and
``~/.codex`` directories are never read or written.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "oob_sync_skills_mod", REPO_ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


sync_skills_mod = _load_sync_skills()

# Strict guard: no skill or template may hardcode a local wolfepack checkout.
HARDCODED_CHECKOUT_RE = re.compile(rb"c:[/\\]code[/\\]wolfepack", re.IGNORECASE)

# The OOB skills this branch introduces/refreshes, checked across targets.
OOB_SKILLS = ("recall", "propose-skill", "project-bridge", "wolfeden-cards-and-fleet")

# CSS custom properties emitted by buildHtmlReportThemeCss (index.html).
EXPECTED_THEME_PROPS = {
    "bg", "surface", "surface-2", "border", "border-strong", "text", "muted", "dim",
    "accent", "claude", "ok", "warn", "danger", "font-sans", "font-mono",
}


def _extract_function_body(source: str, marker: str) -> str:
    """Return the brace-matched body of ``function <marker>(...) { ... }``.

    Skips JS string literals so ``{`` / ``}`` inside CSS strings are not
    miscounted.
    """
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    idx = brace
    quote = ""
    while idx < len(source):
        ch = source[idx]
        if quote:
            if ch == "\\":
                idx += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[brace:idx + 1]
        idx += 1
    raise AssertionError(f"unbalanced braces after {marker!r}")


class TestHardcodedPathGuard(unittest.TestCase):
    def test_no_hardcoded_wolfepack_paths_in_skills_or_templates(self):
        offenders: list[str] = []
        scanned = 0
        for root_name in ("skills", "templates"):
            root = REPO_ROOT / root_name
            self.assertTrue(root.is_dir(), f"missing canonical {root_name}/ directory")
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                scanned += 1
                raw = path.read_bytes()
                if not HARDCODED_CHECKOUT_RE.search(raw):
                    continue
                rel = path.relative_to(REPO_ROOT).as_posix()
                for lineno, line in enumerate(raw.split(b"\n"), start=1):
                    if HARDCODED_CHECKOUT_RE.search(line):
                        offenders.append(
                            f"{rel}:{lineno}: {line.decode('utf-8', 'replace').strip()}"
                        )
        self.assertGreater(scanned, 0, "guard walked zero files under skills/ or templates/")
        self.assertEqual(
            offenders,
            [],
            "hardcoded local checkout paths are forbidden in skills/ and templates/:\n"
            + "\n".join(offenders),
        )


class TestRenderTextGenericSubstitution(unittest.TestCase):
    def test_render_text_substitutes_wolfepack_path_generically_and_preserves_worktrees(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            checkout = tmp / "custom-checkout"
            checkout.mkdir()
            checkout = checkout.resolve()
            posix = checkout.as_posix()

            cases = [
                # Arbitrary (even not-yet-existing) tools substitute generically.
                ("<wolfepack-path>/scripts/recall.py", f"{posix}/scripts/recall.py"),
                ("<wolfepack-path>/scripts/propose-skill.py", f"{posix}/scripts/propose-skill.py"),
                ("<wolfepack-path>/scripts/arbitrary-future-tool.py", f"{posix}/scripts/arbitrary-future-tool.py"),
                # Windows-backslash forms render with native separators.
                (
                    r"<wolfepack-path>\packages\packrun\packrun.ps1",
                    str(checkout.joinpath("packages", "packrun", "packrun.ps1")),
                ),
                (r"<wolfepack-path>\tools\custom.ps1", str(checkout.joinpath("tools", "custom.ps1"))),
                # Bare placeholder.
                ("<wolfepack-path>", posix),
                # Legacy hardcoded literals still fall back to the same checkout.
                ("C:/code/wolfepack/scripts/other.py", f"{posix}/scripts/other.py"),
                (
                    r"C:\code\wolfepack\packages\packrun\packrun.ps1",
                    str(checkout.joinpath("packages", "packrun", "packrun.ps1")),
                ),
                (r"C:\code\wolfepack", str(checkout)),
            ]
            for src, expected in cases:
                self.assertEqual(
                    sync_skills_mod._render_text(src, checkout), expected, f"_render_text({src!r})"
                )

            # Sibling worktree checkouts must survive untouched.
            wt_text = "Work in C:/code/wolfepack-wt/vesper-branch and C:\\code\\wolfepack-wt\\other-branch."
            rendered_wt = sync_skills_mod._render_text(wt_text, checkout)
            self.assertIn("C:/code/wolfepack-wt/vesper-branch", rendered_wt)
            self.assertIn("C:\\code\\wolfepack-wt\\other-branch", rendered_wt)

            # Delimiters (quotes / backticks) end a backslash subpath cleanly.
            delimited = sync_skills_mod._render_text(
                r"& '<wolfepack-path>\tools\helper.ps1' and `python <wolfepack-path>/scripts/x.py`",
                checkout,
            )
            self.assertIn(str(checkout.joinpath("tools", "helper.ps1")), delimited)
            self.assertIn(f"`python {posix}/scripts/x.py`", delimited)
            self.assertNotIn("<wolfepack-path>", delimited)


class TestHermeticSyncAllProviders(unittest.TestCase):
    def _make_temp_repo(self, tmp: pathlib.Path) -> pathlib.Path:
        """A non-git checkout with a custom path, one skill and the rules template."""
        repo = tmp / "my-pack-checkout"
        (repo / "skills" / "sample-tool-skill").mkdir(parents=True)
        (repo / "templates").mkdir()
        (repo / "VERSION").write_bytes(b"7.7.7\n")
        (repo / "templates" / "antigravity-plugin-AGENTS.md").write_bytes(
            b"# Standing Rules\n\n"
            b"- Custom tool: `python <wolfepack-path>/scripts/custom-tool.py`\n"
            b"- Helper: `& '<wolfepack-path>\\tools\\helper.ps1'`\n"
        )
        (repo / "skills" / "sample-tool-skill" / "SKILL.md").write_bytes(
            b"---\n"
            b"name: sample-tool-skill\n"
            b"description: Fixture skill for generic placeholder rendering tests.\n"
            b"---\n\n"
            b"Run `python <wolfepack-path>/scripts/custom-tool.py --help`.\n"
            b"Helper at `<wolfepack-path>\\tools\\helper.ps1`.\n"
        )
        return repo

    def test_sync_skills_hermetic_all_providers_and_check_cli(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = self._make_temp_repo(tmp).resolve()
            repo_posix = repo.as_posix()
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"

            argv = [
                "--repo", str(repo),
                "--claude-home", str(claude_home),
                "--gemini-config", str(gemini_cfg),
                "--codex-home", str(codex_home),
                "--targets", "claude,antigravity,codex",
            ]
            self.assertEqual(sync_skills_mod.main(argv), 0)

            agy_plugin = gemini_cfg / "plugins" / "wolfepack"
            content_files = [
                claude_home / "skills" / "sample-tool-skill" / "SKILL.md",
                claude_home / "rules" / "wolfepack-standing-rules.md",
                agy_plugin / "rules" / "AGENTS.md",
                agy_plugin / "skills" / "sample-tool-skill" / "SKILL.md",
                codex_home / "skills" / "sample-tool-skill" / "SKILL.md",
                codex_home / "AGENTS.md",
            ]
            for path in content_files + [agy_plugin / "plugin.json"]:
                self.assertTrue(path.is_file(), f"missing rendered file: {path}")
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("<wolfepack-path>", text)
                self.assertNotIn("C:/code/wolfepack", text)
                self.assertNotIn("C:\\code\\wolfepack", text)
            for path in content_files:
                self.assertIn(repo_posix, path.read_text(encoding="utf-8"), f"{path} lacks the resolved checkout path")

            # Both placeholder forms resolved: posix form with /, backslash
            # form with native separators.
            skill_text = (claude_home / "skills" / "sample-tool-skill" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(f"{repo_posix}/scripts/custom-tool.py", skill_text)
            self.assertIn(str(repo.joinpath("tools", "helper.ps1")), skill_text)

            # Antigravity manifest carries the temp repo's VERSION.
            manifest = (agy_plugin / "plugin.json").read_text(encoding="utf-8")
            self.assertIn("7.7.7", manifest)

            # Codex standing rules live in the managed marker block.
            codex_text = (codex_home / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_START, codex_text)
            self.assertIn(sync_skills_mod.STANDING_RULES_MARKER_END, codex_text)

            # --check passes immediately after sync...
            self.assertEqual(sync_skills_mod.main(argv + ["--check"]), 0)

            # ...and fails on drift in one synced skill.
            (claude_home / "skills" / "sample-tool-skill" / "SKILL.md").write_text(
                "drifted\n", encoding="utf-8"
            )
            self.assertEqual(sync_skills_mod.main(argv + ["--check"]), 1)

            # The real canonical repo syncs hermetically into temp homes.
            real_claude = tmp / "real-claude"
            real_gemini = tmp / "real-gemini-config"
            real_codex = tmp / "real-codex"
            rep = sync_skills_mod.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=real_claude,
                gemini_config=real_gemini,
                codex_home=real_codex,
                targets=["claude", "antigravity", "codex"],
            )
            self.assertTrue(rep["ok"], rep.get("validation_errors"))
            self.assertEqual(rep["validation_errors"], [])
            for name in OOB_SKILLS:
                self.assertIn(name, rep["skills"])

            canonical_posix = pathlib.Path(rep["canonical_repo_dir"]).as_posix()
            rendered_roots = [
                real_claude / "skills",
                real_gemini / "plugins" / "wolfepack" / "skills",
                real_codex / "skills",
            ]
            for root in rendered_roots:
                for name in OOB_SKILLS:
                    skill_md = root / name / "SKILL.md"
                    self.assertTrue(skill_md.is_file(), f"missing {skill_md}")
                    self.assertNotIn("<wolfepack-path>", skill_md.read_text(encoding="utf-8"))

            # recall's placeholder resolved against the canonical checkout.
            recall_text = (real_claude / "skills" / "recall" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(f"{canonical_posix}/scripts/recall.py", recall_text)

            # Standing rules fanned out to all three providers, placeholders gone.
            for rules_path in (
                real_claude / "rules" / "wolfepack-standing-rules.md",
                real_gemini / "plugins" / "wolfepack" / "rules" / "AGENTS.md",
                real_codex / "AGENTS.md",
            ):
                text = rules_path.read_text(encoding="utf-8")
                self.assertNotIn("<wolfepack-path>", text)
                self.assertIn(f"{canonical_posix}/scripts/sync-skills.py", text)

            rc = sync_skills_mod.main(
                [
                    "--repo", str(REPO_ROOT),
                    "--claude-home", str(real_claude),
                    "--gemini-config", str(real_gemini),
                    "--codex-home", str(real_codex),
                    "--targets", "claude,antigravity,codex",
                    "--check",
                ]
            )
            self.assertEqual(rc, 0)


class TestSkillAndTemplateHygiene(unittest.TestCase):
    CLEAN_REQUIRED = (
        "skills/wolfeden-cards-and-fleet/SKILL.md",
        "skills/project-bridge/SKILL.md",
        "skills/recall/SKILL.md",
        "skills/propose-skill/SKILL.md",
        "templates/antigravity-plugin-AGENTS.md",
    )

    def test_all_skills_and_standing_rules_validate_cleanly(self):
        skills_dir = REPO_ROOT / "skills"
        found = sorted(p for p in skills_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        self.assertTrue(found, "no canonical skills found under skills/")
        for sdir in found:
            errs = sync_skills_mod.validate_skill_dir(sdir)
            self.assertEqual(errs, [], f"validation failed for {sdir.name}: {errs}")

        for rel in self.CLEAN_REQUIRED:
            path = REPO_ROOT / rel
            self.assertTrue(path.is_file(), f"missing {rel}")
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{rel} starts with a UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{rel} contains CRLF line endings")

        tpl_size = len((REPO_ROOT / "templates" / "antigravity-plugin-AGENTS.md").read_bytes())
        self.assertLess(
            tpl_size, 24 * 1024, f"standing-rules template is {tpl_size} bytes (must stay under 24 KiB)"
        )


class TestProjectBridgeSkillParity(unittest.TestCase):
    def test_project_bridge_skill_documents_v3_multipack_and_4000_char_limit(self):
        text = (REPO_ROOT / "skills" / "project-bridge" / "SKILL.md").read_text(encoding="utf-8")
        # Multi-pack v3 addressing.
        self.assertIn("#<project>/<pack>", text)
        self.assertIn("/<pack>", text)
        self.assertIn("target_pack_id", text)
        self.assertIn("pack_not_found", text)
        # Failover & simultaneous routing modes.
        self.assertIn("failover", text)
        self.assertIn("simultaneous", text)
        self.assertIn("/failover", text)
        # Per-pack sovereignty.
        self.assertIn("to_pack_id", text)
        self.assertIn("live_lead_seat_exists", text)
        # Body limit is 4000 chars; the stale 1200 limit is gone.
        self.assertIn("4000", text)
        self.assertIn("<= 4000", text)
        self.assertNotIn("<= 1200", text)


class TestWolfedenCardsAndFleetSkillParity(unittest.TestCase):
    def test_wolfeden_cards_and_fleet_skill_matches_live_schemas(self):
        skill = (REPO_ROOT / "skills" / "wolfeden-cards-and-fleet" / "SKILL.md").read_text(encoding="utf-8")
        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        planner = (WOLFEDEN_DIR / "fleet_planner.py").read_text(encoding="utf-8")

        # 1. Work sizes come straight from DISPATCH_CARD_WORK_SIZES.
        m_sizes = re.search(r"DISPATCH_CARD_WORK_SIZES\s*=\s*\[([^\]]*)\]", html)
        self.assertIsNotNone(m_sizes, "DISPATCH_CARD_WORK_SIZES not found in index.html")
        work_sizes = re.findall(r'"([^"]+)"', m_sizes.group(1))
        self.assertEqual(work_sizes, ["quick_fix", "task", "feature", "epic", "initiative"])
        for size in work_sizes:
            self.assertIn(size, skill, f"work size '{size}' not documented in the skill")

        # 2. Every dispatch-card field is documented.
        for field in (
            "target_project", "target_alpha", "work_size", "title", "summary",
            "bead_count", "est_pups", "recommended_action", "rationale", "payload",
            "dispatch", "queue",
        ):
            self.assertIn(field, skill, f"dispatch-card field '{field}' not documented in the skill")

        # 3. Theme CSS custom properties emitted by buildHtmlReportThemeCss.
        fn_body = _extract_function_body(html, "function buildHtmlReportThemeCss")
        emitted = set(re.findall(r"--([A-Za-z0-9-]+):", fn_body))
        self.assertEqual(
            emitted,
            EXPECTED_THEME_PROPS,
            f"buildHtmlReportThemeCss tokens drifted: extra={sorted(emitted - EXPECTED_THEME_PROPS)} "
            f"missing={sorted(EXPECTED_THEME_PROPS - emitted)}",
        )
        for prop in sorted(EXPECTED_THEME_PROPS):
            self.assertIn(f"--{prop}", skill, f"theme token '--{prop}' not documented in the skill")

        # 4. Fleet planner constants & the endpoints the skill documents.
        m_ver = re.search(r'FLEET_QUOTE_SCHEMA_VERSION\s*=\s*"([^"]+)"', planner)
        self.assertIsNotNone(m_ver, "FLEET_QUOTE_SCHEMA_VERSION not found in fleet_planner.py")
        self.assertEqual(m_ver.group(1), "fleet_quote.v1")
        self.assertIn("fleet_quote.v1", skill)

        m_cap = re.search(r"SAFE_BASALT_PUP_CAP\s*=\s*(\d+)", planner)
        self.assertIsNotNone(m_cap, "SAFE_BASALT_PUP_CAP not found in fleet_planner.py")
        self.assertEqual(int(m_cap.group(1)), 4)
        self.assertIn("SAFE_BASALT_PUP_CAP = 4", skill)
        self.assertIn("<= 4", skill)
        self.assertIn("qwen4", planner)
        self.assertIn("qwen4", skill)

        for endpoint in (
            "/api/fleet/snapshot", "/api/fleet/pace", "/api/fleet/policy",
            "/api/fleet/simulate", "/api/fleet/quote", "/api/fleet/apply",
            "/api/fleet/audit",
            "/api/janitor/status", "/api/janitor/config", "/api/janitor/run",
            "/api/local-file",
        ):
            self.assertIn(endpoint, skill, f"endpoint '{endpoint}' not documented in the skill")
        self.assertIn("file:///", skill)


class TestStandingRulesTemplateOob(unittest.TestCase):
    def test_standing_rules_template_references_oob_features(self):
        text = (REPO_ROOT / "templates" / "antigravity-plugin-AGENTS.md").read_text(encoding="utf-8")
        for needle in (
            "wolfeden-cards-and-fleet",
            "dispatch-card",
            "/api/fleet/",
            "/api/janitor/",
            "file:///",
        ):
            self.assertIn(needle, text, f"standing-rules template missing '{needle}'")
        # Multi-pack v3 addressing (#<slug>/<pack>).
        self.assertIn("/<pack>", text)


if __name__ == "__main__":
    unittest.main()
