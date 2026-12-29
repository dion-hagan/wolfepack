"""Hermetic tests for wp-06a.48 — Halo Hue Schedule Phase 1.

Covers:
- Allowlisted signal/bound/target validation & shell-injection rejection.
- D-2A Quiet Hours (22:00-07:00 local) muting & P0 desk-only downshift.
- Atomic Zone C CooldownLedger (per-incident dedupe, 30s min_gap_sec, dry_run).
- HueAlertsAdapter standby_degraded fallback (missing CLI, timeout, offline).
- HTTP routes GET /api/hue/status and POST /api/hue/trigger (auth, DEMO_MODE, 400/403).
- Zone B plugins/local.hue-alerts/plugin.json manifest + 3-gate export cleanliness.

Zero live ``hue`` invocations and zero reads of ``~/.halo/hue-bridge.json``.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

TESTS_DIR = REPO_ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import _isolation  # noqa: E402, F401  (installs sandbox automatically on import)
import hue_alerts  # noqa: E402
import hue_alerts_routes  # noqa: E402
import plugin_contracts  # noqa: E402
import plugin_export  # noqa: E402


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeHandler:
    """Minimal HTTP handler double for ``hue_alerts_routes`` tests."""

    def __init__(self, *, body: dict | str | None = None, caller: dict | None = None) -> None:
        self._raw_body = body
        self._caller = caller if caller is not None else {"kind": "human", "authenticated": True}
        self.status_code: int | None = None
        self.payload: dict | None = None
        self.drained = False
        raw_len = 0
        if body is not None:
            raw_len = len(body if isinstance(body, str) else json.dumps(body))
        self.headers = {"Content-Length": str(raw_len)}

    def _require_authenticated_caller(self, *, drain_body: bool = False):
        if not self._caller or not self._caller.get("authenticated"):
            if drain_body:
                self._drain_unread_body()
            self._json(401, {"error": "auth required", "code": "human_auth_required"})
            return None
        return self._caller

    def _drain_unread_body(self) -> None:
        self.drained = True

    def _read_json_body(self, *, max_bytes: int = 16_384):
        if isinstance(self._raw_body, str):
            return json.loads(self._raw_body)
        if self._raw_body is None:
            return {}
        return self._raw_body

    def _json(self, code: int, payload: dict) -> None:
        self.status_code = code
        self.payload = payload


class TestArgvAllowlistAndClamping(unittest.TestCase):
    def test_defaults_and_allowed_signals(self) -> None:
        for sig in ("attention", "celebrate", "calm"):
            argv = hue_alerts.build_hue_alert_argv(signal=sig)
            self.assertEqual(argv, ["hue", "alert", sig, "--cycles", "3", "--if-on"])
            self.assertNotIn("--no-restore", argv)
        inc = hue_alerts.build_hue_alert_argv(signal="incident")
        self.assertEqual(inc, ["hue", "alert", "incident", "--cycles", "3"])
        self.assertNotIn("--if-on", inc)

    def test_non_incident_always_forces_if_on(self) -> None:
        argv = hue_alerts.build_hue_alert_argv(signal="celebrate", if_on=False, cycles=2)
        self.assertIn("--if-on", argv)

    def test_cycles_and_duration_bounds_and_mutual_exclusion(self) -> None:
        self.assertEqual(
            hue_alerts.build_hue_alert_argv(signal="calm", cycles=1),
            ["hue", "alert", "calm", "--cycles", "1", "--if-on"],
        )
        self.assertEqual(
            hue_alerts.build_hue_alert_argv(signal="calm", cycles=6),
            ["hue", "alert", "calm", "--cycles", "6", "--if-on"],
        )
        self.assertEqual(
            hue_alerts.build_hue_alert_argv(signal="attention", duration_sec=1),
            ["hue", "alert", "attention", "--duration", "1", "--if-on"],
        )
        self.assertEqual(
            hue_alerts.build_hue_alert_argv(signal="attention", duration_sec=60),
            ["hue", "alert", "attention", "--duration", "60", "--if-on"],
        )
        for bad_cycles in (0, -1, 7, 999, True, False, 2.5, "3"):
            with self.assertRaises(ValueError, msg=f"cycles={bad_cycles!r} should fail"):
                hue_alerts.build_hue_alert_argv(signal="attention", cycles=bad_cycles)
        for bad_dur in (0, -5, 61, 300, True, "10"):
            with self.assertRaises(ValueError, msg=f"duration_sec={bad_dur!r} should fail"):
                hue_alerts.build_hue_alert_argv(signal="attention", duration_sec=bad_dur)
        with self.assertRaises(ValueError):
            hue_alerts.build_hue_alert_argv(signal="attention", cycles=2, duration_sec=10)

    def test_rejects_disallowed_signals_flags_and_injection(self) -> None:
        for bad_sig in ("pair", "apply", "color", "list", "--no-restore", "incident; rm -rf /", "", 123):
            with self.assertRaises(ValueError, msg=f"signal={bad_sig!r} should fail"):
                hue_alerts.build_hue_alert_argv(signal=bad_sig)

        for bad_targets in (
            ["-t"],
            ["--no-restore"],
            ["Desk 1; rm -rf /"],
            "Desk 1 && whoami",
            ["$(calc)"],
            ["Desk|1"],
            [],
            [""],
            "   ",
        ):
            with self.assertRaises(ValueError, msg=f"targets={bad_targets!r} should fail"):
                hue_alerts.build_hue_alert_argv(signal="attention", targets=bad_targets)

    def test_dry_run_flag_appended(self) -> None:
        argv = hue_alerts.build_hue_alert_argv(signal="celebrate", targets=["Desk 1", "Desk 2"], cycles=2, dry_run=True)
        self.assertEqual(
            argv,
            ["hue", "alert", "celebrate", "--target", "Desk 1,Desk 2", "--cycles", "2", "--if-on", "--dry-run"],
        )


class TestQuietHoursPolicy(unittest.TestCase):
    def test_midnight_wrap(self) -> None:
        self.assertTrue(hue_alerts.is_quiet_hours(datetime(2026, 12, 28, 22, 0)))
        self.assertTrue(hue_alerts.is_quiet_hours(datetime(2026, 12, 28, 23, 30)))
        self.assertTrue(hue_alerts.is_quiet_hours(datetime(2026, 12, 29, 0, 15)))
        self.assertTrue(hue_alerts.is_quiet_hours(datetime(2026, 12, 29, 6, 59)))
        self.assertFalse(hue_alerts.is_quiet_hours(datetime(2026, 12, 29, 7, 0)))
        self.assertFalse(hue_alerts.is_quiet_hours(datetime(2026, 12, 29, 14, 0)))
        self.assertFalse(hue_alerts.is_quiet_hours(datetime(2026, 12, 28, 21, 59)))

    def test_2300_mutes_non_incident_and_downshifts_p0(self) -> None:
        late = datetime(2026, 12, 28, 23, 0)
        for sig in ("celebrate", "attention", "calm"):
            pol = hue_alerts.evaluate_alert_policy(signal=sig, now_local=late)
            self.assertFalse(pol["allowed"])
            self.assertEqual(pol["reason"], "quiet_hours_muted")
            self.assertIsNone(pol["argv"])

        p0 = hue_alerts.evaluate_alert_policy(signal="incident", now_local=late)
        self.assertTrue(p0["allowed"])
        self.assertTrue(p0["downshifted"])
        self.assertEqual(p0["argv"], ["hue", "alert", "incident", "--target", "Desk 1,Desk 2", "--cycles", "3"])
        self.assertNotIn("--if-on", p0["argv"])

        p0_explicit = hue_alerts.evaluate_alert_policy(signal="incident", targets=["Studio"], now_local=late)
        self.assertTrue(p0_explicit["allowed"])
        self.assertFalse(p0_explicit["downshifted"])
        self.assertEqual(p0_explicit["argv"], ["hue", "alert", "incident", "--target", "Studio", "--cycles", "3"])

    def test_1400_allows_with_if_on(self) -> None:
        day = datetime(2026, 12, 28, 14, 0)
        pol = hue_alerts.evaluate_alert_policy(signal="celebrate", if_on=False, now_local=day)
        self.assertTrue(pol["allowed"])
        self.assertTrue(pol["if_on"])
        self.assertIn("--if-on", pol["argv"])


class TestCooldownLedger(unittest.TestCase):
    def test_atomic_dedupe_min_gap_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "cooldowns.json"
            ledger = hue_alerts.CooldownLedger(path)

            # dry_run must never mutate ledger or create file
            ok, reason = ledger.check_and_record("incident:inc_1", now=1000.0, dry_run=True)
            self.assertTrue(ok)
            self.assertEqual(reason, "allowed")
            self.assertFalse(path.exists())

            # First real alert records cleanly
            ok, reason = ledger.check_and_record("incident:inc_1", now=1000.0)
            self.assertTrue(ok)
            self.assertEqual(reason, "allowed")
            self.assertTrue(path.exists())
            self.assertEqual(list(path.parent.glob(".cooldowns-*.tmp")), [])

            # Same incident ID is suppressed even after min_gap_sec
            ok, reason = ledger.check_and_record("incident:inc_1", now=2000.0)
            self.assertFalse(ok)
            self.assertEqual(reason, "skipped_cooldown")

            # Different key within 30s hits global anti-strobe min_gap_sec
            ok, reason = ledger.check_and_record("incident:inc_2", now=1020.0)
            self.assertFalse(ok)
            self.assertEqual(reason, "skipped_min_gap")

            # Different key after 30s is permitted
            ok, reason = ledger.check_and_record("incident:inc_2", now=1030.0)
            self.assertTrue(ok)
            self.assertEqual(reason, "allowed")

    def test_corrupt_file_fails_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cooldowns.json"
            path.write_text("{not valid json", encoding="utf-8")
            ledger = hue_alerts.CooldownLedger(path)
            self.assertEqual(ledger.summary()["dedupe_count"], 0)
            ok, reason = ledger.check_and_record("incident:ok", now=100.0)
            self.assertTrue(ok)
            self.assertEqual(reason, "allowed")


class TestAdapterStandbyDegraded(unittest.TestCase):
    def _make_adapter(self, tmp: str, runner):
        ledger = hue_alerts.CooldownLedger(Path(tmp) / "cooldowns.json")
        return hue_alerts.HueAlertsAdapter(cooldown_ledger=ledger, runner=runner)

    def test_probe_health_ok_and_degraded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen_argvs = []

            def ok_runner(argv, timeout):
                seen_argvs.append(argv)
                return _FakeCompleted(0, stdout="Desk 1\nDesk 2\n")

            adapter = self._make_adapter(tmp, ok_runner)
            res = adapter.probe_health()
            self.assertEqual(res["status"], "ok")
            self.assertTrue(res["available"])
            self.assertFalse(res["breaker_tripped"])
            self.assertEqual(seen_argvs, [["hue", "list"]])

            def missing_runner(argv, timeout):
                raise FileNotFoundError("hue")

            res_missing = adapter.probe_health(runner=missing_runner)
            self.assertEqual(res_missing["status"], "standby_degraded")
            self.assertFalse(res_missing["available"])
            self.assertFalse(res_missing["breaker_tripped"])
            self.assertIn("hue pair", res_missing["remediation"])

            def timeout_runner(argv, timeout):
                raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

            res_to = adapter.probe_health(runner=timeout_runner)
            self.assertEqual(res_to["status"], "standby_degraded")
            self.assertFalse(res_to["breaker_tripped"])

            def offline_runner(argv, timeout):
                return _FakeCompleted(1, stderr="bridge unreachable")

            res_off = adapter.probe_health(runner=offline_runner)
            self.assertEqual(res_off["status"], "standby_degraded")
            self.assertFalse(res_off["breaker_tripped"])

    def test_trigger_offline_does_not_burn_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def flaky_runner(argv, timeout):
                calls.append(argv)
                if len(calls) == 1:
                    raise FileNotFoundError("hue")
                return _FakeCompleted(0)

            adapter = self._make_adapter(tmp, flaky_runner)
            day = datetime(2026, 12, 28, 14, 0)

            first = adapter.trigger_alert(
                signal="incident",
                dedupe_key="incident:inc_42",
                now_local=day,
                now_ts=1000.0,
            )
            self.assertEqual(first["status"], "standby_degraded")
            self.assertFalse(first["breaker_tripped"])
            self.assertEqual(adapter.cooldown_ledger.summary()["dedupe_count"], 0)

            second = adapter.trigger_alert(
                signal="incident",
                dedupe_key="incident:inc_42",
                now_local=day,
                now_ts=1005.0,
            )
            self.assertEqual(second["status"], "ok")
            self.assertTrue(second["executed"])
            self.assertEqual(adapter.cooldown_ledger.summary()["dedupe_count"], 1)

            third = adapter.trigger_alert(
                signal="incident",
                dedupe_key="incident:inc_42",
                now_local=day,
                now_ts=2000.0,
            )
            self.assertEqual(third["status"], "skipped_cooldown")
            self.assertFalse(third["executed"])

    def test_trigger_quiet_hours_never_calls_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            called = []

            def runner(argv, timeout):
                called.append(argv)
                return _FakeCompleted(0)

            adapter = self._make_adapter(tmp, runner)
            res = adapter.trigger_alert(
                signal="celebrate",
                now_local=datetime(2026, 12, 28, 23, 30),
                now_ts=1000.0,
            )
            self.assertEqual(res["status"], "skipped_quiet_hours")
            self.assertEqual(res["reason"], "quiet_hours_muted")
            self.assertFalse(res["executed"])
            self.assertEqual(called, [])

    def test_sanitize_cli_detail_redacts_ips_and_truncates(self) -> None:
        raw = (
            "bridge error at 192.168.1.42 and 10.0.0.7 and fe80::1 "
            "and 2001:0db8:85a3:0000:0000:8a2e:0370:7334 "
            + ("x" * 300)
        )
        cleaned = hue_alerts._sanitize_cli_detail(raw)
        self.assertNotIn("192.168.1.42", cleaned)
        self.assertNotIn("10.0.0.7", cleaned)
        self.assertNotIn("fe80::1", cleaned)
        self.assertNotIn("2001:0db8:85a3:0000:0000:8a2e:0370:7334", cleaned)
        self.assertIn("[REDACTED_IP]", cleaned)
        self.assertLessEqual(len(cleaned), 200)

        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._make_adapter(
                tmp,
                lambda argv, timeout: _FakeCompleted(1, stderr=raw),
            )
            probe = adapter.probe_health()
            self.assertEqual(probe["status"], "standby_degraded")
            self.assertNotIn("192.168.1.42", probe["detail"])
            self.assertLessEqual(len(probe["detail"]), 200)

            trig = adapter.trigger_alert(
                signal="incident",
                now_local=datetime(2026, 12, 28, 14, 0),
                now_ts=1000.0,
            )
            self.assertEqual(trig["status"], "standby_degraded")
            self.assertNotIn("192.168.1.42", trig["detail"])
            self.assertLessEqual(len(trig["detail"]), 200)

    def test_concurrent_live_trigger_in_flight_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            entered = threading.Event()
            release = threading.Event()

            def slow_runner(argv, timeout):
                entered.set()
                release.wait(timeout=5.0)
                return _FakeCompleted(0)

            adapter = self._make_adapter(tmp, slow_runner)
            day = datetime(2026, 12, 28, 14, 0)
            results: list[dict] = []

            def worker():
                results.append(
                    adapter.trigger_alert(
                        signal="incident",
                        dedupe_key="incident:race-1",
                        now_local=day,
                        now_ts=1000.0,
                    )
                )

            t1 = threading.Thread(target=worker)
            t1.start()
            self.assertTrue(entered.wait(timeout=2.0))

            second = adapter.trigger_alert(
                signal="incident",
                dedupe_key="incident:race-1",
                now_local=day,
                now_ts=1000.1,
            )
            self.assertEqual(second["status"], "skipped_cooldown")
            self.assertEqual(second["reason"], "in_flight")
            self.assertFalse(second["executed"])

            release.set()
            t1.join(timeout=2.0)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], "ok")
            # Lock released after completion; next call sees committed cooldown
            self.assertFalse(adapter._in_flight_live)
            self.assertEqual(adapter._in_flight_keys, set())

            # Offline runner also releases lock and does NOT commit cooldown
            def failing_runner(argv, timeout):
                raise OSError("bridge down")

            failed = adapter.trigger_alert(
                signal="incident",
                dedupe_key="incident:race-2",
                now_local=day,
                now_ts=2000.0,
                runner=failing_runner,
            )
            self.assertEqual(failed["status"], "standby_degraded")
            self.assertFalse(adapter._in_flight_live)
            self.assertEqual(adapter._in_flight_keys, set())
            ok_check, _ = adapter.cooldown_ledger.check("incident:race-2", now=2005.0)
            self.assertTrue(ok_check)

    def test_record_oserror_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._make_adapter(tmp, lambda argv, timeout: _FakeCompleted(0))
            with mock.patch.object(adapter.cooldown_ledger, "record", side_effect=OSError("disk full")):
                res = adapter.trigger_alert(
                    signal="incident",
                    dedupe_key="incident:io-err",
                    now_local=datetime(2026, 12, 28, 14, 0),
                    now_ts=1000.0,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "ok")
            self.assertTrue(res["executed"])
            self.assertTrue(res.get("cooldown_record_degraded"))


class TestHueAlertsRoutes(unittest.TestCase):
    def _make_srv(self, tmp: str, runner, *, demo_mode: bool = False):
        ledger = hue_alerts.CooldownLedger(Path(tmp) / "cooldowns.json")
        adapter = hue_alerts.HueAlertsAdapter(cooldown_ledger=ledger, runner=runner)
        return types.SimpleNamespace(DEMO_MODE=demo_mode, _hue_alerts_adapter=adapter)

    def test_get_status_ok_and_unauth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv = self._make_srv(tmp, lambda argv, t: _FakeCompleted(0))
            unauth = _FakeHandler(caller={"kind": "unauthenticated", "authenticated": False})
            handled = hue_alerts_routes.handle_get_hue_alerts(
                unauth, "/api/hue/status", ["api", "hue", "status"], {}, srv=srv
            )
            self.assertTrue(handled)
            self.assertEqual(unauth.status_code, 401)

            ok = _FakeHandler(caller={"kind": "human", "authenticated": True})
            handled = hue_alerts_routes.handle_get_hue_alerts(
                ok, "/api/hue/status", ["api", "hue", "status"], {}, srv=srv
            )
            self.assertTrue(handled)
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.payload["plugin_id"], "local.hue-alerts")
            self.assertEqual(ok.payload["health"]["status"], "ok")
            self.assertIn("allowed_signals", ok.payload["policy"])

    def test_post_trigger_demo_auth_injection_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def runner(argv, timeout):
                calls.append(argv)
                return _FakeCompleted(0)

            # DEMO_MODE GET /api/hue/status -> 200 synthetic without calling runner
            demo_calls = []

            def demo_runner(argv, timeout):
                demo_calls.append(argv)
                return _FakeCompleted(0)

            demo_get_srv = self._make_srv(tmp, demo_runner, demo_mode=True)
            h_demo_get = _FakeHandler(caller={"kind": "human", "authenticated": True})
            hue_alerts_routes.handle_get_hue_alerts(
                h_demo_get, "/api/hue/status", ["api", "hue", "status"], {}, srv=demo_get_srv
            )
            self.assertEqual(h_demo_get.status_code, 200)
            self.assertEqual(h_demo_get.payload["status"], "disabled_demo_mode")
            self.assertFalse(h_demo_get.payload["available"])
            self.assertEqual(h_demo_get.payload["health"]["status"], "disabled_demo_mode")
            self.assertEqual(demo_calls, [])

            # DEMO_MODE POST -> 403
            demo_srv = self._make_srv(tmp, runner, demo_mode=True)
            h_demo = _FakeHandler(body={"signal": "attention", "dry_run": True})
            hue_alerts_routes.handle_post_hue_alerts(
                h_demo, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=demo_srv
            )
            self.assertEqual(h_demo.status_code, 403)
            self.assertEqual(h_demo.payload["code"], "demo_mode")
            self.assertTrue(h_demo.drained)

            srv = self._make_srv(tmp, runner, demo_mode=False)

            # Pup allowed dry_run (Tier-1)
            h_pup_dry = _FakeHandler(
                body={"signal": "incident", "dry_run": True, "dedupe_key": "incident:d1"},
                caller={"kind": "agent", "tier": "pup", "authenticated": True},
            )
            hue_alerts_routes.handle_post_hue_alerts(
                h_pup_dry, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_pup_dry.status_code, 200)
            self.assertEqual(h_pup_dry.payload["status"], "dry_run")
            self.assertEqual(srv._hue_alerts_adapter.cooldown_ledger.summary()["dedupe_count"], 0)

            # Pup denied live trigger (Tier-2)
            h_pup_live = _FakeHandler(
                body={"signal": "incident", "dry_run": False},
                caller={"kind": "agent", "tier": "pup", "authenticated": True},
            )
            hue_alerts_routes.handle_post_hue_alerts(
                h_pup_live, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_pup_live.status_code, 403)
            self.assertEqual(h_pup_live.payload["code"], "tier2_required")

            # S2: Agent (alpha / den_lead) denied disabling Quiet Hours
            for tier in ("alpha", "den_lead"):
                h_qh = _FakeHandler(
                    body={"signal": "incident", "cycles": 2, "dry_run": False, "quiet_hours_enabled": False},
                    caller={"kind": "agent", "tier": tier, "authenticated": True},
                )
                hue_alerts_routes.handle_post_hue_alerts(
                    h_qh, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
                )
                self.assertEqual(h_qh.status_code, 403)
                self.assertEqual(h_qh.payload["code"], "human_approval_required")

            # Human allowed disabling Quiet Hours (checked before live call so min_gap is clear)
            h_human = _FakeHandler(
                body={"signal": "incident", "cycles": 2, "dry_run": True, "quiet_hours_enabled": False},
                caller={"kind": "human", "authenticated": True},
            )
            hue_alerts_routes.handle_post_hue_alerts(
                h_human, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_human.status_code, 200)
            self.assertEqual(h_human.payload["status"], "dry_run")

            # Alpha allowed bounded live trigger (Tier-2) without overriding Quiet Hours
            h_alpha = _FakeHandler(
                body={"signal": "incident", "cycles": 2, "dry_run": False},
                caller={"kind": "agent", "tier": "alpha", "authenticated": True},
            )
            hue_alerts_routes.handle_post_hue_alerts(
                h_alpha, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_alpha.status_code, 200)
            self.assertIn(h_alpha.payload["status"], {"ok", "skipped_quiet_hours"})

            # S1: Strict bool validation on dry_run, if_on, quiet_hours_enabled
            for key, bad_val in (("dry_run", "false"), ("if_on", 1), ("quiet_hours_enabled", "true")):
                h_bad_bool = _FakeHandler(body={"signal": "attention", key: bad_val})
                hue_alerts_routes.handle_post_hue_alerts(
                    h_bad_bool, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
                )
                self.assertEqual(h_bad_bool.status_code, 400)
                self.assertEqual(h_bad_bool.payload["code"], "invalid_request")

            # S5: Oversized body drains unread bytes before returning 400; malformed JSON returns 400 without double-read
            h_bad_json = _FakeHandler(body="{not json")
            hue_alerts_routes.handle_post_hue_alerts(
                h_bad_json, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_bad_json.status_code, 400)
            self.assertEqual(h_bad_json.payload["code"], "invalid_json")
            self.assertFalse(h_bad_json.drained)

            h_oversized = _FakeHandler(body="a" * (hue_alerts_routes._BODY_MAX_BYTES + 1))
            hue_alerts_routes.handle_post_hue_alerts(
                h_oversized, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_oversized.status_code, 400)
            self.assertEqual(h_oversized.payload["code"], "invalid_json")
            self.assertTrue(h_oversized.drained)

            # Injection / unknown field -> 400
            h_inj = _FakeHandler(body={"signal": "pair"})
            hue_alerts_routes.handle_post_hue_alerts(
                h_inj, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_inj.status_code, 400)

            h_unknown = _FakeHandler(body={"signal": "attention", "no_restore": True})
            hue_alerts_routes.handle_post_hue_alerts(
                h_unknown, "/api/hue/trigger", ["api", "hue", "trigger"], {}, srv=srv
            )
            self.assertEqual(h_unknown.status_code, 400)


class TestPluginManifestAndExportCleanliness(unittest.TestCase):
    def test_manifest_validates_and_is_export_clean(self) -> None:
        manifest_path = REPO_ROOT / "plugins" / "local.hue-alerts" / "plugin.json"
        self.assertTrue(manifest_path.exists())

        res = plugin_contracts.validate_manifest_file(manifest_path)
        self.assertTrue(res["ok"], f"manifest validation errors: {res['errors']}")
        self.assertEqual(res["pluginId"], "local.hue-alerts")

        raw = manifest_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(data.get("offlinePolicy"), "standby_degraded")
        self.assertEqual(data.get("permissions", {}).get("secrets"), ["hue_bridge_key"])
        # Zero LAN IPs or bridge credential paths
        self.assertIsNone(re.search(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b", raw))
        self.assertNotIn("hue-bridge.json", raw)

        # 3-gate export scrubber dry run
        export_report = plugin_export.export_plugin(
            "local.hue-alerts",
            plugins_dir=REPO_ROOT / "plugins",
            dry_run=True,
        )
        self.assertNotEqual(export_report.get("verdict"), "BLOCKED", f"export blocked: {export_report}")
        gates = export_report["gates"]
        self.assertEqual(gates["gate1_pii_redaction"]["matches"], [], f"Gate 1 PII matches: {gates['gate1_pii_redaction']}")
        self.assertEqual(gates["gate2_secret_blocker"]["violations"], [], f"Gate 2 violations: {gates['gate2_secret_blocker']}")
        self.assertEqual(gates["gate3_zone_audit"]["violations"], [], f"Gate 3 violations: {gates['gate3_zone_audit']}")


class TestHueAlertsRealHTTP(unittest.TestCase):
    """Real ``ThreadingHTTPServer`` integration tests for ``/api/hue/*``."""

    def setUp(self) -> None:
        _isolation.install_test_sandbox()
        import server as _server

        self._server = _server
        self._tmp = tempfile.TemporaryDirectory()
        self.runner_calls: list[list[str]] = []

        def fake_runner(argv, timeout):
            self.runner_calls.append(list(argv))
            return _FakeCompleted(0, stdout="Desk 1\n")

        ledger = hue_alerts.CooldownLedger(Path(self._tmp.name) / "cooldowns.json")
        self.adapter = hue_alerts.HueAlertsAdapter(cooldown_ledger=ledger, runner=fake_runner)

        self._orig_adapter = getattr(_server, "_hue_alerts_adapter", None)
        self._orig_demo = getattr(_server, "DEMO_MODE", False)
        _server._hue_alerts_adapter = self.adapter
        _server.DEMO_MODE = False
        _server._reset_runtime_tokens_cache()
        self.human_token = _server.get_human_session_token()
        self.alpha_token = _server._issue_thread_token(
            "antigravity:alpha-hue-test-thread",
            tier="alpha",
        )

        self.httpd = _server.ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        if self._orig_adapter is None:
            if hasattr(self._server, "_hue_alerts_adapter"):
                delattr(self._server, "_hue_alerts_adapter")
        else:
            self._server._hue_alerts_adapter = self._orig_adapter
        self._server.DEMO_MODE = self._orig_demo
        self._tmp.cleanup()

    def _http(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        hdrs = dict(headers or {})
        data: bytes | None = None
        if isinstance(body, dict):
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_unauthenticated_status_and_trigger_return_401(self) -> None:
        st_get, _ = self._http("GET", "/api/hue/status")
        self.assertEqual(st_get, 401)
        st_post, _ = self._http("POST", "/api/hue/trigger", body={"signal": "attention", "dry_run": True})
        self.assertEqual(st_post, 401)
        self.assertEqual(self.runner_calls, [])

    def test_get_status_demo_mode_never_invokes_runner(self) -> None:
        self._server.DEMO_MODE = True
        status, payload = self._http(
            "GET",
            "/api/hue/status",
            headers={self._server.HUMAN_SESSION_HEADER: self.human_token},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "disabled_demo_mode")
        self.assertFalse(payload["available"])
        self.assertEqual(payload["health"]["status"], "disabled_demo_mode")
        self.assertEqual(self.runner_calls, [])

    def test_non_bool_dry_run_returns_400(self) -> None:
        status, payload = self._http(
            "POST",
            "/api/hue/trigger",
            body={"signal": "attention", "dry_run": "false"},
            headers={self._server.HUMAN_SESSION_HEADER: self.human_token},
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "invalid_request")
        self.assertEqual(self.runner_calls, [])

    def test_agent_disable_quiet_hours_returns_403(self) -> None:
        status, payload = self._http(
            "POST",
            "/api/hue/trigger",
            body={"signal": "incident", "dry_run": True, "quiet_hours_enabled": False},
            headers={"Authorization": f"Bearer {self.alpha_token}"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(payload["code"], "human_approval_required")
        self.assertEqual(self.runner_calls, [])

    def test_malformed_and_oversized_body_return_400(self) -> None:
        st_mal, pay_mal = self._http(
            "POST",
            "/api/hue/trigger",
            body=b"{not-valid-json",
            headers={self._server.HUMAN_SESSION_HEADER: self.human_token},
        )
        self.assertEqual(st_mal, 400)
        self.assertEqual(pay_mal["code"], "invalid_json")

        oversized = b'{"signal":"attention","dedupe_key":"' + (b"a" * 20_000) + b'"}'
        st_big, pay_big = self._http(
            "POST",
            "/api/hue/trigger",
            body=oversized,
            headers={self._server.HUMAN_SESSION_HEADER: self.human_token},
        )
        self.assertEqual(st_big, 400)
        self.assertEqual(pay_big["code"], "invalid_json")
        self.assertEqual(self.runner_calls, [])


if __name__ == "__main__":
    unittest.main()
