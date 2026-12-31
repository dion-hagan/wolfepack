"""Declarative Compute & Model Node Adapter discovery and the ``GET /api/plugins/compute-providers`` endpoint.

Bead wp-3qi.15 (Wave 3A). Stdlib only; **zero plugin code execution** — this
module reads ``plugins/*/plugin.json`` manifests from two roots, validates
provider metadata and base-URL SSRF policy, and serves the frozen
``wolfeden-plugin-compute-providers.v1`` JSON contract:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.computeProviders`` are exposed. Invalid, unreadable, or
symlink-escaping plugins are skipped and reported in ``errors`` without
breaking discovery of the rest. User plugins override bundled plugins with the
same ``pluginId``; cross-plugin provider ``id`` collisions are refused with
``DUPLICATE_PROVIDER_ID`` while keeping the first winner.

The endpoint is reachable on browser page boot without an auth wall because the
payload is pure, already-validated metadata JSON.

server.py keeps only the thin delegation (Monolith Freeze):

    import plugin_compute_providers as _plugin_compute_providers
    if _plugin_compute_providers.handle_get_plugin_compute_providers(self, path):
        return
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import plugin_contracts as pc

__all__ = [
    "COMPUTE_PROVIDERS_SCHEMA",
    "COMPUTE_PROVIDERS_ROUTE_PATH",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "validate_provider_base_url",
    "discover_compute_providers",
    "handle_get_plugin_compute_providers",
]

COMPUTE_PROVIDERS_SCHEMA = "wolfeden-plugin-compute-providers.v1"
COMPUTE_PROVIDERS_ROUTE_PATH = "/api/plugins/compute-providers"

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Default provider field values matching plugin_contracts._validate_compute_providers.
_DEFAULT_BASE_URL_POLICY = "localhost_only"
_DEFAULT_MAX_CONCURRENCY = 2

#: Best-effort redaction for host filesystem paths in error messages.
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s'\")]+|/(?:Users|home|root|tmp|var|private|opt)/[^\s'\")]+)"
)

#: ASCII control characters (including NUL, CR, LF, TAB) forbidden in base URLs.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

#: Exact localhost hostnames accepted under the ``localhost_only`` policy.
_LOCALHOST_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

#: Blocked cloud metadata, link-local, and "this network" address ranges.
_IPV4_LINK_LOCAL = ipaddress.ip_network("169.254.0.0/16")
_IPV4_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_IPV6_LINK_LOCAL = ipaddress.ip_network("fe80::/10")

#: Private LAN address ranges permitted under ``lan_private``.
_IPV4_RFC1918 = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_ULA = ipaddress.ip_network("fc00::/7")


def _repo_root() -> Path:
    """Repo root (``packages/wolfeden/../..``) for bundled-plugin discovery."""
    return Path(__file__).resolve().parents[2]


def default_bundled_plugins_dir() -> Path:
    """Bundled ``plugins/`` directory shipped with the repo."""
    return _repo_root() / "plugins"


def default_user_plugins_dir() -> Path:
    """Zone B user plugins root.

    Resolution order: explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then
    ``~/.wolfepack/plugins``.
    """
    env_override = str(os.environ.get("WOLFEPACK_USER_PLUGINS_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return Path.home() / ".wolfepack" / "plugins"


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _redact_paths(message: str) -> str:
    """Scrub raw host filesystem paths from error messages."""
    return _HOST_PATH_RE.sub("<path>", message)


def _error_entry(plugin_id: str, source: str, code: str, message: str) -> dict[str, str]:
    return {
        "pluginId": plugin_id,
        "source": source,
        "code": code,
        "message": _redact_paths(message),
    }


def _record_error(
    errors: list[dict[str, str]],
    plugin_id: str,
    source: str,
    code: str,
    message: str,
) -> None:
    """Append a sanitized error entry unless the response error cap is reached."""
    if len(errors) >= _MAX_ERRORS:
        return
    errors.append(_error_entry(plugin_id, source, code, message))


def _read_manifest_json(manifest_path: Path) -> Any:
    """Read plugin.json bytes; reject BOMs and non-object roots (house style)."""
    raw = manifest_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("plugin.json must be UTF-8 without BOM")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("plugin.json root must be a JSON object")
    return data


def _unwrap_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse *host* as an IP address, unwrapping IPv4-mapped IPv6 addresses."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_special_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Return a rejection reason if *ip* is unspecified, link-local, or cloud metadata."""
    if ip.is_unspecified:
        return "unspecified IP address is not allowed"
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in _IPV4_THIS_NETWORK:
            return "unspecified network IP address is not allowed"
        if ip in _IPV4_LINK_LOCAL:
            return "link-local / cloud metadata IP address is not allowed"
    elif ip in _IPV6_LINK_LOCAL:
        return "link-local IPv6 address is not allowed"
    return None


def _is_lan_private_or_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _IPV4_RFC1918)
    return ip in _IPV6_ULA


