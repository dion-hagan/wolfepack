"""Hermetic contract tests for wp-kzl.5 — Mobile Companion M4: App Store
Privacy Manifest, Privacy Disclosures & TestFlight/App Store Readiness Playbook.

This bead is **documentation + manifest only**: no Swift, no production code, no
paid accounts, no committed secrets. The tests lock the three artifacts the bead
promises so a later release PR cannot silently drift from the reviewed privacy
posture:

1. ``packages/mobile/PrivacyInfo.xcprivacy`` — a valid Apple XML property list
   that parses with stdlib ``plistlib``, declares ``NSPrivacyTracking = false``,
   empty tracking domains and empty collected-data types (local-first companion,
   zero server-side collection), and accurate required-reason API entries for
   UserDefaults (``CA92.1``) and FileTimestamp (``C617.1``).
2. ``docs/mobile/privacy-policy.md`` — the user-facing policy: local-first
   architecture, pairing & cryptographic identity, token lifetimes, read-only
   default + 24h Operator scope, Tier-3 permanently forbidden, notifications
   default-off, Guideline 5.1.1(v) self-service device unlink, zero-IAP payment
   posture, and the security-disclosure contact.
3. ``docs/mobile/testflight-appstore-playbook.md`` — the release playbook: CEO
   gates G2/G4, CI-only secret injection, the App Store Review compliance matrix
   (2.1 reviewer walkthrough, 3.1.3(a)/(b) payments posture, 5.1.1(v) unlink,
   Local Network permission + Bonjour), TestFlight staged rollout, the
   incident/kill-switch/revoke-all runbook, and the pre-submission checklist.

Cross-artifact consistency is checked too: the policy's claims must match the
manifest's actual values, and both docs must cite the bead and agree on the
self-service revoke endpoint.

Hermetic by construction: this module reads four files from the repo and imports
nothing from the backend, so it needs no sandbox, no network and no server. It is
safe to run in any order alongside the rest of the suite.
"""

from __future__ import annotations

import pathlib
import plistlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

MANIFEST_PATH = ROOT / "packages" / "mobile" / "PrivacyInfo.xcprivacy"
POLICY_PATH = ROOT / "docs" / "mobile" / "privacy-policy.md"
PLAYBOOK_PATH = ROOT / "docs" / "mobile" / "testflight-appstore-playbook.md"

BEAD_ID = "wp-kzl.5"

# Apple required-reason API categories this manifest may declare, and the
# reason codes the bead specifies for each (verified against the implemented
# behaviour: own-container UserDefaults preferences, own-container file
# timestamps for offline-cache expiry).
EXPECTED_API_CATEGORIES = {
    "NSPrivacyAccessedAPICategoryUserDefaults": {"CA92.1"},
    "NSPrivacyAccessedAPICategoryFileTimestamp": {"C617.1"},
}

# Apple reason-code shape: four alphanumerics, a dot, then digits (e.g. CA92.1).
_REASON_CODE_RE = re.compile(r"^[A-Z0-9]{4}\.\d{1,2}$")

# Credential-shaped strings that must never land in a shipped doc (CLAUDE.md
# §18). File *names* (e.g. ``lan-devices.json``) and endpoint *paths* are
# documentation of the storage contract, not secrets, and are not listed here.
_SECRET_NEEDLES = (
    "C:\\Users\\",
    "/home/",
    "sk-ant-",
    "sk-proj-",
    "ghp_",
    "gho_",
    "github_pat_",
    "xoxb-",
    "AIza",
    "AKIA",
    "-----BEGIN",
)

_SECRET_PATTERNS = (
    # PEM private-key blocks of any kind.
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # Provider token shapes (OpenAI/Anthropic/GitHub/Slack/Google style).
    re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghu|ghs|ghr|github_pat|xox[baprs]|AIza)[-_][A-Za-z0-9_-]{16,}\b"),
    # AWS access-key ids.
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # Quoted secret assignments: password = "..." / api_key: '...'.
    re.compile(
        r"(?i)\b(?:password|passwd|api[_-]?key|secret[_-]?key|access[_-]?token|"
        r"private[_-]?key|client[_-]?secret)\b\s*[:=]\s*[\"'][^\"'\n]{6,}[\"']"
    ),
    # Long lowercase hex runs (32+ chars) — key material shape.
    re.compile(r"\b[0-9a-f]{32,}\b"),
)


