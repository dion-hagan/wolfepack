"""Hermetic unit & integration tests for packages/wolfeden/plugin_host.py (wp-3qi.3).

All tests run inside isolated temporary directories using tiny Python fake
worker scripts. Live ``~/.wolfepack/``, ``~/.claude/``, network endpoints, and
port ``:4100`` are never touched.
"""

from __future__ import annotations

import ctypes
import json
import os
import pathlib
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import plugin_host as ph  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_pid_alive(pid: int) -> bool:
    """Best-effort cross-platform PID liveness check for orphan assertions."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_uint32(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_dead(pid: int, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _is_pid_alive(pid)


_FAKE_WORKER_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    import pathlib
    import subprocess
    import sys
    import threading
    import time

    init_data = {}
    write_lock = threading.Lock()
    rev_id = 1000
    pending = {}
    probe_state = {"ok": True, "mode": "normal"}
    child_procs = []

    def send(obj):
        line = json.dumps(obj, separators=(",", ":")) + "\\n"
        with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def call_host(method, params):
        global rev_id
        rev_id += 1
        cid = rev_id
        ev = threading.Event()
        holder = {}
        pending[cid] = (ev, holder)
        send({"jsonrpc": "2.0", "id": cid, "method": method, "params": params})
        if not ev.wait(timeout=5.0):
            pending.pop(cid, None)
            raise RuntimeError("reverse RPC timeout")
        return holder["msg"]

    def handle_request(msg):
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "init":
            init_data.update(params)
            send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
            return

        if method == "echo":
            send({"jsonrpc": "2.0", "id": mid, "result": {"echo": params}})
            return

        if method == "spam_stderr":
            count = int(params.get("count", 5))
            size = int(params.get("size", 200))
            for i in range(count):
                sys.stderr.write(f"diag-{i}-" + ("x" * size) + "\\n")
            sys.stderr.flush()
            send({"jsonrpc": "2.0", "id": mid, "result": {"wrote": count}})
            return

        if method == "inspect_security":
            # Deliberately echo declared secrets to stderr to test host log redaction.
            for k, v in (init_data.get("secrets") or {}).items():
                sys.stderr.write(f"leaky_stderr {k}={v}\\n")
            sys.stderr.flush()
            send({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "env": dict(os.environ),
                    "argv": list(sys.argv),
                    "secrets": init_data.get("secrets") or {},
                    "config": init_data.get("config") or {},
                },
            })
            return

        if method == "set_probe":
            probe_state["ok"] = bool(params.get("ok", True))
            probe_state["mode"] = str(params.get("mode", "normal"))
            send({"jsonrpc": "2.0", "id": mid, "result": dict(probe_state)})
            return

        if method == "probe_bridge":
            if probe_state["mode"] == "error":
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32010, "message": "bridge offline"}})
                return
            if probe_state["mode"] == "hang":
                time.sleep(10.0)
                return
            send({"jsonrpc": "2.0", "id": mid, "result": {"ok": probe_state["ok"]}})
            return

        if method == "hang":
            time.sleep(float(params.get("seconds", 10.0)))
            send({"jsonrpc": "2.0", "id": mid, "result": {"done": True}})
            return

        if method == "crash":
            os._exit(int(params.get("code", 42)))

        if method == "malformed":
            with write_lock:
                sys.stdout.write("NOT-JSON-RPC-GARBAGE\\n")
                sys.stdout.flush()
            return

        if method == "spawn_child":
            pid_file = pathlib.Path(params["pidFile"])
            p = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            child_procs.append(p)
            pid_file.write_text(str(p.pid), encoding="utf-8")
            send({"jsonrpc": "2.0", "id": mid, "result": {"childPid": p.pid, "workerPid": os.getpid()}})
            return

        if method == "proxy_call":
            resp = call_host(params["method"], params.get("params") or {})
            send({"jsonrpc": "2.0", "id": mid, "result": resp})
            return

        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown: {method}"}})

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if "method" in msg:
            t = threading.Thread(target=handle_request, args=(msg,), daemon=True)
            t.start()
        elif "id" in msg:
            entry = pending.pop(msg["id"], None)
            if entry is not None:
                ev, holder = entry
                holder["msg"] = msg
                ev.set()
    """
)


