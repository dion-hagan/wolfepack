#!/usr/bin/env python3
"""Hermetic tests for wp-l4a.5: avatar regenerate 503s + the _GEN_LOCK stall fix.

Covers, with no network call, no real ``agy`` subprocess and no image encoder:

1. **Unsupported-CLI classification.** An ``agy`` build that rejects the
   ``image generate`` vector (``Usage of agy.EXE:``, ``unknown command
   "image"``, ``flag provided but not defined``) is a structured
   ``nano_banana_unavailable`` failure — HTTP 503 — never a generic
   ``generation_failed`` 500. Generic runtime failures ("boom", empty output)
   keep their existing ``generation_failed`` contract, and the ``$0``
   Nano-Banana-only invariant (``openrouter_image_gen_forbidden`` -> 400) is
   untouched.
2. **The capability probe.** ``_probe_agy_image_support`` verdicts (True /
   False / None fail-open), its brief per-binary cache, the
   ``reset_rate_limit_state()`` cache hook, the ``WOLFEPACK_NANO_BANANA_ARGS``
   skip, and the ``default_generator`` fast-fail that never reaches the real
   invocation.
3. **The lock/stall fix.** Consecutive and concurrent *failed* regenerates
   neither stamp ``_LAST_GEN_TS`` nor sleep ``min_interval_sec`` under
   ``_GEN_LOCK``; consecutive *successful* generations still space by
   ``min_interval_sec``; the pre-lock fast-fail answers ``503`` instantly when
   ``agy`` is missing entirely.
4. **The HTTP mapping.** ``_send_pipeline_error`` answers 503 for every
   backend-unavailable code (including the ``nano_banana_unsupported`` alias)
   and a real regenerate request over the in-process server answers 503 —
   three times back-to-back without stalling.

Hermeticity: ``tests._isolation`` is installed at module import; every temp dir
lives in a ``tempfile.TemporaryDirectory``; ``WOLFEPACK_AVATARS_DIR`` /
``WOLFEPACK_AVATAR_CONFIG_PATH`` plus the ``agy`` bin / Nano-Banana-args env
vars are saved, scrubbed and restored; module globals are patched per test.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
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

# Activate the sandbox BEFORE importing any wolfeden backend module so
# module-level state paths are redirected away from live ~/.wolfepack.
_isolation.install_test_sandbox()

import avatar_pipeline as _ap  # noqa: E402
import avatar_routes as _ar  # noqa: E402
from tests.test_alpha_avatar_pipeline import (  # noqa: E402
    WEBP_BYTES,
    _AvatarHttpHarness,
    _alpha,
    _fake_generator,
)

#: Env keys the pipeline reads for the cache/config plus the ``agy`` CLI and
#: the argument-vector override. Scrubbed per test so a developer shell that
#: exports them cannot change a verdict.
_ENV_KEYS = (
    "WOLFEPACK_AVATARS_DIR",
    "WOLFEPACK_AVATAR_CONFIG_PATH",
    "WOLFEPACK_NANO_BANANA_ARGS",
    "WOLFEPACK_AGY_BIN",
    "WOLFE_AGY_BIN",
)

#: What an ``agy`` build without the ``image`` subcommand prints when invoked
#: with the default argument vector (observed live: the CLI has no ``image``
#: command at all and dumps its usage).
_USAGE_DUMP = (
    b"Usage of agy.EXE:\n"
    b"  acp\n  agent\n  agents\n  agentview\n  changelog\n  conversations\n"
    b"  help\n  install\n  login\n  logout\n  mcp\n  mic-serve\n  models\n"
    b"  plugin\n  remote-control\n  server\n  update\n  usage\n"
)


def _agy_proc(returncode: int, stderr: bytes = b"", stdout: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class _L4a5Base(unittest.TestCase):
    """Temp avatar dir + scrubbed CLI env, wired like the wp-l4a.3 base."""

    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        tmp = tempfile.TemporaryDirectory(prefix="wp-l4a-5-avatar-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        self.avatars_dir = self.tmp / "avatars"
        self.config_path = self.tmp / "avatar-config.json"
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(self.avatars_dir)
        os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = str(self.config_path)
        for key in _ENV_KEYS[2:]:
            os.environ.pop(key, None)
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
        payload = {
            "alpha_auto_pfp_enabled": True,
            "min_interval_sec": 0.0,
            "max_concurrent": 2,
        }
        payload.update(extra)
        return _ap.save_config(payload)


# ---------------------------------------------------------------------------
# 1. Unsupported-CLI classification: 503-grade, never a generic 500
# ---------------------------------------------------------------------------


class TestUnsupportedCliClassification(_L4a5Base):
    def _run_default(self, stderr: bytes, returncode: int = 1) -> dict:
        """``default_generator`` with the probe passing and the CLI mocked."""
        with mock.patch.object(_ap, "_find_agy_bin", return_value="agy-fake"), \
                mock.patch.object(_ap, "_probe_agy_image_support", return_value=True), \
                mock.patch.object(_ap.subprocess, "run",
                                  return_value=_agy_proc(returncode, stderr=stderr)):
            return _ap.default_generator("a prompt", self.tmp / "out.webp", 512)

    def test_usage_dump_is_nano_banana_unavailable(self):
        out = self._run_default(_USAGE_DUMP)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["code"], "nano_banana_unavailable")
        self.assertEqual(out["provider"], _ap.PROVIDER_NANO_BANANA)
        self.assertIn("WOLFEPACK_NANO_BANANA_ARGS", out["error"])
        self.assertFalse((self.tmp / "out.webp").exists())

    def test_unknown_command_is_nano_banana_unavailable(self):
        out = self._run_default(b'Error: unknown command "image" for "agy"')
        self.assertEqual(out["code"], "nano_banana_unavailable")
        self.assertIn("WOLFEPACK_NANO_BANANA_ARGS", out["error"])

    def test_unknown_subcommand_and_flag_rejections_are_unavailable(self):
        for stderr in (b"unknown subcommand: image",
                       b"Error: unknown flag: --provider",
                       b"flag provided but not defined: -provider",
                       b"unrecognized argument: image"):
            with self.subTest(stderr=stderr):
                out = self._run_default(stderr)
                self.assertEqual(out["code"], "nano_banana_unavailable")

    def test_generic_failure_keeps_the_generation_failed_contract(self):
        out = self._run_default(b"boom")
        self.assertIs(out["ok"], False)
        self.assertEqual(out["code"], "generation_failed")
        self.assertIn("boom", out["error"])

    def test_empty_output_keeps_the_generation_failed_contract(self):
        out = self._run_default(b"")
        self.assertEqual(out["code"], "generation_failed")
        self.assertIn("no output", out["error"])

    def test_marker_helper_separates_usage_from_runtime_errors(self):
        for text in ("Usage of agy.EXE:", 'unknown command "image"',
                     "unknown subcommand", "no such subcommand",
                     "flag provided but not defined: -x", "unknown flag: --size",
                     "unrecognized command: image", "unrecognized flag: --out"):
            with self.subTest(text=text):
                self.assertTrue(_ap._is_unsupported_agy_cli_error(text))
        for text in ("boom", "", None, "connection refused", "model refused the prompt",
                     "image generation failed internally", "unrecognized prompt token"):
            with self.subTest(text=text):
                self.assertFalse(_ap._is_unsupported_agy_cli_error(text))


# ---------------------------------------------------------------------------
# 2. The capability probe: verdicts, cache, env skip, fast-fail integration
# ---------------------------------------------------------------------------


class TestCapabilityProbe(_L4a5Base):
    def test_probe_false_on_usage_output_and_cached(self):
        with mock.patch.object(_ap.subprocess, "run",
                               return_value=_agy_proc(1, stderr=_USAGE_DUMP)) as run:
            self.assertIs(_ap._probe_agy_image_support("agy-fake"), False)
            # Cached: the second probe within the TTL never re-spawns.
            self.assertIs(_ap._probe_agy_image_support("agy-fake"), False)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args_list[0].args[0], ["agy-fake", "image", "--help"])

    def test_probe_true_on_clean_help_and_cached(self):
        with mock.patch.object(_ap.subprocess, "run",
                               return_value=_agy_proc(0, stdout=b"agy image generate --help\n")) as run:
            self.assertIs(_ap._probe_agy_image_support("agy-fake"), True)
            self.assertIs(_ap._probe_agy_image_support("agy-fake"), True)
        self.assertEqual(run.call_count, 1)

    def test_probe_is_unknown_and_uncached_without_a_signature(self):
        with mock.patch.object(_ap.subprocess, "run",
                               return_value=_agy_proc(1, stderr=b"connection refused")) as run:
            self.assertIsNone(_ap._probe_agy_image_support("agy-fake"))
            self.assertIsNone(_ap._probe_agy_image_support("agy-fake"))
        self.assertEqual(run.call_count, 2)

    def test_probe_spawn_failure_is_unknown_and_fail_open(self):
        with mock.patch.object(_ap.subprocess, "run", side_effect=OSError("spawn failed")) as run:
            self.assertIsNone(_ap._probe_agy_image_support("agy-fake"))
        self.assertEqual(run.call_count, 1)

    def test_reset_rate_limit_state_clears_the_probe_cache(self):
        with mock.patch.object(_ap.subprocess, "run",
                               return_value=_agy_proc(1, stderr=_USAGE_DUMP)) as run:
            self.assertIs(_ap._probe_agy_image_support("agy-fake"), False)
            _ap.reset_rate_limit_state()
            self.assertIs(_ap._probe_agy_image_support("agy-fake"), False)
        self.assertEqual(run.call_count, 2)

    def test_default_generator_skips_the_probe_when_args_are_overridden(self):
        os.environ["WOLFEPACK_NANO_BANANA_ARGS"] = '["print", "{prompt_file}"]'
        with mock.patch.object(_ap, "_find_agy_bin", return_value="agy-fake"), \
                mock.patch.object(_ap.subprocess, "run",
                                  return_value=_agy_proc(1, stderr=b"boom")) as run:
            out = _ap.default_generator("a prompt", self.tmp / "out.webp", 512)
        self.assertEqual(out["code"], "generation_failed")
        # One invocation only: the custom vector is not probed as `image --help`.
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args_list[0].args[0][:2], ["agy-fake", "print"])

    def test_default_generator_uses_headless_print_mode_without_image_probe(self):
        with mock.patch.object(_ap, "_find_agy_bin", return_value="agy-fake"), \
                mock.patch.object(_ap.subprocess, "run",
                                  return_value=_agy_proc(1, stderr=_USAGE_DUMP)) as run:
            out = _ap.default_generator("a prompt", self.tmp / "out.webp", 512)
        self.assertEqual(out["code"], "nano_banana_unavailable")
        self.assertIn("WOLFEPACK_NANO_BANANA_ARGS", out["error"])
        # Single invocation using real headless print-mode flags (no dead `image --help`).
        self.assertEqual(run.call_count, 1)
        cmd = run.call_args_list[0].args[0]
        self.assertEqual(cmd[0], "agy-fake")
        self.assertNotIn("image", cmd)
        self.assertIn("--input-format", cmd)
        self.assertIn("--output-format", cmd)
        self.assertIs(run.call_args_list[0].kwargs.get("shell"), False)
        self.assertFalse((self.tmp / "out.webp").exists())


# ---------------------------------------------------------------------------
# 3. The _GEN_LOCK / min_interval stall fix
# ---------------------------------------------------------------------------


class TestLockStallFix(_L4a5Base):
    @staticmethod
    def _failing_generator(prompt, out_path, size=512):
        return {"ok": False, "code": "nano_banana_unavailable", "error": "no agy support"}

    def test_consecutive_failures_never_sleep_or_stamp(self):
        self._enable(min_interval_sec=15.0)
        with mock.patch.object(_ap.time, "sleep") as slept:
            for i in range(3):
                out = _ap.generate_alpha_avatar(
                    _alpha(handle=f"fail{i}"), force=True,
                    generator_fn=self._failing_generator)
                self.assertIs(out["ok"], False)
        self.assertEqual(slept.call_args_list, [])
        self.assertEqual(_ap._LAST_GEN_TS, 0.0)

    def test_concurrent_failures_never_sleep_under_the_lock(self):
        self._enable(min_interval_sec=15.0)
        outcomes: list = []

        def _work(i: int):
            outcomes.append(_ap.generate_alpha_avatar(
                _alpha(handle=f"c{i}"), force=True, generator_fn=self._failing_generator))

        with mock.patch.object(_ap.time, "sleep") as slept:
            threads = [threading.Thread(target=_work, args=(i,)) for i in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        self.assertEqual(slept.call_args_list, [])
        self.assertEqual(_ap._LAST_GEN_TS, 0.0)
        self.assertEqual(len(outcomes), 3)
        for out in outcomes:
            self.assertIs(out["ok"], False)

    def test_missing_agy_fast_fails_before_the_lock_and_never_sleeps(self):
        self._enable(min_interval_sec=15.0)
        with mock.patch.object(_ap, "_find_agy_bin", return_value=None), \
                mock.patch.object(_ap.time, "sleep") as slept:
            for i in range(3):
                out = _ap.generate_alpha_avatar(_alpha(handle=f"noagy{i}"), force=True)
                self.assertIs(out["ok"], False)
                self.assertEqual(out["code"], "nano_banana_unavailable")
                self.assertEqual(out["handle"], f"noagy{i}")
        self.assertEqual(slept.call_args_list, [])
        self.assertEqual(_ap._LAST_GEN_TS, 0.0)

    def test_successful_generations_still_space_by_min_interval(self):
        self._enable(min_interval_sec=15.0)
        with mock.patch.object(_ap.time, "sleep") as slept:
            first = _ap.generate_alpha_avatar(_alpha(handle="ok1"), force=True,
                                              generator_fn=_fake_generator)
            second = _ap.generate_alpha_avatar(_alpha(handle="ok2"), force=True,
                                               generator_fn=_fake_generator)
        self.assertIs(first["ok"], True)
        self.assertIs(second["ok"], True)
        self.assertEqual(len(slept.call_args_list), 1)
        self.assertGreater(slept.call_args_list[0].args[0], 0.0)
        self.assertLessEqual(slept.call_args_list[0].args[0], 15.0)
        self.assertGreater(_ap._LAST_GEN_TS, 0.0)

    def test_a_failure_between_successes_paces_only_from_the_success(self):
        self._enable(min_interval_sec=15.0)
        with mock.patch.object(_ap.time, "sleep") as slept:
            r1 = _ap.generate_alpha_avatar(_alpha(handle="f1"), force=True,
                                           generator_fn=self._failing_generator)
            r2 = _ap.generate_alpha_avatar(_alpha(handle="s1"), force=True,
                                           generator_fn=_fake_generator)
            r3 = _ap.generate_alpha_avatar(_alpha(handle="f2"), force=True,
                                           generator_fn=self._failing_generator)
        self.assertIs(r1["ok"], False)
        self.assertIs(r2["ok"], True)
        self.assertIs(r3["ok"], False)
        # The first failure did not pace the success; the success paced the
        # third call (spacing is measured from the last real render).
        self.assertEqual(len(slept.call_args_list), 1)

    def test_timestamp_is_stamped_only_after_a_success(self):
        self._enable()
        _ap.generate_alpha_avatar(_alpha(handle="x1"), force=True,
                                  generator_fn=self._failing_generator)
        self.assertEqual(_ap._LAST_GEN_TS, 0.0)
        _ap.generate_alpha_avatar(_alpha(handle="x2"), force=True,
                                  generator_fn=_fake_generator)
        self.assertGreater(_ap._LAST_GEN_TS, 0.0)
        _ap.reset_rate_limit_state()
        self.assertEqual(_ap._LAST_GEN_TS, 0.0)


# ---------------------------------------------------------------------------
# 4. HTTP mapping: backend-unavailable codes are 503, the $0 guard stays 400
# ---------------------------------------------------------------------------


class _RecordingHandler:
    """The slice of ``WolfeDenHandler`` ``_send_pipeline_error`` touches."""

    def __init__(self):
        self.calls: list[tuple[int, dict]] = []

    def _json(self, status: int, body: dict) -> None:
        self.calls.append((status, body))


class TestPipelineErrorMapping(unittest.TestCase):
    def _map(self, code: str) -> tuple[int, dict]:
        handler = _RecordingHandler()
        _ar._send_pipeline_error(handler, {"ok": False, "code": code, "error": "boom"})
        self.assertEqual(len(handler.calls), 1)
        return handler.calls[0]

    def test_backend_unavailable_codes_are_all_503(self):
        for code in ("nano_banana_unavailable", "nano_banana_unsupported",
                     "webp_encoder_unavailable", "generation_timeout"):
            with self.subTest(code=code):
                status, body = self._map(code)
                self.assertEqual(status, 503)
                self.assertEqual(body["code"], code)
                self.assertIs(body["ok"], False)

    def test_forbidden_provider_stays_400(self):
        status, body = self._map("openrouter_image_gen_forbidden")
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "openrouter_image_gen_forbidden")

    def test_disabled_toggle_is_403_and_generic_failure_500(self):
        status, _body = self._map("auto_pfp_disabled")
        self.assertEqual(status, 403)
        status, body = self._map("generation_failed")
        self.assertEqual(status, 500)
        self.assertEqual(body["code"], "generation_failed")


def _unavailable_generator(prompt, out_path, size=512):
    """A generator stand-in reporting the unsupported-CLI failure."""
    return {
        "ok": False,
        "code": "nano_banana_unavailable",
        "error": "the installed `agy` CLI does not support the Nano Banana "
                 "`image generate` command",
        "provider": _ap.PROVIDER_NANO_BANANA,
    }


def _rogue_provider_generator(prompt, out_path, size=512):
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(WEBP_BYTES)
    return {"ok": True, "provider": "openrouter"}


class TestRegenerateUnavailableRoutes(_AvatarHttpHarness):
    def test_regenerate_answers_503_when_nano_banana_is_unavailable(self):
        with mock.patch.object(_ap, "default_generator", new=_unavailable_generator):
            status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
        self.assertEqual(status, 503)
        self.assertEqual(body["code"], "nano_banana_unavailable")
        self.assertIs(body["ok"], False)
        self.assertFalse(_ap.avatar_exists("rook"))

    def test_three_consecutive_failed_regenerates_never_stall(self):
        # The bug report's exact shape: five clicks, each 500 after 10-36s.
        # With min_interval_sec=15 the first failure must not pace the others.
        _ap.save_config({"min_interval_sec": 15.0})
        with mock.patch.object(_ap, "default_generator", new=_unavailable_generator), \
                mock.patch.object(_ap.time, "sleep") as slept:
            for _ in range(3):
                status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
                self.assertEqual(status, 503)
                self.assertEqual(body["code"], "nano_banana_unavailable")
        self.assertEqual(slept.call_args_list, [])
        self.assertEqual(_ap._LAST_GEN_TS, 0.0)

    def test_forbidden_provider_regenerate_still_answers_400(self):
        # The $0 invariant survives the 503 work: a paid provider is a 400.
        with mock.patch.object(_ap, "default_generator", new=_rogue_provider_generator):
            status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "openrouter_image_gen_forbidden")
        self.assertFalse(_ap.avatar_exists("rook"))


class TestHarnessHermeticity(_AvatarHttpHarness):
    def test_patched_default_generator_renders_even_without_agy(self):
        # The harness patches default_generator; with agy absent the pipeline
        # must still render through the stub instead of pre-lock fast-failing,
        # so the suite is hermetic on machines without the CLI installed.
        with mock.patch.object(_ap, "_find_agy_bin", return_value=None):
            status, body = self._req("POST", "/api/alphas/rook/avatar/regenerate", {})
        self.assertEqual(status, 200)
        self.assertIs(body["ok"], True)
        self.assertTrue(_ap.avatar_exists("rook"))


if __name__ == "__main__":
    unittest.main(verbosity=2)