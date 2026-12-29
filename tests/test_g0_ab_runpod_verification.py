"""Hermetic verification tests for the $0 G0-A/B RunPod verification pass & wp-9jw matrix."""

from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROBE = ROOT / "scripts" / "relay-inventory-probe.py"
INVENTORY = ROOT / "docs" / "specs" / "inventory" / "runpod-rtx5090.yaml"
REPORT = ROOT / "docs" / "specs" / "inventory" / "g0-ab-runpod-verification.md"


def load_probe():
    spec = importlib.util.spec_from_file_location("relay_inventory_probe", PROBE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_inventory_passes_validate_with_zero_observed_and_zero_redactions():
    mod = load_probe()
    raw = INVENTORY.read_text(encoding="utf-8")
    doc = mod.parse_yaml_subset(raw)
    errors = mod.validate_document(doc, raw)
    assert errors == [], errors
    assert mod.redaction_scan(raw) == []

    summary = mod.summarize(doc)
    assert summary["total_fields"] == 120
    # Honesty invariant: zero live pod fields fabricated as observed in a $0 pass.
    assert summary["counts"]["observed"] == 0
    assert summary["counts"]["documented"] >= 30


def test_inventory_contains_verified_g0_ab_and_wp9jw_entries():
    raw = INVENTORY.read_text(encoding="utf-8")
    for token in (
        "2026-12-29",
        "$0.69/GPU-hr",
        "$1.39/GPU-hr",
        "$0.07-$0.09/GB-month",
        "$0.10/GB-month",
        "$0.20/GB-month",
        "$0.00/GB",
        "jesdga95/basalt",
        "R580+",
        "CUDA 13",
        "vLLM Linux",
        "SGLang Linux",
        "wp-9jw",
        "Two-Key Human-Held Split",
        "Read Only",
        "Restricted",
        "wp-1j5.9",
    ):
        assert token in raw, f"missing {token!r} in runpod-rtx5090.yaml"


def test_report_covers_g0_ab_wp9jw_ceo_gates_and_zero_secrets():
    mod = load_probe()
    raw = REPORT.read_text(encoding="utf-8")
    assert mod.redaction_scan(raw) == []

    for token in (
        "G0-A",
        "G0-B",
        "wp-9jw",
        "$0.69/GPU-hr",
        "$1.39/GPU-hr",
        "$0.07–$0.09/GB-month",
        "$0.10/GB-month",
        "$0.20/GB-month",
        "$0.00/GB",
        "~26.0",
        "~12.9",
        "jesdga95/basalt",
        "vLLM Linux",
        "SGLang Linux",
        "Two-Key Human-Held Split",
        "G0-C",
        "G0-D",
        "wp-1j5.9",
        "observed = 0",
    ):
        assert token in raw, f"missing {token!r} in g0-ab-runpod-verification.md"


def test_g0_ab_artifacts_lf_no_bom():
    for path in (INVENTORY, REPORT, pathlib.Path(__file__)):
        data = path.read_bytes()
        assert not data.startswith(b"\xef\xbb\xbf"), f"BOM in {path}"
        assert b"\r\n" not in data, f"CRLF in {path}"
