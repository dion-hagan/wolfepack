"""Hermetic contract tests for wp-kzl.4 — WolfeDen Mobile Companion M3
Phase-1 design package (UX mockup deck + authenticated pairing/relay RFC +
CEO action-card prep).

This bead is **design-only**: no production UI or backend code is written.
The tests therefore lock the *artifacts* the bead promises, so a later
implementation PR cannot silently drift from the reviewed design:

1. ``docs/specs/mobile-companion-m3-ux-and-relay.md`` exists, is UTF-8/LF,
   carries no secrets or private machine paths, and covers every required
   section — architecture + zero-public-local-API threat model, the pairing
   protocol, the Tier 1/2/3 scoped permission matrix, offline queue + SSE
   reconnect, the iPad/iOS viewport + accessibility spec, and the CEO
   decisions D-1..D-3.
2. ``docs/mockups/mobile-companion-m3.html`` exists, is UTF-8/LF, makes
   **zero external requests** (no CDN, no remote fonts/scripts/images),
   supports both dark and light theme tokens, and renders all four key
   screens across the iPhone / iPad / Desktop viewports.
3. The RFC and the mockup agree on the load-bearing vocabulary (tier names,
   SAS, Last-Event-ID, revoke, stale) so the deck cannot illustrate a design
   the spec does not describe.

Hermetic by construction: this module reads two files from the repo and
imports nothing from the backend, so it needs no sandbox, no network and no
server. It is safe to run in any order alongside the rest of the suite.
"""

from __future__ import annotations

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