def validate_provider_base_url(base_url: str, policy: str) -> tuple[bool, str | None]:
    """Validate a compute provider *base_url* against an SSRF *policy*.

    Supported policies (matching ``plugin_contracts.COMPUTE_PROVIDER_BASE_URL_POLICIES``):

    - ``"localhost_only"``: ``http``/``https`` scheme and host strictly in
      ``{"localhost", "127.0.0.1", "::1"}``.
    - ``"lan_private"``: ``http``/``https`` scheme and host is ``localhost``,
      loopback, RFC1918 private IPv4, or IPv6 ULA (``fc00::/7``). Public IPs
      and arbitrary internet hostnames are rejected.
    - ``"https_only"``: strictly ``https`` scheme; rejects loopback, link-local,
      cloud metadata, and unspecified addresses.

    Returns ``(True, None)`` when allowed, or ``(False, reason)`` when rejected.
    """
    if not isinstance(policy, str) or policy not in pc.COMPUTE_PROVIDER_BASE_URL_POLICIES:
        return False, f"unsupported baseUrlPolicy {policy!r}"
    if not isinstance(base_url, str) or not base_url:
        return False, "base_url must be a non-empty string"
    if _CONTROL_CHARS_RE.search(base_url):
        return False, "base_url must not contain control characters"
    if any(ch.isspace() for ch in base_url):
        return False, "base_url must not contain whitespace"

    try:
        parsed = urlparse(base_url)
        # Validate port eagerly so malformed values like ':99999' fail cleanly.
        _ = parsed.port
    except ValueError:
        return False, "base_url is malformed"

    scheme = parsed.scheme.lower()
    if not scheme:
        return False, "base_url must include a URL scheme"

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False, "base_url must not contain embedded userinfo"

    host = parsed.hostname
    if not host:
        return False, "base_url must include a host"
    host = host.lower()
    if "%" in host:
        return False, "base_url host must not contain percent-encoding or zone IDs"

    ip = _unwrap_ip(host)
    if ip is not None:
        blocked = _is_blocked_special_ip(ip)
        if blocked is not None:
            return False, blocked

    if policy == "localhost_only":
        if scheme not in {"http", "https"}:
            return False, "localhost_only requires http or https scheme"
        if host not in _LOCALHOST_HOSTS:
            return False, "localhost_only allows only localhost, 127.0.0.1, or ::1"
        return True, None

    if policy == "lan_private":
        if scheme not in {"http", "https"}:
            return False, "lan_private requires http or https scheme"
        if host == "localhost":
            return True, None
        if ip is not None and _is_lan_private_or_loopback_ip(ip):
            return True, None
        return False, "lan_private allows only loopback, RFC1918 private, or IPv6 ULA hosts"

    # policy == "https_only"
    if scheme != "https":
        return False, "https_only requires https scheme"
    if host == "localhost" or host.endswith(".localhost"):
        return False, "https_only rejects loopback hostnames"
    if ip is not None and ip.is_loopback:
        return False, "https_only rejects loopback IP addresses"
    return True, None


def _normalize_compute_providers(manifest: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Normalize a READY compute-provider manifest into frozen-contract records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []

    for provider in manifest.get("contributes", {}).get("computeProviders", []):
        if not isinstance(provider, dict):
            continue

        provider_id = provider.get("id")
        if not isinstance(provider_id, str):
            continue

        base_url_policy = provider.get("baseUrlPolicy", _DEFAULT_BASE_URL_POLICY)
        if not isinstance(base_url_policy, str):
            base_url_policy = _DEFAULT_BASE_URL_POLICY

        max_concurrency = provider.get("maxConcurrency", _DEFAULT_MAX_CONCURRENCY)
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int):
            max_concurrency = _DEFAULT_MAX_CONCURRENCY

        capabilities = provider.get("capabilities")
        caps_list = list(capabilities) if isinstance(capabilities, list) else []

        records.append(
            {
                "id": provider_id,
                "key": f"provider:{plugin_id}:{provider_id}",
                "pluginId": plugin_id,
                "pluginName": plugin_name,
                "pluginVersion": plugin_version,
                "source": source,
                "label": provider.get("label"),
                "transport": provider.get("transport"),
                "baseUrlPolicy": base_url_policy,
                "capabilities": caps_list,
                "maxConcurrency": max_concurrency,
                "healthCheckRpc": provider.get("healthCheckRpc"),
            }
        )

    return records