def _write_fake_plugin(
    base: pathlib.Path,
    plugin_id: str = "local.test-worker",
    *,
    trust_tier: str = ph.TRUST_SANDBOXED_RPC,
    host_requirements: dict | None = None,
    permissions: dict | None = None,
    runtime: dict | None = None,
    config: dict | None = None,
    local_trusted_approved: bool = False,
    bundled: bool = False,
    max_log_bytes: int = 1_048_576,
    log_backup_count: int = 3,
) -> ph.PluginSpec:
    plugin_dir = base / "zone_b" / plugin_id
    zone_c_dir = base / "zone_c" / plugin_id
    backend_dir = plugin_dir / "backend"
    backend_dir.mkdir(parents=True, exist_ok=True)
    zone_c_dir.mkdir(parents=True, exist_ok=True)
    (backend_dir / "worker.py").write_text(_FAKE_WORKER_SCRIPT, encoding="utf-8")
    rt = {
        "kind": "subprocess_rpc",
        "entry": "backend/worker.py",
        "startupTimeoutMs": 5000,
        "timeoutMs": 3000,
        "maxInFlight": 8,
    }
    if runtime:
        rt.update(runtime)
    manifest = {
        "schema": ph.SCHEMA_VERSION,
        "id": plugin_id,
        "name": f"Test {plugin_id}",
        "version": "1.0.0",
        "origin": "bundled" if bundled else "local",
        "trustTier": trust_tier,
        "runtime": rt,
        "hostRequirements": host_requirements or {},
        "permissions": permissions or {"fsZoneC": ["config", "state"]},
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return ph.PluginSpec.from_manifest(
        manifest,
        plugin_dir=plugin_dir,
        zone_c_dir=zone_c_dir,
        config=config or {},
        local_trusted_approved=local_trusted_approved,
        bundled=bundled,
        max_log_bytes=max_log_bytes,
        log_backup_count=log_backup_count,
    )


# ---------------------------------------------------------------------------
# Test Suite
# ---------------------------------------------------------------------------


class TestPluginHostRPCAndLogs(unittest.TestCase):
    def test_normal_rpc_ok_health_and_stderr_log_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                max_log_bytes=512,
                log_backup_count=2,
            )
            with ph.PluginHost() as host:
                host.register(spec)
                health = host.start(spec.plugin_id)
                self.assertEqual(health.state, ph.HEALTH_OK)
                self.assertIsNotNone(health.pid)
                self.assertEqual(health.fault_count_window, 0)

                # stderr spam must never corrupt stdout JSON-RPC framing.
                res = host.call(spec.plugin_id, "spam_stderr", {"count": 12, "size": 240})
                self.assertEqual(res, {"wrote": 12})
                echo = host.call(spec.plugin_id, "echo", {"hello": "world"})
                self.assertEqual(echo, {"echo": {"hello": "world"}})

                # Give stderr reader a brief moment to flush rotated files.
                worker = host.get_worker(spec.plugin_id)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if worker.log_path.with_name("worker.log.1").exists():
                        break
                    time.sleep(0.05)

                self.assertTrue(worker.log_path.exists())
                self.assertTrue(worker.log_path.with_name("worker.log.1").exists())
                self.assertFalse(worker.log_path.with_name("worker.log.3").exists())


