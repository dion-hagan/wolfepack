"""Hermetic tests for Bead wp-ew5.6: Bead Document Attachment standing rule & skills.

Verifies:
  - ``templates/antigravity-plugin-AGENTS.md`` contains the Bead Document
    Attachments rule under Rule #9, stays strictly under 24,576 bytes, uses
    LF-only UTF-8 without BOM, uses ``<wolfepack-path>``, and carries zero
    hardcoded local paths.
  - ``skills/beads-tasks/SKILL.md``, ``skills/wolfeden-cards-and-fleet/SKILL.md``,
    and ``skills/delegate-worker/SKILL.md`` are UTF-8 without BOM, LF-only,
    free of hardcoded local paths, and document ``bead-attach.py``,
    ``--scan-refs``, full-screen ``#beadShowView`` review, and routine
    status/Pulse exclusion.
  - ``scripts/sync-skills.py`` frontmatter/skill validation and hermetic
    temp-dir fan-out succeed cleanly without touching live ``~``.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
AGENTS_TEMPLATE = REPO_ROOT / "templates" / "antigravity-plugin-AGENTS.md"
MODIFIED_SKILLS = (
    "beads-tasks",
    "wolfeden-cards-and-fleet",
    "delegate-worker",
)
CURATED_TAGS = (
    "html report",
    "html update",
    "html spec",
    "html summary",
    "html mockup",
    "html design",
    "html audit",
)

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
_UNIX_HOME_PATH_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+")


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "wp_ew5_6_sync_skills", REPO_ROOT / "scripts" / "sync-skills.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wp_ew5_6_sync_skills"] = mod
    spec.loader.exec_module(mod)
    return mod


def _read_clean(path: pathlib.Path) -> tuple[bytes, str]:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} must not start with UTF-8 BOM"
    assert b"\r\n" not in raw, f"{path} must use LF line endings only"
    assert b"\r" not in raw, f"{path} must not contain CR bytes"
    return raw, raw.decode("utf-8")


def _assert_no_hardcoded_local_paths(label: str, text: str, *, allow_generic_example: bool = False) -> None:
    scrubbed = text.replace("C:/path/to/", "") if allow_generic_example else text
    assert _WINDOWS_DRIVE_PATH_RE.search(scrubbed) is None, (
        f"{label} contains a hardcoded Windows drive path"
    )
    assert _UNIX_HOME_PATH_RE.search(scrubbed) is None, (
        f"{label} contains a hardcoded Unix home path"
    )
    lowered = text.lower()
    assert "c:\\code\\wolfepack" not in lowered, f"{label} hardcodes wolfepack checkout path"
    assert "c:/code/wolfepack" not in lowered, f"{label} hardcodes wolfepack checkout path"


def test_agents_template_rule_size_encoding_and_paths() -> None:
    raw, text = _read_clean(AGENTS_TEMPLATE)
    assert len(raw) < 24576, f"AGENTS template exceeded 24,576 bytes: {len(raw)}"
    _assert_no_hardcoded_local_paths("templates/antigravity-plugin-AGENTS.md", text)
    assert "<wolfepack-path>/scripts/bead-attach.py" in text

    start = text.index("## 9.")
    end = text.index("## 10.")
    rule_nine = text[start:end]
    lower = rule_nine.lower()

    for token in (
        "bead document attachments",
        "bead-attach.py",
        "--scan-refs",
        "#beadshowview",
        "full-screen",
        "pulse",
        "status",
        "brief",
        "resume",
        *CURATED_TAGS,
    ):
        assert token in lower, f"Rule #9 missing required token: {token!r}"


def test_modified_skills_document_bead_attachments_and_exclusions() -> None:
    for name in MODIFIED_SKILLS:
        skill_path = REPO_ROOT / "skills" / name / "SKILL.md"
        _, text = _read_clean(skill_path)
        _assert_no_hardcoded_local_paths(
            f"skills/{name}/SKILL.md", text, allow_generic_example=(name == "wolfeden-cards-and-fleet")
        )
        lower = text.lower()

        for token in (
            "bead-attach.py",
            "--scan-refs",
            "#beadshowview",
            "full-screen",
            "pulse",
            "status",
            "exclude",
        ):
            assert token in lower, f"skills/{name}/SKILL.md missing token: {token!r}"

    _, beads_skill = _read_clean(REPO_ROOT / "skills" / "beads-tasks" / "SKILL.md")
    for token in (
        "Bead Document Attachments (Mandatory)",
        "--bead",
        "--file",
        "--dry-run",
        "pointer",
        "snapshot",
        *CURATED_TAGS,
    ):
        assert token in beads_skill, f"skills/beads-tasks/SKILL.md missing token: {token!r}"

    _, cards_skill = _read_clean(REPO_ROOT / "skills" / "wolfeden-cards-and-fleet" / "SKILL.md")
    for token in ("auto-capture", "bead-attach.py", *CURATED_TAGS):
        assert token in cards_skill, (
            f"skills/wolfeden-cards-and-fleet/SKILL.md missing token: {token!r}"
        )

    _, delegate_skill = _read_clean(REPO_ROOT / "skills" / "delegate-worker" / "SKILL.md")
    assert "Bead Document Attachments" in delegate_skill
    assert "completion summary" in delegate_skill.lower()
    assert "reviewers" in delegate_skill.lower()


def test_sync_skills_validates_and_fans_out_hermetically() -> None:
    sync_skills = _load_sync_skills()

    for name in MODIFIED_SKILLS:
        skill_dir = REPO_ROOT / "skills" / name
        errs = sync_skills.validate_skill_dir(skill_dir)
        assert errs == [], f"validate_skill_dir failed for {name}: {errs}"
        _, text = _read_clean(skill_dir / "SKILL.md")
        fm = sync_skills._parse_frontmatter(text)
        assert fm.get("name") == name
        assert fm.get("description", "").strip()

    with tempfile.TemporaryDirectory() as td:
        tmp = pathlib.Path(td)
        claude_home = tmp / "claude"
        gemini_config = tmp / "gemini-config"
        codex_home = tmp / "codex"
        codex_home.mkdir()

        report = sync_skills.sync_skills(
            repo_dir=REPO_ROOT,
            claude_home=claude_home,
            gemini_config=gemini_config,
            codex_home=codex_home,
        )
        assert report["ok"], report.get("validation_errors")
        for name in MODIFIED_SKILLS:
            assert name in report["skills"]

        rule_outputs = {
            "claude": claude_home / "rules" / "wolfepack-standing-rules.md",
            "antigravity": gemini_config / "plugins" / "wolfepack" / "rules" / "AGENTS.md",
            "codex": codex_home / "AGENTS.md",
        }
        for label, path in rule_outputs.items():
            text = path.read_text(encoding="utf-8")
            assert "Bead Document Attachments" in text, f"Rule missing in {label} output"
            assert "bead-attach.py" in text, f"CLI missing in {label} output"
            assert "<wolfepack-path>" not in text, f"Unrendered placeholder in {label} output"