def _scan_root(root: Path, source: str, errors: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Collect normalized compute-provider records from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    providers: list[dict[str, Any]] = []
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return providers

    for entry in entries:
        pid = entry.name
        stage = "read"
        try:
            # Check symlink BEFORE is_dir() so symlinked plugin dirs are never traversed.
            if entry.is_symlink():
                _record_error(
                    errors,
                    pid,
                    source,
                    "PLUGIN_SYMLINK_SKIPPED",
                    "plugin directories that are symlinks are not loaded",
                )
                continue
            if not entry.is_dir():
                continue
            manifest_path = entry / "plugin.json"
            if manifest_path.is_symlink():
                _record_error(
                    errors,
                    pid,
                    source,
                    "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json symlink is not loaded; refusing",
                )
                continue
            if not manifest_path.is_file():
                continue
            resolved_dir = entry.resolve(strict=False)
            if not _is_under(resolved_dir, root_resolved):
                _record_error(
                    errors,
                    pid,
                    source,
                    "PLUGIN_DIR_ESCAPES_ROOT",
                    "resolved plugin directory escapes the plugins root; refusing",
                )
                continue
            resolved_manifest = manifest_path.resolve(strict=False)
            if not _is_under(resolved_manifest, resolved_dir):
                _record_error(
                    errors,
                    pid,
                    source,
                    "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json resolves outside its plugin directory; refusing",
                )
                continue
            if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
                _record_error(
                    errors,
                    pid,
                    source,
                    "MANIFEST_TOO_LARGE",
                    f"plugin.json exceeds {_MAX_MANIFEST_BYTES} bytes",
                )
                continue
            data = _read_manifest_json(manifest_path)

            stage = "validate"
            contributes = data.get("contributes") if isinstance(data.get("contributes"), dict) else {}
            if "computeProviders" not in contributes:
                continue  # Not a compute-provider plugin: skip silently.

            validation = pc.validate_manifest(data)
            if not validation["ok"]:
                first = validation["errors"][0]
                _record_error(
                    errors,
                    pid,
                    source,
                    str(first["code"]),
                    f"{first['field']}: {first['message']} ({len(validation['errors'])} error(s))",
                )
                continue
            preflight = pc.preflight_plugin(data)
            if preflight.get("verdict") != "READY":
                _record_error(
                    errors,
                    pid,
                    source,
                    "PREFLIGHT_NOT_READY",
                    f"preflight verdict {preflight.get('verdict')!r}",
                )
                continue
            providers.extend(_normalize_compute_providers(data, source))
        except OSError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})",
            )
        except RecursionError:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: manifest exceeds maximum nesting depth",
            )
        except ValueError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: invalid plugin.json ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
        except Exception as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
    return providers


def discover_compute_providers(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-compute-providers.v1`` payload.

    Bundled plugins are scanned first, followed by user plugins. A user plugin
    with the same ``pluginId`` cleanly overrides all bundled providers from
    that plugin. Cross-plugin provider ``id`` collisions are refused with
    ``DUPLICATE_PROVIDER_ID``, keeping the first winner. Output providers are
    deterministically sorted by ``(pluginId, id)``.

    Explicit ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    bundled_by_plugin: dict[str, list[dict[str, Any]]] = {}
    for record in _scan_root(bundled_root, "bundled", errors):
        bundled_by_plugin.setdefault(record["pluginId"], []).append(record)

    user_by_plugin: dict[str, list[dict[str, Any]]] = {}
    for record in _scan_root(user_root, "user", errors):
        user_by_plugin.setdefault(record["pluginId"], []).append(record)

    # Keep bundled plugins not overridden by user, then add user plugins;
    # deterministic ordering ensures stable first-winner collision semantics.
    merged: list[dict[str, Any]] = []
    for pid in sorted(bundled_by_plugin):
        if pid not in user_by_plugin:
            merged.extend(sorted(bundled_by_plugin[pid], key=lambda r: r["id"]))
    for pid in sorted(user_by_plugin):
        merged.extend(sorted(user_by_plugin[pid], key=lambda r: r["id"]))

    provider_id_owner: dict[str, tuple[str, str]] = {}
    final_providers: list[dict[str, Any]] = []
    for record in merged:
        prov_id = record["id"]
        owner = provider_id_owner.get(prov_id)
        if owner is not None:
            prev_pid, prev_source = owner
            if prev_pid != record["pluginId"]:
                _record_error(
                    errors,
                    record["pluginId"],
                    record["source"],
                    "DUPLICATE_PROVIDER_ID",
                    f"compute provider id '{prov_id}' already claimed by plugin '{prev_pid}' ({prev_source})",
                )
                continue
        else:
            provider_id_owner[prov_id] = (record["pluginId"], record["source"])
        final_providers.append(record)

    final_providers.sort(key=lambda r: (r["pluginId"], r["id"]))

    return {
        "ok": True,
        "schema": COMPUTE_PROVIDERS_SCHEMA,
        "providers": final_providers,
        "errors": errors,
    }


def handle_get_plugin_compute_providers(handler: Any, path: str) -> bool:
    """Serve ``GET /api/plugins/compute-providers``; return True when *path* was handled.

    Responds 200 with ``Cache-Control: no-store`` because provider availability
    changes dynamically as plugins are installed or removed.
    """
    if path != COMPUTE_PROVIDERS_ROUTE_PATH:
        return False
    payload = discover_compute_providers()
    handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
    return True