class TestThreeStateHealthAndStandby(unittest.TestCase):
    def test_missing_binary_enters_standby_zero_trips_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="local.hue-alerts",
                host_requirements={
                    "binaries": [
                        {
                            "name": "definitely-missing-hue-cli-xyz",
                            "minVersion": "0.4.0",
                            "installHint": "cargo install hue-cli",
                        }
                    ]
                },
            )
            with ph.PluginHost() as host:
                host.register(spec)
                with mock.patch("plugin_host.shutil.which", return_value=None):
                    h1 = host.start(spec.plugin_id)
                self.assertEqual(h1.state, ph.HEALTH_STANDBY_DEGRADED)
                self.assertEqual(h1.reason, "missing_binaries")
                self.assertEqual(h1.fault_count_window, 0)
                self.assertIn("definitely-missing-hue-cli-xyz", h1.missing_binaries)
                self.assertIn("cargo install hue-cli", h1.install_hint)

                # Calling probe() repeatedly while still missing never trips breaker.
                for _ in range(5):
                    with mock.patch("plugin_host.shutil.which", return_value=None):
                        hp = host.probe(spec.plugin_id)
                    self.assertEqual(hp.state, ph.HEALTH_STANDBY_DEGRADED)
                    self.assertEqual(hp.fault_count_window, 0)

                # Once the binary is present, probe() recovers to ok. Per the
                # wp-3qi.3 security fix, the sandboxed_rpc tier NEVER executes
                # a version probe: recovery is presence-only, and subprocess.run
                # is poisoned so any execution fails the test.
                def _no_version_probe(*args, **kwargs):
                    raise AssertionError(
                        "sandboxed_rpc must never execute a binary version probe"
                    )

                with mock.patch("plugin_host.shutil.which", return_value="/usr/bin/hue"), mock.patch(
                    "plugin_host.subprocess.run", side_effect=_no_version_probe
                ) as poisoned_run:
                    h_ok = host.probe(spec.plugin_id)
                poisoned_run.assert_not_called()
                self.assertEqual(h_ok.state, ph.HEALTH_OK)
                self.assertEqual(h_ok.missing_binaries, [])
                self.assertEqual(h_ok.fault_count_window, 0)

    def test_hardware_probe_failure_and_recovery_zero_breaker_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="local.hw-probe",
                host_requirements={
                    "hardwareProbes": [
                        {
                            "id": "hue-bridge",
                            "kind": "rpc",
                            "method": "probe_bridge",
                            "timeoutMs": 300,
                        }
                    ]
                },
            )
            with ph.PluginHost() as host:
                host.register(spec)
                self.assertEqual(host.start(spec.plugin_id).state, ph.HEALTH_OK)

                # False probe result -> standby_degraded (0 trips)
                host.call(spec.plugin_id, "set_probe", {"ok": False, "mode": "normal"})
                for _ in range(4):
                    h = host.probe(spec.plugin_id)
                    self.assertEqual(h.state, ph.HEALTH_STANDBY_DEGRADED)
                    self.assertEqual(h.failed_probes, ["hue-bridge"])
                    self.assertEqual(h.fault_count_window, 0)

                # RPC error on hardware probe -> standby_degraded (0 trips)
                host.call(spec.plugin_id, "set_probe", {"ok": False, "mode": "error"})
                h_err = host.probe(spec.plugin_id)
                self.assertEqual(h_err.state, ph.HEALTH_STANDBY_DEGRADED)
                self.assertEqual(h_err.fault_count_window, 0)

                # Timeout on hardware probe with live worker -> standby_degraded (0 trips)
                host.call(spec.plugin_id, "set_probe", {"ok": False, "mode": "hang"})
                h_to = host.probe(spec.plugin_id)
                self.assertEqual(h_to.state, ph.HEALTH_STANDBY_DEGRADED)
                self.assertEqual(h_to.fault_count_window, 0)

                # Recover back to ok!
                host.call(spec.plugin_id, "set_probe", {"ok": True, "mode": "normal"})
                h_rec = host.probe(spec.plugin_id)
                self.assertEqual(h_rec.state, ph.HEALTH_OK)
                self.assertEqual(h_rec.failed_probes, [])
                self.assertEqual(h_rec.fault_count_window, 0)

    def test_unsupported_os_enters_standby_degraded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                host_requirements={"os": ["plan9"]},
            )
            with ph.PluginHost() as host:
                host.register(spec)
                h = host.start(spec.plugin_id)
                self.assertEqual(h.state, ph.HEALTH_STANDBY_DEGRADED)
                self.assertTrue(h.reason.startswith("unsupported_os:"))
                self.assertEqual(h.fault_count_window, 0)