def _read_text(path: pathlib.Path) -> str:
    """Read a repo artifact as UTF-8, asserting the file exists first."""
    if not path.is_file():
        raise AssertionError(f"missing artifact: {path}")
    return path.read_text(encoding="utf-8")


def _read_bytes(path: pathlib.Path) -> bytes:
    if not path.is_file():
        raise AssertionError(f"missing artifact: {path}")
    return path.read_bytes()


def _strip_emphasis(text: str) -> str:
    """Drop Markdown emphasis markers so prose assertions survive ``**bold**``.

    A doc that writes ``**permanently forbidden**`` still *says* "permanently
    forbidden"; the reader sees the emphasis, not the asterisks.
    """
    return text.replace("**", "").replace("`", "")


def _assert_clean_of_secrets(test: unittest.TestCase, path: pathlib.Path, text: str) -> None:
    for needle in _SECRET_NEEDLES:
        test.assertNotIn(
            needle, text,
            f"{path.name} must not embed {needle!r} (CLAUDE.md §18: no secrets, no private paths)",
        )
    for pattern in _SECRET_PATTERNS:
        match = pattern.search(text)
        test.assertIsNone(
            match,
            f"{path.name} must not embed credential-shaped text matching {pattern.pattern!r}",
        )


class _DocArtifactMixin:
    """Shared hygiene assertions for both markdown deliverables."""

    path: pathlib.Path

    def test_exists_and_is_non_trivial(self):
        self.assertTrue(self.path.is_file(), f"missing artifact: {self.path}")
        self.assertGreater(
            self.path.stat().st_size, 2000,
            f"{self.path.name} looks like a stub — the bead requires a real deliverable",
        )

    def test_is_utf8_without_bom(self):
        raw = _read_bytes(self.path)
        self.assertFalse(
            raw.startswith(b"\xef\xbb\xbf"),
            f"{self.path.name} must not carry a UTF-8 BOM",
        )
        raw.decode("utf-8")  # raises if not valid UTF-8

    def test_uses_lf_line_endings(self):
        raw = _read_bytes(self.path)
        self.assertNotIn(
            b"\r\n", raw,
            f"{self.path.name} must use LF line endings (.gitattributes: eol=lf)",
        )

    def test_has_no_trailing_whitespace_on_any_line(self):
        text = _read_text(self.path)
        offenders = [i for i, line in enumerate(text.split("\n"), 1) if line != line.rstrip()]
        self.assertEqual(offenders, [], f"trailing whitespace on lines {offenders[:12]}")

    def test_cites_its_bead(self):
        text = _read_text(self.path)
        self.assertIn(
            BEAD_ID, text,
            f"{self.path.name} must cite its Bead id ({BEAD_ID})",
        )

    def test_carries_no_secrets_or_private_paths(self):
        _assert_clean_of_secrets(self, self.path, _read_text(self.path))


# ---------------------------------------------------------------------------
# 1. The Apple privacy manifest
# ---------------------------------------------------------------------------


