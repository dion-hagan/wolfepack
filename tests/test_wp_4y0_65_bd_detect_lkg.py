#!/usr/bin/env python3
"""Hermetic tests for wp-4y0.65: bd CLI detection last-known-good degradation.

Covers:

1. ``DETECT_BD_CACHE_TTL_SEC`` is >= 1800 (30 min) and ``DETECT_BD_TIMEOUT_BACKOFF_SEC``
   (60s) is exported in ``__all__``; fresh cache hits avoid re-probing;
   ``clear_beads_read_cache()`` clears the detect cache.
2. Expired cache + ``subprocess.TimeoutExpired`` returns the last-known-good result
   (``available: True``, ``stale: True``, original version, ``error: None``) and
   re-stamps the cache with the bounded backoff: calls inside the window do not
   re-invoke the runner; after the window elapses a healthy probe clears ``stale``
   and refreshes.
3. Expired cache + ``FileNotFoundError`` / binary missing from PATH / ``OSError`` /
   non-zero exit / empty output invalidate the cache entry and report unavailable
   honestly (hard errors never degrade to a stale "available").
4. A true cold-start ``TimeoutExpired`` (no prior detection) still returns
   ``available: False`` with a "timed out" error.
5. ``resolve_bd_command`` stays BEFORE the cache lookup: a binary deleted from
   PATH reports unavailable immediately without re-probing.
6. ``formatCockpitBdBannerHtml(cli)`` in index.html: static wiring check plus
   Node behaviour — "not found on PATH" shows the install hint, a timeout shows
   the escaped error text instead of "not detected on PATH", and XSS payloads in
   ``error``/``install_hint`` are escaped.

Hermeticity: the ``tests._isolation`` sandbox is installed at module import;
every runner is an in-process fake (no subprocess, no PATH dependence, no
network); ``WOLFEPACK_BD_BIN`` is popped under ``mock.patch.dict`` where PATH
resolution is exercised; the detect cache is cleared before and after each test.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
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

import beads_store as _beads_store  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
NODE = shutil.which("node")

BD_STUB = ["bd-stub"]
HEALTHY_VERSION = "bd version 9.9.9-lkg"
REFRESHED_VERSION = "bd version 10.0.0-refresh"
DEFAULT_HINT = "go install github.com/gastownhall/beads/cmd/bd@latest"


class _ModeRunner:
    """In-process fake runner whose behaviour is switched per test phase.

    One runner object per scenario keeps the detect cache key (argv + id(runner))
    stable, so a seeded healthy entry stays discoverable across phase switches.
    """

    def __init__(self):
        self.calls: list[list[str]] = []
        self.mode = "healthy"
        self.version = HEALTHY_VERSION

    def __call__(self, argv, cwd, timeout):
        self.calls.append(list(argv))
        mode = self.mode
        if mode == "healthy":
            return (0, self.version + "\n", "")
        if mode == "timeout":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        if mode == "filenotfound":
            raise FileNotFoundError("bd executable not found")
        if mode == "oserror":
            raise OSError("access denied")
        if mode == "nonzero":
            return (1, "", "boom")
        if mode == "empty":
            return (0, "", "")
        raise AssertionError("unknown runner mode: " + mode)


class DetectLkgTestBase(unittest.TestCase):
    """Cache-hygiene scaffolding: clear the detect cache around every test."""

    def setUp(self) -> None:
        _beads_store.clear_beads_read_cache()
        self.addCleanup(_beads_store.clear_beads_read_cache)

    def cached_keys(self):
        with _beads_store._CACHE_LOCK:
            return list(_beads_store._CLI_DETECT_CACHE.keys())

    def cached_payload(self, cli_key):
        with _beads_store._CACHE_LOCK:
            entry = _beads_store._CLI_DETECT_CACHE.get(cli_key)
            return None if entry is None else entry[1]

    def age_entry(self, cli_key, extra=1.0):
        """Age the cached detect entry past the TTL (simulates expiry)."""
        ttl = float(_beads_store.DETECT_BD_CACHE_TTL_SEC)
        with _beads_store._CACHE_LOCK:
            stored_at, payload = _beads_store._CLI_DETECT_CACHE[cli_key]
            _beads_store._CLI_DETECT_CACHE[cli_key] = (stored_at - ttl - extra, payload)

    def seed_healthy(self, runner=None):
        """Run one healthy detection; returns (runner, its single cache key)."""
        runner = runner or _ModeRunner()
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertTrue(result["available"], result)
        keys = self.cached_keys()
        self.assertEqual(len(keys), 1, keys)
        return runner, keys[0]


# --- 1. TTL, constants and cache-hit behaviour -------------------------------------


class TestDetectCacheTtl(DetectLkgTestBase):
    def test_ttl_and_backoff_constants(self):
        self.assertGreaterEqual(float(_beads_store.DETECT_BD_CACHE_TTL_SEC), 1800.0)
        self.assertEqual(float(_beads_store.DETECT_BD_TIMEOUT_BACKOFF_SEC), 60.0)
        self.assertIn("DETECT_BD_CACHE_TTL_SEC", _beads_store.__all__)
        self.assertIn("DETECT_BD_TIMEOUT_BACKOFF_SEC", _beads_store.__all__)

    def test_cold_cockpit_probe_bound_intact(self):
        # test_cold_cockpit_health_timeout_bound_degrades_gracefully depends on
        # the cold-route probe staying bounded by min(DETECT_BD_TIMEOUT_SEC, 3.0).
        src = (WOLFEDEN_DIR / "beads_store.py").read_text(encoding="utf-8")
        self.assertIn("timeout=min(DETECT_BD_TIMEOUT_SEC, 3.0)", src)

    def test_fresh_cache_hit_avoids_reprobe(self):
        runner = _ModeRunner()
        for _ in range(5):
            result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
            self.assertTrue(result["available"])
            self.assertEqual(result["version"], HEALTHY_VERSION)
            self.assertFalse(result.get("stale"))
            self.assertIsNone(result["error"])
        self.assertEqual(len(runner.calls), 1, runner.calls)
        self.assertEqual(runner.calls[0][-1], "--version")

    def test_clear_beads_read_cache_clears_detect_cache(self):
        runner = _ModeRunner()
        _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertEqual(len(self.cached_keys()), 1)
        _beads_store.clear_beads_read_cache()
        self.assertEqual(self.cached_keys(), [])
        _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertEqual(len(runner.calls), 2)


# --- 2. Timeout degrades to last-known-good with bounded backoff -------------------


class TestTimeoutDegradesToLastKnownGood(DetectLkgTestBase):
    def test_expired_cache_timeout_returns_stale_good_with_backoff(self):
        runner, cli_key = self.seed_healthy()
        self.age_entry(cli_key)
        runner.mode = "timeout"
        ttl = float(_beads_store.DETECT_BD_CACHE_TTL_SEC)
        backoff = float(_beads_store.DETECT_BD_TIMEOUT_BACKOFF_SEC)
        t_before = time.monotonic()
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        t_after = time.monotonic()
        # Last-known-good is returned, flagged stale, honestly error-free.
        self.assertTrue(result["available"])
        self.assertTrue(result["stale"])
        self.assertEqual(result["version"], HEALTHY_VERSION)
        self.assertIsNone(result["error"])
        self.assertEqual(result["path"], "bd-stub")
        self.assertEqual(len(runner.calls), 2, runner.calls)  # one probe attempted
        # The entry survives with the bounded retry backoff re-stamp:
        # stored_at == now - ttl + backoff (works even when uptime < ttl).
        with _beads_store._CACHE_LOCK:
            stored_at = _beads_store._CLI_DETECT_CACHE[cli_key][0]
        expected_lo = t_before - ttl + backoff
        expected_hi = t_after - ttl + backoff
        self.assertGreaterEqual(stored_at, expected_lo - 0.5)
        self.assertLessEqual(stored_at, expected_hi + 0.5)
        self.assertTrue(self.cached_payload(cli_key).get("stale"))
        # Inside the backoff window: a cache hit serves the stale-good result
        # WITHOUT re-invoking the runner.
        calls_at_stale = len(runner.calls)
        hit = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertEqual(len(runner.calls), calls_at_stale)
        self.assertTrue(hit["available"])
        self.assertTrue(hit["stale"])
        self.assertEqual(hit["version"], HEALTHY_VERSION)
        self.assertIsNone(hit["error"])

    def test_backoff_expiry_healthy_probe_clears_stale_and_refreshes(self):
        runner, cli_key = self.seed_healthy()
        self.age_entry(cli_key)
        runner.mode = "timeout"
        stale = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertTrue(stale["stale"])
        # Simulate the backoff window elapsing: age the re-stamped entry past
        # the TTL again so the next probe runs.
        self.age_entry(cli_key)
        runner.mode = "healthy"
        runner.version = REFRESHED_VERSION
        calls_before = len(runner.calls)
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertEqual(len(runner.calls), calls_before + 1, runner.calls)
        self.assertTrue(result["available"])
        self.assertFalse(result.get("stale"))
        self.assertEqual(result["version"], REFRESHED_VERSION)
        self.assertIsNone(result["error"])
        # The fresh payload replaces the stale one; the next call is a cache hit.
        payload = self.cached_payload(cli_key)
        self.assertIsNotNone(payload)
        self.assertFalse(payload.get("stale"))
        calls_after = len(runner.calls)
        again = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertEqual(len(runner.calls), calls_after)
        self.assertEqual(again["version"], REFRESHED_VERSION)
        self.assertFalse(again.get("stale"))


# --- 3. Hard errors still invalidate and surface honestly --------------------------


class TestHardErrorsInvalidateCache(DetectLkgTestBase):
    def test_expired_cache_filenotfound_invalidates(self):
        runner, cli_key = self.seed_healthy()
        self.age_entry(cli_key)
        runner.mode = "filenotfound"
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertFalse(result["available"])
        self.assertIsNone(result["version"])
        self.assertEqual(result["error"], "bd executable not found on PATH")
        self.assertIn("gastownhall/beads", result["install_hint"])
        self.assertEqual(self.cached_keys(), [])

    def test_expired_cache_oserror_invalidates(self):
        runner, cli_key = self.seed_healthy()
        self.age_entry(cli_key)
        runner.mode = "oserror"
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertFalse(result["available"])
        self.assertIn("could not be run", result["error"])
        self.assertIn("access denied", result["error"])
        self.assertEqual(self.cached_keys(), [])

    def test_expired_cache_nonzero_exit_invalidates(self):
        runner, cli_key = self.seed_healthy()
        self.age_entry(cli_key)
        runner.mode = "nonzero"
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertFalse(result["available"])
        self.assertIn("exited 1", result["error"])
        self.assertIn("boom", result["error"])
        self.assertEqual(self.cached_keys(), [])

    def test_expired_cache_empty_output_invalidates(self):
        runner, cli_key = self.seed_healthy()
        self.age_entry(cli_key)
        runner.mode = "empty"
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertFalse(result["available"])
        self.assertIn("exited 0 with empty output", result["error"])
        self.assertEqual(self.cached_keys(), [])

    def test_resolve_before_cache_missing_path_reports_unavailable(self):
        # A binary deleted/uninstalled from PATH must report unavailable
        # immediately (resolve runs before the cache lookup) without re-probing.
        runner = _ModeRunner()
        fake_path = str(pathlib.Path(tempfile.gettempdir()) / "wp-4y0-65-fake" / "bd.exe")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WOLFEPACK_BD_BIN", None)
            with mock.patch.object(_beads_store.shutil, "which", return_value=fake_path):
                first = _beads_store.detect_beads_cli(runner=runner)
                self.assertTrue(first["available"])
                self.assertEqual(first["path"], fake_path)
                keys = self.cached_keys()
                self.assertEqual(len(keys), 1)
                cli_key = keys[0]
                self.assertEqual(cli_key[0], (fake_path,))
                self.age_entry(cli_key)
                calls_before = len(runner.calls)
            with mock.patch.object(_beads_store.shutil, "which", return_value=None):
                gone = _beads_store.detect_beads_cli(runner=runner)
        self.assertFalse(gone["available"])
        self.assertIsNone(gone["path"])
        self.assertEqual(gone["error"], "bd executable not found on PATH")
        self.assertEqual(len(runner.calls), calls_before, "cache must not trigger a probe")


# --- 4. True cold start still degrades ---------------------------------------------


class TestColdStartTimeout(DetectLkgTestBase):
    def test_cold_timeout_still_reports_unavailable(self):
        runner = _ModeRunner()
        runner.mode = "timeout"
        result = _beads_store.detect_beads_cli(bd_bin=BD_STUB, runner=runner)
        self.assertFalse(result["available"])
        self.assertIsNone(result["version"])
        self.assertIn("timed out", result["error"])
        self.assertIn(
            f"bd --version timed out after {_beads_store.DETECT_BD_TIMEOUT_SEC:g}s",
            result["error"],
        )
        self.assertEqual(self.cached_keys(), [])


# --- 5. Cockpit banner formatter (static wiring + Node behaviour) -------------------


class TestCockpitBdBannerFormatter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def _extract_block(self, marker):
        """Extract ``marker``'s brace-balanced block from the index.html source."""
        start = self.html.find(marker)
        self.assertNotEqual(start, -1, "marker not found in index.html: %s" % marker)
        open_pos = self.html.find("{", start)
        self.assertNotEqual(open_pos, -1)
        depth = 0
        for i in range(open_pos, len(self.html)):
            ch = self.html[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return self.html[start:i + 1]
        self.fail("unbalanced braces while extracting %s" % marker)

    def test_static_source_wiring(self):
        self.assertIn("const formatCockpitBdBannerHtml = function (cli) {", self.html)
        # Existing DOM ids stay intact.
        for needle in ('id="cockpitBdBanner"', 'id="cockpitBdBannerText"', 'id="cockpitBdBannerDismiss"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.html)
        # The banner block routes its text through the formatter, keeping the
        # dismiss gate and the flex/none display switch.
        self.assertIn(
            "const showBanner = cli.available === false && !cockpit.bdBannerDismissed;",
            self.html,
        )
        self.assertIn('banner.style.display = showBanner ? "flex" : "none";', self.html)
        self.assertIn("bannerText.innerHTML = formatCockpitBdBannerHtml(cli);", self.html)

    @unittest.skipUnless(NODE, "node is not installed")
    def test_banner_formatter_behavior_in_node(self):
        esc_src = self._extract_block("function esc(str)")
        helper_src = self._extract_block("const formatCockpitBdBannerHtml = function (cli)")
        js = f"""
function assertContains(hay, needle, msg) {{
  if (hay.indexOf(needle) === -1) throw new Error(msg + ": got " + JSON.stringify(hay) + " missing " + JSON.stringify(needle));
}}
function assertNotContains(hay, needle, msg) {{
  if (hay.indexOf(needle) !== -1) throw new Error(msg + ": got " + JSON.stringify(hay) + " unexpectedly contains " + JSON.stringify(needle));
}}
{esc_src}
{helper_src}
const DEFAULT_HINT = {DEFAULT_HINT!r};
const notFound = formatCockpitBdBannerHtml({{ available: false, error: "bd executable not found on PATH", install_hint: DEFAULT_HINT }});
assertContains(notFound, "not detected on PATH", "not-found wording");
assertContains(notFound, DEFAULT_HINT, "install hint shown");
const noError = formatCockpitBdBannerHtml({{ available: false }});
assertContains(noError, "not detected on PATH", "empty error falls back to not-found wording");
assertContains(noError, DEFAULT_HINT, "default hint when install_hint missing");
const nullCli = formatCockpitBdBannerHtml(null);
assertContains(nullCli, "not detected on PATH", "null cli falls back to not-found wording");
const timeoutHtml = formatCockpitBdBannerHtml({{ available: false, error: "bd --version timed out after 3s", install_hint: DEFAULT_HINT }});
assertContains(timeoutHtml, "CLI unavailable:", "timeout renders unavailable wording");
assertContains(timeoutHtml, "bd --version timed out after 3s", "timeout error text shown");
assertNotContains(timeoutHtml, "not detected on PATH", "timeout must not claim not-detected");
const xssErr = formatCockpitBdBannerHtml({{ available: false, error: "<img src=x onerror=alert(1)>" }});
assertContains(xssErr, "&lt;img src=x onerror=alert(1)&gt;", "error XSS escaped");
assertNotContains(xssErr, "<img", "no raw img tag from error");
const xssHint = formatCockpitBdBannerHtml({{ available: false, error: "bd executable not found on PATH", install_hint: "<script>alert(2)</script>" }});
assertNotContains(xssHint, "<script>", "no raw script tag from hint");
assertContains(xssHint, "&lt;script&gt;alert(2)&lt;/script&gt;", "hint XSS escaped");
console.log("WP_4Y065_BANNER_OK");
"""
        with tempfile.TemporaryDirectory(prefix="wp-4y065-node-") as tmp:
            script = pathlib.Path(tmp) / "banner.js"
            script.write_text(js, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(script)], capture_output=True, text=True, timeout=60
            )
        self.assertEqual(proc.returncode, 0, f"Node test failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("WP_4Y065_BANNER_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()