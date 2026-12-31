"""Hermetic tests for Gap 3 OSS ADLC GitHub rails (wp-4y0.74)."""
from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - stdlib fallback for minimal runners
    yaml = None

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

RAIL_FILES: tuple[str, ...] = (
    "docs/adlc-git-workflow.md",
    ".github/workflows/ci.yml",
    ".github/workflows/agent-claim.yml",
    ".github/workflows/lease-reaper.yml",
    ".github/ISSUE_TEMPLATE/agent-task.yml",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".wolfepack/coop.yaml",
)

YAML_FILES: tuple[str, ...] = (
    ".github/workflows/ci.yml",
    ".github/workflows/agent-claim.yml",
    ".github/workflows/lease-reaper.yml",
    ".github/ISSUE_TEMPLATE/agent-task.yml",
    ".wolfepack/coop.yaml",
)

REQUIRED_BANNED_PATHS: frozenset[str] = frozenset(
    {
        "hooks/**",
        "packages/wolfeden/permissions.py",
        "packages/wolfeden/pulse.py",
        "packages/wolfeden/update_tx.py",
        "scripts/update.py",
        ".github/workflows/**",
        ".wolfepack/coop.yaml",
        ".beads/**",
    }
)

REQUIRED_EXCLUDED_LABELS: frozenset[str] = frozenset(
    {
        "needs-human-decision",
        "security",
        "auth",
        "billing",
        "p0",
    }
)

# Built from fragments so this test file itself never trips secret/path scanners.
FORBIDDEN_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"C:[\\/]+Users", re.IGNORECASE),
    re.compile(r"file:" + r"///", re.IGNORECASE),
    re.compile(r"[A-Z]:[\\/]+Basalt[\\/]", re.IGNORECASE),
    re.compile(r"c:[\\/]+code[\\/]+wolfepack", re.IGNORECASE),
)

FORBIDDEN_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b" + "sk-" + r"(?:ant|proj)-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b" + "ghp_" + r"[A-Za-z0-9]{16,}"),
    re.compile(r"\b" + "github_" + r"pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"\b" + "AKIA" + r"[0-9A-Z]{16}\b"),
)


def _read_text(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _load_yaml(rel: str) -> dict:
    text = _read_text(rel)
    if yaml is not None:
        data = yaml.safe_load(text)
        assert isinstance(data, dict), f"{rel} must parse to a YAML mapping"
        return data
    # Minimal stdlib structural check when PyYAML is unavailable.
    assert not any("\t" in line for line in text.splitlines()), f"{rel} contains tab indentation"
    top_keys = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" ") and ":" in line:
            k, v = line.split(":", 1)
            top_keys[k.strip()] = v.strip()
    assert top_keys, f"{rel} has no top-level YAML keys"
    return top_keys


def _workflow_on(doc: dict) -> dict:
    # YAML 1.1 parses unquoted `on:` as boolean True.
    return doc.get("on") if "on" in doc else doc.get(True, {})


@pytest.mark.parametrize("rel", RAIL_FILES)
def test_rail_files_exist_utf8_lf_no_bom(rel: str) -> None:
    path = REPO_ROOT / rel
    assert path.is_file(), f"missing required file: {rel}"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} must not contain a UTF-8 BOM"
    assert b"\r" not in raw, f"{rel} must use LF line endings only"
    raw.decode("utf-8")


@pytest.mark.parametrize("rel", YAML_FILES)
def test_yaml_files_parse_cleanly(rel: str) -> None:
    doc = _load_yaml(rel)
    assert isinstance(doc, dict) and doc


@pytest.mark.parametrize("rel", RAIL_FILES)
def test_no_personal_paths_or_secrets(rel: str) -> None:
    text = _read_text(rel)
    for pat in FORBIDDEN_PATH_PATTERNS:
        m = pat.search(text)
        assert m is None, f"{rel} contains forbidden personal/local path: {m.group(0)!r}"
    for pat in FORBIDDEN_SECRET_PATTERNS:
        m = pat.search(text)
        assert m is None, f"{rel} contains forbidden secret-like token: {m.group(0)!r}"