class TestPrivacyManifest(unittest.TestCase):
    """``packages/mobile/PrivacyInfo.xcprivacy`` must be a valid, honest manifest."""

    def test_manifest_exists_and_is_non_trivial(self):
        self.assertTrue(MANIFEST_PATH.is_file(), f"missing manifest: {MANIFEST_PATH}")
        self.assertGreater(MANIFEST_PATH.stat().st_size, 200)

    def test_is_utf8_without_bom_and_lf(self):
        raw = _read_bytes(MANIFEST_PATH)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "manifest must not carry a UTF-8 BOM")
        raw.decode("utf-8")  # raises if not valid UTF-8
        self.assertNotIn(b"\r\n", raw, "manifest must use LF line endings")

    def test_parses_cleanly_as_xml_plist_1_0(self):
        """stdlib ``plistlib.loads`` must accept it, and it must be the XML flavour."""
        raw = _read_bytes(MANIFEST_PATH)
        text = raw.decode("utf-8")
        self.assertIn("<!DOCTYPE plist", text, "manifest must be an Apple XML property list")
        self.assertIn('<plist version="1.0">', text, "manifest must declare plist version 1.0")
        data = plistlib.loads(raw)  # raises on malformed plist
        self.assertIsInstance(data, dict, "manifest root must be a dict")

    def test_tracking_declared_false(self):
        data = plistlib.loads(_read_bytes(MANIFEST_PATH))
        self.assertIn("NSPrivacyTracking", data)
        self.assertIs(
            data["NSPrivacyTracking"], False,
            "the companion must declare NSPrivacyTracking = false (zero tracking)",
        )

    def test_tracking_domains_empty(self):
        data = plistlib.loads(_read_bytes(MANIFEST_PATH))
        self.assertIn("NSPrivacyTrackingDomains", data)
        self.assertEqual(
            data["NSPrivacyTrackingDomains"], [],
            "no domains may receive tracking data",
        )

    def test_collected_data_types_empty(self):
        data = plistlib.loads(_read_bytes(MANIFEST_PATH))
        self.assertIn("NSPrivacyCollectedDataTypes", data)
        self.assertEqual(
            data["NSPrivacyCollectedDataTypes"], [],
            "local-first companion: zero data types collected on any server",
        )

    def test_accessed_api_types_structure(self):
        data = plistlib.loads(_read_bytes(MANIFEST_PATH))
        self.assertIn("NSPrivacyAccessedAPITypes", data)
        entries = data["NSPrivacyAccessedAPITypes"]
        self.assertIsInstance(entries, list)
        self.assertTrue(entries, "required-reason API declarations must not be empty")
        for entry in entries:
            self.assertIsInstance(entry, dict)
            self.assertIn("NSPrivacyAccessedAPIType", entry)
            self.assertIsInstance(entry["NSPrivacyAccessedAPIType"], str)
            self.assertIn("NSPrivacyAccessedAPITypeReasons", entry)
            reasons = entry["NSPrivacyAccessedAPITypeReasons"]
            self.assertIsInstance(reasons, list)
            self.assertTrue(reasons, f"category {entry['NSPrivacyAccessedAPIType']} needs reasons")
            for reason in reasons:
                self.assertIsInstance(reason, str)
                self.assertRegex(
                    reason, _REASON_CODE_RE,
                    f"reason {reason!r} is not an Apple required-reason code shape",
                )

    def test_declares_exactly_the_expected_categories(self):
        """No extra API categories may be declared — the manifest must stay minimal."""
        data = plistlib.loads(_read_bytes(MANIFEST_PATH))
        categories = {
            entry["NSPrivacyAccessedAPIType"]
            for entry in data["NSPrivacyAccessedAPITypes"]
        }
        self.assertEqual(
            categories, set(EXPECTED_API_CATEGORIES),
            "manifest must declare exactly UserDefaults + FileTimestamp required-reason entries",
        )

    def test_userdefaults_declares_ca92_1(self):
        data = plistlib.loads(_read_bytes(MANIFEST_PATH))
        by_category = {
            entry["NSPrivacyAccessedAPIType"]: set(entry["NSPrivacyAccessedAPITypeReasons"])
            for entry in data["NSPrivacyAccessedAPITypes"]
        }
        self.assertIn(
            "CA92.1", by_category["NSPrivacyAccessedAPICategoryUserDefaults"],
            "UserDefaults access must declare reason CA92.1 (same-app preferences only)",
        )

    def test_filetimestamp_declares_c617_1(self):
        data = plistlib.loads(_read_bytes(MANIFEST_PATH))
        by_category = {
            entry["NSPrivacyAccessedAPIType"]: set(entry["NSPrivacyAccessedAPITypeReasons"])
            for entry in data["NSPrivacyAccessedAPITypes"]
        }
        self.assertIn(
            "C617.1", by_category["NSPrivacyAccessedAPICategoryFileTimestamp"],
            "own-container file-timestamp access must declare reason C617.1",
        )

    def test_manifest_carries_no_secrets(self):
        _assert_clean_of_secrets(self, MANIFEST_PATH, _read_text(MANIFEST_PATH))


