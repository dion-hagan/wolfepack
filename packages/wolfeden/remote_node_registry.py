"""Shared Remote-Node Inference Seam & Registry (wp-1j5.10).

Generalizes the remote inference seam across two explicit, fail-closed node classes:

1. ``lan_compute`` — trusted local Apple Silicon (e.g., M4 MacBook) on LAN/Tailscale:
   - ``$0`` compute cost, ``spend_locked=False`` by default.
   - Allows HTTP or HTTPS only to loopback (``127.0.0.0/8``, ``::1``), RFC1918
     (``10.0.0.0/8``, ``172.16.0.0/12``, ``192.168.0.0/16``), Tailscale CGNAT
     (``100.64.0.0/10``), ``localhost``, ``.ts.net``, ``.local``, or explicitly
     allowlisted non-metadata hostnames.
   - **ALWAYS** blocks link-local cloud metadata SSRF (``169.254.0.0/16``,
     ``fe80::/10``, ``metadata.google.internal``, etc.), unspecified/multicast
     addresses, userinfo (``user:pass@``), non-http(s) schemes, and public IPs.
   - Default ``max_slots=2``, ``context_ceiling=65536`` (32-64GB unified memory).

2. ``rented_gpu`` — rented cloud GPU (e.g., RunPod RTX 5090):
   - ``spend_locked=True`` **hard default**.
   - Requires HTTPS except loopback mock transport.
   - Refuses dispatch with :class:`RentedSpendLockedError` while ``spend_locked``
     is True (``wp-9jw`` + Phase 4 ``wp-1j5.9`` CEO sign-off required).
   - Preserves ``HARD_BLOCK_WORKLOAD_CLASSES`` refusal.

Both node classes reuse :class:`remote_basalt_adapter.RemoteBasaltAdapter` so D1
route allowlists/clamps, G0-R3 pre-egress scrubbing, trusted post-scrub credential
injection (fingerprint-only audit), and ``<=2s`` cancel lease ownership stay in one
audited inference transport seam.

Pure stdlib + local WolfeDen modules; zero network calls on import or registry load.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import json
import os
import pathlib
import re
import stat
import tempfile
import threading
import urllib.parse
from typing import Any, Callable, Mapping, Sequence

import remote_basalt_adapter

__all__ = [
    "NODE_CLASS_LAN_COMPUTE",
    "NODE_CLASS_RENTED_GPU",
    "VALID_NODE_CLASSES",
    "VALID_LOCATIONS",
    "LOCATION_LOCAL",
    "LOCATION_LAN",
    "LOCATION_RENTED",
    "VALID_ENGINES",
    "VALID_API_SURFACES",
    "DEFAULT_LAN_MAX_SLOTS",
    "DEFAULT_LAN_CONTEXT_CEILING",
    "DEFAULT_FALLBACK_ROUTE",
    "DEFAULT_REMOTE_NODES_PATH",
    "REMOTE_NODES_ENV_VAR",
    "RENTED_GPU_SPEND_LOCKED",
    "RENTED_SPEND_LOCK_REASON",
    "REMOTE_LIVE_GATES_PENDING",
    "RemoteNodeError",
    "RemoteNodeNotFoundError",
    "RemoteNodeDisabledError",
    "SpendLockError",
    "RentedSpendLockedError",
    "RemoteNodeUrlError",
    "RemoteNodeSpec",
    "EnvCredentialResolver",
    "is_private_lan_host",
    "validate_remote_node_url",
    "validate_credential_env_ref",
    "resolve_registry_path",
    "RemoteNodeRouter",
]

# --- constants ----------------------------------------------------------------

NODE_CLASS_LAN_COMPUTE = "lan_compute"
NODE_CLASS_RENTED_GPU = "rented_gpu"
VALID_NODE_CLASSES: frozenset[str] = frozenset({
    NODE_CLASS_LAN_COMPUTE,
    NODE_CLASS_RENTED_GPU,
})

# wp-pi2.3: unified compute-pool location. ``location`` says *where* the compute
# physically runs, independently of ``node_class``:
#   "local"  - this machine; loopback base_url only (enforced, see RemoteNodeSpec).
#   "lan"    - another machine on the LAN / Tailscale tailnet.
#   "rented" - a billed provider pod; forced by node_class and always spend-locked.
LOCATION_LOCAL = "local"
LOCATION_LAN = "lan"
LOCATION_RENTED = "rented"
VALID_LOCATIONS: tuple[str, ...] = (LOCATION_LOCAL, LOCATION_LAN, LOCATION_RENTED)
#: Locations a ``lan_compute`` node may declare. ``rented`` belongs to its own class.
VALID_LAN_COMPUTE_LOCATIONS: tuple[str, ...] = (LOCATION_LOCAL, LOCATION_LAN)

VALID_ENGINES: tuple[str, ...] = (
    "basalt", "mlx-lm", "llama-cpp", "ollama", "vllm",
    "lmstudio", "openai-compat",
)
VALID_API_SURFACES: tuple[str, ...] = ("openai", "anthropic")

DEFAULT_LAN_MAX_SLOTS = 2
DEFAULT_LAN_CONTEXT_CEILING = 65536
DEFAULT_FALLBACK_ROUTE = "local-basalt"

REMOTE_NODES_ENV_VAR = "WOLFEPACK_REMOTE_NODES_PATH"
DEFAULT_REMOTE_NODES_PATH = pathlib.Path.home() / ".wolfepack" / "remote-nodes.json"

RENTED_GPU_SPEND_LOCKED = True

RENTED_SPEND_LOCK_REASON = (
    "Live RunPod spend is locked pending wp-9jw + Phase 4 wp-1j5.9 CEO sign-off"
)

#: Canonical pending gates before any live rented-GPU spend/dispatch may unlock.
REMOTE_LIVE_GATES_PENDING: tuple[str, ...] = (
    "D1: /v1/messages allowlist amendment pending RFC-owner (Vesper) sign-off and a canonical RFC commit",
    "G0-A: live provider rates, storage/egress pricing and billing-granularity semantics unverified",
    "G0-B: pod engine parity (Basalt-Linux vs vLLM ladder) and the SSE/cancel canary unmeasured",
    "G0-C: provider data policy and the per-project egress opt-in decision (CEO) pending",
    "G0-D: provider console/key scope unclear (wp-9jw)",
    "provider-side cancel/completion acknowledgment unverified — mock cancel latency is not proof of remote stop; conservative capacity accounting holds until verified",
    "Phase 3 lifecycle coordination (ledger/breaker/telemetry wiring) not started",
    "Phase 4 CEO spend approval (wp-1j5.9) — no paid dispatch or provisioning until then",
    "live transport wiring: the hook refuses live transports by design; a future live seam needs its own security review and RFC-001 reconciliation",
)

# RFC1918 + Tailscale CGNAT ranges permitted for lan_compute nodes.
_LAN_ALLOWED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale CGNAT (RFC 6598)
)

# Always blocked for every node class (cloud metadata SSRF defence in depth).
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "fd00:ec2::254",
})

_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# wp-pi2.2: configured served-model id — strict safe chars, never whitespace/control.
_NODE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# --- errors -------------------------------------------------------------------


class RemoteNodeError(remote_basalt_adapter.RemoteBasaltError):
    """Base error for remote-node registry/routing refusals."""

    code = "remote_node_error"


class RemoteNodeNotFoundError(RemoteNodeError):
    """Raised when a requested node id is not registered."""

    code = "remote_node_not_found"


class RemoteNodeDisabledError(RemoteNodeError):
    """Raised when a registered node is disabled (default-off)."""

    code = "remote_node_disabled"


class SpendLockError(RemoteNodeError):
    """Base spend-lock refusal error for billed remote compute."""

    code = "remote_spend_locked"


class RentedSpendLockedError(SpendLockError):
    """Raised when attempting dispatch to a spend-locked ``rented_gpu`` node."""

    code = "rented_spend_locked"


class RemoteNodeUrlError(ValueError):
    """Raised when a remote node URL fails SSRF/scheme/host validation."""


# --- validation helpers -------------------------------------------------------


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_credential_env_ref(env_ref: Any) -> str | None:
    """Validate that ``credential_env_ref`` is an env-var name, never a literal secret."""
    if env_ref is None or env_ref == "":
        return None
    if not isinstance(env_ref, str):
        raise ValueError("credential_env_ref must be an env-var name string or None")
    cleaned = env_ref.strip()
    if not cleaned:
        return None
    if not _ENV_VAR_NAME_RE.match(cleaned):
        raise ValueError(
            "credential_env_ref must be an uppercase env-var name (e.g. 'LAN_M4_API_TOKEN'), "
            "never a literal key or token"
        )
    return cleaned


# Canonical IP unwrap / blocked-IP / obfuscated-IP helpers (single source of truth in remote_basalt_adapter).
_unwrap_ip = remote_basalt_adapter._unwrap_ip
_is_blocked_ip = remote_basalt_adapter._is_blocked_ip
_looks_like_obfuscated_ip = remote_basalt_adapter._looks_like_obfuscated_ip


def _is_loopback(host: str) -> bool:
    low = host.strip().lower().rstrip(".")
    if low == "localhost":
        return True
    ip = _unwrap_ip(low)
    return ip is not None and ip.is_loopback


def _url_host(base_url: Any) -> str:
    """Lower-cased hostname of an already-validated base_url ("" when unparseable)."""
    try:
        host = urllib.parse.urlparse(str(base_url or "")).hostname or ""
    except ValueError:
        return ""
    return str(host).strip().lower().rstrip(".")


def _normalize_allowed_hosts(allowed_hosts: Sequence[str]) -> frozenset[str]:
    result: set[str] = set()
    for item in allowed_hosts or ():
        if not isinstance(item, str):
            continue
        cleaned = item.strip().lower().rstrip(".")
        if not cleaned or "*" in cleaned or "/" in cleaned or "@" in cleaned:
            continue
        if cleaned in _BLOCKED_METADATA_HOSTS:
            continue
        result.add(cleaned)
    return frozenset(result)


def is_private_lan_host(host: str, *, allowed_hosts: Sequence[str] = ()) -> bool:
    """Return True iff ``host`` is a safe loopback, RFC1918, Tailscale, or allowlisted LAN host.

    Always returns False for cloud metadata endpoints, link-local addresses
    (``169.254.0.0/16``, ``fe80::/10``), unspecified/multicast addresses, and
    arbitrary public IPs/hostnames.
    """
    low = str(host or "").strip().lower().rstrip(".")
    if not low or low in _BLOCKED_METADATA_HOSTS or _CTRL_CHARS_RE.search(low):
        return False
    if _looks_like_obfuscated_ip(low):
        return False
    ip = _unwrap_ip(low)
    if ip is not None:
        if _is_blocked_ip(ip):
            return False
        if ip.is_loopback:
            return True
        return any(ip.version == net.version and ip in net for net in _LAN_ALLOWED_NETWORKS)
    # Non-IP hostname: allow localhost, .ts.net (Tailscale MagicDNS), .local (mDNS),
    # or exact case-insensitive match in allowed_hosts.
    if low == "localhost":
        return True
    if low.endswith(".ts.net") and len(low) > len(".ts.net"):
        return True
    if low.endswith(".local") and len(low) > len(".local"):
        return True
    normalized_allow = _normalize_allowed_hosts(allowed_hosts)
    return low in normalized_allow


def validate_remote_node_url(
    base_url: Any,
    *,
    node_class: str,
    allowed_hosts: Sequence[str] = (),
) -> str:
    """Strict SSRF and scheme guard for remote inference node URLs.

    - Rejects non-http/https schemes (e.g. ``file://``, ``ftp://``).
    - Rejects control characters, userinfo (``user:pass@``), query strings, and fragments.
    - ALWAYS blocks link-local/cloud metadata endpoints (``169.254.169.254``,
      ``fe80::1``, ``metadata.google.internal``, etc.), unspecified, and multicast IPs.
    - For ``lan_compute``: permits HTTP or HTTPS ONLY to loopback, RFC1918,
      Tailscale CGNAT (``100.64.0.0/10``), ``.ts.net``, ``.local``, or explicit
      ``allowed_hosts``. Public IPs and arbitrary public hostnames are rejected.
    - For ``rented_gpu``: requires HTTPS for all non-loopback hosts (plain HTTP is
      loopback-only for mock transport).
    """
    if node_class not in VALID_NODE_CLASSES:
        raise RemoteNodeUrlError(
            f"node_class must be one of {sorted(VALID_NODE_CLASSES)} (got {node_class!r})"
        )
    text = str(base_url or "").strip()
    if not text:
        raise RemoteNodeUrlError("base_url must be an absolute http(s) URL")
    if _CTRL_CHARS_RE.search(text):
        raise RemoteNodeUrlError("base_url must not contain control characters")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise RemoteNodeUrlError(
            f"base_url scheme must be http or https (got {parsed.scheme!r})"
        )
    if "@" in parsed.netloc:
        raise RemoteNodeUrlError("base_url must not carry userinfo (credentials)")
    if parsed.query or parsed.fragment:
        raise RemoteNodeUrlError("base_url must not contain query parameters or fragments")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise RemoteNodeUrlError("base_url must include a host")
    if host in _BLOCKED_METADATA_HOSTS:
        raise RemoteNodeUrlError(
            f"base_url host {host!r} is a blocked metadata endpoint (SSRF guard)"
        )
    if _looks_like_obfuscated_ip(host):
        raise RemoteNodeUrlError(
            f"obfuscated or non-canonical numeric IPv4 host rejected: {host!r}"
        )
    ip = _unwrap_ip(host)
    if ip is not None and _is_blocked_ip(ip):
        raise RemoteNodeUrlError(
            f"base_url host {host!r} is in a blocked link-local/unspecified/multicast/ULA range (SSRF guard)"
        )

    if node_class == NODE_CLASS_LAN_COMPUTE:
        if not is_private_lan_host(host, allowed_hosts=allowed_hosts):
            raise RemoteNodeUrlError(
                f"lan_compute base_url host {host!r} is not an allowed loopback, RFC1918, "
                "Tailscale (100.64.0.0/10 / .ts.net), .local, or explicitly allowlisted LAN host"
            )
    elif node_class == NODE_CLASS_RENTED_GPU:
        if parsed.scheme == "http" and not _is_loopback(host):
            raise RemoteNodeUrlError(
                "rented_gpu base_url must use https for non-loopback hosts "
                "(plain http is loopback-only for mock transport)"
            )

    return text.rstrip("/")


# --- credential resolver helper -----------------------------------------------


class EnvCredentialResolver:
    """Trusted credential resolver reading a token strictly from an env-var reference.

    Never stores, logs, or reprs the raw token value; only ``env_var_name`` is retained.
    """

    def __init__(
        self,
        env_var_name: str,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        validated = validate_credential_env_ref(env_var_name)
        if not validated:
            raise ValueError("env_var_name is required")
        self.env_var_name = validated
        self._environ = environ

    def __repr__(self) -> str:
        return f"EnvCredentialResolver(env_var_name={self.env_var_name!r})"

    def resolve(self, project_id: str) -> remote_basalt_adapter.TrustedCredential | None:
        source = self._environ if self._environ is not None else os.environ
        raw_token = source.get(self.env_var_name)
        if not raw_token or not str(raw_token).strip():
            return None
        return remote_basalt_adapter.TrustedCredential(
            project_id=str(project_id or ""),
            token=str(raw_token).strip(),
        )


# --- node specification -------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class RemoteNodeSpec:
    """Declarative specification for a registered LAN-compute or rented-GPU node."""

    node_id: str
    label: str
    node_class: str
    base_url: str
    engine: str = "basalt"
    api_surfaces: tuple[str, ...] = ("openai", "anthropic")
    max_slots: int = DEFAULT_LAN_MAX_SLOTS
    context_ceiling: int = DEFAULT_LAN_CONTEXT_CEILING
    credential_env_ref: str | None = None
    enabled: bool = False
    spend_locked: bool | None = None
    fallback_route: str = DEFAULT_FALLBACK_ROUTE
    allowed_hosts: tuple[str, ...] = ()
    memory_gb: int | None = None  # wp-pi2.1: optional hardware memory hint (4..2048 GB)
    priority: int = 0  # wp-pi2.2: higher wins when several nodes are least-loaded-equal
    model_id: str | None = None  # wp-pi2.2: configured served model id ("auto" = discover)
    # wp-pi2.3: unified pool location — "local" (this machine), "lan" (another
    # machine), or "rented" (billed pod). Empty means "not declared yet" and is
    # normalised below; see VALID_LOCATIONS.
    location: str = ""

    def __post_init__(self) -> None:
        nid = str(self.node_id or "").strip().lower()
        if not _NODE_ID_RE.match(nid):
            raise ValueError(
                f"node_id {self.node_id!r} must match ^[a-z0-9][a-z0-9._-]{{0,63}}$"
            )
        object.__setattr__(self, "node_id", nid)

        lbl = str(self.label or "").strip()
        if not lbl:
            raise ValueError("label must be a non-empty string")
        object.__setattr__(self, "label", lbl)

        ncls = str(self.node_class or "").strip().lower()
        if ncls not in VALID_NODE_CLASSES:
            raise ValueError(
                f"node_class must be one of {sorted(VALID_NODE_CLASSES)} (got {self.node_class!r})"
            )
        object.__setattr__(self, "node_class", ncls)

        eng = str(self.engine or "").strip().lower()
        if eng not in VALID_ENGINES:
            raise ValueError(
                f"engine must be one of {VALID_ENGINES} (got {self.engine!r})"
            )
        object.__setattr__(self, "engine", eng)

        surfaces = tuple(str(s).strip().lower() for s in (self.api_surfaces or ()))
        if not surfaces or any(s not in VALID_API_SURFACES for s in surfaces):
            raise ValueError(
                f"api_surfaces must be a non-empty subset of {VALID_API_SURFACES} (got {self.api_surfaces!r})"
            )
        object.__setattr__(self, "api_surfaces", surfaces)

        if not _is_strict_int(self.max_slots) or self.max_slots <= 0:
            raise ValueError("max_slots must be a positive integer")
        if not _is_strict_int(self.context_ceiling) or self.context_ceiling <= 0:
            raise ValueError("context_ceiling must be a positive integer")

        env_ref = validate_credential_env_ref(self.credential_env_ref)
        object.__setattr__(self, "credential_env_ref", env_ref)

        object.__setattr__(self, "enabled", bool(self.enabled))

        # Hard lock (M3): rented_gpu is ALWAYS spend-locked regardless of caller/JSON input.
        if ncls == NODE_CLASS_RENTED_GPU:
            object.__setattr__(self, "spend_locked", RENTED_GPU_SPEND_LOCKED)
        elif self.spend_locked is None:
            object.__setattr__(self, "spend_locked", False)
        else:
            object.__setattr__(self, "spend_locked", bool(self.spend_locked))

        fb = str(self.fallback_route or "").strip() or DEFAULT_FALLBACK_ROUTE
        object.__setattr__(self, "fallback_route", fb)

        # wp-pi2.1: optional memory_gb (int 4..2048 or None)
        if self.memory_gb is not None:
            if not _is_strict_int(self.memory_gb) or self.memory_gb < 4 or self.memory_gb > 2048:
                raise ValueError("memory_gb must be an integer between 4 and 2048 (or null)")
        object.__setattr__(self, "memory_gb", self.memory_gb)

        # wp-pi2.2: node priority (higher = preferred among least-loaded peers)
        # and the configured served-model id ("auto"/null = discover at launch).
        if not _is_strict_int(self.priority) or self.priority < -1000 or self.priority > 1000:
            raise ValueError("priority must be an integer between -1000 and 1000")
        object.__setattr__(self, "priority", int(self.priority))
        mid = str(self.model_id or "").strip()
        if mid and not _NODE_MODEL_ID_RE.match(mid):
            raise ValueError(
                "model_id must be a safe model identifier (no whitespace or control characters)"
            )
        object.__setattr__(self, "model_id", mid or None)

        hosts_tuple = tuple(sorted(_normalize_allowed_hosts(self.allowed_hosts)))
        object.__setattr__(self, "allowed_hosts", hosts_tuple)

        normalized_url = validate_remote_node_url(
            self.base_url,
            node_class=ncls,
            allowed_hosts=hosts_tuple,
        )
        object.__setattr__(self, "base_url", normalized_url)

        # wp-pi2.3: unified pool location, normalised against the node class.
        #  * rented_gpu always reports "rented" — the spend lock never depends on
        #    a caller-supplied string, and a mismatched declaration is a mistake.
        #  * lan_compute declares "local" (this machine) or "lan" (another
        #    machine). An undeclared location stays "lan" so registry files and
        #    callers written before wp-pi2.3 keep loading byte-for-byte.
        #  * "local" additionally requires a loopback base_url: a node that claims
        #    to be this machine can never point off-host, whatever the URL says.
        loc = str(self.location or "").strip().lower()
        if ncls == NODE_CLASS_RENTED_GPU:
            if loc and loc != LOCATION_RENTED:
                raise ValueError(
                    f"rented_gpu nodes must declare location {LOCATION_RENTED!r} "
                    f"(got {self.location!r})"
                )
            object.__setattr__(self, "location", LOCATION_RENTED)
        else:
            if not loc:
                loc = LOCATION_LAN
            if loc not in VALID_LAN_COMPUTE_LOCATIONS:
                raise ValueError(
                    f"location for {ncls} nodes must be one of "
                    f"{list(VALID_LAN_COMPUTE_LOCATIONS)} (got {self.location!r})"
                )
            if loc == LOCATION_LOCAL and not _is_loopback(_url_host(self.base_url)):
                raise ValueError(
                    "location 'local' requires a loopback base_url "
                    "(127.0.0.1 / ::1 / localhost); a local node can never point off-host"
                )
            object.__setattr__(self, "location", loc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "label": self.label,
            "node_class": self.node_class,
            "base_url": self.base_url,
            "engine": self.engine,
            "api_surfaces": list(self.api_surfaces),
            "max_slots": self.max_slots,
            "context_ceiling": self.context_ceiling,
            "credential_env_ref": self.credential_env_ref,
            "enabled": self.enabled,
            "spend_locked": bool(self.spend_locked),
            "fallback_route": self.fallback_route,
            "allowed_hosts": list(self.allowed_hosts),
            "memory_gb": self.memory_gb,
            "priority": self.priority,
            "model_id": self.model_id,
            "location": self.location,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RemoteNodeSpec":
        if not isinstance(raw, Mapping):
            raise ValueError("RemoteNodeSpec mapping required")
        ncls = str(raw["node_class"] or "").strip().lower()
        # M3: ignore untrusted spend_locked=false in JSON for rented_gpu.
        spend_locked = (
            RENTED_GPU_SPEND_LOCKED
            if ncls == NODE_CLASS_RENTED_GPU
            else raw.get("spend_locked")
        )
        # S1: never deserialize allowed_hosts from untrusted JSON registry files.
        # wp-pi2.3: same treatment for a rented_gpu location — the spend lock must
        # not depend on a string in a file an operator hand-edited. A pre-wp-pi2.3
        # registry file simply has no "location" key and keeps the class default.
        location = (
            LOCATION_RENTED
            if ncls == NODE_CLASS_RENTED_GPU
            else raw.get("location", "")
        )
        return cls(
            node_id=raw["node_id"],
            label=raw["label"],
            node_class=raw["node_class"],
            base_url=raw["base_url"],
            engine=raw.get("engine", "basalt"),
            api_surfaces=tuple(raw.get("api_surfaces", ("openai", "anthropic"))),
            max_slots=raw.get("max_slots", DEFAULT_LAN_MAX_SLOTS),
            context_ceiling=raw.get("context_ceiling", DEFAULT_LAN_CONTEXT_CEILING),
            credential_env_ref=raw.get("credential_env_ref"),
            enabled=raw.get("enabled", False),
            spend_locked=spend_locked,
            fallback_route=raw.get("fallback_route", DEFAULT_FALLBACK_ROUTE),
            allowed_hosts=(),
            memory_gb=raw.get("memory_gb"),
            priority=raw.get("priority", 0),
            model_id=raw.get("model_id"),
            location=location,
        )


# --- persistence & router -----------------------------------------------------


def resolve_registry_path(path: str | os.PathLike[str] | None = None) -> pathlib.Path:
    """Resolve the remote-node registry JSON path (explicit > env > default)."""
    if path is not None:
        return pathlib.Path(path)
    env_val = os.environ.get(REMOTE_NODES_ENV_VAR, "").strip()
    if env_val:
        return pathlib.Path(env_val)
    return DEFAULT_REMOTE_NODES_PATH


def _atomic_write_json(target: pathlib.Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class RemoteNodeRouter:
    """Default-off registry and fail-closed dispatcher factory for remote nodes."""

    def __init__(
        self,
        *,
        registry_path: str | os.PathLike[str] | None = None,
        nodes: Sequence[RemoteNodeSpec] | None = None,
        lan_block_sensitive_workloads: bool = True,
        allowed_hosts: Sequence[str] = (),
        load_from_disk: bool = True,
        _allow_test_spend_unlock: bool = False,
    ) -> None:
        self._path = resolve_registry_path(registry_path)
        self._lock = threading.RLock()
        self._nodes: dict[str, RemoteNodeSpec] = {}
        self._lan_block_sensitive_workloads = bool(lan_block_sensitive_workloads)
        self._allowed_hosts = tuple(sorted(_normalize_allowed_hosts(allowed_hosts)))
        # Test-only escape hatch (never read from JSON or environment).
        self._allow_test_spend_unlock = bool(_allow_test_spend_unlock)
        if load_from_disk:
            self._load_locked()
        if nodes:
            for spec in nodes:
                self._nodes[spec.node_id] = spec

    @property
    def registry_path(self) -> pathlib.Path:
        return self._path

    def _load_locked(self) -> None:
        if not self._path.is_file():
            return
        if os.name != "nt":
            st = os.stat(self._path)
            mode = stat.S_IMODE(st.st_mode)
            if mode & 0o022:
                raise RemoteNodeError(
                    f"remote-node registry {self._path} is group/other-writable "
                    f"(mode {oct(mode)}); refusing to load",
                    code="registry_insecure_permissions",
                )
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        entries = raw.get("nodes", []) if isinstance(raw, Mapping) else []
        if not isinstance(entries, list):
            return
        for item in entries:
            if isinstance(item, Mapping):
                spec = RemoteNodeSpec.from_dict(item)
                self._nodes[spec.node_id] = spec

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "nodes": [self._nodes[k].to_dict() for k in sorted(self._nodes)],
        }
        _atomic_write_json(self._path, payload)

    def register_node(self, spec: RemoteNodeSpec, *, persist: bool = True) -> RemoteNodeSpec:
        if not isinstance(spec, RemoteNodeSpec):
            raise TypeError("spec must be a RemoteNodeSpec")
        with self._lock:
            self._nodes[spec.node_id] = spec
            if persist:
                self._save_locked()
            return spec

    def get_node(self, node_id: str) -> RemoteNodeSpec:
        nid = str(node_id or "").strip().lower()
        with self._lock:
            spec = self._nodes.get(nid)
        if spec is None:
            raise RemoteNodeNotFoundError(
                f"remote node {nid!r} is not registered",
                code="remote_node_not_found",
            )
        return spec

    def list_nodes(
        self,
        *,
        node_class: str | None = None,
        enabled_only: bool = False,
    ) -> list[RemoteNodeSpec]:
        with self._lock:
            specs = [self._nodes[k] for k in sorted(self._nodes)]
        if node_class is not None:
            specs = [s for s in specs if s.node_class == node_class]
        if enabled_only:
            specs = [s for s in specs if s.enabled]
        return specs

    def select_node(self, node_id: str, *, workload_class: str = "routine") -> RemoteNodeSpec:
        """Select a registered node with fail-closed disabled, spend-lock, and workload checks."""
        spec = self.get_node(node_id)
        if not spec.enabled:
            raise RemoteNodeDisabledError(
                f"remote node {spec.node_id!r} is disabled (default-off); fallback={spec.fallback_route}",
                code="remote_node_disabled",
            )

        wl = str(workload_class or "").strip().lower()
        if spec.node_class == NODE_CLASS_RENTED_GPU:
            if (spec.spend_locked or RENTED_GPU_SPEND_LOCKED) and not self._allow_test_spend_unlock:
                raise RentedSpendLockedError(
                    RENTED_SPEND_LOCK_REASON,
                    code="rented_spend_locked",
                )
            if wl in remote_basalt_adapter.HARD_BLOCK_WORKLOAD_CLASSES:
                raise remote_basalt_adapter.WorkloadBlocked(
                    f"workload class {wl!r} is hard-blocked from rented_gpu node {spec.node_id!r}",
                    code="workload_blocked",
                )
        elif spec.node_class == NODE_CLASS_LAN_COMPUTE:
            if self._lan_block_sensitive_workloads and wl in remote_basalt_adapter.HARD_BLOCK_WORKLOAD_CLASSES:
                raise remote_basalt_adapter.WorkloadBlocked(
                    f"workload class {wl!r} is blocked from lan_compute node {spec.node_id!r}",
                    code="workload_blocked",
                )

        return spec

    def build_dispatch_client(
        self,
        node_id: str,
        *,
        workload_class: str = "routine",
        transport: remote_basalt_adapter.Transport | None = None,
        credential_resolver: Any = None,
        slot_manager: Any = None,
        scrub_mode: str = remote_basalt_adapter.DEFAULT_SCRUB_MODE,
        timeout_s: float = 30.0,
        fleet_policy: Mapping[str, Any] | None = None,
        now_fn: Callable[[], float] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> remote_basalt_adapter.RemoteBasaltAdapter:
        """Build a shared :class:`RemoteBasaltAdapter` for the selected node.

        Enforces disabled check, spend-lock check (for ``rented_gpu``), workload
        check, SSRF re-validation, and env-ref credential resolution before
        returning the adapter.
        """
        spec = self.select_node(node_id, workload_class=workload_class)
        effective_allowed_hosts = tuple(
            sorted(_normalize_allowed_hosts((*spec.allowed_hosts, *self._allowed_hosts)))
        )
        # Defence in depth: re-validate URL at dispatch-client build time.
        validated_url = validate_remote_node_url(
            spec.base_url,
            node_class=spec.node_class,
            allowed_hosts=effective_allowed_hosts,
        )
        resolver = credential_resolver
        if resolver is None and spec.credential_env_ref:
            resolver = EnvCredentialResolver(spec.credential_env_ref, environ=environ)

        allow_private_lan = spec.node_class == NODE_CLASS_LAN_COMPUTE
        # Preserve slot_manager reference on adapter callers without breaking existing contract.
        _ = slot_manager
        return remote_basalt_adapter.RemoteBasaltAdapter(
            base_url=validated_url,
            transport=transport,
            scrub_mode=scrub_mode,
            timeout_s=timeout_s,
            fleet_policy=fleet_policy,
            now_fn=now_fn,
            credential_resolver=resolver,
            node_class=spec.node_class,
            allow_private_lan=allow_private_lan,
            node_id=spec.node_id,
            allowed_hosts=effective_allowed_hosts,
        )
