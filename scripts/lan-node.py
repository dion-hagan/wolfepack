#!/usr/bin/env python3
"""lan-node.py — Zero-flag LAN / Tailscale M4 MacBook node setup, token, and status CLI.

Pure Python stdlib (zero external dependencies). Saves non-secret node defaults
in ~/.wolfepack/lan-node.json (respects WOLFEPACK_HOME) and stores bearer tokens
ONLY in OS secret stores (macOS Keychain, Windows HKCU Environment, or 0600
~/.wolfepack/.secrets/<ENV>.token on Linux). Raw token values are NEVER written
to JSON config files and NEVER printed to stdout or stderr.

Usage:
    python scripts/lan-node.py init [--non-interactive] [--dry-run] [--json]
    python scripts/lan-node.py token generate [--dry-run] [--json]
    python scripts/lan-node.py token send <peer> [--dry-run] [--json]
    python scripts/lan-node.py token import [path] [--dry-run] [--json]
    python scripts/lan-node.py token status [--json]
    python scripts/lan-node.py status [--no-probe] [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import ipaddress
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent

DEFAULT_PORT = 8086
DEFAULT_ENGINE = "llama-cpp"
VALID_ENGINES = ("llama-cpp", "mlx-lm")
DEFAULT_MAX_SLOTS = 2
DEFAULT_CTX = 65536
DEFAULT_AUTH_TOKEN_ENV = "WOLFEPACK_LAN_M4_TOKEN"
DEFAULT_HARDWARE_PROFILE = "Apple M4 Pro · 48 GB"
DEFAULT_NODE_ID = "m4-pro-48g"
KEYCHAIN_SERVICE = "wolfepack-lan-m4"
CONFIG_VERSION = 1
ALLOWED_CONFIG_KEYS = (
    "version",
    "host",
    "url",
    "port",
    "engine",
    "model_path",
    "max_slots",
    "ctx",
    "auth_token_env",
    "hardware_profile",
)

ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
PEER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
STRICT_IPV4_RE = re.compile(
    r"^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"
)
NUMERIC_OR_HEX_HOST_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F]+|\d+)(?:\.(?:0[xX][0-9a-fA-F]+|\d+))*$"
)

TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
ULA_V6 = ipaddress.ip_network("fc00::/7")
RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG_ERROR = 2


class LanNodeError(ValueError):
    """Raised when configuration, host/URL validation, or token handling fails."""


def get_wolfepack_home() -> pathlib.Path:
    override = os.environ.get("WOLFEPACK_HOME", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".wolfepack"


def get_config_path() -> pathlib.Path:
    return get_wolfepack_home() / "lan-node.json"


def get_remote_nodes_path() -> pathlib.Path:
    return get_wolfepack_home() / "remote-nodes.json"


def get_secrets_dir() -> pathlib.Path:
    return get_wolfepack_home() / ".secrets"


def token_fingerprint(token: Optional[str]) -> Optional[str]:
    """Return a non-reversible SHA-256 fingerprint prefix (first 16 hex chars)."""
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return f"sha256:{digest}"


def redact_secrets(text: str, token: Optional[str]) -> str:
    if not text or not token:
        return text
    return text.replace(token, "[REDACTED]")


def redact_payload(value: Any, token: Optional[str]) -> Any:
    """Recursively redact a live token from all string values in a payload."""
    if not token:
        return value
    if isinstance(value, str):
        return redact_secrets(value, token)
    if isinstance(value, list):
        return [redact_payload(item, token) for item in value]
    if isinstance(value, dict):
        return {k: redact_payload(v, token) for k, v in value.items()}
    return value


def validate_env_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not ENV_NAME_RE.match(cleaned):
        raise LanNodeError(
            f"invalid auth_token_env '{name}' (must match ^[A-Z][A-Z0-9_]{{1,63}}$)"
        )
    return cleaned


def validate_peer_name(peer: str) -> str:
    cleaned = (peer or "").strip()
    if cleaned.startswith("-") or not PEER_NAME_RE.match(cleaned):
        raise LanNodeError(
            f"invalid Tailscale peer name '{peer}' "
            "(must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$)"
        )
    return cleaned


def validate_port(port: int) -> int:
    try:
        p = int(port)
    except (TypeError, ValueError) as exc:
        raise LanNodeError(f"invalid port '{port}' (expected 1..65535)") from exc
    if p < 1 or p > 65535:
        raise LanNodeError(f"invalid port '{p}' (expected 1..65535)")
    return p


def clamp_max_slots(slots: int) -> Tuple[int, Optional[str]]:
    try:
        n = int(slots)
    except (TypeError, ValueError) as exc:
        raise LanNodeError(f"invalid max_slots '{slots}' (expected integer 1..2)") from exc
    if n < 1:
        return 1, f"clamping max_slots from {n} to 1"
    if n > 2:
        return 2, f"clamping max_slots from {n} to 2 to prevent unified-memory swap thrash"
    return n, None


def validate_ctx(ctx: int) -> int:
    try:
        c = int(ctx)
    except (TypeError, ValueError) as exc:
        raise LanNodeError(f"invalid ctx '{ctx}' (expected positive integer)") from exc
    if c < 1:
        raise LanNodeError(f"invalid ctx '{c}' (expected positive integer)")
    return c


def normalize_engine(engine: str) -> str:
    raw = (engine or "").strip().lower()
    if raw == "mlx":
        return "mlx-lm"
    if raw in VALID_ENGINES:
        return raw
    raise LanNodeError(f"unsupported engine '{engine}' (expected {', '.join(VALID_ENGINES)})")


def _validate_ipv4_obj(ip_obj: ipaddress.IPv4Address, raw: str) -> str:
    if ip_obj.is_unspecified:
        raise LanNodeError(f"refusing unspecified wildcard address '{raw}'")
    if ip_obj in LINK_LOCAL_V4:
        raise LanNodeError(f"refusing link-local/metadata IP '{raw}'")
    if ip_obj.is_multicast or ip_obj.is_reserved:
        raise LanNodeError(f"refusing reserved/multicast IP '{raw}'")
    is_allowed = (
        ip_obj.is_loopback
        or ip_obj in TAILSCALE_CGNAT
        or any(ip_obj in net for net in RFC1918_NETWORKS)
    )
    if not is_allowed:
        raise LanNodeError(
            f"refusing non-private host IP '{raw}'. "
            "Use loopback, RFC1918, or Tailscale 100.64.0.0/10."
        )
    return str(ip_obj)


def validate_host(host: str, *, allow_wildcard: bool = False) -> str:
    """Fail-closed validation allowing ONLY loopback, RFC1918, Tailscale 100.64/10, .ts.net, .local."""
    raw = (host or "").strip()
    if not raw:
        raise LanNodeError("host must not be empty")
    if any(ch in raw for ch in ("/", "\\", "@", "?", "#", " ", "\t", "\r", "\n")):
        raise LanNodeError(f"refusing malformed host '{raw}'")

    candidate = raw
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    lower = candidate.lower().rstrip(".")
    if not lower:
        raise LanNodeError(f"refusing empty host '{raw}'")

    if lower in ("0.0.0.0", "::"):
        if allow_wildcard:
            return lower
        raise LanNodeError(f"refusing wildcard host '{raw}' without explicit --allow-wildcard")

    # Reject octal, leading-zero, hex, decimal, or shorthand IPv4 representations.
    if NUMERIC_OR_HEX_HOST_RE.match(lower):
        m = STRICT_IPV4_RE.match(lower)
        if not m:
            raise LanNodeError(
                f"refusing ambiguous/non-canonical numeric IP '{raw}' "
                "(octal, hex, decimal, and shorthand IPv4 are blocked)"
            )
        octets = [int(g) for g in m.groups()]
        if any(o > 255 for o in octets):
            raise LanNodeError(f"refusing invalid IPv4 address '{raw}'")
        ip4 = ipaddress.IPv4Address(lower)
        return _validate_ipv4_obj(ip4, raw)

    # Check IPv6 literal.
    if ":" in lower:
        try:
            ip6 = ipaddress.IPv6Address(lower)
        except ValueError as exc:
            raise LanNodeError(f"refusing invalid IPv6 host '{raw}'") from exc
        if ip6.is_unspecified:
            if allow_wildcard:
                return str(ip6)
            raise LanNodeError(f"refusing unspecified IPv6 address '{raw}'")
        if ip6.ipv4_mapped is not None:
            _validate_ipv4_obj(ip6.ipv4_mapped, raw)
            return str(ip6)
        if ip6 in LINK_LOCAL_V6 or ip6.is_link_local:
            raise LanNodeError(f"refusing link-local IPv6 address '{raw}'")
        if ip6 in ULA_V6:
            raise LanNodeError(f"refusing ULA IPv6 address '{raw}'")
        if ip6.is_loopback:
            return str(ip6)
        raise LanNodeError(
            f"refusing non-loopback IPv6 host '{raw}'. "
            "Use loopback, RFC1918, Tailscale 100.64.0.0/10, .ts.net, or .local."
        )

    # Hostname validation: ONLY localhost, *.ts.net, *.local.
    if lower == "localhost":
        return "localhost"

    labels = lower.split(".")
    if any(not DNS_LABEL_RE.match(lbl) for lbl in labels):
        raise LanNodeError(f"refusing malformed hostname '{raw}'")

    if lower.endswith(".ts.net") or lower.endswith(".local"):
        return lower

    raise LanNodeError(
        f"refusing unapproved host '{raw}'. "
        "Use loopback, RFC1918, Tailscale 100.64.0.0/10, .ts.net, or .local."
    )


def validate_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise LanNodeError("URL must not be empty")
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise LanNodeError(
            f"unsupported URL scheme '{scheme or '<none>'}' (only http/https allowed)"
        )
    if parsed.username is not None or parsed.password is not None:
        raise LanNodeError("embedded credentials in URL are forbidden")
    if not parsed.hostname:
        raise LanNodeError("URL is missing a hostname")
    host = validate_host(parsed.hostname)
    if parsed.port is not None:
        port = validate_port(parsed.port)
    else:
        port = None
    netloc_host = f"[{host}]" if ":" in host else host
    netloc = f"{netloc_host}:{port}" if port is not None else netloc_host
    clean_path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((scheme, netloc, clean_path, "", ""))


def format_url(host: str, port: int, scheme: str = "http") -> str:
    clean_host = validate_host(host)
    clean_port = validate_port(port)
    netloc_host = f"[{clean_host}]" if ":" in clean_host else clean_host
    return f"{scheme}://{netloc_host}:{clean_port}"


def atomic_write_bytes(path: pathlib.Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, 0o700 if path.parent.name == ".secrets" else 0o755)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        if os.name != "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(path))
        if os.name != "nt":
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: pathlib.Path, payload: Dict[str, Any], mode: int = 0o600) -> None:
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, encoded, mode=mode)


def secure_unlink(path: pathlib.Path) -> None:
    """Best-effort zero-overwrite and unlink a transient secret file."""
    try:
        if not path.exists() and not path.is_symlink():
            return
        if path.is_file() and not path.is_symlink():
            size = path.stat().st_size
            if size > 0:
                with path.open("r+b") as fh:
                    fh.seek(0)
                    fh.write(b"\x00" * size)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
        path.unlink()
    except OSError:
        try:
            path.unlink()
        except OSError:
            pass


def sanitize_lan_node_config(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy containing only allow-listed non-secret config fields."""
    return {key: data[key] for key in ALLOWED_CONFIG_KEYS if key in data}


