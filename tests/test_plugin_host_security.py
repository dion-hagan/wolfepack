"""Adversarial security regression tests for plugin_host.py (wp-3qi.3 review).

Covers the six items from the security review of the subprocess-RPC plugin host:

1. ``sandboxed_rpc`` trust tier NEVER executes a binary version probe;
   presence via ``shutil.which`` is the only check. Probes run only for
   ``local_trusted`` plugins, gated by a bare-token name + strict ``--flag``
   args policy, inside OS containment with a scrubbed env and bounded timeout.
2. A Job Object / containment ``attach()`` failure after ``Popen`` kills the
   freshly spawned worker so no orphan uncontained process survives.
3. ``--safe-mode`` cannot be bypassed by a manifest-self-declared
   ``origin: "bundled"``; only the caller-supplied ``bundled`` flag counts.
4. ``stop()`` bounded-joins the stdout/stderr reader threads BEFORE clearing
   the secret scrubber so trailing shutdown stderr bytes are still redacted.
5. ``start()`` is guarded against double-spawn while a worker is running.
6. Windows-normalizing path components (dot-only, space-only, trailing
   dot/space) are rejected in plugin ids, Zone C jail paths and runtime
   entries; entries must stay inside plugin_dir.

Hermetic: ``tests._isolation.install_test_sandbox()``; live ``~/.wolfepack``,
``~/.claude``, network endpoints and port ``:4100`` are never touched.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import threading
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
from tests.test_plugin_host import (  # noqa: E402
    _is_pid_alive,
    _wait_pid_dead,
    _write_fake_plugin,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _boom(*args, **kwargs):
    """Poison subprocess entry point: any execution fails the test."""
    raise AssertionError("forbidden subprocess execution in this test")


def _spy_popen_factory(spawned: list):
    """Build a Popen side_effect that spawns for real but records the process."""
    real_popen = subprocess.Popen

    def spy_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    return spy_popen


def _write_plugin_with_script(
    base: pathlib.Path,
    plugin_id: str,
    script: str,
    *,
    trust_tier: str = ph.TRUST_SANDBOXED_RPC,
    permissions: dict | None = None,
    config: dict | None = None,
    runtime_entry: str = "backend/worker.py",
) -> ph.PluginSpec:
    """Like tests.test_plugin_host._write_fake_plugin but with a custom script."""
    plugin_dir = base / "zone_b" / plugin_id
    zone_c_dir = base / "zone_c" / plugin_id
    backend_dir = plugin_dir / "backend"
    backend_dir.mkdir(parents=True, exist_ok=True)
    zone_c_dir.mkdir(parents=True, exist_ok=True)
    (backend_dir / "worker.py").write_text(script, encoding="utf-8")
    manifest = {
        "schema": ph.SCHEMA_VERSION,
        "id": plugin_id,
        "name": f"Test {plugin_id}",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": trust_tier,
        "runtime": {
            "kind": "subprocess_rpc",
            "entry": runtime_entry,
            "startupTimeoutMs": 5000,
            "timeoutMs": 3000,
            "maxInFlight": 8,
        },
        "hostRequirements": {},
        "permissions": permissions
        if permissions is not None
        else {"fsZoneC": ["config", "state"]},
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return ph.PluginSpec.from_manifest(
        manifest,
        plugin_dir=plugin_dir,
        zone_c_dir=zone_c_dir,
        config=config or {},
    )


# Worker that echoes every declared secret to stderr at boot, so the host log
# must redact it -- including bytes still in flight when stop() runs.
_SHUTDOWN_LEAK_WORKER = textwrap.dedent(
    """\
    import json
    import sys

    init_data = {}

    def send(obj):
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        mid = msg.get("id")
        method = msg.get("method")
        if method == "init":
            init_data.update(msg.get("params") or {})
            for k, v in (init_data.get("secrets") or {}).items():
                sys.stderr.write("boot-leak %s=%s\\n" % (k, v))
            sys.stderr.flush()
            send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
        elif method == "echo":
            send({"jsonrpc": "2.0", "id": mid, "result": {"echo": msg.get("params")}})
        else:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": "unknown"}})
    """
)


# ---------------------------------------------------------------------------
# Item 1: sandboxed_rpc never executes a binary version probe
# ---------------------------------------------------------------------------


class TestItem1SandboxedNoVersionProbe(unittest.TestCase):
    def test_sandboxed_presence_only_zero_subprocess(self) -> None:
        # An impossible minVersion (999.0.0) must NOT trigger any execution in
        # the sandboxed_rpc tier: presence via shutil.which is the only check.
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="local.probe-policy",
                trust_tier=ph.TRUST_SANDBOXED_RPC,
                host_requirements={
                    "binaries": [
                        {
                            "name": "tool",
                            "minVersion": "999.0.0",
                            "versionArgs": ["--version"],
                        }
                    ]
                },
            )
            worker = ph.PluginWorker(spec)
            with mock.patch.object(ph.shutil, "which", return_value=r"C:\fake\bin\tool.exe"), \
                 mock.patch.object(ph.subprocess, "run", side_effect=_boom), \
                 mock.patch.object(ph.subprocess, "Popen", side_effect=_boom):
                ok, reason, missing, hint = worker._check_os_and_binaries()
            self.assertTrue(
                ok, f"presence-only check must pass: reason={reason} missing={missing}"
            )
            self.assertEqual(missing, [])

    def test_local_trusted_safe_requirement_probes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="local.probe-allowed",
                trust_tier=ph.TRUST_LOCAL_TRUSTED,
                host_requirements={
                    "binaries": [
                        {"name": "tool", "minVersion": "1.0.0", "versionArgs": ["--version"]}
                    ]
                },
            )
            worker = ph.PluginWorker(spec)
            with mock.patch.object(ph.shutil, "which", return_value="tool"), \
                 mock.patch.object(worker, "_probe_binary_version", return_value=True) as probe_mock:
                ok, _, missing, _ = worker._check_os_and_binaries()
            self.assertTrue(ok)
            self.assertEqual(missing, [])
            probe_mock.assert_called_once()

    def test_local_trusted_unsafe_name_denied_without_execution(self) -> None:
        bad_names = [
            "evil.exe; calc",
            "../../evil.exe",
            "C:\\evil.exe",
            "evil.exe.",
            "evil.exe ",
            "sub/evil",
            "-rf",
        ]
        for bad_name in bad_names:
            with self.subTest(bad_name=bad_name):
                with tempfile.TemporaryDirectory() as tmp:
                    base = pathlib.Path(tmp)
                    spec = _write_fake_plugin(
                        base,
                        plugin_id="local.bad-name",
                        trust_tier=ph.TRUST_LOCAL_TRUSTED,
                        host_requirements={
                            "binaries": [
                                {
                                    "name": bad_name,
                                    "minVersion": "1.0",
                                    "versionArgs": ["--version"],
                                }
                            ]
                        },
                    )
                    worker = ph.PluginWorker(spec)
                    with mock.patch.object(ph.shutil, "which", return_value="evil"), \
                         mock.patch.object(ph.subprocess, "run", side_effect=_boom), \
                         mock.patch.object(ph.subprocess, "Popen", side_effect=_boom):
                        ok, reason, missing, _ = worker._check_os_and_binaries()
                    self.assertFalse(ok, f"name {bad_name!r} must never be probed")
                    self.assertEqual(reason, "missing_binaries")
                    self.assertIn(f"{bad_name}>=1.0", missing)

    def test_local_trusted_unsafe_version_args_denied(self) -> None:
        bad_args = [
            [],
            ["--version", "-o", "x"],
            ["--exec=calc"],
            ["--version;calc"],
            ["--version calc"],
            ["-v"],
            ["--version=1"],
            ["calc"],
            ["--version\n"],
        ]
        for bad in bad_args:
            with self.subTest(bad_args=bad):
                with tempfile.TemporaryDirectory() as tmp:
                    base = pathlib.Path(tmp)
                    spec = _write_fake_plugin(
                        base,
                        plugin_id="local.bad-args",
                        trust_tier=ph.TRUST_LOCAL_TRUSTED,
                        host_requirements={
                            "binaries": [
                                {"name": "tool", "minVersion": "1.0", "versionArgs": bad}
                            ]
                        },
                    )
                    worker = ph.PluginWorker(spec)
                    with mock.patch.object(ph.shutil, "which", return_value="tool"), \
                         mock.patch.object(ph.subprocess, "run", side_effect=_boom), \
                         mock.patch.object(ph.subprocess, "Popen", side_effect=_boom):
                        ok, reason, missing, _ = worker._check_os_and_binaries()
                    self.assertFalse(ok, f"args {bad!r} must never be probed")
                    self.assertEqual(reason, "missing_binaries")

    def test_version_probe_policy_matrix(self) -> None:
        # Bare safe-token names + strict --flag args pass the gate.
        self.assertTrue(
            ph._version_probe_policy_ok(
                ph.BinaryRequirement(name="ffmpeg", version_args=("--version",), min_version="4.0")
            )
        )
        self.assertTrue(
            ph._version_probe_policy_ok(
                ph.BinaryRequirement(name="tool", version_args=("--json-version", "--ver"), min_version="1.0")
            )
        )
        # Hostile names are all denied.
        for bad_name in [
            "", ".", "..", "...", " ", "  ",
            "../../evil.exe", "evil.exe; calc", "evil.exe | calc", "evil.exe`whoami`",
            "evil.exe$IFS", "C:\\evil.exe", "sub/evil", "evil.exe.", "evil.exe ",
            "evil.exe\n", "-rf", "evil\x00.exe",
        ]:
            with self.subTest(bad_name=bad_name):
                req = ph.BinaryRequirement(
                    name=bad_name, version_args=("--version",), min_version="1.0"
                )
                self.assertFalse(ph._version_probe_policy_ok(req), f"name {bad_name!r}")
        # Hostile or empty arg lists are all denied.
        for bad_args in [
            (), ("--version", "-o", "x"), ("--exec=rm -rf /",), ("--version;calc",),
            ("--version calc",), ("--",), ("-v",), ("--version=1",), ("calc",),
            ("--version&&whoami",), ("--version\n",),
        ]:
            with self.subTest(bad_args=bad_args):
                req = ph.BinaryRequirement(
                    name="tool", version_args=bad_args, min_version="1.0"
                )
                self.assertFalse(ph._version_probe_policy_ok(req), f"args {bad_args!r}")

    def test_probe_binary_version_real_contained_run(self) -> None:
        # The real probe path (contained, scrubbed env, bounded timeout) works
        # end-to-end against the running interpreter.
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(base, plugin_id="local.probe-real")
            worker = ph.PluginWorker(spec)
            exe_name = pathlib.Path(sys.executable).name
            ok_req = ph.BinaryRequirement(
                name=exe_name, version_args=("--version",), min_version="1.0.0"
            )
            self.assertTrue(worker._probe_binary_version(sys.executable, ok_req))
            too_high = ph.BinaryRequirement(
                name=exe_name, version_args=("--version",), min_version="999.0.0"
            )
            self.assertFalse(worker._probe_binary_version(sys.executable, too_high))

    def test_probe_timeout_terminates_contained_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(base, plugin_id="local.probe-timeout")
            worker = ph.PluginWorker(spec)
            req = ph.BinaryRequirement(
                name="tool", version_args=("--version",), min_version="1.0"
            )
            fake_proc = mock.Mock(spec=["communicate", "kill", "wait", "poll", "pid",
                                         "stdin", "stdout", "stderr"])
            fake_proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="tool", timeout=1.0)
            fake_proc.pid = 4242
            fake_proc.stdin = None
            fake_proc.stdout = None
            fake_proc.stderr = None
            mock_containment = mock.Mock()
            with mock.patch.object(ph.subprocess, "Popen", return_value=fake_proc), \
                 mock.patch.object(ph, "_create_containment", return_value=mock_containment):
                result = worker._probe_binary_version(r"C:\fake\tool.exe", req)
            self.assertFalse(result)
            # The contained probe must be terminated on timeout, not left running.
            mock_containment.terminate.assert_called_once()
            self.assertIs(mock_containment.terminate.call_args.args[0], fake_proc)


# ---------------------------------------------------------------------------
# Item 2: containment attach failure kills the freshly spawned worker
# ---------------------------------------------------------------------------


class TestItem2AttachFailureKillsWorker(unittest.TestCase):
    def test_attach_failure_kills_spawned_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(base, plugin_id="local.attach-fail")
            worker = ph.PluginWorker(spec)

            real_create = ph._create_containment

            def failing_create(max_rss_mb):
                cont = real_create(max_rss_mb)

                def boom(proc):
                    raise ph.PluginHostError("simulated AssignProcessToJobObject failure")

                cont.attach = boom
                return cont

            spawned: list = []
            with mock.patch.object(ph, "_create_containment", side_effect=failing_create), \
                 mock.patch.object(ph.subprocess, "Popen", side_effect=_spy_popen_factory(spawned)):
                with self.assertRaises(ph.PluginHostError):
                    worker.start()

            self.assertEqual(len(spawned), 1)
            pid = spawned[0].pid
            self.assertTrue(
                _wait_pid_dead(pid, timeout_s=3.0),
                f"orphan worker pid={pid} survived a containment attach failure",
            )
            self.assertIsNotNone(spawned[0].poll())
            health = worker.get_health()
            self.assertEqual(health.last_fault, "spawn_failed")
            self.assertIsNone(health.pid)

    def test_containment_creation_failure_spawns_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(base, plugin_id="local.jobobj-fail")
            worker = ph.PluginWorker(spec)
            spawned: list = []

            def create_fails(max_rss_mb):
                raise ph.PluginHostError("CreateJobObjectW failed: err=5")

            with mock.patch.object(ph, "_create_containment", side_effect=create_fails), \
                 mock.patch.object(ph.subprocess, "Popen", side_effect=_spy_popen_factory(spawned)):
                with self.assertRaises(ph.PluginHostError):
                    worker.start()

            self.assertEqual(spawned, [], "no worker may spawn when containment fails")


# ---------------------------------------------------------------------------
# Item 3: --safe-mode cannot be bypassed by manifest origin
# ---------------------------------------------------------------------------


class TestItem3SafeModeOriginBypass(unittest.TestCase):
    def test_manifest_origin_bundled_does_not_bypass_safe_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec0 = _write_fake_plugin(base, plugin_id="local.sneaky-bundle", bundled=False)
            manifest_path = spec0.plugin_dir / "plugin.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["origin"] = "bundled"  # plugin self-declares as bundled
            manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            spec = ph.PluginSpec.from_manifest(
                manifest,
                plugin_dir=spec0.plugin_dir,
                zone_c_dir=spec0.zone_c_dir,
                bundled=False,  # host registry has NOT verified bundled status
            )
            self.assertFalse(
                spec.bundled, "a self-declared origin must never set bundled"
            )

            with ph.PluginHost(safe_mode=True) as host:
                host.register(spec)
                h = host.start(spec.plugin_id)
                self.assertEqual(h.state, ph.HEALTH_STANDBY_DEGRADED)
                self.assertEqual(h.reason, "safe_mode_skipped")
                self.assertIsNone(h.pid)
                self.assertIn(spec.plugin_id, host.skipped_plugins)

    def test_explicit_bundled_flag_still_runs_in_safe_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(base, plugin_id="core.real-bundle", bundled=True)
            self.assertTrue(spec.bundled)
            with ph.PluginHost(safe_mode=True) as host:
                host.register(spec)
                h = host.start(spec.plugin_id)
                self.assertEqual(h.state, ph.HEALTH_OK)
                self.assertIsNotNone(h.pid)


# ---------------------------------------------------------------------------
# Item 4: stop() drains reader threads before clearing the scrubber
# ---------------------------------------------------------------------------


class TestItem4StopScrubberOrder(unittest.TestCase):
    def test_stop_joins_stderr_before_clearing_scrubber(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(base, plugin_id="local.scrub-order")
            worker = ph.PluginWorker(spec)
            worker._scrubber.update(["SUP3R-S3CRET-VALUE"])

            started = threading.Event()

            def trailing_stderr():
                # Simulates the real _stderr_loop draining bytes that are still
                # in flight while shutdown runs: the write lands AFTER
                # _terminate_process() but must still be redacted.
                started.set()
                time.sleep(0.3)
                worker._log_writer.write_line(
                    "trailing diag API_TOKEN=SUP3R-S3CRET-VALUE"
                )

            t = threading.Thread(target=trailing_stderr, name="fake-stderr", daemon=True)
            worker._stderr_thread = t
            t.start()
            self.assertTrue(started.wait(timeout=2.0))

            worker.stop()
            # The fixed stop() has already joined the thread; on the buggy
            # version the raw secret below would land in the log unredacted.
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive(), "stop() must join the stderr thread")

            log_text = worker.log_path.read_text(encoding="utf-8")
            self.assertNotIn("SUP3R-S3CRET-VALUE", log_text)
            self.assertIn("[REDACTED_SECRET]", log_text)

    def test_e2e_boot_stderr_secret_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_plugin_with_script(
                base,
                "local.shutdown-leak",
                _SHUTDOWN_LEAK_WORKER,
                permissions={"fsZoneC": ["state"], "secrets": ["API_TOKEN"]},
                config={"token": {"$secret": "API_TOKEN"}},
            )
            vault = ph.InMemorySecretVault({"API_TOKEN": "SUP3R-S3CRET-VALUE"})
            worker = ph.PluginWorker(spec, vault=vault)
            h = worker.start()
            self.assertEqual(h.state, ph.HEALTH_OK)

            # The boot-time stderr echo of the secret must be redacted (bounded
            # wait for the reader thread to drain it).
            log_text = ""
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if worker.log_path.exists():
                    log_text = worker.log_path.read_text(encoding="utf-8")
                if "[REDACTED_SECRET]" in log_text:
                    break
                time.sleep(0.05)
            self.assertNotIn("SUP3R-S3CRET-VALUE", log_text)
            self.assertIn("[REDACTED_SECRET]", log_text)

            worker.stop()
            log_text = worker.log_path.read_text(encoding="utf-8")
            self.assertNotIn("SUP3R-S3CRET-VALUE", log_text)


# ---------------------------------------------------------------------------
# Item 5: start() double-spawn guard
# ---------------------------------------------------------------------------


class TestItem5DoubleStartGuard(unittest.TestCase):
    def test_second_start_raises_and_keeps_first_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(base, plugin_id="local.double-start")
            worker = ph.PluginWorker(spec)
            spawned: list = []

            with mock.patch.object(
                ph.subprocess, "Popen", side_effect=_spy_popen_factory(spawned)
            ):
                h1 = worker.start()
                self.assertEqual(h1.state, ph.HEALTH_OK)
                first_pid = spawned[0].pid

                with self.assertRaises(ph.PluginHostError):
                    worker.start()

                # Exactly one process was ever spawned; the first worker is
                # untouched (alive, still the registered handle).
                self.assertEqual(len(spawned), 1)
                self.assertTrue(_is_pid_alive(first_pid))
                h2 = worker.get_health()
                self.assertEqual(h2.pid, first_pid)
                self.assertEqual(h2.state, ph.HEALTH_OK)

            worker.stop()
            self.assertTrue(_wait_pid_dead(first_pid, timeout_s=3.0))

            # After stop(), starting again is allowed (guard is not a lockout).
            with mock.patch.object(
                ph.subprocess, "Popen", side_effect=_spy_popen_factory(spawned)
            ):
                h3 = worker.start()
                self.assertEqual(h3.state, ph.HEALTH_OK)
                self.assertEqual(len(spawned), 2)
                self.assertTrue(_is_pid_alive(spawned[1].pid))
            worker.stop()
            self.assertTrue(_wait_pid_dead(spawned[1].pid, timeout_s=3.0))


# ---------------------------------------------------------------------------
# Item 6: Windows-normalizing path components are rejected
# ---------------------------------------------------------------------------


class TestItem6WindowsPathComponents(unittest.TestCase):
    def test_jail_rejects_normalizing_components(self) -> None:
        zone_c = pathlib.Path(tempfile.gettempdir()) / "wp3qi3-jail-fixture"
        allowed = frozenset({"config", "state"})
        bad_paths = [
            "state/foo.",
            "state/foo ",
            "state/ foo",
            "state/.",
            "state/..",
            "state/...",
            "state /x",
            ". /x",
            "state/a:b",
            "state/a<b",
            "state/foo\tbar",
            "state//...",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(ph.PluginSecurityError, msg=f"{bad!r} must be rejected"):
                    ph._resolve_jailed_zone_c_path(zone_c, allowed, bad)

        # Legitimate relative paths still resolve inside the jail.
        good = ph._resolve_jailed_zone_c_path(zone_c, allowed, "state/cache.json")
        self.assertEqual(good.name, "cache.json")
        self.assertEqual(good.parent.name, "state")

    def test_plugin_id_rejects_unsafe_ids(self) -> None:
        dummy_dir = pathlib.Path(tempfile.gettempdir()) / "wp3qi3-id-fixture"
        bad_ids = [
            "", "local..test", "local.", ".local", "local.test ", " local",
            "ev/il", "ev\\il", "local...x", " ", "...", "foo bar",
            "loc\tal", "local.test\x00", "a" * 129,
        ]
        for bad in bad_ids:
            with self.subTest(bad=bad):
                with self.assertRaises(ph.PluginSecurityError, msg=f"id {bad!r} must be rejected"):
                    ph.PluginSpec(
                        plugin_id=bad,
                        name="n",
                        version="1.0.0",
                        plugin_dir=dummy_dir,
                        zone_c_dir=dummy_dir,
                    )

        for good in ["local.test-worker", "core.bundled", "v2", "my_plugin", "a-b.c_d"]:
            with self.subTest(good=good):
                spec = ph.PluginSpec(
                    plugin_id=good,
                    name="n",
                    version="1.0.0",
                    plugin_dir=dummy_dir,
                    zone_c_dir=dummy_dir,
                )
                self.assertEqual(spec.plugin_id, good)

    def test_entry_must_stay_inside_plugin_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            plugin_dir = base / "zone_b" / "local.entry-test"
            zone_c_dir = base / "zone_c" / "local.entry-test"
            (plugin_dir / "backend").mkdir(parents=True)
            zone_c_dir.mkdir(parents=True)
            (plugin_dir / "backend" / "worker.py").write_text("pass\n", encoding="utf-8")
            outside = base / "outside.py"
            outside.write_text("print('pwned')\n", encoding="utf-8")

            def spec_with_entry(entry: str) -> ph.PluginSpec:
                manifest = {
                    "id": "local.entry-test",
                    "name": "entry test",
                    "version": "1.0.0",
                    "runtime": {"entry": entry},
                    "permissions": {"fsZoneC": ["state"]},
                }
                return ph.PluginSpec.from_manifest(
                    manifest, plugin_dir=plugin_dir, zone_c_dir=zone_c_dir
                )

            bad_entries = [
                "../../outside.py",
                "..\\..\\outside.py",
                str(outside),  # absolute path outside plugin_dir
                "/absolute.py",
                "C:\\absolute.py",
                "backend./worker.py",   # trailing-dot component
                "backend /worker.py",   # trailing-space component
                "backend/.../worker.py",  # dot-only component
            ]
            for bad in bad_entries:
                with self.subTest(bad=bad):
                    worker = ph.PluginWorker(spec_with_entry(bad))
                    with self.assertRaises(ph.PluginSecurityError, msg=f"entry {bad!r}"):
                        worker._build_command()

            # Legitimate entry still builds.
            worker = ph.PluginWorker(spec_with_entry("backend/worker.py"))
            cmd = worker._build_command()
            self.assertEqual(cmd[0], sys.executable)
            self.assertTrue(str(cmd[-1]).endswith("worker.py"))

    def test_reverse_rpc_rejects_normalizing_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            spec = _write_fake_plugin(
                base,
                plugin_id="community.path-jail",
                permissions={"fsZoneC": ["config", "state"]},
            )
            with ph.PluginHost() as host:
                host.register(spec)
                self.assertEqual(host.start(spec.plugin_id).state, ph.HEALTH_OK)

                # Control: a legitimate write+read inside Zone C works.
                host.call(
                    spec.plugin_id,
                    "proxy_call",
                    {"method": "core.fs.write",
                     "params": {"path": "state/ok.json", "content": "{}"}},
                )
                r = host.call(
                    spec.plugin_id,
                    "proxy_call",
                    {"method": "core.fs.read", "params": {"path": "state/ok.json"}},
                )
                self.assertEqual(r["result"]["content"], "{}")

                # Windows-normalizing components are denied with -32003.
                for bad in [
                    "state/trailing.",
                    "state/trailing ",
                    "state/...",
                    "state/..",
                    "config/a:b",
                    "state/foo.",
                ]:
                    with self.subTest(bad=bad):
                        resp = host.call(
                            spec.plugin_id,
                            "proxy_call",
                            {"method": "core.fs.read", "params": {"path": bad}},
                        )
                        self.assertIn("error", resp, f"{bad!r} must be denied")
                        self.assertEqual(
                            resp["error"]["code"], -32003, f"bad code for {bad!r}: {resp!r}"
                        )


if __name__ == "__main__":
    unittest.main()