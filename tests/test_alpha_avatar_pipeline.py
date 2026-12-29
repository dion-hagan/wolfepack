#!/usr/bin/env python3
"""Hermetic tests for the Alpha self-PFP avatar pipeline (wp-l4a.3).

Covers, with no network call, no ``agy`` subprocess and no image encoder:

1. ``avatar_pipeline`` Phase 1 — the opt-in default (``alpha_auto_pfp_enabled``
   is ``False``), config repair/clamping, style-word sanitization (at most three
   words, HTML/control-character stripped, de-duplicated, clipped), handle
   validation that refuses path traversal (``../evil``, ``a/b``), deterministic
   prompt derivation from persona fields plus style words, and the persisted
   ``.meta.json`` sidecar that backs the UI hover tooltip.
2. The strict ``$0`` provider guard: ``assert_provider_allowed`` refuses every
   non-Nano-Banana provider with the ``openrouter_image_gen_forbidden`` code, a
   generator that *reports* another provider is refused rather than cached, and
   the default generator fails cleanly (``nano_banana_unavailable``) when the
   ``agy`` CLI is absent.
3. Caching and the gentle rate-limited backfill: a cached ``.webp`` is served
   without re-rendering, the toggle is enforced unless ``force=True``, and a
   sweep renders at most ``1..2`` avatars while skipping the ones already cached.
4. ``janitor.is_protected_path`` protects the durable ``~/.wolfepack/avatars``
   cache and ``avatar-config.json`` from a sweep.
5. The extracted HTTP routes, against a real in-process WolfeDen server: the
   config read/patch (Human-only, demo mode 403), the image + ``?meta=1`` reads
   with their headers and 404s, and both regenerate routes with their auth and
   demo-mode fences.

Hermeticity: ``tests._isolation`` is installed at module import; every temp dir
lives in a ``tempfile.TemporaryDirectory``; the ``WOLFEPACK_AVATARS_DIR`` /
``WOLFEPACK_AVATAR_CONFIG_PATH`` env vars are saved and restored; module globals
are patched per test and restored.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module so module-level
# state paths are redirected away from live ~/.wolfepack, ~/.claude, ~/.gemini.
_isolation.install_test_sandbox()

import avatar_pipeline as _ap  # noqa: E402
import janitor as _jan  # noqa: E402
import server as _server  # noqa: E402

#: A minimal but structurally valid WebP container (RIFF....WEBP + a VP8 chunk).
#: The pipeline never decodes it — it is cached and streamed verbatim — so a
#: stub keeps these tests free of any image library.
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 28

FORBIDDEN_CODE = "openrouter_image_gen_forbidden"


def _fake_generator(prompt, out_path, size=512):
    """A ``generator_fn`` stand-in: writes a stub WebP, reports Nano Banana."""
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(WEBP_BYTES)
    return {"ok": True, "provider": _ap.PROVIDER_NANO_BANANA, "encoder": "fake"}


def _rogue_generator(prompt, out_path, size=512):
    """A generator that reports a paid provider — must be refused, not cached."""
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(WEBP_BYTES)
    return {"ok": True, "provider": "openrouter"}


def _alpha(**extra):
    rec = {
        "handle": "rook",
        "name": "Rook",
        "traits": ["calm", "watchful"],
        "pronouns": "they/them",
        "pack_affinity": "claude",
        "role": "alpha",
    }
    rec.update(extra)
    return rec


class _PipelineBase(unittest.TestCase):
    """Temp avatar dir + config, wired through the env vars the module reads."""

    ENV_KEYS = ("WOLFEPACK_AVATARS_DIR", "WOLFEPACK_AVATAR_CONFIG_PATH")

    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in self.ENV_KEYS}
        tmp = tempfile.TemporaryDirectory(prefix="alpha-avatar-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        self.avatars_dir = self.tmp / "avatars"
        self.config_path = self.tmp / "avatar-config.json"
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(self.avatars_dir)
        os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = str(self.config_path)
        self.addCleanup(self._restore_env)
        _ap.reset_rate_limit_state()
        self.addCleanup(_ap.reset_rate_limit_state)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _enable(self, **extra):
        """Switch the feature on with a zero interval so no test ever sleeps."""
        payload = {
            "alpha_auto_pfp_enabled": True,
            "min_interval_sec": 0.0,
            "max_concurrent": 2,
        }
        payload.update(extra)
        return _ap.save_config(payload)


# ---------------------------------------------------------------------------
# 1. Config, style words, handles, prompt derivation
# ---------------------------------------------------------------------------


class TestAvatarConfig(_PipelineBase):
    def test_default_config_is_off_and_gentle(self):
        self.assertIs(_ap.DEFAULT_CONFIG["alpha_auto_pfp_enabled"], False)
        self.assertEqual(_ap.DEFAULT_CONFIG["style_words"], [])
        self.assertEqual(_ap.DEFAULT_CONFIG["max_concurrent"], 2)
        self.assertEqual(_ap.DEFAULT_CONFIG["min_interval_sec"], 15.0)
        self.assertEqual(_ap.AVATAR_SIZE, 512)
        self.assertEqual(_ap.MAX_STYLE_WORDS, 3)
        self.assertEqual(_ap.MAX_STYLE_WORD_CHARS, 32)
        self.assertEqual(_ap.MAX_CONCURRENT_LIMIT, 2)

    def test_nothing_is_generated_while_the_default_is_off(self):
        # The whole point of the opt-in: a fresh install renders nothing.
        self.assertFalse(self.avatars_dir.exists())
        self.assertIs(_ap.generate_alpha_avatar(_alpha(), generator_fn=_fake_generator)["ok"], False)
        self.assertIs(_ap.run_rate_limited_backfill(
            [_alpha()], generator_fn=_fake_generator)["ok"], False)
        self.assertFalse(self.avatars_dir.exists())

    def test_defaults_are_opt_in_and_gentle(self):
        cfg = _ap.load_config()
        self.assertIs(cfg["alpha_auto_pfp_enabled"], False)
        self.assertEqual(cfg["style_words"], [])
        self.assertEqual(cfg["max_concurrent"], 2)
        self.assertEqual(cfg["min_interval_sec"], 15.0)
        # A read must never create the file it read.
        self.assertFalse(self.config_path.exists())

    def test_missing_and_corrupt_config_fall_back_to_defaults(self):
        self.config_path.write_text("{ not json", encoding="utf-8")
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], False)
        self.config_path.write_text('{"alpha_auto_pfp_enabled": true}', encoding="utf-8")
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], True)

    def test_config_values_are_clamped_and_repaired(self):
        cfg = _ap.normalize_config({
            "alpha_auto_pfp_enabled": "yes",
            "style_words": ["a", "b", "c", "d"],
            "max_concurrent": 9,
            "min_interval_sec": -5,
            "unknown_key": "dropped",
        })
        self.assertIs(cfg["alpha_auto_pfp_enabled"], True)
        self.assertEqual(cfg["style_words"], ["a", "b", "c"])
        self.assertEqual(cfg["max_concurrent"], 2)
        self.assertEqual(cfg["min_interval_sec"], 0.0)
        self.assertNotIn("unknown_key", cfg)
        self.assertEqual(_ap.normalize_config({"max_concurrent": 0})["max_concurrent"], 1)
        self.assertEqual(_ap.normalize_config({"min_interval_sec": 1e9})["min_interval_sec"], 600.0)
        self.assertEqual(_ap.normalize_config({"min_interval_sec": "x"})["min_interval_sec"], 15.0)

    def test_save_config_merges_and_round_trips(self):
        _ap.save_config({"style_words": ["warm", "minimalist"]})
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], False)
        _ap.save_config({"alpha_auto_pfp_enabled": True})
        cfg = _ap.load_config()
        self.assertIs(cfg["alpha_auto_pfp_enabled"], True)
        self.assertEqual(cfg["style_words"], ["warm", "minimalist"])
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8"))["style_words"],
                         ["warm", "minimalist"])

    def test_style_words_are_sanitized_capped_and_deduped(self):
        words = _ap.sanitize_style_words([
            "  Warm  ", "<b>Minimalist</b>", "WARM", "watercolor", "fourth", "fifth",
        ])
        self.assertEqual(words, ["warm", "minimalist", "watercolor"])
        self.assertEqual(_ap.sanitize_style_words("a, b, c, d"), ["a", "b", "c"])
        self.assertEqual(_ap.sanitize_style_words(""), [])
        self.assertEqual(_ap.sanitize_style_words(None), [])

    def test_style_words_strip_control_chars_and_clip_length(self):
        dirty = "ink\n\twell\x00\x07" + "z" * 60
        words = _ap.sanitize_style_words([dirty])
        self.assertEqual(len(words), 1)
        self.assertLessEqual(len(words[0]), _ap.MAX_STYLE_WORD_CHARS)
        self.assertTrue(words[0].startswith("ink well"), words[0])
        for ch in words[0]:
            self.assertTrue(ch.isprintable(), f"control char survived: {ch!r}")

    def test_style_words_reject_a_bad_type(self):
        with self.assertRaises(ValueError):
            _ap.sanitize_style_words(12345)

    def test_handles_reject_path_traversal_and_bad_shapes(self):
        for bad in ("../evil", "..", "a/b", "a\\b", "/etc/passwd", "", "  ", "-lead",
                    "x" * 33, "rook.webp", None, 7):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    _ap.normalize_handle(bad)
        # A handle is case-normalized, never rejected for its case.
        self.assertEqual(_ap.normalize_handle("Upper"), "upper")
        for good in ("rook", "wolfe", "neon-2", "a_b", "a", "x" * 32):
            self.assertEqual(_ap.normalize_handle(good), good)
        self.assertEqual(_ap.normalize_handle("  ROOK  "), "rook")

    def test_avatar_paths_stay_inside_the_cache_dir(self):
        self.assertEqual(_ap.get_avatar_path("rook"), self.avatars_dir / "rook.webp")
        self.assertEqual(_ap.get_avatar_meta_path("rook"), self.avatars_dir / "rook.meta.json")
        self.assertEqual(_ap.get_avatars_dir(), self.avatars_dir)
        self.assertEqual(_ap.get_config_path(), self.config_path)

    def test_derive_prompt_includes_persona_and_style_words(self):
        prompt = _ap.derive_alpha_pfp_prompt(_alpha(), ["warm", "minimalist", "watercolor"])
        self.assertIn("Rook", prompt)
        self.assertIn("@rook", prompt)
        self.assertIn("calm", prompt)
        self.assertIn("watchful", prompt)
        self.assertIn("they/them", prompt)
        self.assertIn("claude", prompt)
        self.assertIn("alpha", prompt)
        self.assertIn("warm minimalist watercolor", prompt)
        self.assertIn(f"{_ap.AVATAR_SIZE}x{_ap.AVATAR_SIZE}", prompt)
        self.assertIn("No text", prompt)
        # Deterministic: the stored prompt must describe what was rendered.
        self.assertEqual(prompt, _ap.derive_alpha_pfp_prompt(_alpha(),
                                                            ["warm", "minimalist", "watercolor"]))

    def test_derive_prompt_tolerates_a_sparse_record(self):
        prompt = _ap.derive_alpha_pfp_prompt({"handle": "ghost"})
        self.assertIn("Ghost", prompt)
        self.assertIn("@ghost", prompt)
        self.assertIn("No text", prompt)
        self.assertEqual(_ap.derive_alpha_pfp_prompt({}), _ap.derive_alpha_pfp_prompt(None))

    def test_derive_prompt_reads_personality_and_gender_aliases(self):
        prompt = _ap.derive_alpha_pfp_prompt({
            "handle": "neon", "name": "Neon", "personality": ["strategic", "fast"],
            "gender": "neutral", "pack_id": "neon", "tier": "alpha",
        })
        self.assertIn("strategic, fast", prompt)
        self.assertIn("neutral", prompt)
        self.assertIn("neon", prompt)


# ---------------------------------------------------------------------------
# 2. The $0 provider guard
# ---------------------------------------------------------------------------


class TestProviderGuard(_PipelineBase):
    def test_only_nano_banana_is_allowed(self):
        self.assertEqual(_ap.assert_provider_allowed("antigravity_nano_banana"),
                         "antigravity_nano_banana")
        self.assertEqual(_ap.assert_provider_allowed("  ANTIGRAVITY_NANO_BANANA "),
                         "antigravity_nano_banana")
        self.assertEqual(
            _ap.ALLOWED_IMAGE_PROVIDERS,
            frozenset({"antigravity_nano_banana", "local_comfyui"}),
        )

    def test_every_other_provider_is_refused(self):
        for bad in ("openrouter", "openrouter_images", "openai", "dall-e", "flux",
                    "stability", "replicate", "", None, "nano_banana"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    _ap.assert_provider_allowed(bad)
                self.assertIn(FORBIDDEN_CODE, str(ctx.exception))
                self.assertIsInstance(ctx.exception, _ap.AvatarProviderForbiddenError)

    def test_generator_reporting_a_paid_provider_is_refused_not_cached(self):
        self._enable()
        with self.assertRaises(_ap.AvatarProviderForbiddenError) as ctx:
            _ap.generate_alpha_avatar(_alpha(), force=True, generator_fn=_rogue_generator)
        self.assertIn(FORBIDDEN_CODE, str(ctx.exception))
        # The rogue output must not be left behind as a cache entry.
        self.assertFalse(_ap.avatar_exists("rook"))
        self.assertIsNone(_ap.get_avatar_meta("rook"))

    def test_default_generator_reports_unavailable_without_agy(self):
        with mock.patch.object(_ap, "_find_agy_bin", return_value=None):
            out = _ap.default_generator("a prompt", self.tmp / "out.webp", 512)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["code"], "nano_banana_unavailable")
        self.assertEqual(out["provider"], _ap.PROVIDER_NANO_BANANA)
        self.assertFalse((self.tmp / "out.webp").exists())

    def test_default_generator_never_names_a_paid_provider(self):
        # The default argument vector must use real `agy` headless flags
        # (never the dead `image generate` subcommand) and never name a paid provider.
        raw_args = _ap._nano_banana_args()
        self.assertNotIn("image", raw_args)
        self.assertNotIn("generate", raw_args)
        self.assertIn("--input-format", raw_args)
        self.assertIn("--output-format", raw_args)
        args = " ".join(raw_args).lower()
        for paid in ("openrouter", "openai", "replicate", "stability"):
            self.assertNotIn(paid, args)
        cli_prompt = _ap._build_nano_banana_cli_prompt("editorial portrait", 512)
        self.assertIn("image-generator", cli_prompt)
        self.assertIn("Nano Banana", cli_prompt)

    def test_generator_crash_is_a_structured_failure(self):
        def _boom(prompt, out_path, size=512):
            raise RuntimeError("kaboom")

        self._enable()
        out = _ap.generate_alpha_avatar(_alpha(), force=True, generator_fn=_boom)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["code"], "generation_failed")
        self.assertIn("kaboom", out["error"])


# ---------------------------------------------------------------------------
# 3. Caching, the opt-in toggle, and the gentle backfill
# ---------------------------------------------------------------------------


class TestGenerateAndBackfill(_PipelineBase):
    def test_generate_writes_webp_and_meta_sidecar(self):
        self._enable(style_words=["warm", "watercolor"])
        out = _ap.generate_alpha_avatar(_alpha(), force=True, generator_fn=_fake_generator)
        self.assertIs(out["ok"], True)
        self.assertIs(out["cached"], False)
        self.assertEqual(out["path"], str(self.avatars_dir / "rook.webp"))
        self.assertTrue(_ap.avatar_exists("rook"))
        meta = _ap.get_avatar_meta("rook")
        self.assertEqual(meta["handle"], "rook")
        self.assertEqual(meta["provider"], "antigravity_nano_banana")
        self.assertEqual(meta["size"], 512)
        self.assertEqual(meta["style_words"], ["warm", "watercolor"])
        self.assertIn("Rook", meta["prompt"])
        self.assertEqual(meta["sha256"], out["meta"]["sha256"])
        self.assertEqual(meta["bytes"], len(WEBP_BYTES))
        self.assertTrue(str(meta["generated_at"]).endswith("Z"))

    def test_cached_avatar_is_served_without_regenerating(self):
        self._enable()
        first = _ap.generate_alpha_avatar(_alpha(), force=True, generator_fn=_fake_generator)
        calls = []

        def _counting(prompt, out_path, size=512):
            calls.append(prompt)
            return _fake_generator(prompt, out_path, size)

        again = _ap.generate_alpha_avatar(_alpha(), generator_fn=_counting)
        self.assertIs(again["cached"], True)
        self.assertEqual(again["path"], first["path"])
        self.assertEqual(calls, [])

    def test_toggle_off_refuses_unforced_generation(self):
        out = _ap.generate_alpha_avatar(_alpha(), generator_fn=_fake_generator)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["code"], "auto_pfp_disabled")
        self.assertFalse(_ap.avatar_exists("rook"))

    def test_force_bypasses_the_toggle_for_one_alpha(self):
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], False)
        out = _ap.generate_alpha_avatar(_alpha(), force=True, generator_fn=_fake_generator)
        self.assertIs(out["ok"], True)
        self.assertTrue(_ap.avatar_exists("rook"))
        # Forcing one Alpha must not switch the feature on for the rest.
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], False)

    def test_style_words_override_is_used_for_that_render_only(self):
        self._enable(style_words=["stored"])
        out = _ap.generate_alpha_avatar(_alpha(), force=True, generator_fn=_fake_generator,
                                        style_words=["override", "words"])
        self.assertEqual(out["meta"]["style_words"], ["override", "words"])
        self.assertIn("override words", out["meta"]["prompt"])
        self.assertEqual(_ap.load_config()["style_words"], ["stored"])

    def test_backfill_respects_the_default_off_toggle(self):
        out = _ap.run_rate_limited_backfill([_alpha()], generator_fn=_fake_generator)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["code"], "auto_pfp_disabled")
        self.assertEqual(out["generated"], [])
        self.assertFalse(_ap.avatar_exists("rook"))

    def test_backfill_caps_the_batch_and_skips_cached(self):
        self._enable()
        # A pre-existing cache must be skipped, not re-rendered.
        _ap.generate_alpha_avatar(_alpha(handle="cached"), force=True,
                                  generator_fn=_fake_generator)
        roster = [_alpha(handle=f"a{i}") for i in range(5)] + [{"handle": "cached"}]
        out = _ap.run_rate_limited_backfill(roster, generator_fn=_fake_generator)
        self.assertIs(out["ok"], True)
        self.assertEqual(out["batch"], 2)
        self.assertEqual(len(out["generated"]), 2)
        self.assertEqual(out["remaining"], 3)
        self.assertEqual([s["handle"] for s in out["skipped"]], ["cached"])
        self.assertEqual(out["errors"], [])
        # Exactly two new avatars landed on disk, one at a time.
        on_disk = sorted(p.stem for p in self.avatars_dir.glob("*.webp"))
        self.assertEqual(on_disk, ["a0", "a1", "cached"])

    def test_backfill_batch_is_clamped_into_one_and_two(self):
        self._enable()
        roster = [_alpha(handle=f"b{i}") for i in range(4)]
        # Each call re-renders (force) so the cap is what is measured, not the cache.
        self.assertEqual(
            len(_ap.run_rate_limited_backfill(roster, max_batch=99, force=True,
                                              generator_fn=_fake_generator)["generated"]), 2)
        self.assertEqual(
            len(_ap.run_rate_limited_backfill(roster, max_batch=0, force=True,
                                              generator_fn=_fake_generator)["generated"]), 1)
        # An unparseable max_batch falls back to the configured concurrency (2).
        self.assertEqual(
            len(_ap.run_rate_limited_backfill(roster, max_batch="junk", force=True,
                                              generator_fn=_fake_generator)["generated"]), 2)

    def test_backfill_batch_never_exceeds_the_configured_concurrency(self):
        self._enable(max_concurrent=1)
        roster = [_alpha(handle=f"c{i}") for i in range(4)]
        out = _ap.run_rate_limited_backfill(roster, max_batch=2, generator_fn=_fake_generator)
        self.assertEqual(out["batch"], 1)
        self.assertEqual(len(out["generated"]), 1)

    def test_backfill_force_rerenders_cached_avatars(self):
        self._enable()
        _ap.generate_alpha_avatar(_alpha(), force=True, generator_fn=_fake_generator)
        out = _ap.run_rate_limited_backfill([_alpha()], force=True, generator_fn=_fake_generator)
        self.assertEqual(len(out["generated"]), 1)
        self.assertEqual(out["skipped"], [])

    def test_backfill_records_per_alpha_failures_without_aborting(self):
        self._enable()

        def _selective(prompt, out_path, size=512):
            if "Bad" in prompt:
                return {"ok": False, "code": "generation_failed", "error": "nope"}
            return _fake_generator(prompt, out_path, size)

        roster = [{"handle": "bad", "name": "Bad"}, {"handle": "good", "name": "Good"}]
        out = _ap.run_rate_limited_backfill(roster, max_batch=2, generator_fn=_selective)
        self.assertEqual([e["handle"] for e in out["errors"]], ["bad"])
        self.assertEqual([g["handle"] for g in out["generated"]], ["good"])

    def test_backfill_reports_invalid_handles_as_errors(self):
        self._enable()
        out = _ap.run_rate_limited_backfill([{"handle": "../evil"}, _alpha()],
                                            generator_fn=_fake_generator)
        self.assertEqual([e["code"] for e in out["errors"]], ["invalid_handle"])
        self.assertEqual(len(out["generated"]), 1)

    def test_meta_absent_for_an_ungenerated_alpha(self):
        self.assertIsNone(_ap.get_avatar_meta("nobody"))
        self.assertFalse(_ap.avatar_exists("nobody"))
        self.assertIsNone(_ap.get_avatar_meta("../evil"))


# ---------------------------------------------------------------------------
# 4. Janitor protection
# ---------------------------------------------------------------------------


class TestRateLimit(_PipelineBase):
    """The one place the real pacing runs, so the default stays honest."""

    def test_default_interval_spaces_generations(self):
        _ap.save_config({"alpha_auto_pfp_enabled": True})  # keep the 15s default
        self.assertEqual(_ap.load_config()["min_interval_sec"], 15.0)
        with mock.patch.object(_ap.time, "sleep") as slept:
            _ap.generate_alpha_avatar(_alpha(handle="one"), force=True,
                                      generator_fn=_fake_generator)
            self.assertEqual(slept.call_args_list, [])  # first render never waits
            _ap.generate_alpha_avatar(_alpha(handle="two"), force=True,
                                      generator_fn=_fake_generator)
        self.assertEqual(len(slept.call_args_list), 1)
        self.assertLessEqual(slept.call_args_list[0].args[0], 15.0)
        self.assertGreater(slept.call_args_list[0].args[0], 0.0)

    def test_a_zero_interval_never_sleeps(self):
        self._enable()
        with mock.patch.object(_ap.time, "sleep") as slept:
            _ap.generate_alpha_avatar(_alpha(handle="one"), force=True,
                                      generator_fn=_fake_generator)
            _ap.generate_alpha_avatar(_alpha(handle="two"), force=True,
                                      generator_fn=_fake_generator)
        self.assertEqual(slept.call_args_list, [])


class TestJanitorProtection(_PipelineBase):
    def test_avatar_cache_and_config_are_protected(self):
        home = pathlib.Path.home()
        for path in (
            home / ".wolfepack" / "avatars" / "rook.webp",
            home / ".wolfepack" / "avatars" / "rook.meta.json",
            home / ".wolfepack" / "avatar-config.json",
            self.avatars_dir / "rook.webp",
            self.config_path,
            self.avatars_dir,
        ):
            with self.subTest(path=path):
                self.assertTrue(_jan.is_protected_path(path))

    def test_an_unrelated_file_stays_unprotected(self):
        self.assertFalse(_jan.is_protected_path(self.tmp / "scratch.txt"))
        self.assertFalse(_jan.is_protected_path(self.tmp / "avatars-scratch" / "x.webp"))

    def test_protected_dir_name_covers_the_cache(self):
        self.assertIn("avatars", _jan.PROTECTED_DIR_NAMES)
        self.assertIn("avatar-config.json", _jan.PROTECTED_FILENAMES)


# ---------------------------------------------------------------------------
# 5. HTTP routes
# ---------------------------------------------------------------------------


class _FakeCouncil:
    """Stand-in roster so the routes never touch live ~/.claude/wolfeden-alphas.json."""

    def __init__(self, records):
        self.records = [dict(r) for r in records]

    def list_alphas(self):
        return [dict(r) for r in self.records]

    def find_alpha(self, handle):
        needle = str(handle or "").strip().lower()
        for rec in self.records:
            if str(rec.get("handle") or "").lower() == needle:
                return dict(rec)
        return None


class _AvatarHttpHarness(unittest.TestCase):
    """Temp avatar dir, patched module state and a real in-process HTTP server."""

    ENV_KEYS = ("WOLFEPACK_AVATARS_DIR", "WOLFEPACK_AVATAR_CONFIG_PATH")

    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in self.ENV_KEYS}
        tmp = tempfile.TemporaryDirectory(prefix="alpha-avatar-http-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        self.avatars_dir = self.tmp / "avatars"
        self.config_path = self.tmp / "avatar-config.json"
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(self.avatars_dir)
        os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = str(self.config_path)
        self.addCleanup(self._restore_env)
        _ap.reset_rate_limit_state()
        self.addCleanup(_ap.reset_rate_limit_state)

        self._patchers = []

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        # Seed a zero interval so the gentle rate limiter never makes a test
        # sleep: the toggle stays OFF (its real default) and the pacing is the
        # only thing relaxed. The limiter itself is covered in
        # TestGenerateAndBackfill and by the pipeline-level default assertions.
        _ap.save_config({"min_interval_sec": 0.0})

        self.council = _FakeCouncil([_alpha()])
        _patch(_server, "_council", new=self.council)
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        # The default generator shells out to `agy`; every HTTP test injects a
        # stub so nothing is executed and no provider is ever reached.
        _patch(_ap, "default_generator", new=_fake_generator)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown_harness)

    def _teardown_harness(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self._server_thread.join(timeout=5)
        for patcher in reversed(self._patchers):
            try:
                patcher.stop()
            except Exception:
                pass
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- request helpers ---------------------------------------------------------

    def _req_full(self, method, path, body=None, headers=None):
        """Request returning ``(status, lowercase-header-dict, raw-bytes, parsed-json)``."""
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            if headers is None:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            else:
                hdrs = dict(headers)
            data = None
            if body is not None:
                data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
        finally:
            conn.close()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = None
        return status, resp_headers, raw, parsed

    def _req(self, method, path, body=None, headers=None):
        status, _headers, raw, parsed = self._req_full(method, path, body=body, headers=headers)
        if parsed is None and raw:
            parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed

    def _agent_headers(self, thread_id, *, alpha_handle=None):
        token = _server._issue_thread_token(
            f"harness:{thread_id}", alpha_handle=alpha_handle
        )
        return {"Authorization": "Bearer " + str(token)}

    def _enable(self, **extra):
        payload = {
            "alpha_auto_pfp_enabled": True,
            "min_interval_sec": 0.0,
            "max_concurrent": 2,
        }
        payload.update(extra)
        return _ap.save_config(payload)

    def _generate(self, handle="rook"):
        return _ap.generate_alpha_avatar(
            {"handle": handle, "name": handle.capitalize()},
            force=True,
            generator_fn=_fake_generator,
        )


class TestAvatarConfigRoutes(_AvatarHttpHarness):
    def test_get_config_returns_opt_in_defaults(self):
        status, body = self._req("GET", "/api/alphas/avatar-config")
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)
        cfg = body["config"]
        self.assertIs(cfg["alpha_auto_pfp_enabled"], False)
        self.assertEqual(cfg["style_words"], [])
        self.assertEqual(cfg["max_concurrent"], 2)
        self.assertEqual(cfg["size"], 512)
        self.assertEqual(cfg["avatars_dir"], str(self.avatars_dir))

    def test_patch_config_enables_and_sets_style_words(self):
        status, body = self._req("PATCH", "/api/alphas/avatar-config",
                                 {"alpha_auto_pfp_enabled": True,
                                  "style_words": ["warm", "minimalist"]})
        self.assertEqual(status, 200)
        self.assertIs(body["config"]["alpha_auto_pfp_enabled"], True)
        self.assertEqual(body["config"]["style_words"], ["warm", "minimalist"])
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], True)

    def test_patch_config_rejects_more_than_three_style_words(self):
        status, body = self._req("PATCH", "/api/alphas/avatar-config",
                                 {"style_words": ["a", "b", "c", "d"]})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "too_many_style_words")
        # A rejected patch must leave the stored config exactly as it was.
        self.assertEqual(_ap.load_config()["style_words"], [])
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], False)

    def test_patch_config_requires_something_to_change(self):
        status, body = self._req("PATCH", "/api/alphas/avatar-config", {"unrelated": 1})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_body")

    def test_patch_config_is_human_only(self):
        status, body = self._req("PATCH", "/api/alphas/avatar-config",
                                 {"alpha_auto_pfp_enabled": True},
                                 headers=self._agent_headers("t-alpha", alpha_handle="rook"))
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "human_approval_required")
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], False)

    def test_patch_config_requires_authentication(self):
        status, _body = self._req("PATCH", "/api/alphas/avatar-config",
                                  {"alpha_auto_pfp_enabled": True}, headers={})
        self.assertEqual(status, 401)

    def test_patch_config_is_refused_in_demo_mode(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, body = self._req("PATCH", "/api/alphas/avatar-config",
                                     {"alpha_auto_pfp_enabled": True})
        self.assertEqual(status, 403)
        self.assertIs(_ap.load_config()["alpha_auto_pfp_enabled"], False)

    def test_get_config_stays_readable_in_demo_mode(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, body = self._req("GET", "/api/alphas/avatar-config")
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)


class TestAvatarImageRoutes(_AvatarHttpHarness):
    def test_avatar_404s_before_generation(self):
        status, body = self._req("GET", "/api/alphas/rook/avatar")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "avatar_not_generated")
        status, body = self._req("GET", "/api/alphas/rook/avatar?meta=1")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "avatar_not_generated")

    def test_avatar_serves_the_webp_with_cache_and_nosniff_headers(self):
        self._generate("rook")
        status, headers, raw, _parsed = self._req_full("GET", "/api/alphas/rook/avatar")
        self.assertEqual(status, 200)
        self.assertEqual(raw, WEBP_BYTES)
        self.assertEqual(headers["content-type"], "image/webp")
        self.assertEqual(headers["cache-control"], "public, max-age=3600")
        self.assertEqual(headers["x-content-type-options"], "nosniff")

    def test_avatar_meta_returns_the_prompt_for_the_tooltip(self):
        self._generate("rook")
        status, body = self._req("GET", "/api/alphas/rook/avatar?meta=1")
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)
        meta = body["meta"]
        self.assertEqual(meta["handle"], "rook")
        self.assertIn("Rook", meta["prompt"])
        self.assertEqual(meta["provider"], "antigravity_nano_banana")
        self.assertEqual(meta["size"], 512)

    def test_avatar_reads_need_no_credentials(self):
        self._generate("rook")
        status, _body = self._req("GET", "/api/alphas/rook/avatar", headers={})
        self.assertEqual(status, 200)

    def test_avatar_route_rejects_a_traversal_handle(self):
        for path in ("/api/alphas/../evil/avatar", "/api/alphas/..%2Fevil/avatar"):
            with self.subTest(path=path):
                status, body = self._req("GET", path)
                self.assertIn(status, (400, 404))
                if status == 400:
                    self.assertEqual(body["code"], "invalid_handle")


class TestAvatarRegenerateRoutes(_AvatarHttpHarness):
    def test_regenerate_requires_authentication(self):
        status, _body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {}, headers={})
        self.assertEqual(status, 401)

    def test_regenerate_is_refused_in_demo_mode(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, _body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
        self.assertEqual(status, 403)
        self.assertFalse(_ap.avatar_exists("rook"))

    def test_human_regenerate_forces_a_render(self):
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)
        self.assertIs(body["cached"], False)
        self.assertTrue(_ap.avatar_exists("rook"))
        self.assertEqual(_ap.get_avatar_meta("rook")["handle"], "rook")

    def test_human_regenerate_rerenders_an_existing_avatar(self):
        first = self._generate("rook")
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
        self.assertEqual(status, 200)
        self.assertIs(body["cached"], False)
        self.assertEqual(body["path"], first["path"])

    def test_regenerate_accepts_a_style_override_and_rejects_an_overage(self):
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate",
                                 {"style_words": ["ink", "wash"]})
        self.assertEqual(status, 200)
        self.assertEqual(body["meta"]["style_words"], ["ink", "wash"])
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate",
                                 {"style_words": ["a", "b", "c", "d"]})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "too_many_style_words")

    def test_alpha_may_regenerate_its_own_self_portrait(self):
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {},
                                 headers=self._agent_headers("t-rook", alpha_handle="rook"))
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)

    def test_alpha_may_not_regenerate_another_alphas_portrait(self):
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {},
                                 headers=self._agent_headers("t-neon", alpha_handle="neon"))
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "self_pfp_only")
        self.assertFalse(_ap.avatar_exists("rook"))

    def test_handleless_agent_token_is_refused_fail_closed(self):
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {},
                                 headers=self._agent_headers("t-pup-no-handle", alpha_handle=None))
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "self_pfp_only")
        self.assertFalse(_ap.avatar_exists("rook"))

    def test_patch_config_oversized_body_drains_and_returns_400(self):
        huge = b'{"style_words": ["' + (b"a" * 710_000) + b'"]}'
        status, body = self._req("PATCH", "/api/alphas/avatar-config", huge)
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_body")
        # Subsequent request still succeeds cleanly.
        status2, body2 = self._req("GET", "/api/alphas/avatar-config", headers={})
        self.assertEqual(status2, 200)
        self.assertIs(body2["ok"], True)

    def test_nano_banana_args_env_override_blocks_openrouter(self):
        with mock.patch.dict(os.environ, {"WOLFEPACK_NANO_BANANA_ARGS": '["--provider", "openrouter"]'}):
            with self.assertRaises(_ap.AvatarProviderForbiddenError):
                _ap._nano_banana_args()

    def test_regenerate_uses_the_roster_record_for_the_prompt(self):
        self.council.records = [_alpha(handle="rook", name="Rook", traits=["watchful"])]
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
        self.assertEqual(status, 200)
        self.assertIn("watchful", body["meta"]["prompt"])

    def test_regenerate_all_requires_human(self):
        self._enable()
        status, body = self._req("POST", "/api/alphas/avatars/regenerate-all", {},
                                 headers=self._agent_headers("t-alpha", alpha_handle="rook"))
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "human_approval_required")

    def test_regenerate_all_requires_authentication(self):
        status, _body = self._req("POST", "/api/alphas/avatars/regenerate-all", {}, headers={})
        self.assertEqual(status, 401)

    def test_regenerate_all_is_refused_in_demo_mode(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, _body = self._req("POST", "/api/alphas/avatars/regenerate-all", {})
        self.assertEqual(status, 403)

    def test_regenerate_all_sweeps_a_gentle_batch(self):
        self._enable()
        self.council.records = [_alpha(handle=f"a{i}") for i in range(5)]
        status, body = self._req("POST", "/api/alphas/avatars/regenerate-all", {})
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)
        self.assertEqual(body["batch"], 2)
        self.assertEqual(len(body["generated"]), 2)
        self.assertEqual(body["remaining"], 3)
        self.assertEqual(sorted(p.stem for p in self.avatars_dir.glob("*.webp")), ["a0", "a1"])

    def test_regenerate_all_refuses_while_the_toggle_is_off(self):
        self.council.records = [_alpha()]
        status, body = self._req("POST", "/api/alphas/avatars/regenerate-all", {})
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "auto_pfp_disabled")
        self.assertFalse(_ap.avatar_exists("rook"))

    def test_regenerate_all_skips_cached_alphas(self):
        self._enable()
        self._generate("rook")
        self.council.records = [_alpha(handle="rook"), _alpha(handle="neon")]
        status, body = self._req("POST", "/api/alphas/avatars/regenerate-all", {})
        self.assertEqual(status, 200)
        self.assertEqual([s["handle"] for s in body["skipped"]], ["rook"])
        self.assertEqual([g["handle"] for g in body["generated"]], ["neon"])

    def test_regenerate_tolerates_a_missing_or_malformed_body(self):
        # Both POST routes are meaningful with no body at all, and a malformed
        # one must still answer promptly: `_read_json_body` consumes the body
        # before validating it, so a naive drain afterwards would block on an
        # already-empty socket until the client timed out.
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate")
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", b"{ not json")
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)
        status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", b"[1, 2, 3]")
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)

    def test_regenerate_all_tolerates_a_malformed_body(self):
        self._enable()
        self.council.records = [_alpha()]
        status, body = self._req("POST", "/api/alphas/avatars/regenerate-all", b"{ nope")
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)

    def test_regenerate_rejects_a_traversal_handle(self):
        status, body = self._req("POST", "/api/alphas/..%2Fevil/avatar/regenerate", {})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_handle")

    def test_unrelated_alpha_paths_still_fall_through(self):
        # The delegation must not swallow the neighbouring /api/alphas routes.
        status, body = self._req("GET", "/api/alphas")
        self.assertEqual(status, 200)
        self.assertEqual([a["handle"] for a in body["alphas"]], ["rook"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