def load_lan_node_config(path: Optional[pathlib.Path] = None) -> Optional[Dict[str, Any]]:
    cfg_path = path or get_config_path()
    if not cfg_path.exists():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LanNodeError(f"failed to read {cfg_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise LanNodeError(f"invalid config format in {cfg_path} (expected JSON object)")
    # Defense-in-depth: strict allow-list so stray secret-like keys are never exposed.
    return sanitize_lan_node_config(data)


def load_remote_node_fallback(path: Optional[pathlib.Path] = None) -> Optional[Dict[str, Any]]:
    reg_path = path or get_remote_nodes_path()
    if not reg_path.exists():
        return None
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    nodes = data.get("nodes") if isinstance(data, dict) else None
    if not isinstance(nodes, list):
        return None
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if node.get("node_class") != "lan_compute":
            continue
        if not node.get("enabled", False):
            continue
        base_url = str(node.get("base_url") or node.get("url") or "").strip()
        if not base_url:
            continue
        env_ref = str(
            node.get("credential_env_ref")
            or node.get("auth_token_env")
            or DEFAULT_AUTH_TOKEN_ENV
        ).strip()
        return {
            "node_id": node.get("node_id") or DEFAULT_NODE_ID,
            "url": base_url,
            "auth_token_env": env_ref,
            "engine": node.get("engine") or DEFAULT_ENGINE,
            "max_slots": node.get("max_slots", DEFAULT_MAX_SLOTS),
            "ctx": node.get("context_ceiling", DEFAULT_CTX),
            "source": str(reg_path),
        }
    return None


def resolve_saved_endpoint(
    lan_config_path: Optional[pathlib.Path] = None,
    remote_nodes_path: Optional[pathlib.Path] = None,
) -> Optional[Dict[str, Any]]:
    """Return saved endpoint metadata from lan-node.json or remote-nodes.json fallback."""
    cfg = load_lan_node_config(lan_config_path)
    if cfg:
        url = str(cfg.get("url") or "").strip()
        if not url and cfg.get("host"):
            port = cfg.get("port", DEFAULT_PORT)
            url = format_url(str(cfg["host"]), int(port))
        if url:
            return {
                "url": url,
                "auth_token_env": str(cfg.get("auth_token_env") or DEFAULT_AUTH_TOKEN_ENV),
                "source": str(lan_config_path or get_config_path()),
            }
    return load_remote_node_fallback(remote_nodes_path)


def sync_remote_nodes_registry(
    cfg: Dict[str, Any],
    reg_path: Optional[pathlib.Path] = None,
) -> pathlib.Path:
    """Upsert the non-secret lan_compute node entry into remote-nodes.json."""
    target = reg_path or get_remote_nodes_path()
    data: Dict[str, Any] = {"version": 1, "nodes": []}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("nodes"), list):
                data = loaded
        except (OSError, ValueError):
            pass

    node_entry = {
        "node_id": DEFAULT_NODE_ID,
        "label": cfg.get("hardware_profile", DEFAULT_HARDWARE_PROFILE),
        "node_class": "lan_compute",
        "base_url": cfg["url"],
        "engine": cfg["engine"],
        "max_slots": cfg["max_slots"],
        "context_ceiling": cfg["ctx"],
        "credential_env_ref": cfg["auth_token_env"],
        "enabled": True,
    }

    nodes = [n for n in data.get("nodes", []) if isinstance(n, dict)]
    replaced = False
    for idx, existing in enumerate(nodes):
        if existing.get("node_id") == DEFAULT_NODE_ID or (
            existing.get("node_class") == "lan_compute"
            and existing.get("base_url") == cfg["url"]
        ):
            merged = dict(existing)
            merged.update(node_entry)
            nodes[idx] = merged
            replaced = True
            break
    if not replaced:
        nodes.append(node_entry)
    data["version"] = data.get("version", 1)
    data["nodes"] = nodes
    atomic_write_json(target, data, mode=0o600)
    return target


