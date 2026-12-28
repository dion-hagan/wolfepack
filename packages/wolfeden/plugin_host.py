#!/usr/bin/env python3
"""Isolated subprocess-RPC plugin host for WolfeDen (wp-3qi.3).

Implements the v1 plugin runtime specified in
``docs/specs/wolfeden-plugin-system-spec.md`` (Sections 2, 3, 5, 6, 10):

- **Subprocess-RPC transport:** Persistent worker speaking newline-delimited
  JSON-RPC 2.0 over stdio. ``stdout`` is strictly reserved for RPC frames;
  ``stderr`` is drained asynchronously to secret-scrubbed rotating Zone C
  log files so diagnostics never corrupt RPC framing.
- **OS Containment:**
  - Windows (``win32``): Dedicated Job Object with
    ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` (plus
    ``JOB_OBJECT_LIMIT_PROCESS_MEMORY`` when ``maxRssMb`` is set) so the
    worker and every spawned child CLI die cleanly on stop/terminate/close.
  - POSIX: ``start_new_session=True`` (``setsid``) + ``os.killpg``
    (``SIGTERM -> grace -> SIGKILL``) + ``resource.setrlimit`` where supported.
- **Zone D Secret Injection:** Pluggable :class:`SecretVault` interface
  (with :class:`WindowsDPAPISecretVault` and :class:`InMemorySecretVault`)
  resolving ``{"$secret": "<key>"}`` references declared in
  ``permissions.secrets[]``. Secrets are delivered strictly once inside the
  private stdio ``init`` JSON-RPC message — scrubbed from child ``env``,
  never placed on ``argv``, and redacted from ``stderr`` logs and errors.
- **3-State Hardware-Aware Health & 3/60s Circuit Breaker:** Evaluates
  ``hostRequirements.os``, ``hostRequirements.binaries[]`` (with version
  probes), and ``hostRequirements.hardwareProbes[]``. Missing OS/binary/hardware
  transitions to ``standby_degraded`` with **0 circuit-breaker trips** and
  recovers automatically via :meth:`PluginWorker.probe`. Crashes, RPC
  timeouts, malformed JSON-RPC, or RSS breaches record a fault; **3 faults
  within 60s** open the breaker into ``quarantined``.
- **Trust-Tier Enforcement:** ``sandboxed_rpc`` workers get zero ambient
  host-CLI privileges and issue reverse JSON-RPC callbacks for
  ``core.fs.read`` / ``core.fs.write`` (jailed strictly to the plugin's
  Zone C ``config`` / ``state`` subdirectories) and ``core.net.fetch``
  (enforcing ``permissions.network[]`` allowlist). ``local_trusted`` workers
  require explicit ``local_trusted_approved=True`` (Tier-3 Human flag).
- **Safe Mode:** ``PluginHost(safe_mode=True)`` skips starting non-bundled
  plugins cleanly.

Stdlib-only; zero external dependencies.
"""

from __future__ import annotations

import base64
import collections
import ctypes
import datetime
import ipaddress
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

try:
    import resource as _resource
except ImportError:  # pragma: no cover - Windows
    _resource = None  # type: ignore[assignment]

__all__ = [
    "SCHEMA_VERSION",
    "JSONRPC_VERSION",
    "HEALTH_OK",
    "HEALTH_STANDBY_DEGRADED",
    "HEALTH_FAULTED",
    "HEALTH_QUARANTINED",
    "TRUST_SANDBOXED_RPC",
    "TRUST_LOCAL_TRUSTED",
    "CIRCUIT_MAX_FAULTS",
    "CIRCUIT_WINDOW_S",
    "DEFAULT_STARTUP_TIMEOUT_MS",
    "DEFAULT_RPC_TIMEOUT_MS",
    "DEFAULT_PROBE_TIMEOUT_MS",
    "DEFAULT_SHUTDOWN_GRACE_S",
    "DEFAULT_MAX_LOG_BYTES",
    "DEFAULT_LOG_BACKUP_COUNT",
    "DEFAULT_MAX_IN_FLIGHT",
    "PluginHostError",
    "PluginSecurityError",
    "PluginRPCError",
    "PluginTimeoutError",
    "PluginProtocolError",
    "PluginQuarantinedError",
    "PluginUnavailableError",
    "SecretVault",
    "InMemorySecretVault",
    "WindowsDPAPISecretVault",
    "OSSecretVault",
    "is_secret_ref",
    "resolve_secret_refs",
    "BinaryRequirement",
    "HardwareProbe",
    "HostRequirements",
    "RuntimeConfig",
    "PermissionsConfig",
    "PluginSpec",
    "PluginHealth",
    "PluginWorker",
    "PluginHost",
    "is_host_allowed",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "wolfeden-plugin.v1"
JSONRPC_VERSION = "2.0"

HEALTH_OK = "ok"
HEALTH_STANDBY_DEGRADED = "standby_degraded"
HEALTH_FAULTED = "faulted"
HEALTH_QUARANTINED = "quarantined"

TRUST_SANDBOXED_RPC = "sandboxed_rpc"
TRUST_LOCAL_TRUSTED = "local_trusted"
_VALID_TRUST_TIERS = frozenset({TRUST_SANDBOXED_RPC, TRUST_LOCAL_TRUSTED})

CIRCUIT_MAX_FAULTS = 3
CIRCUIT_WINDOW_S = 60.0

DEFAULT_STARTUP_TIMEOUT_MS = 3000
DEFAULT_RPC_TIMEOUT_MS = 5000
DEFAULT_PROBE_TIMEOUT_MS = 1500
DEFAULT_SHUTDOWN_GRACE_S = 2.0
DEFAULT_MAX_LOG_BYTES = 1_048_576
DEFAULT_LOG_BACKUP_COUNT = 3
DEFAULT_MAX_IN_FLIGHT = 8
DEFAULT_MAX_FRAME_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_FETCH_BYTES = 4 * 1024 * 1024

_ALLOWED_FS_SUBDIRS = frozenset({"config", "state"})
_DEFAULT_SEMVER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
# Security validation patterns (wp-3qi.3 review): all matched with fullmatch()
# so a trailing newline can never sneak past an anchored "$".
_SAFE_BINARY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_SAFE_VERSION_FLAG_RE = re.compile(r"--[A-Za-z][A-Za-z0-9_-]*")
_PLUGIN_ID_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_WIN_UNSAFE_COMPONENT_RE = re.compile(r'[<>:"|?*\x00-\x1f\\]')
_SECRET_ENV_RE = re.compile(
    r"(SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL|AUTH)",
    re.IGNORECASE,
)
_WINDOWS_SAFE_ENV_KEYS = (
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "LANG",
    "LC_ALL",
)
_POSIX_SAFE_ENV_KEYS = (
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TZ",
)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class PluginHostError(Exception):
    """Base error raised by the WolfeDen plugin host."""


class PluginSecurityError(PluginHostError):
    """Raised when a trust-tier, fs-jail, network-allowlist, or secret rule fails."""


class PluginRPCError(PluginHostError):
    """Raised when a worker returns a JSON-RPC 2.0 error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class PluginTimeoutError(PluginHostError):
    """Raised when worker startup or an RPC call exceeds its deadline."""


class PluginProtocolError(PluginHostError):
    """Raised when a worker emits malformed JSON-RPC or closes stdout unexpectedly."""


class PluginQuarantinedError(PluginHostError):
    """Raised when calling or starting a quarantined plugin."""


class PluginUnavailableError(PluginHostError):
    """Raised when calling a plugin that is stopped or standby_degraded."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _current_os_name() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def _parse_semver(text: str) -> tuple[int, int, int] | None:
    match = _DEFAULT_SEMVER_RE.search(str(text or ""))
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )


def _validate_path_component(comp: str, *, what: str = "path") -> None:
    """Reject path components Windows silently normalizes or forbids.

    Windows strips trailing dots and spaces (``foo.`` -> ``foo``, ``foo `` ->
    ``foo``), treats ``.`` / ``..`` specially, and forbids ``<>:"|?*\\`` plus
    control characters in filenames. Accepting such components would let a
    plugin smuggle a *different* target past jail / registry checks, so they
    are denied outright (wp-3qi.3 review item 6).
    """
    if (
        not comp
        or comp.strip() == ""  # whitespace-only component
        or comp.strip(".") == ""  # dot-only: ".", "..", "..."
        or comp != comp.strip(" .")  # leading/trailing dots or spaces
        or _WIN_UNSAFE_COMPONENT_RE.search(comp)
    ):
        raise PluginSecurityError(f"Unsafe {what} component {comp!r}")


def _validate_plugin_id(plugin_id: str) -> None:
    """Validate a plugin id: safe dotted tokens only, never a path."""
    if not plugin_id or len(plugin_id) > 128 or "\x00" in plugin_id:
        raise PluginSecurityError(f"Invalid plugin id: {plugin_id!r}")
    if "/" in plugin_id or "\\" in plugin_id:
        raise PluginSecurityError(f"Plugin id contains path separators: {plugin_id!r}")
    for comp in plugin_id.split("."):
        if not _PLUGIN_ID_COMPONENT_RE.fullmatch(comp):
            raise PluginSecurityError(
                f"Unsafe plugin id component {comp!r} in {plugin_id!r}"
            )


