"""Hermetic tests for wp-36c.11: role-specific Codex developer contract.

Covers:
1. Reuse of canonical ``bootstrap_contract`` (version, header, durable
   manifest, deterministic SHA-256 digest, critical checklists, reminder).
2. Role-specific coverage for ``alpha``, ``den_lead``, ``beta``, ``pup``,
   ``reviewer``, plus alias normalization and unknown-role fallback.
3. Persona continuity framing (voice/handle/pronouns/traits/persona_prompt)
   without leaking any ``@`` characters that could trigger mention routing.
4. Zero duplicated checklist lines between ``bootstrap_contract`` and
   ``codex_bootstrap`` (exact and normalized bullet uniqueness).
5. Idempotence of ``embed_codex_developer_contract`` on clean prompts,
   prompts carrying a leading canonical ``[Session Bootstrap]`` block, and
   prompts already carrying the session-init reminder.
6. Purity (stdlib + ``bootstrap_contract`` only; no I/O, network, or home
   state reads) and strict Monolith Freeze compliance.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import bootstrap_contract as bc  # noqa: E402
import codex_bootstrap as cb  # noqa: E402

PROJECT = "proj_codex_test"
BEAD_IDS = ("wp-36c.11", "wp-4y0.48")
CMT_ID = "cmt_0123456789ab"


def _decision_record():
    return {
        "commitment_id": CMT_ID,
        "card_key": "ceo:codex-parity",
        "title": "SENTINEL-TITLE",
        "urgency": "normal",
        "project_id": PROJECT,
        "scope": "routine",
        "deadline": "2026-12-30",
        "reply_route": "den",
        "roles": ["alpha", "den_lead"],
    }


def _bullet_lines(text: str) -> list[str]:
    return [
        line.strip()[2:].strip()
        for line in text.splitlines()
        if line.startswith("  - ")
    ]


class TestCodexBootstrapContract(unittest.TestCase):
    def test_reuses_bootstrap_contract_manifest_and_digest(self):
        kwargs = {
            "role": "alpha",
            "project_id": PROJECT,
            "bead_ids": BEAD_IDS,
            "commitment_ids": (CMT_ID,),
            "decision_records": (_decision_record(),),
            "inbox_count": 2,
        }
        base = bc.build_bootstrap_payload(**kwargs)
        contract = cb.build_codex_developer_contract(**kwargs)

        self.assertEqual(contract["contract_version"], bc.BOOTSTRAP_CONTRACT_VERSION)
        self.assertEqual(contract["digest"], base["manifest"]["digest"])
        self.assertEqual(contract["manifest"], base["manifest"])
        self.assertEqual(contract["critical_checklist"], base["critical_checklist"])
        self.assertTrue(contract["text"].startswith(base["text"]))
        self.assertIn(base["manifest"]["digest"], contract["text"])
        self.assertNotIn("SENTINEL-TITLE", contract["text"])

    def test_digest_deterministic_across_input_order(self):
        first = cb.build_codex_developer_contract(
            role="alpha",
            project_id=PROJECT,
            bead_ids=("wp-4y0.48", "wp-36c.11"),
            commitment_ids=(CMT_ID,),
            inbox_count=1,
        )
        second = cb.build_codex_developer_contract(
            role="alpha",
            project_id=PROJECT,
            bead_ids=("wp-36c.11", "wp-4y0.48"),
            commitment_ids=(CMT_ID,),
            inbox_count=1,
        )
        self.assertEqual(first["digest"], second["digest"])
        self.assertEqual(first["text"], second["text"])

    def test_alpha_and_den_lead_guidance(self):
        for role in ("alpha", "den_lead"):
            contract = cb.build_codex_developer_contract(
                role=role,
                project_id=PROJECT,
                bead_ids=BEAD_IDS,
            )
            text = contract["text"]
            self.assertIn("var(--...)", text, role)
            self.assertIn("HTML report cards", text, role)
            self.assertIn("action-card", text, role)
            self.assertIn("decision-card", text, role)
            self.assertIn("dispatch-card", text, role)
            self.assertIn("Cite Bead IDs inline", text, role)
            self.assertIn("bead-cards", text, role)
            self.assertIn("Source-index first", text, role)
            self.assertIn("run_in_background", text, role)
            if role == "alpha":
                self.assertIn("Delegate domain work", text)
            else:
                self.assertIn("route repo-scoped implementation", text)

    def test_beta_guidance(self):
        contract = cb.build_codex_developer_contract(
            role="beta",
            project_id=PROJECT,
            bead_ids=BEAD_IDS,
        )
        text = contract["text"]
        self.assertIn("Manage team Beads", text)
        self.assertIn("staff Pups within fleet limits", text)
        self.assertIn("Source-index first", text)
        self.assertIn("HTML report cards", text)
        self.assertIn("not required for Beta turns", text)
        self.assertNotIn("action-card", text)

    def test_pup_guidance(self):
        contract = cb.build_codex_developer_contract(
            role="pup",
            project_id=PROJECT,
            bead_ids=("wp-36c.11",),
        )
        text = contract["text"]
        self.assertIn("Build only the assigned Bead in your own worktree", text)
        self.assertIn("Source-index first", text)
        self.assertIn("STATUS: BLOCKED", text)
        self.assertIn("git commit", text)
        self.assertIn("mutate Beads (bd)", text)
        self.assertNotIn("action-card", text)

    def test_reviewer_guidance(self):
        contract = cb.build_codex_developer_contract(
            role="reviewer",
            project_id=PROJECT,
            bead_ids=("wp-36c.11",),
        )
        text = contract["text"]
        self.assertIn("Review read-only", text)
        self.assertIn("report findings only", text)
        self.assertIn("apply no patches", text)
        self.assertNotIn("action-card", text)

    def test_aliases_and_unknown_role_fallback(self):
        wolfe = cb.build_codex_developer_contract(role="Wolfe", project_id=PROJECT)
        self.assertEqual(wolfe["role"], "alpha")
        self.assertIn("action-card", wolfe["text"])

        den = cb.build_codex_developer_contract(role="Den-Lead", project_id=PROJECT)
        self.assertEqual(den["role"], "den_lead")
        self.assertIn("Den coordination", den["text"])

        unknown = cb.build_codex_developer_contract(role="mystery_seat", project_id=PROJECT)
        self.assertEqual(unknown["role"], "mystery_seat")
        self.assertIn("Stay inside the assigned scope", unknown["text"])
        self.assertIn("Codex hygiene", unknown["text"])

    def test_persona_continuity_and_no_at_sign(self):
        persona = {
            "name": "Torin",
            "handle": "@torin",
            "gender": "he/him",
            "traits": ["crisp", "pragmatic"],
            "voice": "calm and direct",
            "persona_prompt": "Lead sharply @team.",
        }
        contract = cb.build_codex_developer_contract(
            role="alpha",
            project_id=PROJECT,
            alpha_persona=persona,
        )
        text = contract["text"]
        self.assertIn("Persona continuity: Torin", text)
        self.assertIn("handle: torin", text)
        self.assertIn("pronouns: he/him", text)
        self.assertIn("traits: crisp, pragmatic", text)
        self.assertIn("voice: calm and direct", text)
        self.assertIn("Lead sharply team.", text)
        self.assertNotIn("@", text)

        pup = cb.build_codex_developer_contract(
            role="pup",
            project_id=PROJECT,
            alpha_persona=persona,
        )
        self.assertIsNone(pup["persona"])
        self.assertNotIn("Persona continuity", pup["text"])

    def test_zero_duplicate_checklist_lines(self):
        canonical_normalized = {
            re.sub(r"\s+", " ", line.strip().lower())
            for line in bc.CRITICAL_CHECKLIST_ITEMS.values()
        }
        for role in bc.KNOWN_ROLES:
            contract = cb.build_codex_developer_contract(
                role=role,
                project_id=PROJECT,
                alpha_persona={"name": "Torin", "handle": "@torin"},
            )
            for delta_line in contract["codex_guidelines"]:
                norm = re.sub(r"\s+", " ", delta_line.strip().lower())
                self.assertNotIn(
                    norm,
                    canonical_normalized,
                    f"role {role} duplicates bootstrap_contract line: {delta_line}",
                )
            bullets = _bullet_lines(contract["text"])
            self.assertEqual(
                len(bullets),
                len(set(bullets)),
                f"duplicate bullet lines for role {role}: {bullets}",
            )

    def test_embed_idempotent_on_clean_prompt(self):
        once = cb.embed_codex_developer_contract(
            "Ship the fix.",
            role="alpha",
            project_id=PROJECT,
            bead_ids=BEAD_IDS,
        )
        twice = cb.embed_codex_developer_contract(
            once,
            role="alpha",
            project_id=PROJECT,
            bead_ids=BEAD_IDS,
        )
        self.assertEqual(once, twice)
        self.assertEqual(once.count(bc.BLOCK_MARKER), 1)
        self.assertEqual(once.count(cb.CODEX_CONTRACT_MARKER), 1)
        self.assertEqual(once.count(bc.reminder_marker()), 1)
        self.assertTrue(once.startswith(bc.BLOCK_MARKER))
        self.assertTrue(once.endswith("Ship the fix."))

    def test_embed_after_existing_leading_bootstrap_block(self):
        base = bc.embed_bootstrap(
            "Ship the fix.",
            role="alpha",
            project_id=PROJECT,
            bead_ids=BEAD_IDS,
        )
        embedded = cb.embed_codex_developer_contract(
            base,
            role="alpha",
            project_id=PROJECT,
            alpha_persona={"name": "Torin", "handle": "@torin"},
        )
        self.assertTrue(embedded.startswith(bc.BLOCK_MARKER))
        self.assertEqual(embedded.count(bc.BLOCK_MARKER), 1)
        self.assertEqual(embedded.count(bc.BLOCK_END_MARKER), 1)
        self.assertEqual(embedded.count(cb.CODEX_CONTRACT_MARKER), 1)
        self.assertEqual(embedded.count(bc.reminder_marker()), 1)
        self.assertLess(
            embedded.index(bc.BLOCK_END_MARKER),
            embedded.index(cb.CODEX_CONTRACT_MARKER),
        )
        self.assertLess(
            embedded.index(cb.CODEX_CONTRACT_END_MARKER),
            embedded.index("Ship the fix."),
        )
        bullets = _bullet_lines(embedded)
        self.assertEqual(len(bullets), len(set(bullets)))
        self.assertEqual(
            embedded,
            cb.embed_codex_developer_contract(
                embedded,
                role="alpha",
                project_id=PROJECT,
            ),
        )

    def test_embed_dedupes_existing_reminder_on_unbootstrapped_prompt(self):
        reminder = bc.session_init_reminder()
        base = f"{reminder}\n\nHandle this task."
        embedded = cb.embed_codex_developer_contract(
            base,
            role="pup",
            project_id=PROJECT,
        )
        self.assertEqual(embedded.count(bc.reminder_marker()), 1)
        self.assertEqual(embedded.count(cb.CODEX_CONTRACT_MARKER), 1)

    def test_render_matches_build_text(self):
        contract = cb.build_codex_developer_contract(
            role="den_lead",
            project_id=PROJECT,
            bead_ids=BEAD_IDS,
            alpha_persona={"name": "Den Lead", "handle": "@den-lead"},
        )
        self.assertEqual(cb.render_codex_developer_contract(contract), contract["text"])

    def test_purity_no_io_or_home_state(self):
        source = (WOLFEDEN_DIR / "codex_bootstrap.py").read_text(encoding="utf-8")
        imported = set()
        for line in source.splitlines():
            match = re.match(r"^(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*)", line)
            if match:
                imported.add(match.group(1))
        allowed = {"__future__", "re", "bootstrap_contract"}
        self.assertTrue(
            imported <= allowed,
            f"unexpected imports: {sorted(imported - allowed)}",
        )
        for token in (
            "open(",
            "pathlib",
            "os.environ",
            "USERPROFILE",
            "HOMEDRIVE",
            "expanduser",
            ".wolfepack",
            "tempfile",
            "socket",
            "urllib",
        ):
            self.assertNotIn(token, source)

    def test_pulse_banner_before_canonical_block_inserts_delta_only(self):
        """Regression (Maple review MF-1): Pulse/maintenance banner ahead of
        [Session Bootstrap] must not trigger a duplicate full bootstrap block.
        """
        canonical = bc.render_bootstrap_payload(
            bc.build_bootstrap_payload(
                role="alpha",
                project_id=PROJECT,
                bead_ids=BEAD_IDS,
                inbox_count=3,
            )
        )
        base = "[Pulse: drift=2 | window=next]\n\n" + canonical + "\n\nUser prompt here."
        embedded = cb.embed_codex_developer_contract(
            base,
            role="alpha",
            project_id=PROJECT,
            alpha_persona={"name": "Torin", "handle": "torin"},
        )
        self.assertTrue(embedded.startswith("[Pulse: drift=2 | window=next]"))
        self.assertEqual(embedded.count(bc.BLOCK_MARKER), 1)
        self.assertEqual(embedded.count(bc.BLOCK_END_MARKER), 1)
        self.assertEqual(embedded.count(cb.CODEX_CONTRACT_MARKER), 1)
        self.assertIn("inbox=3 unread", embedded)
        self.assertNotIn("beads=0", embedded)
        bullets = [ln.strip() for ln in embedded.splitlines() if ln.strip().startswith("- ")]
        self.assertEqual(len(bullets), len(set(bullets)), f"duplicate bullets: {bullets}")
        # Idempotent on second embed
        self.assertEqual(
            cb.embed_codex_developer_contract(embedded, role="alpha", project_id=PROJECT),
            embedded,
        )

    def test_monolith_freeze_strict_passes(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check-monolith-freeze.py"), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
