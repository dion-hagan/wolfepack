"""Hermetic tests for provider-agnostic defaults (wp-4y0.70, Bridge Part 2).

Covers the four acceptance scenarios from the Bead plus the harness
compatibility requirements:

1. A Neon-only machine (agy evidence) resolves to antigravity / neon / agy /
   actual and NEVER to claude — across every resolver in
   ``provider_defaults.py`` and the sibling helpers in ``projects.py`` /
   ``fleet_planner.py``.
2. A Codex-only machine resolves to codex and never to claude.
3. Claude opt-in works 100%: explicit config, env, profiles, Den Lead,
   detection-as-sole-evidence and explicit permission targets all still
   select claude, and Claude display mode still resolves.
4. An unconfigured machine gets the neutral ``"auto"`` / ``"actual"`` /
   ``"unknown"`` — no vendor default sneaks in, and neutral hints
   (``auto``/``unknown``/``none``/...) are treated as "no evidence".
5. CCR / direct_anthropic harness compatibility: recall labels provider
   identities (``openrouter-*``, ``local-basalt``, ``node:*``) verbatim, and
   ``spend-guard-hook.py`` keeps its structural ``"claude"`` end state for the
   hook that setup.py / howl setup install ONLY as a Claude Code
   UserPromptSubmit hook, with ``WOLFEDEN_HOOK_PLATFORM`` as the escape hatch.
6. Must-Fix #1 (Rowan/Garnet review): a fresh-install ``"auto"`` seed is
   truthy, so the old ``or`` chains kept the literal placeholder and the seat
   launch fell through to a blind ``"claude-opus"``. The neutral-aware resolvers
   (``is_neutral_stack_id``, ``resolve_effective_model_stack_id``,
   ``resolve_default_alpha_model``) and the ``server`` / ``bridge`` wiring now
   resolve the machine's real stack (``antigravity-pro`` / ``codex-gpt`` / a
   pinned profile slot) and keep ``"auto"`` only when the machine is genuinely
   unconfigured.

Every detection scenario is hermetic: ``provider_defaults._home_dir`` is
patched to a fresh temp dir, the detection cache is reset around each test,
and resolvers are driven with an explicit env (nonexistent PATH) so the real
machine can never leak into the result.
"""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
SPEND_GUARD_HOOK = WOLFEDEN_DIR / "spend-guard-hook.py"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import provider_defaults as pd  # noqa: E402
import projects as _projects  # noqa: E402
import recall as _recall  # noqa: E402
import bridge as _bridge  # noqa: E402
import server as _server  # noqa: E402


def _load_hook_module():
    """Load spend-guard-hook.py by path (hyphenated filename; no side effects
    at import time - it only defines CFG_PATH and the functions)."""
    spec = importlib.util.spec_from_file_location("wolfeden_spend_guard_hook_wp4y070", SPEND_GUARD_HOOK)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load %s" % SPEND_GUARD_HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_hook = _load_hook_module()


