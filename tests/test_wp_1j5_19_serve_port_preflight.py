#!/usr/bin/env python3
"""Hermetic unit and integration tests for wp-1j5.19: serve port preflight."""

from __future__ import annotations

import errno
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PREFLIGHT_PATH = REPO_ROOT / "scripts" / "node_port_preflight.py"
PACKWIRE_NODE_PATH = REPO_ROOT / "scripts" / "packwire_node.py"
COMPUTE_SERVER_PATH = REPO_ROOT / "scripts" / "compute-server.py"


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pf = _load_mod("node_port_preflight_test", PREFLIGHT_PATH)
pw = _load_mod("packwire_node_preflight_test", PACKWIRE_NODE_PATH)
cs = _load_mod("compute_server_preflight_test", COMPUTE_SERVER_PATH)


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _make_listener(
    *,
    protocol: str = "tcp",
    port: int = 8086,
    bind_host: str = "127.0.0.1",
    pid: int | None = 4242,
    process_name: str = "llama-server",
    command_line: str = "/usr/local/bin/llama-server --port 8086",
    owner: str = "alice",
    is_known_server: bool | None = None,
    is_tailscale_or_lan_exposed: bool | None = None,
):
    known = pf.is_known_inference_server(process_name, command_line) if is_known_server is None else is_known_server
    exposed = pf.is_non_loopback_bind(bind_host) if is_tailscale_or_lan_exposed is None else is_tailscale_or_lan_exposed
    return pf.ListenerInfo(
        protocol=protocol,
        port=port,
        bind_host=bind_host,
        pid=pid,
        process_name=process_name,
        command_line=command_line,
        owner=owner,
        is_known_server=known,
        is_tailscale_or_lan_exposed=exposed,
    )


def _make_conflict(
    *,
    protocol: str = "tcp",
    port: int = 8086,
    probed_hosts: list[str] | None = None,
    listeners: list | None = None,
    tailscale_exposed: bool = False,
    platform_name: str = "darwin",
):
    li_list = list(listeners) if listeners is not None else []
    stop_cmds = pf._stop_commands_for_conflict(protocol, port, li_list, platform_name=platform_name)
    summary = pf._summarize_conflict(
        protocol, port, li_list, tailscale_exposed=tailscale_exposed, tailscale_ip="100.64.1.9"
    )
    return pf.PreflightConflict(
        protocol=protocol,
        port=port,
        probed_hosts=list(probed_hosts or ["127.0.0.1"]),
        listeners=li_list,
        summary=summary,
        tailscale_exposed=tailscale_exposed,
        stop_commands=stop_cmds,
    )


