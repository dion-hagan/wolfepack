"""Hermetic tests for declarative plugin schedules (Bead wp-3qi.11, Wave 1B).

Six groups:

1. ``TestDiscovery`` -- bundled + user roots, ``plugin:<pid>:<sid>``
   namespacing, rpc-method extraction, record defaults, user-overrides-bundled
   by manifest id, duplicate-id isolation, symlink escape refusal, 1 MB cap,
   BOM / non-object roots, invalid schedules isolated into ``errors``,
   preflight-not-ready refusal, the 100-error cap, absent roots and the
   ``WOLFEPACK_USER_PLUGINS_DIR`` / ``WOLFEPACK_HOME`` resolution order.
2. ``TestRuntimeStates`` -- ``enabledByDefault: false`` starts disabled,
   ``minGapSec`` cooldown skips with ``force=True`` override, manual
   pause/resume, unknown keys, invalid callers, and the exact RPC arguments
   the injected caller receives.
3. ``TestStandbyDegraded`` -- a ``{"status": "standby_degraded"}`` result or a
   raised :class:`StandbyDegradedError` auto-pauses a ``standby_degraded``
   policy schedule with **0 circuit-breaker trips and 0 consecutive errors**,
   ``probe_and_resume_standby`` resumes cleanly when the probe is healthy,
   unhealthy/raising probes keep the pause, ``skip``/``pause`` policies do not
   pause, and repeated degrade/resume cycles never trip the breaker.
4. ``TestCircuitBreaker`` -- repeated hard exceptions trip the per-schedule
   breaker (state ``disabled``, ``circuit_breaker_open`` until re-armed) in
   strict isolation from sibling plugin schedules; successes reset the
   consecutive-error counter; degraded runs never count toward it.
5. ``TestSyncWithScheduler`` -- idempotent add/update/remove diff over
   ``upsert``/``list_schedules`` and ``register``/``remove`` protocols, the
   advisory no-mutator mode, and the guarantee that ``builtin-*`` / ``sched-*``
   ids are never touched.
6. ``TestHttpEndpoint`` -- ``GET /api/plugins/schedules`` serves 200 +
   ``Cache-Control: no-store`` with the frozen schema (injected manager and
   refreshed default manager), and other paths return False untouched.

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module
load, discovery tests use explicit temp dirs, the default-manager test patches
:func:`plugin_schedules.discover_plugin_schedules` and restores module state,
and no test touches ``:4100``, live ``~/.wolfepack`` state or real plugins.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing wolfeden plugin modules so module-level
# state paths are redirected away from live ~/.wolfepack state.
_isolation.install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_schedules as ps  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _base_manifest(*, pid: str = "local.sched-demo", name: str = "Sched Demo",
                   version: str = "1.0.0", contributes: dict | None = None,
                   contracts: dict | None = None) -> dict:
    return {
        "schema": pc.MANIFEST_SCHEMA,
        "id": pid,
        "name": name,
        "version": version,
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": contracts if contracts is not None else {"schedules.declarative": "^1.0.0"},
        "runtime": {"kind": "subprocess_rpc", "entry": "worker.py"},
        "contributes": contributes if contributes is not None else {},
    }


def _schedule(**overrides) -> dict:
    sched = {
        "id": "bridge-heartbeat",
        "cron": "*/15 * * * *",
        "action": "rpc:check_bridge",
        "description": "Poll bridge health every 15 minutes.",
        "enabledByDefault": True,
        "offlinePolicy": "standby_degraded",
        "minGapSec": 60,
    }
    sched.update(overrides)
    return sched


def _write_plugin(root: pathlib.Path, dirname: str, manifest: dict) -> pathlib.Path:
    plugin_dir = root / dirname
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return plugin_dir


def _write_raw(root: pathlib.Path, dirname: str, raw: bytes) -> pathlib.Path:
    plugin_dir = root / dirname
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_bytes(raw)
    return plugin_dir


def _record(plugin_id: str = "local.demo", sid: str = "heartbeat", **overrides) -> dict:
    method = sid.replace("-", "_")
    rec = {
        "key": f"plugin:{plugin_id}:{sid}",
        "pluginId": plugin_id,
        "pluginName": "Demo Plugin",
        "pluginVersion": "1.0.0",
        "source": "user",
        "scheduleId": sid,
        "name": f"Demo Plugin {sid}",
        "cron": "*/15 * * * *",
        "action": f"rpc:{method}",
        "rpcMethod": method,
        "enabledByDefault": True,
        "offlinePolicy": "standby_degraded",
        "minGapSec": 0,
    }
    rec.update(overrides)
    return rec


def _ok_caller(calls: list | None = None, result: dict | None = None):
    def caller(plugin_id: str, method: str, payload: dict):
        if calls is not None:
            calls.append((plugin_id, method, dict(payload)))
        return result if result is not None else {"ok": True, "status": "ok"}
    return caller


def _raising_caller(exc: Exception):
    def caller(plugin_id: str, method: str, payload: dict):
        raise exc
    return caller


class _FakeHandler:
    """Minimal handler double capturing ``_json`` calls (no real HTTP)."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, dict, dict]] = []

    def _json(self, status: int, payload: dict, extra_headers: dict | None = None) -> None:
        self.calls.append((status, payload, extra_headers or {}))


class _FakeScheduler:
    """Scheduler-like double with ``upsert`` / ``remove`` / ``list_schedules``."""

    def __init__(self, initial_ids=()) -> None:
        self.items: dict[str, dict] = {sid: {"id": sid} for sid in initial_ids}
        self.calls: list[tuple[str, str]] = []

    def upsert(self, payload: dict) -> None:
        self.calls.append(("upsert", str(payload.get("id"))))
        self.items[str(payload["id"])] = dict(payload)

    def remove(self, key: str) -> None:
        self.calls.append(("remove", key))
        self.items.pop(key, None)

    def list_schedules(self) -> list[dict]:
        return [dict(v) for v in self.items.values()]