def detect_tailscale_ipv4() -> Optional[str]:
    """Best-effort Tailscale IPv4 detection via `tailscale ip -4` (shell=False)."""
    try:
        proc = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=3,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        try:
            return validate_host(candidate)
        except LanNodeError:
            continue
    return None


def detect_default_gguf_model(models_dir: Optional[pathlib.Path] = None) -> str:
    """Scan ~/models/*.gguf for a default GGUF model path."""
    target_dir = models_dir if models_dir is not None else (pathlib.Path.home() / "models")
    if not target_dir.is_dir():
        return ""
    try:
        matches = sorted(p for p in target_dir.glob("*.gguf") if p.is_file())
    except OSError:
        return ""
    return str(matches[0]) if matches else ""


def store_token(token: str, env_name: str) -> str:
    """Persist token in OS keychain (macOS), HKCU Environment (Windows), or 0600 file (Linux)."""
    clean_env = validate_env_name(env_name)
    if not token:
        raise LanNodeError("token must not be empty")

    if sys.platform == "darwin":
        proc = subprocess.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                clean_env,
                "-w",
                token,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
            check=False,
        )
        if proc.returncode != 0:
            err = redact_secrets((proc.stderr or "").strip(), token)
            raise LanNodeError(f"macOS Keychain write failed: {err or f'exit {proc.returncode}'}")
        return f"macos-keychain:{KEYCHAIN_SERVICE}/{clean_env}"

    if sys.platform == "win32":
        try:
            import winreg  # type: ignore[import-not-found]
        except Exception as exc:
            raise LanNodeError(
                "Windows user env write failed: winreg module is unavailable"
            ) from exc
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                winreg.SetValueEx(key, clean_env, 0, winreg.REG_SZ, token)
            return f"windows-hkcu-env:{clean_env}"
        except Exception as exc:
            err = redact_secrets(str(exc), token)
            raise LanNodeError(
                f"Windows user env write failed (HKCU\\Environment): {err}"
            ) from exc

    secrets_file = get_secrets_dir() / f"{clean_env}.token"
    atomic_write_bytes(secrets_file, token.encode("utf-8"), mode=0o600)
    return f"file:{secrets_file}"


