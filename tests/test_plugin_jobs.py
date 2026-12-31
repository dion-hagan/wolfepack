"""Hermetic tests for the ``jobs.async@1.0.0`` plugin surface (Bead wp-3qi.18).

Covers:

1. ``TestContractValidation`` -- ``contributes.jobs`` manifest validation:
   valid block, missing ``jobs.async`` contract, declarative-runtime refusal,
   ``bool``-for-``int`` rejection, unhashable enum values, invalid actions and
   job ids, duplicate ids, the list cap, and a READY preflight.
2. ``TestDiscovery`` -- ``discover_plugin_jobs``: bundled + user roots,
   user-overrides-bundled, env override, symlink escape, ``MANIFEST_TOO_LARGE``,
   BOM/malformed/deep-nesting crash isolation, path redaction,
   ``PLUGIN_ID_DUPLICATE``, ``PREFLIGHT_NOT_READY`` and the 100-error cap.
3. ``TestBridgeCatalog`` -- ``PluginJobBridge`` unit behaviour without a
   runner: catalog loading, health overrides, enqueue refusals, the
   concurrency cap and ``_handle_job`` isolation paths.
4. ``TestBridgeDispatch`` -- end-to-end against a real ``JobRunner`` on a
   throwaway SQLite db: enqueue with the declared lane/retries/timeout,
   scoped ``rpc:`` execution, transient-failure retry to ``succeeded``,
   dead-letter, cancellation (queued + running), idempotency, and
   ``standby_degraded`` / ``quarantined`` fail-fast isolation that never
   invokes the RPC (no subprocess spawn, no circuit-breaker trip).
5. ``TestDefaultRpcInvoker`` -- cancel pre-check and injectable host dispatch.
6. ``TestHttpEndpoint`` -- ``handle_get_plugin_jobs`` exact path, ``200`` +
   ``Cache-Control: no-store``, frozen schema, and passthrough ``False``.

100% hermetic: temp dirs, throwaway job databases, injected RPC invokers and
health probes. No live WolfeDen state is touched.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import job_runner  # noqa: E402
import plugin_contracts as pc  # noqa: E402
import plugin_jobs as pj  # noqa: E402

_POLL_S = 0.02
_WAIT_TIMEOUT_S = 8.0

_PID = "local.jobs-demo"
_JID = "nightly-digest"
_KEY = pj.make_job_key(_PID, _JID)


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def _base_manifest(*, pid: str = _PID, name: str = "Jobs Demo", version: str = "1.0.0",
                   contributes: dict | None = None, contracts: dict | None = None,
                   runtime: dict | None = None) -> dict:
    return {
        "schema": pc.MANIFEST_SCHEMA,
        "id": pid,
        "name": name,
        "version": version,
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": contracts if contracts is not None else {"jobs.async": "^1.0.0"},
        "runtime": runtime if runtime is not None else {"kind": "subprocess_rpc", "entry": "worker.py"},
        "contributes": contributes if contributes is not None else {"jobs": [_job()]},
    }


def _job(**overrides) -> dict:
    job = {
        "id": _JID,
        "action": "rpc:build_digest",
        "lane": "io",
        "timeoutSec": 300,
        "maxRetries": 3,
        "concurrency": 1,
        "description": "Build the nightly digest.",
    }
    job.update(overrides)
    return job


def _record(plugin_id: str = _PID, jid: str = _JID, **overrides) -> dict:
    """A discovered-record stand-in matching the frozen payload shape."""
    rec = {
        "id": jid,
        "key": pj.make_job_key(plugin_id, jid),
        "pluginId": plugin_id,
        "pluginName": "Jobs Demo",
        "pluginVersion": "1.0.0",
        "source": "bundled",
        "action": "rpc:build_digest",
        "rpcMethod": "build_digest",
        "lane": "io",
        "timeoutSec": 300,
        "maxRetries": 3,
        "concurrency": 1,
        "description": "Build the nightly digest.",
    }
    rec.update(overrides)
    return rec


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


def _wait_until(predicate, *, timeout: float = _WAIT_TIMEOUT_S, message: str = "condition") -> None:
    """Poll ``predicate`` until true; fail with ``message`` if it never becomes true."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(_POLL_S)
    raise AssertionError("timed out waiting for %s" % message)


class _FakeCtx:
    """Minimal ``JobContext`` stand-in for direct ``_handle_job`` unit tests."""

    def __init__(self, *, kind: str, payload: dict | None = None, cancelled: bool = False):
        self.kind = kind
        self.payload = payload if payload is not None else {}
        self._cancelled = cancelled

    def is_cancelled(self) -> bool:
        return self._cancelled

    def check_cancelled(self) -> None:
        if self._cancelled:
            raise job_runner.JobCancelledError("job was cancelled")