def _version_probe_policy_ok(req: BinaryRequirement) -> bool:
    """Policy gate for executing a binary version probe (wp-3qi.3 review item 1).

    A probe may run ONLY for ``local_trusted`` plugins and ONLY when the binary
    name is a bare safe token (no separators, traversal, trailing dots, or
    shell metacharacters) and every version arg is a strict ``--flag`` (no
    value, space, or metacharacter). ``sandboxed_rpc`` plugins never reach a
    probe at all -- presence via ``shutil.which`` is their only check.
    """
    name = req.name
    if not name or not _SAFE_BINARY_NAME_RE.fullmatch(name) or name.endswith("."):
        return False
    args = req.version_args
    if not args:
        return False
    return all(_SAFE_VERSION_FLAG_RE.fullmatch(str(a)) for a in args)


def _build_probe_env() -> dict[str, str]:
    """Minimal scrubbed environment for version probes (no ambient secrets)."""
    env: dict[str, str] = {}
    keys = _WINDOWS_SAFE_ENV_KEYS if sys.platform == "win32" else _POSIX_SAFE_ENV_KEYS
    for key in keys:
        val = os.environ.get(key)
        if val is not None and not _SECRET_ENV_RE.search(key):
            env[key] = val
    return env


def _force_kill_proc(proc: subprocess.Popen[bytes] | None) -> None:
    """Kill a just-spawned process that could not be contained; close its pipes.

    Used when containment creation/attach fails *after* ``Popen`` already
    spawned the worker (wp-3qi.3 review item 2) and on probe timeouts, so no
    orphan uncontained process can survive.
    """
    if proc is None:
        return
    try:
        proc.kill()
    except Exception:  # best effort: the process may have already exited
        pass
    if sys.platform != "win32":
        # start_new_session=True => the child leads its own process group.
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Zone D Secret Vault
# ---------------------------------------------------------------------------


class SecretVault(ABC):
    """Abstract interface for Zone D secret storage."""

    @abstractmethod
    def get_secret(self, key: str) -> str | None:
        """Return the plaintext secret for ``key``, or ``None`` if absent."""

    def set_secret(self, key: str, value: str) -> None:  # pragma: no cover - optional
        raise NotImplementedError("This vault is read-only")

    def delete_secret(self, key: str) -> None:  # pragma: no cover - optional
        raise NotImplementedError("This vault is read-only")


class InMemorySecretVault(SecretVault):
    """Thread-safe in-memory Zone D vault (for tests and ephemeral sandboxes)."""

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, str] = {}
        if initial:
            for k, v in initial.items():
                self._data[str(k)] = str(v)

    def get_secret(self, key: str) -> str | None:
        with self._lock:
            return self._data.get(str(key))

    def set_secret(self, key: str, value: str) -> None:
        with self._lock:
            self._data[str(key)] = str(value)

    def delete_secret(self, key: str) -> None:
        with self._lock:
            self._data.pop(str(key), None)

    def __repr__(self) -> str:
        with self._lock:
            return f"InMemorySecretVault(keys={sorted(self._data.keys())!r})"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_available() -> bool:
    return sys.platform == "win32" and hasattr(ctypes, "windll")


def _dpapi_protect(plaintext: bytes) -> bytes:
    if not _dpapi_available():
        raise PluginSecurityError("Windows DPAPI is not available on this platform")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "wolfeden-plugin-secret",
        None,
        None,
        None,
        0x1,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise PluginSecurityError(f"CryptProtectData failed: err={ctypes.GetLastError()}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if not _dpapi_available():
        raise PluginSecurityError("Windows DPAPI is not available on this platform")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x1,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise PluginSecurityError(f"CryptUnprotectData failed: err={ctypes.GetLastError()}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


class WindowsDPAPISecretVault(SecretVault):
    """Windows DPAPI-backed Zone D secret store.

    Stores only DPAPI-encrypted binary blobs on disk under ``vault_dir``
    (never plaintext). Secret key names are restricted to safe identifier
    characters to avoid path traversal.
    """

    _SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")

    def __init__(self, vault_dir: pathlib.Path) -> None:
        self._vault_dir = pathlib.Path(vault_dir)
        self._lock = threading.Lock()

    def _blob_path(self, key: str) -> pathlib.Path:
        if not key or ".." in key or not self._SAFE_KEY_RE.match(key):
            raise PluginSecurityError(f"Invalid secret key name: {key!r}")
        return self._vault_dir / f"{key}.dpapi"

    def get_secret(self, key: str) -> str | None:
        path = self._blob_path(key)
        with self._lock:
            if not path.is_file():
                return None
            encrypted = path.read_bytes()
        return _dpapi_unprotect(encrypted).decode("utf-8")

    def set_secret(self, key: str, value: str) -> None:
        path = self._blob_path(key)
        encrypted = _dpapi_protect(str(value).encode("utf-8"))
        with self._lock:
            self._vault_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".dpapi.tmp")
            with open(tmp, "wb") as fh:
                fh.write(encrypted)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)

    def delete_secret(self, key: str) -> None:
        path = self._blob_path(key)
        with self._lock:
            try:
                path.unlink()
            except FileNotFoundError:
                pass


class OSSecretVault(SecretVault):
    """Default OS vault adapter: DPAPI on Windows, explicit no-op vault elsewhere."""

    def __init__(self, vault_dir: pathlib.Path | None = None) -> None:
        if _dpapi_available() and vault_dir is not None:
            self._backend: SecretVault = WindowsDPAPISecretVault(vault_dir)
        else:
            self._backend = InMemorySecretVault()

    def get_secret(self, key: str) -> str | None:
        return self._backend.get_secret(key)

    def set_secret(self, key: str, value: str) -> None:
        self._backend.set_secret(key, value)

    def delete_secret(self, key: str) -> None:
        self._backend.delete_secret(key)


def is_secret_ref(value: Any) -> bool:
    """Return True iff ``value`` is a ``{"$secret": "<key>"}`` reference object."""
    return (
        isinstance(value, Mapping)
        and len(value) == 1
        and "$secret" in value
        and isinstance(value["$secret"], str)
        and bool(value["$secret"])
    )


