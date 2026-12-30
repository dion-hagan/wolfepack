#!/usr/bin/env python3
"""packwire_node.py — 1-command PackWire QUIC compute node lifecycle engine.

Pure Python stdlib (zero external dependencies). Orchestrates the 5-step
PackWire lifecycle behind ``howl node packwire``:

  setup    Install/build packwire (optional), run init + doctor, optional Taildrop invite
  pair     Import pw1_ invite (inline, file, or Taildrop), send back, register remote-nodes.json
  serve    Co-launch loopback-only compute-server.py + packwire serve (or --bench-only)
  connect  Attach local loopback HTTP shim to a paired PackWire QUIC peer
  bench    Run probe, bench-phase0, lan-node-probe.py, and bench-lan-vs-5090.py

All subprocess calls use explicit argv lists with ``shell=False``. Upstream
inference servers and local HTTP shims fail closed on non-loopback hosts.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent


def _load_lan_node_module():
    path = SCRIPT_DIR / "lan-node.py"
    spec = importlib.util.spec_from_file_location("lan_node_shared_pw", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_preflight_module():
    path = SCRIPT_DIR / "node_port_preflight.py"
    spec = importlib.util.spec_from_file_location("node_port_preflight_shared_pw", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_ln = _load_lan_node_module()
_preflight = _load_preflight_module()

EXIT_OK = _ln.EXIT_OK
EXIT_ERROR = _ln.EXIT_ERROR
EXIT_CONFIG_ERROR = _ln.EXIT_CONFIG_ERROR

DEFAULT_QUIC_PORT = 9443
DEFAULT_UPSTREAM_HOST = "127.0.0.1"
DEFAULT_UPSTREAM_PORT = 8086
DEFAULT_SHIM_HOST = "127.0.0.1"
DEFAULT_SHIM_PORT = 8088
DEFAULT_REGISTRY_NODE_ID = "packwire-lan"
DEFAULT_LABEL = "PackWire QUIC Compute Node"
DEFAULT_TIER = "t0"
VALID_TIERS = ("t0", "t1", "t2", "t3")
DEFAULT_REPO_SLUG = "dion-hagan/packwire"
DEFAULT_REPO_URL = "https://github.com/dion-hagan/packwire.git"
RUSTUP_INIT_URL = "https://sh.rustup.rs"
MAX_INVITE_FILE_BYTES = 64 * 1024
SHUTDOWN_TIMEOUT_SEC = 5.0
SUBPROCESS_TIMEOUT_SEC = 30
BUILD_TIMEOUT_SEC = 900

NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MODEL_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
PW_TOKEN_RE = re.compile(r"^pw1_[A-Za-z0-9_=-]{8,4096}$")
PW_TOKEN_SEARCH_RE = re.compile(
    r"(?<![A-Za-z0-9_=-])(pw1_[A-Za-z0-9_=-]{8,4096})(?![A-Za-z0-9_=-])"
)


def sibling_repo_dir() -> pathlib.Path:
    return SCRIPT_DIR.parent.parent / "packwire"


def default_repo_dir() -> pathlib.Path:
    return pathlib.Path.home() / "code" / "packwire"


def resolve_remote_nodes_path() -> pathlib.Path:
    """Resolve remote-nodes.json honoring WOLFEPACK_REMOTE_NODES_PATH and WOLFEPACK_HOME."""
    override = os.environ.get("WOLFEPACK_REMOTE_NODES_PATH", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return _ln.get_remote_nodes_path()


def _format_cmd(argv: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(part)) for part in argv)


def _emit(payload: Dict[str, Any], as_json: bool, lines: Sequence[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        for line in lines:
            print(line)


# ---------------------------------------------------------------------------
# Validation helpers (fail-closed)
# ---------------------------------------------------------------------------


def validate_node_id(node_id: str) -> str:
    cleaned = (node_id or "").strip().lower()
    if not cleaned or cleaned.startswith("-") or not NODE_ID_RE.match(cleaned):
        raise _ln.LanNodeError(
            f"invalid node_id '{node_id}' (must match ^[a-z0-9][a-z0-9._-]{{0,63}}$)"
        )
    return cleaned


def derive_default_node_id() -> str:
    raw = ""
    try:
        raw = platform.node() or ""
    except OSError:
        raw = ""
    if not raw:
        try:
            raw = socket.gethostname() or ""
        except OSError:
            raw = ""
    if not raw:
        raw = platform.system() or "packwire-node"
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw.strip().lower())
    slug = slug.strip("-._")[:64].strip("-._")
    if not slug or not NODE_ID_RE.match(slug):
        return "packwire-node"
    return slug


def validate_loopback_host(host: str, *, context: str = "host") -> str:
    validated = _ln.validate_host(host)
    if not _ln._is_loopback_host(validated):
        raise _ln.LanNodeError(
            f"refusing non-loopback {context} '{host}'. "
            "PackWire mode requires loopback (127.0.0.1, localhost, or ::1)."
        )
    return validated


def format_host_port(host: str, port: int) -> str:
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if ":" in bare:
        return f"[{bare}]:{port}"
    return f"{bare}:{port}"


def parse_host_port(
    addr: str,
    *,
    require_loopback: bool = False,
    context: str = "address",
) -> Tuple[str, int]:
    raw = (addr or "").strip()
    if not raw or any(ch in raw for ch in (" ", "\t", "\r", "\n", "/", "\\", "@", "?", "#")):
        raise _ln.LanNodeError(f"invalid {context} '{addr}' (expected host:port)")

    host_part = ""
    port_part = ""
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0 or end + 1 >= len(raw) or raw[end + 1] != ":":
            raise _ln.LanNodeError(f"invalid IPv6 {context} '{addr}' (expected [host]:port)")
        host_part = raw[1:end]
        port_part = raw[end + 2 :]
    else:
        if raw.count(":") != 1:
            raise _ln.LanNodeError(f"invalid {context} '{addr}' (expected host:port)")
        host_part, port_part = raw.rsplit(":", 1)

    if not host_part or not port_part:
        raise _ln.LanNodeError(f"invalid {context} '{addr}' (expected host:port)")

    if require_loopback:
        host = validate_loopback_host(host_part, context=context)
    else:
        host = _ln.validate_host(host_part)

    try:
        port_int = int(port_part)
    except ValueError as exc:
        raise _ln.LanNodeError(f"invalid port in {context} '{addr}'") from exc
    port = _ln.validate_port(port_int)
    return host, port


def validate_tier(tier: str) -> str:
    cleaned = (tier or "").strip().lower()
    if cleaned not in VALID_TIERS:
        raise _ln.LanNodeError(
            f"invalid --tier '{tier}' (expected one of: {', '.join(VALID_TIERS)})"
        )
    return cleaned


def validate_invite_token(token: str) -> str:
    cleaned = (token or "").strip()
    if not PW_TOKEN_RE.match(cleaned):
        raise _ln.LanNodeError(
            "invalid PackWire invite token (expected pw1_<base64url/token>)"
        )
    return cleaned


def validate_shim_url(url: str) -> str:
    normalized = _ln.validate_url(url)
    parsed = urllib.parse.urlsplit(normalized)
    host = parsed.hostname or ""
    validate_loopback_host(host, context="shim-url")
    return normalized


def validate_local_url(url: str) -> str:
    return _ln.validate_url(url)


def validate_model_arg(model: str) -> str:
    if MODEL_CTRL_RE.search(model or ""):
        raise _ln.LanNodeError(
            "invalid --model (must not contain control characters)"
        )
    cleaned = (model or "").strip()
    if not cleaned:
        raise _ln.LanNodeError("invalid --model (must not be empty)")
    if cleaned.startswith("-"):
        raise _ln.LanNodeError(
            f"invalid --model '{model}' (must not start with '-')"
        )
    return cleaned


def validate_slots_spec(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise _ln.LanNodeError("--slots must not be empty (expected e.g. '1,2')")
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        raise _ln.LanNodeError("--slots must contain at least one integer")
    validated: List[str] = []
    for part in parts:
        try:
            n = int(part)
        except ValueError as exc:
            raise _ln.LanNodeError(f"invalid --slots entry '{part}'") from exc
        if n < 1 or n > _ln.MAX_SLOTS_CEILING:
            raise _ln.LanNodeError(
                f"invalid --slots entry '{n}' (expected 1..{_ln.MAX_SLOTS_CEILING})"
            )
        validated.append(str(n))
    return ",".join(validated)


# ---------------------------------------------------------------------------
# Binary, cargo & repo helpers
# ---------------------------------------------------------------------------


def find_packwire_bin(repo_dir: Optional[pathlib.Path] = None) -> Optional[pathlib.Path]:
    exe_name = "packwire.exe" if os.name == "nt" else "packwire"
    names = (exe_name,) if exe_name == "packwire" else (exe_name, "packwire")
    candidates: List[pathlib.Path] = []

    env_bin = os.environ.get("PACKWIRE_BIN", "").strip()
    if env_bin:
        candidates.append(pathlib.Path(env_bin).expanduser())
    which_bin = shutil.which("packwire")
    if which_bin:
        candidates.append(pathlib.Path(which_bin))

    repo_dirs: List[pathlib.Path] = []
    if repo_dir is not None:
        repo_dirs.append(repo_dir)
    repo_dirs.append(sibling_repo_dir())
    repo_dirs.append(default_repo_dir())

    for rdir in repo_dirs:
        for name in names:
            candidates.append(rdir / "target" / "release" / name)

    seen = set()
    for candidate in candidates:
        try:
            key = os.path.normcase(str(candidate.resolve(strict=False)))
        except OSError:
            key = os.path.normcase(str(candidate))
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return candidate
    return None


def find_cargo_bin() -> Optional[str]:
    which_cargo = shutil.which("cargo")
    if which_cargo:
        return which_cargo
    exe_name = "cargo.exe" if os.name == "nt" else "cargo"
    candidate = pathlib.Path.home() / ".cargo" / "bin" / exe_name
    if candidate.is_file():
        return str(candidate)
    return None


def _cargo_env() -> Dict[str, str]:
    env = os.environ.copy()
    cargo_bin_dir = pathlib.Path.home() / ".cargo" / "bin"
    if cargo_bin_dir.is_dir():
        existing_path = env.get("PATH", "")
        env["PATH"] = (
            f"{cargo_bin_dir}{os.pathsep}{existing_path}"
            if existing_path
            else str(cargo_bin_dir)
        )
    return env


def _install_rust_unix() -> None:
    if os.name == "nt":
        raise _ln.LanNodeError(
            "cargo not found. Install Rust via `winget install Rustlang.Rustup` "
            "or https://rustup.rs and re-run."
        )
    try:
        with urllib.request.urlopen(RUSTUP_INIT_URL, timeout=60) as resp:
            data = resp.read()
    except OSError as exc:
        raise _ln.LanNodeError(f"failed to download rustup: {exc}") from exc

    fd, tmp_name = tempfile.mkstemp(prefix="packwire-rustup-", suffix=".sh")
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        try:
            os.chmod(tmp_path, 0o700)
        except OSError:
            pass
        proc = subprocess.run(
            ["sh", str(tmp_path), "-y"],
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=BUILD_TIMEOUT_SEC,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise _ln.LanNodeError(
                f"rustup installation failed: {err or f'exit {proc.returncode}'}"
            )
    except OSError as exc:
        raise _ln.LanNodeError(f"failed to execute rustup: {exc}") from exc
    finally:
        _ln.secure_unlink(tmp_path)


def _run_checked(
    argv: Sequence[str],
    *,
    cwd: Optional[pathlib.Path] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: int = SUBPROCESS_TIMEOUT_SEC,
    label: str = "",
) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        prefix = f"{label}: " if label else ""
        raise _ln.LanNodeError(f"{prefix}command failed ({argv[0]}): {exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        prefix = f"{label}: " if label else ""
        raise _ln.LanNodeError(
            f"{prefix}command exited {proc.returncode}: {err or _format_cmd(argv)}"
        )
    return proc


# ---------------------------------------------------------------------------
# Invite envelope & Taildrop helpers
# ---------------------------------------------------------------------------


def extract_invite_from_text(raw_text: str) -> str:
    stripped = (raw_text or "").strip()
    if not stripped:
        raise _ln.LanNodeError("invite payload is empty")
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            raise _ln.LanNodeError("invalid JSON in invite payload") from exc
        if not isinstance(obj, dict):
            raise _ln.LanNodeError("invite JSON must be an object")
        msg_type = obj.get("type")
        if msg_type is not None and str(msg_type) != "packwire-invite":
            raise _ln.LanNodeError(f"unrecognized invite envelope type '{msg_type}'")
        tok = obj.get("invite")
        if tok is None:
            tok = obj.get("token")
        if not isinstance(tok, str):
            raise _ln.LanNodeError("invite envelope is missing string 'invite'/'token' field")
        return validate_invite_token(tok)
    if PW_TOKEN_RE.match(stripped):
        return stripped
    match = PW_TOKEN_SEARCH_RE.search(raw_text)
    if match:
        return validate_invite_token(match.group(1))
    raise _ln.LanNodeError("no valid pw1_ invite token found in payload")


def build_invite_envelope(
    node_id: str, endpoint: Optional[str], invite_token: str
) -> Dict[str, Any]:
    return {
        "type": "packwire-invite",
        "version": 1,
        "node_id": node_id,
        "endpoint": endpoint or "",
        "invite": invite_token,
    }


def _send_invite_via_taildrop(
    peer: str,
    node_id: str,
    endpoint: Optional[str],
    invite_token: str,
) -> None:
    safe_peer = _ln.validate_peer_name(peer)
    safe_node_id = validate_node_id(node_id)
    safe_token = validate_invite_token(invite_token)
    ts_bin = _ln.find_tailscale_bin()
    envelope = json.dumps(
        build_invite_envelope(safe_node_id, endpoint, safe_token), indent=2
    ).encode("utf-8") + b"\n"

    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="packwire-invite-"))
    tmp_path = tmp_dir / f"packwire-invite-{safe_node_id}.json"
    try:
        if os.name != "nt":
            os.chmod(tmp_dir, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(tmp_path), flags, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(envelope)
            fh.flush()
        try:
            _run_checked(
                [ts_bin, "file", "cp", str(tmp_path), f"{safe_peer}:"],
                timeout=SUBPROCESS_TIMEOUT_SEC,
                label="tailscale file cp",
            )
        except _ln.LanNodeError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                raise _ln.LanNodeError(
                    _ln.tailscale_not_found_message(ts_bin)
                ) from exc.__cause__
            raise
    finally:
        _ln.secure_unlink(tmp_path)
        shutil.rmtree(str(tmp_dir), ignore_errors=True)


def _resolve_incoming_invite(invite_arg: Optional[str]) -> Tuple[str, str]:
    if invite_arg is not None and invite_arg.strip():
        raw = invite_arg.strip()
        if raw.startswith("pw1_"):
            return validate_invite_token(raw), "inline"
        path = pathlib.Path(raw)
        if path.is_symlink():
            raise _ln.LanNodeError(f"refusing symlink invite file: {path}")
        if not path.exists() or not path.is_file():
            raise _ln.LanNodeError(f"invite file not found: {path}")
        if path.stat().st_size > MAX_INVITE_FILE_BYTES:
            raise _ln.LanNodeError(
                f"invite file exceeds {MAX_INVITE_FILE_BYTES} bytes limit: {path}"
            )
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _ln.LanNodeError(f"failed to read invite file '{path}': {exc}") from exc
        return extract_invite_from_text(text), f"file:{path}"

    ts_bin = _ln.find_tailscale_bin()
    transient_dir = pathlib.Path(tempfile.mkdtemp(prefix="packwire-taildrop-in-"))
    try:
        if os.name != "nt":
            try:
                os.chmod(transient_dir, 0o700)
            except OSError:
                pass
        try:
            _run_checked(
                [ts_bin, "file", "get", str(transient_dir)],
                timeout=SUBPROCESS_TIMEOUT_SEC,
                label="tailscale file get",
            )
        except _ln.LanNodeError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                raise _ln.LanNodeError(
                    _ln.tailscale_not_found_message(ts_bin)
                ) from exc.__cause__
            raise
        candidates = [
            p
            for p in transient_dir.iterdir()
            if p.is_file() and not p.is_symlink()
        ]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for candidate in candidates:
            try:
                if candidate.stat().st_size > MAX_INVITE_FILE_BYTES:
                    continue
                text = candidate.read_text(encoding="utf-8")
                token = extract_invite_from_text(text)
                return token, f"taildrop:{candidate.name}"
            except (OSError, UnicodeDecodeError, _ln.LanNodeError):
                continue
        raise _ln.LanNodeError(
            "no valid PackWire pw1_ invite found in files received via tailscale file get"
        )
    finally:
        for entry in list(transient_dir.iterdir()) if transient_dir.exists() else []:
            try:
                if entry.is_file() or entry.is_symlink():
                    _ln.secure_unlink(entry)
            except OSError:
                pass
        shutil.rmtree(str(transient_dir), ignore_errors=True)


# ---------------------------------------------------------------------------
# Registry upsert
# ---------------------------------------------------------------------------


def upsert_packwire_remote_node(
    node_id: str,
    shim_port: int,
    reg_path: Optional[pathlib.Path] = None,
) -> pathlib.Path:
    safe_node_id = validate_node_id(node_id)
    safe_port = _ln.validate_port(shim_port)
    target = reg_path or resolve_remote_nodes_path()

    data: Dict[str, Any] = {"version": 1, "nodes": []}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("nodes"), list):
                data = loaded
        except (OSError, ValueError):
            pass

    node_entry: Dict[str, Any] = {
        "node_id": safe_node_id,
        "label": DEFAULT_LABEL,
        "node_class": "lan_compute",
        "location": "local",
        "base_url": f"http://127.0.0.1:{safe_port}",
        "engine": "llama-cpp",
        "api_surfaces": ["openai", "anthropic"],
        "max_slots": 2,
        "context_ceiling": 65536,
        "enabled": True,
    }

    nodes = [n for n in data.get("nodes", []) if isinstance(n, dict)]
    replaced = False
    for idx, existing in enumerate(nodes):
        if existing.get("node_id") == safe_node_id:
            merged = dict(existing)
            preserved_label = existing.get("label")
            merged.update(node_entry)
            if isinstance(preserved_label, str) and preserved_label.strip():
                merged["label"] = preserved_label
            if existing.get("memory_gb") is not None:
                merged["memory_gb"] = existing["memory_gb"]
            if isinstance(existing.get("model_id"), str) and existing["model_id"].strip():
                merged["model_id"] = existing["model_id"]
            nodes[idx] = merged
            replaced = True
            break
    if not replaced:
        nodes.append(node_entry)

    data["version"] = data.get("version", 1)
    data["nodes"] = nodes
    _ln.atomic_write_json(target, data, mode=0o600)
    return target


# ---------------------------------------------------------------------------
# Peer resolution
# ---------------------------------------------------------------------------


def _extract_peers_list(payload: Any) -> List[Dict[str, str]]:
    items: List[Any]
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict) and isinstance(payload.get("peers"), list):
        items = payload["peers"]
    else:
        return []

    normalized: List[Dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        node_id = ""
        for key in ("node_id", "peer_node_id", "id", "name"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                node_id = val.strip()
                break
        endpoint = ""
        for key in ("endpoint", "endpoint_hint", "quic_endpoint", "addr"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                endpoint = val.strip()
                break
        if node_id or endpoint:
            normalized.append({"node_id": node_id, "endpoint": endpoint})
    return normalized


def resolve_paired_peer(
    packwire_bin: str,
    peer_arg: Optional[str],
    peer_node_id_arg: Optional[str],
    peers_override: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """Resolve ``(endpoint, node_id)`` from explicit args or ``packwire pair list --json``."""
    peer_raw = (peer_arg or "").strip()
    node_id_raw = (peer_node_id_arg or "").strip()

    # Fast path: explicit host:port + peer node_id needs no subprocess lookup.
    if peer_raw and ":" in peer_raw and node_id_raw:
        host, port = parse_host_port(peer_raw, require_loopback=False, context="peer")
        return format_host_port(host, port), validate_node_id(node_id_raw)

    if peers_override is not None:
        peers = _extract_peers_list(peers_override)
    else:
        proc = _run_checked(
            [packwire_bin, "pair", "list", "--json"],
            timeout=SUBPROCESS_TIMEOUT_SEC,
            label="packwire pair list",
        )
        try:
            raw_obj = json.loads(proc.stdout or "[]")
        except ValueError as exc:
            raise _ln.LanNodeError("packwire pair list --json returned invalid JSON") from exc
        peers = _extract_peers_list(raw_obj)

    # Case 1: explicit host:port endpoint without node_id
    if peer_raw and ":" in peer_raw:
        host, port = parse_host_port(peer_raw, require_loopback=False, context="peer")
        endpoint = format_host_port(host, port)
        for entry in peers:
            if entry["endpoint"] == endpoint and entry["node_id"]:
                return endpoint, validate_node_id(entry["node_id"])
        raise _ln.LanNodeError(
            f"cannot determine peer node_id for endpoint '{endpoint}'. "
            "Pass --peer-node-id <id> or pair the peer first."
        )

    # Case 2: selector by node_id (via --peer or --peer-node-id)
    target_id = peer_raw or node_id_raw
    if target_id:
        for entry in peers:
            if entry["node_id"].lower() == target_id.lower():
                if not entry["endpoint"]:
                    raise _ln.LanNodeError(
                        f"paired peer '{entry['node_id']}' has no recorded endpoint; "
                        "pass --peer <host:port> --peer-node-id <id>"
                    )
                host, port = parse_host_port(
                    entry["endpoint"], require_loopback=False, context="peer endpoint"
                )
                return format_host_port(host, port), validate_node_id(entry["node_id"])
        known = [p["node_id"] for p in peers if p["node_id"]]
        hint = f" (available: {', '.join(known)})" if known else ""
        raise _ln.LanNodeError(f"paired peer '{target_id}' not found{hint}")

    # Case 3: zero flags — auto-select only if exactly 1 paired peer has endpoint + node_id
    usable = [p for p in peers if p["node_id"] and p["endpoint"]]
    if not usable:
        raise _ln.LanNodeError(
            "no paired peers with an endpoint found. Run `howl node packwire pair <peer>` first."
        )
    if len(usable) > 1:
        ids = ", ".join(p["node_id"] for p in usable)
        raise _ln.LanNodeError(
            f"multiple paired peers found ({ids}); specify --peer <node_id>"
        )
    chosen = usable[0]
    host, port = parse_host_port(
        chosen["endpoint"], require_loopback=False, context="peer endpoint"
    )
    return format_host_port(host, port), validate_node_id(chosen["node_id"])


def _resolve_peer_for_command(
    packwire_bin: Optional[pathlib.Path],
    peer_arg: Optional[str],
    peer_node_id_arg: Optional[str],
    *,
    dry_run: bool,
) -> Tuple[str, str]:
    peer_raw = (peer_arg or "").strip()
    node_id_raw = (peer_node_id_arg or "").strip()
    if dry_run and peer_raw and ":" in peer_raw and node_id_raw:
        return resolve_paired_peer("packwire", peer_raw, node_id_raw)
    if packwire_bin is None:
        raise _ln.LanNodeError(
            "packwire binary not found; run `howl node packwire setup` first"
        )
    return resolve_paired_peer(str(packwire_bin), peer_arg, peer_node_id_arg)


# ---------------------------------------------------------------------------
# Subcommand: setup
# ---------------------------------------------------------------------------


def cmd_setup(args: argparse.Namespace) -> int:
    if args.repo_dir and str(args.repo_dir).strip():
        repo_dir = pathlib.Path(str(args.repo_dir).strip()).expanduser().resolve()
    else:
        sib = sibling_repo_dir()
        repo_dir = (sib if (sib / ".git").exists() else default_repo_dir()).resolve()
    port = _ln.validate_port(args.port)
    up_host, up_port = parse_host_port(
        args.upstream, require_loopback=True, context="upstream"
    )
    upstream = format_host_port(up_host, up_port)
    node_id = validate_node_id(args.node_id) if args.node_id else derive_default_node_id()
    pair_peer = _ln.validate_peer_name(args.pair) if args.pair else None

    warnings: List[str] = []
    ts_ip = _ln.detect_tailscale_ipv4()
    if ts_ip:
        bind_ip = _ln.validate_host(ts_ip)
    else:
        bind_ip = "127.0.0.1"
        warnings.append(
            "Tailscale IPv4 not detected; falling back to 127.0.0.1 for --quic-bind"
        )
    quic_bind = format_host_port(bind_ip, port)

    existing_bin = find_packwire_bin(repo_dir)
    steps: List[Dict[str, Any]] = []
    needs_build = (existing_bin is None) or (not args.skip_build)
    if args.skip_build and existing_bin is None:
        if not args.dry_run:
            raise _ln.LanNodeError(
                "packwire binary not found and --skip-build was specified"
            )
        warnings.append("packwire binary not found; --skip-build would fail in live mode")
        needs_build = False

    cargo: Optional[str] = None
    if needs_build:
        cargo = find_cargo_bin()
        if cargo is None:
            if os.name == "nt":
                steps.append(
                    {
                        "step": "install_rust",
                        "action": "manual_required",
                        "guidance": "winget install Rustlang.Rustup or https://rustup.rs",
                    }
                )
            else:
                steps.append(
                    {
                        "step": "install_rust",
                        "url": RUSTUP_INIT_URL,
                        "command": ["sh", "<temp-rustup-init.sh>", "-y"],
                    }
                )
        if (repo_dir / ".git").exists():
            steps.append(
                {
                    "step": "update_repo",
                    "command": ["git", "-C", str(repo_dir), "pull", "--ff-only"],
                }
            )
        else:
            if shutil.which("gh"):
                clone_cmd = ["gh", "repo", "clone", DEFAULT_REPO_SLUG, str(repo_dir)]
            else:
                clone_cmd = ["git", "clone", DEFAULT_REPO_URL, str(repo_dir)]
            steps.append({"step": "clone_repo", "command": clone_cmd})
        steps.append(
            {
                "step": "build_release",
                "cwd": str(repo_dir),
                "command": ["cargo", "build", "--release"],
            }
        )

    exe_name = "packwire.exe" if os.name == "nt" else "packwire"
    planned_bin = str(existing_bin) if existing_bin else str(repo_dir / "target" / "release" / exe_name)
    init_cmd = [
        planned_bin,
        "init",
        "--node-id",
        node_id,
        "--quic-bind",
        quic_bind,
        "--upstream",
        upstream,
    ]
    doctor_cmd = [planned_bin, "doctor"]
    steps.append({"step": "packwire_init", "command": init_cmd})
    steps.append({"step": "packwire_doctor", "command": doctor_cmd})

    if pair_peer:
        export_cmd = [planned_bin, "pair", "export", "--endpoint", quic_bind]
        steps.append({"step": "packwire_pair_export", "command": export_cmd})
        steps.append(
            {
                "step": "taildrop_send_invite",
                "peer": pair_peer,
                "command": [
                    _ln.find_tailscale_bin(),
                    "file",
                    "cp",
                    f"<temp-0600>/packwire-invite-{node_id}.json",
                    f"{pair_peer}:",
                ],
            }
        )

    if args.dry_run:
        payload = {
            "ok": True,
            "mode": "dry-run",
            "node_id": node_id,
            "quic_bind": quic_bind,
            "upstream": upstream,
            "repo_dir": str(repo_dir),
            "packwire_bin": planned_bin,
            "pair_peer": pair_peer,
            "warnings": warnings,
            "steps": steps,
        }
        lines = [
            f"[packwire-node] setup dry-run node_id={node_id} quic_bind={quic_bind} upstream={upstream}",
        ]
        for warn in warnings:
            lines.append(f"[packwire-node] WARNING: {warn}")
        for entry in steps:
            if "command" in entry:
                lines.append(f"  - {entry['step']}: {_format_cmd(entry['command'])}")
            else:
                lines.append(f"  - {entry['step']}: {entry.get('guidance', '')}")
        _emit(payload, args.json, lines)
        return EXIT_OK

    if needs_build:
        if cargo is None:
            _install_rust_unix()
            cargo = find_cargo_bin()
        if (repo_dir / ".git").exists():
            _run_checked(
                ["git", "-C", str(repo_dir), "pull", "--ff-only"],
                timeout=120,
                label="git pull",
            )
        else:
            repo_dir.parent.mkdir(parents=True, exist_ok=True)
            if shutil.which("gh"):
                clone_cmd = ["gh", "repo", "clone", DEFAULT_REPO_SLUG, str(repo_dir)]
            else:
                clone_cmd = ["git", "clone", DEFAULT_REPO_URL, str(repo_dir)]
            _run_checked(clone_cmd, timeout=300, label="clone packwire")
        cargo_exe = cargo or "cargo"
        _run_checked(
            [cargo_exe, "build", "--release"],
            cwd=repo_dir,
            env=_cargo_env(),
            timeout=BUILD_TIMEOUT_SEC,
            label="cargo build --release",
        )
        existing_bin = find_packwire_bin(repo_dir)
        if existing_bin is None:
            raise _ln.LanNodeError(
                f"build completed but packwire binary not found under {repo_dir / 'target' / 'release'}"
            )

    assert existing_bin is not None
    bin_str = str(existing_bin)
    _run_checked(
        [
            bin_str,
            "init",
            "--node-id",
            node_id,
            "--quic-bind",
            quic_bind,
            "--upstream",
            upstream,
        ],
        label="packwire init",
    )
    _run_checked([bin_str, "doctor"], label="packwire doctor")

    invite_sent = False
    if pair_peer:
        export_proc = _run_checked(
            [bin_str, "pair", "export", "--endpoint", quic_bind],
            label="packwire pair export",
        )
        invite_token = extract_invite_from_text(export_proc.stdout or "")
        _send_invite_via_taildrop(pair_peer, node_id, quic_bind, invite_token)
        invite_sent = True

    payload = {
        "ok": True,
        "mode": "setup",
        "node_id": node_id,
        "quic_bind": quic_bind,
        "upstream": upstream,
        "repo_dir": str(repo_dir),
        "packwire_bin": bin_str,
        "built": needs_build,
        "pair_peer": pair_peer,
        "invite_sent": invite_sent,
        "warnings": warnings,
    }
    lines = [
        f"[packwire-node] setup complete node_id={node_id} quic_bind={quic_bind} "
        f"upstream={upstream} bin={bin_str}"
    ]
    for warn in warnings:
        lines.append(f"[packwire-node] WARNING: {warn}")
    if invite_sent:
        lines.append(f"[packwire-node] invite sent via Taildrop to {pair_peer}")
    _emit(payload, args.json, lines)
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: pair
# ---------------------------------------------------------------------------


def cmd_pair(args: argparse.Namespace) -> int:
    peer = _ln.validate_peer_name(args.peer)
    tier = validate_tier(args.tier)
    shim_port = _ln.validate_port(args.shim_port)
    node_id = validate_node_id(args.node_id)

    if args.dry_run:
        invite_desc = "tailscale file get"
        if args.invite and args.invite.strip():
            raw = args.invite.strip()
            if raw.startswith("pw1_"):
                validate_invite_token(raw)
                invite_desc = "inline:pw1"
            else:
                invite_desc = f"file:{raw}"
        steps: List[Dict[str, Any]] = [
            {"step": "resolve_invite", "source": invite_desc},
            {
                "step": "packwire_pair_import",
                "command": ["packwire", "pair", "import", "<pw1-token>", "--tier", tier],
            },
        ]
        if not args.no_send_back:
            steps.append(
                {
                    "step": "send_back_invite",
                    "peer": peer,
                    "command": [
                        _ln.find_tailscale_bin(),
                        "file",
                        "cp",
                        f"<temp-0600>/packwire-invite-{node_id}.json",
                        f"{peer}:",
                    ],
                }
            )
        if not args.no_register:
            steps.append(
                {
                    "step": "register_remote_node",
                    "path": str(resolve_remote_nodes_path()),
                    "node_id": node_id,
                    "base_url": f"http://127.0.0.1:{shim_port}",
                }
            )
        payload = {
            "ok": True,
            "mode": "dry-run",
            "peer": peer,
            "tier": tier,
            "node_id": node_id,
            "shim_port": shim_port,
            "send_back": not args.no_send_back,
            "register": not args.no_register,
            "steps": steps,
        }
        lines = [
            f"[packwire-node] pair dry-run peer={peer} tier={tier} node_id={node_id} "
            f"shim_port={shim_port}",
        ]
        for entry in steps:
            if "command" in entry:
                lines.append(f"  - {entry['step']}: {_format_cmd(entry['command'])}")
            else:
                lines.append(f"  - {entry['step']}: {json.dumps(entry)}")
        _emit(payload, args.json, lines)
        return EXIT_OK

    packwire_bin = find_packwire_bin(default_repo_dir())
    if packwire_bin is None:
        raise _ln.LanNodeError(
            "packwire binary not found. Run `howl node packwire setup` first."
        )
    bin_str = str(packwire_bin)

    invite_token, invite_source = _resolve_incoming_invite(args.invite)
    _run_checked(
        [bin_str, "pair", "import", invite_token, "--tier", tier],
        label="packwire pair import",
    )

    sent_back = False
    if not args.no_send_back:
        ts_ip = _ln.detect_tailscale_ipv4()
        endpoint_hint = format_host_port(ts_ip, DEFAULT_QUIC_PORT) if ts_ip else None
        export_cmd = [bin_str, "pair", "export"]
        if endpoint_hint:
            export_cmd.extend(["--endpoint", endpoint_hint])
        export_proc = _run_checked(export_cmd, label="packwire pair export")
        return_token = extract_invite_from_text(export_proc.stdout or "")
        _send_invite_via_taildrop(peer, node_id, endpoint_hint, return_token)
        sent_back = True

    registry_path: Optional[pathlib.Path] = None
    if not args.no_register:
        registry_path = upsert_packwire_remote_node(node_id, shim_port)

    payload = {
        "ok": True,
        "mode": "paired",
        "peer": peer,
        "tier": tier,
        "node_id": node_id,
        "shim_port": shim_port,
        "invite_source": invite_source,
        "sent_back": sent_back,
        "registered": registry_path is not None,
        "remote_nodes_path": str(registry_path) if registry_path else None,
    }
    lines = [
        f"[packwire-node] paired peer={peer} tier={tier} source={invite_source} "
        f"sent_back={int(sent_back)}"
    ]
    if registry_path:
        lines.append(
            f"[packwire-node] registered {node_id} -> http://127.0.0.1:{shim_port} in {registry_path}"
        )
    _emit(payload, args.json, lines)
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: serve
# ---------------------------------------------------------------------------


def _terminate_children(procs: Sequence[subprocess.Popen]) -> None:
    signaled: List[Tuple[subprocess.Popen, Optional[int]]] = []
    for proc in procs:
        if proc.poll() is not None:
            continue
        pid = getattr(proc, "pid", None)
        pgid: Optional[int] = None
        if os.name == "nt":
            killed_tree = False
            if isinstance(pid, int) and pid > 0:
                try:
                    res = subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True,
                        shell=False,
                        timeout=5,
                        check=False,
                    )
                    killed_tree = res.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    killed_tree = False
            if not killed_tree and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            signaled.append((proc, None))
        else:
            sent_pg = False
            if isinstance(pid, int) and pid > 0:
                try:
                    pgid = os.getpgid(pid)
                    os.killpg(pgid, signal.SIGTERM)
                    sent_pg = True
                except (ProcessLookupError, PermissionError, OSError, AttributeError):
                    pgid = None
            if not sent_pg:
                try:
                    proc.terminate()
                except OSError:
                    pass
            signaled.append((proc, pgid))

    deadline = time.monotonic() + SHUTDOWN_TIMEOUT_SEC
    for proc, pgid in signaled:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                pid = getattr(proc, "pid", None)
                killed_tree = False
                if isinstance(pid, int) and pid > 0:
                    try:
                        res = subprocess.run(
                            ["taskkill", "/PID", str(pid), "/T", "/F"],
                            capture_output=True,
                            shell=False,
                            timeout=5,
                            check=False,
                        )
                        killed_tree = res.returncode == 0
                    except (OSError, subprocess.SubprocessError):
                        killed_tree = False
                if not killed_tree:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            else:
                sent_pg = False
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                        sent_pg = True
                    except (ProcessLookupError, PermissionError, OSError, AttributeError):
                        sent_pg = False
                if not sent_pg:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass


def cmd_serve(args: argparse.Namespace) -> int:
    upstream_host = validate_loopback_host(args.upstream_host, context="upstream-host")
    upstream_port = _ln.validate_port(args.upstream_port)
    quic_bind: Optional[str] = None
    quic_host = "0.0.0.0"
    quic_port = DEFAULT_QUIC_PORT
    if args.quic_bind:
        qb_host, qb_port = parse_host_port(
            args.quic_bind, require_loopback=False, context="quic-bind"
        )
        quic_host, quic_port = qb_host, qb_port
        quic_bind = format_host_port(qb_host, qb_port)
    engine = _ln.normalize_engine(args.engine) if args.engine is not None else None
    model = validate_model_arg(args.model) if args.model is not None else None
    replace_existing = bool(getattr(args, "replace_existing", False))

    use_caffeinate = bool(args.caffeinate or sys.platform == "darwin") and not bool(
        args.no_caffeinate
    )

    packwire_bin = find_packwire_bin(default_repo_dir())
    if not args.dry_run and packwire_bin is None:
        raise _ln.LanNodeError(
            "packwire binary not found. Run `howl node packwire setup` first."
        )
    bin_str = str(packwire_bin) if packwire_bin else "packwire"

    ts_ip = _ln.detect_tailscale_ipv4()
    tcp_ports: List[int] = [] if args.bench_only else [upstream_port]
    udp_ports: List[Tuple[str, int]] = [(quic_host, quic_port)]
    conflicts = _preflight.check_ports_preflight(
        tcp_ports=tcp_ports,
        udp_ports=udp_ports,
        tailscale_ip=ts_ip,
    )

    compute_cmd: Optional[List[str]] = None
    if args.bench_only:
        packwire_cmd = [bin_str, "serve", "--upstream", "none"]
        if quic_bind:
            packwire_cmd.extend(["--quic-bind", quic_bind])
        commands = [packwire_cmd]
        upstream_str = "none"
    else:
        upstream_str = format_host_port(upstream_host, upstream_port)
        compute_cmd = [
            sys.executable,
            str(SCRIPT_DIR / "compute-server.py"),
            "--host",
            upstream_host,
            "--port",
            str(upstream_port),
        ]
        if engine:
            compute_cmd.extend(["--engine", engine])
        if model:
            compute_cmd.extend(["--model", model])
        if args.max_slots is not None:
            compute_cmd.extend(["--max-slots", str(args.max_slots)])
        if args.ctx is not None:
            compute_cmd.extend(["--ctx", str(args.ctx)])
        if use_caffeinate:
            compute_cmd.append("--caffeinate")

        packwire_cmd = [bin_str, "serve", "--upstream", upstream_str]
        if quic_bind:
            packwire_cmd.extend(["--quic-bind", quic_bind])
        if model:
            packwire_cmd.extend(["--model", model])
        if engine:
            packwire_cmd.extend(["--engine", engine])
        commands = [compute_cmd, packwire_cmd]

    if args.dry_run:
        warnings: List[str] = []
        if conflicts:
            warnings.append(_preflight.format_conflict_error(conflicts, transport="packwire"))
            if replace_existing:
                warnings.append(
                    "--replace-existing requested: dry-run will not stop existing listener(s)."
                )
        payload = {
            "ok": True,
            "mode": "dry-run",
            "bench_only": bool(args.bench_only),
            "upstream": upstream_str,
            "quic_bind": quic_bind,
            "caffeinate": use_caffeinate if not args.bench_only else False,
            "replace_existing": replace_existing,
            "preflight_conflicts": [c.to_dict() for c in conflicts],
            "warnings": warnings,
            "compute_command": compute_cmd,
            "packwire_command": packwire_cmd,
            "commands": commands,
        }
        lines = [
            f"[packwire-node] serve dry-run bench_only={int(bool(args.bench_only))} "
            f"upstream={upstream_str} replace_existing={int(replace_existing)}",
        ]
        if compute_cmd:
            lines.append(f"  - compute:  {_format_cmd(compute_cmd)}")
        lines.append(f"  - packwire: {_format_cmd(packwire_cmd)}")
        for warn in warnings:
            lines.append(f"  - warning: {warn}")
        _emit(payload, args.json, lines)
        return EXIT_OK

    if conflicts:
        if not replace_existing:
            raise _ln.LanNodeError(
                _preflight.format_conflict_error(conflicts, transport="packwire")
            )
        try:
            stopped = _preflight.replace_existing_listeners(conflicts)
        except _preflight.PortPreflightError as exc:
            raise _ln.LanNodeError(str(exc)) from exc
        if stopped and not getattr(args, "json", False):
            for entry in stopped:
                ports_txt = ", ".join(entry.get("ports") or [])
                print(
                    f"[packwire-node] stopped existing {entry.get('process_name') or 'server'} "
                    f"(PID {entry['pid']}) holding {ports_txt}",
                    file=sys.stderr,
                )

    stop_requested = False
    prev_sigterm = None

    def _handle_sigterm(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    if hasattr(signal, "SIGTERM"):
        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        except (OSError, ValueError):
            prev_sigterm = None

    procs: List[subprocess.Popen] = []
    exit_code = EXIT_OK
    popen_kwargs: Dict[str, Any] = {"shell": False}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    try:
        for cmd in commands:
            procs.append(subprocess.Popen(cmd, **popen_kwargs))
        while not stop_requested:
            exited = False
            for proc in procs:
                rc = proc.poll()
                if rc is not None:
                    exit_code = int(rc)
                    exited = True
                    break
            if exited:
                break
            time.sleep(0.2)
    except KeyboardInterrupt:
        exit_code = EXIT_OK
    finally:
        _terminate_children(procs)
        if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (OSError, ValueError):
                pass
    return exit_code


# ---------------------------------------------------------------------------
# Subcommand: connect
# ---------------------------------------------------------------------------


def cmd_connect(args: argparse.Namespace) -> int:
    shim_host, shim_port = parse_host_port(
        args.http_shim, require_loopback=True, context="http-shim"
    )
    http_shim = format_host_port(shim_host, shim_port)
    model = validate_model_arg(args.model) if args.model is not None else None

    packwire_bin = find_packwire_bin(default_repo_dir())
    endpoint, node_id = _resolve_peer_for_command(
        packwire_bin, args.peer, args.peer_node_id, dry_run=args.dry_run
    )
    bin_str = str(packwire_bin) if packwire_bin else "packwire"

    cmd = [
        bin_str,
        "connect",
        "--peer",
        endpoint,
        "--peer-node-id",
        node_id,
        "--http-shim",
        http_shim,
    ]
    if model:
        cmd.extend(["--model", model])

    if args.dry_run:
        payload = {
            "ok": True,
            "mode": "dry-run",
            "peer": endpoint,
            "peer_node_id": node_id,
            "http_shim": http_shim,
            "model": model,
            "command": cmd,
        }
        _emit(
            payload,
            args.json,
            [
                f"[packwire-node] connect dry-run peer={endpoint} "
                f"peer_node_id={node_id} http_shim={http_shim}",
                f"  - command: {_format_cmd(cmd)}",
            ],
        )
        return EXIT_OK

    try:
        proc = subprocess.run(cmd, shell=False, check=False)
        return int(proc.returncode)
    except KeyboardInterrupt:
        return 130


# ---------------------------------------------------------------------------
# Subcommand: bench
# ---------------------------------------------------------------------------


def cmd_bench(args: argparse.Namespace) -> int:
    shim_url = validate_shim_url(args.shim_url)
    local_url = validate_local_url(args.local_url) if args.local_url else None
    slots = validate_slots_spec(args.slots)

    steps: List[Dict[str, Any]] = []
    endpoint: Optional[str] = None
    node_id: Optional[str] = None

    if not args.skip_wire_bench:
        packwire_bin = find_packwire_bin(default_repo_dir())
        endpoint, node_id = _resolve_peer_for_command(
            packwire_bin, args.peer, args.peer_node_id, dry_run=args.dry_run
        )
        bin_str = str(packwire_bin) if packwire_bin else "packwire"

        probe_cmd = [
            bin_str,
            "probe",
            "--peer",
            endpoint,
            "--peer-node-id",
            node_id,
        ]
        phase0_cmd = [
            bin_str,
            "bench-phase0",
            "--peer",
            endpoint,
            "--peer-node-id",
            node_id,
        ]
        if args.json:
            probe_cmd.append("--json")
            phase0_cmd.append("--json")
        steps.append({"name": "wire_probe", "command": probe_cmd})
        steps.append({"name": "wire_bench_phase0", "command": phase0_cmd})

    if not args.skip_llm_bench:
        llm_probe_cmd = [
            sys.executable,
            str(SCRIPT_DIR / "lan-node-probe.py"),
            "--url",
            shim_url,
            "--check-anthropic",
        ]
        llm_bench_cmd = [
            sys.executable,
            str(SCRIPT_DIR / "bench-lan-vs-5090.py"),
            "--lan-url",
            shim_url,
            "--slots",
            slots,
        ]
        if local_url:
            llm_bench_cmd.extend(["--local-url", local_url])
        if args.out:
            llm_bench_cmd.extend(["--out", args.out])
        if args.json:
            llm_probe_cmd.append("--json")
            llm_bench_cmd.append("--json")
        steps.append({"name": "llm_probe", "command": llm_probe_cmd})
        steps.append({"name": "llm_bench", "command": llm_bench_cmd})

    if args.dry_run:
        payload = {
            "ok": True,
            "mode": "dry-run",
            "peer": endpoint,
            "peer_node_id": node_id,
            "shim_url": shim_url,
            "local_url": local_url,
            "slots": slots,
            "steps": steps,
        }
        lines = [
            f"[packwire-node] bench dry-run shim_url={shim_url} slots={slots}",
        ]
        for step in steps:
            lines.append(f"  - {step['name']}: {_format_cmd(step['command'])}")
        _emit(payload, args.json, lines)
        return EXIT_OK

    results: List[Dict[str, Any]] = []
    all_ok = True
    for step in steps:
        if not args.json:
            print(f"[packwire-node] running {step['name']}: {_format_cmd(step['command'])}")
        proc = subprocess.run(
            step["command"],
            capture_output=bool(args.json),
            text=True,
            shell=False,
            check=False,
        )
        ok = proc.returncode == 0
        if not ok:
            all_ok = False
        entry: Dict[str, Any] = {
            "name": step["name"],
            "command": step["command"],
            "returncode": int(proc.returncode),
            "ok": ok,
        }
        if args.json:
            raw_out = (proc.stdout or "").strip()
            if raw_out:
                try:
                    entry["data"] = json.loads(raw_out)
                except ValueError:
                    entry["stdout"] = raw_out
            if proc.stderr and proc.stderr.strip():
                entry["stderr"] = proc.stderr.strip()
        results.append(entry)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": all_ok,
                    "mode": "bench",
                    "peer": endpoint,
                    "peer_node_id": node_id,
                    "shim_url": shim_url,
                    "local_url": local_url,
                    "slots": slots,
                    "steps": results,
                },
                indent=2,
            )
        )
    return EXIT_OK if all_ok else EXIT_ERROR


# ---------------------------------------------------------------------------
# CLI parser & entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="packwire_node.py",
        description="1-command PackWire QUIC compute node lifecycle CLI (stdlib only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Install/build packwire, init, doctor, optional invite")
    p_setup.add_argument("--pair", default=None, help="Tailscale peer to send pw1 invite via Taildrop")
    p_setup.add_argument("--node-id", default=None, help="Node ID slug (auto-derived if omitted)")
    p_setup.add_argument("--repo-dir", default=None, help="PackWire repo directory (default ~/code/packwire)")
    p_setup.add_argument("--port", type=int, default=DEFAULT_QUIC_PORT, help=f"QUIC bind port (default {DEFAULT_QUIC_PORT})")
    p_setup.add_argument(
        "--upstream",
        default=f"{DEFAULT_UPSTREAM_HOST}:{DEFAULT_UPSTREAM_PORT}",
        help=f"Loopback upstream addr (default {DEFAULT_UPSTREAM_HOST}:{DEFAULT_UPSTREAM_PORT})",
    )
    p_setup.add_argument("--skip-build", action="store_true", help="Skip cargo clone/pull/build")
    p_setup.add_argument("--dry-run", action="store_true", help="Print plan without mutating state")
    p_setup.add_argument("--json", action="store_true", help="Emit JSON output")
    p_setup.set_defaults(handler=cmd_setup)

    p_pair = sub.add_parser("pair", help="Import invite, optionally send back, and register node")
    p_pair.add_argument("peer", help="Tailscale peer name")
    p_pair.add_argument("--invite", default=None, help="Path to invite file or raw pw1_ token")
    p_pair.add_argument("--tier", default=DEFAULT_TIER, help=f"Trust tier t0|t1|t2|t3 (default {DEFAULT_TIER})")
    p_pair.add_argument("--no-send-back", action="store_true", help="Skip sending return invite")
    p_pair.add_argument("--no-register", action="store_true", help="Skip remote-nodes.json registration")
    p_pair.add_argument("--shim-port", type=int, default=DEFAULT_SHIM_PORT, help=f"Local shim port (default {DEFAULT_SHIM_PORT})")
    p_pair.add_argument("--node-id", default=DEFAULT_REGISTRY_NODE_ID, help=f"Registry node_id (default {DEFAULT_REGISTRY_NODE_ID})")
    p_pair.add_argument("--dry-run", action="store_true", help="Print plan without mutating state")
    p_pair.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pair.set_defaults(handler=cmd_pair)

    p_serve = sub.add_parser("serve", help="Co-launch loopback compute-server.py and packwire serve")
    p_serve.add_argument("--bench-only", action="store_true", help="Run only packwire serve --upstream none")
    p_serve.add_argument("--upstream-host", default=DEFAULT_UPSTREAM_HOST, help=f"Loopback upstream host (default {DEFAULT_UPSTREAM_HOST})")
    p_serve.add_argument("--upstream-port", type=int, default=DEFAULT_UPSTREAM_PORT, help=f"Upstream port (default {DEFAULT_UPSTREAM_PORT})")
    p_serve.add_argument("--quic-bind", default=None, help="Optional QUIC bind host:port")
    p_serve.add_argument("--engine", default=None, help="Inference engine passed through")
    p_serve.add_argument("--model", default=None, help="Model ID/path passed through")
    p_serve.add_argument("--max-slots", type=int, default=None, help="Concurrency cap passed to compute-server.py")
    p_serve.add_argument("--ctx", type=int, default=None, help="Context ceiling passed to compute-server.py")
    p_serve.add_argument("--caffeinate", action="store_true", help="Enable caffeinate on compute-server.py")
    p_serve.add_argument("--no-caffeinate", action="store_true", help="Disable automatic macOS caffeinate")
    p_serve.add_argument(
        "--replace-existing",
        action="store_true",
        help="Safely stop your own existing known inference/PackWire server(s) holding required ports",
    )
    p_serve.add_argument("--dry-run", action="store_true", help="Print planned commands without launching")
    p_serve.add_argument("--json", action="store_true", help="Emit JSON output")
    p_serve.set_defaults(handler=cmd_serve)

    p_connect = sub.add_parser("connect", help="Attach local loopback HTTP shim to a paired peer")
    p_connect.add_argument("--peer", default=None, help="Paired node_id or host:port")
    p_connect.add_argument("--peer-node-id", default=None, help="Explicit peer node_id")
    p_connect.add_argument(
        "--http-shim",
        default=f"{DEFAULT_SHIM_HOST}:{DEFAULT_SHIM_PORT}",
        help=f"Loopback HTTP shim host:port (default {DEFAULT_SHIM_HOST}:{DEFAULT_SHIM_PORT})",
    )
    p_connect.add_argument("--model", default=None, help="Optional model ID override")
    p_connect.add_argument("--dry-run", action="store_true", help="Print planned command without connecting")
    p_connect.add_argument("--json", action="store_true", help="Emit JSON output")
    p_connect.set_defaults(handler=cmd_connect)

    p_bench = sub.add_parser("bench", help="Run PackWire wire probe/bench and HTTP shim probe/bench")
    p_bench.add_argument("--peer", default=None, help="Paired node_id or host:port")
    p_bench.add_argument("--peer-node-id", default=None, help="Explicit peer node_id")
    p_bench.add_argument(
        "--shim-url",
        default=f"http://{DEFAULT_SHIM_HOST}:{DEFAULT_SHIM_PORT}",
        help=f"Loopback HTTP shim URL (default http://{DEFAULT_SHIM_HOST}:{DEFAULT_SHIM_PORT})",
    )
    p_bench.add_argument("--local-url", default=None, help="Optional local comparison endpoint URL")
    p_bench.add_argument("--slots", default="1,2", help="Comma-separated slot counts (default 1,2)")
    p_bench.add_argument("--out", default=None, help="Optional output path for benchmark scorecard")
    p_bench.add_argument("--skip-wire-bench", action="store_true", help="Skip packwire probe and bench-phase0")
    p_bench.add_argument("--skip-llm-bench", action="store_true", help="Skip lan-node-probe and bench-lan-vs-5090")
    p_bench.add_argument("--dry-run", action="store_true", help="Print 4-step plan without executing")
    p_bench.add_argument("--json", action="store_true", help="Emit JSON output")
    p_bench.set_defaults(handler=cmd_bench)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except _ln.LanNodeError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[packwire-node] ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
