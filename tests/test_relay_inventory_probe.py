"""Hermetic tests for scripts/relay-inventory-probe.py (wp-1j5.6, spec §7).

Covers: --init skeleton completeness + round-trip, --validate pass on the
committed runpod-rtx5090.yaml artifact, --validate fail-closed on missing
sections / invalid status / observed-without-evidence / injected secrets /
malformed YAML, --summary text + JSON counts, CLI usage errors, and LF/no-BOM
hygiene of the deliverables. Everything writes under tmp_path; the live repo
artifact is only ever read.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "relay-inventory-probe.py"
ARTIFACT = ROOT / "docs" / "specs" / "inventory" / "runpod-rtx5090.yaml"
MEMO = ROOT / "docs" / "specs" / "inventory" / "wp-1j5-6-seam-reconciliation.md"

# Updated 2026-12-29 by the $0 G0-A/B RunPod public docs verification pass (wp-9jw).
# 120 = 52+30+19+10+9 §7.2 records; observed stays strictly 0 until G2 live pod checks.
EXPECTED_TOTAL = 120
EXPECTED_COUNTS = {"documented": 38, "observed": 0, "inferred": 28, "unverified": 54}
EXPECTED_BLOCKERS = 12  # G0-A×5, G0-B×4, G0-C×3 — all pending until live checks run


def run_probe(*args: str) -> subprocess.CompletedProcess:
    """Run the probe CLI as a subprocess (UTF-8 on Windows consoles)."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=ROOT,
    )