def resolve_secret_refs(
    value: Any,
    allowed_keys: frozenset[str],
    vault: SecretVault,
    collected: list[str] | None = None,
) -> Any:
    """Recursively resolve ``{"$secret": "<key>"}`` objects inside ``value``.

    Only keys explicitly listed in ``allowed_keys`` (from ``permissions.secrets``)
    may be resolved; any undeclared reference raises :class:`PluginSecurityError`.
    Resolved plaintext values are appended to ``collected`` (if provided) so the
    host's stderr scrubber can redact accidental echoes.
    """
    if is_secret_ref(value):
        key = value["$secret"]
        if key not in allowed_keys:
            raise PluginSecurityError(
                f"Undeclared secret reference {key!r} (not in permissions.secrets)"
            )
        secret = vault.get_secret(key)
        if secret is None:
            raise PluginSecurityError(f"Secret {key!r} not found in Zone D vault")
        if collected is not None and secret:
            collected.append(secret)
        return secret
    if isinstance(value, Mapping):
        return {
            k: resolve_secret_refs(v, allowed_keys, vault, collected)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [resolve_secret_refs(item, allowed_keys, vault, collected) for item in value]
    return value


class _SecretScrubber:
    """Redacts known plaintext secret values from diagnostic logs and error text."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: list[str] = []

    def update(self, values: list[str]) -> None:
        with self._lock:
            unique = {v for v in values if isinstance(v, str) and v}
            # Replace longest-first so substrings cannot leave partial leaks.
            self._secrets = sorted(unique, key=len, reverse=True)

    def clear(self) -> None:
        with self._lock:
            self._secrets = []

    def scrub(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            secrets = self._secrets
        if not secrets:
            return text
        result = text
        for secret in secrets:
            if secret in result:
                result = result.replace(secret, "[REDACTED_SECRET]")
        return result


# ---------------------------------------------------------------------------
# Rotating Zone C stderr log writer
# ---------------------------------------------------------------------------


class _RotatingLogWriter:
    """Thread-safe size-rotating UTF-8 log writer with secret scrubbing."""

    def __init__(
        self,
        log_path: pathlib.Path,
        scrubber: _SecretScrubber,
        max_bytes: int = DEFAULT_MAX_LOG_BYTES,
        backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    ) -> None:
        self.log_path = pathlib.Path(log_path)
        self._scrubber = scrubber
        self.max_bytes = max(256, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self._lock = threading.Lock()

    def write_line(self, line: str) -> None:
        scrubbed = self._scrubber.scrub(line.rstrip("\r\n"))
        payload = f"{scrubbed}\n".encode("utf-8", errors="replace")
        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            current_size = self.log_path.stat().st_size if self.log_path.exists() else 0
            if current_size > 0 and current_size + len(payload) > self.max_bytes:
                self._rotate_locked()
            with open(self.log_path, "ab") as fh:
                fh.write(payload)

    def _rotate_locked(self) -> None:
        if self.backup_count == 0:
            try:
                self.log_path.unlink()
            except FileNotFoundError:
                pass
            return
        oldest = self.log_path.with_name(f"{self.log_path.name}.{self.backup_count}")
        if oldest.exists():
            try:
                oldest.unlink()
            except OSError:
                pass
        for idx in range(self.backup_count - 1, 0, -1):
            src = self.log_path.with_name(f"{self.log_path.name}.{idx}")
            dst = self.log_path.with_name(f"{self.log_path.name}.{idx + 1}")
            if src.exists():
                os.replace(src, dst)
        if self.log_path.exists():
            os.replace(self.log_path, self.log_path.with_name(f"{self.log_path.name}.1"))


# ---------------------------------------------------------------------------
# Manifest data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BinaryRequirement:
    name: str
    version_args: tuple[str, ...] = ("--version",)
    version_regex: str | None = None
    min_version: str | None = None
    install_hint: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BinaryRequirement:
        vargs = raw.get("versionArgs")
        if vargs is None:
            vargs_tuple: tuple[str, ...] = ("--version",)
        else:
            vargs_tuple = tuple(str(a) for a in vargs)
        return cls(
            name=str(raw["name"]),
            version_args=vargs_tuple,
            version_regex=str(raw["versionRegex"]) if raw.get("versionRegex") else None,
            min_version=str(raw["minVersion"]) if raw.get("minVersion") else None,
            install_hint=str(raw.get("installHint") or ""),
        )


@dataclass(frozen=True)
class HardwareProbe:
    probe_id: str
    kind: str = "rpc"
    method: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    timeout_ms: int = DEFAULT_PROBE_TIMEOUT_MS

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> HardwareProbe:
        return cls(
            probe_id=str(raw.get("id") or raw.get("method") or "probe"),
            kind=str(raw.get("kind") or "rpc"),
            method=str(raw.get("method") or ""),
            params=dict(raw.get("params") or {}),
            timeout_ms=int(raw.get("timeoutMs") or DEFAULT_PROBE_TIMEOUT_MS),
        )


@dataclass(frozen=True)
class HostRequirements:
    os_list: tuple[str, ...] = ()
    binaries: tuple[BinaryRequirement, ...] = ()
    hardware_probes: tuple[HardwareProbe, ...] = ()
    offline_policy: str = HEALTH_STANDBY_DEGRADED

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> HostRequirements:
        if not raw:
            return cls()
        return cls(
            os_list=tuple(str(x).lower() for x in (raw.get("os") or ())),
            binaries=tuple(BinaryRequirement.from_dict(b) for b in (raw.get("binaries") or ())),
            hardware_probes=tuple(
                HardwareProbe.from_dict(p) for p in (raw.get("hardwareProbes") or ())
            ),
            offline_policy=str(raw.get("offlinePolicy") or HEALTH_STANDBY_DEGRADED),
        )


@dataclass(frozen=True)
class RuntimeConfig:
    entry: str = ""
    command: tuple[str, ...] = ()
    startup_timeout_ms: int = DEFAULT_STARTUP_TIMEOUT_MS
    timeout_ms: int = DEFAULT_RPC_TIMEOUT_MS
    max_rss_mb: int | None = None
    max_in_flight: int = DEFAULT_MAX_IN_FLIGHT

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> RuntimeConfig:
        if not raw:
            return cls()
        cmd = raw.get("command")
        max_rss = raw.get("maxRssMb")
        return cls(
            entry=str(raw.get("entry") or ""),
            command=tuple(str(x) for x in cmd) if cmd else (),
            startup_timeout_ms=int(raw.get("startupTimeoutMs") or DEFAULT_STARTUP_TIMEOUT_MS),
            timeout_ms=int(raw.get("timeoutMs") or DEFAULT_RPC_TIMEOUT_MS),
            max_rss_mb=int(max_rss) if max_rss is not None and int(max_rss) > 0 else None,
            max_in_flight=max(1, int(raw.get("maxInFlight") or DEFAULT_MAX_IN_FLIGHT)),
        )


@dataclass(frozen=True)
class PermissionsConfig:
    fs_zone_c: frozenset[str] = frozenset()
    network: tuple[str, ...] = ()
    secrets: frozenset[str] = frozenset()
    core_read_scopes: frozenset[str] = frozenset()
    core_write_scopes: frozenset[str] = frozenset()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> PermissionsConfig:
        if not raw:
            return cls()
        return cls(
            fs_zone_c=frozenset(str(x) for x in (raw.get("fsZoneC") or ())),
            network=tuple(str(x) for x in (raw.get("network") or ())),
            secrets=frozenset(str(x) for x in (raw.get("secrets") or ())),
            core_read_scopes=frozenset(str(x) for x in (raw.get("coreReadScopes") or ())),
            core_write_scopes=frozenset(str(x) for x in (raw.get("coreWriteScopes") or ())),
        )


@dataclass
class PluginSpec:
    plugin_id: str
    name: str
    version: str
    plugin_dir: pathlib.Path
    zone_c_dir: pathlib.Path
    trust_tier: str = TRUST_SANDBOXED_RPC
    origin: str = "local"
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    host_requirements: HostRequirements = field(default_factory=HostRequirements)
    permissions: PermissionsConfig = field(default_factory=PermissionsConfig)
    config: dict[str, Any] = field(default_factory=dict)
    local_trusted_approved: bool = False
    bundled: bool = False
    max_log_bytes: int = DEFAULT_MAX_LOG_BYTES
    log_backup_count: int = DEFAULT_LOG_BACKUP_COUNT
    raw_manifest: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.plugin_dir = pathlib.Path(self.plugin_dir)
        self.zone_c_dir = pathlib.Path(self.zone_c_dir)
        if self.trust_tier not in _VALID_TRUST_TIERS:
            raise PluginSecurityError(f"Unsupported trustTier: {self.trust_tier!r}")
        # SECURITY (wp-3qi.3 review item 6): ids become path components and
        # thread/log names -- reject anything Windows normalizes or forbids.
        _validate_plugin_id(self.plugin_id)

    @classmethod
    def from_manifest(
        cls,
        manifest: Mapping[str, Any],
        *,
        plugin_dir: pathlib.Path,
        zone_c_dir: pathlib.Path,
        config: Mapping[str, Any] | None = None,
        local_trusted_approved: bool = False,
        bundled: bool = False,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
        log_backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    ) -> PluginSpec:
        plugin_id = str(manifest.get("id") or "").strip()
        if not plugin_id:
            raise PluginHostError("Manifest missing required 'id'")
        origin = str(manifest.get("origin") or "local")
        trust_tier = str(manifest.get("trustTier") or TRUST_SANDBOXED_RPC)
        return cls(
            plugin_id=plugin_id,
            name=str(manifest.get("name") or plugin_id),
            version=str(manifest.get("version") or "0.0.0"),
            plugin_dir=pathlib.Path(plugin_dir),
            zone_c_dir=pathlib.Path(zone_c_dir),
            trust_tier=trust_tier,
            origin=origin,
            runtime=RuntimeConfig.from_dict(manifest.get("runtime")),
            host_requirements=HostRequirements.from_dict(manifest.get("hostRequirements")),
            permissions=PermissionsConfig.from_dict(manifest.get("permissions")),
            config=dict(config or {}),
            local_trusted_approved=bool(local_trusted_approved),
            # SECURITY (wp-3qi.3 review item 3): trust ONLY the caller-supplied
            # bundled flag (authoritative host registry / directory check).
            # A manifest's self-declared origin must NEVER bypass --safe-mode.
            bundled=bool(bundled),
            max_log_bytes=max_log_bytes,
            log_backup_count=log_backup_count,
            raw_manifest=dict(manifest),
        )


@dataclass
class PluginHealth:
    plugin_id: str
    state: str = HEALTH_STANDBY_DEGRADED
    reason: str = "not_started"
    install_hint: str = ""
    missing_binaries: list[str] = field(default_factory=list)
    failed_probes: list[str] = field(default_factory=list)
    fault_count_window: int = 0
    last_fault: str = ""
    last_error: str = ""
    last_probe_at: str | None = None
    updated_at: str = field(default_factory=_utc_now_iso)
    rss_mb: float | None = None
    pid: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pluginId": self.plugin_id,
            "state": self.state,
            "reason": self.reason,
            "installHint": self.install_hint,
            "missingBinaries": list(self.missing_binaries),
            "failedProbes": list(self.failed_probes),
            "faultCountWindow": self.fault_count_window,
            "lastFault": self.last_fault,
            "lastError": self.last_error,
            "lastProbeAt": self.last_probe_at,
            "updatedAt": self.updated_at,
            "rssMb": self.rss_mb,
            "pid": self.pid,
        }


# ---------------------------------------------------------------------------
# OS Containment: Windows Job Objects & POSIX process groups
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    from ctypes import wintypes

    _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_VM_READ = 0x0010

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _k32 = ctypes.windll.kernel32
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL


class _WindowsJobContainment:
    """Containment wrapper using a Windows Job Object."""

    def __init__(self, max_rss_mb: int | None = None) -> None:
        self._handle: int | None = None
        self._pid: int | None = None
        self._lock = threading.Lock()
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            raise PluginHostError(f"CreateJobObjectW failed: err={ctypes.GetLastError()}")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if max_rss_mb is not None and max_rss_mb > 0:
            flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            info.ProcessMemoryLimit = int(max_rss_mb) * 1024 * 1024
        info.BasicLimitInformation.LimitFlags = flags
        ok = _k32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.GetLastError()
            _k32.CloseHandle(job)
            raise PluginHostError(f"SetInformationJobObject failed: err={err}")
        self._handle = int(job)

    def attach(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            if not self._handle:
                raise PluginHostError("Job Object already closed")
            self._pid = proc.pid
            proc_handle = getattr(proc, "_handle", None)
            opened_handle = None
            target_handle = None
            if proc_handle:
                target_handle = int(proc_handle)
            else:
                opened_handle = _k32.OpenProcess(
                    _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, proc.pid
                )
                if not opened_handle:
                    raise PluginHostError(
                        f"OpenProcess({proc.pid}) failed: err={ctypes.GetLastError()}"
                    )
                target_handle = int(opened_handle)
            try:
                ok = _k32.AssignProcessToJobObject(self._handle, target_handle)
                if not ok:
                    raise PluginHostError(
                        f"AssignProcessToJobObject({proc.pid}) failed: err={ctypes.GetLastError()}"
                    )
            finally:
                if opened_handle:
                    _k32.CloseHandle(opened_handle)

    def get_rss_mb(self) -> float | None:
        with self._lock:
            pid = self._pid
        if not pid:
            return None
        proc_h = _k32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ, False, pid
        )
        if not proc_h:
            return None
        try:
            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if _k32.K32GetProcessMemoryInfo(proc_h, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024 * 1024), 2)
            return None
        finally:
            _k32.CloseHandle(proc_h)

    def terminate(self, proc: subprocess.Popen[bytes] | None, grace_s: float = 2.0) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
        if handle:
            try:
                _k32.TerminateJobObject(handle, 1)
            except Exception:
                pass
            finally:
                try:
                    _k32.CloseHandle(handle)
                except Exception:
                    pass
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=max(0.1, grace_s))
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
        if handle:
            try:
                _k32.CloseHandle(handle)
            except Exception:
                pass


class _PosixProcessGroupContainment:
    """Containment wrapper using POSIX process groups (``setsid`` + ``killpg``)."""

    def __init__(self, max_rss_mb: int | None = None) -> None:
        self._max_rss_mb = max_rss_mb
        self._pgid: int | None = None
        self._pid: int | None = None

    def make_preexec(self) -> Callable[[], None] | None:
        max_rss_mb = self._max_rss_mb
        if _resource is None or not max_rss_mb:
            return None

        def _apply_limits() -> None:
            limit_bytes = int(max_rss_mb) * 1024 * 1024
            try:
                _resource.setrlimit(_resource.RLIMIT_AS, (limit_bytes, limit_bytes))
            except (ValueError, OSError):
                pass

        return _apply_limits

    def attach(self, proc: subprocess.Popen[bytes]) -> None:
        self._pid = proc.pid
        try:
            self._pgid = os.getpgid(proc.pid)
        except OSError:
            self._pgid = proc.pid

    def get_rss_mb(self) -> float | None:
        if not self._pid:
            return None
        statm = pathlib.Path(f"/proc/{self._pid}/statm")
        if statm.is_file():
            try:
                rss_pages = int(statm.read_text(encoding="ascii").split()[1])
                page_size = os.sysconf("SC_PAGE_SIZE")
                return round((rss_pages * page_size) / (1024 * 1024), 2)
            except (OSError, ValueError, IndexError):
                return None
        return None

    def terminate(self, proc: subprocess.Popen[bytes] | None, grace_s: float = 2.0) -> None:
        pgid = self._pgid
        self._pgid = None
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=max(0.05, float(grace_s)))
            except subprocess.TimeoutExpired:
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
        elif pgid is not None:
            # Ensure lingering descendants in the group are killed even if leader exited.
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def close(self) -> None:
        self._pgid = None


def _create_containment(max_rss_mb: int | None) -> Any:
    if sys.platform == "win32":
        return _WindowsJobContainment(max_rss_mb=max_rss_mb)
    return _PosixProcessGroupContainment(max_rss_mb=max_rss_mb)


# ---------------------------------------------------------------------------
# Network allowlist & FS jail helpers
# ---------------------------------------------------------------------------


def is_host_allowed(url: str, allowlist: tuple[str, ...] | list[str]) -> bool:
    """Return True iff ``url`` matches at least one entry in ``allowlist``.

    Supports:
    - CIDR blocks (e.g. ``"192.168.1.0/24"``, ``"127.0.0.0/8"``, ``"::1/128"``)
    - Exact IP addresses (e.g. ``"127.0.0.1"``)
    - Exact hostnames (e.g. ``"api.example.com"``) and ``host:port``
    - Wildcard subdomains (e.g. ``"*.example.com"``)
    """
    if not allowlist:
        return False
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80

    parsed_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        parsed_ip = ipaddress.ip_address(host)
    except ValueError:
        parsed_ip = None

    for raw_entry in allowlist:
        entry = str(raw_entry).strip().lower()
        if not entry:
            continue
        if "/" in entry:
            if parsed_ip is None:
                continue
            try:
                net = ipaddress.ip_network(entry, strict=False)
                if parsed_ip in net:
                    return True
            except ValueError:
                continue
            continue

        entry_host = entry
        entry_port: int | None = None
        if entry.startswith("[") and "]:" in entry:
            bracket_end = entry.find("]:")
            entry_host = entry[1:bracket_end]
            try:
                entry_port = int(entry[bracket_end + 2 :])
            except ValueError:
                continue
        elif entry.count(":") == 1:
            eh, ep = entry.split(":", 1)
            entry_host = eh
            try:
                entry_port = int(ep)
            except ValueError:
                continue
        entry_host = entry_host.strip("[]").rstrip(".")

        if entry_port is not None and entry_port != port:
            continue
        if entry_host.startswith("*."):
            suffix = entry_host[1:]  # ".example.com"
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == entry_host:
            return True
    return False


def _resolve_jailed_zone_c_path(
    zone_c_dir: pathlib.Path,
    allowed_subdirs: frozenset[str],
    rel_path: str,
) -> pathlib.Path:
    """Resolve a plugin-supplied relative path inside Zone C ``config``/``state``.

    Strictly rejects absolute paths, drive letters, null bytes, ``..``
    components, undeclared subdirs, and symlink escapes.
    """
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        raise PluginSecurityError("Invalid filesystem path")
    # Normalize slashes and check absolute / drive-qualified forms.
    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise PluginSecurityError(f"Absolute path denied: {rel_path!r}")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if not parts:
        raise PluginSecurityError(f"Empty path denied: {rel_path!r}")
    if any(p == ".." for p in parts):
        raise PluginSecurityError(f"Path traversal denied: {rel_path!r}")
    # SECURITY (wp-3qi.3 review item 6): reject components Windows silently
    # normalizes (trailing dots/spaces, dot-only names) or forbids in filenames.
    for p in parts:
        _validate_path_component(p, what="Zone C path")
    subdir = parts[0]
    if subdir not in _ALLOWED_FS_SUBDIRS or subdir not in allowed_subdirs:
        raise PluginSecurityError(
            f"Zone C subdir {subdir!r} not permitted (allowed: {sorted(allowed_subdirs & _ALLOWED_FS_SUBDIRS)})"
        )
    if len(parts) < 2:
        raise PluginSecurityError(f"Target path must name a file inside {subdir!r}")

    subdir_root = (zone_c_dir / subdir).resolve(strict=False)
    target = subdir_root.joinpath(*parts[1:]).resolve(strict=False)
    try:
        target.relative_to(subdir_root)
    except ValueError as exc:
        raise PluginSecurityError(f"Path escapes Zone C jail: {rel_path!r}") from exc
    if target == subdir_root:
        raise PluginSecurityError(f"Cannot access Zone C subdir root directly: {rel_path!r}")
    return target


class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowlist: tuple[str, ...]) -> None:
        self._allowlist = allowlist

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not is_host_allowed(newurl, self._allowlist):
            raise PluginSecurityError(f"Redirect target blocked by network allowlist: {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_http_fetcher(
    url: str,
    method: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout_s: float,
    allowlist: tuple[str, ...],
) -> dict[str, Any]:
    opener = urllib.request.build_opener(_AllowlistRedirectHandler(allowlist))
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            data = resp.read(DEFAULT_MAX_FETCH_BYTES)
            return {
                "status": int(resp.status),
                "headers": dict(resp.headers.items()),
                "body": data.decode("utf-8", errors="replace"),
            }
    except urllib.error.HTTPError as exc:
        data = exc.read(DEFAULT_MAX_FETCH_BYTES) if exc.fp is not None else b""
        return {
            "status": int(exc.code),
            "headers": dict(exc.headers.items()) if exc.headers else {},
            "body": data.decode("utf-8", errors="replace"),
        }


# ---------------------------------------------------------------------------
# Environment scrubbing
# ---------------------------------------------------------------------------


def _build_child_env(
    spec: PluginSpec,
    secret_values: list[str],
) -> dict[str, str]:
    """Construct a scrubbed environment for a plugin worker process."""
    secret_keys_upper = {k.upper() for k in spec.permissions.secrets}
    secret_value_set = {v for v in secret_values if v}

    if spec.trust_tier == TRUST_SANDBOXED_RPC:
        env: dict[str, str] = {}
        keys = _WINDOWS_SAFE_ENV_KEYS if sys.platform == "win32" else _POSIX_SAFE_ENV_KEYS
        for key in keys:
            val = os.environ.get(key)
            if val is not None and val not in secret_value_set:
                env[key] = val
    else:
        env = {}
        for key, val in os.environ.items():
            if key.upper() in secret_keys_upper:
                continue
            if _SECRET_ENV_RE.search(key):
                continue
            if val in secret_value_set:
                continue
            env[key] = val

    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


# ---------------------------------------------------------------------------
# Pending RPC tracking
# ---------------------------------------------------------------------------


class _PendingRPC:
    __slots__ = ("event", "result", "error", "has_response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.has_response = False

    def resolve(self, value: Any) -> None:
        self.result = value
        self.has_response = True
        self.event.set()

    def reject(self, exc: BaseException) -> None:
        self.error = exc
        self.has_response = True
        self.event.set()


# ---------------------------------------------------------------------------
# PluginWorker: single isolated subprocess-RPC worker
# ---------------------------------------------------------------------------


class PluginWorker:
    """Manages one isolated plugin worker subprocess, containment, health, and RPC."""

    def __init__(
        self,
        spec: PluginSpec,
        *,
        vault: SecretVault | None = None,
        http_fetcher: Callable[..., dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
        circuit_max_faults: int = CIRCUIT_MAX_FAULTS,
        circuit_window_s: float = CIRCUIT_WINDOW_S,
        event_sink: Callable[[str, str, Any], None] | None = None,
    ) -> None:
        self.spec = spec
        self._vault = vault if vault is not None else InMemorySecretVault()
        self._http_fetcher = http_fetcher or _default_http_fetcher
        self._clock = clock or time.monotonic
        self._circuit_max_faults = max(1, int(circuit_max_faults))
        self._circuit_window_s = max(1.0, float(circuit_window_s))
        self._event_sink = event_sink

        self._scrubber = _SecretScrubber()
        self._log_path = spec.zone_c_dir / "logs" / "worker.log"
        self._log_writer = _RotatingLogWriter(
            self._log_path,
            self._scrubber,
            max_bytes=spec.max_log_bytes,
            backup_count=spec.log_backup_count,
        )

        self._state_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._fault_timestamps: collections.deque[float] = collections.deque()
        self._pending: dict[int, _PendingRPC] = {}
        self._next_id = 1
        self._inflight = threading.Semaphore(spec.runtime.max_in_flight)

        self._proc: subprocess.Popen[bytes] | None = None
        self._containment: Any = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stopping = False
        # Serializes start()/respawn so a second spawn can never orphan the
        # first worker's process handle and containment (wp-3qi.3 review item 5).
        self._lifecycle_lock = threading.Lock()

        self._health = PluginHealth(plugin_id=spec.plugin_id)

    @property
    def log_path(self) -> pathlib.Path:
        return self._log_path

    def get_health(self) -> PluginHealth:
        with self._state_lock:
            self._prune_faults_locked()
            self._health.fault_count_window = len(self._fault_timestamps)
            if self._containment is not None and self._proc is not None and self._proc.poll() is None:
                self._health.rss_mb = self._containment.get_rss_mb()
                self._health.pid = self._proc.pid
            else:
                self._health.pid = None
            return PluginHealth(
                plugin_id=self._health.plugin_id,
                state=self._health.state,
                reason=self._health.reason,
                install_hint=self._health.install_hint,
                missing_binaries=list(self._health.missing_binaries),
                failed_probes=list(self._health.failed_probes),
                fault_count_window=self._health.fault_count_window,
                last_fault=self._health.last_fault,
                last_error=self._health.last_error,
                last_probe_at=self._health.last_probe_at,
                updated_at=self._health.updated_at,
                rss_mb=self._health.rss_mb,
                pid=self._health.pid,
            )

    def _is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    # -- Host requirement checks -------------------------------------------

    def _check_os_and_binaries(self) -> tuple[bool, str, list[str], str]:
        req = self.spec.host_requirements
        cur_os = _current_os_name()
        if req.os_list and cur_os not in req.os_list:
            return (False, f"unsupported_os:{cur_os}", [], "")

        missing: list[str] = []
        hints: list[str] = []
        for b in req.binaries:
            found = shutil.which(b.name)
            if not found:
                missing.append(b.name)
                if b.install_hint:
                    hints.append(b.install_hint)
                continue
            if not b.min_version:
                continue
            if self.spec.trust_tier == TRUST_SANDBOXED_RPC:
                # SECURITY (wp-3qi.3 review item 1): sandboxed_rpc workers must
                # NEVER execute a binary version probe. Presence via
                # shutil.which is the only check performed; a declared
                # minVersion is treated as unverified, never executed for.
                self._log_writer.write_line(
                    f"[host] security: version probe skipped for {b.name!r} "
                    "(sandboxed_rpc tier never executes binaries for probes)"
                )
                continue
            if not _version_probe_policy_ok(b):
                # SECURITY (wp-3qi.3 review item 1): hostile or unverifiable
                # requirement (path-y name, trailing dot, non --flag args).
                # Refuse to execute; treat as missing so the plugin lands in
                # standby_degraded with zero circuit-breaker trips.
                self._log_writer.write_line(
                    f"[host] security: version probe DENIED for {b.name!r} "
                    f"args={list(b.version_args)!r} (unsafe BinaryRequirement)"
                )
                missing.append(f"{b.name}>={b.min_version}")
                if b.install_hint:
                    hints.append(b.install_hint)
                continue
            if not self._probe_binary_version(found, b):
                missing.append(f"{b.name}>={b.min_version}")
                if b.install_hint:
                    hints.append(b.install_hint)
        if missing:
            return (False, "missing_binaries", missing, "; ".join(hints))
        return (True, "ok", [], "")

    def _probe_binary_version(self, path: str, req: BinaryRequirement) -> bool:
        """Run a contained, scrubbed-env, bounded-timeout version probe.

        Only ever reached for ``local_trusted`` plugins whose
        :class:`BinaryRequirement` passed :func:`_version_probe_policy_ok`
        (bare safe-token name, strict ``--flag`` args only). The probe runs
        inside OS containment (Windows Job Object / POSIX process group) with
        a minimal environment and a hard timeout; on any failure the probe
        process is killed so nothing uncontained survives.
        """
        min_ver = _parse_semver(req.min_version or "")
        if min_ver is None:
            return True
        if not _version_probe_policy_ok(req):
            return False
        timeout_s = max(0.25, DEFAULT_PROBE_TIMEOUT_MS / 1000.0)
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": _build_probe_env(),
            "bufsize": 0,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True
        proc: subprocess.Popen[bytes] | None = None
        containment: Any = None
        try:
            proc = subprocess.Popen([path, *req.version_args], **popen_kwargs)
        except (OSError, ValueError, PluginHostError):
            return False
        try:
            containment = _create_containment(None)
            containment.attach(proc)
        except Exception:
            # Containment unavailable: never leave the probe process running.
            _force_kill_proc(proc)
            return False
        try:
            stdout_b, stderr_b = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return False
        finally:
            if containment is not None:
                try:
                    containment.terminate(proc, grace_s=0.25)
                except Exception:
                    pass
        output = (
            f"{(stdout_b or b'').decode('utf-8', errors='replace')}\n"
            f"{(stderr_b or b'').decode('utf-8', errors='replace')}"
        )
        if req.version_regex:
            try:
                match = re.search(req.version_regex, output)
            except re.error:
                return False
            if not match:
                return False
            found_ver = _parse_semver(match.group(1) if match.groups() else match.group(0))
        else:
            found_ver = _parse_semver(output)
        if found_ver is None:
            return False
        return found_ver >= min_ver

    # -- Circuit breaker ---------------------------------------------------

    def _prune_faults_locked(self) -> None:
        cutoff = self._clock() - self._circuit_window_s
        while self._fault_timestamps and self._fault_timestamps[0] <= cutoff:
            self._fault_timestamps.popleft()

    def _record_fault(self, reason: str, error: str = "") -> str:
        safe_err = self._scrubber.scrub(str(error))
        should_kill = False
        with self._state_lock:
            now = self._clock()
            self._prune_faults_locked()
            self._fault_timestamps.append(now)
            count = len(self._fault_timestamps)
            self._health.fault_count_window = count
            self._health.last_fault = reason
            self._health.last_error = safe_err
            self._health.updated_at = _utc_now_iso()
            if count >= self._circuit_max_faults:
                self._health.state = HEALTH_QUARANTINED
                self._health.reason = f"circuit_open:{reason}"
                should_kill = True
            else:
                if self._health.state != HEALTH_QUARANTINED:
                    self._health.state = HEALTH_FAULTED
                    self._health.reason = reason
            state = self._health.state
        self._log_writer.write_line(
            f"[host] fault reason={reason} count={count}/{self._circuit_max_faults} state={state} err={safe_err}"
        )
        if should_kill:
            self._terminate_process()
        return state

    def unquarantine(self) -> PluginHealth:
        """Clear the circuit breaker fault window and reset from ``quarantined``."""
        with self._state_lock:
            self._fault_timestamps.clear()
            self._health.fault_count_window = 0
            self._health.last_fault = ""
            self._health.last_error = ""
            self._health.state = HEALTH_STANDBY_DEGRADED
            self._health.reason = "unquarantined"
            self._health.updated_at = _utc_now_iso()
        return self.get_health()

    def _set_standby(
        self,
        reason: str,
        *,
        missing_binaries: list[str] | None = None,
        failed_probes: list[str] | None = None,
        install_hint: str = "",
    ) -> None:
        with self._state_lock:
            if self._health.state == HEALTH_QUARANTINED:
                return
            self._health.state = HEALTH_STANDBY_DEGRADED
            self._health.reason = reason
            self._health.missing_binaries = list(missing_binaries or [])
            self._health.failed_probes = list(failed_probes or [])
            self._health.install_hint = install_hint
            self._health.last_probe_at = _utc_now_iso()
            self._health.updated_at = _utc_now_iso()

    def _set_ok(self) -> None:
        with self._state_lock:
            if self._health.state == HEALTH_QUARANTINED:
                return
            self._health.state = HEALTH_OK
            self._health.reason = "ok"
            self._health.missing_binaries = []
            self._health.failed_probes = []
            self._health.install_hint = ""
            self._health.last_probe_at = _utc_now_iso()
            self._health.updated_at = _utc_now_iso()

    # -- Build spawn command & init payload --------------------------------

    def _build_command(self) -> list[str]:
        if self.spec.runtime.command:
            return list(self.spec.runtime.command)
        entry = self.spec.runtime.entry
        if not entry:
            raise PluginHostError(f"Plugin {self.spec.plugin_id!r} missing runtime.entry")
        # SECURITY (wp-3qi.3 review item 6): the entry must be a plugin_dir
        # relative path with Windows-safe components; an absolute or traversing
        # entry would execute code outside Zone B.
        entry_norm = entry.replace("\\", "/")
        if entry_norm.startswith("/") or re.match(r"^[A-Za-z]:", entry_norm):
            raise PluginSecurityError(
                f"Plugin entry must be relative to plugin_dir: {entry!r}"
            )
        for comp in entry_norm.split("/"):
            if comp and comp != ".":
                _validate_path_component(comp, what="plugin entry")
        plugin_dir = self.spec.plugin_dir.resolve(strict=False)
        entry_path = (plugin_dir / entry).resolve(strict=False)
        try:
            entry_path.relative_to(plugin_dir)
        except ValueError as exc:
            raise PluginSecurityError(
                f"Plugin entry {entry!r} escapes plugin_dir"
            ) from exc
        if not entry_path.is_file():
            raise PluginHostError(f"Plugin entry not found: {entry_path}")
        if entry_path.suffix.lower() == ".py":
            return [sys.executable, "-u", str(entry_path)]
        return [str(entry_path)]

    def _prepare_secrets_and_config(self) -> tuple[dict[str, Any], dict[str, str], list[str]]:
        allowed = self.spec.permissions.secrets
        collected: list[str] = []
        resolved_config = resolve_secret_refs(self.spec.config, allowed, self._vault, collected)
        declared_secrets: dict[str, str] = {}
        for key in sorted(allowed):
            val = self._vault.get_secret(key)
            if val is not None:
                declared_secrets[key] = val
                if val:
                    collected.append(val)
        return resolved_config, declared_secrets, collected

    # -- Lifecycle ---------------------------------------------------------

    def start(self) -> PluginHealth:
        """Validate requirements, enforce trust tier, spawn worker, run init + probes."""
        # Hardening (wp-3qi.3 review item 5): serialize the lifecycle and refuse
        # a second spawn while a worker is already running -- otherwise the
        # first process handle and its containment would be orphaned.
        with self._lifecycle_lock:
            with self._state_lock:
                if self._health.state == HEALTH_QUARANTINED:
                    raise PluginQuarantinedError(
                        f"Plugin {self.spec.plugin_id!r} is quarantined ({self._health.reason})"
                    )
                if self._proc is not None and self._proc.poll() is None:
                    raise PluginHostError(
                        f"Plugin {self.spec.plugin_id!r} worker already running "
                        f"(pid={self._proc.pid}); stop() it before starting again"
                    )
                stale = self._proc is not None
            if stale:
                # Previous worker exited but its references were not reaped yet;
                # clean up containment/pipes so the new spawn starts fresh.
                self._terminate_process()
            return self._start_locked()

    def _start_locked(self) -> PluginHealth:
        """Spawn, init and probe the worker. Caller must hold ``_lifecycle_lock``."""
        if self.spec.trust_tier == TRUST_LOCAL_TRUSTED and not self.spec.local_trusted_approved:
            raise PluginSecurityError(
                f"Plugin {self.spec.plugin_id!r} declares trustTier='local_trusted' "
                "and requires explicit local_trusted_approved=True (Tier-3 Human approval)"
            )

        ok, reason, missing, hint = self._check_os_and_binaries()
        if not ok:
            self._set_standby(reason, missing_binaries=missing, install_hint=hint)
            return self.get_health()

        # Ensure Zone C subdirs exist.
        for sub in ("config", "state", "logs"):
            (self.spec.zone_c_dir / sub).mkdir(parents=True, exist_ok=True)

        # Resolve secrets strictly in memory; scrub from env & logs.
        resolved_config, declared_secrets, collected_secrets = self._prepare_secrets_and_config()
        self._scrubber.update(collected_secrets)
        cmd = self._build_command()
        env = _build_child_env(self.spec, collected_secrets)

        # Guard: assert no secret value leaked into argv or env.
        for secret_val in collected_secrets:
            if not secret_val:
                continue
            for arg in cmd:
                if secret_val in arg:
                    raise PluginSecurityError("Refusing to pass secret value on argv")
            for k, v in env.items():
                if secret_val in v:
                    raise PluginSecurityError(f"Refusing to pass secret value in env var {k!r}")

        containment = _create_containment(self.spec.runtime.max_rss_mb)
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": str(self.spec.plugin_dir),
            "env": env,
            "bufsize": 0,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
            preexec = containment.make_preexec()
            if preexec is not None:
                popen_kwargs["preexec_fn"] = preexec

        self._stopping = False
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
            containment.attach(proc)
        except Exception as exc:
            # SECURITY (wp-3qi.3 review item 2): if containment creation or
            # attach() fails AFTER Popen already spawned the worker, kill it
            # immediately (and reap/close its pipes) so no orphan uncontained
            # process can survive the failure.
            if proc is not None:
                _force_kill_proc(proc)
            containment.close()
            self._record_fault("spawn_failed", str(exc))
            raise PluginHostError(f"Failed to spawn plugin {self.spec.plugin_id!r}: {exc}") from exc

        with self._state_lock:
            self._proc = proc
            self._containment = containment
            self._health.pid = proc.pid
            self._health.updated_at = _utc_now_iso()

        self._stdout_thread = threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            name=f"plugin-rpc-out-{self.spec.plugin_id}",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop,
            args=(proc,),
            name=f"plugin-rpc-err-{self.spec.plugin_id}",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

        init_params = {
            "pluginId": self.spec.plugin_id,
            "name": self.spec.name,
            "version": self.spec.version,
            "trustTier": self.spec.trust_tier,
            "config": resolved_config,
            "secrets": declared_secrets,
            "zoneC": {
                "config": str((self.spec.zone_c_dir / "config").resolve()),
                "state": str((self.spec.zone_c_dir / "state").resolve()),
                "logs": str((self.spec.zone_c_dir / "logs").resolve()),
            },
            "permissions": {
                "fsZoneC": sorted(self.spec.permissions.fs_zone_c),
                "network": list(self.spec.permissions.network),
                "coreReadScopes": sorted(self.spec.permissions.core_read_scopes),
                "coreWriteScopes": sorted(self.spec.permissions.core_write_scopes),
            },
        }
        try:
            self._send_rpc(
                "init",
                init_params,
                timeout_ms=self.spec.runtime.startup_timeout_ms,
                allow_unhealthy=True,
            )
        except Exception as exc:
            # _send_rpc already recorded the fault for timeout/protocol/crash.
            self._terminate_process()
            if isinstance(exc, PluginRPCError):
                self._record_fault("init_error", str(exc))
            raise
        finally:
            # Drop references to plaintext secret containers immediately after init.
            declared_secrets.clear()
            resolved_config.clear()

        # Run initial hardware probes (do NOT trip breaker on hardware unavailability).
        self._run_hardware_probes()
        return self.get_health()

    def probe(self) -> PluginHealth:
        """Re-evaluate OS, binaries, and hardware probes; auto-recover standby -> ok."""
        with self._state_lock:
            if self._health.state == HEALTH_QUARANTINED:
                return self.get_health()

        ok, reason, missing, hint = self._check_os_and_binaries()
        if not ok:
            self._set_standby(reason, missing_binaries=missing, install_hint=hint)
            return self.get_health()

        if not self._is_alive():
            return self.start()

        self._run_hardware_probes()
        return self.get_health()

    def _run_hardware_probes(self) -> None:
        probes = self.spec.host_requirements.hardware_probes
        if not probes:
            self._set_ok()
            return
        failed: list[str] = []
        for probe in probes:
            if probe.kind != "rpc" or not probe.method:
                continue
            if not self._is_alive():
                failed.append(probe.probe_id)
                break
            try:
                result = self._send_rpc(
                    probe.method,
                    probe.params,
                    timeout_ms=probe.timeout_ms,
                    is_probe=True,
                    allow_unhealthy=True,
                )
            except PluginRPCError:
                failed.append(probe.probe_id)
                continue
            except PluginTimeoutError:
                # Probe timeout with live worker is treated as hardware unreachable,
                # never tripping the crash breaker.
                if self._is_alive():
                    failed.append(probe.probe_id)
                    continue
                raise
            if self._probe_result_failed(result):
                failed.append(probe.probe_id)
        if failed:
            self._set_standby("hardware_probe_failed", failed_probes=failed)
        else:
            self._set_ok()

    @staticmethod
    def _probe_result_failed(result: Any) -> bool:
        if result is False:
            return True
        if isinstance(result, Mapping):
            for key in ("ok", "available", "reachable", "healthy"):
                if key in result and result[key] is False:
                    return True
            if str(result.get("status") or "").lower() in ("offline", "degraded", "unavailable"):
                return True
        return False

    def stop(self, grace_s: float = DEFAULT_SHUTDOWN_GRACE_S) -> None:
        """Stop the worker and its entire contained process tree cleanly."""
        self._stopping = True
        self._terminate_process(grace_s=grace_s)
        # SECURITY (wp-3qi.3 review item 4): bounded-join the stdout/stderr
        # reader threads BEFORE clearing the secret scrubber. Trailing stderr
        # bytes emitted during shutdown must still be redacted; clearing first
        # would leak raw secrets into the Zone C log.
        join_timeout = max(0.5, float(grace_s))
        current = threading.current_thread()
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread is not current and thread.is_alive():
                try:
                    thread.join(timeout=join_timeout)
                except RuntimeError:
                    pass
        self._stdout_thread = None
        self._stderr_thread = None
        self._scrubber.clear()

    def _terminate_process(
        self,
        grace_s: float = DEFAULT_SHUTDOWN_GRACE_S,
        *,
        reject_with: BaseException | None = None,
    ) -> None:
        with self._state_lock:
            proc = self._proc
            containment = self._containment
            self._proc = None
            self._containment = None
            pending = list(self._pending.values())
            self._pending.clear()
        reject_exc = (
            reject_with if reject_with is not None else PluginProtocolError("Worker terminated")
        )
        for waiter in pending:
            waiter.reject(reject_exc)
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if containment is not None:
            containment.terminate(proc, grace_s=grace_s)
        elif proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=max(0.1, grace_s))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=0.5)
        with self._state_lock:
            self._health.pid = None
            self._health.updated_at = _utc_now_iso()

    # -- JSON-RPC client ---------------------------------------------------

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> Any:
        """Invoke a JSON-RPC method on the worker."""
        with self._state_lock:
            state = self._health.state
            if state == HEALTH_QUARANTINED:
                raise PluginQuarantinedError(
                    f"Plugin {self.spec.plugin_id!r} is quarantined ({self._health.reason})"
                )
        if not self._is_alive():
            raise PluginUnavailableError(
                f"Plugin {self.spec.plugin_id!r} is not running (state={state})"
            )
        result = self._send_rpc(method, dict(params or {}), timeout_ms=timeout_ms)
        self._check_rss_limit()
        return result

    def _check_rss_limit(self) -> None:
        max_rss = self.spec.runtime.max_rss_mb
        if not max_rss:
            return
        with self._state_lock:
            containment = self._containment
        if containment is None:
            return
        rss = containment.get_rss_mb()
        if rss is not None:
            with self._state_lock:
                self._health.rss_mb = rss
            if rss > max_rss:
                self._record_fault("rss_exceeded", f"rss={rss}MB > limit={max_rss}MB")
                self._terminate_process()

    def _send_rpc(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout_ms: int | None = None,
        is_probe: bool = False,
        allow_unhealthy: bool = False,
    ) -> Any:
        timeout_s = max(0.05, float(timeout_ms or self.spec.runtime.timeout_ms) / 1000.0)
        if not self._inflight.acquire(timeout=timeout_s):
            raise PluginTimeoutError(f"Plugin {self.spec.plugin_id!r} maxInFlight reached")
        try:
            with self._state_lock:
                proc = self._proc
                if proc is None or proc.stdin is None or proc.poll() is not None:
                    raise PluginUnavailableError(f"Plugin {self.spec.plugin_id!r} worker not running")
                if not allow_unhealthy and self._health.state == HEALTH_QUARANTINED:
                    raise PluginQuarantinedError(f"Plugin {self.spec.plugin_id!r} is quarantined")
                req_id = self._next_id
                self._next_id += 1
                waiter = _PendingRPC()
                self._pending[req_id] = waiter

            frame = {
                "jsonrpc": JSONRPC_VERSION,
                "id": req_id,
                "method": method,
                "params": dict(params),
            }
            try:
                self._write_frame(proc, frame)
            except OSError as exc:
                with self._state_lock:
                    self._pending.pop(req_id, None)
                self._record_fault("write_failed", str(exc))
                self._terminate_process()
                raise PluginProtocolError(f"Failed writing RPC frame: {exc}") from exc

            if not waiter.event.wait(timeout=timeout_s):
                with self._state_lock:
                    self._pending.pop(req_id, None)
                if not is_probe:
                    self._record_fault("rpc_timeout", f"method={method} timeout={timeout_s:.2f}s")
                    self._terminate_process()
                raise PluginTimeoutError(
                    f"RPC call {method!r} timed out after {timeout_s:.2f}s"
                )

            if waiter.error is not None:
                raise waiter.error
            return waiter.result
        finally:
            self._inflight.release()

    def _write_frame(self, proc: subprocess.Popen[bytes], frame: Mapping[str, Any]) -> None:
        raw = (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            if proc.stdin is None:
                raise OSError("stdin closed")
            proc.stdin.write(raw)
            proc.stdin.flush()

    # -- Stdout/stderr reader threads --------------------------------------

    def _stderr_loop(self, proc: subprocess.Popen[bytes]) -> None:
        pipe = proc.stderr
        if pipe is None:
            return
        try:
            for raw_line in iter(pipe.readline, b""):
                text = raw_line.decode("utf-8", errors="replace")
                self._log_writer.write_line(text)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def _reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        pipe = proc.stdout
        if pipe is None:
            return
        try:
            while True:
                raw_line = pipe.readline(DEFAULT_MAX_FRAME_BYTES + 1)
                if not raw_line:
                    # EOF: worker closed stdout or crashed.
                    break
                if len(raw_line) > DEFAULT_MAX_FRAME_BYTES:
                    self._handle_protocol_fault("frame_too_large", "JSON-RPC frame exceeded limit")
                    return
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._handle_protocol_fault("malformed_jsonrpc", str(exc))
                    return
                if not isinstance(msg, dict) or msg.get("jsonrpc") != JSONRPC_VERSION:
                    self._handle_protocol_fault("malformed_jsonrpc", "Missing jsonrpc='2.0'")
                    return
                self._dispatch_incoming(proc, msg)
        finally:
            try:
                pipe.close()
            except OSError:
                pass
            if not self._stopping:
                with self._state_lock:
                    is_current = self._proc is proc
                if is_current:
                    self._handle_unexpected_exit(proc)

    def _handle_protocol_fault(self, reason: str, detail: str) -> None:
        exc = PluginProtocolError(f"{reason}: {detail}")
        if self._stopping:
            self._fail_all_pending(exc)
            return
        # SECURITY/robustness (wp-3qi.3 review item 5 interplay): tear the
        # worker down BEFORE waking pending waiters. A caller woken by the
        # fault (e.g. to restart the plugin) must never observe a half-torn-
        # down worker whose process handle is not yet reaped, or start()'s
        # double-spawn guard would race the cleanup.
        self._record_fault(reason, detail)
        self._terminate_process(reject_with=exc)

    def _handle_unexpected_exit(self, proc: subprocess.Popen[bytes]) -> None:
        rc = proc.poll()
        exc = PluginProtocolError(f"Worker exited unexpectedly (rc={rc})")
        # Same ordering rule as _handle_protocol_fault: cleanup first, then
        # wake waiters, so a post-crash restart cannot race the guard.
        self._record_fault("worker_crash", f"exit_code={rc}")
        self._terminate_process(reject_with=exc)

    def _fail_all_pending(self, exc: BaseException) -> None:
        with self._state_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for waiter in pending:
            waiter.reject(exc)

    def _dispatch_incoming(self, proc: subprocess.Popen[bytes], msg: dict[str, Any]) -> None:
        has_method = "method" in msg
        has_id = "id" in msg

        if has_method and has_id:
            # Reverse JSON-RPC request from worker -> Core host callback.
            req_id = msg["id"]
            method = str(msg.get("method") or "")
            params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
            threading.Thread(
                target=self._handle_reverse_rpc,
                args=(proc, req_id, method, dict(params)),
                daemon=True,
            ).start()
            return

        if has_method and not has_id:
            if self._event_sink is not None:
                try:
                    self._event_sink(self.spec.plugin_id, str(msg["method"]), msg.get("params"))
                except Exception:
                    pass
            return

        if not has_id:
            self._handle_protocol_fault("malformed_jsonrpc", "Response missing 'id'")
            return

        req_id = msg["id"]
        with self._state_lock:
            waiter = self._pending.pop(req_id, None)
        if waiter is None:
            return
        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            if isinstance(err, Mapping):
                waiter.reject(
                    PluginRPCError(
                        int(err.get("code", -32000)),
                        self._scrubber.scrub(str(err.get("message", "Unknown error"))),
                        err.get("data"),
                    )
                )
            else:
                waiter.reject(PluginRPCError(-32000, self._scrubber.scrub(str(err))))
        else:
            waiter.resolve(msg.get("result"))

    # -- Core-proxied reverse RPC callbacks (sandboxed_rpc & shared) -------

    def _handle_reverse_rpc(
        self,
        proc: subprocess.Popen[bytes],
        req_id: Any,
        method: str,
        params: dict[str, Any],
    ) -> None:
        try:
            if method == "core.fs.read":
                result = self._rpc_fs_read(params)
            elif method == "core.fs.write":
                result = self._rpc_fs_write(params)
            elif method == "core.net.fetch":
                result = self._rpc_net_fetch(params)
            else:
                self._write_frame(
                    proc,
                    {
                        "jsonrpc": JSONRPC_VERSION,
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    },
                )
                return
            self._write_frame(proc, {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result})
        except PluginSecurityError as exc:
            try:
                self._write_frame(
                    proc,
                    {
                        "jsonrpc": JSONRPC_VERSION,
                        "id": req_id,
                        "error": {"code": -32003, "message": self._scrubber.scrub(str(exc))},
                    },
                )
            except OSError:
                pass
        except Exception as exc:
            try:
                self._write_frame(
                    proc,
                    {
                        "jsonrpc": JSONRPC_VERSION,
                        "id": req_id,
                        "error": {"code": -32000, "message": self._scrubber.scrub(str(exc))},
                    },
                )
            except OSError:
                pass

    def _rpc_fs_read(self, params: dict[str, Any]) -> dict[str, Any]:
        target = _resolve_jailed_zone_c_path(
            self.spec.zone_c_dir,
            self.spec.permissions.fs_zone_c,
            str(params.get("path") or ""),
        )
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {params.get('path')}")
        data = target.read_bytes()
        encoding = str(params.get("encoding") or "utf-8").lower()
        if encoding == "base64":
            return {"encoding": "base64", "content": base64.b64encode(data).decode("ascii")}
        return {"encoding": "utf-8", "content": data.decode("utf-8", errors="replace")}

    def _rpc_fs_write(self, params: dict[str, Any]) -> dict[str, Any]:
        target = _resolve_jailed_zone_c_path(
            self.spec.zone_c_dir,
            self.spec.permissions.fs_zone_c,
            str(params.get("path") or ""),
        )
        encoding = str(params.get("encoding") or "utf-8").lower()
        raw_content = params.get("content", "")
        if encoding == "base64":
            data = base64.b64decode(str(raw_content).encode("ascii"))
        else:
            data = str(raw_content).encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        return {"ok": True, "bytes": len(data)}

    def _rpc_net_fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        url = str(params.get("url") or "").strip()
        if not is_host_allowed(url, self.spec.permissions.network):
            raise PluginSecurityError(f"Network target denied by allowlist: {url!r}")
        method = str(params.get("method") or "GET").upper()
        raw_headers = params.get("headers")
        headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, Mapping) else {}
        body_raw = params.get("body")
        if body_raw is None:
            body: bytes | None = None
        elif isinstance(body_raw, str):
            body = body_raw.encode("utf-8")
        else:
            body = json.dumps(body_raw).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        timeout_s = max(0.1, min(30.0, float(params.get("timeoutMs") or self.spec.runtime.timeout_ms) / 1000.0))
        return self._http_fetcher(url, method, headers, body, timeout_s, self.spec.permissions.network)


# ---------------------------------------------------------------------------
# PluginHost coordinator
# ---------------------------------------------------------------------------


class PluginHost:
    """Registry and lifecycle coordinator for all isolated plugin workers."""

    def __init__(
        self,
        *,
        safe_mode: bool = False,
        vault: SecretVault | None = None,
        http_fetcher: Callable[..., dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
        circuit_max_faults: int = CIRCUIT_MAX_FAULTS,
        circuit_window_s: float = CIRCUIT_WINDOW_S,
        event_sink: Callable[[str, str, Any], None] | None = None,
    ) -> None:
        self.safe_mode = bool(safe_mode)
        self._vault = vault if vault is not None else InMemorySecretVault()
        self._http_fetcher = http_fetcher
        self._clock = clock
        self._circuit_max_faults = circuit_max_faults
        self._circuit_window_s = circuit_window_s
        self._event_sink = event_sink
        self._lock = threading.RLock()
        self._workers: dict[str, PluginWorker] = {}
        self.skipped_plugins: list[str] = []

    def register(self, spec: PluginSpec) -> PluginWorker:
        with self._lock:
            worker = PluginWorker(
                spec,
                vault=self._vault,
                http_fetcher=self._http_fetcher,
                clock=self._clock,
                circuit_max_faults=self._circuit_max_faults,
                circuit_window_s=self._circuit_window_s,
                event_sink=self._event_sink,
            )
            self._workers[spec.plugin_id] = worker
            return worker

    def get_worker(self, plugin_id: str) -> PluginWorker:
        with self._lock:
            if plugin_id not in self._workers:
                raise PluginHostError(f"Unknown plugin: {plugin_id!r}")
            return self._workers[plugin_id]

    def start(self, plugin_id: str) -> PluginHealth:
        worker = self.get_worker(plugin_id)
        if self.safe_mode and not worker.spec.bundled:
            with self._lock:
                if plugin_id not in self.skipped_plugins:
                    self.skipped_plugins.append(plugin_id)
            worker._set_standby("safe_mode_skipped")
            return worker.get_health()
        return worker.start()

    def start_all(self) -> dict[str, PluginHealth]:
        with self._lock:
            ids = list(self._workers.keys())
        results: dict[str, PluginHealth] = {}
        for pid in ids:
            try:
                results[pid] = self.start(pid)
            except PluginHostError as exc:
                worker = self.get_worker(pid)
                h = worker.get_health()
                h.last_error = str(exc)
                results[pid] = h
        return results

    def call(
        self,
        plugin_id: str,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> Any:
        return self.get_worker(plugin_id).call(method, params, timeout_ms=timeout_ms)

    def probe(self, plugin_id: str) -> PluginHealth:
        worker = self.get_worker(plugin_id)
        if self.safe_mode and not worker.spec.bundled:
            worker._set_standby("safe_mode_skipped")
            return worker.get_health()
        return worker.probe()

    def unquarantine(self, plugin_id: str) -> PluginHealth:
        return self.get_worker(plugin_id).unquarantine()

    def health(self, plugin_id: str | None = None) -> PluginHealth | dict[str, PluginHealth]:
        if plugin_id is not None:
            return self.get_worker(plugin_id).get_health()
        with self._lock:
            items = list(self._workers.items())
        return {pid: w.get_health() for pid, w in items}

    def stop(self, plugin_id: str, grace_s: float = DEFAULT_SHUTDOWN_GRACE_S) -> None:
        self.get_worker(plugin_id).stop(grace_s=grace_s)

    def stop_all(self, grace_s: float = DEFAULT_SHUTDOWN_GRACE_S) -> None:
        with self._lock:
            workers = list(self._workers.values())
        for worker in workers:
            worker.stop(grace_s=grace_s)

    def __enter__(self) -> PluginHost:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop_all()