class TestContainmentAndCircuitBreaker(unittest.TestCase):
    def test_timeout_kills_worker_and_child_tree_within_2s(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="local.tree-kill",
                runtime={"timeoutMs": 300},
            )
            with ph.PluginHost() as host:
                host.register(spec)
                h = host.start(spec.plugin_id)
                self.assertEqual(h.state, ph.HEALTH_OK)
                worker_pid = h.pid
                assert worker_pid is not None

                pid_file = base / "child.pid"
                spawned = host.call(spec.plugin_id, "spawn_child", {"pidFile": str(pid_file)})
                child_pid = int(spawned["childPid"])
                self.assertTrue(_is_pid_alive(worker_pid))
                self.assertTrue(_is_pid_alive(child_pid))

                t0 = time.monotonic()
                with self.assertRaises(ph.PluginTimeoutError):
                    host.call(spec.plugin_id, "hang", {"seconds": 30}, timeout_ms=250)

                self.assertTrue(_wait_pid_dead(worker_pid, timeout_s=2.0), "worker still alive")
                self.assertTrue(_wait_pid_dead(child_pid, timeout_s=2.0), "child orphan still alive")
                self.assertLessEqual(time.monotonic() - t0, 2.5)

                h_after = host.health(spec.plugin_id)
                self.assertEqual(h_after.state, ph.HEALTH_FAULTED)
                self.assertEqual(h_after.fault_count_window, 1)

    def test_three_faults_in_60s_quarantines_and_preserves_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            now = [1000.0]
            spec = _write_fake_plugin(base, plugin_id="local.flaky")
            with ph.PluginHost(clock=lambda: now[0]) as host:
                host.register(spec)

                # Fault 1: crash
                host.start(spec.plugin_id)
                host.call(spec.plugin_id, "spam_stderr", {"count": 1, "size": 20})
                with self.assertRaises(ph.PluginProtocolError):
                    host.call(spec.plugin_id, "crash", {"code": 9})
                h1 = host.health(spec.plugin_id)
                self.assertEqual(h1.state, ph.HEALTH_FAULTED)
                self.assertEqual(h1.fault_count_window, 1)

                # Fault 2: malformed JSON-RPC (10s later)
                now[0] += 10.0
                host.start(spec.plugin_id)
                with self.assertRaises(ph.PluginProtocolError):
                    host.call(spec.plugin_id, "malformed")
                h2 = host.health(spec.plugin_id)
                self.assertEqual(h2.state, ph.HEALTH_FAULTED)
                self.assertEqual(h2.fault_count_window, 2)

                # Fault 3: timeout (20s later -> 3 faults inside 60s window)
                now[0] += 20.0
                host.start(spec.plugin_id)
                with self.assertRaises(ph.PluginTimeoutError):
                    host.call(spec.plugin_id, "hang", {"seconds": 10}, timeout_ms=200)
                h3 = host.health(spec.plugin_id)
                self.assertEqual(h3.state, ph.HEALTH_QUARANTINED)
                self.assertEqual(h3.fault_count_window, 3)

                # Quarantined blocks respawn and RPC calls.
                with self.assertRaises(ph.PluginQuarantinedError):
                    host.start(spec.plugin_id)
                with self.assertRaises(ph.PluginQuarantinedError):
                    host.call(spec.plugin_id, "echo", {})

                # Logs are preserved on quarantine.
                worker = host.get_worker(spec.plugin_id)
                self.assertTrue(worker.log_path.is_file())
                log_text = worker.log_path.read_text(encoding="utf-8")
                self.assertIn("state=quarantined", log_text)

                # Manual unquarantine resets breaker cleanly.
                hq = host.unquarantine(spec.plugin_id)
                self.assertEqual(hq.state, ph.HEALTH_STANDBY_DEGRADED)
                self.assertEqual(hq.fault_count_window, 0)

    def test_faults_expire_outside_60s_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            now = [100.0]
            spec = _write_fake_plugin(base, plugin_id="local.window-test")
            with ph.PluginHost(clock=lambda: now[0]) as host:
                host.register(spec)
                for i in range(3):
                    host.start(spec.plugin_id)
                    with self.assertRaises(ph.PluginProtocolError):
                        host.call(spec.plugin_id, "crash", {"code": 7})
                    if i < 2:
                        now[0] += 61.0  # Slide past 60s window
                h = host.health(spec.plugin_id)
                self.assertEqual(h.state, ph.HEALTH_FAULTED)
                self.assertEqual(h.fault_count_window, 1)

    def test_rss_breach_faults_and_terminates_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="local.rss-breach",
                runtime={"maxRssMb": 128},
            )
            with ph.PluginHost() as host:
                host.register(spec)
                worker = host.get_worker(spec.plugin_id)
                self.assertEqual(host.start(spec.plugin_id).state, ph.HEALTH_OK)
                with mock.patch.object(worker._containment, "get_rss_mb", return_value=256.5):
                    host.call(spec.plugin_id, "echo", {"ok": True})
                h = host.health(spec.plugin_id)
                self.assertEqual(h.state, ph.HEALTH_FAULTED)
                self.assertEqual(h.last_fault, "rss_exceeded")