def test_ci_workflow_fork_safety_and_jobs() -> None:
    text = _read_text(".github/workflows/ci.yml")
    assert "pull_request_target" not in text
    assert "check-generic-copy.py --strict" in text
    assert "check-monolith-freeze.py --strict" in text
    assert "allow-beads-edit" in text
    assert "wolfepack.config.yaml" in text
    assert ".beads/" in text
    assert "BASE_REF" in text
    assert "PR_LABELS_JSON" in text
    assert (
        'for f in packages/wolfeden/js/plugin-slots.js packages/wolfeden/js/themes.js packages/wolfeden/js/guide-app.js; do node --check "$f"; done'
        in text
    )
    assert "node --check packages/wolfeden/js/plugin-slots.js packages/wolfeden/js/themes.js" not in text
    assert "plugin_export.py" in text
    assert "tests/test_plugin_examples.py" in text

    # Coop manifest must be read from trusted origin base ref, never PR working tree.
    assert '["git", "show", f"origin/{base_ref}:.wolfepack/coop.yaml"]' in text
    assert 'Path(".wolfepack/coop.yaml")' not in text
    assert "banned_paths = parsed" not in text
    assert "if pat not in banned_paths:" in text
    assert "banned_paths.append(pat)" in text
    assert '"core.quotepath=false"' in text
    assert '"--no-renames"' in text
    assert '".wolfepack/coop.yaml"' in text
    assert '"scripts/update.py"' in text
    assert "strip_yaml_comment" in text

    # Every unconditionally listed test file in ci.yml must exist.
    unconditional_tests = [
        "tests/test_plugin_contracts.py",
        "tests/test_plugin_zone_fence_and_export.py",
        "tests/test_plugin_themes.py",
        "tests/test_plugin_wave1_contracts.py",
        "tests/test_plugin_wave2_contracts.py",
        "tests/test_plugin_wave3_contracts.py",
        "tests/test_plugin_wave1_routes.py",
        "tests/test_plugin_wave2_routes.py",
        "tests/test_plugin_wave3_routes.py",
        "tests/test_oss_adlc_rails.py",
    ]
    for rel in unconditional_tests:
        assert rel in text, f"ci.yml missing expected test file {rel}"
        assert (REPO_ROOT / rel).is_file(), f"ci.yml references missing file {rel}"

    for js_rel in (
        "packages/wolfeden/js/plugin-slots.js",
        "packages/wolfeden/js/themes.js",
        "packages/wolfeden/js/guide-app.js",
    ):
        assert (REPO_ROOT / js_rel).is_file(), f"ci.yml references missing JS file {js_rel}"

    if yaml is not None:
        doc = _load_yaml(".github/workflows/ci.yml")
        on_cfg = _workflow_on(doc)
        assert "pull_request" in on_cfg
        assert "push" in on_cfg
        assert "main" in on_cfg["push"]["branches"]
        assert "workflow_dispatch" in on_cfg
        assert doc["permissions"] == {"contents": "read"}
        assert set(doc["jobs"].keys()) == {"core-tests", "plugin-contracts", "external-hygiene"}


def test_agent_claim_workflow_safety_and_guards() -> None:
    text = _read_text(".github/workflows/agent-claim.yml")
    assert "actions/checkout" not in text
    assert "actions/github-script@v7" in text
    assert "pull_request_target" not in text
    assert "issue.pull_request" in text
    assert "if (!c.user || c.user.login !== 'github-actions[bot]') continue;" in text
    assert "comment?.user?.login" in text
    assert ".replace(/`/g, '')" in text
    assert "/claim-agent" in text
    assert "/release-claim" in text
    assert "agent-ready" in text
    assert "claimed:agent" in text
    assert "wolfepack-lease/v1" in text
    assert "toISOString()" in text
    assert "MAX_OPEN_PRS = 2" in text
    for label in REQUIRED_EXCLUDED_LABELS:
        assert f"'{label}'" in text, f"agent-claim.yml must exclude label {label!r}"

    if yaml is not None:
        doc = _load_yaml(".github/workflows/agent-claim.yml")
        on_cfg = _workflow_on(doc)
        assert list(on_cfg.keys()) == ["issue_comment"]
        assert on_cfg["issue_comment"]["types"] == ["created"]
        assert doc["permissions"] == {"issues": "write", "pull-requests": "read"}
        assert doc["concurrency"] == {
            "group": "agent-claim-${{ github.event.issue.number }}",
            "cancel-in-progress": False,
        }


def test_lease_reaper_workflow_safety_and_schedule() -> None:
    text = _read_text(".github/workflows/lease-reaper.yml")
    assert "actions/checkout" not in text
    assert "actions/github-script@v7" in text
    assert "if (!c.user || c.user.login !== 'github-actions[bot]') continue;" in text
    assert "claimed:agent" in text
    assert "wolfepack-lease/v1" in text
    assert "removeLabel" in text
    assert "linkedIssues" in text

    if yaml is not None:
        doc = _load_yaml(".github/workflows/lease-reaper.yml")
        on_cfg = _workflow_on(doc)
        assert "schedule" in on_cfg
        assert "workflow_dispatch" in on_cfg
        assert on_cfg["schedule"][0]["cron"] == "17 * * * *"
        assert doc["permissions"] == {"issues": "write", "pull-requests": "read"}