# ---------------------------------------------------------------------------
# 2. The user-facing privacy policy
# ---------------------------------------------------------------------------


class TestPrivacyPolicyDoc(_DocArtifactMixin, unittest.TestCase):
    path = POLICY_PATH

    def _plain(self) -> str:
        return _strip_emphasis(_read_text(POLICY_PATH))

    # --- Local-first architecture -----------------------------------------

    def test_covers_local_first_architecture(self):
        text = self._plain().lower()
        self.assertIn("local-first", text, "policy must state the local-first architecture")
        self.assertIn(
            "zero central relay", text.lower(),
            "policy must state WolfePack operates zero central relay/analytics servers",
        )
        # Data residency: workstation + device, never a WolfePack server.
        for needle in ("~/.wolfepack", "Keychain", "Secure Enclave"):
            self.assertIn(needle, self._plain(), f"policy must describe where data lives: {needle!r}")

    def test_covers_zero_collection_and_tracking(self):
        plain = self._plain()
        low = plain.lower()
        self.assertIn("NSPrivacyTracking", plain, "policy must reference the privacy manifest")
        self.assertIn("Data Not Collected", plain, "labels must read Data Not Collected")
        self.assertIn("no analytics", low, "policy must state there is no analytics")
        self.assertIn("we do not collect your data", low, "policy must lead with zero collection")

    # --- Pairing & cryptographic identity -----------------------------------

    def test_covers_pairing_and_crypto_identity(self):
        plain = self._plain()
        for needle in ("Ed25519", "SAS", "Secure Enclave", "60-second", "256-bit"):
            self.assertIn(needle, plain, f"policy must cover pairing detail: {needle!r}")

    def test_covers_token_lifetimes(self):
        low = self._plain().lower()
        self.assertIn("15 minutes", low, "session token lifetime must be documented")
        self.assertIn("30-day sliding", low, "refresh token sliding TTL must be documented")
        self.assertIn("90-day absolute", low, "refresh token absolute cap must be documented")

    def test_covers_scope_model(self):
        plain = self._plain()
        low = plain.lower()
        self.assertIn("read-only", low, "read-only must be the documented default scope")
        self.assertIn("Operator", plain, "the optional Operator scope must be documented")
        self.assertIn("24 h", low, "Operator scope must be time-boxed to 24h max")

    def test_covers_tier3_permanently_forbidden(self):
        plain = self._plain()
        self.assertIn("Tier-3", plain, "policy must name Tier-3")
        self.assertIn(
            "permanently forbidden", plain.lower(),
            "Tier-3 actions must be documented as permanently forbidden on mobile",
        )
        self.assertIn(
            "mobile_tier3_forbidden", plain,
            "policy must cite the structural refusal code",
        )

    # --- Notifications -------------------------------------------------------

    def test_covers_notification_defaults(self):
        low = self._plain().lower()
        self.assertIn("opt-in", low, "notifications must be documented as opt-in")
        self.assertIn("default off", low, "notifications must default to off")

    # --- Guideline 5.1.1(v): device unlink & deletion ------------------------

    def test_covers_guideline_5_1_1_v_device_unlink(self):
        plain = self._plain()
        self.assertIn("5.1.1(v)", plain, "policy must cite Guideline 5.1.1(v)")
        self.assertIn(
            "/api/mobile/me/revoke", plain,
            "in-app self-service unlink endpoint must be documented",
        )
        self.assertIn("Unlink this device", plain, "in-app unlink affordance must be documented")
        # Workstation-side paths: single-device revoke + emergency revoke-all.
        low = plain.lower()
        self.assertIn("revoke-all", low, "emergency revoke-all must be documented")
        self.assertIn(
            "no accounts", low,
            "the no-accounts posture (why deletion is trivial) must be stated",
        )

    # --- Payments posture -----------------------------------------------------

    def test_covers_zero_iap_payment_posture(self):
        low = self._plain().lower()
        self.assertIn("in-app purchases", low, "policy must state the IAP posture")
        self.assertIn("paywall", low, "policy must state there are no paywalls")
        self.assertIn("free", low, "the companion must be documented as free")

    # --- Support & security disclosure -----------------------------------------

    def test_covers_support_and_security_contact(self):
        plain = self._plain()
        self.assertIn("security@wolfepack.dev", plain, "security disclosure address required")
        self.assertIn("GitHub Security Advisories", plain, "GitHub advisories channel required")