class _StubRunner:
    """Records ``enqueue`` calls; used where a real runner is not needed."""

    def __init__(self):
        self.enqueued: list[dict] = []

    def enqueue(self, kind, payload=None, **kwargs):
        rec = {"id": "job_stub00000001", "kind": kind, "payload": payload or {}, "status": "queued"}
        rec.update(kwargs)
        self.enqueued.append(rec)
        return rec


class _FakeHandler:
    """Captures ``handler._json(...)`` calls like the schedules tests do."""

    def __init__(self):
        self.calls: list[tuple[int, dict, dict | None]] = []

    def _json(self, status, payload, *, extra_headers=None):
        self.calls.append((status, payload, extra_headers))


# ---------------------------------------------------------------------------
# 1. Contract validation
# ---------------------------------------------------------------------------


class TestContractValidation(unittest.TestCase):
    def test_valid_jobs_block_passes(self) -> None:
        res = pc.validate_manifest(_base_manifest())
        self.assertTrue(res["ok"], res["errors"])

    def test_minimal_job_entry_passes(self) -> None:
        manifest = _base_manifest(contributes={"jobs": [{"id": "minimal", "action": "rpc:run"}]})
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])

    def test_missing_jobs_async_contract_rejected(self) -> None:
        manifest = _base_manifest(contracts={"ui.slots": "^1.0.0"})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("MISSING_REQUIRED_CONTRACT", codes)

    def test_declarative_runtime_refused(self) -> None:
        manifest = _base_manifest(runtime={"kind": "declarative"})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("DECLARATIVE_CONTRIBUTION_NOT_ALLOWED", codes)

    def test_bool_rejected_where_int_required(self) -> None:
        for field, code in (
            ("timeoutSec", "INVALID_JOB_TIMEOUT"),
            ("maxRetries", "INVALID_JOB_MAX_RETRIES"),
            ("concurrency", "INVALID_JOB_CONCURRENCY"),
        ):
            manifest = _base_manifest(contributes={"jobs": [_job(**{field: True})]})
            codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
            self.assertIn(code, codes, field)

    def test_int_bounds_enforced(self) -> None:
        cases = (
            ("timeoutSec", 0, "INVALID_JOB_TIMEOUT"),
            ("timeoutSec", 3601, "INVALID_JOB_TIMEOUT"),
            ("maxRetries", -1, "INVALID_JOB_MAX_RETRIES"),
            ("maxRetries", 11, "INVALID_JOB_MAX_RETRIES"),
            ("concurrency", 0, "INVALID_JOB_CONCURRENCY"),
            ("concurrency", 5, "INVALID_JOB_CONCURRENCY"),
        )
        for field, value, code in cases:
            manifest = _base_manifest(contributes={"jobs": [_job(**{field: value})]})
            codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
            self.assertIn(code, codes, "%s=%r" % (field, value))

    def test_unhashable_enum_values_fail_cleanly(self) -> None:
        # An unhashable lane must fail the check, never raise TypeError.
        manifest = _base_manifest(contributes={"jobs": [_job(lane=["io"])]})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("INVALID_JOB_LANE", codes)
        manifest = _base_manifest(contributes={"jobs": [_job(lane={"x": 1})]})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("INVALID_JOB_LANE", codes)
        # Unhashable numerics must not raise either.
        manifest = _base_manifest(contributes={"jobs": [_job(timeoutSec=[300])]})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("INVALID_JOB_TIMEOUT", codes)

    def test_invalid_lane_value_rejected(self) -> None:
        manifest = _base_manifest(contributes={"jobs": [_job(lane="crypto")]})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("INVALID_JOB_LANE", codes)

    def test_action_must_be_scoped_rpc(self) -> None:
        for bad in ("run_digest", "rpc:", "RPC:run", 42, None, "rpc:" + "x" * 77):
            manifest = _base_manifest(contributes={"jobs": [_job(action=bad)]})
            codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
            self.assertIn("INVALID_JOB_ACTION", codes, repr(bad))

    def test_action_length_bounds(self) -> None:
        ok = _base_manifest(contributes={"jobs": [{"id": "ok", "action": "rpc:" + "y" * 76}]})
        self.assertTrue(pc.validate_manifest(ok)["ok"])
        bad = _base_manifest(contributes={"jobs": [{"id": "ok", "action": "rpc:" + "x" * 77}]})
        codes = {e["code"] for e in pc.validate_manifest(bad)["errors"]}
        self.assertIn("INVALID_JOB_ACTION", codes)

    def test_invalid_job_ids_rejected(self) -> None:
        for bad in ("Bad_Id", "-lead", "x" * 49, "", "colon:id", 7):
            manifest = _base_manifest(contributes={"jobs": [_job(id=bad)]})
            codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
            self.assertIn("INVALID_JOB_ID", codes, repr(bad))

    def test_duplicate_job_ids_rejected(self) -> None:
        manifest = _base_manifest(contributes={"jobs": [_job(), _job()]})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("DUPLICATE_JOB_ID", codes)

    def test_jobs_must_be_a_list(self) -> None:
        codes = {e["code"] for e in pc.validate_manifest(_base_manifest(contributes={"jobs": {}}))["errors"]}
        self.assertIn("INVALID_JOBS", codes)

    def test_too_many_jobs_rejected(self) -> None:
        jobs = [_job(id="job-%02d" % i) for i in range(pc.MAX_JOBS_PER_PLUGIN + 1)]
        codes = {e["code"] for e in pc.validate_manifest(_base_manifest(contributes={"jobs": jobs}))["errors"]}
        self.assertIn("TOO_MANY_JOBS", codes)

    def test_invalid_description_rejected(self) -> None:
        manifest = _base_manifest(contributes={"jobs": [_job(description="   ")]})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("INVALID_JOB_DESCRIPTION", codes)
        manifest = _base_manifest(contributes={"jobs": [_job(description="x" * 201)]})
        codes = {e["code"] for e in pc.validate_manifest(manifest)["errors"]}
        self.assertIn("INVALID_JOB_DESCRIPTION", codes)

    def test_valid_manifest_preflights_ready(self) -> None:
        pf = pc.preflight_plugin(_base_manifest())
        self.assertEqual(pf["verdict"], "READY", pf["reasons"])
        self.assertFalse(pf["blocksUpdate"], pf["reasons"])