def test_coop_manifest_contract() -> None:
    if yaml is not None:
        doc = _load_yaml(".wolfepack/coop.yaml")
        assert doc["schema"] == "wolfepack-coop.v1"
        assert doc["repo"] == "dion-hagan/wolfepack"
        assert doc["default_branch"] == "main"
        assert doc["accept_external_agents"] is True

        intake = doc["intake"]
        assert "agent-ready" in intake["required_labels"]
        assert REQUIRED_EXCLUDED_LABELS.issubset(set(intake["excluded_labels"]))
        assert "claimed:agent" in intake["excluded_labels"]
        assert intake["max_open_prs_per_contributor"] == 2
        assert intake["lease_ttl_hours"] == 12

        fences = doc["fences"]
        assert REQUIRED_BANNED_PATHS.issubset(set(fences["banned_paths"]))
        assert fences["plugin_contrib_root"] == "plugins/"

        verification = doc["verification"]
        assert verification["require_local_reviewer_pup"] is True
        assert verification["require_plugin_export_scrubber"] is True
        assert isinstance(verification["required_local_checks"], list) and verification["required_local_checks"]
    else:
        text = _read_text(".wolfepack/coop.yaml")
        assert "schema: wolfepack-coop.v1" in text
        assert "max_open_prs_per_contributor: 2" in text
        assert "lease_ttl_hours: 12" in text
        assert "require_local_reviewer_pup: true" in text
        assert "require_plugin_export_scrubber: true" in text
        for p in REQUIRED_BANNED_PATHS:
            assert p in text


def test_issue_and_pr_templates() -> None:
    if yaml is not None:
        issue_form = _load_yaml(".github/ISSUE_TEMPLATE/agent-task.yml")
        assert "agent-ready" not in issue_form.get("labels", [])
        assert issue_form["labels"] == ["triage:agent-task"]
        field_ids = {item.get("id") for item in issue_form["body"] if isinstance(item, dict) and item.get("id")}
        assert {"summary", "layer", "allowed_paths", "done_when", "verification", "risk_tier"}.issubset(field_ids)
        risk_field = next(item for item in issue_form["body"] if item.get("id") == "risk_tier")
        options = risk_field["attributes"]["options"]
        assert any("high" in opt and "human-gated" in opt for opt in options)
    else:
        issue_text = _read_text(".github/ISSUE_TEMPLATE/agent-task.yml")
        assert "- agent-ready" not in issue_text
        assert "- triage:agent-task" in issue_text
        for key in ("id: summary", "id: layer", "id: allowed_paths", "id: done_when", "id: verification", "id: risk_tier"):
            assert key in issue_text

    pr_tpl = _read_text(".github/PULL_REQUEST_TEMPLATE.md")
    for heading in (
        "## The problem, in plain words",
        "## The change, in plain words",
        "Fixes #",
        "## Verification Commands & Counts",
        "## Local Reviewer Pup Verdict",
        "## Export Scrubber Report",
        "## Visual Proof",
        "## Fork Hygiene Checklist",
    ):
        assert heading in pr_tpl, f"PULL_REQUEST_TEMPLATE.md missing section {heading!r}"


def test_adlc_workflow_doc_links_and_status() -> None:
    doc = _read_text("docs/adlc-git-workflow.md")
    assert "LANDING_MODE: pr" in doc
    assert "CI_MODE: github" in doc
    assert "LANDING_MODE: direct" in doc
    assert "CI_MODE: manual" in doc

    doc_dir = REPO_ROOT / "docs"
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    checked = 0
    for match in link_re.finditer(doc):
        target = match.group(1).strip()
        if target.startswith(("http://", "https://", "#")):
            continue
        rel = target.split("#", 1)[0]
        resolved = (doc_dir / rel).resolve()
        assert resolved.exists(), f"docs/adlc-git-workflow.md broken link: {target!r} -> {resolved}"
        checked += 1
    assert checked >= 10, f"expected repo-relative links in docs/adlc-git-workflow.md, found {checked}"


def test_bundled_plugins_pass_contract_validation_and_preflight() -> None:
    wolfeden_dir = str(REPO_ROOT / "packages" / "wolfeden")
    if wolfeden_dir not in sys.path:
        sys.path.insert(0, wolfeden_dir)
    import plugin_contracts

    plugins_dir = REPO_ROOT / "plugins"
    manifests = sorted(plugins_dir.glob("*/plugin.json"))
    assert manifests, "expected at least one bundled plugin manifest in plugins/"
    for manifest_path in manifests:
        res = plugin_contracts.validate_manifest_file(manifest_path)
        assert res.get("ok"), f"{manifest_path} failed validation: {res.get('errors')}"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        pre = plugin_contracts.preflight_plugin(manifest)
        assert pre.get("verdict") != "BLOCKED", f"{manifest_path} preflight BLOCKED: {pre}"