# ---------------------------------------------------------------------------
# 3. The TestFlight / App Store readiness playbook
# ---------------------------------------------------------------------------


class TestPlaybookDoc(_DocArtifactMixin, unittest.TestCase):
    path = PLAYBOOK_PATH

    def _plain(self) -> str:
        return _strip_emphasis(_read_text(PLAYBOOK_PATH))

    # --- CEO gates -------------------------------------------------------------

    def test_covers_ceo_gates_g2_and_g4(self):
        plain = self._plain()
        self.assertIn("G2", plain, "playbook must name gate G2")
        self.assertIn("G4", plain, "playbook must name gate G4")
        self.assertIn("Apple Developer", plain, "G2 must be the Apple Developer Program gate")
        low = plain.lower()
        self.assertIn("ops", low, "spend gates must be filed as ops beads")

    def test_covers_ci_only_secret_injection(self):
        plain = self._plain()
        low = plain.lower()
        self.assertIn("never committed", low, "secrets must never be committed")
        self.assertIn("secrets.", plain, "CI secret references (secrets.NAME) must be shown")
        self.assertIn("App Store Connect", plain, "App Store Connect keys must be covered")
        self.assertIn("signing", low, "signing certificates must be covered")

    # --- Review guidelines compliance matrix -------------------------------------

    def test_covers_guideline_2_1_reviewer_walkthrough(self):
        plain = self._plain()
        self.assertIn("2.1", plain, "Guideline 2.1 must be in the compliance matrix")
        low = plain.lower()
        self.assertIn("walkthrough", low, "reviewer walkthrough mode must be documented")
        self.assertIn("demo", low, "demo/local-server review instructions must be documented")
        self.assertIn("--demo-data", plain, "the demo-data flag must be cited in review notes")

    def test_covers_guideline_3_1_3_payment_posture(self):
        plain = self._plain()
        self.assertIn("3.1.3(a)", plain, "Guideline 3.1.3(a) must be in the matrix")
        self.assertIn("3.1.3(b)", plain, "Guideline 3.1.3(b) must be in the matrix")
        low = plain.lower()
        self.assertIn("zero in-app purchases", low, "the zero-IAP posture must be stated")
        self.assertIn("iap-free", low, "the IAP-free shipping rule must be stated")

    def test_covers_guideline_5_1_1_v_unlink(self):
        plain = self._plain()
        self.assertIn("5.1.1(v)", plain, "Guideline 5.1.1(v) must be in the matrix")
        self.assertIn("/api/mobile/me/revoke", plain, "self-service unlink endpoint must match the policy")

    def test_covers_local_network_permission_and_bonjour(self):
        plain = self._plain()
        self.assertIn(
            "NSLocalNetworkUsageDescription", plain,
            "the Local Network purpose string must be documented",
        )
        self.assertIn("_wolfeden._tcp", plain, "the Bonjour service type must be documented")
        self.assertIn("NSBonjourServices", plain, "the Bonjour services key must be documented")

    def test_covers_local_first_and_zero_tracking_posture(self):
        plain = self._plain()
        low = plain.lower()
        self.assertIn("local-first", low, "playbook must restate the local-first posture")
        self.assertIn("NSPrivacyTracking", plain, "playbook must reference the privacy manifest")
        self.assertIn("Data Not Collected", plain, "privacy labels must be Data Not Collected")
        self.assertIn("Tier-3", plain, "Tier-3 forbearance must survive into the playbook")

    # --- TestFlight staged rollout ----------------------------------------------

    def test_covers_testflight_staged_rollout(self):
        plain = self._plain()
        self.assertIn("Internal Alpha", plain, "stage 1 must be Internal Alpha")
        self.assertIn("External Beta", plain, "stage 2 must be External Beta")
        self.assertIn("phased release", plain.lower(), "GA must use phased release")

    # --- Incident / kill-switch / revoke-all runbook -----------------------------

    def test_covers_incident_and_revoke_runbook(self):
        low = self._plain().lower()
        self.assertIn("incident", low, "incident runbook required")
        self.assertIn("kill-switch", low, "kill-switch runbook required")
        self.assertIn("revoke-all", low, "revoke-all runbook required")
        self.assertIn("lost", low, "lost/stolen-phone handling must be covered")

    # --- Pre-submission checklist --------------------------------------------------

    def test_covers_pre_submission_checklist(self):
        plain = self._plain()
        self.assertIn("Pre-submission", plain, "a pre-submission checklist section is required")
        low = plain.lower()
        self.assertIn("checklist", low)
        self.assertIn("grep", low, "the secrets grep must be part of the checklist")
        self.assertIn("port scan", low, "zero-exposure port-scan evidence must be on the checklist")