# ---------------------------------------------------------------------------
# 2. Discovery
# ---------------------------------------------------------------------------


class TestDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-3qi-18-jobs-disc-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.bundled = self.root / "plugins"
        self.user = self.root / "user-plugins"
        self.bundled.mkdir()
        self.user.mkdir()

    def _discover(self):
        return pj.discover_plugin_jobs(bundled_dir=self.bundled, user_dir=self.user)

    def test_bundled_and_user_discovered(self) -> None:
        _write_plugin(self.bundled, "local.bundled-jobs", _base_manifest(pid="local.bundled-jobs"))
        _write_plugin(self.user, "local.user-jobs", _base_manifest(pid="local.user-jobs", name="User Jobs"))
        payload = self._discover()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], pj.JOBS_SCHEMA)
        self.assertEqual(payload["errors"], [])
        by_pid = {r["pluginId"]: r for r in payload["jobs"]}
        self.assertEqual(set(by_pid), {"local.bundled-jobs", "local.user-jobs"})
        for rec in by_pid.values():
            self.assertEqual(rec["key"], pj.make_job_key(rec["pluginId"], rec["id"]))
            self.assertEqual(rec["action"], "rpc:build_digest")
            self.assertEqual(rec["rpcMethod"], "build_digest")
            self.assertEqual(rec["lane"], "io")
            self.assertEqual(rec["timeoutSec"], 300)
            self.assertEqual(rec["maxRetries"], 3)
            self.assertEqual(rec["concurrency"], 1)
            self.assertIn(rec["source"], ("bundled", "user"))
            self.assertEqual(rec["pluginVersion"], "1.0.0")

    def test_user_overrides_bundled_same_id(self) -> None:
        _write_plugin(self.bundled, "local.same", _base_manifest(pid="local.same", name="Bundled"))
        _write_plugin(self.user, "local.same", _base_manifest(pid="local.same", name="User"))
        payload = self._discover()
        recs = [r for r in payload["jobs"] if r["pluginId"] == "local.same"]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["source"], "user")
        self.assertEqual(recs[0]["pluginName"], "User")

    def test_manifest_defaults_applied_for_missing_fields(self) -> None:
        manifest = _base_manifest(contributes={"jobs": [{"id": "minimal", "action": "rpc:run_minimal"}]})
        _write_plugin(self.bundled, "local.minimal", manifest)
        payload = self._discover()
        rec = payload["jobs"][0]
        self.assertEqual(rec["lane"], pj.DEFAULT_LANE)
        self.assertEqual(rec["timeoutSec"], pj.DEFAULT_TIMEOUT_SEC)
        self.assertEqual(rec["maxRetries"], pj.DEFAULT_MAX_RETRIES)
        self.assertEqual(rec["concurrency"], pj.DEFAULT_CONCURRENCY)
        self.assertNotIn("description", rec)

    def test_plugins_without_jobs_skipped_silently(self) -> None:
        _write_plugin(self.bundled, "local.plain", _base_manifest(pid="local.plain", contributes={}))
        payload = self._discover()
        self.assertEqual(payload["jobs"], [])
        self.assertEqual(payload["errors"], [])

    def test_duplicate_plugin_id_same_root_reported(self) -> None:
        _write_plugin(self.bundled, "local.dup-a", _base_manifest(pid="local.dup"))
        _write_plugin(self.bundled, "local.dup-b", _base_manifest(pid="local.dup"))
        payload = self._discover()
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("PLUGIN_ID_DUPLICATE", codes)
        recs = [r for r in payload["jobs"] if r["pluginId"] == "local.dup"]
        self.assertEqual(len(recs), 1)

    def test_invalid_manifest_recorded_not_raised(self) -> None:
        manifest = _base_manifest(pid="local.bad", contributes={"jobs": [_job(action="not-rpc")]})
        _write_plugin(self.bundled, "local.bad", manifest)
        payload = self._discover()
        self.assertEqual(payload["jobs"], [])
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("INVALID_JOB_ACTION", codes)

    def test_preflight_not_ready_recorded(self) -> None:
        contracts = {"jobs.async": "^1.0.0", "ui.saved_views": "^99.0.0"}
        _write_plugin(self.bundled, "local.stale", _base_manifest(pid="local.stale", contracts=contracts))
        payload = self._discover()
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("PREFLIGHT_NOT_READY", codes)
        self.assertEqual(payload["jobs"], [])

    def test_directory_symlink_skipped(self) -> None:
        target = self.root / "outside-plugin"
        target.mkdir()
        (target / "plugin.json").write_text(
            json.dumps(_base_manifest(pid="local.outside")), encoding="utf-8"
        )
        link = self.bundled / "local.outside"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation not permitted in this environment")
        payload = self._discover()
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("PLUGIN_SYMLINK_SKIPPED", codes)
        self.assertEqual(payload["jobs"], [])

    def test_directory_symlink_checked_before_is_dir(self) -> None:
        calls: list[str] = []

        class _FakeSymlinkEntry:
            name = "local.broken-link"

            def is_symlink(self) -> bool:
                calls.append("is_symlink")
                return True

            def is_dir(self) -> bool:
                calls.append("is_dir")
                raise AssertionError("is_dir must not be called on a symlink entry")

        with mock.patch.object(pathlib.Path, "iterdir", side_effect=[[_FakeSymlinkEntry()], []]):
            payload = self._discover()
        self.assertEqual(calls, ["is_symlink"])
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("PLUGIN_SYMLINK_SKIPPED", codes)
        self.assertEqual(payload["jobs"], [])

    def test_manifest_symlink_escape_refused(self) -> None:
        plugin_dir = self.bundled / "local.linked"
        plugin_dir.mkdir()
        outside = self.root / "outside.json"
        outside.write_text(json.dumps(_base_manifest(pid="local.linked")), encoding="utf-8")
        try:
            (plugin_dir / "plugin.json").symlink_to(outside)
        except OSError:
            self.skipTest("symlink creation not permitted in this environment")
        payload = self._discover()
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("PLUGIN_SYMLINK_SKIPPED", codes)
        self.assertEqual(payload["jobs"], [])

    def test_oversized_manifest_capped(self) -> None:
        raw = json.dumps(_base_manifest(pid="local.huge")).encode("utf-8")
        _write_raw(self.bundled, "local.huge", raw + b" " * (pj._MAX_MANIFEST_BYTES + 1))
        payload = self._discover()
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("MANIFEST_TOO_LARGE", codes)
        self.assertEqual(payload["jobs"], [])

    def test_bom_manifest_rejected(self) -> None:
        raw = b"\xef\xbb\xbf" + json.dumps(_base_manifest(pid="local.bom")).encode("utf-8")
        _write_raw(self.bundled, "local.bom", raw)
        payload = self._discover()
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("MANIFEST_PARSE_ERROR", codes)

    def test_deep_nesting_json_isolated(self) -> None:
        nested = ("[" * 1500) + ("]" * 1500)
        _write_raw(self.bundled, "local.deep", nested.encode("utf-8"))
        _write_plugin(self.bundled, "local.good", _base_manifest(pid="local.good"))
        payload = self._discover()
        self.assertEqual([r["pluginId"] for r in payload["jobs"]], ["local.good"])
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("MANIFEST_PARSE_ERROR", codes)

    def test_validation_recursion_error_isolated(self) -> None:
        _write_plugin(self.bundled, "local.good", _base_manifest(pid="local.good"))
        _write_plugin(self.bundled, "local.boom", _base_manifest(pid="local.boom"))
        real_validate = pc.validate_manifest

        def _boom_only(manifest: dict, *args, **kwargs) -> dict:
            if manifest.get("id") == "local.boom":
                raise RecursionError("too deep")
            return real_validate(manifest, *args, **kwargs)

        with mock.patch.object(pc, "validate_manifest", side_effect=_boom_only):
            payload = self._discover()
        self.assertEqual([r["pluginId"] for r in payload["jobs"]], ["local.good"])
        codes = {e["code"] for e in payload["errors"]}
        self.assertIn("PLUGIN_VALIDATION_ERROR", codes)
        self.assertTrue(
            any("nesting depth" in e["message"] for e in payload["errors"]),
            payload["errors"],
        )

    def test_error_messages_never_carry_host_paths(self) -> None:
        _write_raw(self.bundled, "local.broken", b"{oops not json")
        payload = self._discover()
        blob = json.dumps(payload["errors"])
        self.assertNotIn(str(self.root), blob)

    def test_error_cap_at_100(self) -> None:
        for i in range(120):
            _write_raw(self.bundled, "local.broken-%03d" % i, b"{not json")
        payload = self._discover()
        self.assertEqual(payload["jobs"], [])
        self.assertEqual(len(payload["errors"]), pj._MAX_ERRORS)

    def test_user_dir_env_override(self) -> None:
        _write_plugin(self.user, "local.env-jobs", _base_manifest(pid="local.env-jobs"))
        with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self.user)}):
            payload = pj.discover_plugin_jobs(bundled_dir=self.bundled, user_dir=None)
        pids = {r["pluginId"] for r in payload["jobs"]}
        self.assertIn("local.env-jobs", pids)

    def test_absent_roots_yield_empty_payload(self) -> None:
        payload = pj.discover_plugin_jobs(
            bundled_dir=self.root / "absent", user_dir=self.root / "also-absent"
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["jobs"], [])
        self.assertEqual(payload["errors"], [])