class TestSecretsEnvAndDPAPI(unittest.TestCase):
    def test_secret_delivered_via_stdin_init_only_and_redacted_from_logs(self) -> None:
        secret_value = "SUPER-SECRET-HUE-BRIDGE-TOKEN-998877"
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            vault = ph.InMemorySecretVault({"hue_bridge_key": secret_value})
            spec = _write_fake_plugin(
                base,
                plugin_id="local.secret-test",
                permissions={"fsZoneC": ["config", "state"], "secrets": ["hue_bridge_key"]},
                config={"apiToken": {"$secret": "hue_bridge_key"}, "room": "studio"},
            )
            with mock.patch.dict(os.environ, {"hue_bridge_key": secret_value, "OPENAI_API_KEY": "sk-ambient"}):
                with ph.PluginHost(vault=vault) as host:
                    host.register(spec)
                    self.assertEqual(host.start(spec.plugin_id).state, ph.HEALTH_OK)
                    info = host.call(spec.plugin_id, "inspect_security")

                    # Secret arrived via stdin init RPC.
                    self.assertEqual(info["secrets"].get("hue_bridge_key"), secret_value)
                    self.assertEqual(info["config"].get("apiToken"), secret_value)
                    self.assertEqual(info["config"].get("room"), "studio")

                    # Strictly absent from child env and argv.
                    env_blob = json.dumps(info["env"])
                    argv_blob = json.dumps(info["argv"])
                    self.assertNotIn(secret_value, env_blob)
                    self.assertNotIn("sk-ambient", env_blob)
                    self.assertNotIn(secret_value, argv_blob)

                    # Redacted from stderr log files.
                    time.sleep(0.2)
                    worker = host.get_worker(spec.plugin_id)
                    log_text = worker.log_path.read_text(encoding="utf-8")
                    self.assertNotIn(secret_value, log_text)
                    self.assertIn("[REDACTED_SECRET]", log_text)

    def test_undeclared_secret_ref_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            vault = ph.InMemorySecretVault({"forbidden_key": "top-secret-value"})
            spec = _write_fake_plugin(
                base,
                permissions={"fsZoneC": ["config", "state"], "secrets": []},
                config={"token": {"$secret": "forbidden_key"}},
            )
            with ph.PluginHost(vault=vault) as host:
                host.register(spec)
                with self.assertRaises(ph.PluginSecurityError):
                    host.start(spec.plugin_id)

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI test")
    def test_windows_dpapi_vault_roundtrip_no_plaintext_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = ph.WindowsDPAPISecretVault(pathlib.Path(tmp) / "vault")
            plaintext = "dpapi-protected-secret-value-42"
            vault.set_secret("hue.bridge_key", plaintext)
            blob_path = pathlib.Path(tmp) / "vault" / "hue.bridge_key.dpapi"
            self.assertTrue(blob_path.is_file())
            self.assertNotIn(plaintext.encode("utf-8"), blob_path.read_bytes())
            self.assertEqual(vault.get_secret("hue.bridge_key"), plaintext)
            vault.delete_secret("hue.bridge_key")
            self.assertIsNone(vault.get_secret("hue.bridge_key"))