class TestClassification(unittest.TestCase):
    def test_known_inference_servers(self):
        positives = [
            ("llama-server", "/opt/homebrew/bin/llama-server --host 100.64.1.2 --port 8086"),
            ("llama-server.exe", r"C:\tools\llama-server.exe --port 8086"),
            ("llama_server", "llama_server --port 8086"),
            ("Python", "/opt/homebrew/bin/python3 -m mlx_lm.server --model foo"),
            ("python3", "python3 -m mlx-lm --port 8086"),
            ("python3.12", "caffeinate -i -s python3.12 /srv/scripts/compute-server.py --port 8086"),
            ("python.exe", r"python.exe C:\code\wolfepack\scripts\m4-lan-server.py --port 8086"),
            ("packwire", "/usr/local/bin/packwire serve --upstream 127.0.0.1:8086"),
            ("packwired", "/usr/local/bin/packwired"),
            ("vllm", "vllm serve model-x"),
            ("python3", "python3 -m vllm.entrypoints.openai.api_server --port 8086"),
            ("basalt", r"C:\tools\basalt.exe --port 8086"),
        ]
        for pname, cmdline in positives:
            with self.subTest(pname=pname, cmdline=cmdline):
                self.assertTrue(pf.is_known_inference_server(pname, cmdline))

    def test_unrelated_processes_not_matched(self):
        negatives = [
            ("sshd", "sshd: alice@pts/0"),
            ("postgres", "postgres: 16/main"),
            ("python3", "python3 my_app.py --port 8086"),
            ("python3", "python3 -c \"print('llama-server')\""),
            ("python3", 'python3 -c"print(1)" compute-server.py'),
            ("cat", "cat /var/log/llama-server.log"),
            ("node", "node server.js"),
            ("", ""),
        ]
        for pname, cmdline in negatives:
            with self.subTest(pname=pname, cmdline=cmdline):
                self.assertFalse(pf.is_known_inference_server(pname, cmdline))

    def test_is_non_loopback_bind(self):
        for loop in ("127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost", "LOCALHOST"):
            with self.subTest(host=loop):
                self.assertFalse(pf.is_non_loopback_bind(loop))
        for exposed in ("0.0.0.0", "*", "::", "[::]", "100.64.1.2", "192.168.1.20", "10.0.0.5"):
            with self.subTest(host=exposed):
                self.assertTrue(pf.is_non_loopback_bind(exposed))

    def test_owner_matching_windows_domain_and_fail_closed(self):
        self.assertTrue(pf.owner_matches_current_user("alice", current_user="alice"))
        self.assertTrue(pf.owner_matches_current_user("WORKSTATION\\Alice", current_user="alice"))
        self.assertFalse(pf.owner_matches_current_user("otheruser", current_user="alice"))
        self.assertFalse(pf.owner_matches_current_user("", current_user="alice"))
        self.assertFalse(pf.owner_matches_current_user("N/A", current_user="alice"))
        self.assertFalse(pf.owner_matches_current_user("alice", current_user=""))

    def test_owner_matching_windows_userdomain_and_posix_uid(self):
        with mock.patch.object(pf.os, "name", "nt"), \
             mock.patch.dict(pf.os.environ, {"USERDOMAIN": "MYDOMAIN", "USERNAME": "alice"}, clear=False), \
             mock.patch.object(pf.getpass, "getuser", return_value="alice"):
            self.assertTrue(pf.owner_matches_current_user("MYDOMAIN\\Alice", current_user=None))
            self.assertTrue(pf.owner_matches_current_user("mydomain\\alice", current_user=None))
            self.assertFalse(pf.owner_matches_current_user("OTHERDOMAIN\\alice", current_user=None))

        with mock.patch.object(pf.os, "getuid", return_value=1001, create=True):
            self.assertTrue(pf.owner_matches_current_user("abcdefg+", current_user=None, owner_uid=1001))
            self.assertFalse(pf.owner_matches_current_user("abcdefg+", current_user=None, owner_uid=1002))

    def test_redact_command_line_secrets(self):
        raw = (
            "/usr/local/bin/llama-server --api-key my-live-secret "
            "--token=abc123 --AUTH-TOKEN \"my auth secret\" "
            "--password 'p@ss word' --secret=topsec --bearer-token btok99 "
            "--header \"Authorization: Bearer header-tok-123\" "
            "--invite pw1_liveInviteToken_9876"
        )
        redacted = pf.redact_command_line(raw)
        for leak in (
            "my-live-secret",
            "abc123",
            "my auth secret",
            "p@ss word",
            "topsec",
            "btok99",
            "header-tok-123",
            "pw1_liveInviteToken_9876",
        ):
            self.assertNotIn(leak, redacted)
        self.assertIn("--api-key [REDACTED]", redacted)
        self.assertIn("--token=[REDACTED]", redacted)
        self.assertIn("--AUTH-TOKEN [REDACTED]", redacted)
        self.assertIn("--password [REDACTED]", redacted)
        self.assertIn("--secret=[REDACTED]", redacted)
        self.assertIn("--bearer-token [REDACTED]", redacted)
        self.assertIn("Bearer [REDACTED]", redacted)
        self.assertIn("[REDACTED_PW1]", redacted)
        # Idempotent on already-redacted command lines.
        self.assertEqual(pf.redact_command_line(redacted), redacted)

        # Direct ListenerInfo.to_dict() also redacts even if constructed raw.
        li = _make_listener(command_line="llama-server --api-key my-live-secret --token=abc123 pw1_secretinvite")
        payload = li.to_dict()
        self.assertNotIn("my-live-secret", payload["command_line"])
        self.assertNotIn("abc123", payload["command_line"])
        self.assertNotIn("pw1_secretinvite", payload["command_line"])
        msg = pf.format_conflict_error([_make_conflict(listeners=[li])], transport="packwire")
        self.assertNotIn("my-live-secret", msg)
        self.assertNotIn("abc123", msg)
        self.assertNotIn("pw1_secretinvite", msg)