# ---------------------------------------------------------------------------
# 3. Bridge catalog & unit behaviour (no runner)
# ---------------------------------------------------------------------------


class TestBridgeCatalog(unittest.TestCase):
    def test_load_indexes_records_by_key(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record(), _record(jid="other-job")]})
        self.assertEqual(
            bridge.keys(),
            sorted([pj.make_job_key(_PID, _JID), pj.make_job_key(_PID, "other-job")]),
        )
        rec = bridge.get_record(_KEY)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["rpcMethod"], "build_digest")
        self.assertIsNone(bridge.get_record("plugin:nobody:anything"))

    def test_bad_records_skipped_on_load(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [{"nope": 1}, "string", _record()]})
        self.assertEqual(len(bridge.catalog()), 1)

    def test_snapshot_shape(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        snap = bridge.snapshot()
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["schema"], pj.JOBS_SCHEMA)
        self.assertEqual(len(snap["jobs"]), 1)
        self.assertEqual(snap["errors"], [])

    def test_refresh_reads_from_disk(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wp-3qi-18-jobs-ref-") as tmp:
            root = pathlib.Path(tmp)
            bundled = root / "plugins"
            bundled.mkdir()
            _write_plugin(bundled, "local.refreshed", _base_manifest(pid="local.refreshed"))
            bridge = pj.PluginJobBridge()
            out = bridge.refresh(bundled_dir=bundled, user_dir=root / "absent")
        self.assertEqual(out["count"], 1)
        self.assertEqual(bridge.keys(), [pj.make_job_key("local.refreshed", _JID)])

    def test_health_override_wins_and_empty_resets(self) -> None:
        bridge = pj.PluginJobBridge(
            discovery={"jobs": [_record()]}, health_fn=lambda pid: pj.HEALTH_OK
        )
        bridge.set_plugin_health(_PID, pj.HEALTH_STANDBY_DEGRADED)
        self.assertEqual(bridge.plugin_health(_PID), pj.HEALTH_STANDBY_DEGRADED)
        bridge.set_plugin_health(_PID, "")
        self.assertEqual(bridge.plugin_health(_PID), pj.HEALTH_OK)
        self.assertEqual(pj.PluginJobBridge().plugin_health("nobody"), pj.HEALTH_OK)

    def test_raising_health_fn_fails_open(self) -> None:
        def boom(pid):
            raise RuntimeError("probe down")

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, health_fn=boom)
        self.assertEqual(bridge.plugin_health(_PID), pj.HEALTH_OK)

    def test_invoker_and_health_fn_must_be_callable(self) -> None:
        with self.assertRaises(ValueError):
            pj.PluginJobBridge(rpc_invoker="nope")
        with self.assertRaises(ValueError):
            pj.PluginJobBridge(health_fn=42)

    def test_make_job_key_guards(self) -> None:
        self.assertEqual(pj.make_job_key("local.demo", "run"), "plugin:local.demo:run")
        for bad_pid, bad_jid in (("bad:pid", "job"), ("local.demo", "bad:job"), ("", "job"), ("local.demo", "")):
            with self.assertRaises(ValueError):
                pj.make_job_key(bad_pid, bad_jid)

    def test_enqueue_not_found_paths(self) -> None:
        stub = _StubRunner()
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        with self.assertRaises(job_runner.JobNotFound) as ctx:
            bridge.enqueue_plugin_job(stub, "local.nosuch", _JID)
        self.assertEqual(ctx.exception.code, "plugin_not_found")
        with self.assertRaises(job_runner.JobNotFound) as ctx:
            bridge.enqueue_plugin_job(stub, _PID, "no-such-job")
        self.assertEqual(ctx.exception.code, "plugin_job_not_found")

    def test_enqueue_bad_ids_refused(self) -> None:
        stub = _StubRunner()
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        for bad_pid, bad_jid in (("bad:pid", "job"), ("", _JID), (_PID, ""), (_PID, "a:b")):
            with self.assertRaises(job_runner.JobBadRequest) as ctx:
                bridge.enqueue_plugin_job(stub, bad_pid, bad_jid)
            self.assertEqual(ctx.exception.code, "invalid_plugin_job_ids")

    def test_enqueue_kind_too_long_refused(self) -> None:
        long_pid = "p" * 64
        long_jid = "j" * 48
        stub = _StubRunner()
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record(plugin_id=long_pid, jid=long_jid)]})
        with self.assertRaises(job_runner.JobBadRequest) as ctx:
            bridge.enqueue_plugin_job(stub, long_pid, long_jid)
        self.assertEqual(ctx.exception.code, "job_kind_too_long")

    def test_enqueue_passes_declared_fields(self) -> None:
        stub = _StubRunner()
        bridge = pj.PluginJobBridge(
            discovery={"jobs": [_record(lane="gpu", maxRetries=5, timeoutSec=90)]}
        )
        out = bridge.enqueue_plugin_job(stub, _PID, _JID, {"a": 1}, idempotency_key="idem-1")
        self.assertEqual(out["kind"], _KEY)
        self.assertEqual(out["lane"], "gpu")
        self.assertEqual(out["max_retries"], 5)
        self.assertEqual(out["timeout_s"], 90.0)
        self.assertEqual(out["owner_kind"], "plugin")
        self.assertEqual(out["plugin_id"], _PID)
        self.assertEqual(out["idempotency_key"], "idem-1")
        self.assertEqual(len(stub.enqueued), 1)

    def test_enqueue_blocked_by_health(self) -> None:
        stub = _StubRunner()
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        for state in (pj.HEALTH_STANDBY_DEGRADED, pj.HEALTH_QUARANTINED):
            bridge.set_plugin_health(_PID, state)
            with self.assertRaises(job_runner.JobConflict) as ctx:
                bridge.enqueue_plugin_job(stub, _PID, _JID)
            self.assertEqual(ctx.exception.code, "plugin_" + state)
        self.assertEqual(stub.enqueued, [])

    def test_handle_job_malformed_kind_is_permanent(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        with self.assertRaises(job_runner.PermanentJobError) as ctx:
            bridge._handle_job(_FakeCtx(kind="plugin:no-second-colon"))
        self.assertEqual(ctx.exception.code, "plugin_job_malformed")

    def test_handle_job_unknown_job_is_permanent(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        with self.assertRaises(job_runner.PermanentJobError) as ctx:
            bridge._handle_job(_FakeCtx(kind=pj.make_job_key(_PID, "gone")))
        self.assertEqual(ctx.exception.code, "plugin_job_unknown")

    def test_handle_job_cancelled_context_skips_rpc(self) -> None:
        calls: list = []

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            calls.append(1)
            return {"ok": True}

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, rpc_invoker=invoker)
        with self.assertRaises(job_runner.JobCancelledError):
            bridge._handle_job(_FakeCtx(kind=_KEY, cancelled=True))
        self.assertEqual(calls, [])

    def test_concurrency_cap_blocks_second_in_flight_dispatch(self) -> None:
        started = threading.Event()
        gate = threading.Event()

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            started.set()
            gate.wait(5.0)
            return {"ok": True}

        bridge = pj.PluginJobBridge(
            discovery={"jobs": [_record(jid="capped", concurrency=1)]}, rpc_invoker=invoker
        )
        key = pj.make_job_key(_PID, "capped")
        results: list = []
        thread = threading.Thread(
            target=lambda: results.append(bridge._handle_job(_FakeCtx(kind=key)))
        )
        thread.start()
        self.assertTrue(started.wait(5.0), "first dispatch never reached the invoker")
        with self.assertRaises(pj.PluginJobBusyError):
            bridge._handle_job(_FakeCtx(kind=key))
        gate.set()
        thread.join(5.0)
        self.assertEqual(results, [{"ok": True}])
        # The slot was released: the next dispatch goes through.
        self.assertEqual(bridge._handle_job(_FakeCtx(kind=key)), {"ok": True})


# ---------------------------------------------------------------------------
# 4. End-to-end dispatch against a real JobRunner
# ---------------------------------------------------------------------------


class TestBridgeDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-3qi-18-jobs-run-")
        self.addCleanup(self._tmp.cleanup)
        self.db_path = pathlib.Path(self._tmp.name) / "jobs.db"
        self.runner = job_runner.JobRunner(self.db_path, poll_interval_s=_POLL_S)
        self.addCleanup(self.runner.stop, 3.0)

    def test_attach_registers_prefix_handler(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        bridge.attach(self.runner)
        self.assertTrue(self.runner.has_handler(_KEY))
        self.assertFalse(self.runner.has_handler("core.something"))

    def test_constructor_attaches_runner(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, runner=self.runner)
        self.assertTrue(bridge.keys())
        self.assertTrue(self.runner.has_handler(_KEY))

    def test_attach_requires_runner(self) -> None:
        bridge = pj.PluginJobBridge()
        with self.assertRaises(job_runner.JobBadRequest):
            bridge.attach(None)

    def test_enqueue_before_attach_refused(self) -> None:
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        with self.assertRaises(job_runner.JobBadRequest) as ctx:
            bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        self.assertEqual(ctx.exception.code, "unknown_job_kind")

    def test_enqueue_and_dispatch_succeeds_end_to_end(self) -> None:
        calls: list = []

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            calls.append((plugin_id, method, dict(payload), timeout_s))
            return {"ok": True, "method": method}

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, rpc_invoker=invoker)
        bridge.attach(self.runner)
        self.runner.start()
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID, {"n": 2})
        self.assertEqual(rec["kind"], _KEY)
        self.assertEqual(rec["lane"], "io")
        self.assertEqual(rec["max_retries"], 3)
        self.assertEqual(rec["timeout_s"], 300.0)
        self.assertEqual(rec["owner_kind"], "plugin")
        self.assertEqual(rec["plugin_id"], _PID)
        self.assertEqual(rec["payload"], {"n": 2})
        final = self.runner.wait_for_job(rec["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["result"], {"ok": True, "method": "build_digest"})
        self.assertEqual(calls, [(_PID, "build_digest", {"n": 2}, 300.0)])

    def test_enqueue_applies_manifest_defaults(self) -> None:
        timeouts: list = []

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            timeouts.append(timeout_s)
            return {"ok": True}

        bridge = pj.PluginJobBridge(
            discovery={"jobs": [_record(lane=None, timeoutSec=None, maxRetries=None)]},
            rpc_invoker=invoker,
        )
        bridge.attach(self.runner)
        self.runner.start()
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        self.assertEqual(rec["lane"], pj.DEFAULT_LANE)
        self.assertEqual(rec["max_retries"], pj.DEFAULT_MAX_RETRIES)
        self.assertEqual(rec["timeout_s"], float(pj.DEFAULT_TIMEOUT_SEC))
        final = self.runner.wait_for_job(rec["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(timeouts, [float(pj.DEFAULT_TIMEOUT_SEC)])

    def test_transient_failure_retries_to_succeeded(self) -> None:
        attempts: list = []

        def flaky(plugin_id, method, payload, *, timeout_s, cancel_check):
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError("transient worker hiccup")
            return {"done": True}

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record(maxRetries=3)]}, rpc_invoker=flaky)
        bridge.attach(self.runner)
        self.runner.start()
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        final = self.runner.wait_for_job(rec["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["result"], {"done": True})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(final["attempt"], 3)

    def test_exhausted_retries_dead_letter(self) -> None:
        attempts: list = []

        def always_fail(plugin_id, method, payload, *, timeout_s, cancel_check):
            attempts.append(1)
            raise RuntimeError("worker down")

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record(maxRetries=1)]}, rpc_invoker=always_fail)
        bridge.attach(self.runner)
        self.runner.start()
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        final = self.runner.wait_for_job(rec["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "dead_letter")
        self.assertEqual(len(attempts), 2)
        self.assertIn("worker down", final["error"])

    def test_cancel_queued_job_never_dispatches(self) -> None:
        calls: list = []

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            calls.append(1)
            return {"ok": True}

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, rpc_invoker=invoker)
        bridge.attach(self.runner)  # Runner deliberately NOT started: the job stays queued.
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        self.runner.cancel_job(rec["id"])
        final = self.runner.get_job(rec["id"])
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(calls, [])

    def test_cancel_running_job_observes_the_flag(self) -> None:
        gate = threading.Event()
        started = threading.Event()

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            started.set()
            gate.wait(5.0)
            if cancel_check():
                raise job_runner.JobCancelledError("cancelled mid-call")
            return {"ok": True}

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, rpc_invoker=invoker)
        bridge.attach(self.runner)
        self.runner.start()
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        self.assertTrue(started.wait(5.0), "dispatch never reached the invoker")
        self.runner.cancel_job(rec["id"])
        gate.set()
        final = self.runner.wait_for_job(rec["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "cancelled")

    def test_idempotency_key_returns_the_active_job(self) -> None:
        gate = threading.Event()
        calls: list = []

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            calls.append(1)
            gate.wait(5.0)
            return {"ok": True}

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, rpc_invoker=invoker)
        bridge.attach(self.runner)
        self.runner.start()
        first = bridge.enqueue_plugin_job(self.runner, _PID, _JID, idempotency_key="idem-1")
        second = bridge.enqueue_plugin_job(self.runner, _PID, _JID, idempotency_key="idem-1")
        self.assertEqual(first["id"], second["id"])
        gate.set()
        final = self.runner.wait_for_job(first["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(len(calls), 1)

    def test_dispatch_fails_fast_when_degraded(self) -> None:
        calls: list = []

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            calls.append(1)
            return {"ok": True}

        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]}, rpc_invoker=invoker)
        bridge.attach(self.runner)
        # Enqueue while healthy, with the runner not yet started.
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        bridge.set_plugin_health(_PID, pj.HEALTH_STANDBY_DEGRADED)
        self.runner.start()
        final = self.runner.wait_for_job(rec["id"], timeout=_WAIT_TIMEOUT_S)
        # Permanent: failed at once -- no retry, no dead-letter, no RPC spawn.
        self.assertEqual(final["status"], "failed")
        self.assertIn("standby_degraded", final["error"])
        self.assertEqual(calls, [])

    def test_dispatch_fails_fast_when_quarantined(self) -> None:
        calls: list = []

        def invoker(plugin_id, method, payload, *, timeout_s, cancel_check):
            calls.append(1)
            return {"ok": True}

        states = {_PID: pj.HEALTH_QUARANTINED}
        bridge = pj.PluginJobBridge(
            discovery={"jobs": [_record()]},
            rpc_invoker=invoker,
            health_fn=lambda pid: states.get(pid, pj.HEALTH_OK),
        )
        bridge.attach(self.runner)
        with self.assertRaises(job_runner.JobConflict) as ctx:
            bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        self.assertEqual(ctx.exception.code, "plugin_quarantined")
        # A job enqueued before the ban still fails fast at dispatch time.
        states[_PID] = pj.HEALTH_OK
        rec = bridge.enqueue_plugin_job(self.runner, _PID, _JID)
        states[_PID] = pj.HEALTH_QUARANTINED
        self.runner.start()
        final = self.runner.wait_for_job(rec["id"], timeout=_WAIT_TIMEOUT_S)
        self.assertEqual(final["status"], "failed")
        self.assertIn("quarantined", final["error"])
        self.assertEqual(calls, [])