class _ProviderScenario(unittest.TestCase):
    """Base: fresh temp home patched into detection + reset cache around each test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y070-")
        self.home = self._tmp.name
        self._real_home_dir = pd._home_dir
        pd._home_dir = lambda: self.home
        pd.reset_detection_cache()
        self.addCleanup(self._restore)

    def _restore(self):
        pd._home_dir = self._real_home_dir
        pd.reset_detection_cache()
        self._tmp.cleanup()

    def env(self, **extra):
        """Hermetic env: nonexistent PATH + empty LOCALAPPDATA (plus extras)."""
        data = {
            "PATH": os.path.join(self.home, "no-such-bin"),
            "LOCALAPPDATA": "",
        }
        data.update(extra)
        return data

    def make_agy_evidence(self):
        os.makedirs(os.path.join(self.home, ".gemini"), exist_ok=True)

    def make_codex_evidence(self):
        os.makedirs(os.path.join(self.home, ".codex"), exist_ok=True)

    def make_claude_evidence(self):
        claude_home = os.path.join(self.home, ".claude")
        os.makedirs(claude_home, exist_ok=True)
        with open(os.path.join(claude_home, "settings.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")

    def make_fake_cli(self, name):
        """Create a fake ``name`` CLI in a temp bin dir; returns the dir.

        Windows needs an extension PATHEXT recognizes; POSIX needs the exec
        bit. Detection is stat/which only - the file is never run.
        """
        bin_dir = os.path.join(self.home, "fakebin")
        os.makedirs(bin_dir, exist_ok=True)
        names = [name]
        if os.name == "nt":
            names = [name + ".cmd", name + ".exe", name]
        for n in names:
            p = os.path.join(bin_dir, n)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("")
            if os.name != "nt":
                os.chmod(p, 0o755)
        pd.reset_detection_cache()
        return bin_dir


class TestModuleConstants(unittest.TestCase):
    def test_neutral_constants(self):
        self.assertEqual(pd.DEFAULT_PLATFORM, "auto")
        self.assertEqual(pd.DEFAULT_MODEL_STACK_ID, "auto")
        self.assertEqual(pd.DEFAULT_DISPLAY_MODE, "actual")
        self.assertEqual(pd.UNKNOWN_PROVIDER, "unknown")
        self.assertEqual(pd.ENV_DEFAULT_PROVIDER, "WOLFEPACK_DEFAULT_PROVIDER")
        self.assertEqual(pd.ALLOWED_DISPLAY_MODES, ("claude", "codex", "gemini", "actual"))
        self.assertEqual(pd._VALID_PERMISSION_TARGETS, ("claude", "agy"))

    def test_projects_defaults_are_neutral(self):
        self.assertEqual(_projects.DEFAULT_MODEL_STACK_ID, "auto")
        self.assertEqual(_projects.default_den_lead()["model_stack_id"], "auto")


class TestNeonOnlyMachine(_ProviderScenario):
    def test_platform_is_antigravity_never_claude(self):
        self.make_agy_evidence()
        self.assertEqual(pd.resolve_default_platform(env=self.env()), "antigravity")

    def test_stack_is_neon(self):
        self.make_agy_evidence()
        self.assertEqual(pd.resolve_default_model_stack_id(env=self.env()), "neon")

    def test_permission_target_is_agy(self):
        self.make_agy_evidence()
        self.assertEqual(pd.resolve_default_permission_target(env=self.env()), "agy")

    def test_display_mode_is_actual(self):
        self.make_agy_evidence()
        self.assertEqual(pd.resolve_default_display_mode(env=self.env()), "actual")

    def test_no_resolver_returns_claude(self):
        self.make_agy_evidence()
        env = self.env()
        values = (
            pd.resolve_default_platform(env=env),
            pd.resolve_default_model_stack_id(env=env),
            pd.resolve_default_display_mode(env=env),
            pd.resolve_default_permission_target(env=env),
        )
        for value in values:
            self.assertNotIn("claude", str(value))

    def test_env_override_can_still_pick_claude_explicitly(self):
        # Claude remains 100% supported: an explicit env still wins on a Neon machine.
        self.make_agy_evidence()
        env = self.env(**{pd.ENV_DEFAULT_PROVIDER: "claude"})
        self.assertEqual(pd.resolve_default_platform(env=env), "claude")


class TestCodexOnlyMachine(_ProviderScenario):
    def test_platform_is_codex_never_claude(self):
        self.make_codex_evidence()
        self.assertEqual(pd.resolve_default_platform(env=self.env()), "codex")

    def test_stack_is_codex(self):
        self.make_codex_evidence()
        self.assertEqual(pd.resolve_default_model_stack_id(env=self.env()), "codex")

    def test_no_resolver_returns_claude(self):
        self.make_codex_evidence()
        env = self.env()
        values = (
            pd.resolve_default_platform(env=env),
            pd.resolve_default_model_stack_id(env=env),
            pd.resolve_default_display_mode(env=env),
            pd.resolve_default_permission_target(env=env),
        )
        for value in values:
            self.assertNotIn("claude", str(value))

    def test_permission_target_has_no_codex_file(self):
        # Codex has no dedicated permission-target file: "" lets the caller
        # surface an invalid-target error instead of writing Claude's settings.
        self.make_codex_evidence()
        self.assertEqual(pd.resolve_default_permission_target(env=self.env()), "")


class TestClaudeOptInWorksFully(_ProviderScenario):
    def test_explicit_config(self):
        env = self.env()
        self.assertEqual(pd.resolve_default_platform(cfg={"default_provider": "claude"}, env=env), "claude")
        self.assertEqual(pd.resolve_default_platform(cfg={"active_platform": "anthropic"}, env=env), "claude")
        self.assertEqual(pd.resolve_default_model_stack_id(cfg={"model_stack_id": "claude"}, env=env), "claude")
        self.assertEqual(pd.resolve_default_permission_target(cfg={"default_provider": "claude"}, env=env), "claude")

    def test_explicit_env(self):
        env = self.env(**{pd.ENV_DEFAULT_PROVIDER: "claude"})
        self.assertEqual(pd.resolve_default_platform(env=env), "claude")
        self.assertEqual(pd.resolve_default_model_stack_id(env=env), "claude")

    def test_profiles_state(self):
        state = {
            "active_profile_id": "claude",
            "profiles": [{"id": "claude", "slots": {"alpha": "claude-opus-4-5"}}],
        }
        self.assertEqual(pd.resolve_default_platform(profiles_state=state, env=self.env()), "claude")

    def test_den_lead_stack(self):
        self.assertEqual(
            pd.resolve_default_platform(den_lead={"model_stack_id": "claude"}, env=self.env()),
            "claude",
        )

    def test_detection_as_sole_evidence(self):
        self.make_claude_evidence()
        env = self.env()
        self.assertEqual(pd.resolve_default_platform(env=env), "claude")
        self.assertEqual(pd.resolve_default_model_stack_id(env=env), "claude")
        self.assertEqual(pd.resolve_default_permission_target(env=env), "claude")

    def test_explicit_permission_target(self):
        self.assertEqual(pd.resolve_default_permission_target(env=self.env(), target="claude"), "claude")
        self.assertEqual(pd.resolve_default_permission_target(env=self.env(), target="agy"), "agy")

    def test_display_mode_claude_still_resolves(self):
        env = self.env()
        self.assertEqual(pd.resolve_default_display_mode(env=env, mode="claude"), "claude")
        self.assertEqual(pd.resolve_default_display_mode(cfg={"model_display_mode": "claude"}, env=env), "claude")
        self.assertEqual(
            pd.resolve_default_display_mode(env=self.env(WOLFEDEN_MODEL_DISPLAY_MODE="claude")),
            "claude",
        )

    def test_meta_inference_claude_models(self):
        self.assertEqual(pd.infer_provider_from_meta({"model": "claude-opus-4-5"}), "claude")
        self.assertEqual(pd.infer_provider_from_meta({"model": "sonnet-4.5"}), "claude")


class TestUnconfiguredMachineIsNeutral(_ProviderScenario):
    def test_all_resolvers_are_neutral(self):
        env = self.env()
        self.assertEqual(pd.resolve_default_platform(env=env), "auto")
        self.assertEqual(pd.resolve_default_model_stack_id(env=env), "auto")
        self.assertEqual(pd.resolve_default_display_mode(env=env), "actual")
        self.assertEqual(pd.resolve_default_permission_target(env=env), "")

    def test_neutral_hints_are_not_evidence(self):
        env = self.env()
        for hint in ("auto", "unknown", "none", "default", ""):
            self.assertEqual(pd.resolve_default_platform(cfg={"default_provider": hint}, env=env), "auto")
        self.assertEqual(pd.resolve_default_platform(cfg={"model_stack_id": "auto"}, env=env), "auto")

    def test_meta_inference_is_unknown_never_claude(self):
        self.assertEqual(pd.infer_provider_from_meta({"model": "qwen4-35b"}), "unknown")
        self.assertEqual(pd.infer_provider_from_meta({"model": ""}), "unknown")
        self.assertEqual(pd.infer_provider_from_meta({}), "unknown")
        self.assertEqual(pd.infer_provider_from_meta(None), "unknown")

    def test_display_mode_rejects_unknown_values(self):
        self.assertEqual(pd.resolve_default_display_mode(cfg={"model_display_mode": "bogus"}), "actual")


class TestDetectionPriority(_ProviderScenario):
    def test_all_evidence_agy_wins(self):
        self.make_agy_evidence()
        self.make_codex_evidence()
        self.make_claude_evidence()
        self.assertEqual(pd._detect_providers(env=self.env()), ("agy", "codex", "claude"))
        self.assertEqual(pd.resolve_default_platform(env=self.env()), "antigravity")

    def test_codex_outranks_claude(self):
        self.make_codex_evidence()
        self.make_claude_evidence()
        self.assertEqual(pd._detect_providers(env=self.env()), ("codex", "claude"))
        self.assertEqual(pd.resolve_default_platform(env=self.env()), "codex")

    def test_path_detection_is_dynamic(self):
        # agy alone on PATH -> neon; adding codex changes nothing (priority);
        # removing agy drops to codex. Detection reads the filesystem only.
        bin_dir = self.make_fake_cli("agy")
        env = self.env(PATH=bin_dir)
        with mock.patch.dict(os.environ, {"PATHEXT": ".COM;.EXE;.BAT;.CMD"}):
            self.assertEqual(pd._detect_providers(env=env), ("agy",))
            self.assertEqual(pd.resolve_default_platform(env=env), "antigravity")

            self.make_fake_cli("codex")
            self.assertEqual(pd._detect_providers(env=env), ("agy", "codex"))

            os.remove(os.path.join(bin_dir, "agy.cmd"))
            os.remove(os.path.join(bin_dir, "agy.exe"))
            os.remove(os.path.join(bin_dir, "agy"))
            pd.reset_detection_cache()
            self.assertEqual(pd._detect_providers(env=env), ("codex",))
            self.assertEqual(pd.resolve_default_platform(env=env), "codex")


class TestCcrDirectAnthropicCompatibility(unittest.TestCase):
    def test_provider_identities_pass_through_verbatim(self):
        # CCR / OpenRouter / Basalt harnesses label their sessions with their
        # own provider ids: recall must keep them, never relabel as claude.
        self.assertEqual(pd.infer_provider_from_meta({"provider_id": "openrouter-fast"}), "openrouter-fast")
        self.assertEqual(pd.infer_provider_from_meta({"source": "local-basalt"}), "local-basalt")
        self.assertEqual(pd.infer_provider_from_meta({"model": "basalt/qwen4-35b"}), "local")
        self.assertEqual(pd.infer_provider_from_meta({"model": "local-basalt"}), "local")
        self.assertEqual(pd.infer_provider_from_meta({"model": "node:abc123"}), "local")
        self.assertEqual(pd.infer_provider_from_meta({"model": "codex-gpt-5"}), "codex")
        self.assertEqual(pd.infer_provider_from_meta({"model": "gemini-2.5-pro"}), "antigravity")

    def test_recall_wrapper_uses_shared_inference(self):
        self.assertEqual(_recall._infer_provider_id({"model": "gemini-2.5-pro"}, ""), "antigravity")
        self.assertEqual(_recall._infer_provider_id({"provider_id": "openrouter-fast"}, ""), "openrouter-fast")
        self.assertEqual(_recall._infer_provider_id({"source": "local-basalt"}, ""), "local-basalt")
        self.assertEqual(_recall._infer_provider_id({}, ""), "unknown")

    def test_spend_guard_hook_platform_chain(self):
        # Structural end state: the hook only ever runs as a Claude Code
        # UserPromptSubmit hook, so the no-argument default is "claude".
        with mock.patch.dict(os.environ, {"WOLFEDEN_HOOK_PLATFORM": ""}):
            self.assertEqual(_hook._resolve_hook_platform(), "claude")
            self.assertEqual(_hook._resolve_hook_platform(None), "claude")
            self.assertEqual(_hook._resolve_hook_platform("codex"), "codex")
        # A launcher/harness outside Claude Code can override the host.
        with mock.patch.dict(os.environ, {"WOLFEDEN_HOOK_PLATFORM": "agy"}):
            self.assertEqual(_hook._resolve_hook_platform(), "agy")
            self.assertEqual(_hook._resolve_hook_platform("codex"), "codex")  # explicit arg still wins


class TestSiblingHelperWiring(_ProviderScenario):
    """projects.py / fleet_planner.py helpers must resolve through the shared
    resolver with the same hermetic env, never to a blind claude."""

    def _os_env(self):
        return mock.patch.dict(
            os.environ,
            {
                "PATH": os.path.join(self.home, "no-such-bin"),
                "LOCALAPPDATA": "",
                pd.ENV_DEFAULT_PROVIDER: "",
            },
        )

    def test_projects_stack_helper(self):
        with self._os_env():
            self.assertEqual(_projects.get_default_model_stack_id(), "auto")
            self.make_agy_evidence()
            pd.reset_detection_cache()
            self.assertEqual(_projects.get_default_model_stack_id(), "neon")
            self.make_claude_evidence()
            pd.reset_detection_cache()
            # agy still outranks claude: the helper never flips to claude here.
            self.assertEqual(_projects.get_default_model_stack_id(), "neon")

    def test_projects_platform_fallback(self):
        with self._os_env():
            self.assertEqual(_projects._default_platform_fallback(), "auto")
            self.make_codex_evidence()
            pd.reset_detection_cache()
            self.assertEqual(_projects._default_platform_fallback(), "codex")

    def test_fleet_planner_platform_fallback(self):
        import fleet_planner

        with self._os_env():
            self.assertEqual(fleet_planner._resolve_default_platform_fallback(), "auto")
            self.make_agy_evidence()
            pd.reset_detection_cache()
            self.assertEqual(fleet_planner._resolve_default_platform_fallback(), "antigravity")


class TestNeutralStackIdHelpers(unittest.TestCase):
    """wp-4y0.70 Must-Fix #1: the neutral-aware primitives. Detection-dependent
    cases live in the hermetic scenario classes below; here only the pure
    short-circuit paths run (a concrete candidate never reaches detection)."""

    def test_is_neutral_stack_id(self):
        for value in (None, "", "   ", "auto", "AUTO", " auto ", "unknown", "default", "Default"):
            self.assertTrue(pd.is_neutral_stack_id(value), repr(value))
        for value in ("claude", "neon", "codex", "hybrid", "my-stack", "claude_2"):
            self.assertFalse(pd.is_neutral_stack_id(value), repr(value))

    def test_resolve_effective_first_real_candidate_wins(self):
        self.assertEqual(pd.resolve_effective_model_stack_id("auto", "codex"), "codex")
        self.assertEqual(pd.resolve_effective_model_stack_id(None, "", "  ", "Neon"), "Neon")
        self.assertEqual(pd.resolve_effective_model_stack_id("claude"), "claude")
        # Case-insensitive neutral match: "AUTO" is still the placeholder.
        self.assertEqual(pd.resolve_effective_model_stack_id("AUTO", "auto", "neon"), "neon")


class TestEffectiveStackResolution(_ProviderScenario):
    """``resolve_effective_model_stack_id("auto", ...)`` resolves the seeded
    placeholder to the machine's real stack, and stays "auto" only when truly
    unconfigured."""

    def test_auto_resolves_to_neon_on_neon_machine(self):
        self.make_agy_evidence()
        pd.reset_detection_cache()
        self.assertEqual(pd.resolve_effective_model_stack_id("auto", env=self.env()), "neon")

    def test_auto_resolves_to_codex_on_codex_machine(self):
        self.make_codex_evidence()
        pd.reset_detection_cache()
        self.assertEqual(pd.resolve_effective_model_stack_id("auto", env=self.env()), "codex")

    def test_auto_resolves_to_claude_on_claude_machine(self):
        self.make_claude_evidence()
        pd.reset_detection_cache()
        self.assertEqual(pd.resolve_effective_model_stack_id("auto", env=self.env()), "claude")

    def test_neutral_stays_neutral_when_unconfigured(self):
        # No evidence anywhere: the placeholder is kept, not replaced by a
        # blind vendor default.
        self.assertEqual(pd.resolve_effective_model_stack_id("auto", "unknown", env=self.env()), "auto")

    def test_profiles_state_resolves_before_detection(self):
        state = {"active_profile_id": "claude", "profiles": [{"id": "claude", "slots": {"alpha": "claude-sonnet"}}]}
        self.make_codex_evidence()
        pd.reset_detection_cache()
        # An active Claude profile outranks Codex detection evidence.
        self.assertEqual(pd.resolve_effective_model_stack_id("auto", profiles_state=state, env=self.env()), "claude")

    def test_den_lead_neutral_stack_falls_through_to_detection(self):
        self.make_codex_evidence()
        pd.reset_detection_cache()
        self.assertEqual(
            pd.resolve_effective_model_stack_id("auto", den_lead={"model_stack_id": "auto"}, env=self.env()),
            "codex",
        )

    def test_den_lead_concrete_stack_passes_through(self):
        self.assertEqual(
            pd.resolve_effective_model_stack_id(None, den_lead={"model_stack_id": "neon"}),
            "neon",
        )


class TestDefaultAlphaModel(_ProviderScenario):
    """``resolve_default_alpha_model``: the seat-launch last resort never
    returns a blind claude-opus on a Neon or Codex machine (wp-4y0.70)."""

    def test_neon_machine_seats_antigravity_pro_never_claude_opus(self):
        self.make_agy_evidence()
        pd.reset_detection_cache()
        model = pd.resolve_default_alpha_model("auto", env=self.env())
        self.assertEqual(model, "antigravity-pro")
        self.assertNotEqual(model, "claude-opus")

    def test_codex_machine_seats_codex_gpt(self):
        self.make_codex_evidence()
        pd.reset_detection_cache()
        model = pd.resolve_default_alpha_model("auto", env=self.env())
        self.assertEqual(model, "codex-gpt")
        self.assertNotIn("claude", model)

    def test_claude_machine_seats_claude_opus(self):
        # Claude stays 100% supported: Claude-only evidence seats claude-opus.
        self.make_claude_evidence()
        pd.reset_detection_cache()
        self.assertEqual(pd.resolve_default_alpha_model("auto", env=self.env()), "claude-opus")

    def test_unconfigured_machine_gets_fallback_never_blind_claude(self):
        model = pd.resolve_default_alpha_model(None, env=self.env())
        self.assertEqual(model, "antigravity-pro")
        self.assertNotEqual(model, "claude-opus")

    def test_explicit_stack_wins_over_machine_detection(self):
        # An explicit codex stack seats codex-gpt even on a Neon-only machine.
        self.make_agy_evidence()
        pd.reset_detection_cache()
        self.assertEqual(pd.resolve_default_alpha_model("codex", env=self.env()), "codex-gpt")

    def test_profile_pinned_alpha_slot_wins(self):
        state = {"active_profile_id": "claude", "profiles": [{"id": "claude", "slots": {"alpha": "claude-sonnet"}}]}
        self.assertEqual(
            pd.resolve_default_alpha_model("claude", profiles_state=state, env=self.env()),
            "claude-sonnet",
        )

    def test_detected_cli_used_for_unknown_custom_stack(self):
        # A custom stack id with no profile match falls back to the provider
        # CLI this machine actually has, not to Claude.
        self.make_codex_evidence()
        pd.reset_detection_cache()
        self.assertEqual(pd.resolve_default_alpha_model("my-custom-stack", env=self.env()), "codex-gpt")


class _SeatLaunchScenario(_ProviderScenario):
    """Hermetic base for ``server._resolve_project_alpha_model``: patched
    detection home + nonexistent PATH + patched profiles store (the resolver
    chain inside server reads ``os.environ`` and the profiles file directly)."""

    def setUp(self):
        super().setUp()
        env_patch = mock.patch.dict(
            os.environ,
            {
                "PATH": os.path.join(self.home, "no-such-bin"),
                "LOCALAPPDATA": "",
                pd.ENV_DEFAULT_PROVIDER: "",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.set_profiles_state({})

    def set_profiles_state(self, state):
        patcher = mock.patch.object(_server._providers, "load_profiles_state", return_value=state)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestSeatLaunchMustFixOne(_SeatLaunchScenario):
    """Rowan's repro: a fresh install seeds ``"model_stack_id": "auto"`` on the
    Den Lead / Pack / project. The truthy placeholder used to survive the ``or``
    chain, ``find_profile("auto")`` missed and the launch fell through to a
    blind ``return "claude-opus"`` (old server.py L749)."""

    def test_neon_only_machine_seats_antigravity_pro_not_blind_claude_opus(self):
        self.make_agy_evidence()
        pd.reset_detection_cache()
        model = _server._resolve_project_alpha_model(
            {"id": "proj-1", "name": "P", "slug": "p", "model_stack_id": "auto"},
            {},
            pack={"id": "pack-1", "model_stack_id": "auto"},
        )
        self.assertEqual(model, "antigravity-pro")
        self.assertNotEqual(model, "claude-opus")

    def test_codex_only_machine_seats_codex_gpt(self):
        self.make_codex_evidence()
        pd.reset_detection_cache()
        model = _server._resolve_project_alpha_model(
            {"id": "proj-1", "model_stack_id": "auto"},
            {},
            pack={"model_stack_id": "auto"},
        )
        self.assertEqual(model, "codex-gpt")

    def test_claude_profile_custom_alpha_slot_honored_over_seeded_auto(self):
        self.set_profiles_state({
            "active_profile_id": "claude",
            "profiles": [{"id": "claude", "slots": {"alpha": "claude-sonnet"}}],
        })
        model = _server._resolve_project_alpha_model(
            {"id": "proj-1", "model_stack_id": "auto"},
            {},
            pack={"model_stack_id": "auto"},
        )
        self.assertEqual(model, "claude-sonnet")

    def test_explicit_pack_stack_wins_over_seeded_project_auto(self):
        model = _server._resolve_project_alpha_model(
            {"id": "proj-1", "model_stack_id": "auto"},
            {},
            pack={"model_stack_id": "codex"},
        )
        self.assertEqual(model, "codex-gpt")

    def test_requested_model_still_wins(self):
        # Existing contract preserved: an explicit valid caller-requested model
        # short-circuits everything, detection included.
        model = _server._resolve_project_alpha_model(
            {"model_stack_id": "auto"}, {}, requested_model="claude-sonnet"
        )
        self.assertEqual(model, "claude-sonnet")


class TestDenVirtualProjectStackResolution(_SeatLaunchScenario):
    """``bridge.build_den_virtual_project`` hydrates the #den virtual project
    from the Den Lead record: a seeded/neutral stack must resolve through the
    provider-agnostic chain instead of staying stuck on literal "auto"."""

    def _seed_den_lead(self, stack_id):
        den_lead_path = pathlib.Path(self.home) / "den-lead.json"
        den_lead_path.write_text(
            json.dumps({
                "version": 1,
                "alpha_handle": "wolfe",
                "thread_id": "t-1",
                "model_stack_id": stack_id,
                "scope": "den",
            }),
            encoding="utf-8",
        )
        return den_lead_path

    def test_seeded_auto_hydrates_with_detected_neon_stack(self):
        self.make_agy_evidence()
        pd.reset_detection_cache()
        proj = _bridge.build_den_virtual_project(den_lead_path=self._seed_den_lead("auto"))
        self.assertEqual(proj["model_stack_id"], "neon")

    def test_seeded_auto_hydrates_with_detected_codex_stack(self):
        self.make_codex_evidence()
        pd.reset_detection_cache()
        proj = _bridge.build_den_virtual_project(den_lead_path=self._seed_den_lead("auto"))
        self.assertEqual(proj["model_stack_id"], "codex")

    def test_concrete_den_lead_stack_passes_through(self):
        proj = _bridge.build_den_virtual_project(den_lead_path=self._seed_den_lead("claude"))
        self.assertEqual(proj["model_stack_id"], "claude")

    def test_unconfigured_machine_keeps_neutral_auto(self):
        proj = _bridge.build_den_virtual_project(den_lead_path=self._seed_den_lead("auto"))
        self.assertEqual(proj["model_stack_id"], "auto")


class TestServerDefaultsStatic(unittest.TestCase):
    def test_server_wiring_is_provider_agnostic(self):
        src = (WOLFEDEN_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn("import provider_defaults as _provider_defaults", src)
        self.assertIn('DEFAULT_MODEL_DISPLAY_MODE = "actual"', src)
        # wp-4y0.70 Must-Fix #1: the seat launch resolves through the helpers.
        self.assertIn("resolve_effective_model_stack_id", src)
        self.assertIn("resolve_default_alpha_model", src)

    def test_bridge_hydration_resolves_neutral_stack(self):
        src = (WOLFEDEN_DIR / "bridge.py").read_text(encoding="utf-8")
        self.assertIn("import provider_defaults as _provider_defaults", src)
        self.assertIn("resolve_effective_model_stack_id", src)


if __name__ == "__main__":
    unittest.main()