class TestParsersAndInspection(unittest.TestCase):
    def test_parse_lsof_tcp_and_udp(self):
        lsof_tcp = (
            "p4321\n"
            "cllama-server\n"
            "u501\n"
            "n100.64.1.2:8086\n"
            "n127.0.0.1:8086\n"
        )
        rows = pf.parse_lsof_output(lsof_tcp, "tcp", 8086)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["pid"], 4321)
        self.assertEqual(rows[0]["bind_host"], "100.64.1.2")
        self.assertEqual(rows[1]["bind_host"], "127.0.0.1")

        lsof_udp = "p7777\ncpackwire\nLalice\nn*:9443\n"
        urows = pf.parse_lsof_output(lsof_udp, "udp", 9443)
        self.assertEqual(len(urows), 1)
        self.assertEqual(urows[0]["pid"], 7777)
        self.assertEqual(urows[0]["owner"], "alice")
        self.assertEqual(urows[0]["bind_host"], "*")

        # Unbound n*:* records must be excluded.
        unbound = "p8888\ncpackwire\nLalice\nn*:*\nn127.0.0.1:8086\n"
        frows = pf.parse_lsof_output(unbound, "tcp", 8086)
        self.assertEqual(len(frows), 1)
        self.assertEqual(frows[0]["bind_host"], "127.0.0.1")

    def test_parse_ss_output(self):
        ss_out = (
            "State   Recv-Q  Send-Q  Local Address:Port   Peer Address:Port  Process\n"
            "LISTEN  0       128     100.64.2.5:8086      0.0.0.0:*          "
            'users:(("llama-server",pid=5555,fd=4))\n'
            "LISTEN  0       128     [::1]:9000           [::]:*             "
            'users:(("other",pid=1111,fd=3))\n'
        )
        rows = pf.parse_ss_output(ss_out, "tcp", 8086)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pid"], 5555)
        self.assertEqual(rows[0]["process_name"], "llama-server")
        self.assertEqual(rows[0]["bind_host"], "100.64.2.5")

    def test_parse_netstat_windows_tcp_and_udp(self):
        ns_tcp = (
            "Active Connections\n"
            "  Proto  Local Address          Foreign Address        State           PID\n"
            "  TCP    0.0.0.0:8086           0.0.0.0:0              LISTENING       2468\n"
            "  TCP    127.0.0.1:8086         127.0.0.1:54321        ESTABLISHED     2468\n"
            "  TCP    [::]:8086              [::]:0                 LISTENING       2468\n"
        )
        rows = pf.parse_netstat_output(ns_tcp, "tcp", 8086)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["bind_host"], "0.0.0.0")
        self.assertEqual(rows[1]["bind_host"], "::")
        self.assertEqual(rows[0]["pid"], 2468)

        ns_udp = "  UDP    0.0.0.0:9443           *:*                                    1357\n"
        urows = pf.parse_netstat_output(ns_udp, "udp", 9443)
        self.assertEqual(len(urows), 1)
        self.assertEqual(urows[0]["pid"], 1357)
        self.assertEqual(urows[0]["bind_host"], "0.0.0.0")

    def test_inspect_lsof_with_ps_enrichment_darwin(self):
        seen_ps_argv = []

        def fake_runner(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            if argv[0] == "lsof":
                return _completed("p4321\ncllama-server\nu501\nn100.64.1.9:8086\n")
            if argv[0] == "ps":
                seen_ps_argv.append(list(argv))
                return _completed(
                    "501 alice /Applications/My App/llama-server "
                    "--host 100.64.1.9 --port 8086 --api-key my-live-secret "
                    "--token=abc123 pw1_live_invite\n"
                )
            return _completed(returncode=1)

        listeners = pf.inspect_port_listeners(
            "tcp",
            8086,
            platform_name="darwin",
            which_fn=lambda tool: f"/usr/sbin/{tool}" if tool == "lsof" else None,
            runner=fake_runner,
        )
        self.assertEqual(len(listeners), 1)
        self.assertEqual(seen_ps_argv, [["ps", "-p", "4321", "-o", "uid=,user=,args="]])
        li = listeners[0]
        self.assertEqual(li.pid, 4321)
        self.assertEqual(li.owner, "alice")
        self.assertEqual(li.owner_uid, 501)
        self.assertEqual(li.process_name, "llama-server")
        self.assertTrue(li.is_known_server)
        self.assertTrue(li.is_tailscale_or_lan_exposed)
        self.assertNotIn("my-live-secret", li.command_line)
        self.assertNotIn("abc123", li.command_line)
        self.assertNotIn("pw1_live_invite", li.command_line)
        self.assertIn("--api-key [REDACTED]", li.command_line)
        self.assertIn("--token=[REDACTED]", li.command_line)
        self.assertIn("[REDACTED_PW1]", li.command_line)

    def test_inspect_windows_netstat_with_tasklist_enrichment(self):
        seen_netstat_argv = []

        def fake_runner(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            if argv[0] == "netstat":
                seen_netstat_argv.append(list(argv))
                return _completed(
                    "  TCP    100.64.3.4:8086        0.0.0.0:0              LISTENING       8888\n"
                    "  TCP    [::]:8086              [::]:0                 LISTENING       8888\n"
                    "  TCP    [::1]:8086             [::]:0                 LISTENING       8888\n"
                    "  UDP    [::]:9443              *:*                                    9999\n"
                )
            if argv[0] == "tasklist" and "/V" in argv:
                if "PID eq 8888" in argv:
                    return _completed(
                        '"llama-server.exe","8888","Console","1","120,000 K","Running","HOST\\alice","0:01:02","N/A"\n'
                    )
                if "PID eq 9999" in argv:
                    return _completed(
                        '"packwire.exe","9999","Console","1","45,000 K","Running","HOST\\alice","0:00:10","N/A"\n'
                    )
            return _completed(returncode=1)

        tcp_listeners = pf.inspect_port_listeners(
            "tcp",
            8086,
            platform_name="nt",
            which_fn=lambda tool: "C:\\Windows\\System32\\netstat.exe" if tool == "netstat" else None,
            runner=fake_runner,
        )
        self.assertEqual(seen_netstat_argv[0], ["netstat", "-ano"])
        self.assertEqual([li.bind_host for li in tcp_listeners], ["100.64.3.4", "::", "::1"])
        li = tcp_listeners[0]
        self.assertEqual(li.pid, 8888)
        self.assertEqual(li.process_name, "llama-server.exe")
        self.assertEqual(li.owner, "HOST\\alice")
        self.assertTrue(li.is_known_server)
        self.assertTrue(li.is_tailscale_or_lan_exposed)
        self.assertTrue(tcp_listeners[1].is_tailscale_or_lan_exposed)
        self.assertFalse(tcp_listeners[2].is_tailscale_or_lan_exposed)

        udp_listeners = pf.inspect_port_listeners(
            "udp",
            9443,
            platform_name="nt",
            which_fn=lambda tool: "C:\\Windows\\System32\\netstat.exe" if tool == "netstat" else None,
            runner=fake_runner,
        )
        self.assertEqual(seen_netstat_argv[1], ["netstat", "-ano"])
        self.assertEqual(len(udp_listeners), 1)
        self.assertEqual(udp_listeners[0].bind_host, "::")
        self.assertEqual(udp_listeners[0].pid, 9999)
        self.assertEqual(udp_listeners[0].process_name, "packwire.exe")

    def test_parse_tasklist_csv_locale_guard(self):
        # Localized "no tasks" output with no numeric PID column must return ("", "").
        self.assertEqual(pf._parse_tasklist_csv("INFO: No tasks are running."), ("", ""))
        self.assertEqual(pf._parse_tasklist_csv("Information : aucune tache en cours."), ("", ""))
        self.assertEqual(
            pf._parse_tasklist_csv('"Es werden keine Aufgaben ausgefuehrt.","n/a"'),
            ("", ""),
        )
        self.assertEqual(
            pf._parse_tasklist_csv('"llama-server.exe","1234","Console","1","100 K","Running","HOST\\alice","0:00:01","N/A"'),
            ("llama-server.exe", "HOST\\alice"),
        )

    def test_inspect_linux_ss_fallback_and_missing_tools(self):
        def fake_runner(argv, **kwargs):
            if argv[0] == "ss":
                return _completed(
                    'State Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n'
                    'UNCONN 0 0 0.0.0.0:9443 0.0.0.0:* users:(("packwire",pid=9001,fd=7))\n'
                )
            if argv[0] == "ps":
                return _completed("1000 alice /usr/local/bin/packwire serve\n")
            return _completed(returncode=1)

        listeners = pf.inspect_port_listeners(
            "udp",
            9443,
            platform_name="linux",
            which_fn=lambda tool: "/sbin/ss" if tool == "ss" else None,
            runner=fake_runner,
        )
        self.assertEqual(len(listeners), 1)
        self.assertEqual(listeners[0].pid, 9001)
        self.assertEqual(listeners[0].owner_uid, 1000)
        self.assertTrue(listeners[0].is_known_server)

        # When lsof is present but returns no rows (e.g. non-root), fall back to ss.
        calls = []

        def fake_lsof_empty_then_ss(argv, **kwargs):
            calls.append(argv[0])
            if argv[0] == "lsof":
                return _completed("", returncode=0)
            if argv[0] == "ss":
                return _completed(
                    "State Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
                    "LISTEN 0 128 0.0.0.0:8086 0.0.0.0:*\n"
                )
            return _completed(returncode=1)

        fb_listeners = pf.inspect_port_listeners(
            "tcp",
            8086,
            platform_name="linux",
            which_fn=lambda tool: f"/usr/bin/{tool}" if tool in ("lsof", "ss") else None,
            runner=fake_lsof_empty_then_ss,
        )
        self.assertEqual(calls, ["lsof", "ss"])
        self.assertEqual(len(fb_listeners), 1)
        self.assertIsNone(fb_listeners[0].pid)
        self.assertEqual(fb_listeners[0].bind_host, "0.0.0.0")
        self.assertTrue(fb_listeners[0].is_tailscale_or_lan_exposed)

        empty = pf.inspect_port_listeners(
            "tcp", 8086, platform_name="linux", which_fn=lambda _t: None
        )
        self.assertEqual(empty, [])


class TestProbingAndPreflight(unittest.TestCase):
    def test_probe_udp_eaddrinuse_and_10048(self):
        fake_sock = mock.MagicMock()
        fake_sock.bind.side_effect = OSError(errno.EADDRINUSE, "in use")
        with mock.patch.object(pf.socket, "socket", return_value=fake_sock):
            self.assertTrue(pf.probe_udp_port_in_use("0.0.0.0", 9443))
        fake_sock.close.assert_called_once()

        fake_sock_win = mock.MagicMock()
        win_err = OSError(10048, "in use")
        win_err.winerror = 10048
        fake_sock_win.bind.side_effect = win_err
        with mock.patch.object(pf.socket, "socket", return_value=fake_sock_win):
            self.assertTrue(pf.probe_udp_port_in_use("0.0.0.0", 9443))

        fake_sock_eacces = mock.MagicMock()
        win_eacces = OSError(10013, "access denied")
        win_eacces.winerror = 10013
        fake_sock_eacces.bind.side_effect = win_eacces
        with mock.patch.object(pf.socket, "socket", return_value=fake_sock_eacces):
            self.assertTrue(pf.probe_udp_port_in_use("0.0.0.0", 9443))

    def test_preflight_detects_loopback_tailscale_and_udp(self):
        probed_tcp = []

        def fake_tcp(host, port):
            probed_tcp.append((host, port))
            return host == "100.64.1.9" and port == 8086

        def fake_udp(host, port):
            return host == "0.0.0.0" and port == 9443

        def fake_inspect(proto, port):
            if proto == "tcp" and port == 8086:
                return [_make_listener(bind_host="100.64.1.9", pid=4242)]
            if proto == "udp" and port == 9443:
                return [
                    _make_listener(
                        protocol="udp",
                        port=9443,
                        bind_host="0.0.0.0",
                        pid=5151,
                        process_name="packwire",
                        command_line="packwire serve",
                    )
                ]
            return []

        conflicts = pf.check_ports_preflight(
            tcp_ports=[8086],
            udp_ports=[("0.0.0.0", 9443)],
            tailscale_ip="100.64.1.9",
            tcp_probe=fake_tcp,
            udp_probe=fake_udp,
            listener_inspector=fake_inspect,
            platform_name="darwin",
        )
        self.assertEqual(probed_tcp, [("127.0.0.1", 8086), ("100.64.1.9", 8086)])
        self.assertEqual(len(conflicts), 2)
        self.assertTrue(conflicts[0].tailscale_exposed)
        self.assertEqual(conflicts[0].stop_commands, ["kill 4242"])
        self.assertEqual(conflicts[1].stop_commands, ["kill 5151"])

        msg = pf.format_conflict_error(conflicts, transport="packwire")
        self.assertIn("4242", msg)
        self.assertIn("100.64.1.9:8086", msg)
        self.assertIn("Tailscale/LAN", msg)
        self.assertIn("kill 4242", msg)
        self.assertIn("kill 5151", msg)
        self.assertIn("--replace-existing", msg)

    def test_windows_stop_command_formatting(self):
        c = _make_conflict(
            listeners=[_make_listener(pid=7001, bind_host="0.0.0.0", process_name="llama-server.exe")],
            tailscale_exposed=True,
            platform_name="nt",
        )
        self.assertEqual(c.stop_commands, ["Stop-Process -Id 7001"])
        msg = pf.format_conflict_error([c], transport="http")
        self.assertIn("Stop-Process -Id 7001", msg)
        self.assertIn("--replace-existing", msg)

    def test_unknown_pid_conflict_still_reported(self):
        conflicts = pf.check_ports_preflight(
            tcp_ports=[8086],
            tailscale_ip="100.64.1.9",
            tcp_probe=lambda host, port: host == "100.64.1.9",
            listener_inspector=lambda _p, _port: [],
            platform_name="linux",
        )
        self.assertEqual(len(conflicts), 1)
        self.assertTrue(conflicts[0].tailscale_exposed)
        self.assertIn("PID could not be identified", conflicts[0].summary)


class TestReplaceExistingSafety(unittest.TestCase):
    def test_allows_current_user_known_servers(self):
        known_cases = [
            ("llama-server", "llama-server --port 8086"),
            ("Python", "python3 -m mlx_lm.server --port 8086"),
            ("packwire", "packwire serve"),
            ("python3", "python3 /srv/scripts/compute-server.py --port 8086"),
        ]
        for idx, (pname, cmdline) in enumerate(known_cases, start=1000):
            with self.subTest(pname=pname):
                killed = []
                alive_calls = {"n": 0}

                def fake_alive(pid):
                    alive_calls["n"] += 1
                    return alive_calls["n"] == 1

                c = _make_conflict(
                    listeners=[_make_listener(pid=idx, process_name=pname, command_line=cmdline, owner="alice")]
                )
                stopped = pf.replace_existing_listeners(
                    [c],
                    current_user="alice",
                    self_pid=99999,
                    parent_pid=99998,
                    kill_fn=killed.append,
                    pid_alive_fn=fake_alive,
                    recheck_fn=lambda _orig: [],
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(killed, [idx])
                self.assertEqual(len(stopped), 1)
                self.assertEqual(stopped[0]["pid"], idx)

    def test_refuses_unrelated_process_sends_zero_signals(self):
        for pname, cmdline in [
            ("sshd", "sshd: alice"),
            ("postgres", "postgres -D /data"),
            ("python3", "python3 my_app.py"),
        ]:
            with self.subTest(pname=pname):
                killed = []
                c = _make_conflict(
                    listeners=[_make_listener(pid=2222, process_name=pname, command_line=cmdline, owner="alice")]
                )
                with self.assertRaises(pf.PortPreflightError):
                    pf.replace_existing_listeners(
                        [c],
                        current_user="alice",
                        self_pid=99999,
                        parent_pid=99998,
                        kill_fn=killed.append,
                    )
                self.assertEqual(killed, [])

    def test_refuses_other_user_unknown_owner_missing_pid_and_self_pid(self):
        bad_listeners = [
            _make_listener(pid=3333, owner="otheruser"),
            _make_listener(pid=3334, owner=""),
            _make_listener(pid=None, owner="alice"),
            _make_listener(pid=os.getpid(), owner="alice"),
        ]
        for li in bad_listeners:
            with self.subTest(pid=li.pid, owner=li.owner):
                killed = []
                c = _make_conflict(listeners=[li])
                with self.assertRaises(pf.PortPreflightError):
                    pf.replace_existing_listeners(
                        [c],
                        current_user="alice",
                        kill_fn=killed.append,
                    )
                self.assertEqual(killed, [])

        # Also refuse empty listener list (probe hit, PID unidentifiable).
        killed = []
        with self.assertRaises(pf.PortPreflightError):
            pf.replace_existing_listeners(
                [_make_conflict(listeners=[])],
                current_user="alice",
                kill_fn=killed.append,
            )
        self.assertEqual(killed, [])

    def test_timeout_if_process_ignores_sigterm(self):
        clock = {"t": 0.0}

        def now():
            val = clock["t"]
            clock["t"] += 1.0
            return val

        killed = []
        c = _make_conflict(listeners=[_make_listener(pid=4444, owner="alice")])
        with self.assertRaises(pf.PortPreflightError):
            pf.replace_existing_listeners(
                [c],
                current_user="alice",
                self_pid=99999,
                parent_pid=99998,
                wait_timeout_s=2.0,
                kill_fn=killed.append,
                pid_alive_fn=lambda _p: True,
                sleep_fn=lambda _s: None,
                time_fn=now,
            )
        self.assertEqual(killed, [4444])

    def test_windows_default_kill_graceful_and_force_fallback(self):
        # Case 1: graceful taskkill returns 0 -> no /F fallback.
        graceful_calls = []

        def fake_graceful_ok(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            graceful_calls.append(list(argv))
            return _completed(returncode=0)

        pf._default_kill_graceful(
            5555, plat="nt", runner=fake_graceful_ok, pid_alive_fn=lambda _p: True
        )
        self.assertEqual(graceful_calls, [["taskkill", "/PID", "5555", "/T"]])

        # Case 2: console server rejects non-/F taskkill and is still alive -> /F fallback.
        fallback_calls = []

        def fake_console_reject(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            fallback_calls.append(list(argv))
            if "/F" in argv:
                return _completed(returncode=0)
            return _completed(
                stderr="ERROR: The process can only be terminated forcefully.",
                returncode=1,
            )

        pf._default_kill_graceful(
            6666, plat="nt", runner=fake_console_reject, pid_alive_fn=lambda _p: True
        )
        self.assertEqual(
            fallback_calls,
            [
                ["taskkill", "/PID", "6666", "/T"],
                ["taskkill", "/PID", "6666", "/T", "/F"],
            ],
        )

        # Case 3: non-zero graceful exit but PID already gone -> no /F fallback.
        gone_calls = []

        def fake_gone(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            gone_calls.append(list(argv))
            return _completed(returncode=128)

        pf._default_kill_graceful(
            7777, plat="nt", runner=fake_gone, pid_alive_fn=lambda _p: False
        )
        self.assertEqual(gone_calls, [["taskkill", "/PID", "7777", "/T"]])


class TestServerIntegration(unittest.TestCase):
    def _run_pw(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pw.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_packwire_serve_fails_fast_with_zero_spawns_on_conflict(self):
        conflict = _make_conflict(
            listeners=[_make_listener(pid=4242, bind_host="100.64.1.9", owner="alice")],
            tailscale_exposed=True,
        )
        with tempfile.TemporaryDirectory() as td:
            fake_bin = pathlib.Path(td) / "packwire"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
                 mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.1.9"), \
                 mock.patch.object(pw._preflight, "check_ports_preflight", return_value=[conflict]), \
                 mock.patch.object(pw.subprocess, "Popen") as popen_mock:
                code, _, err = self._run_pw(["serve"])
        self.assertEqual(code, pw.EXIT_CONFIG_ERROR)
        popen_mock.assert_not_called()
        self.assertIn("4242", err)
        self.assertIn("Tailscale/LAN", err)
        self.assertIn("--replace-existing", err)

    def test_packwire_serve_replace_existing_stops_then_launches(self):
        conflict = _make_conflict(
            listeners=[_make_listener(pid=4242, bind_host="127.0.0.1", owner="alice")]
        )
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = 0

        with tempfile.TemporaryDirectory() as td:
            fake_bin = pathlib.Path(td) / "packwire"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
                 mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value=None), \
                 mock.patch.object(pw._preflight, "check_ports_preflight", return_value=[conflict]), \
                 mock.patch.object(
                     pw._preflight,
                     "replace_existing_listeners",
                     return_value=[{"pid": 4242, "process_name": "llama-server", "ports": ["TCP/8086"]}],
                 ) as rep_mock, \
                 mock.patch.object(pw.subprocess, "Popen", return_value=fake_proc) as popen_mock:
                code, _, err = self._run_pw(["serve", "--replace-existing"])
        self.assertEqual(code, 0)
        rep_mock.assert_called_once()
        self.assertEqual(popen_mock.call_count, 2)
        self.assertIn("stopped existing llama-server (PID 4242)", err)

    def test_packwire_serve_bench_only_skips_tcp_check_but_checks_udp(self):
        seen_calls = []

        def fake_preflight(*, tcp_ports=(), udp_ports=(), tailscale_ip=None, **kwargs):
            seen_calls.append((list(tcp_ports), list(udp_ports)))
            return []

        with mock.patch.object(pw, "find_packwire_bin", return_value=pathlib.Path("/bin/packwire")), \
             mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.1.9"), \
             mock.patch.object(pw._preflight, "check_ports_preflight", side_effect=fake_preflight):
            code, out, _ = self._run_pw(
                ["serve", "--bench-only", "--quic-bind", "100.64.1.9:9444", "--dry-run", "--json"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(seen_calls, [([], [("100.64.1.9", 9444)])])
        payload = json.loads(out)
        self.assertEqual(payload["preflight_conflicts"], [])
        self.assertFalse(payload["replace_existing"])

    def test_packwire_serve_dry_run_json_redacts_listener_secrets(self):
        li = _make_listener(
            pid=4242,
            bind_host="100.64.1.9",
            command_line=(
                "llama-server --port 8086 --api-key my-live-secret "
                "--token=abc123 pw1_supersecretinvite"
            ),
        )
        conflict = _make_conflict(listeners=[li], tailscale_exposed=True)
        with mock.patch.object(pw, "find_packwire_bin", return_value=pathlib.Path("/bin/packwire")), \
             mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.1.9"), \
             mock.patch.object(pw._preflight, "check_ports_preflight", return_value=[conflict]):
            code, out, err = self._run_pw(["serve", "--dry-run", "--json"])
        self.assertEqual(code, 0)
        for leak in ("my-live-secret", "abc123", "pw1_supersecretinvite"):
            self.assertNotIn(leak, out)
            self.assertNotIn(leak, err)
        payload = json.loads(out)
        cmd = payload["preflight_conflicts"][0]["listeners"][0]["command_line"]
        self.assertIn("--api-key [REDACTED]", cmd)
        self.assertIn("--token=[REDACTED]", cmd)
        self.assertIn("[REDACTED_PW1]", cmd)

    def test_compute_server_fails_fast_and_replaces_existing(self):
        conflict = _make_conflict(
            listeners=[_make_listener(pid=6060, bind_host="100.64.1.9", owner="alice")],
            tailscale_exposed=True,
        )
        fake_cfg = {
            "engine": "llama-cpp",
            "model": "test.gguf",
            "host": "127.0.0.1",
            "port": 8086,
            "max_slots": 2,
            "ctx": 8192,
            "memory_gb": None,
            "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
            "auth_set": False,
            "auth_source": None,
            "auth_fingerprint": None,
            "caffeinate": False,
            "env_overrides": {},
            "display_cmd": ["llama-server"],
            "exec_cmd": ["llama-server"],
            "bin_name": "llama-server",
            "loaded_from_config": False,
            "warnings": [],
        }

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cs.shutil, "which", return_value="/usr/local/bin/llama-server"), \
             mock.patch.object(cs._ln, "detect_tailscale_ipv4", return_value="100.64.1.9"), \
             mock.patch.object(cs._preflight, "check_ports_preflight", return_value=[conflict]), \
             mock.patch.object(cs.subprocess, "run") as run_mock, \
             redirect_stdout(out), redirect_stderr(err):
            rc = cs.main(["--port", "8086"], config_resolver=lambda _a: fake_cfg)
        self.assertEqual(rc, cs.EXIT_ERROR)
        run_mock.assert_not_called()
        self.assertIn("6060", err.getvalue())
        self.assertIn("--replace-existing", err.getvalue())

        out2, err2 = io.StringIO(), io.StringIO()
        with mock.patch.object(cs.shutil, "which", return_value="/usr/local/bin/llama-server"), \
             mock.patch.object(cs._ln, "detect_tailscale_ipv4", return_value="100.64.1.9"), \
             mock.patch.object(cs._preflight, "check_ports_preflight", return_value=[conflict]), \
             mock.patch.object(
                 cs._preflight,
                 "replace_existing_listeners",
                 return_value=[{"pid": 6060, "process_name": "llama-server", "ports": ["TCP/8086"]}],
             ) as rep_mock, \
             mock.patch.object(cs.subprocess, "run", return_value=_completed(returncode=0)) as run_mock2, \
             redirect_stdout(out2), redirect_stderr(err2):
            rc2 = cs.main(["--port", "8086", "--replace-existing"], config_resolver=lambda _a: fake_cfg)
        self.assertEqual(rc2, 0)
        rep_mock.assert_called_once()
        run_mock2.assert_called_once()


if __name__ == "__main__":
    unittest.main()
