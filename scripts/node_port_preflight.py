#!/usr/bin/env python3
"""node_port_preflight.py — Port collision & legacy listener preflight (stdlib only).

Shared helper for ``scripts/packwire_node.py`` and ``scripts/compute-server.py``
(Bead wp-1j5.19). Detects existing inference or PackWire listeners before a
server binds TCP 8086 (or configured upstream/serve port) or UDP 9443, warns
explicitly when an older listener is still exposed on Tailscale/LAN, prints
exact platform stop commands, and implements a fail-closed ``--replace-existing``
helper that only gracefully terminates current-user-owned known servers.

All subprocess calls use explicit argv lists with ``shell=False``.
"""

from __future__ import annotations

import csv
import errno
import getpass
import io
import ipaddress
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


class PortPreflightError(RuntimeError):
    """Raised when --replace-existing refuses to kill a process or a port stays busy."""


@dataclass(frozen=True)
class ListenerInfo:
    protocol: str
    port: int
    bind_host: str
    pid: Optional[int]
    process_name: str
    command_line: str
    owner: str
    is_known_server: bool
    is_tailscale_or_lan_exposed: bool
    owner_uid: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["command_line"] = redact_command_line(self.command_line)
        return data


@dataclass(frozen=True)
class PreflightConflict:
    protocol: str
    port: int
    probed_hosts: List[str]
    listeners: List[ListenerInfo]
    summary: str
    tailscale_exposed: bool
    stop_commands: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "protocol": self.protocol,
            "port": self.port,
            "probed_hosts": list(self.probed_hosts),
            "listeners": [li.to_dict() for li in self.listeners],
            "summary": self.summary,
            "tailscale_exposed": self.tailscale_exposed,
            "stop_commands": list(self.stop_commands),
        }


# Exact normalized executable / script basenames and Python module tokens.
_KNOWN_BINARY_NAMES = frozenset(
    {
        "llama-server",
        "llama_server",
        "packwire",
        "packwired",
        "vllm",
        "basalt",
        "mlx-lm",
        "mlx_lm.server",
    }
)
_KNOWN_SCRIPT_NAMES = frozenset(
    {
        "compute-server.py",
        "m4-lan-server.py",
    }
)
_KNOWN_PYTHON_MODULES = frozenset(
    {
        "mlx_lm",
        "mlx_lm.server",
        "mlx-lm",
        "vllm",
    }
)
_PYTHON_BASENAMES = frozenset(
    {
        "python",
        "python3",
        "pypy",
        "pypy3",
    }
)
_WRAPPER_BASENAMES = frozenset({"caffeinate", "env", "nohup", "nice", "sudo"})
_SS_PROCESS_RE = re.compile(r'\("([^"]+)",pid=(\d+)')
_VERSIONED_PYTHON_RE = re.compile(r"^python3(?:\.\d+)?$")
_REDACT_FLAG_EQ_RE = re.compile(
    r'(?i)(?<![\w-])(--(?:api-key|auth-token|bearer-token|token|password|secret)=)'
    r'(?:"[^"]*"|\'[^\']*\'|[^\s"\']+)'
)
_REDACT_FLAG_SP_RE = re.compile(
    r'(?i)(?<![\w-])(--(?:api-key|auth-token|bearer-token|token|password|secret)\s+)'
    r'(?:"[^"]*"|\'[^\']*\'|[^\s"\']+)'
)
_REDACT_BEARER_RE = re.compile(
    r'(?i)\b(Bearer\s+)(?:"[^"]*"|\'[^\']*\'|[^\s"\']+)'
)
_REDACT_PW1_RE = re.compile(r"\bpw1_[A-Za-z0-9._~+/=-]+")


def redact_command_line(command_line: str) -> str:
    """Redact sensitive CLI flag values, Bearer tokens, and pw1_ invite tokens."""
    text = command_line or ""
    if not text:
        return ""
    text = _REDACT_FLAG_EQ_RE.sub(r"\1[REDACTED]", text)
    text = _REDACT_FLAG_SP_RE.sub(r"\1[REDACTED]", text)
    text = _REDACT_BEARER_RE.sub(r"\1[REDACTED]", text)
    text = _REDACT_PW1_RE.sub("[REDACTED_PW1]", text)
    return text