SPEC_PATH = ROOT / "docs" / "specs" / "mobile-companion-m3-ux-and-relay.md"
MOCKUP_PATH = ROOT / "docs" / "mockups" / "mobile-companion-m3.html"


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

    A spec that writes ``**never** silently auto-approved`` still *says*
    "never silently auto-approved"; the reader sees the emphasis, not the
    asterisks. Assertions about prose should behave the same way.
    """
    return text.replace("**", "").replace("`", "")


class _ArtifactMixin:
    """Shared hygiene assertions for both deliverables."""

    path: pathlib.Path

    def test_exists_and_is_non_trivial(self):
        self.assertTrue(self.path.is_file(), f"missing artifact: {self.path}")
        self.assertGreater(
            self.path.stat().st_size, 2000,
            f"{self.path.name} looks like a stub — the bead requires a real deliverable",
        )

    def test_is_utf8_without_bom(self):
        raw = _read_bytes(self.path)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"),
                         f"{self.path.name} must not carry a UTF-8 BOM")
        raw.decode("utf-8")  # raises if not valid UTF-8

    def test_uses_lf_line_endings(self):
        raw = _read_bytes(self.path)
        self.assertNotIn(b"\r\n", raw,
                         f"{self.path.name} must use LF line endings (.gitattributes: eol=lf)")

    def test_has_no_trailing_whitespace_on_any_line(self):
        text = _read_text(self.path)
        offenders = [i for i, line in enumerate(text.split("\n"), 1) if line != line.rstrip()]
        self.assertEqual(offenders, [], f"trailing whitespace on lines {offenders[:12]}")

    def test_carries_no_secrets_or_private_paths(self):
        text = _read_text(self.path)
        # Credential-shaped strings and private machine paths that must never
        # land in a repo. Note: citing a *token file name* (e.g.
        # ``lan-hub-token.json``) is documentation of the existing storage
        # contract, not a secret, so file names are deliberately not listed.
        needles = (
            "C:\\Users\\",
            "/home/",
            "sk-ant-",
            "ghp_",
            "AKIA",
            "-----BEGIN",
        )
        for needle in needles:
            self.assertNotIn(
                needle, text,
                f"{self.path.name} must not embed {needle!r} (CLAUDE.md §18: no secrets, no private paths)",
            )

    def test_names_the_bead(self):
        text = _read_text(self.path)
        self.assertIn("wp-kzl.4", text, f"{self.path.name} must cite its Bead id")


# ---------------------------------------------------------------------------
# 1. The RFC / spec document
# ---------------------------------------------------------------------------


class TestSpecDoc(_ArtifactMixin, unittest.TestCase):
    path = SPEC_PATH

    def test_names_the_milestone_and_epic(self):
        text = _read_text(SPEC_PATH)
        for needle in ("wp-kzl", "brg_ce041f3d55", "M3"):
            self.assertIn(needle, text, f"spec must reference {needle!r}")

    def test_declares_itself_phase_one_design_only(self):
        """The bead is explicit: no production UI implementation yet."""
        text = _read_text(SPEC_PATH).lower()
        self.assertIn("no production ui", text)
        self.assertIn("action-card", text)

    # --- Section 1: architecture + zero-public-local-API threat model ------

    def test_covers_zero_public_local_api(self):
        text = _read_text(SPEC_PATH)
        for needle in (
            "Zero-Public-Local-API",
            "127.0.0.1",
            "outbound",
            "mDNS",
            "Tailscale",
            "relay",
            "inbound port",
        ):
            self.assertIn(needle, text, f"spec must cover zero-public-local-API: {needle!r}")

    def test_covers_threat_model_with_enumerated_adversaries(self):
        text = _read_text(SPEC_PATH)
        for needle in ("Threat model", "Adversar"):
            self.assertIn(needle, text, f"spec must contain a threat model: {needle!r}")
        # T1..T8 adversary rows.
        for tid in ("T1", "T4", "T5", "T7"):
            self.assertIn(tid, text, f"spec must enumerate adversary {tid}")

    def test_lists_checkable_zero_exposure_claims(self):
        text = _read_text(SPEC_PATH)
        for needle in ("LAN Hub stays opt-in", "port-scan", "_EXEMPT_GET_PATHS",
                       "no new listener"):
            self.assertIn(needle, text, f"spec must state a verifiable zero-exposure claim: {needle!r}")

    def test_relay_payload_framing_is_specified(self):
        text = _read_text(SPEC_PATH)
        for needle in ("signed envelopes", "HKDF", "seq", "nonce", "mac"):
            self.assertIn(needle, text, f"spec must specify relay framing: {needle!r}")

    # --- Section 2: pairing protocol --------------------------------------

    def test_covers_pairing_protocol_end_to_end(self):
        text = _read_text(SPEC_PATH)
        for needle in (
            "60",
            "SAS",
            "QR",
            "Ed25519",
            "Secure Enclave",
            "Keychain",
            "single-use",
            "audit",
        ):
            self.assertIn(needle, text, f"spec must cover pairing: {needle!r}")

    def test_pairing_challenge_is_short_lived_and_single_use(self):
        text = _read_text(SPEC_PATH)
        self.assertIn("60 seconds", text)
        self.assertIn("Single use", text)

    def test_covers_device_inventory_and_revoke(self):
        text = _read_text(SPEC_PATH)
        for needle in ("device inventory", "Revoke", "type-to-confirm",
                       "lan_devices.py", "epoch"):
            self.assertIn(needle, text, f"spec must cover device revoke: {needle!r}")

    def test_covers_token_expiry_and_rotation(self):
        text = _read_text(SPEC_PATH)
        for needle in ("TTL", "Rotated on every use", "sliding", "re-pair"):
            self.assertIn(needle, text, f"spec must cover expiry/rotation: {needle!r}")

    # --- Section 3: scoped permission matrix ------------------------------

    def test_covers_three_tier_permission_matrix(self):
        text = _read_text(SPEC_PATH)
        for needle in ("Tier 1", "Tier 2", "Tier 3"):
            self.assertIn(needle, text, f"spec must define {needle}")

    def test_tier1_is_the_default_on_first_pair(self):
        text = _read_text(SPEC_PATH)
        self.assertIn("default on first pair", text)

    def test_tier2_is_explicit_per_device_opt_in(self):
        text = _read_text(SPEC_PATH)
        self.assertIn("opt-in, per device", text)

    def test_tier3_is_never_delegable_to_a_device(self):
        text = _strip_emphasis(_read_text(SPEC_PATH))
        self.assertIn("never device-delegable", text)
        self.assertIn("never silently auto-approved", text,
                      "spec must state the stale-token rule for Tier 3")
        for needle in ("Secrets", "Destructive deletes", "Engine swap", "Billing"):
            self.assertIn(needle, text, f"Tier 3 must enumerate {needle!r}")

    def test_tier1_read_surfaces_are_enumerated(self):
        text = _read_text(SPEC_PATH)
        for needle in (
            "Pack health",
            "Beads board",
            "SSE",
            "Visual Output Inbox",
            "Pulse",
        ):
            self.assertIn(needle, text, f"Tier 1 must enumerate {needle!r}")

    # --- Section 4: offline / SSE / push ----------------------------------

    def test_covers_offline_queue_and_sse_reconnect(self):
        text = _read_text(SPEC_PATH)
        for needle in (
            "Last-Event-ID",
            "resync",
            "backoff",
            "jitter",
            "read-only cache",
            "stale",
        ):
            self.assertIn(needle, text, f"spec must cover offline/reconnect: {needle!r}")

    def test_tier3_is_never_queued_offline(self):
        text = _read_text(SPEC_PATH)
        self.assertIn("Never queued", text)

    def test_covers_push_notifications_with_an_allow_list(self):
        text = _read_text(SPEC_PATH)
        for needle in ("APNs", "Web Push", "opt-in", "default off"):
            self.assertIn(needle, text, f"spec must cover push: {needle!r}")

    def test_pins_the_contract_version(self):
        text = _read_text(SPEC_PATH)
        for needle in ("coreVersion", "events.schema", "1.1.0"):
            self.assertIn(needle, text, f"spec must pin the versioned contract: {needle!r}")

    # --- Section 5: viewport + accessibility ------------------------------

    def test_covers_required_viewports(self):
        text = _read_text(SPEC_PATH)
        for needle in ("390 × 844", "1024 × 768", "768 × 1024"):
            self.assertIn(needle, text, f"spec must cover viewport {needle!r}")

    def test_covers_ios_accessibility_requirements(self):
        text = _read_text(SPEC_PATH)
        for needle in (
            "44px",
            "Dynamic Type",
            "safe-area",
            "WCAG AA",
            "prefers-reduced-motion",
            "VoiceOver",
        ):
            self.assertIn(needle, text, f"spec must cover a11y: {needle!r}")

    def test_commits_to_the_zero_dom_loss_contract(self):
        text = _read_text(SPEC_PATH)
        self.assertIn("Zero-DOM-loss", text)

    def test_theme_contract_is_token_only(self):
        text = _read_text(SPEC_PATH)
        self.assertIn("No hardcoded hex", text)

    # --- Section 6: phased plan + CEO decisions ---------------------------

    def test_files_the_three_follow_on_beads(self):
        text = _read_text(SPEC_PATH)
        for needle in ("M3-A", "M3-B", "M3-C"):
            self.assertIn(needle, text, f"spec must define follow-on Bead {needle}")

    def test_carries_ceo_decisions_d1_d2_d3(self):
        text = _read_text(SPEC_PATH)
        for needle in ("D-1", "D-2", "D-3"):
            self.assertIn(needle, text, f"spec must carry CEO decision {needle}")

    def test_each_decision_has_a_stated_recommendation(self):
        text = _read_text(SPEC_PATH)
        self.assertGreaterEqual(
            text.count("Recommendation:"), 3,
            "each of D-1..D-3 must carry an explicit recommendation",
        )

    def test_decision_d1_compares_the_three_access_paths(self):
        text = _read_text(SPEC_PATH)
        for needle in ("Direct LAN", "Tailscale", "relay"):
            self.assertIn(needle, text)

    def test_records_the_spend_gates(self):
        text = _read_text(SPEC_PATH)
        for needle in ("G2", "G3", "G4"):
            self.assertIn(needle, text, f"spec must record spend gate {needle}")

    def test_has_an_m3_risk_register(self):
        text = _read_text(SPEC_PATH)
        for needle in ("M1", "M4", "M7"):
            self.assertIn(needle, text, f"risk register must include {needle}")

    def test_references_the_predecessor_rfc_and_real_code(self):
        text = _read_text(SPEC_PATH)
        for needle in (
            "desktop-packaging-and-mobile-companion-rfc.md",
            "lan_hub.py",
            "permissions.py",
            "core-contracts.json",
            "responsive-shell.css",
            "impact-confirm.css",
        ):
            self.assertIn(needle, text, f"spec must cite the real convention {needle!r}")

    def test_monolith_freeze_is_acknowledged(self):
        text = _read_text(SPEC_PATH)
        self.assertIn("Monolith Freeze", text)
        self.assertIn("check-monolith-freeze.py", text)


# ---------------------------------------------------------------------------
# 2. The mockup deck
# ---------------------------------------------------------------------------

# Any of these in a src/href/@import means the deck reaches off-host.
_EXTERNAL_MARKERS = (
    "https://cdn",
    "http://cdn",
    "//cdn.",
    "fonts.googleapis",
    "fonts.gstatic",
    "cdnjs",
    "unpkg.com",
    "jsdelivr",
    "ajax.googleapis",
)


class TestMockupDeck(_ArtifactMixin, unittest.TestCase):
    path = MOCKUP_PATH

    def test_names_the_bead_and_epic(self):
        text = _read_text(MOCKUP_PATH)
        for needle in ("wp-kzl.4", "brg_ce041f3d55"):
            self.assertIn(needle, text, f"mockup must cite {needle!r}")

    def test_is_a_complete_standalone_html_document(self):
        text = _read_text(MOCKUP_PATH)
        self.assertTrue(text.lstrip().lower().startswith("<!doctype html"))
        self.assertIn("<html", text)
        self.assertIn("</html>", text)
        self.assertIn('<meta charset="utf-8">', text.lower())
        self.assertIn('name="viewport"', text)

    # --- Zero external resources ------------------------------------------

    def test_makes_no_external_requests(self):
        text = _read_text(MOCKUP_PATH)
        for marker in _EXTERNAL_MARKERS:
            self.assertNotIn(
                marker, text.lower(),
                f"mockup must make zero external requests — found {marker!r}",
            )

    def test_has_no_remote_src_or_href(self):
        """Belt and braces: no src/href may point at a scheme or a bare host."""
        text = _read_text(MOCKUP_PATH)
        attrs = re.findall(r'(?:src|href)\s*=\s*"([^"]*)"', text, flags=re.IGNORECASE)
        remote = [
            a for a in attrs
            if re.match(r"^(?:https?:)?//", a.strip(), flags=re.IGNORECASE)
        ]
        self.assertEqual(remote, [], f"mockup must not reference remote resources: {remote}")

    def test_has_no_at_import_or_url_fetch(self):
        text = _read_text(MOCKUP_PATH)
        self.assertNotIn("@import", text)
        self.assertNotIn("fetch(", text)
        self.assertNotIn("XMLHttpRequest", text)

    def test_has_no_remote_font_family(self):
        text = _read_text(MOCKUP_PATH)
        # System font stack only; the contract mirrors --font-sans.
        self.assertIn("-apple-system", text)
        self.assertNotIn("font-family: url", text)

    # --- Theme support -----------------------------------------------------

    def test_supports_dark_and_light_theme_toggle(self):
        text = _read_text(MOCKUP_PATH)
        self.assertIn('data-theme="dark"', text)
        self.assertIn(':root[data-theme="light"]', text)

    def test_uses_the_wolfeden_token_names(self):
        text = _read_text(MOCKUP_PATH)
        for token in (
            "--bg",
            "--sidebar",
            "--surface",
            "--border",
            "--border-strong",
            "--text",
            "--muted",
            "--dim",
            "--accent",
            "--ok",
            "--warn",
            "--danger",
        ):
            self.assertIn(token + ":", text, f"mockup must define token {token}")

    def test_theme_toggle_is_wired(self):
        text = _read_text(MOCKUP_PATH)
        self.assertIn("data-theme", text)
        self.assertIn("setAttribute", text)

    # --- Required screens --------------------------------------------------

    def test_renders_all_four_key_screens(self):
        text = _read_text(MOCKUP_PATH)
        for anchor in ('id="screen-a"', 'id="screen-b"', 'id="screen-c"', 'id="screen-d"'):
            self.assertIn(anchor, text, f"mockup must render {anchor}")

    def test_screen_a_is_the_pairing_handshake(self):
        text = _read_text(MOCKUP_PATH)
        for needle in ("Pair", "SAS", "7K2M", "Regenerate", "expires", "Revoke"):
            self.assertIn(needle, text, f"pairing screen must show {needle!r}")
        self.assertIn("device", text.lower())

    def test_screen_a_shows_the_scope_selector_and_tier_ladder(self):
        text = _read_text(MOCKUP_PATH)
        self.assertIn("Device scope for this pairing", text)
        self.assertIn("Read-only", text)
        self.assertIn("Scoped Operator", text)
        self.assertIn("Tier 3", text)

    def test_screen_b_is_scoped_approvals_and_pack_health(self):
        text = _read_text(MOCKUP_PATH)
        for needle in ("Pack Health", "Approvals", "Approve", "Deny", "Cockpit health"):
            self.assertIn(needle, text, f"approvals screen must show {needle!r}")

    def test_screen_b_shows_tier3_as_a_hardware_gated_lock(self):
        text = _read_text(MOCKUP_PATH)
        self.assertIn("locked-row", text)
        self.assertIn("🔒", text)
        self.assertIn("Tier 3", text)

    def test_screen_c_is_ipad_split_view_with_keyboard_shortcuts(self):
        text = _read_text(MOCKUP_PATH)
        for needle in ("split-view", "kbbar", "kbd", "⌘K", "Action cards"):
            self.assertIn(needle, text, f"iPad screen must show {needle!r}")
        self.assertIn("768", text)
        self.assertIn("1024", text)

    def test_screen_d_is_offline_reconnect_and_stale_state(self):
        text = _read_text(MOCKUP_PATH)
        for needle in (
            "offline",
            "reconnect",
            "Retry",
            "Queued",
            "cached data",
            "Last-Event-ID",
        ):
            self.assertIn(needle, text, f"offline screen must show {needle!r}")

    def test_tier3_offline_action_is_dropped_not_queued(self):
        text = _read_text(MOCKUP_PATH)
        self.assertIn("dropped, never queued", text)

    # --- Viewports ---------------------------------------------------------

    def test_renders_iphone_ipad_and_desktop_frames(self):
        text = _read_text(MOCKUP_PATH)
        for needle in ("390", "1024", "768", "iPad", "iPhone", "Desktop"):
            self.assertIn(needle, text, f"mockup must render {needle!r}")

    def test_touch_targets_are_at_least_44px(self):
        text = _read_text(MOCKUP_PATH)
        # .btn / .btab / .rail-item / .seg-btn are the interactive primitives.
        self.assertIn("min-height: 44px", text)
        self.assertGreaterEqual(
            text.count("min-height: 44px"), 3,
            "the deck's interactive primitives must all clear the 44px iOS minimum",
        )

    def test_supports_safe_area_insets(self):
        text = _read_text(MOCKUP_PATH)
        self.assertIn("env(safe-area-inset-bottom", text)

    def test_honours_reduced_motion(self):
        text = _read_text(MOCKUP_PATH)
        self.assertIn("prefers-reduced-motion", text)

    def test_labels_sample_data(self):
        text = _read_text(MOCKUP_PATH).lower()
        self.assertIn("sample data", text)

    def test_declares_itself_a_mockup_not_a_prototype(self):
        text = _read_text(MOCKUP_PATH).lower()
        self.assertIn("mockup, not a prototype", text)


# ---------------------------------------------------------------------------
# 3. Spec <-> mockup vocabulary agreement
# ---------------------------------------------------------------------------


class TestSpecAndMockupAgree(unittest.TestCase):
    """The deck must not illustrate a design the spec does not describe."""

    @classmethod
    def setUpClass(cls):
        cls.spec = _read_text(SPEC_PATH)
        cls.mockup = _read_text(MOCKUP_PATH)

    def test_shared_load_bearing_vocabulary(self):
        for needle in ("SAS", "Tier 1", "Tier 2", "Tier 3", "Last-Event-ID", "Revoke"):
            self.assertIn(needle, self.spec, f"spec is missing {needle!r}")
            self.assertIn(needle, self.mockup, f"mockup is missing {needle!r}")

    def test_shared_ceo_decision_ids(self):
        for needle in ("D-1", "D-2", "D-3"):
            self.assertIn(needle, self.spec)
            self.assertIn(needle, self.mockup)

    def test_shared_viewport_numbers(self):
        for needle in ("390", "1024", "768"):
            self.assertIn(needle, self.spec)
            self.assertIn(needle, self.mockup)

    def test_mockup_does_not_promise_a_tier3_mobile_action(self):
        """A Tier-3 capability must never render as an enabled control."""
        # Every Tier-3 mention in the deck lives inside a locked row or an
        # explicitly disabled option.
        self.assertIn("is-disabled", self.mockup)
        self.assertIn("locked-row", self.mockup)


if __name__ == "__main__":
    unittest.main()