def load_probe():
    spec = importlib.util.spec_from_file_location("relay_inventory_probe", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def artifact_text() -> str:
    return ARTIFACT.read_text(encoding="utf-8")


def write_mutated(tmp_path: pathlib.Path, name: str, text: str) -> pathlib.Path:
    out = tmp_path / name
    out.write_text(text, encoding="utf-8", newline="\n")
    return out


# ------------------------------------------------------------------ module API


def test_probe_module_schema():
    mod = load_probe()
    assert mod.REQUIRED_SECTIONS == (
        "control_plane",
        "data_plane",
        "request_path_topology",
        "observability",
        "billing_attribution",
    )
    assert mod.STATUS_ENUM == ("documented", "observed", "inferred", "unverified")
    skeleton = mod.build_skeleton("t", "g")
    assert mod.count_fields(skeleton) == EXPECTED_TOTAL


# ---------------------------------------------------------------------- --init


def test_init_skeleton_complete(tmp_path):
    out = tmp_path / "skeleton.yaml"
    proc = run_probe(
        "--init", "--provider", "testprov", "--gpu", "Test GPU", "--out", str(out)
    )
    assert proc.returncode == 0, proc.stderr
    assert str(EXPECTED_TOTAL) in proc.stdout

    mod = load_probe()
    doc = mod.parse_yaml_subset(out.read_text(encoding="utf-8"))
    assert doc["provider"] == "testprov"
    assert doc["gpu"] == "Test GPU"
    for section in mod.REQUIRED_SECTIONS:
        assert section in doc
    records = dict(mod.iter_field_paths(doc))
    assert len(records) == EXPECTED_TOTAL
    # spot-check the deepest paths across every section
    for path in (
        "control_plane.auth.mechanism",
        "data_plane.engine_schema.fallback_engine_deltas",
        "request_path_topology.gpu.vram_gb",
        "observability.health.probe_latency",
        "billing_attribution.pilot_ledger_mapping.pilot_ledger_row_mapping",
    ):
        rec = records[path]
        assert set(rec) == set(mod.RECORD_KEYS)
        assert rec["status"] == "unverified"
        assert rec["value"] is None
    # generic plan: 3 gates, all items pending
    plan = doc["g0_verification_plan"]
    assert plan["G0-A"] and plan["G0-B"] and plan["G0-C"]
    for gate in ("G0-A", "G0-B", "G0-C"):
        assert all(item["status"] == "pending" for item in plan[gate])


def test_init_roundtrip_validates(tmp_path):
    out = tmp_path / "skeleton.yaml"
    assert run_probe("--init", "--provider", "p", "--gpu", "g", "--out", str(out)).returncode == 0
    proc = run_probe("--validate", str(out))
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout
    assert "0 redaction findings" in proc.stdout


def test_init_refuses_overwrite_unless_force(tmp_path):
    out = tmp_path / "skeleton.yaml"
    args = ["--init", "--provider", "p", "--gpu", "g", "--out", str(out)]
    assert run_probe(*args).returncode == 0
    second = run_probe(*args)
    assert second.returncode == 2
    assert "refusing to overwrite" in second.stderr
    assert run_probe(*args, "--force").returncode == 0


# ------------------------------------------------------------------- --validate


def test_validate_artifact_passes():
    proc = run_probe("--validate", str(ARTIFACT))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("OK:")
    for status, count in EXPECTED_COUNTS.items():
        assert f"{status}={count}" in proc.stdout
    assert f"{EXPECTED_BLOCKERS} G0 blocker(s) pending" in proc.stdout
    assert "0 redaction findings" in proc.stdout


def test_validate_missing_section_fails():
    mod = load_probe()
    raw = artifact_text()
    doc = mod.parse_yaml_subset(raw)
    del doc["observability"]
    errors = mod.validate_document(doc, raw)
    assert any(
        "missing required top-level section 'observability'" in e for e in errors
    ), errors


def test_validate_invalid_status_fails(tmp_path):
    mod = load_probe()
    raw = artifact_text()
    doc = mod.parse_yaml_subset(raw)
    doc["control_plane"]["auth"]["mechanism"]["status"] = "guessed"
    errors = mod.validate_document(doc, raw)
    assert any("invalid status" in e for e in errors), errors

    # CLI-level: flip the first documented status to a bogus one
    mutated = raw.replace("status: 'documented'", "status: 'bogus'", 1)
    assert mutated != raw
    path = write_mutated(tmp_path, "bogus.yaml", mutated)
    proc = run_probe("--validate", str(path))
    assert proc.returncode == 2
    assert "invalid status" in proc.stderr


def test_validate_observed_without_evidence_fails(tmp_path):
    # flip control_plane.image_template.custom_template_build (empty evidence) to
    # 'observed' — honesty rule: observed requires a command + date citation.
    lines = artifact_text().splitlines(keepends=True)
    idx = next(
        i for i, line in enumerate(lines) if line.strip() == "custom_template_build:"
    )
    status_idx = next(
        i
        for i in range(idx + 1, len(lines))
        if lines[i].strip() == "status: 'unverified'"
    )
    assert "evidence: ''" in lines[status_idx + 1]
    lines[status_idx] = lines[status_idx].replace("unverified", "observed")
    path = write_mutated(tmp_path, "observed-no-evidence.yaml", "".join(lines))
    proc = run_probe("--validate", str(path))
    assert proc.returncode == 2
    assert "empty evidence" in proc.stderr
    assert "custom_template_build" in proc.stderr


INJECTED_SECRETS = [
    ("rpa_abc123xyz", "api-key:runpod"),
    ("sk-ant-api03-abcdef123456", "api-key:sk-style"),
    ("ghp_abcdefghijklmnopqrst", "api-key:github"),
    ("xoxb-123456789012-abcdef", "api-key:slack"),
    ("glpat-abcdefghijklmnopqr", "api-key:gitlab"),
    ("AKIAIOSFODNN7EXAMPLE", "api-key:aws"),
    ("Bearer abcdef1234567890abcdef", "bearer-token"),
    ("someone@example.com", "email"),
    ("192.168.1.55", "private-ip"),
    ("pod-7.internal", "private-hostname"),
    ("3561bec9-eb1a-4ea8-9e25-75ae0872f8c8", "uuid"),
]


@pytest.mark.parametrize("payload,rule", INJECTED_SECRETS)
def test_validate_injected_secret_fails(tmp_path, payload, rule):
    # Inject as a trailing comment: the file still parses, and the fail-closed
    # redaction scan must reject the raw text before anything is accepted.
    mutated = artifact_text() + f"# injected probe: {payload}\n"
    path = write_mutated(tmp_path, "injected.yaml", mutated)
    proc = run_probe("--validate", str(path))
    assert proc.returncode == 2
    assert "FAIL" in proc.stderr
    assert rule in proc.stderr
    # masked findings only — the full payload must never be echoed
    assert payload not in proc.stdout
    assert payload not in proc.stderr


SAFE_PROSE_COMMENT = (
    "# safe prose: bearer API key per project scope; $RUNPOD_API_KEY; "
    "Bearer $RUNPOD_API_KEY; 10.7 GiB; :8085; @vesper; qwen4-35b-a3b; "
    "brg_cc9ad2298e; https://www.runpod.io/pricing; ccr_manager.py:194"
)


def test_validate_safe_prose_passes(tmp_path):
    # false-positive guard: env-var placeholders, ports, versions, handles and
    # public URLs are not secrets and must not trip the scanner.
    path = write_mutated(tmp_path, "safe.yaml", artifact_text() + SAFE_PROSE_COMMENT + "\n")
    proc = run_probe("--validate", str(path))
    assert proc.returncode == 0, proc.stderr


def test_validate_bad_yaml_fails(tmp_path):
    cases = [
        ("provider: runpod\ngpu: x\nbad: [1, 2]\n", "flow collections"),
        ("provider: runpod\ngpu: x\nchild:\n\tleaf: 1\n", "tab"),
    ]
    for i, (text, expected) in enumerate(cases):
        path = write_mutated(tmp_path, f"bad{i}.yaml", text)
        proc = run_probe("--validate", str(path))
        assert proc.returncode == 2
        assert "parse error" in proc.stderr
        assert expected.lower() in proc.stderr.lower()


# -------------------------------------------------------------------- --summary


def test_summary_json_counts():
    proc = run_probe("--summary", str(ARTIFACT), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["total_fields"] == EXPECTED_TOTAL
    assert data["counts"] == EXPECTED_COUNTS
    assert data["counts"]["observed"] == 0  # honesty invariant: never fabricate
    assert data["blocker_count"] == EXPECTED_BLOCKERS
    assert data["has_plan"] is True
    assert {b["gate"] for b in data["blockers"]} == {"G0-A", "G0-B", "G0-C"}
    assert all(b["status"] == "pending" for b in data["blockers"])
    assert len(data["blockers"]) == EXPECTED_BLOCKERS
    assert "relay-inventory-probe" in data["generated_by"]


def test_summary_text_blockers():
    proc = run_probe("--summary", str(ARTIFACT))
    assert proc.returncode == 0, proc.stderr
    assert f"G0 verification blockers: {EXPECTED_BLOCKERS}" in proc.stdout
    for block in ("[G0-A] G0-A-1", "[G0-A] G0-A-5", "[G0-B] G0-B-4", "[G0-C] G0-C-3"):
        assert block in proc.stdout


# ----------------------------------------------------------------- CLI + hygiene


def test_cli_usage_errors(tmp_path):
    none = run_probe()
    assert none.returncode == 2
    assert "exactly one" in none.stderr

    both = run_probe("--summary", str(ARTIFACT), "--validate", str(ARTIFACT))
    assert both.returncode == 2

    missing_file = run_probe("--validate", str(tmp_path / "nope.yaml"))
    assert missing_file.returncode == 2
    assert "no such file" in missing_file.stderr

    init_incomplete = run_probe("--init", "--provider", "p")
    assert init_incomplete.returncode == 2
    assert "--init requires" in init_incomplete.stderr


def test_deliverables_lf_no_bom():
    for path in (SCRIPT, ARTIFACT, MEMO):
        data = path.read_bytes()
        assert not data.startswith(b"\xef\xbb\xbf"), f"BOM in {path}"
        assert b"\r\n" not in data, f"CRLF in {path}"