class _RegisterRemoveScheduler:
    """Scheduler-like double speaking the ``register``/``remove`` protocol."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []

    def register(self, key: str, payload: dict) -> None:
        self.calls.append(("register", key))
        self.items[key] = dict(payload)

    def remove(self, key: str) -> None:
        self.calls.append(("remove", key))
        self.items.pop(key, None)

    def list_schedules(self) -> list[dict]:
        return [{"id": k} for k in self.items]


class _ReadOnlyScheduler:
    """Scheduler-like double with only ``list_schedules`` (advisory mode)."""

    def __init__(self, ids=()) -> None:
        self._ids = list(ids)

    def list_schedules(self) -> list[dict]:
        return [{"id": i} for i in self._ids]


# ---------------------------------------------------------------------------
# 1. Discovery
# ---------------------------------------------------------------------------


class TestDiscovery(unittest.TestCase):
    def test_bundled_and_user_schedules_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bundled = root / "bundle"
            user = root / "user"
            _write_plugin(bundled, "local.bundle-demo", _base_manifest(
                pid="local.bundle-demo", name="Bundle Demo",
                contributes={"schedules": [
                    _schedule(id="nightly-sync", cron="0 9 * * 1-5", action="rpc:sync_now"),
                    _schedule(id="health-probe", cron="*/5 * * * *", action="rpc:health_probe"),
                ]},
            ))
            _write_plugin(user, "local.user-demo", _base_manifest(
                pid="local.user-demo", name="User Demo",
                contributes={"schedules": [_schedule(id="desk-lamp-poll")]},
            ))
            payload = ps.discover_plugin_schedules(bundled_dir=bundled, user_dir=user)

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "wolfeden-plugin-schedules.v1")
        self.assertEqual(payload["errors"], [])
        keys = [s["key"] for s in payload["schedules"]]
        self.assertEqual(keys, [
            "plugin:local.bundle-demo:nightly-sync",
            "plugin:local.bundle-demo:health-probe",
            "plugin:local.user-demo:desk-lamp-poll",
        ])
        first = payload["schedules"][0]
        self.assertEqual(first["source"], "bundled")
        self.assertEqual(first["pluginId"], "local.bundle-demo")
        self.assertEqual(first["pluginName"], "Bundle Demo")
        self.assertEqual(first["pluginVersion"], "1.0.0")
        self.assertEqual(first["scheduleId"], "nightly-sync")
        self.assertEqual(first["cron"], "0 9 * * 1-5")
        self.assertEqual(first["action"], "rpc:sync_now")
        self.assertEqual(first["rpcMethod"], "sync_now")
        self.assertEqual(first["description"], "Poll bridge health every 15 minutes.")
        self.assertTrue(first["enabledByDefault"])
        self.assertEqual(first["offlinePolicy"], "standby_degraded")
        self.assertEqual(first["minGapSec"], 60)
        last = payload["schedules"][-1]
        self.assertEqual(last["source"], "user")
        self.assertEqual(last["pluginId"], "local.user-demo")

    def test_record_defaults_for_minimal_schedule(self) -> None:
        minimal = {"id": "nightly-sync", "cron": "0 9 * * 1-5", "action": "rpc:sync_now"}
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _write_plugin(root, "local.min-demo", _base_manifest(
                pid="local.min-demo", name="Min Demo", contributes={"schedules": [minimal]},
            ))
            payload = ps.discover_plugin_schedules(bundled_dir=root / "absent", user_dir=root)
        rec = payload["schedules"][0]
        self.assertTrue(rec["enabledByDefault"])
        self.assertEqual(rec["offlinePolicy"], "skip")  # conservative default: no auto-pause
        self.assertEqual(rec["minGapSec"], 0)
        self.assertNotIn("description", rec)
        self.assertEqual(rec["name"], "Min Demo nightly-sync"[:120])

    def test_user_plugin_overrides_bundled_same_manifest_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bundled = root / "bundle"
            user = root / "user"
            _write_plugin(bundled, "local.same-id", _base_manifest(
                pid="local.same-id", name="Bundled",
                contributes={"schedules": [_schedule(id="alpha-probe")]},
            ))
            _write_plugin(user, "local.same-id-copy", _base_manifest(
                pid="local.same-id", name="User Wins",
                contributes={"schedules": [_schedule(id="beta-probe")]},
            ))
            payload = ps.discover_plugin_schedules(bundled_dir=bundled, user_dir=user)
        self.assertEqual(len(payload["schedules"]), 1)
        rec = payload["schedules"][0]
        self.assertEqual(rec["source"], "user")
        self.assertEqual(rec["pluginName"], "User Wins")
        self.assertEqual(rec["scheduleId"], "beta-probe")
        self.assertEqual(payload["errors"], [])

    def test_duplicate_manifest_id_in_same_root_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _write_plugin(root, "local.dup-a", _base_manifest(
                pid="local.dup-plugin", name="First",
                contributes={"schedules": [_schedule(id="first-probe")]},
            ))
            _write_plugin(root, "local.dup-b", _base_manifest(
                pid="local.dup-plugin", name="Second",
                contributes={"schedules": [_schedule(id="second-probe")]},
            ))
            payload = ps.discover_plugin_schedules(bundled_dir=root / "absent", user_dir=root)
        # Sorted iteration keeps local.dup-a first; the duplicate is reported.
        self.assertEqual([s["key"] for s in payload["schedules"]],
                         ["plugin:local.dup-plugin:first-probe"])
        self.assertEqual([s["pluginName"] for s in payload["schedules"]], ["First"])
        dup = [e for e in payload["errors"] if e["code"] == "PLUGIN_ID_DUPLICATE"]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0]["pluginId"], "local.dup-plugin")

    def test_plugins_without_schedules_silently_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _write_plugin(root, "local.no-contributes", _base_manifest(pid="local.no-contributes"))
            _write_plugin(root, "local.empty-schedules", _base_manifest(
                pid="local.empty-schedules", contributes={"schedules": []},
            ))
            payload = ps.discover_plugin_schedules(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["schedules"], [])
        self.assertEqual(payload["errors"], [])

    def test_bad_plugins_isolated_into_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _write_plugin(root, "local.good-demo", _base_manifest(
                pid="local.good-demo",
                contributes={"schedules": [_schedule(id="good-probe")]},
            ))
            _write_raw(root, "local.broken-json", b"{not json")
            _write_raw(root, "local.bom-manifest", b"\xef\xbb\xbf" + json.dumps(
                _base_manifest(pid="local.bom-manifest",
                               contributes={"schedules": [_schedule(id="bom-probe")]})).encode("utf-8"))
            _write_raw(root, "local.list-root", b"[1, 2, 3]")
            _write_plugin(root, "local.bad-cron", _base_manifest(
                pid="local.bad-cron",
                contributes={"schedules": [_schedule(id="bad-cron", cron="* * * *")]},
            ))
            _write_plugin(root, "local.not-ready", _base_manifest(
                pid="local.not-ready",
                contracts={"schedules.declarative": "^1.0.0", "ui.saved_views": "^99.0.0"},
                contributes={"schedules": [_schedule(id="nr-probe")]},
            ))
            payload = ps.discover_plugin_schedules(bundled_dir=root / "absent", user_dir=root)

        self.assertEqual([s["key"] for s in payload["schedules"]],
                         ["plugin:local.good-demo:good-probe"])
        codes = {e["pluginId"]: e["code"] for e in payload["errors"]}
        self.assertEqual(codes.get("local.broken-json"), "MANIFEST_PARSE_ERROR")
        self.assertEqual(codes.get("local.bom-manifest"), "MANIFEST_PARSE_ERROR")
        self.assertEqual(codes.get("local.list-root"), "MANIFEST_PARSE_ERROR")
        self.assertEqual(codes.get("local.bad-cron"), "INVALID_SCHEDULE_CRON")
        self.assertEqual(codes.get("local.not-ready"), "PREFLIGHT_NOT_READY")

    def test_symlinked_plugin_dir_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            user_root = root / "user-plugins"
            user_root.mkdir()
            outside = root / "outside"
            plugin = outside / "local.evil-demo"
            _write_plugin(outside, "local.evil-demo", _base_manifest(
                pid="local.evil-demo",
                contributes={"schedules": [_schedule(id="evil-probe")]},
            ))
            try:
                (user_root / "local.evil-demo").symlink_to(plugin, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation not permitted in this environment")
            payload = ps.discover_plugin_schedules(bundled_dir=root / "absent", user_dir=user_root)
        self.assertEqual(payload["schedules"], [])
        self.assertIn("PLUGIN_SYMLINK_SKIPPED", {e["code"] for e in payload["errors"]})

    def test_oversized_manifest_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            raw = json.dumps(_base_manifest(pid="local.huge",
                                            contributes={"schedules": [_schedule(id="huge-probe")]})).encode("utf-8")
            _write_raw(root, "local.huge-demo", raw + b" " * (ps._MAX_MANIFEST_BYTES + 1))
            payload = ps.discover_plugin_schedules(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(payload["schedules"], [])
        self.assertIn("MANIFEST_TOO_LARGE", {e["code"] for e in payload["errors"]})

    def test_error_list_capped_at_100(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for i in range(120):
                _write_raw(root, f"local.broken-{i:03d}", b"{not json")
            payload = ps.discover_plugin_schedules(bundled_dir=root / "absent", user_dir=root)
        self.assertEqual(len(payload["errors"]), 100)

    def test_absent_roots_yield_empty_payload(self) -> None:
        payload = ps.discover_plugin_schedules(
            bundled_dir=pathlib.Path("Z:/definitely-absent-plugins"),
            user_dir=pathlib.Path("Z:/also-absent-plugins"),
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schedules"], [])
        self.assertEqual(payload["errors"], [])

    def test_user_dir_env_override(self) -> None:
        with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": r"Z:\elsewhere\plugins"}):
            self.assertEqual(str(ps.default_user_plugins_dir()), r"Z:\elsewhere\plugins")
        with mock.patch.dict(os.environ, {"WOLFEPACK_HOME": r"Z:\wolf-home"}, clear=False):
            os.environ.pop("WOLFEPACK_USER_PLUGINS_DIR", None)
            self.assertEqual(str(ps.default_user_plugins_dir()), str(pathlib.Path(r"Z:\wolf-home") / "plugins"))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WOLFEPACK_USER_PLUGINS_DIR", None)
            os.environ.pop("WOLFEPACK_HOME", None)
            fallback = ps.default_user_plugins_dir()
            self.assertEqual(fallback.name, "plugins")
            self.assertEqual(fallback.parent.name, ".wolfepack")

    def test_real_bundled_plugins_discover_cleanly(self) -> None:
        # The shipped plugins/ tree has no schedule plugins yet; discovery must
        # still succeed with zero errors (no regression for wp-3qi.8 themes).
        payload = ps.discover_plugin_schedules(bundled_dir=ROOT / "plugins",
                                               user_dir=pathlib.Path("Z:/absent"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["errors"], [])
        self.assertEqual(payload["schedules"], [])


# ---------------------------------------------------------------------------
# 2. Runtime states: disabled-by-default, cooldowns, manual pause
# ---------------------------------------------------------------------------


class TestRuntimeStates(unittest.TestCase):
    def test_enabled_by_default_false_starts_disabled(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[
            _record(sid="opt-in-job", enabledByDefault=False),
        ])
        key = "plugin:local.demo:opt-in-job"
        self.assertEqual(mgr.get_state(key)["state"], ps.STATE_DISABLED)
        result = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1000.0)
        self.assertEqual(result["outcome"], "skipped_disabled")
        self.assertTrue(result["ok"])
        # force does not resurrect a disabled schedule.
        forced = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=9999.0, force=True)
        self.assertEqual(forced["outcome"], "skipped_disabled")
        enabled = mgr.set_enabled(key, True)
        self.assertEqual(enabled["outcome"], "enabled")
        ran = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=2000.0)
        self.assertEqual(ran["outcome"], "ok")

    def test_min_gap_cooldown_and_force_override(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[
            _record(sid="rate-limited", minGapSec=60),
        ])
        key = "plugin:local.demo:rate-limited"
        first = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1000.0)
        self.assertEqual(first["outcome"], "ok")
        second = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1030.0)
        self.assertEqual(second["outcome"], "skipped_cooldown")
        self.assertTrue(second["ok"])
        self.assertEqual(second["retryAfterSec"], 30.0)
        # force bypasses the cooldown (and re-bases the gap from the new run).
        forced = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1030.0, force=True)
        self.assertEqual(forced["outcome"], "ok")
        blocked = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1060.0)
        self.assertEqual(blocked["outcome"], "skipped_cooldown")
        self.assertEqual(blocked["retryAfterSec"], 30.0)
        later = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1090.0)
        self.assertEqual(later["outcome"], "ok")
        state = mgr.get_state(key)
        self.assertEqual(state["runsTotal"], 3)
        self.assertEqual(state["skipsTotal"], 2)

    def test_zero_min_gap_never_cools(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[_record(sid="free-runner")])
        key = "plugin:local.demo:free-runner"
        for i in range(5):
            result = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1000.0 + i)
            self.assertEqual(result["outcome"], "ok")
        self.assertEqual(mgr.get_state(key)["skipsTotal"], 0)

    def test_manual_pause_and_resume(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[_record(sid="nap-time")])
        key = "plugin:local.demo:nap-time"
        paused = mgr.pause(key, reason="maintenance window")
        self.assertEqual(paused["outcome"], "paused")
        self.assertEqual(paused["state"], ps.STATE_PAUSED_MANUAL)
        skipped = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=1000.0)
        self.assertEqual(skipped["outcome"], "skipped_paused_manual")
        again = mgr.pause(key)
        self.assertEqual(again["outcome"], "not_paused")
        resumed = mgr.resume(key)
        self.assertEqual(resumed["outcome"], "resumed")
        self.assertEqual(resumed["state"], ps.STATE_ACTIVE)
        ran = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=2000.0)
        self.assertEqual(ran["outcome"], "ok")

    def test_unknown_key_and_invalid_caller(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[_record()])
        missing = mgr.execute_schedule("plugin:local.demo:nope", rpc_caller=_ok_caller(), now=1000.0)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["outcome"], "unknown_schedule")
        bad_caller = mgr.execute_schedule("plugin:local.demo:heartbeat", rpc_caller=None, now=1000.0)
        self.assertFalse(bad_caller["ok"])
        self.assertEqual(bad_caller["outcome"], "invalid_caller")
        self.assertEqual(mgr.get_state("plugin:local.demo:nope"), None)
        self.assertIsNone(mgr.get_record("plugin:local.demo:nope"))

    def test_rpc_caller_receives_contract_arguments(self) -> None:
        calls: list = []
        mgr = ps.PluginScheduleManager(discovery=[
            _record(plugin_id="local.wired", sid="check-bridge", action="rpc:check_bridge",
                    rpcMethod="check_bridge"),
        ])
        result = mgr.execute_schedule(
            "plugin:local.wired:check-bridge", rpc_caller=_ok_caller(calls), now=1000.0,
        )
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(calls, [("local.wired", "check_bridge", {
            "schedule_id": "check-bridge",
            "schedule_key": "plugin:local.wired:check-bridge",
        })])
        self.assertEqual(result["status"], "ok")
        self.assertIn('"status"', result["resultPreview"])

    def test_load_preserves_runtime_state_by_key(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[_record(sid="keeper"), _record(sid="dropped")])
        mgr.execute_schedule("plugin:local.demo:keeper", rpc_caller=_ok_caller(), now=500.0)
        mgr.pause("plugin:local.demo:keeper", reason="hold")
        mgr.load([_record(sid="keeper", cron="0 * * * *"), _record(sid="added")])
        state = mgr.get_state("plugin:local.demo:keeper")
        self.assertEqual(state["state"], ps.STATE_PAUSED_MANUAL)
        self.assertEqual(state["lastRunAt"], "1970-01-01T00:08:20.000Z")  # survived reload
        self.assertIsNone(mgr.get_state("plugin:local.demo:dropped"))
        fresh = mgr.get_state("plugin:local.demo:added")
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh["state"], ps.STATE_ACTIVE)

    def test_snapshot_shape_and_summary(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[
            _record(sid="one", enabledByDefault=False),
            _record(sid="two", plugin_id="local.other"),
        ])
        mgr.execute_schedule("plugin:local.other:two", rpc_caller=_ok_caller(), now=1000.0)
        snap = mgr.snapshot()
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["schema"], ps.SCHEDULES_SCHEMA)
        self.assertEqual(snap["count"], 2)
        summary = snap["summary"]
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary[ps.STATE_DISABLED], 1)
        self.assertEqual(summary[ps.STATE_ACTIVE], 1)
        self.assertEqual(summary["runsTotal"], 1)
        self.assertEqual(summary["circuitBreakerTrips"], 0)
        entry = next(s for s in snap["schedules"] if s["key"] == "plugin:local.other:two")
        self.assertEqual(entry["state"], ps.STATE_ACTIVE)
        self.assertEqual(entry["lastStatus"], "ok")
        self.assertEqual(entry["runsTotal"], 1)


# ---------------------------------------------------------------------------
# 3. standby_degraded auto-pause & auto-resume
# ---------------------------------------------------------------------------


class TestStandbyDegraded(unittest.TestCase):
    def _paused_manager(self, **overrides) -> "ps.PluginScheduleManager":
        return ps.PluginScheduleManager(discovery=[_record(sid="bridge-heartbeat", **overrides)])

    def test_degraded_result_auto_pauses_with_zero_trips(self) -> None:
        mgr = self._paused_manager()
        key = "plugin:local.demo:bridge-heartbeat"
        result = mgr.execute_schedule(
            key,
            rpc_caller=_ok_caller(result={"ok": False, "status": "standby_degraded",
                                          "reason": "bridge host offline"}),
            now=1000.0,
        )
        self.assertTrue(result["ok"])  # graceful policy outcome, not a host fault
        self.assertEqual(result["outcome"], "standby_degraded")
        self.assertEqual(result["state"], ps.STATE_PAUSED_STANDBY)
        self.assertEqual(result["consecutiveErrors"], 0)
        self.assertEqual(result["circuitBreakerTrips"], 0)  # ZERO trips, per the Bead
        self.assertEqual(result["reason"], "bridge host offline")
        self.assertTrue(result["remediation"])
        state = mgr.get_state(key)
        self.assertEqual(state["state"], ps.STATE_PAUSED_STANDBY)
        self.assertEqual(state["lastStatus"], "standby_degraded")
        self.assertEqual(state["consecutiveErrors"], 0)
        self.assertEqual(state["circuitBreakerTrips"], 0)
        self.assertEqual(state["runsTotal"], 1)
        # The paused schedule skips instead of firing again.
        skipped = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=5000.0)
        self.assertEqual(skipped["outcome"], "skipped_paused_standby")
        self.assertTrue(skipped["remediation"])
        self.assertEqual(mgr.get_state(key)["skipsTotal"], 1)

    def test_degraded_exception_auto_pauses_with_remediation(self) -> None:
        mgr = self._paused_manager()
        key = "plugin:local.demo:bridge-heartbeat"
        exc = ps.StandbyDegradedError("gpu worker absent", remediation="check nvidia-smi")
        result = mgr.execute_schedule(key, rpc_caller=_raising_caller(exc), now=1000.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outcome"], "standby_degraded")
        self.assertEqual(result["state"], ps.STATE_PAUSED_STANDBY)
        self.assertEqual(result["reason"], "gpu worker absent")
        self.assertEqual(result["remediation"], "check nvidia-smi")
        self.assertEqual(result["consecutiveErrors"], 0)
        self.assertEqual(result["circuitBreakerTrips"], 0)

    def test_auto_resume_when_probe_healthy(self) -> None:
        mgr = self._paused_manager()
        key = "plugin:local.demo:bridge-heartbeat"
        mgr.execute_schedule(
            key,
            rpc_caller=_ok_caller(result={"status": "standby_degraded", "reason": "offline"}),
            now=1000.0,
        )
        resumed = mgr.probe_and_resume_standby(key, probe_fn=lambda k: {"status": "ok"})
        self.assertTrue(resumed["ok"])
        self.assertEqual(resumed["outcome"], "resumed")
        self.assertEqual(resumed["state"], ps.STATE_ACTIVE)
        self.assertTrue(resumed["recoveredFromDegraded"])
        self.assertEqual(mgr.get_state(key)["state"], ps.STATE_ACTIVE)
        # Fires normally again after the auto-resume.
        ran = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=2000.0)
        self.assertEqual(ran["outcome"], "ok")

    def test_probe_unhealthy_and_probe_error_keep_pause(self) -> None:
        mgr = self._paused_manager()
        key = "plugin:local.demo:bridge-heartbeat"
        mgr.execute_schedule(
            key,
            rpc_caller=_ok_caller(result={"status": "standby_degraded", "reason": "offline"}),
            now=1000.0,
        )
        unhealthy = mgr.probe_and_resume_standby(key, probe_fn=lambda k: {"status": "standby_degraded"})
        self.assertEqual(unhealthy["outcome"], "probe_unhealthy")
        self.assertEqual(unhealthy["state"], ps.STATE_PAUSED_STANDBY)
        falsy = mgr.probe_and_resume_standby(key, probe_fn=lambda k: False)
        self.assertEqual(falsy["outcome"], "probe_unhealthy")

        def boom(k: str):
            raise ConnectionError("probe host unreachable")
        errored = mgr.probe_and_resume_standby(key, probe_fn=boom)
        self.assertFalse(errored["ok"])
        self.assertEqual(errored["outcome"], "probe_error")
        self.assertEqual(errored["state"], ps.STATE_PAUSED_STANDBY)
        self.assertIn("ConnectionError", errored["error"])
        # Probe failures never count toward the circuit breaker.
        state = mgr.get_state(key)
        self.assertEqual(state["circuitBreakerTrips"], 0)
        self.assertEqual(state["consecutiveErrors"], 0)

    def test_probe_on_non_paused_schedule_is_noop(self) -> None:
        mgr = self._paused_manager()
        key = "plugin:local.demo:bridge-heartbeat"
        noop = mgr.probe_and_resume_standby(key, probe_fn=lambda k: {"status": "ok"})
        self.assertEqual(noop["outcome"], "not_paused_standby")
        self.assertEqual(noop["state"], ps.STATE_ACTIVE)
        missing = mgr.probe_and_resume_standby("plugin:local.demo:nope", probe_fn=lambda k: True)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["outcome"], "unknown_schedule")
        bad = mgr.probe_and_resume_standby(key, probe_fn=None)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["outcome"], "invalid_probe")

    def test_skip_policy_degrades_without_pausing(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[
            _record(sid="skipper", offlinePolicy="skip"),
            _record(sid="pauser", plugin_id="local.other", offlinePolicy="pause"),
        ])
        degraded_result = {"status": "standby_degraded", "reason": "offline"}
        for key in ("plugin:local.demo:skipper", "plugin:local.other:pauser"):
            result = mgr.execute_schedule(key, rpc_caller=_ok_caller(result=degraded_result), now=1000.0)
            self.assertTrue(result["ok"])
            self.assertEqual(result["outcome"], "degraded")
            self.assertEqual(result["state"], ps.STATE_ACTIVE)  # no pause for skip/pause
            self.assertEqual(result["consecutiveErrors"], 0)
            self.assertEqual(result["circuitBreakerTrips"], 0)
            self.assertEqual(result["reason"], "offline")

    def test_repeated_degrade_resume_cycles_never_trip_breaker(self) -> None:
        mgr = self._paused_manager()
        key = "plugin:local.demo:bridge-heartbeat"
        degraded_caller = _ok_caller(result={"status": "standby_degraded", "reason": "offline"})
        for cycle in range(3):
            t = 1000.0 + cycle * 100
            paused = mgr.execute_schedule(key, rpc_caller=degraded_caller, now=t)
            self.assertEqual(paused["outcome"], "standby_degraded")
            self.assertEqual(paused["circuitBreakerTrips"], 0)
            resumed = mgr.probe_and_resume_standby(key, probe_fn=lambda k: True)
            self.assertEqual(resumed["outcome"], "resumed")
        state = mgr.get_state(key)
        self.assertEqual(state["state"], ps.STATE_ACTIVE)
        self.assertEqual(state["circuitBreakerTrips"], 0)
        self.assertEqual(state["consecutiveErrors"], 0)
        self.assertEqual(state["runsTotal"], 3)

    def test_degraded_reason_is_sanitized(self) -> None:
        mgr = self._paused_manager()
        key = "plugin:local.demo:bridge-heartbeat"
        nasty = "crash\x00 at C:\\Users\\someone\\secret\\path " + ("x" * 500)
        result = mgr.execute_schedule(
            key, rpc_caller=_ok_caller(result={"status": "standby_degraded", "reason": nasty}),
            now=1000.0,
        )
        self.assertNotIn("\x00", result["reason"])
        self.assertNotIn("C:\\Users", result["reason"])
        self.assertLessEqual(len(result["reason"]), ps._MAX_REASON_LEN)
        self.assertLessEqual(len(mgr.get_state(key)["lastReason"]), ps._MAX_REASON_LEN)


# ---------------------------------------------------------------------------
# 4. Circuit breaker isolation
# ---------------------------------------------------------------------------


class TestCircuitBreaker(unittest.TestCase):
    def _two_plugin_manager(self, **kwargs) -> "ps.PluginScheduleManager":
        return ps.PluginScheduleManager(discovery=[
            _record(plugin_id="local.broken", sid="watch-a"),
            _record(plugin_id="local.healthy", sid="watch-b"),
        ], **kwargs)

    def test_hard_errors_trip_breaker_isolated_from_siblings(self) -> None:
        mgr = self._two_plugin_manager(max_consecutive_errors=3)
        key_a = "plugin:local.broken:watch-a"
        key_b = "plugin:local.healthy:watch-b"
        boom = _raising_caller(RuntimeError("worker exploded"))

        first = mgr.execute_schedule(key_a, rpc_caller=boom, now=1000.0)
        self.assertEqual(first["outcome"], "error")
        self.assertFalse(first["ok"])
        self.assertEqual(first["consecutiveErrors"], 1)
        self.assertEqual(first["circuitBreakerTrips"], 0)

        mgr.execute_schedule(key_a, rpc_caller=boom, now=2000.0)
        third = mgr.execute_schedule(key_a, rpc_caller=boom, now=3000.0)
        self.assertEqual(third["outcome"], "error_circuit_breaker_tripped")
        self.assertFalse(third["ok"])
        self.assertEqual(third["circuitBreakerTrips"], 1)
        self.assertEqual(third["state"], ps.STATE_DISABLED)
        self.assertIn("circuit breaker tripped after 3 consecutive errors", third["error"])

        # Open breaker: further runs are refused without touching the RPC.
        open_result = mgr.execute_schedule(key_a, rpc_caller=boom, now=4000.0)
        self.assertEqual(open_result["outcome"], "circuit_breaker_open")
        self.assertFalse(open_result["ok"])
        self.assertEqual(open_result["circuitBreakerTrips"], 1)

        # The sibling schedule is completely unaffected.
        for i, t in enumerate((1000.0, 2000.0, 3000.0)):
            sibling = mgr.execute_schedule(key_b, rpc_caller=_ok_caller(), now=t)
            self.assertEqual(sibling["outcome"], "ok")
        state_b = mgr.get_state(key_b)
        self.assertEqual(state_b["state"], ps.STATE_ACTIVE)
        self.assertEqual(state_b["runsTotal"], 3)
        self.assertEqual(state_b["consecutiveErrors"], 0)
        self.assertEqual(state_b["circuitBreakerTrips"], 0)

        # Re-arming clears the breaker; trips remain as history.
        rearm = mgr.set_enabled(key_a, True)
        self.assertEqual(rearm["outcome"], "enabled")
        self.assertEqual(rearm["state"], ps.STATE_ACTIVE)
        state_a = mgr.get_state(key_a)
        self.assertEqual(state_a["circuitBreakerTrips"], 1)
        self.assertEqual(state_a["consecutiveErrors"], 0)
        one_more = mgr.execute_schedule(key_a, rpc_caller=boom, now=5000.0)
        self.assertEqual(one_more["outcome"], "error")  # counter restarted, no trip yet

    def test_success_resets_consecutive_errors(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[_record(sid="flaky")], max_consecutive_errors=3)
        key = "plugin:local.demo:flaky"
        boom = _raising_caller(ValueError("bad frame"))
        self.assertEqual(mgr.execute_schedule(key, rpc_caller=boom, now=1.0)["outcome"], "error")
        self.assertEqual(mgr.execute_schedule(key, rpc_caller=boom, now=2.0)["outcome"], "error")
        good = mgr.execute_schedule(key, rpc_caller=_ok_caller(), now=3.0)
        self.assertEqual(good["outcome"], "ok")
        self.assertEqual(good["consecutiveErrors"], 0)
        after = mgr.execute_schedule(key, rpc_caller=boom, now=4.0)
        self.assertEqual(after["outcome"], "error")
        self.assertEqual(after["consecutiveErrors"], 1)
        self.assertEqual(mgr.get_state(key)["circuitBreakerTrips"], 0)

    def test_degraded_never_counts_toward_breaker(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[_record(sid="moody")], max_consecutive_errors=2)
        key = "plugin:local.demo:moody"
        degraded = _ok_caller(result={"status": "standby_degraded", "reason": "offline"})
        boom = _raising_caller(RuntimeError("hard down"))
        # Two hard errors would normally trip a max=2 breaker; interleaving a
        # degraded cycle must reset the consecutive-error counter instead.
        self.assertEqual(mgr.execute_schedule(key, rpc_caller=boom, now=1.0)["outcome"], "error")
        deg = mgr.execute_schedule(key, rpc_caller=degraded, now=2.0)
        self.assertEqual(deg["outcome"], "standby_degraded")
        self.assertEqual(deg["consecutiveErrors"], 0)
        mgr.probe_and_resume_standby(key, probe_fn=lambda k: True)
        again = mgr.execute_schedule(key, rpc_caller=boom, now=3.0)
        self.assertEqual(again["outcome"], "error")
        self.assertEqual(again["consecutiveErrors"], 1)
        self.assertEqual(mgr.get_state(key)["circuitBreakerTrips"], 0)

    def test_execute_never_raises_for_any_caller_failure(self) -> None:
        def io_caller(pid: str, method: str, payload: dict):
            raise InterruptedError("io")

        mgr = ps.PluginScheduleManager(discovery=[_record(sid="hostile")])
        key = "plugin:local.demo:hostile"
        nasty_callers = [
            _raising_caller(ZeroDivisionError("div")),
            _raising_caller(KeyError("missing")),
            io_caller,
        ]
        for caller in nasty_callers:
            result = mgr.execute_schedule(key, rpc_caller=caller, now=1.0)
            self.assertFalse(result["ok"])
            self.assertEqual(result["outcome"], "error")


# ---------------------------------------------------------------------------
# 5. sync_with_scheduler
# ---------------------------------------------------------------------------


class TestSyncWithScheduler(unittest.TestCase):
    def _manager(self) -> "ps.PluginScheduleManager":
        return ps.PluginScheduleManager(discovery=[
            _record(plugin_id="local.a", sid="alpha-probe"),
            _record(plugin_id="local.b", sid="beta-probe"),
        ])

    def test_sync_adds_then_is_idempotent(self) -> None:
        mgr = self._manager()
        sched = _FakeScheduler(initial_ids=["builtin-janitor", "sched-abc123"])
        first = mgr.sync_with_scheduler(sched)
        self.assertTrue(first["ok"])
        self.assertTrue(first["applied"])
        self.assertEqual(first["added"], ["plugin:local.a:alpha-probe", "plugin:local.b:beta-probe"])
        self.assertEqual(first["updated"], [])
        self.assertEqual(first["removed"], [])
        self.assertIn("plugin:local.a:alpha-probe", sched.items)
        stored = sched.items["plugin:local.a:alpha-probe"]
        self.assertEqual(stored["id"], "plugin:local.a:alpha-probe")
        self.assertEqual(stored["key"], "plugin:local.a:alpha-probe")
        self.assertEqual(stored["cron"], "*/15 * * * *")
        # Foreign ids are never touched.
        self.assertIn("builtin-janitor", sched.items)
        self.assertIn("sched-abc123", sched.items)
        self.assertNotIn(("remove", "builtin-janitor"), sched.calls)

        second = mgr.sync_with_scheduler(sched)
        self.assertEqual(second["added"], [])
        self.assertEqual(second["updated"], [])
        self.assertEqual(second["removed"], [])
        self.assertTrue(second["applied"])

    def test_sync_detects_updates_and_removals(self) -> None:
        mgr = self._manager()
        sched = _FakeScheduler(initial_ids=["builtin-janitor"])
        mgr.sync_with_scheduler(sched)
        # Redefine: alpha's cron changes, beta disappears, gamma appears.
        mgr.load([
            _record(plugin_id="local.a", sid="alpha-probe", cron="0 * * * *"),
            _record(plugin_id="local.c", sid="gamma-probe"),
        ])
        diff = mgr.sync_with_scheduler(sched)
        self.assertEqual(diff["added"], ["plugin:local.c:gamma-probe"])
        self.assertEqual(diff["updated"], ["plugin:local.a:alpha-probe"])
        self.assertEqual(diff["removed"], ["plugin:local.b:beta-probe"])
        self.assertEqual(sched.items["plugin:local.a:alpha-probe"]["cron"], "0 * * * *")
        self.assertNotIn("plugin:local.b:beta-probe", sched.items)
        self.assertIn("builtin-janitor", sched.items)  # foreign id survives

    def test_sync_register_remove_protocol(self) -> None:
        mgr = self._manager()
        sched = _RegisterRemoveScheduler()
        diff = mgr.sync_with_scheduler(sched)
        self.assertTrue(diff["applied"])
        self.assertEqual(len(diff["added"]), 2)
        self.assertEqual(sorted(sched.items), ["plugin:local.a:alpha-probe", "plugin:local.b:beta-probe"])
        self.assertEqual([c[0] for c in sched.calls], ["register", "register"])
        # Removing one definition removes exactly its registration.
        mgr.load([_record(plugin_id="local.a", sid="alpha-probe")])
        diff2 = mgr.sync_with_scheduler(sched)
        self.assertEqual(diff2["removed"], ["plugin:local.b:beta-probe"])
        self.assertNotIn("plugin:local.b:beta-probe", sched.items)

    def test_sync_without_mutators_is_advisory(self) -> None:
        mgr = self._manager()
        sched = _ReadOnlyScheduler(ids=["builtin-janitor"])
        diff = mgr.sync_with_scheduler(sched)
        self.assertFalse(diff["applied"])
        self.assertEqual(diff["added"], ["plugin:local.a:alpha-probe", "plugin:local.b:beta-probe"])
        # Advisory mode changes nothing: the same diff repeats (fingerprints untouched).
        diff2 = mgr.sync_with_scheduler(sched)
        self.assertEqual(diff2["added"], diff["added"])
        self.assertFalse(diff2["applied"])

    def test_sync_without_listing_treats_all_as_added(self) -> None:
        mgr = self._manager()

        class _MutatorOnly:
            def __init__(self):
                self.payloads = []
            def upsert(self, payload):
                self.payloads.append(payload)

        sched = _MutatorOnly()
        diff = mgr.sync_with_scheduler(sched)
        self.assertTrue(diff["applied"])
        self.assertEqual(len(diff["added"]), 2)
        self.assertEqual(diff["removed"], [])  # unknown listing -> nothing removed
        self.assertEqual(len(sched.payloads), 2)


# ---------------------------------------------------------------------------
# 6. HTTP endpoint contract
# ---------------------------------------------------------------------------


class TestHttpEndpoint(unittest.TestCase):
    def test_endpoint_serves_snapshot_with_no_store(self) -> None:
        mgr = ps.PluginScheduleManager(discovery=[_record(sid="bridge-heartbeat")])
        handler = _FakeHandler()
        handled = ps.handle_get_plugin_schedules(handler, ps.SCHEDULES_ROUTE_PATH, manager=mgr)
        self.assertTrue(handled)
        self.assertEqual(len(handler.calls), 1)
        status, payload, headers = handler.calls[0]
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], ps.SCHEDULES_SCHEMA)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["schedules"][0]["key"], "plugin:local.demo:bridge-heartbeat")
        self.assertEqual(payload["schedules"][0]["state"], ps.STATE_ACTIVE)

    def test_endpoint_ignores_other_paths(self) -> None:
        handler = _FakeHandler()
        for path in ("/api/plugins/themes", "/api/plugins/schedules/", "/api/schedules",
                     "/api/plugins/schedules/extra", "/"):
            self.assertFalse(ps.handle_get_plugin_schedules(handler, path))
        self.assertEqual(handler.calls, [])

    def test_default_manager_endpoint_refreshes_and_preserves_runtime(self) -> None:
        payload = {
            "ok": True,
            "schema": ps.SCHEDULES_SCHEMA,
            "schedules": [_record(sid="bridge-heartbeat")],
            "errors": [],
        }
        saved = ps._default_manager
        try:
            ps._default_manager = None
            with mock.patch.object(ps, "discover_plugin_schedules", return_value=payload):
                handler = _FakeHandler()
                self.assertTrue(ps.handle_get_plugin_schedules(handler, ps.SCHEDULES_ROUTE_PATH))
                status, body, headers = handler.calls[0]
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("Cache-Control"), "no-store")
                self.assertEqual(body["count"], 1)
                # Run it once, then hit the endpoint again: the refresh keeps
                # the runtime state (fresh disk scan, preserved counters).
                mgr = ps.default_manager()
                mgr.execute_schedule("plugin:local.demo:bridge-heartbeat",
                                     rpc_caller=_ok_caller(), now=1000.0)
                handler2 = _FakeHandler()
                self.assertTrue(ps.handle_get_plugin_schedules(handler2, ps.SCHEDULES_ROUTE_PATH))
                body2 = handler2.calls[0][1]
                self.assertEqual(body2["count"], 1)
                self.assertEqual(body2["schedules"][0]["runsTotal"], 1)
                self.assertEqual(body2["schedules"][0]["lastStatus"], "ok")
        finally:
            ps._default_manager = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)