def _normalize_platform(platform_name: Optional[str]) -> str:
    raw = (platform_name if platform_name is not None else sys.platform).strip().lower()
    if raw in ("nt", "win32", "windows", "cygwin"):
        return "nt"
    if raw == "darwin":
        return "darwin"
    if raw.startswith("linux"):
        return "linux"
    return "posix"


def _basename_lower(token: str) -> str:
    cleaned = token.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    # Split on both POSIX and Windows separators so tests are cross-platform.
    parts = re.split(r"[\\/]", cleaned)
    return parts[-1].lower()


def _strip_exe_suffix(name: str) -> str:
    return name[:-4] if name.endswith(".exe") else name


def _is_python_exe(basename_no_exe: str) -> bool:
    return basename_no_exe in _PYTHON_BASENAMES or bool(_VERSIONED_PYTHON_RE.match(basename_no_exe))


def _tokenize_cmdline(command_line: str) -> List[str]:
    text = (command_line or "").strip()
    if not text:
        return []
    try:
        raw_tokens = shlex.split(text, posix=False)
    except ValueError:
        raw_tokens = text.split()
    tokens: List[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            tokens.append(tok[1:-1])
        else:
            tokens.append(tok)
    return tokens


def _is_known_module(module_token: str) -> bool:
    mod = module_token.strip().lower()
    if mod in _KNOWN_PYTHON_MODULES:
        return True
    if mod.startswith("mlx_lm.") or mod.startswith("vllm."):
        return True
    return False


def _is_known_from_tokens(tokens: Sequence[str]) -> bool:
    idx = 0
    n = len(tokens)
    # Skip wrapper prefixes (caffeinate -i -s ..., env KEY=VAL ..., nohup ...).
    while idx < n:
        base = _strip_exe_suffix(_basename_lower(tokens[idx]))
        if not base:
            idx += 1
            continue
        if base in _WRAPPER_BASENAMES:
            idx += 1
            while idx < n:
                tok = tokens[idx]
                if base == "env" and "=" in tok and not tok.startswith("-"):
                    idx += 1
                    continue
                if tok.startswith("-"):
                    # Skip flags like -i, -s, -w <pid>, -n <prio>.
                    idx += 1
                    if base in ("caffeinate", "nice") and tok in ("-w", "-t", "-n") and idx < n:
                        idx += 1
                    continue
                break
            continue
        break

    if idx >= n:
        return False

    exe_base = _basename_lower(tokens[idx])
    exe_no_exe = _strip_exe_suffix(exe_base)

    if exe_no_exe in _KNOWN_BINARY_NAMES or exe_base in _KNOWN_SCRIPT_NAMES:
        return True

    if _is_python_exe(exe_no_exe):
        # Inspect explicit script path or -m module token only (never -c code strings).
        j = idx + 1
        while j < n:
            tok = tokens[j]
            if tok == "-c" or tok.startswith("-c"):
                return False
            if tok == "-m":
                if j + 1 < n and _is_known_module(tokens[j + 1]):
                    return True
                return False
            if tok.startswith("-m") and len(tok) > 2:
                return _is_known_module(tok[2:])
            if tok in ("-W", "-X"):
                j += 2
                continue
            if tok.startswith("-"):
                j += 1
                continue
            script_base = _basename_lower(tok)
            script_no_exe = _strip_exe_suffix(script_base)
            return script_base in _KNOWN_SCRIPT_NAMES or script_no_exe in _KNOWN_BINARY_NAMES
    return False


def is_known_inference_server(process_name: str, command_line: str) -> bool:
    """Return True iff process_name or command_line explicitly names a known server."""
    pname_base = _basename_lower(process_name or "")
    pname_no_exe = _strip_exe_suffix(pname_base)
    if pname_no_exe in _KNOWN_BINARY_NAMES or pname_base in _KNOWN_SCRIPT_NAMES:
        return True
    tokens = _tokenize_cmdline(command_line or "")
    if tokens:
        return _is_known_from_tokens(tokens)
    return False


def _clean_host(bind_host: str) -> str:
    host = (bind_host or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if "%" in host:
        host = host.split("%", 1)[0]
    return host.strip()


def is_non_loopback_bind(bind_host: str) -> bool:
    """Return True if bind_host exposes a port beyond loopback."""
    host = _clean_host(bind_host)
    if not host:
        return False
    low = host.lower()
    if low == "localhost":
        return False
    if low in ("*", "0.0.0.0", "::", "::0"):
        return True
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        return True
    if ip.is_loopback:
        return False
    return True


def _split_host_port(endpoint: str) -> Tuple[str, Optional[int]]:
    raw = (endpoint or "").strip()
    if not raw:
        return "", None
    # Strip remote peer suffix if present (e.g. "127.0.0.1:8086->100.64.0.2:54321").
    if "->" in raw:
        raw = raw.split("->", 1)[0].strip()
    if raw.startswith("[") and "]:" in raw:
        host_part, port_part = raw[1:].rsplit("]:", 1)
    elif ":" in raw:
        host_part, port_part = raw.rsplit(":", 1)
    else:
        return _clean_host(raw), None
    try:
        port_val = int(port_part)
    except ValueError:
        port_val = None
    return _clean_host(host_part), port_val


def probe_tcp_port(host: str, port: int, timeout: float = 0.4) -> bool:
    """Return True if a TCP listener accepts a connection on (host, port)."""
    clean = _clean_host(host)
    if not clean:
        return False
    try:
        with socket.create_connection((clean, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def probe_udp_port_in_use(host: str, port: int) -> bool:
    """Non-mutating UDP bind check without SO_REUSEADDR/SO_REUSEPORT."""
    clean = _clean_host(host)
    if not clean:
        clean = "127.0.0.1"
    family = socket.AF_INET6 if ":" in clean else socket.AF_INET
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM)
        sock.bind((clean, int(port)))
        return False
    except OSError as exc:
        win_err = getattr(exc, "winerror", None)
        if exc.errno == errno.EADDRINUSE or win_err in (10048, 10013):
            return True
        if exc.errno in (10048, 10013):
            return True
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def parse_lsof_output(output: str, protocol: str, port: int) -> List[Dict[str, Any]]:
    """Parse ``lsof -nP -iTCP:<port> -sTCP:LISTEN -F pcun`` (or UDP) output."""
    proto = protocol.lower().strip()
    target_port = int(port)
    rows: List[Dict[str, Any]] = []
    seen = set()

    cur_pid: Optional[int] = None
    cur_comm = ""
    cur_owner = ""

    for raw_line in (output or "").splitlines():
        if not raw_line:
            continue
        tag, val = raw_line[0], raw_line[1:]
        if tag == "p":
            try:
                cur_pid = int(val.strip())
            except ValueError:
                cur_pid = None
            cur_comm = ""
            cur_owner = ""
        elif tag == "c":
            cur_comm = val.strip()
        elif tag == "L":
            cur_owner = val.strip()
        elif tag == "u":
            if not cur_owner:
                cur_owner = val.strip()
        elif tag == "n":
            bind_host, parsed_port = _split_host_port(val)
            if parsed_port != target_port:
                continue
            key = (cur_pid, bind_host, target_port)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "protocol": proto,
                    "port": target_port,
                    "bind_host": bind_host or "*",
                    "pid": cur_pid,
                    "process_name": cur_comm,
                    "owner": cur_owner,
                }
            )
    return rows


def parse_ss_output(output: str, protocol: str, port: int) -> List[Dict[str, Any]]:
    """Parse ``ss -ltnp`` / ``ss -lunp`` output."""
    proto = protocol.lower().strip()
    target_port = int(port)
    rows: List[Dict[str, Any]] = []
    seen = set()

    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("state ") or low.startswith("netid "):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        # Handle optional leading Netid column (tcp/udp).
        local_idx = 4 if parts[0].lower() in ("tcp", "udp", "tcp6", "udp6") else 3
        if local_idx >= len(parts):
            continue
        local_addr = parts[local_idx]
        bind_host, parsed_port = _split_host_port(local_addr)
        if parsed_port != target_port:
            continue
        rest = " ".join(parts[local_idx + 2 :]) if len(parts) > local_idx + 2 else ""
        matches = _SS_PROCESS_RE.findall(rest)
        if not matches:
            key = (None, bind_host or "*", target_port)
            if key not in seen:
                seen.add(key)
                rows.append(
                    {
                        "protocol": proto,
                        "port": target_port,
                        "bind_host": bind_host or "*",
                        "pid": None,
                        "process_name": "",
                        "owner": "",
                    }
                )
            continue
        for proc_name, pid_str in matches:
            try:
                pid_val = int(pid_str)
            except ValueError:
                pid_val = None
            key = (pid_val, bind_host or "*", target_port)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "protocol": proto,
                    "port": target_port,
                    "bind_host": bind_host or "*",
                    "pid": pid_val,
                    "process_name": proc_name,
                    "owner": "",
                }
            )
    return rows


