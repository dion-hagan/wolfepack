"""Hermetic tests for wp-06a.50 — Halo Hue Schedule Phase 3.

Covers:
- Built-in opt-in alert presets (4 canonical presets, all strictly enabled=False).
- Atomic Zone C PresetStore (persistence across reload, corrupt-file fail-safe,
  strict bool validation, env override).
- Offline-to-online reconnect recovery (<=15s TTL & ?fresh=1, 0 breaker trips,
  consecutive_failures, recovered_from_degraded, last_recovered_at).
- Real ThreadingHTTPServer + WolfeDenHandler HTTP checks for GET /api/hue/presets,
  GET /api/hue/status (presets summary + ?fresh=1), and
  POST /api/hue/presets/<preset_id>/toggle (401, DEMO_MODE 403, pup Tier-2 403,
  non-bool 400, unknown preset 404, oversized body 400, human/alpha 200).
- Manifest & 3-gate plugin export scrubber audit on plugins/local.hue-alerts/plugin.json.
- JS node --check, zero HTML injection sinks, and CSS var(--...) token discipline.

Zero live ``hue`` invocations and zero reads of ``~/.halo/hue-bridge.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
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
import _isolation  # noqa: E402, F401
import hue_alerts  # noqa: E402
import plugin_contracts  # noqa: E402
import plugin_export  # noqa: E402

PANEL_JS = WOLFEDEN_DIR / "js" / "hue-lights-panel.js"
PANEL_CSS = WOLFEDEN_DIR / "css" / "hue-lights-panel.css"
MANIFEST_JSON = REPO_ROOT / "plugins" / "local.hue-alerts" / "plugin.json"


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestOptInAlertPresets(unittest.TestCase):
    def test_canonical_presets_default_strictly_disabled(self) -> None:
        presets = hue_alerts.DEFAULT_ALERT_PRESETS
        self.assertEqual(len(presets), 4)
        by_id = {p["id"]: p for p in presets}
        self.assertEqual(
            set(by_id.keys()),
            {"incident_watch", "pulse_warning_2m", "big_ship", "tier3_approval"},
        )
        for pid, preset in by_id.items():
            self.assertIs(preset["enabled"], False, f"preset {pid} must default to False")

        self.assertEqual(by_id["incident_watch"]["signal"], "incident")
        self.assertEqual(by_id["incident_watch"]["cycles"], 4)
        self.assertEqual(by_id["incident_watch"]["dedupe_scope"], "incident_id")
        self.assertEqual(by_id["incident_watch"]["quiet_hours_policy"], "desk_only_downshift")
        self.assertEqual(tuple(by_id["incident_watch"]["targets"]), ("Desk 1", "Desk 2"))

        self.assertEqual(by_id["pulse_warning_2m"]["signal"], "attention")
        self.assertEqual(by_id["pulse_warning_2m"]["cycles"], 2)
        self.assertIs(by_id["pulse_warning_2m"]["if_on"], True)
        self.assertEqual(by_id["pulse_warning_2m"]["quiet_hours_policy"], "muted")

        self.assertEqual(by_id["big_ship"]["signal"], "celebrate")
        self.assertEqual(by_id["big_ship"]["cycles"], 3)
        self.assertIs(by_id["big_ship"]["if_on"], True)
        self.assertEqual(by_id["big_ship"]["quiet_hours_policy"], "muted")

        self.assertEqual(by_id["tier3_approval"]["signal"], "attention")
        self.assertEqual(by_id["tier3_approval"]["cycles"], 2)
        self.assertIs(by_id["tier3_approval"]["if_on"], True)
        self.assertEqual(by_id["tier3_approval"]["quiet_hours_policy"], "muted")

    def test_preset_store_atomic_persist_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presets.json"
            store = hue_alerts.PresetStore(path)
            initial = store.list_presets()
            self.assertEqual(len(initial), 4)
            self.assertTrue(all(p["enabled"] is False for p in initial))

            updated = store.set_enabled("incident_watch", True, now=1700000000.0)
            self.assertIs(updated["enabled"], True)
            self.assertEqual(updated["updated_at"], 1700000000.0)
            self.assertTrue(path.exists())

            # Fresh instance reload sees persisted state
            reloaded = hue_alerts.PresetStore(path)
            by_id = {p["id"]: p for p in reloaded.list_presets()}
            self.assertIs(by_id["incident_watch"]["enabled"], True)
            self.assertIs(by_id["pulse_warning_2m"]["enabled"], False)
            self.assertIs(by_id["big_ship"]["enabled"], False)
            self.assertIs(by_id["tier3_approval"]["enabled"], False)

            summary = reloaded.summary()
            self.assertEqual(summary["total"], 4)
            self.assertEqual(summary["enabled_count"], 1)
            self.assertEqual(summary["enabled_ids"], ["incident_watch"])

            # Strict validation
            with self.assertRaises(KeyError):
                reloaded.set_enabled("does_not_exist", True)
            for bad in ("true", "false", 1, 0, None, []):
                with self.assertRaises(ValueError):
                    reloaded.set_enabled("big_ship", bad)  # type: ignore[arg-type]

    def test_preset_store_corrupt_file_fails_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presets.json"
            store = hue_alerts.PresetStore(path)
            for payload in (
                "{not-valid-json",
                "[]",
                json.dumps({"presets": "not-a-dict"}),
                json.dumps({"presets": {"incident_watch": {"enabled": "yes"}}}),
                json.dumps({"presets": {"big_ship": {"enabled": 1}}}),
            ):
                path.write_text(payload, encoding="utf-8")
                items = store.list_presets()
                self.assertEqual(len(items), 4)
                self.assertTrue(
                    all(p["enabled"] is False for p in items),
                    f"expected all-disabled fail-safe for payload {payload!r}",
                )

    def test_resolve_presets_path_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = str(Path(tmp) / "custom-presets.json")
            with mock.patch.dict("os.environ", {"WOLFEPACK_HUE_PRESETS_PATH": custom}, clear=False):
                self.assertEqual(hue_alerts.resolve_presets_path(), Path(custom))


class TestOfflineReconnectRecovery(unittest.TestCase):
    def test_five_offline_failures_then_recovery_after_ttl(self) -> None:
        mode = {"online": False, "err_idx": 0}
        errors = [
            FileNotFoundError("hue missing"),
            subprocess.TimeoutExpired(cmd=["hue", "list"], timeout=5.0),
            OSError("network unreachable"),
            _FakeCompleted(1, stderr="bridge offline"),
            _FakeCompleted(2, stderr="connection refused"),
        ]
        calls = {"count": 0}

        def fake_runner(argv, timeout):
            calls["count"] += 1
            if not mode["online"]:
                err = errors[mode["err_idx"] % len(errors)]
                mode["err_idx"] += 1
                if isinstance(err, Exception):
                    raise err
                return err
            return _FakeCompleted(0, stdout="Desk 1\nDesk 2\n")

        with tempfile.TemporaryDirectory() as tmp:
            adapter = hue_alerts.HueAlertsAdapter(
                cooldown_ledger=hue_alerts.CooldownLedger(Path(tmp) / "cooldowns.json"),
                preset_store=hue_alerts.PresetStore(Path(tmp) / "presets.json"),
                runner=fake_runner,
            )

            t = 100.0
            for expected_failures in range(1, 6):
                res = adapter.probe_health(max_age_sec=15.0, now_monotonic=t)
                self.assertEqual(res["status"], "standby_degraded")
                self.assertFalse(res["available"])
                self.assertFalse(res["breaker_tripped"])
                self.assertFalse(res["recovered_from_degraded"])
                self.assertEqual(res["consecutive_failures"], expected_failures)
                self.assertIsNone(res["last_recovered_at"])
                t += 15.1  # past 15.0s TTL

            self.assertEqual(calls["count"], 5)

            # Bridge comes back online; within TTL returns cached degraded state
            mode["online"] = True
            t_last = t - 15.1
            cached = adapter.probe_health(max_age_sec=15.0, now_monotonic=t_last + 14.9)
            self.assertTrue(cached["cached"])
            self.assertEqual(cached["status"], "standby_degraded")
            self.assertFalse(cached["breaker_tripped"])
            self.assertEqual(calls["count"], 5)

            # Advance past 15.1s -> immediate recovery
            recovered = adapter.probe_health(max_age_sec=15.0, now_monotonic=t_last + 15.1)
            self.assertEqual(calls["count"], 6)
            self.assertEqual(recovered["status"], "ok")
            self.assertTrue(recovered["ok"])
            self.assertTrue(recovered["available"])
            self.assertFalse(recovered["breaker_tripped"])
            self.assertEqual(recovered["consecutive_failures"], 0)
            self.assertTrue(recovered["recovered_from_degraded"])
            self.assertIsInstance(recovered["last_recovered_at"], float)

            # Next fresh healthy probe reports recovered_from_degraded=False
            steady = adapter.probe_health(max_age_sec=15.0, fresh=True, now_monotonic=t_last + 16.0)
            self.assertEqual(steady["status"], "ok")
            self.assertFalse(steady["recovered_from_degraded"])
            self.assertFalse(steady["breaker_tripped"])

    def test_fresh_flag_recovers_immediately_inside_ttl(self) -> None:
        state = {"online": False}

        def fake_runner(argv, timeout):
            if not state["online"]:
                return _FakeCompleted(1, stderr="bridge offline")
            return _FakeCompleted(0, stdout="Desk 1\n")

        with tempfile.TemporaryDirectory() as tmp:
            adapter = hue_alerts.HueAlertsAdapter(
                cooldown_ledger=hue_alerts.CooldownLedger(Path(tmp) / "cooldowns.json"),
                preset_store=hue_alerts.PresetStore(Path(tmp) / "presets.json"),
                runner=fake_runner,
            )
            r1 = adapter.probe_health(max_age_sec=15.0, now_monotonic=10.0)
            self.assertEqual(r1["status"], "standby_degraded")
            self.assertEqual(r1["consecutive_failures"], 1)

            state["online"] = True
            # Only 1.0s later, fresh=True bypasses cache and recovers immediately
            r2 = adapter.probe_health(max_age_sec=15.0, fresh=True, now_monotonic=11.0)
            self.assertEqual(r2["status"], "ok")
            self.assertTrue(r2["available"])
            self.assertFalse(r2["breaker_tripped"])
            self.assertTrue(r2["recovered_from_degraded"])
            self.assertEqual(r2["consecutive_failures"], 0)
            self.assertIsInstance(r2["last_recovered_at"], float)


class TestPresetsRealHTTP(unittest.TestCase):
    """Real ``ThreadingHTTPServer`` + ``WolfeDenHandler`` tests for presets & recovery."""

    def setUp(self) -> None:
        _isolation.install_test_sandbox()
        import server as _server

        self._server = _server
        self._tmp = tempfile.TemporaryDirectory()
        self.bridge_online = False
        self.runner_calls: list[list[str]] = []

        def fake_runner(argv, timeout):
            self.runner_calls.append(list(argv))
            if not self.bridge_online:
                return _FakeCompleted(1, stderr="bridge offline")
            return _FakeCompleted(0, stdout="Desk 1\n")

        ledger = hue_alerts.CooldownLedger(Path(self._tmp.name) / "cooldowns.json")
        store = hue_alerts.PresetStore(Path(self._tmp.name) / "presets.json")
        self.adapter = hue_alerts.HueAlertsAdapter(
            cooldown_ledger=ledger,
            preset_store=store,
            runner=fake_runner,
        )

        self._orig_adapter = getattr(_server, "_hue_alerts_adapter", None)
        self._orig_demo = getattr(_server, "DEMO_MODE", False)
        _server._hue_alerts_adapter = self.adapter
        _server.DEMO_MODE = False
        _server._reset_runtime_tokens_cache()
        self.human_token = _server.get_human_session_token()
        self.alpha_token = _server._issue_thread_token(
            "antigravity:alpha-hue-p3-test",
            tier="alpha",
        )
        self.pup_token = _server._issue_thread_token(
            "antigravity:pup-hue-p3-test",
            tier="pup",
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

    def test_presets_auth_demo_and_toggle_matrix(self) -> None:
        # Unauth -> 401
        st, _ = self._http("GET", "/api/hue/presets")
        self.assertEqual(st, 401)
        st, _ = self._http("POST", "/api/hue/presets/incident_watch/toggle", body={"enabled": True})
        self.assertEqual(st, 401)

        human_hdr = {self._server.HUMAN_SESSION_HEADER: self.human_token}
        alpha_hdr = {"Authorization": f"Bearer {self.alpha_token}"}
        pup_hdr = {"Authorization": f"Bearer {self.pup_token}"}

        # GET presets -> 200, all 4 default False
        st, payload = self._http("GET", "/api/hue/presets", headers=human_hdr)
        self.assertEqual(st, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["presets"]), 4)
        self.assertTrue(all(p["enabled"] is False for p in payload["presets"]))

        # DEMO_MODE: GET allowed, POST 403
        self._server.DEMO_MODE = True
        st, demo_get = self._http("GET", "/api/hue/presets", headers=human_hdr)
        self.assertEqual(st, 200)
        self.assertTrue(demo_get["demo_mode"])
        st, demo_post = self._http(
            "POST",
            "/api/hue/presets/incident_watch/toggle",
            body={"enabled": True},
            headers=human_hdr,
        )
        self.assertEqual(st, 403)
        self.assertEqual(demo_post["code"], "demo_mode")
        self._server.DEMO_MODE = False

        # Non-Tier-2 pup agent -> 403
        st, pup_res = self._http(
            "POST",
            "/api/hue/presets/incident_watch/toggle",
            body={"enabled": True},
            headers=pup_hdr,
        )
        self.assertEqual(st, 403)
        self.assertEqual(pup_res["code"], "tier2_required")

        # Non-bool enabled -> 400
        for bad in ("true", 1, None):
            st, bad_res = self._http(
                "POST",
                "/api/hue/presets/incident_watch/toggle",
                body={"enabled": bad},
                headers=human_hdr,
            )
            self.assertEqual(st, 400)
            self.assertEqual(bad_res["code"], "invalid_request")

        # Oversized body -> 400
        oversized = b'{"enabled":true,"pad":"' + (b"x" * 20_000) + b'"}'
        st, big_res = self._http(
            "POST",
            "/api/hue/presets/incident_watch/toggle",
            body=oversized,
            headers=human_hdr,
        )
        self.assertEqual(st, 400)
        self.assertEqual(big_res["code"], "invalid_json")

        # Unknown preset -> 404
        st, miss_res = self._http(
            "POST",
            "/api/hue/presets/no_such_preset/toggle",
            body={"enabled": True},
            headers=human_hdr,
        )
        self.assertEqual(st, 404)
        self.assertEqual(miss_res["code"], "preset_not_found")

        # Human toggle ON -> 200 & reflected in /api/hue/status presets summary
        st, ok_res = self._http(
            "POST",
            "/api/hue/presets/incident_watch/toggle",
            body={"enabled": True},
            headers=human_hdr,
        )
        self.assertEqual(st, 200)
        self.assertTrue(ok_res["preset"]["enabled"])

        # Alpha Tier-2 toggle ON -> 200
        st, alpha_res = self._http(
            "POST",
            "/api/hue/presets/big_ship/toggle",
            body={"enabled": True},
            headers=alpha_hdr,
        )
        self.assertEqual(st, 200)
        self.assertTrue(alpha_res["preset"]["enabled"])

        # Status includes presets summary + fresh recovery
        self.bridge_online = False
        st, st_deg = self._http("GET", "/api/hue/status?fresh=1", headers=human_hdr)
        self.assertEqual(st, 200)
        self.assertEqual(st_deg["health"]["status"], "standby_degraded")
        self.assertFalse(st_deg["health"]["breaker_tripped"])
        self.assertEqual(st_deg["presets"]["total"], 4)
        self.assertEqual(st_deg["presets"]["enabled_count"], 2)
        self.assertEqual(st_deg["presets"]["enabled_ids"], ["incident_watch", "big_ship"])

        self.bridge_online = True
        st, st_rec = self._http("GET", "/api/hue/status?fresh=1", headers=human_hdr)
        self.assertEqual(st, 200)
        self.assertEqual(st_rec["health"]["status"], "ok")
        self.assertTrue(st_rec["health"]["available"])
        self.assertTrue(st_rec["health"]["recovered_from_degraded"])
        self.assertFalse(st_rec["health"]["breaker_tripped"])


class TestPluginManifestAndExportAudit(unittest.TestCase):
    def test_manifest_routes_and_3gate_export_scrubber_clean(self) -> None:
        self.assertTrue(MANIFEST_JSON.exists())
        res = plugin_contracts.validate_manifest_file(MANIFEST_JSON)
        self.assertTrue(res["ok"], f"manifest validation errors: {res['errors']}")
        self.assertEqual(res["pluginId"], "local.hue-alerts")

        raw = MANIFEST_JSON.read_text(encoding="utf-8")
        data = json.loads(raw)

        routes = data["contributes"]["routes"]
        self.assertIn("/api/plugins/local.hue-alerts/status", routes)
        self.assertIn("/api/plugins/local.hue-alerts/trigger", routes)
        self.assertIn("/api/plugins/local.hue-alerts/presets", routes)
        self.assertIn("/api/plugins/local.hue-alerts/presets/toggle", routes)
        for route in routes:
            self.assertTrue(route.startswith("/api/plugins/local.hue-alerts/"))

        core_routes = data["contributes"].get("coreRoutes", [])
        self.assertIn("/api/hue/status", core_routes)
        self.assertIn("/api/hue/trigger", core_routes)
        self.assertIn("/api/hue/presets", core_routes)
        self.assertIn("/api/hue/presets/<preset_id>/toggle", core_routes)

        self.assertIn("state/presets.json", data["permissions"]["fsZoneC"])

        # Zero LAN IPs, bridge credential paths, or PII emails
        self.assertIsNone(re.search(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b", raw))
        self.assertNotIn("hue-bridge.json", raw)
        self.assertIsNone(re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", raw))

        export_report = plugin_export.export_plugin(
            "local.hue-alerts",
            plugins_dir=REPO_ROOT / "plugins",
            dry_run=True,
        )
        self.assertNotEqual(export_report.get("verdict"), "BLOCKED", f"export blocked: {export_report}")
        gates = export_report["gates"]
        self.assertEqual(gates["gate1_pii_redaction"]["matches"], [])
        self.assertEqual(gates["gate2_secret_blocker"]["violations"], [])
        self.assertEqual(gates["gate3_zone_audit"]["violations"], [])


class TestHuePhase3UIHygiene(unittest.TestCase):
    def test_js_syntax_security_and_preset_controls(self) -> None:
        js = PANEL_JS.read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write("):
            self.assertNotIn(sink, js, f"forbidden DOM sink {sink} in hue-lights-panel.js")
        for needle in ("Opt-In Alert Presets", "Off (Opt-In)", "Enabled", "Dry-Run Preview", "/api/hue/presets/"):
            self.assertIn(needle, js, f"missing expected preset UI token {needle!r}")

        node = shutil.which("node")
        if node:
            proc = subprocess.run([node, "--check", str(PANEL_JS)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

    def test_css_uses_only_theme_tokens(self) -> None:
        css = PANEL_CSS.read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "hardcoded hex color found")
        self.assertIsNone(re.search(r"\b(?:rgba?|hsla?)\s*\(", stripped, flags=re.I), "hardcoded rgb/hsl color found")
        self.assertIsNone(re.search(r"https?://", stripped, flags=re.I), "external URL found in CSS")
        self.assertIn(".hue-preset-grid", css)
        self.assertIn("var(--", css)


if __name__ == "__main__":
    unittest.main()