def read_token(env_name: str) -> Tuple[Optional[str], Optional[str]]:
    """Read token from env, macOS Keychain, Windows HKCU Environment, or Linux 0600 file."""
    clean_env = validate_env_name(env_name)

    env_val = os.environ.get(clean_env, "")
    if env_val:
        return env_val, f"env:{clean_env}"

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                [
                    "security",
                    "find-generic-password",
                    "-w",
                    "-s",
                    KEYCHAIN_SERVICE,
                    "-a",
                    clean_env,
                ],
                capture_output=True,
                text=True,
                timeout=5,
                shell=False,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), f"macos-keychain:{KEYCHAIN_SERVICE}/{clean_env}"
        except (OSError, subprocess.SubprocessError):
            pass

    if sys.platform == "win32":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                val, _ = winreg.QueryValueEx(key, clean_env)
                if isinstance(val, str) and val.strip():
                    return val.strip(), f"windows-hkcu-env:{clean_env}"
        except OSError:
            pass

    secrets_file = get_secrets_dir() / f"{clean_env}.token"
    if secrets_file.exists() and not secrets_file.is_symlink() and secrets_file.is_file():
        try:
            val = secrets_file.read_text(encoding="utf-8").strip()
            if val:
                return val, f"file:{secrets_file}"
        except OSError:
            pass

    return None, None


