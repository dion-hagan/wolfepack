"""Hermetic tests for the unified Alert & Notification Sinks engine (Bead wp-3qi.12).

Seven groups:

1. ``TestDiscovery`` -- ``wolfeden-plugin-notifiers.v1`` payload from bundled
   + isolated user roots: frozen record shape, defaults, user-overrides-bundled
   merge, silent skip of non-notifier plugins, crash/validation isolation into
   ``errors`` (capped at 100), symlink refusal, size cap, preflight-not-READY
   and declarative-runtime rejection, env override, absent roots.
2. ``TestQuietHours`` -- the pure gate: daytime ranges, overnight wrap-around
   (the ``22..7`` shape ``local.hue-alerts`` ships), zero-length windows,
   malformed input never mutes a sink.
3. ``TestDispatchGates`` -- signal filtering, unknown-signal ValueError,
   cooldown suppression/expiry/bypass, quiet-hours dispatch with
   ``bypassSignals``, ``local_hour=None`` skipping the gate, gate precedence.
4. ``TestDispatchIsolation`` -- fan-out isolation (one throwing sink never
   blocks its siblings), the exact ``rpc_caller`` argument contract, summary
   shape, cooldown stamps untouched by non-delivery outcomes, registration
   validation, audit ring bound + monotonic ``seq`` eviction.
5. ``TestOfflinePolicies`` -- ``standby_degraded`` (zero circuit-breaker
   trips), ``drop``, ``queue`` + ``drain_queued`` replay, bounded queue with
   oldest-dropped, drain failure/deferral/unknown-sink paths, drain-refreshed
   cooldown.
6. ``TestHttpHandler`` -- ``handle_get_plugin_notifiers`` response contract
   (exact path only, 200 + ``Cache-Control: no-store``, frozen payload) via a
   fake handler; a live default-roots smoke check.
7. ``TestHueGraduationCompatibility`` -- ``local.hue-alerts``' legacy policy
   (``allowedSignals``, ``minGapSec``, overnight ``quietHours``) maps 1:1 onto
   ``notifier.v1`` runtime semantics, and a graduated Hue-shaped manifest
   round-trips through discovery intact.

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module
load, every discovery test uses explicit temp dirs, the env override is
patched per-test, and the HTTP handler is exercised through a fake handler
(no live server, ``:4100`` never touched).
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
REAL_PLUGINS = ROOT / "plugins"
HUE_MANIFEST = REAL_PLUGINS / "local.hue-alerts" / "plugin.json"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing the wolfeden plugin modules so any
# module-level state paths are redirected away from live ~/.wolfepack state.
_isolation.install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_notifiers as pn  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic notifier plugin builders + bus fixtures
# ---------------------------------------------------------------------------


def _mk_notifier(**overrides) -> dict:
    notif = {
        "id": "desk-lamp",
        "name": "Desk Lamp Alert",
        "signals": ["incident", "attention"],
        "action": "rpc:send_alert",
    }
    notif.update(overrides)
    return notif


def _mk_manifest(notifiers=None, *, plugin_id: str = "local.test-notifiers", **overrides) -> dict:
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": "Test Notifier Plugin",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": {"notifier.v1": "^1.0.0"},
        "runtime": {"kind": "subprocess_rpc", "entry": "worker.py"},
        "contributes": {"notifiers": [_mk_notifier()] if notifiers is None else notifiers},
    }
    manifest.update(overrides)
    return manifest


def _write_manifest(path: pathlib.Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")


def _sink(
    plugin_id: str = "local.test-notifiers",
    notifier_id: str = "desk-lamp",
    *,
    signals=("incident",),
    action: str = "rpc:send_alert",
    cooldown_sec: int = 0,
    quiet_hours: dict | None = None,
    offline_policy: str = "standby_degraded",
    **extra,
) -> dict:
    """Hand-built sink record mirroring the discovery normalization shape."""
    record = {
        "sinkKey": f"notifier:{plugin_id}:{notifier_id}",
        "id": notifier_id,
        "pluginId": plugin_id,
        "pluginName": "Test Notifier Plugin",
        "pluginVersion": "1.0.0",
        "source": "user",
        "name": notifier_id,
        "signals": list(signals),
        "action": action,
        "cooldownSec": cooldown_sec,
        "offlinePolicy": offline_policy,
    }
    if quiet_hours is not None:
        record["quietHours"] = quiet_hours
    record.update(extra)
    return record


def _bus_with(*sinks: dict) -> pn.PluginNotifierBus:
    bus = pn.PluginNotifierBus()
    for sink in sinks:
        bus.register(sink)
    return bus


class _StubCaller:
    """``rpc_caller`` stub: canned per-method results, raised per-method errors.

    Default result ``{"status": "ok"}`` counts as a delivery. ``boom`` maps a
    method name to the exception instance to raise for it.
    """

    def __init__(self, *, results: dict | None = None, boom: dict | None = None):
        self.results = dict(results or {})
        self.boom = dict(boom or {})
        self.calls: list[tuple] = []

    def __call__(self, plugin_id: str, method: str, payload: dict):
        self.calls.append((plugin_id, method, payload))
        if method in self.boom:
            raise self.boom[method]
        return self.results.get(method, {"status": "ok"})


def _codes(result: dict) -> set:
    return {e["code"] for e in result.get("errors", [])}


# ---------------------------------------------------------------------------
# 1. Discovery: frozen schema, defaults, merge, isolation, symlink defence
# ---------------------------------------------------------------------------


class TestDiscovery(unittest.TestCase):
    def test_bundled_discovery_frozen_schema_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plugin = root / "local.test-notifiers"
            plugin.mkdir()
            # Bare notifier: no cooldownSec / quietHours / offlinePolicy.
            _write_manifest(
                plugin / "plugin.json",
                _mk_manifest([{"id": "bare", "name": "Bare", "signals": ["calm"], "action": "rpc:ping"}]),
            )
            payload = pn.discover_plugin_notifiers(bundled_dir=root, user_dir=root / "absent")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "wolfeden-plugin-notifiers.v1")
        self.assertEqual(payload["errors"], [])
        self.assertEqual(len(payload["notifiers"]), 1)
        record = payload["notifiers"][0]
        self.assertEqual(record["sinkKey"], "notifier:local.test-notifiers:bare")
        self.assertEqual(record["id"], "bare")
        self.assertEqual(record["pluginId"], "local.test-notifiers")
        self.assertEqual(record["pluginName"], "Test Notifier Plugin")
        self.assertEqual(record["pluginVersion"], "1.0.0")
        self.assertEqual(record["source"], "bundled")
        self.assertEqual(record["name"], "Bare")
        self.assertEqual(record["signals"], ["calm"])
        self.assertEqual(record["action"], "rpc:ping")
        self.assertEqual(record["cooldownSec"], 0)  # default
        self.assertEqual(record["offlinePolicy"], "standby_degraded")  # default
        self.assertNotIn("quietHours", record)

    def test_user_source_full_fields_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plugin = root / "local.rich-notifiers"
            plugin.mkdir()
            _write_manifest(
                plugin / "plugin.json",
                _mk_manifest(
                    [
                        _mk_notifier(
                            id="hue-lights",
                            signals=["incident", "celebrate"],
                            cooldownSec=45,
                            quietHours={
                                "startHour": 22,
                                "endHour": 7,
                                "bypassSignals": ["incident"],
                            },
                            offlinePolicy="queue",
                        )
                    ],
                    plugin_id="local.rich-notifiers",
                ),
            )
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["errors"], [])
        record = payload["notifiers"][0]
        self.assertEqual(record["sinkKey"], "notifier:local.rich-notifiers:hue-lights")
        self.assertEqual(record["source"], "user")
        self.assertEqual(record["signals"], ["incident", "celebrate"])
        self.assertEqual(record["cooldownSec"], 45)
        self.assertEqual(
            record["quietHours"],
            {"startHour": 22, "endHour": 7, "bypassSignals": ["incident"]},
        )
        self.assertEqual(record["offlinePolicy"], "queue")

    def test_non_notifier_plugins_skipped_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            empty = root / "local.empty-contributes"
            empty.mkdir()
            _write_manifest(
                empty / "plugin.json",
                _mk_manifest([], contributes={}, plugin_id="local.empty-contributes"),
            )
            empty_notifs = root / "local.empty-list"
            empty_notifs.mkdir()
            _write_manifest(
                empty_notifs / "plugin.json",
                _mk_manifest([], plugin_id="local.empty-list"),
            )
            good = root / "local.good-one"
            good.mkdir()
            _write_manifest(
                good / "plugin.json",
                _mk_manifest([_mk_notifier(id="survivor")], plugin_id="local.good-one"),
            )
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["errors"], [])
        self.assertEqual([r["id"] for r in payload["notifiers"]], ["survivor"])

    def test_user_overrides_bundled_same_sink_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bundled = root / "bundle"
            bundled.mkdir()
            bp = bundled / "local.dup-notifiers"
            bp.mkdir()
            _write_manifest(
                bp / "plugin.json",
                _mk_manifest(
                    [_mk_notifier(name="Bundle wins?")],
                    plugin_id="local.dup-notifiers",
                    name="Bundle Co",
                ),
            )
            user = root / "user"
            user.mkdir()
            up = user / "local.dup-notifiers"
            up.mkdir()
            _write_manifest(
                up / "plugin.json",
                _mk_manifest(
                    [_mk_notifier(name="User wins")],
                    plugin_id="local.dup-notifiers",
                    name="User Co",
                ),
            )
            payload = pn.discover_plugin_notifiers(bundled_dir=bundled, user_dir=user)
        self.assertEqual(payload["errors"], [])
        self.assertEqual(len(payload["notifiers"]), 1)
        record = payload["notifiers"][0]
        self.assertEqual(record["sinkKey"], "notifier:local.dup-notifiers:desk-lamp")
        self.assertEqual(record["source"], "user")
        self.assertEqual(record["pluginName"], "User Co")
        self.assertEqual(record["name"], "User wins")

    def test_bad_plugins_isolated_into_sanitized_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            good = root / "local.good-one"
            good.mkdir()
            _write_manifest(
                good / "plugin.json",
                _mk_manifest([_mk_notifier(id="survivor")], plugin_id="local.good-one"),
            )
            bad_json = root / "local.bad-json"
            bad_json.mkdir()
            (bad_json / "plugin.json").write_text("{not json", encoding="utf-8")
            bad_notif = root / "local.bad-notif"
            bad_notif.mkdir()
            _write_manifest(
                bad_notif / "plugin.json",
                _mk_manifest(
                    [_mk_notifier(id="bad", signals=["incident", "bogus"])],
                    plugin_id="local.bad-notif",
                ),
            )
            deep = root / "local.deep-json"
            deep.mkdir()
            (deep / "plugin.json").write_text('{"a":' * 6000 + "1" + "}" * 6000, encoding="utf-8")
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual([r["id"] for r in payload["notifiers"]], ["survivor"])
        err_map = {e["pluginId"]: e["code"] for e in payload["errors"]}
        self.assertEqual(err_map.get("local.bad-json"), "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_map.get("local.bad-notif"), "INVALID_NOTIFIER_SIGNALS")
        self.assertEqual(err_map.get("local.deep-json"), "MANIFEST_PARSE_ERROR")
        for err in payload["errors"]:
            self.assertNotIn(str(root), err["message"])
            self.assertNotIn("C:\\", err["message"])

    def test_symlinked_plugin_dir_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            user_root = root / "user-plugins"
            user_root.mkdir()
            outside = root / "outside"
            plugin = outside / "local.evil-notifiers"
            plugin.mkdir(parents=True)
            _write_manifest(plugin / "plugin.json", _mk_manifest(plugin_id="local.evil-notifiers"))
            try:
                (user_root / "local.evil-notifiers").symlink_to(plugin, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation not permitted in this environment")
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=user_root)
        self.assertEqual(payload["notifiers"], [])
        self.assertIn("PLUGIN_SYMLINK_SKIPPED", _codes(payload))

    def test_oversized_manifest_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plugin = root / "local.huge"
            plugin.mkdir()
            (plugin / "plugin.json").write_text("x" * 1_000_001, encoding="utf-8")
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["notifiers"], [])
        self.assertIn("MANIFEST_TOO_LARGE", _codes(payload))

    def test_preflight_not_ready_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plugin = root / "local.stale-contracts"
            plugin.mkdir()
            # events.schema exists in core at 1.1.0: validation passes, the
            # SemVer range check fails preflight (BLOCKED), not validation.
            _write_manifest(
                plugin / "plugin.json",
                _mk_manifest(
                    contracts={"notifier.v1": "^1.0.0", "events.schema": "^2.0.0"},
                    plugin_id="local.stale-contracts",
                ),
            )
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["notifiers"], [])
        self.assertIn("PREFLIGHT_NOT_READY", _codes(payload))

    def test_declarative_runtime_notifiers_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plugin = root / "local.declarative"
            plugin.mkdir()
            _write_manifest(
                plugin / "plugin.json",
                _mk_manifest(
                    runtime={"kind": "declarative"},
                    plugin_id="local.declarative",
                ),
            )
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["notifiers"], [])
        self.assertIn("DECLARATIVE_CONTRIBUTION_NOT_ALLOWED", _codes(payload))

    def test_error_list_capped_at_100(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for idx in range(120):
                bad = root / f"local.bad-{idx:03d}"
                bad.mkdir()
                (bad / "plugin.json").write_text("{bad", encoding="utf-8")
            good = root / "local.zzz-good"
            good.mkdir()
            _write_manifest(
                good / "plugin.json",
                _mk_manifest([_mk_notifier(id="survived-cap")], plugin_id="local.zzz-good"),
            )
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["errors"]), 100)
        self.assertEqual([r["id"] for r in payload["notifiers"]], ["survived-cap"])

    def test_absent_roots_yield_empty_payload(self) -> None:
        payload = pn.discover_plugin_notifiers(
            bundled_dir=pathlib.Path("Z:/definitely-absent-plugins"),
            user_dir=pathlib.Path("Z:/also-absent-plugins"),
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], pn.NOTIFIERS_SCHEMA)
        self.assertEqual(payload["notifiers"], [])
        self.assertEqual(payload["errors"], [])

    def test_user_dir_env_override(self) -> None:
        with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": r"Z:\elsewhere\plugins"}):
            self.assertEqual(str(pn.default_user_plugins_dir()), r"Z:\elsewhere\plugins")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WOLFEPACK_USER_PLUGINS_DIR", None)
            os.environ.pop("WOLFEPACK_HOME", None)
            fallback = pn.default_user_plugins_dir()
            self.assertEqual(fallback.name, "plugins")
            self.assertEqual(fallback.parent.name, ".wolfepack")

    def test_bundled_repo_plugins_expose_no_sinks_yet(self) -> None:
        # Canary: the two bundled plugins (hue-alerts, dev-theme) do not
        # contribute notifiers on this branch; Hue graduates in a later slice.
        payload = pn.discover_plugin_notifiers(bundled_dir=REAL_PLUGINS, user_dir=pathlib.Path(tempfile.gettempdir()) / "absent-wp3qi12")
        self.assertEqual(payload["errors"], [])
        self.assertEqual(payload["notifiers"], [])


# ---------------------------------------------------------------------------
# 2. Quiet hours: the pure gate
# ---------------------------------------------------------------------------


class TestQuietHours(unittest.TestCase):
    def test_daytime_range(self) -> None:
        qh = {"startHour": 9, "endHour": 17}
        for hour in (9, 12, 16):
            self.assertTrue(pn.is_in_quiet_hours(qh, hour), hour)
        for hour in (8, 17, 22, 0):
            self.assertFalse(pn.is_in_quiet_hours(qh, hour), hour)
        quiet = {h for h in range(24) if pn.is_in_quiet_hours(qh, h)}
        self.assertEqual(quiet, set(range(9, 17)))

    def test_overnight_wraparound_range(self) -> None:
        qh = {"startHour": 22, "endHour": 7}
        for hour in (22, 23, 0, 3, 6):
            self.assertTrue(pn.is_in_quiet_hours(qh, hour), hour)
        for hour in (7, 8, 21):
            self.assertFalse(pn.is_in_quiet_hours(qh, hour), hour)
        quiet = {h for h in range(24) if pn.is_in_quiet_hours(qh, h)}
        self.assertEqual(quiet, {22, 23, 0, 1, 2, 3, 4, 5, 6})

    def test_zero_length_window_disabled(self) -> None:
        qh = {"startHour": 5, "endHour": 5}
        for hour in range(24):
            self.assertFalse(pn.is_in_quiet_hours(qh, hour), hour)

    def test_malformed_input_never_mutes(self) -> None:
        bad_configs = [
            None,
            "nope",
            {},
            {"startHour": 22},  # end missing
            {"endHour": 7},  # start missing
            {"startHour": 24, "endHour": 7},
            {"startHour": 22, "endHour": -1},
            {"startHour": True, "endHour": 7},  # bool is not an hour
            {"startHour": "22", "endHour": 7},
            {"startHour": 22.5, "endHour": 7},
        ]
        for qh in bad_configs:
            with self.subTest(quiet_hours=qh):
                self.assertFalse(pn.is_in_quiet_hours(qh, 23))

    def test_invalid_hour_values_not_quiet(self) -> None:
        qh = {"startHour": 22, "endHour": 7}
        for hour in (24, -1, "23", None, 3.5, True):
            with self.subTest(hour=hour):
                self.assertFalse(pn.is_in_quiet_hours(qh, hour))


# ---------------------------------------------------------------------------
# 3. Dispatch gates: signal filtering, cooldown, quiet hours
# ---------------------------------------------------------------------------


class TestDispatchGates(unittest.TestCase):
    def test_only_subscribed_sinks_match(self) -> None:
        bus = _bus_with(
            _sink(notifier_id="party", signals=["celebrate"], action="rpc:party"),
            _sink(notifier_id="siren", signals=["incident"], action="rpc:siren"),
        )
        caller = _StubCaller()
        celebrate = bus.dispatch("celebrate", rpc_caller=caller, now=1000.0)
        self.assertEqual(celebrate["matched"], 1)
        self.assertEqual(celebrate["delivered"], 1)
        self.assertEqual(celebrate["results"][0]["notifierId"], "party")
        incident = bus.dispatch("incident", rpc_caller=caller, now=1000.0)
        self.assertEqual(incident["matched"], 1)
        self.assertEqual(incident["results"][0]["notifierId"], "siren")
        self.assertEqual([c[1] for c in caller.calls], ["party", "siren"])

    def test_unknown_signal_raises_value_error(self) -> None:
        bus = _bus_with(_sink())
        for bad in ("panic", "", "INCIDENT", None, 42):
            with self.subTest(signal=bad):
                with self.assertRaises(ValueError):
                    bus.dispatch(bad, rpc_caller=_StubCaller())

    def test_non_callable_rpc_caller_raises(self) -> None:
        bus = _bus_with(_sink())
        with self.assertRaises(ValueError):
            bus.dispatch("incident", rpc_caller=None)

    def test_cooldown_suppresses_then_expires(self) -> None:
        bus = _bus_with(_sink(cooldown_sec=30))
        caller = _StubCaller()
        first = bus.dispatch("incident", rpc_caller=caller, now=1000.0)
        self.assertEqual(first["delivered"], 1)
        second = bus.dispatch("incident", rpc_caller=caller, now=1029.0)
        self.assertEqual(second["suppressed"], 1)
        self.assertEqual(second["results"][0]["outcome"], "suppressed_cooldown")
        self.assertEqual(len(caller.calls), 1)  # gate stopped it before the RPC
        third = bus.dispatch("incident", rpc_caller=caller, now=1030.0)
        self.assertEqual(third["delivered"], 1)  # exactly 30s elapsed: not < 30
        self.assertEqual(len(caller.calls), 2)

    def test_bypass_cooldown_delivers_and_refreshes_stamp(self) -> None:
        bus = _bus_with(_sink(cooldown_sec=300))
        caller = _StubCaller()
        bus.dispatch("incident", rpc_caller=caller, now=1000.0)
        bypassed = bus.dispatch("incident", rpc_caller=caller, now=1001.0, bypass_cooldown=True)
        self.assertEqual(bypassed["delivered"], 1)
        # The bypass delivery refreshed the stamp: a plain dispatch 1s later
        # is still inside the cooldown window.
        blocked = bus.dispatch("incident", rpc_caller=caller, now=1002.0)
        self.assertEqual(blocked["results"][0]["outcome"], "suppressed_cooldown")

    def test_cooldown_is_per_sink(self) -> None:
        bus = _bus_with(
            _sink(notifier_id="slowpoke", cooldown_sec=60, action="rpc:slow"),
            _sink(notifier_id="quickdraw", cooldown_sec=0, action="rpc:quick"),
        )
        caller = _StubCaller()
        for now in (1000.0, 1001.0):
            summary = bus.dispatch("incident", rpc_caller=caller, now=now)
        self.assertEqual(summary["matched"], 2)
        outcomes = {r["notifierId"]: r["outcome"] for r in summary["results"]}
        self.assertEqual(outcomes["slowpoke"], "suppressed_cooldown")
        self.assertEqual(outcomes["quickdraw"], "delivered")

    def test_quiet_hours_gate_with_bypass_signals(self) -> None:
        bus = _bus_with(
            _sink(
                signals=["incident", "celebrate"],
                quiet_hours={"startHour": 22, "endHour": 7, "bypassSignals": ["incident"]},
            )
        )
        caller = _StubCaller()
        incident = bus.dispatch("incident", rpc_caller=caller, now=1000.0, local_hour=23)
        self.assertEqual(incident["delivered"], 1)  # bypassed: incidents ring at 3 a.m.
        celebrate = bus.dispatch("celebrate", rpc_caller=caller, now=1001.0, local_hour=23)
        self.assertEqual(celebrate["suppressed"], 1)
        self.assertEqual(celebrate["results"][0]["outcome"], "suppressed_quiet_hours")
        morning = bus.dispatch("celebrate", rpc_caller=caller, now=1002.0, local_hour=8)
        self.assertEqual(morning["delivered"], 1)  # outside the 22..7 window

    def test_local_hour_none_skips_quiet_gate(self) -> None:
        bus = _bus_with(
            _sink(quiet_hours={"startHour": 22, "endHour": 7}),
        )
        caller = _StubCaller()
        summary = bus.dispatch("incident", rpc_caller=caller, now=1000.0, local_hour=None)
        self.assertEqual(summary["delivered"], 1)

    def test_quiet_gate_precedes_cooldown(self) -> None:
        bus = _bus_with(
            _sink(
                cooldown_sec=300,
                quiet_hours={"startHour": 22, "endHour": 7},
            )
        )
        caller = _StubCaller()
        bus.dispatch("incident", rpc_caller=caller, now=1000.0, local_hour=12)  # delivered
        both = bus.dispatch("incident", rpc_caller=caller, now=1001.0, local_hour=23)
        # Inside quiet hours AND inside cooldown: quiet-hours outcome wins.
        self.assertEqual(both["results"][0]["outcome"], "suppressed_quiet_hours")

    def test_error_outcome_never_touches_cooldown_stamp(self) -> None:
        bus = _bus_with(_sink(cooldown_sec=60, action="rpc:flaky"))
        caller = _StubCaller(boom={"flaky": RuntimeError("worker down")})
        first = bus.dispatch("incident", rpc_caller=caller, now=1000.0)
        self.assertEqual(first["errors"], 1)
        second = bus.dispatch("incident", rpc_caller=caller, now=1001.0)
        # last_sent was never stamped (only deliveries refresh it), so the
        # cooldown gate must NOT fire.
        self.assertEqual(second["errors"], 1)
        self.assertEqual(second["suppressed"], 0)


# ---------------------------------------------------------------------------
# 4. Fan-out isolation, RPC contract, summary shape, registration, audit
# ---------------------------------------------------------------------------


class TestDispatchIsolation(unittest.TestCase):
    def test_throwing_sink_never_blocks_siblings(self) -> None:
        bus = _bus_with(
            _sink(notifier_id="boom-sink", action="rpc:boom_method"),
            _sink(notifier_id="fine-sink", action="rpc:fine_method"),
        )
        caller = _StubCaller(boom={"boom_method": RuntimeError("exploded")})
        summary = bus.dispatch("incident", {"title": "x"}, rpc_caller=caller, now=1000.0)
        self.assertEqual(summary["matched"], 2)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["delivered"], 1)
        by_id = {r["notifierId"]: r for r in summary["results"]}
        self.assertEqual(by_id["boom-sink"]["outcome"], "error")
        self.assertEqual(by_id["boom-sink"]["errorType"], "RuntimeError")
        self.assertNotIn("exploded", json.dumps(summary))  # type name only, no message leak
        self.assertEqual(by_id["fine-sink"]["outcome"], "delivered")

    def test_rpc_caller_argument_contract(self) -> None:
        bus = _bus_with(_sink())
        caller = _StubCaller()
        bus.dispatch("incident", {"title": "Deploy done"}, rpc_caller=caller, now=1000.0)
        self.assertEqual(
            caller.calls,
            [
                (
                    "local.test-notifiers",
                    "send_alert",  # "rpc:" prefix stripped from the manifest action
                    {
                        "signal": "incident",
                        "notifier_id": "desk-lamp",
                        "payload": {"title": "Deploy done"},
                    },
                )
            ],
        )

    def test_rpc_payload_none_passthrough(self) -> None:
        bus = _bus_with(_sink())
        caller = _StubCaller()
        bus.dispatch("incident", rpc_caller=caller, now=1000.0)
        self.assertEqual(caller.calls[0][2], {"signal": "incident", "notifier_id": "desk-lamp", "payload": None})

    def test_summary_shape_and_no_match(self) -> None:
        bus = _bus_with(_sink(signals=["calm"]))
        caller = _StubCaller()
        empty = bus.dispatch("incident", rpc_caller=caller, now=1000.0)
        self.assertEqual(
            set(empty),
            {"ok", "signal", "matched", "delivered", "suppressed", "standby_degraded",
             "queued", "dropped", "errors", "results"},
        )
        self.assertEqual(empty["matched"], 0)
        self.assertEqual(empty["results"], [])
        self.assertEqual(empty["delivered"], 0)
        self.assertEqual(empty["suppressed"], 0)
        self.assertEqual(empty["errors"], 0)

        full = bus.dispatch("calm", rpc_caller=caller, now=1000.0)
        self.assertTrue(full["ok"])
        self.assertEqual(full["signal"], "calm")
        # matched always equals the sum of the outcome counters.
        total = full["delivered"] + full["suppressed"] + full["standby_degraded"] + full["queued"] + full["dropped"] + full["errors"]
        self.assertEqual(full["matched"], total)

    def test_register_rejects_malformed_records(self) -> None:
        bus = pn.PluginNotifierBus()
        bad_records = [
            _sink(sinkKey="notifier:wrong:key"),
            _sink(signals=[]),
            _sink(signals=["incident", "bogus"]),
            _sink(action="send_alert"),  # missing rpc: prefix
            _sink(action="rpc:"),
            _sink(cooldown_sec=-1),
            _sink(cooldown_sec=True),
            _sink(quiet_hours={"startHour": 24, "endHour": 7}),
            _sink(quiet_hours={"startHour": 22, "endHour": True}),
            _sink(quiet_hours={"startHour": 22, "endHour": 7, "bypassSignals": ["bogus"]}),
            _sink(offline_policy="skip"),
        ]
        for record in bad_records:
            with self.subTest(record=record):
                with self.assertRaises(ValueError):
                    pn.PluginNotifierBus().register(record)

    def test_register_rejects_duplicate_sink_key(self) -> None:
        bus = pn.PluginNotifierBus()
        bus.register(_sink())
        with self.assertRaises(ValueError):
            bus.register(_sink())

    def test_register_stores_normalized_copy(self) -> None:
        bus = pn.PluginNotifierBus()
        record = _sink()
        bus.register(record)
        record["signals"].append("calm")  # mutate the caller's dict
        record["cooldownSec"] = 999
        stored = bus.sinks()["notifier:local.test-notifiers:desk-lamp"]
        self.assertEqual(stored["signals"], ["incident"])
        self.assertEqual(stored["cooldownSec"], 0)

    def test_audit_ring_bounded_with_monotonic_seq(self) -> None:
        bus = _bus_with(_sink())
        caller = _StubCaller()
        for idx in range(150):
            bus.dispatch("incident", rpc_caller=caller, now=1000.0 + idx)
        audit = bus.recent_audit()
        self.assertEqual(len(audit), 100)
        self.assertEqual(audit[0]["seq"], 51)  # oldest 50 evicted
        self.assertEqual(audit[-1]["seq"], 150)
        self.assertEqual(audit[-1]["outcome"], "delivered")
        self.assertEqual(audit[-1]["signal"], "incident")
        self.assertEqual(audit[-1]["sinkKey"], "notifier:local.test-notifiers:desk-lamp")

    def test_clear_resets_everything(self) -> None:
        bus = _bus_with(_sink(cooldown_sec=60, offline_policy="queue"))
        bus.dispatch("incident", rpc_caller=_StubCaller(results={"send_alert": {"status": "standby_degraded"}}), now=1000.0)
        self.assertEqual(len(bus.recent_audit()), 1)
        bus.clear()
        self.assertEqual(bus.sinks(), {})
        self.assertEqual(bus.recent_audit(), [])
        self.assertEqual(bus.drain_queued("notifier:local.test-notifiers:desk-lamp", rpc_caller=_StubCaller())["pending"], 0)


# ---------------------------------------------------------------------------
# 5. Offline policies: standby_degraded / drop / queue + drain
# ---------------------------------------------------------------------------


class TestOfflinePolicies(unittest.TestCase):
    _STANDBY = {"status": "standby_degraded"}

    def test_standby_degraded_reports_without_tripping_breakers(self) -> None:
        bus = _bus_with(_sink())
        standby_caller = _StubCaller(results={"send_alert": self._STANDBY})
        summary = bus.dispatch("incident", rpc_caller=standby_caller, now=1000.0)
        self.assertEqual(summary["standby_degraded"], 1)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(summary["delivered"], 0)
        self.assertEqual(summary["results"][0]["outcome"], "standby_degraded")
        # Zero circuit-breaker trips: the sink is still healthy and delivers
        # on the very next (same-timestamp) dispatch once the worker recovers.
        healthy = bus.dispatch("incident", rpc_caller=_StubCaller(), now=1000.0)
        self.assertEqual(healthy["delivered"], 1)
        # And no queue was created behind the policy's back.
        drained = bus.drain_queued("notifier:local.test-notifiers:desk-lamp", rpc_caller=_StubCaller())
        self.assertEqual(drained["pending"], 0)
        self.assertEqual(drained["attempted"], 0)

    def test_drop_policy_drops_silently(self) -> None:
        bus = _bus_with(_sink(offline_policy="drop"))
        summary = bus.dispatch(
            "incident", rpc_caller=_StubCaller(results={"send_alert": self._STANDBY}), now=1000.0
        )
        self.assertEqual(summary["dropped"], 1)
        self.assertEqual(summary["results"][0]["outcome"], "dropped_offline")
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(summary["queued"], 0)

    def test_queue_policy_enqueues_then_drains(self) -> None:
        bus = _bus_with(_sink(offline_policy="queue"))
        queued = bus.dispatch(
            "incident",
            {"title": "overnight incident"},
            rpc_caller=_StubCaller(results={"send_alert": self._STANDBY}),
            now=1000.0,
        )
        self.assertEqual(queued["queued"], 1)
        self.assertEqual(queued["results"][0]["outcome"], "queued_offline")

        drain_caller = _StubCaller()
        drained = bus.drain_queued("notifier:local.test-notifiers:desk-lamp", rpc_caller=drain_caller, now=2000.0)
        self.assertTrue(drained["ok"])
        self.assertEqual(drained["attempted"], 1)
        self.assertEqual(drained["delivered"], 1)
        self.assertEqual(drained["pending"], 0)
        self.assertEqual(drained["results"][0]["outcome"], "delivered")
        self.assertEqual(
            drain_caller.calls,
            [
                (
                    "local.test-notifiers",
                    "send_alert",
                    {"signal": "incident", "notifier_id": "desk-lamp", "payload": {"title": "overnight incident"}},
                )
            ],
        )

    def test_queue_bounded_oldest_dropped(self) -> None:
        bus = _bus_with(_sink(offline_policy="queue"))
        standby = _StubCaller(results={"send_alert": self._STANDBY})
        for idx in range(70):
            summary = bus.dispatch("incident", {"seq": idx}, rpc_caller=standby, now=1000.0 + idx)
            self.assertEqual(summary["queued"], 1)
        # Bound is 64 per sink: the 6 oldest items were dropped.
        drain_caller = _StubCaller()
        drained = bus.drain_queued("notifier:local.test-notifiers:desk-lamp", rpc_caller=drain_caller, now=3000.0)
        self.assertEqual(drained["attempted"], 64)
        self.assertEqual(drained["delivered"], 64)
        self.assertEqual(drained["pending"], 0)
        replayed_seqs = [call[2]["payload"]["seq"] for call in drain_caller.calls]
        self.assertEqual(replayed_seqs, list(range(6, 70)))  # oldest-first, 0..5 gone

    def test_drain_failure_keeps_items_queued(self) -> None:
        bus = _bus_with(_sink(offline_policy="queue"))
        bus.dispatch(
            "incident", rpc_caller=_StubCaller(results={"send_alert": self._STANDBY}), now=1000.0
        )
        broken = bus.drain_queued(
            "notifier:local.test-notifiers:desk-lamp",
            rpc_caller=_StubCaller(boom={"send_alert": RuntimeError("still down")}),
            now=2000.0,
        )
        self.assertEqual(broken["failed"], 1)
        self.assertEqual(broken["pending"], 1)
        self.assertEqual(broken["results"][0]["outcome"], "error")
        self.assertEqual(broken["results"][0]["errorType"], "RuntimeError")
        # Worker recovers: the retained item replays.
        healed = bus.drain_queued(
            "notifier:local.test-notifiers:desk-lamp", rpc_caller=_StubCaller(), now=3000.0
        )
        self.assertEqual(healed["delivered"], 1)
        self.assertEqual(healed["pending"], 0)

    def test_drain_still_standby_defers(self) -> None:
        bus = _bus_with(_sink(offline_policy="queue"))
        bus.dispatch(
            "incident", rpc_caller=_StubCaller(results={"send_alert": self._STANDBY}), now=1000.0
        )
        deferred = bus.drain_queued(
            "notifier:local.test-notifiers:desk-lamp",
            rpc_caller=_StubCaller(results={"send_alert": self._STANDBY}),
            now=2000.0,
        )
        self.assertEqual(deferred["deferred"], 1)
        self.assertEqual(deferred["delivered"], 0)
        self.assertEqual(deferred["pending"], 1)
        self.assertEqual(deferred["results"][0]["outcome"], "standby_degraded")

    def test_drain_unknown_sink_and_bad_args(self) -> None:
        bus = _bus_with(_sink())
        drained = bus.drain_queued("notifier:nobody:here", rpc_caller=_StubCaller())
        self.assertTrue(drained["ok"])
        self.assertEqual(drained["pending"], 0)
        self.assertEqual(drained["attempted"], 0)
        self.assertEqual(drained["delivered"], 0)
        with self.assertRaises(ValueError):
            bus.drain_queued("", rpc_caller=_StubCaller())
        with self.assertRaises(ValueError):
            bus.drain_queued("notifier:local.test-notifiers:desk-lamp", rpc_caller=None)

    def test_drain_delivery_refreshes_cooldown_stamp(self) -> None:
        bus = _bus_with(_sink(cooldown_sec=30, offline_policy="queue"))
        bus.dispatch(
            "incident", rpc_caller=_StubCaller(results={"send_alert": self._STANDBY}), now=1000.0
        )
        bus.drain_queued("notifier:local.test-notifiers:desk-lamp", rpc_caller=_StubCaller(), now=1010.0)
        # The drain delivery stamped last_sent=1010: a dispatch 10s later is
        # still inside the 30s cooldown.
        blocked = bus.dispatch("incident", rpc_caller=_StubCaller(), now=1020.0)
        self.assertEqual(blocked["results"][0]["outcome"], "suppressed_cooldown")

    def test_standby_does_not_refresh_cooldown_stamp(self) -> None:
        bus = _bus_with(_sink(cooldown_sec=30))
        standby = _StubCaller(results={"send_alert": self._STANDBY})
        bus.dispatch("incident", rpc_caller=standby, now=1000.0)
        again = bus.dispatch("incident", rpc_caller=standby, now=1001.0)
        # Standby is not a delivery: no stamp, no cooldown suppression.
        self.assertEqual(again["standby_degraded"], 1)
        self.assertEqual(again["suppressed"], 0)


# ---------------------------------------------------------------------------
# 6. HTTP handler contract (fake handler; no live server)
# ---------------------------------------------------------------------------


class _FakeHandler:
    def __init__(self) -> None:
        self.json_calls: list[tuple] = []

    def _json(self, status: int, payload: dict, extra_headers: dict | None = None) -> None:
        self.json_calls.append((status, payload, dict(extra_headers or {})))


class TestHttpHandler(unittest.TestCase):
    def test_exact_path_serves_frozen_payload_no_store(self) -> None:
        canned = {"ok": True, "schema": pn.NOTIFIERS_SCHEMA, "notifiers": [], "errors": []}
        handler = _FakeHandler()
        with mock.patch.object(pn, "discover_plugin_notifiers", return_value=canned):
            handled = pn.handle_get_plugin_notifiers(handler, pn.NOTIFIERS_ROUTE_PATH)
        self.assertTrue(handled)
        self.assertEqual(len(handler.json_calls), 1)
        status, payload, headers = handler.json_calls[0]
        self.assertEqual(status, 200)
        self.assertEqual(headers, {"Cache-Control": "no-store"})
        self.assertIs(payload, canned)

    def test_other_paths_not_handled(self) -> None:
        handler = _FakeHandler()
        for path in (
            "/api/plugins/notifiers/extra",
            "/api/plugins/notifiers/",
            "/api/plugins/themes",
            "/api/plugins",
            "/api/plugins/notifiersX",
        ):
            with self.subTest(path=path):
                handler.json_calls.clear()
                self.assertFalse(pn.handle_get_plugin_notifiers(handler, path))
                self.assertEqual(handler.json_calls, [])

    def test_live_default_dirs_structural(self) -> None:
        # Default roots: bundled repo plugins + an empty user dir. The two
        # bundled plugins contribute no notifiers on this branch, so the
        # payload is empty but the response contract must hold.
        with tempfile.TemporaryDirectory() as empty_user:
            with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": empty_user}):
                handler = _FakeHandler()
                handled = pn.handle_get_plugin_notifiers(handler, pn.NOTIFIERS_ROUTE_PATH)
        self.assertTrue(handled)
        status, payload, headers = handler.json_calls[0]
        self.assertEqual(status, 200)
        self.assertEqual(headers, {"Cache-Control": "no-store"})
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "wolfeden-plugin-notifiers.v1")
        self.assertEqual(payload["notifiers"], [])
        self.assertEqual(payload["errors"], [])


# ---------------------------------------------------------------------------
# 7. Concurrency smoke + Hue graduation compatibility
# ---------------------------------------------------------------------------


class TestConcurrency(unittest.TestCase):
    def test_parallel_dispatches_are_serialized_and_counted(self) -> None:
        bus = _bus_with(_sink(signals=["incident", "attention", "celebrate", "calm"]))
        caller = _StubCaller()

        def _one(idx: int) -> dict:
            return bus.dispatch(
                ["incident", "attention", "celebrate", "calm"][idx % 4],
                rpc_caller=caller,
                now=1000.0 + idx,
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            summaries = list(pool.map(_one, range(100)))
        self.assertEqual(sum(s["delivered"] for s in summaries), 100)
        self.assertTrue(all(s["ok"] and s["matched"] == 1 for s in summaries))
        self.assertEqual(len(caller.calls), 100)
        audit = bus.recent_audit()
        self.assertEqual(len(audit), 100)  # ring bound holds under contention
        seqs = [entry["seq"] for entry in audit]
        self.assertEqual(len(set(seqs)), len(seqs))  # no duplicated seq stamps


class TestHueGraduationCompatibility(unittest.TestCase):
    """``local.hue-alerts``' legacy policy maps 1:1 onto ``notifier.v1``."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.hue_policy = json.loads(HUE_MANIFEST.read_text(encoding="utf-8"))["policy"]

    def test_legacy_quiet_hours_shape_wraps_overnight(self) -> None:
        qh = self.hue_policy["quietHours"]  # {"startHour": 22, "endHour": 7, "incidentDeskOnly": True}
        self.assertEqual((qh["startHour"], qh["endHour"]), (22, 7))
        self.assertTrue(pn.is_in_quiet_hours(qh, 23))
        self.assertTrue(pn.is_in_quiet_hours(qh, 3))
        self.assertFalse(pn.is_in_quiet_hours(qh, 8))
        self.assertFalse(pn.is_in_quiet_hours(qh, 21))

    def test_legacy_min_gap_maps_to_cooldown(self) -> None:
        gap = self.hue_policy["minGapSec"]  # 30
        self.assertEqual(gap, 30)
        bus = _bus_with(_sink(signals=["incident"], cooldown_sec=gap))
        caller = _StubCaller()
        self.assertEqual(bus.dispatch("incident", rpc_caller=caller, now=1000.0)["delivered"], 1)
        blocked = bus.dispatch("incident", rpc_caller=caller, now=1000.0 + gap - 1)
        self.assertEqual(blocked["results"][0]["outcome"], "suppressed_cooldown")
        self.assertEqual(bus.dispatch("incident", rpc_caller=caller, now=1000.0 + gap)["delivered"], 1)

    def test_all_four_legacy_signals_dispatch(self) -> None:
        signals = self.hue_policy["allowedSignals"]
        self.assertEqual(sorted(signals), sorted(pc.VALID_NOTIFIER_SIGNALS))
        bus = _bus_with(_sink(signals=signals))
        caller = _StubCaller()
        for idx, sig in enumerate(sorted(signals)):
            summary = bus.dispatch(sig, rpc_caller=caller, now=1000.0 + idx)
            self.assertEqual(summary["delivered"], 1, sig)

    def test_graduated_hue_manifest_round_trips(self) -> None:
        """A Hue-shaped ``notifier.v1`` manifest validates, preflights READY,
        and discovery normalizes it: quietHours keeps start/end/bypass, drops
        the legacy ``incidentDeskOnly`` key, cooldownSec carries minGapSec."""
        manifest = {
            "schema": pc.MANIFEST_SCHEMA,
            "id": "local.hue-alerts",
            "name": "Halo Hue Alerts",
            "version": "1.0.0",
            "origin": "local",
            "trustTier": "local_trusted",
            "contracts": {"notifier.v1": "^1.0.0"},
            "runtime": {"kind": "subprocess_rpc", "entry": "backend/worker.py"},
            "contributes": {
                "notifiers": [
                    {
                        "id": "hue-lights",
                        "name": "Hue Lights",
                        "signals": list(self.hue_policy["allowedSignals"]),
                        "action": "rpc:alert.dispatch",
                        "cooldownSec": self.hue_policy["minGapSec"],
                        "quietHours": {
                            "startHour": self.hue_policy["quietHours"]["startHour"],
                            "endHour": self.hue_policy["quietHours"]["endHour"],
                            # incidentDeskOnly maps onto bypassSignals at graduation.
                            "bypassSignals": ["incident"],
                        },
                        "offlinePolicy": "standby_degraded",
                    }
                ]
            },
        }
        validation = pc.validate_manifest(manifest)
        self.assertTrue(validation["ok"], validation["errors"])
        preflight = pc.preflight_plugin(manifest)
        self.assertEqual(preflight["verdict"], "READY", preflight["reasons"])

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plugin = root / "local.hue-alerts"
            plugin.mkdir()
            _write_manifest(plugin / "plugin.json", manifest)
            payload = pn.discover_plugin_notifiers(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["errors"], [])
        record = payload["notifiers"][0]
        self.assertEqual(record["sinkKey"], "notifier:local.hue-alerts:hue-lights")
        self.assertEqual(record["cooldownSec"], 30)
        self.assertEqual(
            record["quietHours"],
            {"startHour": 22, "endHour": 7, "bypassSignals": ["incident"]},
        )
        self.assertNotIn("incidentDeskOnly", record["quietHours"])

        # Runtime semantics on the discovered record: incidents bypass the
        # overnight window; celebrations stay silent until morning.
        bus = _bus_with(record)
        caller = _StubCaller()
        night_incident = bus.dispatch("incident", rpc_caller=caller, now=1000.0, local_hour=23)
        self.assertEqual(night_incident["delivered"], 1)
        night_celebrate = bus.dispatch("celebrate", rpc_caller=caller, now=1001.0, local_hour=23)
        self.assertEqual(night_celebrate["results"][0]["outcome"], "suppressed_quiet_hours")
        # t=1031: past the 30s cooldown stamped by the incident delivery at
        # t=1000, and outside the 22..7 quiet window.
        morning_celebrate = bus.dispatch("celebrate", rpc_caller=caller, now=1031.0, local_hour=8)
        self.assertEqual(morning_celebrate["delivered"], 1)


if __name__ == "__main__":
    unittest.main()