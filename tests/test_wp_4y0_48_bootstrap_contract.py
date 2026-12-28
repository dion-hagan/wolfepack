"""Hermetic tests for the wp-4y0.48 PR1 bootstrap contract module.

The contract module (``packages/wolfeden/bootstrap_contract.py``) is pure:
stdlib only, no I/O, no home-state reads or writes. These tests therefore
need no filesystem fixtures beyond the shared test sandbox -- every input is
seeded in-test with deterministic durable ids, and the privacy/purity class
scans the module source itself to prove the no-I/O and no-private-content
guarantees structurally.

Covers:

A. Contract identity: version, role normalisation/aliases, explicit
   same-project scope model, per-role critical checklists (unknown role
   degrades to the default, never to nothing).
B. Durable ID-only manifest: normalisation, validation, dedupe, sorted
   deterministic order, 100% seeded durable ids, inbox-count handling and
   the canonical-JSON SHA-256 digest (recomputed independently here).
C. wp-36c.8 decision-record consumer: exact project-identity fence
   (fail-closed, zero cross-project exposure), valid authority scope
   (routine/human), explicit role eligibility (unknown seat roles
   rejected), duplicate/malformed records with order-independent canonical
   card keys, positional-only diagnostics (an excluded record's commitment
   id never surfaces), and durable-id-only output -- titles, urgency,
   deadlines and reply routes never surface in the manifest or rendered
   text.
D. Reminder idempotence: exactly one session-init reminder per payload and
   per embedded prompt, even when the base prompt already carries one.
E. Budgets: the 1500/2800 bounds apply to optional context only; critical
   sections (header, manifest, checklist, reminder) are excluded from the
   budget and survive any bound, and every omission is an explicit
   diagnostic (section name, reason code, omitted char count).
F. Determinism: identical inputs produce byte-identical payloads; input
   ordering does not change ids, digest or rendered text.
G. Purity and privacy: the module imports nothing beyond stdlib + the
   guarded ``prompt_reminders`` sibling; no home-dir tokens, drive paths,
   emails or personal paths anywhere in the canonical checklist wording.
H. Repo-global standing-rules template (wp-4y0.48 final closure slice):
   section 14 of ``templates/antigravity-plugin-AGENTS.md`` carries the
   universal Lead Alpha specialist delegation and the provider-neutral
   bootstrap contract rules between section 13 and the unnumbered Fast
   Escalation section, with zero private-name, persona or local-path leaks.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import bootstrap_contract as bc  # noqa: E402

try:
    import prompt_reminders as _prompt_reminders
except ImportError:  # pragma: no cover - ships with the package
    _prompt_reminders = None

# --- seeded fixtures (deterministic durable ids; no private names or paths) ---

PROJECT_A = "proj_alpha"
PROJECT_B = "proj_beta"
BEAD_IDS = ("wp-36c.8", "wp-4y0.48", "brg_ff1ddb32b2")
CMT_ONE = "cmt_a1b2c3d4e5"
CMT_TWO = "cmt_0123456789ab"
CARD_KEY = "ceo:deploy-window"

SENTINEL_TITLE = "SENTINEL-TITLE-DO-NOT-SURFACE"
SENTINEL_URG = "SENTINEL-URGENCY"
SENTINEL_DEADLINE = "SENTINEL-DEADLINE-VALUE"
SENTINEL_ROUTE = "SENTINEL-REPLY-ROUTE"


def _decision_record(commitment_id=CMT_ONE, *, scope="routine",
                     project_id=PROJECT_A, roles=("alpha",), **extra):
    """A pre-scoped decision record in the wp-36c.8 producer field shape.

    ``scope`` is the producer's authority scope (routine/human), never a
    project; project identity is the record's own ``project_id`` field.
    """
    record = {
        "commitment_id": commitment_id,
        "card_key": CARD_KEY,
        "title": SENTINEL_TITLE,
        "urgency": SENTINEL_URG,
        "project_id": project_id,
        "scope": scope,
        "deadline": SENTINEL_DEADLINE,
        "reply_route": SENTINEL_ROUTE,
        "roles": list(roles),
    }
    record.update(extra)
    return record


def _base_payload_kwargs(**overrides):
    kwargs = {
        "role": "alpha",
        "project_id": PROJECT_A,
        "bead_ids": BEAD_IDS,
        "commitment_ids": (CMT_ONE,),
        "inbox_count": 3,
    }
    kwargs.update(overrides)
    return kwargs


# ---------------------------------------------------------------------------
# A. Contract identity, roles and scope model.
# ---------------------------------------------------------------------------


class ContractIdentityTests(unittest.TestCase):
    def test_contract_version_is_a_positive_int(self):
        self.assertIsInstance(bc.BOOTSTRAP_CONTRACT_VERSION, int)
        self.assertGreaterEqual(bc.BOOTSTRAP_CONTRACT_VERSION, 1)

    def test_payload_carries_contract_version_and_scope(self):
        payload = bc.build_bootstrap_payload(**_base_payload_kwargs())
        self.assertEqual(payload["contract_version"], bc.BOOTSTRAP_CONTRACT_VERSION)
        self.assertEqual(payload["role"], "alpha")
        self.assertEqual(payload["project_id"], PROJECT_A)
        self.assertIn(
            "Bootstrap contract v%d" % bc.BOOTSTRAP_CONTRACT_VERSION,
            payload["text"],
        )

    def test_block_fences_are_stable_markers(self):
        payload = bc.build_bootstrap_payload(**_base_payload_kwargs())
        self.assertTrue(payload["text"].startswith(bc.BLOCK_MARKER))
        self.assertTrue(payload["text"].endswith(bc.BLOCK_END_MARKER))

    def test_normalize_role_folds_aliases_and_separators(self):
        self.assertEqual(bc.normalize_role("Wolfe"), "alpha")
        self.assertEqual(bc.normalize_role("Den Lead"), "den_lead")
        self.assertEqual(bc.normalize_role("den-lead"), "den_lead")
        self.assertEqual(bc.normalize_role("BETA"), "beta")
        self.assertEqual(bc.normalize_role(None), "")

    def test_every_known_role_has_a_nontrivial_checklist(self):
        for role in bc.KNOWN_ROLES:
            checklist = bc.critical_checklist(role)
            self.assertGreaterEqual(len(checklist), 3, role)
            for line in checklist:
                self.assertIsInstance(line, str)
                self.assertTrue(line.strip())
                self.assertLessEqual(len(line), 220)
            # Core lines ride for every role.
            for key in bc.CORE_CHECKLIST_KEYS:
                self.assertIn(bc.CRITICAL_CHECKLIST_ITEMS[key], checklist)

    def test_roles_differ_where_the_contract_says_they_differ(self):
        alpha = bc.critical_checklist("alpha")
        pup = bc.critical_checklist("pup")
        reviewer = bc.critical_checklist("reviewer")
        self.assertNotEqual(alpha, pup)
        self.assertNotEqual(pup, reviewer)
        self.assertIn(bc.CRITICAL_CHECKLIST_ITEMS["delegation"], alpha)
        self.assertNotIn(bc.CRITICAL_CHECKLIST_ITEMS["delegation"], pup)

    def test_headless_seats_carry_the_no_background_rule(self):
        # wp-4y0.53: the heads-of-state seats own their turn end, so a
        # backgrounded task can never call back after end_turn; the line
        # rides on alpha/den_lead/beta only (pup/reviewer/worker seats end
        # at the parent boundary and never own a headless turn). The
        # wording/privacy/bound tests above cover the line itself.
        item = bc.CRITICAL_CHECKLIST_ITEMS["headless_no_bg"]
        for role in ("alpha", "den_lead", "beta"):
            self.assertIn(item, bc.critical_checklist(role), role)
        for role in ("pup", "reviewer", "manager", "worker"):
            self.assertNotIn(item, bc.critical_checklist(role), role)
        # The Wolfe seat folds onto alpha and inherits the rule.
        self.assertEqual(bc.critical_checklist("wolfe"), bc.critical_checklist("alpha"))

    def test_unknown_role_degrades_to_default_never_empty(self):
        unknown = bc.critical_checklist("some-unrecognised-spelling")
        self.assertEqual(unknown, bc.critical_checklist("worker"))
        self.assertTrue(unknown)

    def test_empty_role_header_is_explicit(self):
        payload = bc.build_bootstrap_payload(role="", project_id=PROJECT_A)
        self.assertIn("role: (unspecified)", payload["text"])


# ---------------------------------------------------------------------------
# B. Durable ID-only manifest.
# ---------------------------------------------------------------------------


class DurableManifestTests(unittest.TestCase):
    def test_all_manifest_ids_are_seeded_durable_ids(self):
        manifest, _ = bc.build_durable_manifest(
            bead_ids=BEAD_IDS,
            commitment_ids=(CMT_ONE, CMT_TWO),
            decision_ids=[{"commitment_id": CMT_TWO, "card_key": CARD_KEY}],
            inbox_count=2,
            project_id=PROJECT_A,
            role="beta",
        )
        for bead_id in manifest["bead_ids"]:
            self.assertRegex(bead_id, bc.BEAD_ID_RE.pattern[1:-1])
        for cmt_id in manifest["commitment_ids"]:
            self.assertRegex(cmt_id, bc.COMMITMENT_ID_RE.pattern[1:-1])
        for decision in manifest["decisions"]:
            self.assertRegex(decision["commitment_id"], bc.COMMITMENT_ID_RE.pattern[1:-1])
            self.assertRegex(decision["card_key"], bc.CARD_KEY_RE.pattern[1:-1])

    def test_ids_are_deduped_and_sorted(self):
        manifest, diagnostics = bc.build_durable_manifest(
            bead_ids=["wp-b", "wp-a", "wp-b", ""],
            commitment_ids=(CMT_TWO, CMT_ONE, CMT_TWO),
            project_id=PROJECT_A,
            role="beta",
        )
        self.assertEqual(manifest["bead_ids"], ["wp-a", "wp-b"])
        self.assertEqual(manifest["commitment_ids"], sorted([CMT_ONE, CMT_TWO]))
        reasons = [d.get("reason") for d in diagnostics]
        self.assertIn("duplicate_id", reasons)

    def test_invalid_ids_are_dropped_with_positional_diagnostics(self):
        manifest, diagnostics = bc.build_durable_manifest(
            bead_ids=["wp-ok", "not a bead id!", "", None],
            commitment_ids=("cmt_ZZZ-not-hex", CMT_ONE),
            project_id=PROJECT_A,
            role="beta",
        )
        self.assertEqual(manifest["bead_ids"], ["wp-ok"])
        self.assertEqual(manifest["commitment_ids"], [CMT_ONE])
        invalid = [d for d in diagnostics if d.get("reason") == "invalid_id_format"]
        self.assertEqual(len(invalid), 2)
        # Diagnostics never echo the raw invalid value (private-content guard).
        for entry in invalid:
            self.assertNotIn("not a bead id!", json.dumps(entry))
            self.assertIn("index", entry)

    def test_inbox_count_normalisation(self):
        manifest, diagnostics = bc.build_durable_manifest(
            project_id=PROJECT_A, role="beta", inbox_count=-4
        )
        self.assertIsNone(manifest["inbox_count"])
        self.assertEqual(manifest["counts"]["inbox"], 0)
        self.assertIn("negative_inbox_count", [d.get("reason") for d in diagnostics])

        manifest2, _ = bc.build_durable_manifest(
            project_id=PROJECT_A, role="beta", inbox_count="junk"
        )
        self.assertIsNone(manifest2["inbox_count"])

        manifest3, _ = bc.build_durable_manifest(
            project_id=PROJECT_A, role="beta", inbox_count=7
        )
        self.assertEqual(manifest3["inbox_count"], 7)
        # The rendered manifest shows the unread count.
        text = bc.build_bootstrap_payload(
            **_base_payload_kwargs(inbox_count=7)
        )["text"]
        self.assertIn("inbox=7 unread", text)

    def test_digest_is_canonical_sha256_and_stable(self):
        manifest, _ = bc.build_durable_manifest(
            bead_ids=BEAD_IDS,
            commitment_ids=(CMT_ONE,),
            decision_ids=[{"commitment_id": CMT_TWO, "card_key": CARD_KEY}],
            inbox_count=1,
            project_id=PROJECT_A,
            role="alpha",
        )
        core = {
            "contract_version": bc.BOOTSTRAP_CONTRACT_VERSION,
            "role": "alpha",
            "project_id": PROJECT_A,
            "bead_ids": sorted(BEAD_IDS),
            "commitment_ids": [CMT_ONE],
            "decisions": [{"commitment_id": CMT_TWO, "card_key": CARD_KEY}],
            "inbox_count": 1,
        }
        canonical = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        expected = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self.assertEqual(manifest["digest"], expected)

    def test_digest_changes_when_any_id_changes(self):
        base, _ = bc.build_durable_manifest(
            bead_ids=("wp-a",), project_id=PROJECT_A, role="beta"
        )
        changed, _ = bc.build_durable_manifest(
            bead_ids=("wp-b",), project_id=PROJECT_A, role="beta"
        )
        self.assertNotEqual(base["digest"], changed["digest"])

    def test_manifest_renders_ids_and_counts_only(self):
        text = bc.build_bootstrap_payload(**_base_payload_kwargs())["text"]
        self.assertIn("Durable manifest: beads=3 commitments=1 decisions=0 inbox=3 unread", text)
        for bead_id in BEAD_IDS:
            self.assertIn(bead_id, text)
        self.assertIn("digest: sha256:", text)


# ---------------------------------------------------------------------------
# C. wp-36c.8 decision-record consumer: fence, gating, id-only output.
# ---------------------------------------------------------------------------


class DecisionRecordConsumerTests(unittest.TestCase):
    def test_same_project_record_is_kept_as_id_projection_only(self):
        kept, diagnostics = bc.gate_decision_records(
            [_decision_record()], project_id=PROJECT_A, role="alpha"
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(kept, [{"commitment_id": CMT_ONE, "card_key": CARD_KEY}])

    def test_cross_project_record_is_excluded_and_diagnosed(self):
        kept, diagnostics = bc.gate_decision_records(
            [_decision_record(project_id=PROJECT_B)], project_id=PROJECT_A, role="alpha"
        )
        self.assertEqual(kept, [])
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["reason"], "cross_project_record")
        # Positional only: the excluded record's commitment id never surfaces.
        self.assertNotIn("commitment_id", diagnostics[0])
        self.assertNotIn(CMT_ONE, json.dumps(diagnostics))

    def test_missing_project_fails_closed(self):
        kept, diagnostics = bc.gate_decision_records(
            [_decision_record()], project_id="", role="alpha"
        )
        self.assertEqual(kept, [])
        self.assertEqual(diagnostics[0]["reason"], "cross_project_record")

    def test_project_identity_is_exact_but_stripped(self):
        kept, _ = bc.gate_decision_records(
            [_decision_record(project_id="  proj_alpha ")],
            project_id=PROJECT_A, role="alpha",
        )
        self.assertEqual(len(kept), 1)
        # Exact identity: a differently-cased id is a different id -> fail closed.
        kept2, diag2 = bc.gate_decision_records(
            [_decision_record(project_id="PROJ_ALPHA")],
            project_id=PROJECT_A, role="alpha",
        )
        self.assertEqual(kept2, [])
        self.assertEqual(diag2[0]["reason"], "cross_project_record")

    def test_scope_is_authority_and_must_be_valid(self):
        # The producer's ``scope`` is authority (routine/human), not project.
        for bad in ("", None, PROJECT_A, "supervisor"):
            kept, diagnostics = bc.gate_decision_records(
                [_decision_record(scope=bad)], project_id=PROJECT_A, role="alpha"
            )
            self.assertEqual(kept, [], bad)
            self.assertEqual(diagnostics[0]["reason"], "invalid_scope", bad)
        # Normalised spelling is accepted; human authority is valid too.
        for good in ("  Routine ", "human"):
            kept, _ = bc.gate_decision_records(
                [_decision_record(scope=good)], project_id=PROJECT_A, role="alpha"
            )
            self.assertEqual(len(kept), 1, good)

    def test_role_gating_when_record_names_roles(self):
        record = _decision_record(roles=["alpha", "den_lead"])
        kept, _ = bc.gate_decision_records([record], project_id=PROJECT_A, role="alpha")
        self.assertEqual(len(kept), 1)

        kept2, diag2 = bc.gate_decision_records(
            [record], project_id=PROJECT_A, role="pup"
        )
        self.assertEqual(kept2, [])
        self.assertEqual(diag2[0]["reason"], "role_gated")

        # Unknown seat role: eligibility cannot be proven -> fail closed.
        kept3, diag3 = bc.gate_decision_records([record], project_id=PROJECT_A, role="janitor")
        self.assertEqual(kept3, [])
        self.assertEqual(diag3[0]["reason"], "unknown_role")

        # No seat role stated at all: likewise.
        kept4, diag4 = bc.gate_decision_records([record], project_id=PROJECT_A, role=None)
        self.assertEqual(kept4, [])
        self.assertEqual(diag4[0]["reason"], "unknown_role")

    def test_record_without_explicit_roles_is_rejected(self):
        # Eligibility must be explicit: a producer record with no ``roles``
        # scoping cannot be proven eligible for any seat.
        record = _decision_record()
        record.pop("roles")
        kept, diagnostics = bc.gate_decision_records(
            [record], project_id=PROJECT_A, role="alpha"
        )
        self.assertEqual(kept, [])
        self.assertEqual(diagnostics[0]["reason"], "missing_role_scope")

    def test_gate_diagnostics_are_positional_only(self):
        records = [
            "not-a-dict",
            {"card_key": CARD_KEY},                  # missing durable id
            _decision_record(project_id=PROJECT_B),  # cross-project
            _decision_record(scope="supervisor"),    # invalid authority scope
            _decision_record(roles=()),              # no explicit role scoping
            _decision_record(roles=("pup",)),        # seat not among roles
        ]
        kept, diagnostics = bc.gate_decision_records(
            records, project_id=PROJECT_A, role="alpha"
        )
        self.assertEqual(kept, [])
        self.assertEqual(
            [d["reason"] for d in diagnostics],
            [
                "malformed_record",
                "missing_durable_id",
                "cross_project_record",
                "invalid_scope",
                "missing_role_scope",
                "role_gated",
            ],
        )
        # Never an excluded commitment id -- only position and reason.
        for entry in diagnostics:
            self.assertEqual(set(entry), {"index", "reason"})

    def test_conflicting_duplicate_card_keys_resolve_deterministically(self):
        # Regression: duplicate commitment ids with conflicting card keys
        # must not select an input-order-dependent key.
        rec_z = _decision_record(card_key="zzz:card")
        rec_a = _decision_record(card_key="aaa:card")
        rec_blank = _decision_record(card_key="")
        expected = [{"commitment_id": CMT_ONE, "card_key": "aaa:card"}]
        self.assertEqual(
            bc.gate_decision_records([rec_z, rec_a], project_id=PROJECT_A, role="alpha")[0],
            expected,
        )
        self.assertEqual(
            bc.gate_decision_records([rec_a, rec_z], project_id=PROJECT_A, role="alpha")[0],
            expected,
        )
        # A non-empty key always beats an empty one, in either order.
        self.assertEqual(
            bc.gate_decision_records([rec_blank, rec_a], project_id=PROJECT_A, role="alpha")[0],
            expected,
        )
        self.assertEqual(
            bc.gate_decision_records([rec_a, rec_blank], project_id=PROJECT_A, role="alpha")[0],
            expected,
        )

    def test_duplicate_and_malformed_records(self):
        records = [
            _decision_record(),
            _decision_record(title="different title, same durable id"),
            "not-a-dict",
            {"card_key": CARD_KEY},  # missing durable id
        ]
        kept, diagnostics = bc.gate_decision_records(
            records, project_id=PROJECT_A, role="alpha"
        )
        self.assertEqual(kept, [{"commitment_id": CMT_ONE, "card_key": CARD_KEY}])
        reasons = [d.get("reason") for d in diagnostics]
        self.assertIn("duplicate_record", reasons)
        self.assertIn("malformed_record", reasons)
        self.assertIn("missing_durable_id", reasons)

    def test_durable_id_dedupe_in_manifest_input(self):
        # Canonical pick (smallest non-empty card key) regardless of order.
        first, diagnostics = bc.build_durable_manifest(
            decision_ids=[
                {"commitment_id": CMT_ONE, "card_key": "other:card"},
                {"commitment_id": CMT_ONE, "card_key": CARD_KEY},
            ],
            project_id=PROJECT_A,
            role="alpha",
        )
        second, _ = bc.build_durable_manifest(
            decision_ids=[
                {"commitment_id": CMT_ONE, "card_key": CARD_KEY},
                {"commitment_id": CMT_ONE, "card_key": "other:card"},
            ],
            project_id=PROJECT_A,
            role="alpha",
        )
        self.assertEqual(first["decisions"], second["decisions"])
        self.assertEqual(len(first["decisions"]), 1)
        self.assertEqual(first["decisions"][0]["card_key"], CARD_KEY)
        self.assertIn(
            "duplicate_id", [d.get("reason") for d in diagnostics]
        )

    def test_sentinel_fields_never_surface_in_payload_or_text(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(decision_records=[_decision_record(commitment_id=CMT_TWO)])
        )
        blob = json.dumps(payload, sort_keys=True, default=str)
        rendered = payload["text"]
        for sentinel in (SENTINEL_TITLE, SENTINEL_URG, SENTINEL_DEADLINE, SENTINEL_ROUTE):
            self.assertNotIn(sentinel, blob)
            self.assertNotIn(sentinel, rendered)
        # The gated record contributes only its durable ids.
        self.assertEqual(
            payload["manifest"]["decisions"],
            [{"commitment_id": CMT_TWO, "card_key": CARD_KEY}],
        )

    def test_gated_records_never_reach_the_manifest(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                decision_records=[
                    _decision_record(commitment_id=CMT_TWO, project_id=PROJECT_B),
                ]
            )
        )
        self.assertEqual(payload["manifest"]["decisions"], [])
        self.assertNotIn(CMT_TWO, payload["text"])
        self.assertTrue(
            any(d.get("reason") == "cross_project_record" for d in payload["omissions"])
        )


# ---------------------------------------------------------------------------
# D. Reminder idempotence: exactly one, always.
# ---------------------------------------------------------------------------


class ReminderIdempotenceTests(unittest.TestCase):
    def test_payload_carries_exactly_one_reminder(self):
        text = bc.build_bootstrap_payload(**_base_payload_kwargs())["text"]
        self.assertEqual(text.count(bc.reminder_marker()), 1)
        if _prompt_reminders is not None:
            self.assertEqual(bc.reminder_marker(), _prompt_reminders.REMINDER_MARKER)
            self.assertIn(_prompt_reminders.session_init_reminder(), text)

    def test_include_reminder_false_omits_it(self):
        text = bc.build_bootstrap_payload(
            **_base_payload_kwargs(include_reminder=False)
        )["text"]
        self.assertNotIn(bc.reminder_marker(), text)

    def test_embed_on_clean_base_adds_one_reminder(self):
        embedded = bc.embed_bootstrap("Do the task.", **_base_payload_kwargs())
        self.assertEqual(embedded.count(bc.reminder_marker()), 1)
        self.assertEqual(embedded.count(bc.BLOCK_MARKER), 1)
        self.assertTrue(embedded.startswith(bc.BLOCK_MARKER))
        self.assertTrue(embedded.endswith("Do the task."))

    def test_embed_on_base_that_already_carries_the_reminder_stays_single(self):
        base = "Some wake note\n%s\n- source-index first." % bc.reminder_marker()
        embedded = bc.embed_bootstrap(base, **_base_payload_kwargs())
        self.assertEqual(embedded.count(bc.reminder_marker()), 1)
        # The contract block still renders, minus its own reminder copy.
        self.assertIn(bc.BLOCK_MARKER, embedded)

    def test_embed_is_idempotent_on_the_block_marker(self):
        once = bc.embed_bootstrap("Task.", **_base_payload_kwargs())
        twice = bc.embed_bootstrap(once, **_base_payload_kwargs())
        self.assertEqual(once, twice)
        self.assertEqual(twice.count(bc.BLOCK_MARKER), 1)

    def test_embed_accepts_a_prebuilt_payload(self):
        payload = bc.build_bootstrap_payload(**_base_payload_kwargs())
        embedded = bc.embed_bootstrap("Task.", payload=payload)
        self.assertEqual(embedded.count(bc.BLOCK_MARKER), 1)
        self.assertIn(payload["manifest"]["digest"], embedded)

    def test_prebuilt_payload_on_reminder_carrying_base_stays_single(self):
        # Regression: a prebuilt payload must not reintroduce a second
        # reminder when the base prompt already carries one.
        payload = bc.build_bootstrap_payload(**_base_payload_kwargs())
        base = "Wake note\n%s\n- source-index first." % bc.reminder_marker()
        embedded = bc.embed_bootstrap(base, payload=payload)
        self.assertEqual(embedded.count(bc.reminder_marker()), 1)
        self.assertIn(bc.BLOCK_MARKER, embedded)
        self.assertTrue(embedded.endswith(base))


# ---------------------------------------------------------------------------
# E. Budgets, critical survival and omission diagnostics.
# ---------------------------------------------------------------------------


class BudgetAndOmissionTests(unittest.TestCase):
    def test_budget_constants_are_the_existing_optional_budgets(self):
        self.assertEqual(bc.SESSION_CONTEXT_MAX_CHARS, 1500)
        self.assertEqual(bc.ROTATION_SESSION_CONTEXT_MAX_CHARS, 2800)
        # The 120-char floor belonged to the old whole-text budget model;
        # with the budget applying to optional context only it is
        # unnecessary and removed.
        self.assertFalse(hasattr(bc, "MIN_CONTEXT_MAX_CHARS"))

    def test_max_chars_bounds_are_preserved(self):
        # Invalid bounds fall back to the session budget ...
        for bad in (None, "junk", object()):
            payload = bc.build_bootstrap_payload(**_base_payload_kwargs(max_chars=bad))
            self.assertEqual(payload["budget"]["max_chars"], bc.SESSION_CONTEXT_MAX_CHARS)
        # ... zero and negative bounds mean no optional room at all, while
        # the critical sections still render (excluded from the budget).
        for small in (0, -5):
            payload = bc.build_bootstrap_payload(
                **_base_payload_kwargs(
                    max_chars=small, optional_sections=[("S", "x" * 100)]
                )
            )
            self.assertEqual(payload["budget"]["max_chars"], 0)
            self.assertEqual(payload["optional_sections"], [])
            self.assertIn(bc.BLOCK_MARKER, payload["text"])

    def test_default_budget_is_the_session_context_budget(self):
        payload = bc.build_bootstrap_payload(**_base_payload_kwargs())
        self.assertEqual(payload["budget"]["max_chars"], bc.SESSION_CONTEXT_MAX_CHARS)
        self.assertEqual(payload["budget"]["optional_chars"], 0)

    def test_rotation_budget_is_accepted(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(max_chars=bc.ROTATION_SESSION_CONTEXT_MAX_CHARS)
        )
        self.assertEqual(payload["budget"]["max_chars"], 2800)

    def test_critical_checklist_survives_a_zero_budget(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                max_chars=0,
                optional_sections=[("Huge optional context", "x" * 5000)],
            )
        )
        text = payload["text"]
        # Every critical line survives verbatim; critical sections are not
        # counted against the budget at all.
        for line in payload["critical_checklist"]:
            self.assertIn(line, text)
        self.assertIn(bc.reminder_marker(), text)
        self.assertIn("Durable manifest:", text)
        self.assertIn(payload["manifest"]["digest"], text)
        self.assertNotIn("critical_over_budget", payload["budget"])
        # The optional section was dropped, explicitly.
        self.assertEqual(payload["optional_sections"], [])
        self.assertTrue(
            any(
                d.get("section") == "Huge optional context"
                and d.get("reason") in ("budget_exhausted", "budget_clipped")
                for d in payload["omissions"]
            )
        )

    def test_optional_sections_fit_whole_within_budget(self):
        # The 400-char budget bounds the optional context only.
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                max_chars=400,
                optional_sections=[
                    ("Role summary", "role.local.md says: keep it brief."),
                ],
            )
        )
        included = [s for s in payload["optional_sections"] if s["status"] == "included"]
        self.assertEqual(len(included), 1)
        self.assertIn("role.local.md says: keep it brief.", payload["text"])
        self.assertLessEqual(payload["budget"]["optional_chars"], 400)
        self.assertFalse(any(d.get("reason", "").startswith("budget") for d in payload["omissions"]))

    def test_priority_order_fills_room_then_drops(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                max_chars=320,
                optional_sections=[
                    ("First priority", "A" * 300),
                    ("Second priority", "B" * 600),
                    ("Third priority", "C" * 600),
                ],
            )
        )
        statuses = {s["name"]: s["status"] for s in payload["optional_sections"]}
        # Highest priority takes the room; the rest are dropped in order.
        self.assertEqual(statuses["First priority"], "included")
        self.assertNotIn("Second priority", statuses)
        self.assertNotIn("Third priority", statuses)
        dropped = [d for d in payload["omissions"] if d.get("reason") == "budget_exhausted"]
        self.assertEqual({d["section"] for d in dropped}, {"Second priority", "Third priority"})
        for entry in dropped:
            self.assertEqual(entry["omitted_chars"], 600)
        self.assertEqual(payload["budget"]["optional_chars"], 301)

    def test_priority_order_clips_the_partial_section(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                max_chars=650,
                optional_sections=[
                    ("First priority", "A" * 300),
                    ("Second priority", "B" * 300),
                    ("Third priority", "C" * 600),
                ],
            )
        )
        statuses = {s["name"]: s["status"] for s in payload["optional_sections"]}
        self.assertEqual(statuses["First priority"], "included")
        self.assertEqual(statuses["Second priority"], "included")
        self.assertEqual(statuses["Third priority"], "clipped")
        clipped = [d for d in payload["omissions"] if d.get("reason") == "budget_clipped"]
        self.assertEqual(len(clipped), 1)
        self.assertEqual(clipped[0]["section"], "Third priority")
        self.assertGreater(clipped[0]["omitted_chars"], 0)
        self.assertEqual(payload["budget"]["optional_chars"], 650)

    def test_clipped_section_reports_omitted_chars(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                max_chars=300,
                optional_sections=[("Long tail", "T" * 2000)],
            )
        )
        clipped = [d for d in payload["omissions"] if d.get("reason") == "budget_clipped"]
        self.assertEqual(len(clipped), 1)
        self.assertEqual(clipped[0]["section"], "Long tail")
        self.assertEqual(clipped[0]["omitted_chars"], 2000 - (300 - 1))
        section = payload["optional_sections"][0]
        self.assertEqual(section["status"], "clipped")
        self.assertTrue(section["text"].endswith("..."))
        # The optional budget is exactly consumed by the clipped section.
        self.assertEqual(payload["budget"]["optional_chars"], 300)

    def test_empty_optional_section_is_diagnosed_not_silent(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(optional_sections=[("Blank", "   ")])
        )
        self.assertTrue(
            any(d.get("reason") == "empty_section" for d in payload["omissions"])
        )

    def test_optional_sections_accept_dict_shape(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                optional_sections=[{"name": "Dict shape", "text": "fine."}]
            )
        )
        self.assertEqual(payload["optional_sections"][0]["status"], "included")
        self.assertIn("fine.", payload["text"])


# ---------------------------------------------------------------------------
# F. Determinism.
# ---------------------------------------------------------------------------


class DeterminismTests(unittest.TestCase):
    def test_same_input_twice_is_byte_identical(self):
        first = bc.build_bootstrap_payload(**_base_payload_kwargs())
        second = bc.build_bootstrap_payload(**_base_payload_kwargs())
        self.assertEqual(first, second)

    def test_input_order_does_not_change_ids_digest_or_text(self):
        base = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                bead_ids=BEAD_IDS, commitment_ids=(CMT_ONE, CMT_TWO)
            )
        )
        shuffled = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                bead_ids=tuple(reversed(BEAD_IDS)),
                commitment_ids=(CMT_TWO, CMT_ONE),
            )
        )
        self.assertEqual(base["manifest"]["bead_ids"], shuffled["manifest"]["bead_ids"])
        self.assertEqual(
            base["manifest"]["commitment_ids"], shuffled["manifest"]["commitment_ids"]
        )
        self.assertEqual(base["manifest"]["digest"], shuffled["manifest"]["digest"])
        self.assertEqual(base["text"], shuffled["text"])

    def test_decision_order_does_not_change_manifest(self):
        rec_a = _decision_record(commitment_id=CMT_ONE)
        rec_b = _decision_record(commitment_id=CMT_TWO)
        first = bc.build_bootstrap_payload(
            **_base_payload_kwargs(decision_records=[rec_a, rec_b])
        )
        second = bc.build_bootstrap_payload(
            **_base_payload_kwargs(decision_records=[rec_b, rec_a])
        )
        self.assertEqual(first["manifest"]["decisions"], second["manifest"]["decisions"])
        self.assertEqual(first["manifest"]["digest"], second["manifest"]["digest"])

    def test_render_matches_payload_text(self):
        payload = bc.build_bootstrap_payload(**_base_payload_kwargs())
        self.assertEqual(bc.render_bootstrap_payload(payload), payload["text"])


# ---------------------------------------------------------------------------
# G. Purity and privacy (structural scans of the module source).
# ---------------------------------------------------------------------------


class PurityAndPrivacyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (WOLFEDEN_DIR / "bootstrap_contract.py").read_text(encoding="utf-8")

    def test_imports_are_stdlib_plus_the_guarded_reminder_sibling(self):
        imported = set()
        for line in self.source.splitlines():
            match = re.match(r"^(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*)", line)
            if match:
                imported.add(match.group(1))
        allowed = {"__future__", "hashlib", "json", "re", "prompt_reminders"}
        self.assertTrue(imported <= allowed, "unexpected imports: %s" % sorted(imported - allowed))

    def test_module_never_touches_home_state_or_files(self):
        for token in ("open(", "pathlib", "os.environ", "USERPROFILE", "HOMEDRIVE",
                      "expanduser", ".wolfepack", "tempfile", "socket", "urllib"):
            self.assertNotIn(token, self.source)

    def test_checklist_wording_has_no_paths_emails_or_personal_names(self):
        email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
        drive_re = re.compile(r"[A-Za-z]:[\\/]")
        home_re = re.compile(r"(/Users/|/home/|~/)")
        for key, line in bc.CRITICAL_CHECKLIST_ITEMS.items():
            self.assertNotIn("@", line, key)
            self.assertIsNone(email_re.search(line), key)
            self.assertIsNone(drive_re.search(line), key)
            self.assertIsNone(home_re.search(line), key)

    def test_rendered_payload_has_no_at_sign_or_home_tokens(self):
        text = bc.build_bootstrap_payload(**_base_payload_kwargs())["text"]
        self.assertNotIn("@", text)
        for token in ("/Users/", "C:\\", "~/.wolfepack"):
            self.assertNotIn(token, text)


# ---------------------------------------------------------------------------
# E2. Optional-section shape diagnostics (wp-4y0.48 PR1 follow-up: a section
#     that cannot be interpreted, or has no name, is never dropped silently).
# ---------------------------------------------------------------------------


class OptionalSectionShapeDiagnosticsTests(unittest.TestCase):
    def test_malformed_optional_section_is_diagnosed_positionally(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                optional_sections=[
                    ("Good", "fine."),
                    "junk",             # not a pair/dict
                    42,                 # not a pair/dict
                    ("Only one item",),  # wrong length
                ]
            )
        )
        diag = [d for d in payload["omissions"] if d.get("reason") == "malformed_section"]
        self.assertEqual([d["index"] for d in diag], [1, 2, 3])
        for entry in diag:
            self.assertEqual(set(entry.keys()), {"list", "index", "reason"})
            self.assertEqual(entry["list"], "optional_sections")
        # The raw malformed values never surface in the diagnostics or text.
        self.assertNotIn("junk", json.dumps(payload["omissions"]))
        self.assertNotIn("Only one item", payload["text"])
        # The valid section still renders.
        self.assertIn("fine.", payload["text"])

    def test_unnamed_optional_section_is_diagnosed_positionally(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                optional_sections=[
                    {"name": "  ", "text": "blank name"},
                    ("", "empty name"),
                    {"text": "missing name"},
                ]
            )
        )
        diag = [d for d in payload["omissions"] if d.get("reason") == "unnamed_section"]
        self.assertEqual([d["index"] for d in diag], [0, 1, 2])
        for entry in diag:
            self.assertEqual(set(entry.keys()), {"list", "index", "reason"})
            self.assertEqual(entry["list"], "optional_sections")
        blob = json.dumps(payload["omissions"])
        self.assertNotIn("blank name", blob)
        self.assertNotIn("missing name", payload["text"])

    def test_mixed_shape_diagnostics_keep_index_positions(self):
        payload = bc.build_bootstrap_payload(
            **_base_payload_kwargs(
                optional_sections=[
                    ("First", "ok"),
                    "junk",
                    ("Second", "ok2"),
                    ("", "nameless"),
                ]
            )
        )
        malformed = [d["index"] for d in payload["omissions"] if d.get("reason") == "malformed_section"]
        unnamed = [d["index"] for d in payload["omissions"] if d.get("reason") == "unnamed_section"]
        self.assertEqual(malformed, [1])
        self.assertEqual(unnamed, [3])
        self.assertEqual([s["name"] for s in payload["optional_sections"]], ["First", "Second"])

    def test_normalize_helper_returns_sections_and_diagnostics(self):
        sections, diagnostics = bc._normalize_optional_sections(
            [("Good", "ok"), "junk", ("", "x")]
        )
        self.assertEqual(sections, [("Good", "ok")])
        self.assertEqual(
            diagnostics,
            [
                {"list": "optional_sections", "index": 1, "reason": "malformed_section"},
                {"list": "optional_sections", "index": 2, "reason": "unnamed_section"},
            ],
        )


# ---------------------------------------------------------------------------
# H. Repo-global standing-rules template (final closure slice).
# ---------------------------------------------------------------------------


class StandingRulesTemplateSection14Tests(unittest.TestCase):
    """Section 14 of ``templates/antigravity-plugin-AGENTS.md`` is the
    platform-wide default: the universal Lead Alpha specialist delegation
    and the provider-neutral session bootstrap contract, stated for every
    project, provider and future installation -- ahead of the unnumbered
    Fast Escalation section, with zero private/persona/local-path content.
    """

    TEMPLATE = ROOT / "templates" / "antigravity-plugin-AGENTS.md"

    SECTION_HEADING = (
        "## 14. Lead Alpha Specialist Delegation & "
        "Provider-Neutral Session Bootstrap"
    )

    # Private/persona names assembled from Unicode code points so this test
    # file itself never carries a literal private identifier -- the pattern
    # established by tests/test_no_private_app_leaks.py.
    _PRIVATE_NAMES = tuple(
        "".join(chr(code) for code in seq)
        for seq in (
            (116, 111, 114, 105, 110),  # project-owner persona handle
            (115, 97, 114, 97),  # voice persona handle
            (100, 105, 111, 110),  # manager name
        )
    )

    @classmethod
    def setUpClass(cls):
        cls.raw = cls.TEMPLATE.read_bytes()
        cls.text = cls.raw.decode("utf-8")

    def _section_slice(self):
        start = self.text.index(self.SECTION_HEADING)
        end = self.text.index("## Fast Escalation", start)
        return self.text[start:end]

    def test_section_14_present_and_ordered_before_fast_escalation(self):
        idx_13 = self.text.find("## 13. Source-Index First")
        idx_14 = self.text.find(self.SECTION_HEADING)
        idx_fast = self.text.find("## Fast Escalation")
        self.assertGreaterEqual(idx_13, 0)
        self.assertGreater(idx_14, idx_13, "section 14 must follow section 13")
        self.assertGreater(idx_fast, idx_14, "section 14 must precede Fast Escalation")

    def test_section_14_carries_universal_specialist_delegation(self):
        section = self._section_slice()
        for needle in (
            "every Project Lead Alpha delegates domain work to registered "
            "specialist Alphas",
            "(`domain_alphas` / label affinity)",
            "before building directly",
            "retaining durable Initiative & Bead ownership",
            "shared fleet capacity/priority coordination",
            "clean fallback to own Betas/Pups when no eligible specialist "
            "is registered or online",
            "Only the Lead Alpha routes to specialists, never Betas/Pups",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, section)

    def test_section_14_carries_provider_neutral_bootstrap_contract(self):
        section = self._section_slice()
        for needle in (
            "Bootstrap contract v1",
            "fresh init, shift rotation, failover/takeover or Pulse "
            "auto-resume",
            "provider-neutral bootstrap manifest",
            "(durable Beads, commitments, pending decisions, unread inbox "
            "count, critical role checklist)",
            "read AGENTS.md (provider equivalent), RULES.md, MEMORY.md "
            "before acting",
            "verify against the manifest",
            "cite Bead IDs inline",
            "surface CEO decisions via #den with stable "
            "commitment_id/card_key",
            "never end a headless turn with a dangling background task",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, section)

    def test_section_14_carries_safe_handoff_and_roster_hygiene(self):
        section = self._section_slice()
        for needle in (
            "preserve role/seat boundaries on handoff",
            "verify live roster/pack seats, not an assumed provider or persona",
            "sync standing-rule changes across all providers via "
            "`sync-skills.py --check`",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, section)

    def test_section_14_has_zero_private_persona_or_local_path_leaks(self):
        section = self._section_slice()
        # No Windows drive-letter roots. The lookbehind rejects a preceding
        # letter/digit so URL schemes (``http://``, ``file:///``) never match.
        self.assertIsNone(
            re.search(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]", section),
            "section 14 must not hardcode a local drive path",
        )
        # No user-specific Unix home paths.
        self.assertIsNone(
            re.search(r"/(?:home|Users)/[A-Za-z0-9._-]+", section),
            "section 14 must not hardcode a local home path",
        )
        # No private persona names (word-bounded, case-insensitive).
        for name in self._PRIVATE_NAMES:
            pattern = re.compile(r"\b" + re.escape(name) + r"\b", re.IGNORECASE)
            self.assertIsNone(
                pattern.search(section),
                "section 14 must not carry a private persona name",
            )

    def test_whole_template_never_carries_private_persona_names(self):
        for name in self._PRIVATE_NAMES:
            pattern = re.compile(r"\b" + re.escape(name) + r"\b", re.IGNORECASE)
            self.assertIsNone(
                pattern.search(self.text),
                "the standing-rules template must stay persona-neutral",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)