def get_token_status(env_name: str) -> Dict[str, Any]:
    clean_env = validate_env_name(env_name)
    token, source = read_token(clean_env)
    return {
        "present": bool(token),
        "source": source,
        "env_name": clean_env,
        "fingerprint": token_fingerprint(token),
    }


def _emit(payload: Dict[str, Any], as_json: bool, lines: List[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        for line in lines:
            print(line)


def cmd_init(args: argparse.Namespace) -> int:
    warnings: List[str] = []
    auth_env = validate_env_name(args.token_env or DEFAULT_AUTH_TOKEN_ENV)
    engine = normalize_engine(args.engine or DEFAULT_ENGINE)
    port = validate_port(args.port if args.port is not None else DEFAULT_PORT)
    max_slots, clamp_warn = clamp_max_slots(
        args.max_slots if args.max_slots is not None else DEFAULT_MAX_SLOTS
    )
    if clamp_warn:
        warnings.append(clamp_warn)
    ctx = validate_ctx(args.ctx if args.ctx is not None else DEFAULT_CTX)

    if args.url:
        url = validate_url(args.url)
        parsed = urllib.parse.urlsplit(url)
        host = validate_host(parsed.hostname or "")
        if parsed.port is not None:
            port = validate_port(parsed.port)
    else:
        raw_host = args.host
        if not raw_host:
            detected_ip = detect_tailscale_ipv4()
            raw_host = detected_ip or "127.0.0.1"
            if not detected_ip:
                warnings.append(
                    "tailscale ip -4 unavailable; defaulting host to 127.0.0.1 (pass --host or --url to override)"
                )
        host = validate_host(raw_host)
        url = format_url(host, port)

    model_path = args.model if args.model is not None else detect_default_gguf_model()
    if model_path:
        model_path = str(model_path).strip()

    cfg: Dict[str, Any] = {
        "version": CONFIG_VERSION,
        "host": host,
        "url": url,
        "port": port,
        "engine": engine,
        "model_path": model_path,
        "max_slots": max_slots,
        "ctx": ctx,
        "auth_token_env": auth_env,
        "hardware_profile": DEFAULT_HARDWARE_PROFILE,
    }

    cfg_path = get_config_path()
    should_register = bool(args.register or args.url or args.host)

    if args.dry_run:
        result = {
            "ok": True,
            "mode": "dry-run",
            "config_path": str(cfg_path),
            "register_remote_nodes": should_register,
            "config": cfg,
            "warnings": warnings,
        }
        lines = [
            f"[lan-node] init dry-run config_path={cfg_path}",
            f"  url={url} host={host} port={port} engine={engine} max_slots={max_slots} ctx={ctx}",
            f"  model_path={model_path or '<none>'} auth_token_env={auth_env}",
            f"  hardware_profile={DEFAULT_HARDWARE_PROFILE}",
            f"  register_remote_nodes={should_register}",
        ]
        for w in warnings:
            lines.append(f"  warning: {w}")
        _emit(result, args.json, lines)
        return EXIT_OK

    atomic_write_json(cfg_path, cfg, mode=0o600)
    registered_path: Optional[str] = None
    if should_register:
        registered_path = str(sync_remote_nodes_registry(cfg))

    result = {
        "ok": True,
        "mode": "saved",
        "config_path": str(cfg_path),
        "remote_nodes_path": registered_path,
        "config": cfg,
        "warnings": warnings,
    }
    lines = [
        f"[lan-node] saved config to {cfg_path}",
        f"  url={url} engine={engine} max_slots={max_slots} ctx={ctx} auth_token_env={auth_env}",
        f"  model_path={model_path or '<none>'}",
    ]
    if registered_path:
        lines.append(f"  synced lan_compute entry in {registered_path}")
    for w in warnings:
        lines.append(f"  warning: {w}")
    _emit(result, args.json, lines)
    return EXIT_OK


def cmd_token_generate(args: argparse.Namespace) -> int:
    auth_env = validate_env_name(args.token_env or DEFAULT_AUTH_TOKEN_ENV)
    token = secrets.token_urlsafe(32)
    fp = token_fingerprint(token)
    if args.dry_run:
        target = (
            f"macos-keychain:{KEYCHAIN_SERVICE}/{auth_env}"
            if sys.platform == "darwin"
            else (
                f"windows-hkcu-env:{auth_env}"
                if sys.platform == "win32"
                else f"file:{get_secrets_dir() / f'{auth_env}.token'}"
            )
        )
        payload = {
            "ok": True,
            "mode": "dry-run",
            "env_name": auth_env,
            "fingerprint": fp,
            "storage": target,
        }
        _emit(
            payload,
            args.json,
            [
                f"[lan-node] token generate dry-run env={auth_env} fingerprint={fp} target={target}",
            ],
        )
        return EXIT_OK

    storage = store_token(token, auth_env)
    payload = {
        "ok": True,
        "mode": "generated",
        "env_name": auth_env,
        "fingerprint": fp,
        "storage": storage,
    }
    _emit(
        payload,
        args.json,
        [
            f"[lan-node] token generated env={auth_env} fingerprint={fp} storage={storage}",
        ],
    )
    return EXIT_OK


def cmd_token_send(args: argparse.Namespace) -> int:
    peer = validate_peer_name(args.peer)
    auth_env = validate_env_name(args.token_env or DEFAULT_AUTH_TOKEN_ENV)
    token, source = read_token(auth_env)
    if not token:
        raise LanNodeError(
            f"no token found for {auth_env}. Run `lan-node.py token generate` first."
        )
    fp = token_fingerprint(token)
    if args.dry_run:
        payload = {
            "ok": True,
            "mode": "dry-run",
            "peer": peer,
            "env_name": auth_env,
            "source": source,
            "fingerprint": fp,
            "command": ["tailscale", "file", "cp", "<temp-0600-payload>", f"{peer}:"],
        }
        _emit(
            payload,
            args.json,
            [
                f"[lan-node] token send dry-run peer={peer} env={auth_env} fingerprint={fp}",
            ],
        )
        return EXIT_OK

    envelope = json.dumps(
        {
            "type": "wolfepack-lan-token",
            "version": 1,
            "env_name": auth_env,
            "fingerprint": fp,
            "token": token,
        }
    ).encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(prefix="wolfepack-lan-tok-", suffix=".json")
    tmp_path = pathlib.Path(tmp_name)
    try:
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(envelope)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        proc = subprocess.run(
            ["tailscale", "file", "cp", str(tmp_path), f"{peer}:"],
            capture_output=True,
            text=True,
            timeout=20,
            shell=False,
            check=False,
        )
        if proc.returncode != 0:
            err = redact_secrets((proc.stderr or proc.stdout or "").strip(), token)
            raise LanNodeError(
                f"tailscale file cp failed: {err or f'exit {proc.returncode}'}"
            )
    finally:
        secure_unlink(tmp_path)

    payload = {
        "ok": True,
        "mode": "sent",
        "peer": peer,
        "env_name": auth_env,
        "source": source,
        "fingerprint": fp,
    }
    _emit(
        payload,
        args.json,
        [
            f"[lan-node] token sent via Taildrop peer={peer} env={auth_env} fingerprint={fp}",
        ],
    )
    return EXIT_OK


def _parse_imported_token_payload(raw_text: str, default_env: str) -> Tuple[str, str]:
    stripped = (raw_text or "").strip()
    if not stripped:
        raise LanNodeError("imported token file is empty")
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            raise LanNodeError("invalid JSON in imported token file") from exc
        if not isinstance(obj, dict) or obj.get("type") != "wolfepack-lan-token":
            raise LanNodeError("unrecognized token envelope format")
        tok = str(obj.get("token") or "").strip()
        if not tok:
            raise LanNodeError("token envelope is missing 'token' field")
        expected_fp = obj.get("fingerprint")
        actual_fp = token_fingerprint(tok)
        if expected_fp and expected_fp != actual_fp:
            raise LanNodeError(
                f"token fingerprint mismatch (expected {expected_fp}, got {actual_fp})"
            )
        env_name = validate_env_name(str(obj.get("env_name") or default_env))
        return tok, env_name
    return stripped, validate_env_name(default_env)


def cmd_token_import(args: argparse.Namespace) -> int:
    auth_env = validate_env_name(args.token_env or DEFAULT_AUTH_TOKEN_ENV)
    transient_dir: Optional[pathlib.Path] = None
    target_file: Optional[pathlib.Path] = None

    try:
        if args.path:
            target_file = pathlib.Path(args.path)
            if target_file.is_symlink():
                raise LanNodeError(f"refusing symlink token file: {target_file}")
            if not target_file.exists() or not target_file.is_file():
                raise LanNodeError(f"token file not found: {target_file}")
        else:
            if args.dry_run:
                payload = {
                    "ok": True,
                    "mode": "dry-run",
                    "source": "tailscale file get",
                    "env_name": auth_env,
                }
                _emit(
                    payload,
                    args.json,
                    [f"[lan-node] token import dry-run source=tailscale-file-get env={auth_env}"],
                )
                return EXIT_OK
            transient_dir = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-taildrop-in-"))
            if os.name != "nt":
                try:
                    os.chmod(transient_dir, 0o700)
                except OSError:
                    pass
            proc = subprocess.run(
                ["tailscale", "file", "get", str(transient_dir)],
                capture_output=True,
                text=True,
                timeout=20,
                shell=False,
                check=False,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                raise LanNodeError(
                    f"tailscale file get failed: {err or f'exit {proc.returncode}'}"
                )
            candidates = sorted(
                p for p in transient_dir.iterdir() if p.is_file() and not p.is_symlink()
            )
            if not candidates:
                raise LanNodeError("no files received from tailscale file get")
            target_file = candidates[0]

        raw_text = target_file.read_text(encoding="utf-8")
        token, resolved_env = _parse_imported_token_payload(raw_text, auth_env)
        fp = token_fingerprint(token)

        if args.dry_run:
            payload = {
                "ok": True,
                "mode": "dry-run",
                "source": str(target_file),
                "env_name": resolved_env,
                "fingerprint": fp,
            }
            _emit(
                payload,
                args.json,
                [
                    f"[lan-node] token import dry-run source={target_file} env={resolved_env} fingerprint={fp}"
                ],
            )
            return EXIT_OK

        storage = store_token(token, resolved_env)
    finally:
        if not args.dry_run and target_file is not None:
            secure_unlink(target_file)
        if transient_dir is not None:
            shutil.rmtree(str(transient_dir), ignore_errors=True)

    payload = {
        "ok": True,
        "mode": "imported",
        "env_name": resolved_env,
        "fingerprint": fp,
        "storage": storage,
    }
    _emit(
        payload,
        args.json,
        [
            f"[lan-node] token imported env={resolved_env} fingerprint={fp} storage={storage}",
        ],
    )
    return EXIT_OK


def cmd_token_status(args: argparse.Namespace) -> int:
    auth_env = validate_env_name(args.token_env or DEFAULT_AUTH_TOKEN_ENV)
    status = get_token_status(auth_env)
    lines = [
        f"[lan-node] token env={status['env_name']} present={status['present']} "
        f"source={status['source'] or '<none>'} fingerprint={status['fingerprint'] or '<none>'}"
    ]
    _emit(status, args.json, lines)
    return EXIT_OK if status["present"] else EXIT_ERROR


def _load_probe_module():
    probe_path = SCRIPT_DIR / "lan-node-probe.py"
    spec = importlib.util.spec_from_file_location("lan_node_probe_for_status", str(probe_path))
    if spec is None or spec.loader is None:
        raise LanNodeError(f"cannot load {probe_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_lan_node_config()
    endpoint = resolve_saved_endpoint()
    env_name = validate_env_name(
        str(cfg.get("auth_token_env") or DEFAULT_AUTH_TOKEN_ENV)
        if cfg
        else (endpoint["auth_token_env"] if endpoint else DEFAULT_AUTH_TOKEN_ENV)
    )
    token_val, token_source = read_token(env_name)
    tok_status: Dict[str, Any] = {
        "present": bool(token_val),
        "source": token_source,
        "env_name": env_name,
        "fingerprint": token_fingerprint(token_val),
    }
    probe_result: Optional[Dict[str, Any]] = None

    if not args.no_probe and endpoint:
        probe_mod = _load_probe_module()
        try:
            probe_result = probe_mod.probe_node(
                endpoint["url"],
                auth_token_env=env_name,
                token=token_val,
                timeout=args.timeout,
                skip_chat=True,
            )
        except Exception as exc:
            probe_result = {
                "ok": False,
                "error": redact_secrets(f"{type(exc).__name__}: {exc}", token_val),
            }

    payload: Dict[str, Any] = {
        "ok": bool(endpoint) and (args.no_probe or bool(probe_result and probe_result.get("ok"))),
        "configured": bool(endpoint),
        "config_path": str(get_config_path()),
        "config": sanitize_lan_node_config(cfg) if cfg is not None else None,
        "endpoint_source": endpoint["source"] if endpoint else None,
        "url": endpoint["url"] if endpoint else None,
        "token": tok_status,
        "probe": probe_result,
    }
    payload = redact_payload(payload, token_val)
    lines = [
        f"[lan-node] configured={payload['configured']} url={payload['url'] or '<none>'}",
        f"  config_path={payload['config_path']} source={payload['endpoint_source'] or '<none>'}",
        f"  token: env={tok_status['env_name']} present={tok_status['present']} "
        f"source={tok_status['source'] or '<none>'} fingerprint={tok_status['fingerprint'] or '<none>'}",
    ]
    if args.no_probe:
        lines.append("  probe: skipped (--no-probe)")
    elif probe_result is None:
        lines.append("  probe: skipped (no saved endpoint; run `lan-node.py init`)")
    else:
        lines.append(f"  probe: {'OK' if probe_result.get('ok') else 'FAIL'}")
        if probe_result.get("error"):
            lines.append(f"    error: {probe_result['error']}")
    lines = [redact_secrets(line, token_val) for line in lines]
    _emit(payload, args.json, lines)
    return EXIT_OK if payload["ok"] else EXIT_ERROR


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-flag M4 MacBook LAN compute node setup, token, and status CLI."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Auto-detect and save non-secret LAN node defaults")
    p_init.add_argument("--host", default=None, help="Bind/connect host (loopback/RFC1918/100.64/10/.ts.net/.local)")
    p_init.add_argument("--url", default=None, help="Explicit base URL (overrides --host/--port)")
    p_init.add_argument("--port", type=int, default=None, help=f"Listen port (default: {DEFAULT_PORT})")
    p_init.add_argument("--engine", default=None, help=f"Engine ({', '.join(VALID_ENGINES)}; default: {DEFAULT_ENGINE})")
    p_init.add_argument("--model", default=None, help="Model ID or local GGUF/MLX path")
    p_init.add_argument("--max-slots", type=int, default=None, help="Concurrency cap clamped 1..2 (default: 2)")
    p_init.add_argument("--ctx", type=int, default=None, help=f"KV-safe context ceiling (default: {DEFAULT_CTX})")
    p_init.add_argument("--token-env", default=None, help=f"Env var name for bearer token (default: {DEFAULT_AUTH_TOKEN_ENV})")
    p_init.add_argument("--register", action="store_true", help="Also upsert lan_compute entry into remote-nodes.json")
    p_init.add_argument("--non-interactive", action="store_true", help="Do not prompt for input")
    p_init.add_argument("--yes", "-y", action="store_true", help="Accept detected defaults without prompting")
    p_init.add_argument("--dry-run", action="store_true", help="Preview saved config without writing files")
    p_init.add_argument("--json", action="store_true", help="Emit JSON output")
    p_init.set_defaults(func=cmd_init)

    p_token = sub.add_parser("token", help="Manage LAN bearer token safely (never prints raw tokens)")
    tok_sub = p_token.add_subparsers(dest="token_command", required=True)

    p_tok_gen = tok_sub.add_parser("generate", help="Generate and store a 32-byte URL-safe token")
    p_tok_gen.add_argument("--token-env", default=None, help=f"Env var name (default: {DEFAULT_AUTH_TOKEN_ENV})")
    p_tok_gen.add_argument("--dry-run", action="store_true", help="Preview generation without persisting")
    p_tok_gen.add_argument("--json", action="store_true", help="Emit JSON output")
    p_tok_gen.set_defaults(func=cmd_token_generate)

    p_tok_send = tok_sub.add_parser("send", help="Send token to a Tailscale peer via Taildrop")
    p_tok_send.add_argument("peer", help="Tailscale peer name or hostname")
    p_tok_send.add_argument("--token-env", default=None, help=f"Env var name (default: {DEFAULT_AUTH_TOKEN_ENV})")
    p_tok_send.add_argument("--dry-run", action="store_true", help="Preview Taildrop send without sending")
    p_tok_send.add_argument("--json", action="store_true", help="Emit JSON output")
    p_tok_send.set_defaults(func=cmd_token_send)

    p_tok_imp = tok_sub.add_parser("import", help="Import token from Taildrop or a local file")
    p_tok_imp.add_argument("path", nargs="?", default=None, help="Optional path to token file")
    p_tok_imp.add_argument("--token-env", default=None, help=f"Env var name (default: {DEFAULT_AUTH_TOKEN_ENV})")
    p_tok_imp.add_argument("--dry-run", action="store_true", help="Preview import without persisting or deleting")
    p_tok_imp.add_argument("--json", action="store_true", help="Emit JSON output")
    p_tok_imp.set_defaults(func=cmd_token_import)

    p_tok_stat = tok_sub.add_parser("status", help="Show token presence, source, and sha256 fingerprint")
    p_tok_stat.add_argument("--token-env", default=None, help=f"Env var name (default: {DEFAULT_AUTH_TOKEN_ENV})")
    p_tok_stat.add_argument("--json", action="store_true", help="Emit JSON output")
    p_tok_stat.set_defaults(func=cmd_token_status)

    p_status = sub.add_parser("status", help="Show saved config, token fingerprint, and live probe status")
    p_status.add_argument("--no-probe", action="store_true", help="Skip live HTTP reachability probe")
    p_status.add_argument("--timeout", type=float, default=5.0, help="Probe timeout in seconds (default: 5.0)")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(func=cmd_status)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LanNodeError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[lan-node] ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