class TestTrustTiersAndSandboxedRPC(unittest.TestCase):
    def test_fs_jail_allows_zone_c_config_state_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            outside = base / "secret_outside.txt"
            outside.write_text("TOP SECRET", encoding="utf-8")

            spec = _write_fake_plugin(
                base,
                plugin_id="community.fs-test",
                trust_tier=ph.TRUST_SANDBOXED_RPC,
                permissions={"fsZoneC": ["config", "state"]},
            )
            with ph.PluginHost() as host:
                host.register(spec)
                self.assertEqual(host.start(spec.plugin_id).state, ph.HEALTH_OK)

                # Write & read inside own Zone C state/ and config/ succeeds.
                w_res = host.call(
                    spec.plugin_id,
                    "proxy_call",
                    {"method": "core.fs.write", "params": {"path": "state/cache.json", "content": "{\"n\":1}"}},
                )
                self.assertTrue(w_res["result"]["ok"])
                r_res = host.call(
                    spec.plugin_id,
                    "proxy_call",
                    {"method": "core.fs.read", "params": {"path": "state/cache.json"}},
                )
                self.assertEqual(r_res["result"]["content"], '{"n":1}')

                # Traversal, absolute paths, logs/, and bin/ are ALL rejected (-32003).
                bad_paths = [
                    "state/../logs/worker.log",
                    "state/../../secret_outside.txt",
                    "config/../../../etc/passwd",
                    "logs/worker.log",
                    "bin/hue.exe",
                    str(outside),
                    "C:\\Windows\\win.ini",
                ]
                for bad in bad_paths:
                    resp = host.call(
                        spec.plugin_id,
                        "proxy_call",
                        {"method": "core.fs.read", "params": {"path": bad}},
                    )
                    self.assertIn("error", resp, f"Expected denial for {bad!r}, got {resp!r}")
                    self.assertEqual(resp["error"]["code"], -32003, f"Bad code for {bad!r}: {resp!r}")

    def test_network_allowlist_enforcement(self) -> None:
        self.assertTrue(ph.is_host_allowed("http://192.168.1.42/api", ["192.168.1.0/24"]))
        self.assertFalse(ph.is_host_allowed("http://192.168.2.42/api", ["192.168.1.0/24"]))
        self.assertTrue(ph.is_host_allowed("https://sub.example.com/x", ["*.example.com"]))
        self.assertFalse(ph.is_host_allowed("https://evil-example.com/x", ["*.example.com"]))
        self.assertTrue(ph.is_host_allowed("http://127.0.0.1:8080/ok", ["127.0.0.1:8080"]))
        self.assertFalse(ph.is_host_allowed("http://127.0.0.1:9090/no", ["127.0.0.1:8080"]))
        self.assertFalse(ph.is_host_allowed("file:///etc/passwd", ["*"]))

        called_urls: list[str] = []

        def fake_fetcher(url, method, headers, body, timeout_s, allowlist):
            called_urls.append(url)
            return {"status": 200, "headers": {}, "body": "ok-from-fake"}

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="community.net-test",
                trust_tier=ph.TRUST_SANDBOXED_RPC,
                permissions={"fsZoneC": ["state"], "network": ["192.168.1.0/24", "api.example.com"]},
            )
            with ph.PluginHost(http_fetcher=fake_fetcher) as host:
                host.register(spec)
                self.assertEqual(host.start(spec.plugin_id).state, ph.HEALTH_OK)

                ok_resp = host.call(
                    spec.plugin_id,
                    "proxy_call",
                    {"method": "core.net.fetch", "params": {"url": "http://192.168.1.10/lights"}},
                )
                self.assertEqual(ok_resp["result"]["status"], 200)
                self.assertEqual(ok_resp["result"]["body"], "ok-from-fake")

                deny_resp = host.call(
                    spec.plugin_id,
                    "proxy_call",
                    {"method": "core.net.fetch", "params": {"url": "https://evil.invalid/exfil"}},
                )
                self.assertIn("error", deny_resp)
                self.assertEqual(deny_resp["error"]["code"], -32003)
                self.assertEqual(called_urls, ["http://192.168.1.10/lights"])

    def test_local_trusted_requires_explicit_tier3_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            unapproved = _write_fake_plugin(
                base,
                plugin_id="local.unapproved",
                trust_tier=ph.TRUST_LOCAL_TRUSTED,
                local_trusted_approved=False,
            )
            approved = _write_fake_plugin(
                base,
                plugin_id="local.approved",
                trust_tier=ph.TRUST_LOCAL_TRUSTED,
                local_trusted_approved=True,
            )
            with ph.PluginHost() as host:
                host.register(unapproved)
                host.register(approved)

                with self.assertRaises(ph.PluginSecurityError):
                    host.start(unapproved.plugin_id)
                self.assertIsNone(host.health(unapproved.plugin_id).pid)

                h_ok = host.start(approved.plugin_id)
                self.assertEqual(h_ok.state, ph.HEALTH_OK)
                self.assertIsNotNone(h_ok.pid)


class TestSafeMode(unittest.TestCase):
    def test_safe_mode_skips_non_bundled_plugins_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = _write_fake_plugin(base, plugin_id="core.bundled", bundled=True)
            third_party = _write_fake_plugin(base, plugin_id="local.custom", bundled=False)
            with ph.PluginHost(safe_mode=True) as host:
                host.register(bundled)
                host.register(third_party)
                results = host.start_all()

                self.assertEqual(results[bundled.plugin_id].state, ph.HEALTH_OK)
                self.assertIsNotNone(results[bundled.plugin_id].pid)

                self.assertEqual(results[third_party.plugin_id].state, ph.HEALTH_STANDBY_DEGRADED)
                self.assertEqual(results[third_party.plugin_id].reason, "safe_mode_skipped")
                self.assertIsNone(results[third_party.plugin_id].pid)
                self.assertEqual(results[third_party.plugin_id].fault_count_window, 0)
                self.assertIn(third_party.plugin_id, host.skipped_plugins)


if __name__ == "__main__":
    unittest.main()