def parse_netstat_output(output: str, protocol: str, port: int) -> List[Dict[str, Any]]:
    """Parse Windows ``netstat -ano`` output for the given protocol and port."""
    proto = protocol.lower().strip()
    target_port = int(port)
    rows: List[Dict[str, Any]] = []
    seen = set()

    for raw_line in (output or "").splitlines():
        parts = raw_line.strip().split()
        if len(parts) < 4:
            continue
        row_proto = parts[0].lower()
        if row_proto != proto:
            continue
        if proto == "tcp":
            if len(parts) < 5 or parts[3].upper() != "LISTENING":
                continue
            pid_str = parts[4]
        else:
            pid_str = parts[3]
        bind_host, parsed_port = _split_host_port(parts[1])
        if parsed_port != target_port:
            continue
        try:
            pid_val = int(pid_str)
        except ValueError:
            pid_val = None
        if pid_val is not None and pid_val <= 0:
            pid_val = None
        key = (pid_val, bind_host or "*", target_port)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "protocol": proto,
                "port": target_port,
                "bind_host": bind_host or "*",
                "pid": pid_val,
                "process_name": "",
                "owner": "",
            }
        )
    return rows


def _run_cmd(
    argv: Sequence[str],
    *,
    runner: Callable[..., Any] = subprocess.run,
    timeout: float = 4.0,
) -> Optional[subprocess.CompletedProcess]:
    try:
        return runner(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _basename_preserve_case(token: str) -> str:
    cleaned = token.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    parts = re.split(r"[\\/]", cleaned)
    return parts[-1]


def _enrich_posix_pid(
    pid: int,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> Tuple[str, str, str, Optional[int]]:
    proc = _run_cmd(["ps", "-p", str(pid), "-o", "uid=,user=,args="], runner=runner, timeout=3.0)
    if proc is None or proc.returncode != 0:
        return "", "", "", None
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        return "", "", "", None
    parts = lines[0].strip().split(None, 2)
    owner_uid: Optional[int] = None
    if len(parts) >= 1 and parts[0].isdigit():
        owner_uid = int(parts[0])
    owner = parts[1] if len(parts) >= 2 else (parts[0] if owner_uid is not None else "")
    args = parts[2] if len(parts) >= 3 else ""
    tokens = _tokenize_cmdline(args)
    comm = _basename_preserve_case(tokens[0]) if tokens else ""
    return owner, comm, args, owner_uid


def _parse_tasklist_csv(output: str) -> Tuple[str, str]:
    """Parse ``tasklist /V /FI "PID eq <pid>" /FO CSV /NH`` -> (image, owner)."""
    text = (output or "").strip()
    if not text or text.lower().startswith("info:"):
        return "", ""
    reader = csv.reader(io.StringIO(text))
    for row in reader:
        if len(row) < 2 or not row[1].strip().isdigit():
            continue
        image = row[0].strip()
        owner = row[6].strip() if len(row) >= 7 else ""
        if owner.upper() == "N/A":
            owner = ""
        return image, owner
    return "", ""


def _enrich_windows_pid(
    pid: int,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> Tuple[str, str, str, Optional[int]]:
    image = ""
    owner = ""
    verbose = _run_cmd(
        ["tasklist", "/V", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        runner=runner,
        timeout=4.0,
    )
    if verbose is not None and verbose.returncode == 0:
        image, owner = _parse_tasklist_csv(verbose.stdout or "")
    if not image:
        basic = _run_cmd(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            runner=runner,
            timeout=3.0,
        )
        if basic is not None and basic.returncode == 0:
            image, _ = _parse_tasklist_csv(basic.stdout or "")
    return owner, image, "", None


def _rows_to_listeners(
    rows: Sequence[Dict[str, Any]],
    *,
    plat: str,
    runner: Callable[..., Any] = subprocess.run,
) -> List[ListenerInfo]:
    enrich_cache: Dict[int, Tuple[str, str, str, Optional[int]]] = {}
    listeners: List[ListenerInfo] = []
    for row in rows:
        pid = row.get("pid")
        owner = str(row.get("owner") or "").strip()
        owner_uid: Optional[int] = None
        proc_name = str(row.get("process_name") or "").strip()
        cmdline = ""
        if isinstance(pid, int) and pid > 0:
            if pid not in enrich_cache:
                if plat == "nt":
                    enrich_cache[pid] = _enrich_windows_pid(pid, runner=runner)
                else:
                    enrich_cache[pid] = _enrich_posix_pid(pid, runner=runner)
            e_owner, e_name, e_cmd, e_uid = enrich_cache[pid]
            if e_owner:
                owner = e_owner
            if e_uid is not None:
                owner_uid = e_uid
            if not proc_name and e_name:
                proc_name = e_name
            cmdline = e_cmd
        bind_host = str(row.get("bind_host") or "*")
        is_known = is_known_inference_server(proc_name, cmdline)
        safe_cmdline = redact_command_line(cmdline)
        listeners.append(
            ListenerInfo(
                protocol=str(row["protocol"]),
                port=int(row["port"]),
                bind_host=bind_host,
                pid=pid if isinstance(pid, int) and pid > 0 else None,
                process_name=proc_name,
                command_line=safe_cmdline,
                owner=owner,
                is_known_server=is_known,
                is_tailscale_or_lan_exposed=is_non_loopback_bind(bind_host),
                owner_uid=owner_uid,
            )
        )
    return listeners


def inspect_port_listeners(
    protocol: str,
    port: int,
    *,
    platform_name: Optional[str] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
) -> List[ListenerInfo]:
    """Inspect OS listening socket table for (protocol, port) without failing."""
    proto = protocol.lower().strip()
    if proto not in ("tcp", "udp"):
        return []
    target_port = int(port)
    plat = _normalize_platform(platform_name)
    rows: List[Dict[str, Any]] = []

    if plat == "nt":
        if which_fn("netstat"):
            proc = _run_cmd(
                ["netstat", "-ano"],
                runner=runner,
                timeout=4.0,
            )
            if proc is not None and proc.returncode == 0:
                rows = parse_netstat_output(proc.stdout or "", proto, target_port)
    else:
        if which_fn("lsof"):
            argv = (
                ["lsof", "-nP", f"-iTCP:{target_port}", "-sTCP:LISTEN", "-F", "pcun"]
                if proto == "tcp"
                else ["lsof", "-nP", f"-iUDP:{target_port}", "-F", "pcun"]
            )
            proc = _run_cmd(argv, runner=runner, timeout=4.0)
            if proc is not None and proc.returncode == 0:
                rows = parse_lsof_output(proc.stdout or "", proto, target_port)
        if not rows and which_fn("ss"):
            flag = "-ltnp" if proto == "tcp" else "-lunp"
            proc = _run_cmd(["ss", flag], runner=runner, timeout=4.0)
            if proc is not None and proc.returncode == 0:
                rows = parse_ss_output(proc.stdout or "", proto, target_port)

    return _rows_to_listeners(rows, plat=plat, runner=runner)


def _stop_commands_for_conflict(
    protocol: str,
    port: int,
    listeners: Sequence[ListenerInfo],
    *,
    platform_name: Optional[str] = None,
) -> List[str]:
    plat = _normalize_platform(platform_name)
    pids: List[int] = []
    for li in listeners:
        if li.pid is not None and li.pid > 0 and li.pid not in pids:
            pids.append(li.pid)
    if pids:
        if plat == "nt":
            return [f"Stop-Process -Id {pid}" for pid in pids]
        return [f"kill {pid}" for pid in pids]
    proto_upper = protocol.upper()
    if plat == "nt":
        cmdlet = "Get-NetTCPConnection -LocalPort" if proto_upper == "TCP" else "Get-NetUDPEndpoint -LocalPort"
        return [f"{cmdlet} {port}  # find OwningProcess, then Stop-Process -Id <pid>"]
    lsof_arg = f"-iTCP:{port} -sTCP:LISTEN" if proto_upper == "TCP" else f"-iUDP:{port}"
    return [f"lsof -nP {lsof_arg}  # find PID, then kill <pid>"]


def _summarize_conflict(
    protocol: str,
    port: int,
    listeners: Sequence[ListenerInfo],
    *,
    tailscale_exposed: bool,
    tailscale_ip: Optional[str],
) -> str:
    proto_upper = protocol.upper()
    if listeners:
        parts: List[str] = []
        for li in listeners:
            name = li.process_name or "unknown"
            pid_txt = f"PID {li.pid}" if li.pid is not None else "PID unknown"
            kind = "known server" if li.is_known_server else "process"
            parts.append(f"{kind} {name} ({pid_txt}) bound to {li.bind_host}:{port}")
        base = f"{proto_upper} port {port} is already in use by " + "; ".join(parts)
    else:
        base = f"{proto_upper} port {port} is already in use (owning PID could not be identified)"
    if tailscale_exposed:
        if any(li.is_tailscale_or_lan_exposed for li in listeners):
            exposed_addrs = sorted(
                {f"{li.bind_host}:{port}" for li in listeners if li.is_tailscale_or_lan_exposed}
            )
            base += f" — WARNING: still exposed on Tailscale/LAN ({', '.join(exposed_addrs)})"
        elif tailscale_ip:
            base += f" — WARNING: reachable on Tailscale/LAN ({tailscale_ip}:{port})"
        else:
            base += " — WARNING: exposed on Tailscale/LAN"
    return base


def check_ports_preflight(
    *,
    tcp_ports: Sequence[int] = (),
    udp_ports: Sequence[Tuple[str, int]] = (),
    tailscale_ip: Optional[str] = None,
    tcp_probe: Optional[Callable[[str, int], bool]] = None,
    udp_probe: Optional[Callable[[str, int], bool]] = None,
    listener_inspector: Optional[Callable[[str, int], List[ListenerInfo]]] = None,
    platform_name: Optional[str] = None,
) -> List[PreflightConflict]:
    """Check TCP and UDP ports for existing listeners before launching a server."""
    do_tcp_probe = tcp_probe or probe_tcp_port
    do_udp_probe = udp_probe or probe_udp_port_in_use
    do_inspect = listener_inspector or (
        lambda proto, port: inspect_port_listeners(proto, port, platform_name=platform_name)
    )

    ts_ip = _clean_host(tailscale_ip) if tailscale_ip else ""
    if ts_ip and not is_non_loopback_bind(ts_ip):
        ts_ip = ""

    conflicts: List[PreflightConflict] = []
    seen_tcp = set()
    for raw_port in tcp_ports:
        port = int(raw_port)
        if port in seen_tcp:
            continue
        seen_tcp.add(port)

        probed_hosts = ["127.0.0.1"]
        if ts_ip and ts_ip not in probed_hosts:
            probed_hosts.append(ts_ip)

        any_hit = False
        ts_hit = False
        for host in probed_hosts:
            if do_tcp_probe(host, port):
                any_hit = True
                if ts_ip and host == ts_ip:
                    ts_hit = True

        listeners = list(do_inspect("tcp", port))
        if not any_hit and not listeners:
            continue

        tailscale_exposed = ts_hit or any(li.is_tailscale_or_lan_exposed for li in listeners)
        stop_cmds = _stop_commands_for_conflict("tcp", port, listeners, platform_name=platform_name)
        summary = _summarize_conflict(
            "tcp",
            port,
            listeners,
            tailscale_exposed=tailscale_exposed,
            tailscale_ip=ts_ip or None,
        )
        conflicts.append(
            PreflightConflict(
                protocol="tcp",
                port=port,
                probed_hosts=probed_hosts,
                listeners=listeners,
                summary=summary,
                tailscale_exposed=tailscale_exposed,
                stop_commands=stop_cmds,
            )
        )

    seen_udp = set()
    for raw_host, raw_port in udp_ports:
        quic_host = _clean_host(raw_host) or "0.0.0.0"
        port = int(raw_port)
        if (quic_host, port) in seen_udp:
            continue
        seen_udp.add((quic_host, port))

        udp_hit = bool(do_udp_probe(quic_host, port))
        listeners = list(do_inspect("udp", port))
        if not udp_hit and not listeners:
            continue

        tailscale_exposed = any(li.is_tailscale_or_lan_exposed for li in listeners) or (
            udp_hit and is_non_loopback_bind(quic_host)
        )
        stop_cmds = _stop_commands_for_conflict("udp", port, listeners, platform_name=platform_name)
        summary = _summarize_conflict(
            "udp",
            port,
            listeners,
            tailscale_exposed=tailscale_exposed,
            tailscale_ip=ts_ip or None,
        )
        conflicts.append(
            PreflightConflict(
                protocol="udp",
                port=port,
                probed_hosts=[quic_host],
                listeners=listeners,
                summary=summary,
                tailscale_exposed=tailscale_exposed,
                stop_commands=stop_cmds,
            )
        )

    return conflicts


def format_conflict_error(
    conflicts: Sequence[PreflightConflict],
    *,
    transport: str = "packwire",
) -> str:
    """Render an actionable, human-readable error message for port conflicts."""
    lines = [
        f"cannot start {transport} server: {len(conflicts)} port conflict(s) detected before launch:"
    ]
    all_stop_cmds: List[str] = []
    any_exposed = False
    for conflict in conflicts:
        lines.append(f"  - {conflict.summary}")
        if conflict.tailscale_exposed:
            any_exposed = True
        for cmd in conflict.stop_commands:
            if cmd not in all_stop_cmds:
                all_stop_cmds.append(cmd)
    if any_exposed:
        lines.append(
            "  WARNING: An older HTTP or network listener appears to still be exposed on "
            "Tailscale/LAN. Stop it before switching transports or serving."
        )
    if all_stop_cmds:
        lines.append("  Stop the existing listener(s) with:")
        for cmd in all_stop_cmds:
            lines.append(f"    {cmd}")
    lines.append(
        "  Or re-run with --replace-existing to safely stop your own known "
        "inference/PackWire server(s) before starting."
    )
    return "\n".join(lines)


def _normalize_username(name: str) -> str:
    raw = (name or "").strip()
    if not raw or raw.upper() == "N/A":
        return ""
    if "\\" in raw:
        raw = raw.rsplit("\\", 1)[-1]
    return raw.strip().lower()


def _resolve_current_user(current_user: Optional[str]) -> str:
    if current_user is not None:
        return _normalize_username(current_user)
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    return _normalize_username(user)


def owner_matches_current_user(
    owner: str,
    current_user: Optional[str] = None,
    *,
    owner_uid: Optional[int] = None,
) -> bool:
    """Return True iff owner is non-empty and matches current_user (fail closed)."""
    if current_user is None and owner_uid is not None and hasattr(os, "getuid"):
        try:
            return int(owner_uid) == int(os.getuid())
        except (OSError, ValueError):
            return False
    raw_owner = (owner or "").strip()
    if not raw_owner or raw_owner.upper() == "N/A":
        return False
    if raw_owner.isdigit() and current_user is None and hasattr(os, "getuid"):
        try:
            return int(raw_owner) == int(os.getuid())
        except (OSError, ValueError):
            return False
    if current_user is None and os.name == "nt" and "\\" in raw_owner:
        owner_domain, _ = raw_owner.rsplit("\\", 1)
        env_domain = (os.environ.get("USERDOMAIN") or "").strip()
        if env_domain and owner_domain.strip().lower() != env_domain.lower():
            return False
    norm_owner = _normalize_username(raw_owner)
    norm_current = _resolve_current_user(current_user)
    if not norm_owner or not norm_current:
        return False
    return norm_owner == norm_current


def _default_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = _run_cmd(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            timeout=3.0,
        )
        if proc is None or proc.returncode != 0:
            return False
        image, _ = _parse_tasklist_csv(proc.stdout or "")
        return bool(image)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _default_kill_graceful(
    pid: int,
    *,
    plat: str,
    runner: Callable[..., Any] = subprocess.run,
    pid_alive_fn: Optional[Callable[[int], bool]] = None,
) -> None:
    if plat == "nt":
        proc = _run_cmd(["taskkill", "/PID", str(pid), "/T"], runner=runner, timeout=5.0)
        if proc is not None and proc.returncode == 0:
            return
        # Console processes on Windows (llama-server.exe, packwire.exe, basalt.exe,
        # python.exe) reject non-/F taskkill ("can only be terminated forcefully").
        # Re-check that the PID is still alive before falling back to /F.
        check_alive = pid_alive_fn or _default_pid_alive
        if check_alive(pid):
            _run_cmd(["taskkill", "/PID", str(pid), "/T", "/F"], runner=runner, timeout=5.0)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return


def replace_existing_listeners(
    conflicts: Sequence[PreflightConflict],
    *,
    current_user: Optional[str] = None,
    wait_timeout_s: float = 5.0,
    poll_interval_s: float = 0.1,
    platform_name: Optional[str] = None,
    self_pid: Optional[int] = None,
    parent_pid: Optional[int] = None,
    kill_fn: Optional[Callable[[int], None]] = None,
    pid_alive_fn: Optional[Callable[[int], bool]] = None,
    recheck_fn: Optional[Callable[[Sequence[PreflightConflict]], List[PreflightConflict]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.monotonic,
) -> List[Dict[str, Any]]:
    """Fail-closed graceful replacement of verified current-user-owned known servers.

    Validates EVERY conflict and EVERY listener BEFORE sending any signal.
    """
    if not conflicts:
        return []

    plat = _normalize_platform(platform_name)
    my_pid = os.getpid() if self_pid is None else int(self_pid)
    my_ppid = os.getppid() if parent_pid is None else int(parent_pid)
    norm_current = _resolve_current_user(current_user)

    targets: Dict[int, Dict[str, Any]] = {}
    for conflict in conflicts:
        if not conflict.listeners:
            raise PortPreflightError(
                f"refusing --replace-existing on {conflict.protocol.upper()}/{conflict.port}: "
                "owning PID could not be identified."
            )
        for li in conflict.listeners:
            port_label = f"{li.protocol.upper()}/{li.port}"
            if li.pid is None or li.pid <= 0:
                raise PortPreflightError(
                    f"refusing --replace-existing on {port_label}: "
                    f"listener '{li.process_name or 'unknown'}' has no identified PID."
                )
            if li.pid in (my_pid, my_ppid):
                raise PortPreflightError(
                    f"refusing --replace-existing on {port_label}: "
                    f"PID {li.pid} is the current or parent process."
                )
            if not li.is_known_server:
                raise PortPreflightError(
                    f"refusing --replace-existing on {port_label}: "
                    f"PID {li.pid} ({li.process_name or 'unknown'}) is not a recognized "
                    "inference or PackWire server."
                )
            if not owner_matches_current_user(li.owner, current_user, owner_uid=li.owner_uid):
                owner_desc = li.owner.strip() or "<unknown>"
                raise PortPreflightError(
                    f"refusing --replace-existing on {port_label}: "
                    f"PID {li.pid} ({li.process_name or 'unknown'}) is owned by "
                    f"'{owner_desc}', not current user '{norm_current or '<unknown>'}'."
                )
            entry = targets.setdefault(
                li.pid,
                {
                    "pid": li.pid,
                    "process_name": li.process_name,
                    "owner": li.owner,
                    "ports": [],
                },
            )
            if port_label not in entry["ports"]:
                entry["ports"].append(port_label)

    do_alive = pid_alive_fn or _default_pid_alive
    do_kill = kill_fn or (
        lambda pid: _default_kill_graceful(pid, plat=plat, pid_alive_fn=do_alive)
    )

    def _default_recheck(orig: Sequence[PreflightConflict]) -> List[PreflightConflict]:
        tcp_ports = [c.port for c in orig if c.protocol == "tcp"]
        udp_ports = [(c.probed_hosts[0] if c.probed_hosts else "0.0.0.0", c.port) for c in orig if c.protocol == "udp"]
        ts_ip = None
        for c in orig:
            if c.protocol == "tcp":
                for host in c.probed_hosts:
                    if is_non_loopback_bind(host):
                        ts_ip = host
                        break
            if ts_ip:
                break
        return check_ports_preflight(
            tcp_ports=tcp_ports,
            udp_ports=udp_ports,
            tailscale_ip=ts_ip,
            platform_name=platform_name,
        )

    do_recheck = recheck_fn or _default_recheck

    for pid in targets:
        do_kill(pid)

    deadline = time_fn() + max(0.0, float(wait_timeout_s))
    while True:
        alive_pids = [pid for pid in targets if do_alive(pid)]
        if not alive_pids:
            remaining = list(do_recheck(conflicts))
            if not remaining:
                return list(targets.values())
        if time_fn() >= deadline:
            if alive_pids:
                raise PortPreflightError(
                    f"--replace-existing timed out waiting for PID(s) "
                    f"{', '.join(str(p) for p in alive_pids)} to exit."
                )
            remaining = list(do_recheck(conflicts))
            if remaining:
                busy = ", ".join(f"{c.protocol.upper()}/{c.port}" for c in remaining)
                raise PortPreflightError(
                    f"--replace-existing stopped PID(s) but port(s) remain occupied: {busy}."
                )
            return list(targets.values())
        sleep_fn(poll_interval_s)
