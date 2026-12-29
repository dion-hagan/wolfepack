"""Hermetic tests for wp-pi2.4: Bring Your Own Compute guide copy hygiene.

Verifies (docs/copy only — no server, no subprocesses):
  * packages/wolfeden/guide.html is hardware-neutral outside the approved
    ``<!-- copy-hygiene:allow-start -->`` / ``<!-- copy-hygiene:allow-end -->``
    Reference Hardware Examples block, keeps every ``howl node`` command the
    wp-1j5.14 guide test requires, and documents the unified Local + LAN pool.
  * docs/specs/compute-nodes-setup.md is the canonical hardware-neutral guide
    (engines, zero-flag workflow, routing, sizing, security invariants).
  * docs/specs/m4-macbook-lan-compute-setup.md carries the reference-hardware
    banner linking to the canonical guide while preserving its history.
"""

from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
GUIDE_PATH = REPO_ROOT / "packages" / "wolfeden" / "guide.html"
COMPUTE_DOC_PATH = REPO_ROOT / "docs" / "specs" / "compute-nodes-setup.md"
M4_DOC_PATH = REPO_ROOT / "docs" / "specs" / "m4-macbook-lan-compute-setup.md"

ALLOW_START = "<!-- copy-hygiene:allow-start -->"
ALLOW_END = "<!-- copy-hygiene:allow-end -->"

# Hardware-specific strings that may ONLY appear inside an allow block in
# guide.html (checked case-insensitively; the WOLFEPACK_LAN_M4_TOKEN env var
# name never matches any of these).
BANNED_OUTSIDE = ("RTX 5090", "M4 Pro", "Apple M4", "48 GB")

HOWL_NODE_COMMANDS = (
    "howl node init",
    "howl node serve",
    "howl node probe",
    "howl node bench",
    "howl node status",
)


def _split_by_allow_markers(text: str) -> tuple[str, str]:
    """Split *text* into (outside, inside) regions around copy-hygiene markers.

    Markers must strictly alternate (start, end, start, end, ...) with no
    nesting and no stray end. Fails the calling test loudly otherwise.
    """
    events = [(m.start(), True) for m in re.finditer(re.escape(ALLOW_START), text)]
    events += [(m.start(), False) for m in re.finditer(re.escape(ALLOW_END), text)]
    events.sort()
    outside: list[str] = []
    inside: list[str] = []
    cursor = 0
    depth = 0
    for pos, is_start in events:
        segment = text[cursor:pos]
        (inside if depth == 1 else outside).append(segment)
        if is_start:
            assert depth == 0, "nested copy-hygiene:allow-start markers"
            depth = 1
            cursor = pos + len(ALLOW_START)
        else:
            assert depth == 1, "copy-hygiene:allow-end without matching allow-start"
            depth = 0
            cursor = pos + len(ALLOW_END)
    assert depth == 0, "unbalanced copy-hygiene markers: allow-start never closed"
    outside.append(text[cursor:])
    return "\n".join(outside), "\n".join(inside)


class TestGuideCopyHygiene(unittest.TestCase):
    def setUp(self) -> None:
        self.text = GUIDE_PATH.read_text(encoding="utf-8")

    def test_byoc_callout_and_reference_examples_present(self):
        self.assertIn("Bring Your Own Compute", self.text)
        self.assertIn("Reference Hardware Examples", self.text)

    def test_howl_node_commands_all_present(self):
        # Mirrors tests/test_wp_1j5_14_lan_node_cli.py::test_guide_html_mentions_howl_node_commands
        for cmd in HOWL_NODE_COMMANDS:
            with self.subTest(cmd=cmd):
                self.assertIn(cmd, self.text)
        self.assertIn("howl node token", self.text)

    def test_node_agnostic_routing_selectors_documented(self):
        # HTML-escaped angle brackets render as node:<id> / node:<id>/<model>.
        self.assertTrue(
            "node:&lt;id&gt;" in self.text or "node:<id>" in self.text,
            "guide must document the node:<id> pin selector",
        )
        for selector in ("--model local", "--model lan", "--model lan-m4"):
            with self.subTest(selector=selector):
                self.assertIn(selector, self.text)
        self.assertIn("Ollama", self.text)
        self.assertIn("LM Studio", self.text)

    def test_byoc_copy_covers_pool_engines_and_safety(self):
        for needle in (
            "$0 PRIMARY LOCAL COMPUTE",  # hardware-neutral SVG label
            "scripts/compute-server.py",
            "docs/specs/compute-nodes-setup.md",
            "llama.cpp",
            "mlx-lm",
            "Cloud/Subscription Mode",
            "Zero-GPU",
            "RENTED_GPU_SPEND_LOCKED",
            "location=local",
            "location=lan",
            "1..16",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)

    def test_allow_markers_balanced(self):
        starts = self.text.count(ALLOW_START)
        ends = self.text.count(ALLOW_END)
        self.assertGreaterEqual(starts, 1, "Reference Hardware Examples block must be marker-delimited")
        self.assertEqual(starts, ends, "copy-hygiene allow markers must be balanced")
        _outside, inside = _split_by_allow_markers(self.text)  # asserts alternation
        self.assertIn("Reference Hardware Examples", inside)

    def test_no_banned_hardware_strings_outside_allow_markers(self):
        outside, inside = _split_by_allow_markers(self.text)
        outside_lower = outside.lower()
        for banned in BANNED_OUTSIDE:
            with self.subTest(banned=banned):
                self.assertNotIn(banned.lower(), outside_lower)
        # The approved block is what keeps the examples legal — prove they live there.
        self.assertIn("RTX 5090", inside)
        self.assertIn("Apple M4", inside)

    def test_old_hardware_specific_copy_removed(self):
        for stale in (
            "$0 LOCAL BASALT (RTX 5090)",
            "M4 MacBook Pro (48 GB) LAN Compute Spillover",
            "the whole 32 GB card",
            "protecting 32 GB GPU VRAM",
        ):
            with self.subTest(stale=stale):
                self.assertNotIn(stale, self.text)