# ---------------------------------------------------------------------------
# 5. Default RPC invoker
# ---------------------------------------------------------------------------


class TestDefaultRpcInvoker(unittest.TestCase):
    def test_cancel_check_short_circuits_before_dispatch(self) -> None:
        with self.assertRaises(job_runner.JobCancelledError):
            pj.default_rpc_invoker(_PID, "run", {}, timeout_s=1.0, cancel_check=lambda: True)

    def test_host_dispatch_forwards_scoped_call(self) -> None:
        saved = pj._default_host
        fake_calls: list = []

        class _FakeHost:
            def call(self, plugin_id, method, params, *, timeout_ms):
                fake_calls.append((plugin_id, method, params, timeout_ms))
                return {"ok": True}

        try:
            pj.set_default_plugin_host(_FakeHost())
            out = pj.default_rpc_invoker(_PID, "build_digest", {"a": 1}, timeout_s=2.5)
            tiny = pj.default_rpc_invoker(_PID, "build_digest", {}, timeout_s=0.0004)
        finally:
            pj.set_default_plugin_host(saved)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(tiny, {"ok": True})
        self.assertEqual(fake_calls, [(_PID, "build_digest", {"a": 1}, 2500), (_PID, "build_digest", {}, 1)])


# ---------------------------------------------------------------------------
# 6. HTTP endpoint
# ---------------------------------------------------------------------------