# ---------------------------------------------------------------------------
# 4. Cross-artifact consistency
# ---------------------------------------------------------------------------


class TestCrossArtifactConsistency(unittest.TestCase):
    """The three artifacts must agree — no doc may promise what the manifest denies."""

    def setUp(self):
        self.manifest = plistlib.loads(_read_bytes(MANIFEST_PATH))
        self.policy = _strip_emphasis(_read_text(POLICY_PATH))
        self.playbook = _strip_emphasis(_read_text(PLAYBOOK_PATH))

    def test_all_docs_cite_the_same_bead(self):
        for name, text in (
            ("privacy-policy.md", self.policy),
            ("testflight-appstore-playbook.md", self.playbook),
        ):
            self.assertIn(BEAD_ID, text, f"{name} must cite {BEAD_ID}")

    def test_policy_claims_match_manifest_values(self):
        # Tracking posture.
        self.assertIs(self.manifest["NSPrivacyTracking"], False)
        self.assertIn("NSPrivacyTracking", self.policy)
        self.assertIn("Data Not Collected", self.policy)
        # Required-reason codes cited by the policy exist in the manifest.
        categories = {
            entry["NSPrivacyAccessedAPIType"]: entry["NSPrivacyAccessedAPITypeReasons"]
            for entry in self.manifest["NSPrivacyAccessedAPITypes"]
        }
        self.assertIn("CA92.1", self.policy, "policy must cite the UserDefaults reason code")
        self.assertIn("C617.1", self.policy, "policy must cite the FileTimestamp reason code")
        self.assertIn("CA92.1", categories["NSPrivacyAccessedAPICategoryUserDefaults"])
        self.assertIn("C617.1", categories["NSPrivacyAccessedAPICategoryFileTimestamp"])
        # Empty collection claims.
        self.assertEqual(self.manifest["NSPrivacyTrackingDomains"], [])
        self.assertEqual(self.manifest["NSPrivacyCollectedDataTypes"], [])

    def test_revoke_endpoint_agrees_across_docs(self):
        endpoint = "/api/mobile/me/revoke"
        self.assertIn(endpoint, self.policy, "policy must document the self-service unlink endpoint")
        self.assertIn(endpoint, self.playbook, "playbook must reference the same endpoint")

    def test_zero_iap_posture_agrees_across_docs(self):
        for name, text in (("policy", self.policy), ("playbook", self.playbook)):
            low = text.lower()
            self.assertIn("in-app purchase", low, f"{name} must state the IAP posture")

    def test_tier3_forbidden_agrees_across_docs(self):
        for name, text in (("policy", self.policy), ("playbook", self.playbook)):
            self.assertIn("Tier-3", text, f"{name} must name Tier-3")
            self.assertIn("forbidden", text.lower(), f"{name} must state Tier-3 is forbidden")


if __name__ == "__main__":
    unittest.main(verbosity=2)