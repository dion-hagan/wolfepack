"""Hermetic tests for Bead wp-3qi.19: docs, /guide, Living Guide, Rule #16, and core-vs-plugin skill.

Verifies:
  - `docs/wiki/Plugins-Overview.md`, `docs/wiki/Building-and-Upstreaming-Plugins.md`,
    `packages/wolfeden/guide.html`, `docs/glossary.md`, and `docs/faq.md` cover
    the Core SQLite WAL async job runner rationale, `jobs.async@1.0.0`,
    `community.wolfepack.async-jobs`, and the 3-Gate Core-vs-Plugin model
    including `GRADUATION_PENDING`.
  - `templates/antigravity-plugin-AGENTS.md` contains Rule #16 before Fast
    Escalation, stays strictly under 24 KiB (24,576 bytes), is UTF-8 without BOM,
    LF-only, and carries zero hardcoded checkout paths or private persona names.
  - `skills/core-vs-plugin/SKILL.md` passes `sync-skills.py` validation, is
    UTF-8 without BOM, LF-only, uses `<wolfepack-path>` placeholders, covers all
    11 manifest-contributed surfaces (including `jobs.async`), the 3-Gate
    decision tree, and `GRADUATION_PENDING`, and fans out cleanly in a hermetic
    temp-dir sync.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WIKI_OVERVIEW = REPO_ROOT / "docs" / "wiki" / "Plugins-Overview.md"
WIKI_BUILDING = REPO_ROOT / "docs" / "wiki" / "Building-and-Upstreaming-Plugins.md"
GUIDE_HTML = REPO_ROOT / "packages" / "wolfeden" / "guide.html"
GLOSSARY_MD = REPO_ROOT / "docs" / "glossary.md"
FAQ_MD = REPO_ROOT / "docs" / "faq.md"
AGENTS_TEMPLATE = REPO_ROOT / "templates" / "antigravity-plugin-AGENTS.md"
CORE_VS_PLUGIN_SKILL = REPO_ROOT / "skills" / "core-vs-plugin" / "SKILL.md"
ASYNC_EXAMPLE_MANIFEST = REPO_ROOT / "plugins" / "examples" / "community.wolfepack.async-jobs" / "plugin.json"

_HARDCODED_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
_UNIX_HOME_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+")
_PRIVATE_NAMES = tuple(
    "".join(chr(c) for c in seq)
    for seq in (
        (116, 111, 114, 105, 110),
        (115, 97, 114, 97),
        (100, 105, 111, 110),
    )
)

MANIFEST_SURFACES = (
    "ui.chat_cards",
    "schedules.declarative",
    "notifier.v1",
    "ui.saved_views",
    "ui.cockpit_widgets",
    "ui.composer_actions",
    "ui.personas",
    "compute.provider",
    "ui.guide_extensions",
    "ui.companion_cards",
    "jobs.async",
)


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location("wp3qi19_sync_skills", REPO_ROOT / "scripts" / "sync-skills.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wp3qi19_sync_skills"] = mod
    spec.loader.exec_module(mod)
    return mod


def _read_clean(path: pathlib.Path) -> tuple[bytes, str]:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} must not start with UTF-8 BOM"
    assert b"\r\n" not in raw, f"{path} must use LF line endings only"
    assert b"\r" not in raw, f"{path} must not contain CR bytes"
    return raw, raw.decode("utf-8")


def _assert_core_topics(label: str, text: str) -> None:
    lower = text.lower()
    for token in (
        "sqlite wal",
        "jobs.db",
        "zero external daemon",
        "zero ops overhead",
        "single-file crash safety",
        "jobs.async",
        "contributes.jobs",
        "community.wolfepack.async-jobs",
        "standby_degraded",
        "gate 1",
        "gate 2",
        "gate 3",
        "graduation_pending",
    ):
        assert token in lower, f"{label} missing required token {token!r}"


def test_async_example_manifest_exists() -> None:
    assert ASYNC_EXAMPLE_MANIFEST.is_file()


def test_docs_and_guide_cover_wal_jobs_and_3gate_model() -> None:
    for path in (WIKI_OVERVIEW, WIKI_BUILDING, GUIDE_HTML, GLOSSARY_MD, FAQ_MD):
        _, text = _read_clean(path)
        _assert_core_topics(path.relative_to(REPO_ROOT).as_posix(), text)

    _, overview = _read_clean(WIKI_OVERVIEW)
    assert "All 19 Registered Contracts" in overview
    assert "recover_crashed_jobs" in overview
    assert "gpu: 1" in overview and "media: 1" in overview

    _, guide = _read_clean(GUIDE_HTML)
    assert "19 Contracts" in guide
    assert "All 19 Registered Contracts" in guide
    assert "jobs.async" in guide
    assert "community.wolfepack.async-jobs" in guide

    _, faq = _read_clean(FAQ_MD)
    assert "Should I build this as a Core change or a WolfeDen Plugin?" in faq
    assert "Why does WolfeDen use SQLite WAL instead of Redis/Postgres for background jobs?" in faq


def test_agents_template_rule_16_size_encoding_and_hygiene() -> None:
    raw, text = _read_clean(AGENTS_TEMPLATE)
    assert len(raw) < 24576, f"AGENTS template is {len(raw)} bytes (must be strictly < 24576)"

    heading = "## 16. Core-vs-Plugin 3-Gate Decision Tree (`core-vs-plugin`)"
    assert heading in text
    assert text.index("## 15.") < text.index(heading) < text.index("## Fast Escalation")

    section = text[text.index(heading) : text.index("## Fast Escalation")]
    for token in (
        "skills/core-vs-plugin/SKILL.md",
        "Gate 1",
        "Gate 2",
        "Gate 3",
        "GRADUATION_PENDING",
        "jobs.async@1.0.0",
        "SQLite WAL",
    ):
        assert token in section, f"Rule #16 missing {token!r}"

    assert _HARDCODED_PATH_RE.search(section) is None, "Rule #16 must not hardcode Windows drive paths"
    assert _UNIX_HOME_RE.search(section) is None, "Rule #16 must not hardcode Unix home paths"
    for name in _PRIVATE_NAMES:
        assert re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE) is None


def test_core_vs_plugin_skill_validates_and_syncs_hermetically() -> None:
    _, text = _read_clean(CORE_VS_PLUGIN_SKILL)
    sync_mod = _load_sync_skills()
    errs = sync_mod.validate_skill_dir(CORE_VS_PLUGIN_SKILL.parent)
    assert errs == [], f"core-vs-plugin skill validation failed: {errs}"

    assert "<wolfepack-path>" in text
    assert _HARDCODED_PATH_RE.search(text) is None, "SKILL.md must not hardcode Windows drive paths"
    assert _UNIX_HOME_RE.search(text) is None, "SKILL.md must not hardcode Unix home paths"
    for name in _PRIVATE_NAMES:
        assert re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE) is None

    for surface in MANIFEST_SURFACES:
        assert surface in text, f"SKILL.md missing surface {surface!r}"
    for token in ("Gate 1", "Gate 2", "Gate 3", "GRADUATION_PENDING", "SQLite WAL", "jobs.db"):
        assert token in text, f"SKILL.md missing {token!r}"

    with tempfile.TemporaryDirectory() as td:
        tmp = pathlib.Path(td)
        claude_home = tmp / "claude"
        gemini_cfg = tmp / "gemini-config"
        codex_home = tmp / "codex"
        codex_home.mkdir()
        rep = sync_mod.sync_skills(
            repo_dir=REPO_ROOT,
            claude_home=claude_home,
            gemini_config=gemini_cfg,
            codex_home=codex_home,
            skill_filter="core-vs-plugin",
        )
        assert rep["ok"], rep
        for dst in (
            claude_home / "skills" / "core-vs-plugin" / "SKILL.md",
            gemini_cfg / "plugins" / "wolfepack" / "skills" / "core-vs-plugin" / "SKILL.md",
            codex_home / "skills" / "core-vs-plugin" / "SKILL.md",
        ):
            assert dst.is_file(), f"missing synced skill at {dst}"
            rendered = dst.read_text(encoding="utf-8")
            assert "<wolfepack-path>" not in rendered