class TestHttpEndpoint(unittest.TestCase):
    def test_exact_path_served_with_no_store(self) -> None:
        handler = _FakeHandler()
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        handled = pj.handle_get_plugin_jobs(handler, pj.JOBS_ROUTE_PATH, bridge=bridge)
        self.assertTrue(handled)
        self.assertEqual(len(handler.calls), 1)
        status, payload, headers = handler.calls[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload["schema"], pj.JOBS_SCHEMA)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["jobs"]), 1)
        self.assertEqual(headers, {"Cache-Control": "no-store"})

    def test_unrelated_paths_pass_through(self) -> None:
        handler = _FakeHandler()
        bridge = pj.PluginJobBridge(discovery={"jobs": [_record()]})
        for path in ("/api/plugins/jobs/", "/api/plugins/jobs/extra", "/api/plugins/schedules", "/api/jobs", ""):
            self.assertFalse(pj.handle_get_plugin_jobs(handler, path, bridge=bridge), path)
        self.assertEqual(handler.calls, [])

    def test_default_bridge_serves_disk_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wp-3qi-18-jobs-http-") as tmp:
            root = pathlib.Path(tmp)
            bundled = root / "plugins"
            bundled.mkdir()
            _write_plugin(bundled, "local.live", _base_manifest(pid="local.live"))
            payload = pj.discover_plugin_jobs(bundled_dir=bundled, user_dir=root / "absent")
            handler = _FakeHandler()
            saved = pj._default_bridge
            pj._default_bridge = None
            try:
                with mock.patch.object(pj, "discover_plugin_jobs", return_value=payload):
                    handled = pj.handle_get_plugin_jobs(handler, pj.JOBS_ROUTE_PATH)
            finally:
                pj._default_bridge = saved
        self.assertTrue(handled)
        status, body, headers = handler.calls[0]
        self.assertEqual(status, 200)
        self.assertEqual({r["pluginId"] for r in body["jobs"]}, {"local.live"})
        self.assertEqual(headers, {"Cache-Control": "no-store"})


if __name__ == "__main__":
    unittest.main()