class TestComputeNodesSetupDoc(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(COMPUTE_DOC_PATH.exists(), "docs/specs/compute-nodes-setup.md must exist")
        self.text = COMPUTE_DOC_PATH.read_text(encoding="utf-8")

    def test_covers_all_seven_engines(self):
        for engine in ("llama-cpp", "mlx-lm", "basalt", "vllm", "ollama", "lmstudio", "openai-compat"):
            with self.subTest(engine=engine):
                self.assertIn(engine, self.text)

    def test_covers_zero_flag_howl_node_workflow(self):
        for cmd in HOWL_NODE_COMMANDS:
            with self.subTest(cmd=cmd):
                self.assertIn(cmd, self.text)
        for sub in ("token generate", "token send", "token import", "token status"):
            with self.subTest(sub=sub):
                self.assertIn(sub, self.text)
        self.assertIn("compute-server.py", self.text)
        self.assertIn("m4-lan-server.py", self.text)

    def test_covers_hardware_autodetect(self):
        for probe in ("sysctl", "nvidia-smi", "rocm-smi", "vulkaninfo"):
            with self.subTest(probe=probe):
                self.assertIn(probe, self.text)

    def test_covers_node_agnostic_routing(self):
        for needle in ("node:<node_id>", "node:<node_id>/<model>", "lan-m4", "lan_compute", "rented_gpu"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)
        self.assertIn("node:studio-128g", self.text)  # concrete example launch

    def test_covers_slot_sizing_and_memory_advisories(self):
        lowered = self.text.lower()
        self.assertIn("1..16", self.text)
        for needle in ("slot-splitting", "paged-kv", "swap", "memory advisory"):
            with self.subTest(needle=needle):
                self.assertIn(needle, lowered)

    def test_covers_security_invariants(self):
        for needle in (
            "RENTED_GPU_SPEND_LOCKED",
            "SSRF",
            "169.254",
            "100.64.0.0/10",
            "RFC1918",
            "loopback",
            "Keychain",
            "WOLFEPACK_LAN_M4_TOKEN",
            "tier-3",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)
        self.assertIn("P0", self.text)
        self.assertIn("billing", self.text)

    def test_reference_hardware_examples_section_links_m4_doc(self):
        self.assertIn("Reference Hardware Examples", self.text)
        self.assertIn("m4-macbook-lan-compute-setup.md", self.text)
        self.assertIn("](m4-macbook-lan-compute-setup.md)", self.text)

    def test_zero_gpu_cloud_only_mode_documented(self):
        self.assertIn("Cloud/Subscription Mode", self.text)
        self.assertIn("Zero-GPU", self.text)


class TestM4DocBanner(unittest.TestCase):
    def setUp(self) -> None:
        self.text = M4_DOC_PATH.read_text(encoding="utf-8")

    def test_banner_links_canonical_guide(self):
        self.assertIn("compute-nodes-setup.md", self.text)
        self.assertIn("](compute-nodes-setup.md)", self.text)
        self.assertIn("Reference Hardware Example", self.text)

    def test_banner_notes_compute_server_replaces_m4_wrapper(self):
        self.assertIn("scripts/compute-server.py", self.text)
        self.assertIn("thin backward-compatible wrapper", self.text)

    def test_historical_content_preserved(self):
        for preserved in (
            "wp-1j5.11",
            "Unified Memory Sizing Table",
            "Apple M4 Pro · 48 GB unified memory",
            "howl node init",
        ):
            with self.subTest(preserved=preserved):
                self.assertIn(preserved, self.text)


if __name__ == "__main__":
    unittest.main()