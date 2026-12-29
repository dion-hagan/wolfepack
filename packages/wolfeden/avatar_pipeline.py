"""Opt-in Alpha self-generated PFP pipeline (wp-l4a.3 Phase 1).

Stdlib only. Everything an Alpha needs to derive a portrait prompt for itself,
render it, and cache the result on disk lives here; ``avatar_routes.py``
(Phase 2) is a thin HTTP layer over this module and ``server.py`` only
delegates to that layer.

The three properties this module is built around:

* **``$0`` only.** The single permitted image provider is Antigravity Nano
  Banana (``ALLOWED_IMAGE_PROVIDERS``). Every other provider — OpenRouter
  image generation and every paid image API — is refused with
  :class:`AvatarProviderForbiddenError`, whose message carries the stable
  ``openrouter_image_gen_forbidden`` code. The refusal is checked on the
  *result* of the pluggable generator, so a callback that quietly switches
  provider is caught too, not just a caller who asks for one by name.
* **Opt-in, and gentle when on.** ``alpha_auto_pfp_enabled`` defaults to
  ``False``: nothing is ever generated for an Alpha that has not been switched
  on (a Human-triggered single regenerate may pass ``force=True``). A backfill
  sweep renders at most ``1..2`` avatars (``max_batch`` clamped, and never
  above the configured ``max_concurrent``), one at a time, spaced by
  ``min_interval_sec``.
* **Hermetic and pluggable.** ``generator_fn(prompt, out_path, size=512)`` is
  injectable, so the whole pipeline — prompt derivation, caching, metadata,
  rate limiting — is exercised in unit tests without a subprocess, a network
  call or an image encoder. The default generator shells out to the ``agy``
  CLI (Nano Banana) and never falls back to a paid provider: when ``agy`` is
  missing — or is a build that rejects the ``image generate`` vector — it
  returns a structured ``nano_banana_unavailable`` error (HTTP 503 at the
  route), and a failed attempt never consumes the rate-limit slot, so one
  unsupported CLI cannot turn into a queue of stalled 500s (wp-l4a.5).

Layout on disk (overridable by env for tests and non-default installs)::

    ~/.wolfepack/avatar-config.json     # the opt-in toggle, style words, pacing
    ~/.wolfepack/avatars/<handle>.webp  # the durable cached avatar
    ~/.wolfepack/avatars/<handle>.meta.json   # prompt + provenance for the tooltip

The ``.meta.json`` sidecar is what lets the UI hover tooltip show the exact
prompt an avatar was generated from, so a surprising portrait is explainable
without re-running anything.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterable, Sequence

__all__ = [
    "ALLOWED_IMAGE_PROVIDERS",
    "AVATAR_SIZE",
    "DEFAULT_AVATAR_CONFIG_PATH",
    "DEFAULT_AVATARS_DIR",
    "DEFAULT_COMFYUI_URL",
    "DEFAULT_CONFIG",
    "HUMAN_AVATAR_HANDLE",
    "MAX_COMFYUI_IMAGE_BYTES",
    "MAX_COMFYUI_WORKFLOW_BYTES",
    "MAX_CONCURRENT_LIMIT",
    "MAX_STYLE_WORDS",
    "MAX_STYLE_WORD_CHARS",
    "MAX_UPLOAD_IMAGE_BYTES",
    "MAX_USER_PROMPT_CHARS",
    "PROVIDER_LOCAL_COMFYUI",
    "PROVIDER_NANO_BANANA",
    "AvatarPipelineError",
    "AvatarProviderForbiddenError",
    "assert_provider_allowed",
    "avatar_exists",
    "comfyui_generator",
    "delete_avatar",
    "derive_alpha_pfp_prompt",
    "derive_human_pfp_prompt",
    "generate_alpha_avatar",
    "generate_human_avatar",
    "get_avatar_config",
    "get_avatar_meta",
    "get_avatar_path",
    "get_avatars_dir",
    "get_config_path",
    "get_stale_style_handles",
    "inject_comfyui_prompt",
    "is_avatar_style_stale",
    "is_basalt_busy",
    "load_config",
    "normalize_handle",
    "reset_rate_limit_state",
    "run_rate_limited_backfill",
    "sanitize_alpha_custom_prompts",
    "sanitize_comfyui_prompt_node",
    "sanitize_style_words",
    "save_config",
    "save_uploaded_avatar",
    "validate_comfyui_url",
    "validate_comfyui_workflow_json",
    "validate_comfyui_workflow_path",
    "validate_uploaded_image_bytes",
]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: The durable avatar cache and its config, next to the rest of ``~/.wolfepack``.
DEFAULT_AVATARS_DIR = pathlib.Path.home() / ".wolfepack" / "avatars"
DEFAULT_AVATAR_CONFIG_PATH = pathlib.Path.home() / ".wolfepack" / "avatar-config.json"

#: The only image providers this pipeline may ever call: Antigravity Nano Banana
#: ($0 OpenRouter) and Local ComfyUI (loopback / RFC1918 / Tailscale only).
#: OpenRouter, Claude, OpenAI, and ALL paid/external APIs are strictly forbidden.
PROVIDER_NANO_BANANA = "antigravity_nano_banana"
PROVIDER_LOCAL_COMFYUI = "local_comfyui"
ALLOWED_IMAGE_PROVIDERS = frozenset({PROVIDER_NANO_BANANA, PROVIDER_LOCAL_COMFYUI})

#: Default local ComfyUI endpoint and safety caps (wp-l4a.11).
DEFAULT_COMFYUI_URL = "http://127.0.0.1:8188"
MAX_COMFYUI_WORKFLOW_BYTES = 512 * 1024
MAX_COMFYUI_IMAGE_BYTES = 20 * 1024 * 1024
DEFAULT_COMFYUI_TIMEOUT_SEC = 180.0
DEFAULT_COMFYUI_POLL_INTERVAL_SEC = 0.25
MAX_COMFYUI_PROMPT_NODE_CHARS = 64

#: RFC1918 + Tailscale CGNAT ranges permitted for local_comfyui URLs.
_COMFYUI_ALLOWED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale CGNAT (RFC 6598)
)
_LINK_LOCAL_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
)
_ULA_IPV6_NETWORK: ipaddress.IPv6Network = ipaddress.ip_network("fc00::/7")
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "fd00:ec2::254",
})
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PROMPT_NODE_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?$")
_POSITIVE_INPUT_KEYS: tuple[str, ...] = ("text", "prompt", "clip_l", "t5xxl", "positive")
_NEGATIVE_TEXT_HINTS: tuple[str, ...] = (
    "bad anatomy", "low quality", "worst quality", "blurry",
    "deformed", "watermark", "ugly", "nsfw", "disfigured", "extra limbs",
)

#: Avatars are square ``512x512`` by design: one size, so the UI never scales.
AVATAR_SIZE = 512

#: At most three sanitized aesthetic style words, each at most 32 characters.
MAX_STYLE_WORDS = 3
MAX_STYLE_WORD_CHARS = 32

#: Backfill is deliberately gentle: never more than two in flight, and the
#: configured value is clamped into ``1..MAX_CONCURRENT_LIMIT``.
DEFAULT_MAX_CONCURRENT = 2
MAX_CONCURRENT_LIMIT = 2

#: Seconds between two generations in one sweep, so a backfill is a slow trickle
#: rather than a burst that starves the rest of the fleet.
DEFAULT_MIN_INTERVAL_SEC = 15.0

#: A handle is a slug: it becomes a filename, so the pattern is strict and
#: anchors both ends. ``..``, ``/`` and ``\`` can never survive it.
_HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

_HTML_TAG_RE = re.compile(r"<[^>]*>")
#: Anything that is not a letter, digit, space, hyphen or underscore is dropped
#: from a style word, which removes control characters and punctuation alike.
_STYLE_UNSAFE_RE = re.compile(r"[^a-z0-9 _-]+")
_WS_RE = re.compile(r"\s+")

DEFAULT_CONFIG: dict[str, Any] = {
    "alpha_auto_pfp_enabled": False,
    "style_words": [],
    "max_concurrent": DEFAULT_MAX_CONCURRENT,
    "min_interval_sec": DEFAULT_MIN_INTERVAL_SEC,
    "image_provider": PROVIDER_NANO_BANANA,
    "comfyui_url": DEFAULT_COMFYUI_URL,
    "comfyui_workflow_json": "",
    "comfyui_workflow_path": "",
    "comfyui_prompt_node": "",
    "comfyui_fallback_to_nano_banana": False,
    "alpha_custom_prompts": {},
}

#: ``agy`` (Antigravity) CLI arguments for a headless Nano Banana ($0) image
#: generation turn. The prompt is delivered on stdin via ``--input-format text``
#: (matching ``server._spawn_agy_run_thread`` and avoiding Windows argv length
#: limits). Overridable with the ``WOLFEPACK_NANO_BANANA_ARGS`` env var (a JSON
#: array of strings) so an ``agy`` version with different flags can be supported
#: without a code change — the default never names a paid provider and never
#: invokes the nonexistent ``agy image generate`` subcommand.
_DEFAULT_NANO_BANANA_ARGS: tuple[str, ...] = (
    "--mode",
    "accept-edits",
    "--input-format",
    "text",
    "--output-format",
    "json",
    "--dangerously-skip-permissions",
)

#: Allowed image extensions and upper size bound when resolving the file path
#: returned by Antigravity's built-in ``image-generator`` subagent.
_ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_MAX_RAW_IMAGE_BYTES: int = 25 * 1024 * 1024

#: RIFF....WEBP: enough to recognise a WebP without decoding it.
_WEBP_MAGIC = b"RIFF"

#: Reserved handle for the Human / CEO custom profile picture (wp-l4a.9).
HUMAN_AVATAR_HANDLE = "human"

#: Strict decoded byte cap for human-uploaded profile pictures (5 MiB).
MAX_UPLOAD_IMAGE_BYTES = 5 * 1024 * 1024

#: Upper bound for optional human & per-Alpha portrait prompt / persona text (wp-l4a.11).
MAX_USER_PROMPT_CHARS = 750

#: Allowed MIME types for human-uploaded profile pictures.
_ALLOWED_UPLOAD_MIMES = frozenset({"image/png", "image/jpeg", "image/jpg", "image/webp"})
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"


class AvatarPipelineError(ValueError):
    """A caller error in the avatar pipeline (bad handle, bad config, bad request)."""


class AvatarProviderForbiddenError(AvatarPipelineError):
    """A generator tried to use a provider other than Antigravity Nano Banana.

    Carries the stable ``openrouter_image_gen_forbidden`` code in its message so
    the HTTP layer can map it to a ``400`` without re-deriving the reason.
    """


# ---------------------------------------------------------------------------
# Rate-limit state
# ---------------------------------------------------------------------------

#: One generation at a time, globally: the pipeline is a gentle trickle by
#: design, and holding the lock across the inter-generation wait is what makes
#: ``min_interval_sec`` a real spacing rather than a per-caller hint.
_GEN_LOCK = threading.RLock()
_LAST_GEN_TS: float = 0.0

#: ``agy`` binary path -> ``(probed_at_monotonic, supported)`` verdict cache for
#: the capability probe (wp-l4a.5). Cleared by :func:`reset_rate_limit_state`;
#: the probe helpers live in the "Nano Banana CLI capability" section below.
_AGY_IMAGE_PROBE_CACHE: dict[str, tuple[float, bool]] = {}


def reset_rate_limit_state() -> None:
    """Forget the last generation timestamp and the CLI probe cache.

    Used by tests between cases and on a fresh server boot: pacing restarts
    from "nothing rendered yet", and a stale ``image``-unsupported verdict is
    re-probed rather than served from cache.
    """
    global _LAST_GEN_TS
    with _GEN_LOCK:
        _LAST_GEN_TS = 0.0
        _AGY_IMAGE_PROBE_CACHE.clear()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc_now_iso(ts: float | None = None) -> str:
    """Strict ``YYYY-MM-DDTHH:MM:SSZ`` UTC timestamp (matches the beads sidecars)."""
    if ts is None:
        ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    return (
        datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _env_path(name: str) -> pathlib.Path | None:
    """A path from env var *name*, or ``None`` when unset/blank."""
    raw = str(os.environ.get(name) or "").strip()
    return pathlib.Path(raw) if raw else None


def get_avatars_dir() -> pathlib.Path:
    """The avatar cache directory (``WOLFEPACK_AVATARS_DIR`` wins over the default).

    Resolved per call, never cached: a test that repoints the module constant or
    the env var must take effect immediately.
    """
    return _env_path("WOLFEPACK_AVATARS_DIR") or pathlib.Path(DEFAULT_AVATARS_DIR)


def get_config_path() -> pathlib.Path:
    """The avatar config file (``WOLFEPACK_AVATAR_CONFIG_PATH`` wins over the default)."""
    return _env_path("WOLFEPACK_AVATAR_CONFIG_PATH") or pathlib.Path(DEFAULT_AVATAR_CONFIG_PATH)


def normalize_handle(raw: Any) -> str:
    """Validate an Alpha handle as a safe filename slug, or raise ``ValueError``.

    Strict on purpose: the handle becomes ``<handle>.webp`` under the avatar
    directory, so ``..``, ``/``, ``\\`` and absolute paths must not survive.
    """
    if not isinstance(raw, str):
        raise AvatarPipelineError("Alpha handle must be a string")
    slug = raw.strip().lower()
    if not slug or not _HANDLE_RE.match(slug):
        raise AvatarPipelineError(
            "Alpha handle must start with a-z0-9, use only [a-z0-9_-], "
            "and be at most 32 characters"
        )
    return slug


def sanitize_style_words(raw: Any) -> list[str]:
    """Normalize up to ``MAX_STYLE_WORDS`` aesthetic style words.

    Accepts a list/tuple of words or one comma-separated string. Each word is
    lowercased, stripped of HTML tags, control characters and punctuation, and
    clipped to ``MAX_STYLE_WORD_CHARS``; empty results are dropped and the
    survivors are de-duplicated case-insensitively, keeping the first spelling
    and the caller's order. Anything past the third word is discarded rather
    than rejected, so a stale config can never brick the feature.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        candidates: Iterable[Any] = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        candidates = list(raw)
    else:
        raise AvatarPipelineError("style_words must be a list of strings or a comma-separated string")

    out: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        if item is None:
            continue
        text = str(item)
        text = _HTML_TAG_RE.sub(" ", text)
        # Replace C0/C1 control characters and DEL with a space (rather than
        # dropping them) before the allow-list pass: a newline inside a word must
        # not smuggle a prompt line break, and it must not fuse two words either.
        text = "".join(ch if ch.isprintable() else " " for ch in text)
        text = _STYLE_UNSAFE_RE.sub(" ", text.lower())
        text = _WS_RE.sub(" ", text).strip(" -_")
        if not text:
            continue
        text = text[:MAX_STYLE_WORD_CHARS].strip(" -_")
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= MAX_STYLE_WORDS:
            break
    return out


def _clamp_concurrency(raw: Any) -> int:
    """Clamp ``max_concurrent`` into ``1..MAX_CONCURRENT_LIMIT`` (never raises)."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENT
    return max(1, min(MAX_CONCURRENT_LIMIT, value))


def _clamp_interval(raw: Any) -> float:
    """Clamp ``min_interval_sec`` into ``0..600`` (never raises)."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_MIN_INTERVAL_SEC
    if value != value:  # NaN
        return DEFAULT_MIN_INTERVAL_SEC
    return max(0.0, min(600.0, value))


def _unwrap_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP literal and unwrap IPv4-mapped IPv6 addresses (matches remote_basalt_adapter)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for link-local, unspecified, multicast, or IPv6 ULA (``fc00::/7``) addresses."""
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    for net in _LINK_LOCAL_NETWORKS:
        if ip.version == net.version and ip in net:
            return True
    if isinstance(ip, ipaddress.IPv6Address) and ip in _ULA_IPV6_NETWORK:
        return True
    return False


def _looks_like_obfuscated_ip(host: str) -> bool:
    """True for decimal/hex/octal/shorthand numeric IPv4 obfuscations."""
    low = str(host or "").strip().lower().rstrip(".")
    if not low or ":" in low:
        return False
    labels = low.split(".")
    if not all(_NUMERIC_LABEL_RE.match(lbl) for lbl in labels):
        return False
    for lbl in labels:
        if lbl.startswith("0x"):
            return True
        if len(lbl) > 1 and lbl.startswith("0"):
            return True
    if len(labels) != 4:
        return True
    try:
        ipaddress.IPv4Address(low)
    except ValueError:
        return True
    return False


def validate_comfyui_url(raw_url: Any) -> str:
    """Strict SSRF-safe validation for local ComfyUI endpoint URLs (wp-l4a.11).

    Permits ONLY ``http://`` or ``https://`` targeting:
    - loopback (``127.0.0.0/8``, ``::1``, ``localhost``)
    - RFC1918 private LAN (``10.0.0.0/8``, ``172.16.0.0/12``, ``192.168.0.0/16``)
    - Tailscale CGNAT (``100.64.0.0/10``)

    Rejects public IPs, cloud metadata (``169.254.169.254``), link-local, ULA,
    unspecified (``0.0.0.0``, ``::``), multicast, obfuscated/octal/hex/decimal/
    shorthand IPv4, embedded credentials, query/fragment, control chars,
    non-http schemes, and arbitrary/unresolved DNS hostnames.
    """
    text = str(raw_url or "").strip()
    if not text:
        raise AvatarPipelineError("comfyui_url must be an http:// or https:// URL")
    if _CTRL_CHARS_RE.search(text):
        raise AvatarPipelineError("comfyui_url must not contain control characters")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise AvatarPipelineError(
            f"comfyui_url scheme must be http or https (got {parsed.scheme!r})"
        )
    if "@" in parsed.netloc:
        raise AvatarPipelineError("comfyui_url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise AvatarPipelineError("comfyui_url must not contain query parameters or fragments")
    try:
        port = parsed.port
    except ValueError as exc:
        raise AvatarPipelineError(f"comfyui_url has an invalid port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise AvatarPipelineError("comfyui_url port must be between 1 and 65535")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise AvatarPipelineError("comfyui_url must include a host")
    if host in _BLOCKED_METADATA_HOSTS:
        raise AvatarPipelineError(
            f"comfyui_url host {host!r} is a blocked metadata endpoint (SSRF guard)"
        )
    if _looks_like_obfuscated_ip(host):
        raise AvatarPipelineError(
            f"obfuscated or non-canonical numeric IPv4 host rejected: {host!r}"
        )
    ip = _unwrap_ip(host)
    if ip is not None:
        if _is_blocked_ip(ip):
            raise AvatarPipelineError(
                f"comfyui_url host {host!r} is in a blocked link-local/unspecified/multicast/ULA range"
            )
        if ip.is_loopback:
            return text.rstrip("/")
        if any(ip.version == net.version and ip in net for net in _COMFYUI_ALLOWED_NETWORKS):
            return text.rstrip("/")
        raise AvatarPipelineError(
            f"comfyui_url host {host!r} is not loopback, RFC1918 private LAN, or Tailscale CGNAT"
        )
    if host == "localhost":
        return text.rstrip("/")
    raise AvatarPipelineError(
        f"comfyui_url host {host!r} is rejected (only localhost, loopback, RFC1918, or Tailscale IPs allowed)"
    )


def sanitize_comfyui_prompt_node(raw: Any) -> str:
    """Validate optional explicit prompt node spec (``node_id`` or ``node_id.field``)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) > MAX_COMFYUI_PROMPT_NODE_CHARS or not _PROMPT_NODE_RE.match(text):
        raise AvatarPipelineError(
            "comfyui_prompt_node must be a node ID or node_id.field (alphanumeric, _ or -)"
        )
    return text


def validate_comfyui_workflow_path(raw_path: Any) -> str:
    """Validate an optional local ComfyUI workflow ``.json`` path (no traversal/symlinks)."""
    text = str(raw_path or "").strip()
    if not text:
        return ""
    if _CTRL_CHARS_RE.search(text) or "\x00" in text:
        raise AvatarPipelineError("comfyui_workflow_path must not contain control characters")
    if _PATH_TRAVERSAL_RE.search(text):
        raise AvatarPipelineError("comfyui_workflow_path must not contain path traversal ('..')")
    p = pathlib.Path(text)
    if p.suffix.lower() != ".json":
        raise AvatarPipelineError("comfyui_workflow_path must end with .json")
    if p.is_symlink():
        raise AvatarPipelineError("comfyui_workflow_path must not be a symlink")
    # Also reject symlinked parents when the path exists on disk.
    try:
        if p.exists():
            for parent in p.parents:
                if parent.is_symlink():
                    raise AvatarPipelineError("comfyui_workflow_path must not traverse a symlink")
    except OSError as exc:
        raise AvatarPipelineError(f"comfyui_workflow_path unreadable: {exc}") from exc
    return str(p)


def validate_comfyui_workflow_json(raw: Any) -> tuple[dict[str, Any] | None, str]:
    """Validate API-format ComfyUI workflow JSON (max 512 KB).

    Returns ``(workflow_dict_or_none, serialized_json_or_empty)``.
    """
    if raw is None or raw == "":
        return None, ""
    if isinstance(raw, dict):
        text = json.dumps(raw, separators=(",", ":"), ensure_ascii=False)
        if len(text.encode("utf-8")) > MAX_COMFYUI_WORKFLOW_BYTES:
            raise AvatarPipelineError(
                f"comfyui_workflow_json exceeds the {MAX_COMFYUI_WORKFLOW_BYTES // 1024} KB limit"
            )
        parsed = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, ""
        if len(text.encode("utf-8")) > MAX_COMFYUI_WORKFLOW_BYTES:
            raise AvatarPipelineError(
                f"comfyui_workflow_json exceeds the {MAX_COMFYUI_WORKFLOW_BYTES // 1024} KB limit"
            )
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise AvatarPipelineError(f"comfyui_workflow_json is not valid JSON: {exc}") from exc
    else:
        raise AvatarPipelineError("comfyui_workflow_json must be a JSON string or object")

    if not isinstance(parsed, dict) or not parsed:
        raise AvatarPipelineError("comfyui_workflow_json must be a non-empty API-format node map")
    for node_id, node in parsed.items():
        if not isinstance(node_id, str) or not isinstance(node, dict):
            raise AvatarPipelineError("comfyui_workflow_json entries must map node_id -> object")
        if "class_type" not in node or not isinstance(node.get("class_type"), str):
            raise AvatarPipelineError(
                f"comfyui_workflow_json node {node_id!r} missing string class_type (use API format)"
            )
        if "inputs" in node and not isinstance(node.get("inputs"), dict):
            raise AvatarPipelineError(
                f"comfyui_workflow_json node {node_id!r} inputs must be an object"
            )
    return parsed, json.dumps(parsed, indent=2, ensure_ascii=False)


def sanitize_alpha_custom_prompts(raw: Any) -> dict[str, str]:
    """Normalize ``alpha_custom_prompts`` dict (``normalized_handle -> sanitized_prompt``)."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for raw_handle, raw_prompt in raw.items():
        try:
            handle = normalize_handle(raw_handle)
        except AvatarPipelineError:
            continue
        clean = _sanitize_user_prompt(raw_prompt)
        if clean:
            out[handle] = clean
    return out


def normalize_config(raw: Any) -> dict[str, Any]:
    """Coerce any stored/partial config into the canonical, validated shape.

    Unknown keys are dropped and every field is repaired rather than rejected:
    a hand-edited ``avatar-config.json`` that gained a typo still yields a
    usable config with the feature safely off.
    """
    src = raw if isinstance(raw, dict) else {}
    raw_provider = str(src.get("image_provider") or PROVIDER_NANO_BANANA).strip().lower()
    image_provider = raw_provider if raw_provider in ALLOWED_IMAGE_PROVIDERS else PROVIDER_NANO_BANANA
    try:
        comfyui_url = validate_comfyui_url(src.get("comfyui_url") or DEFAULT_COMFYUI_URL)
    except AvatarPipelineError:
        comfyui_url = DEFAULT_COMFYUI_URL
    try:
        _, wf_json_str = validate_comfyui_workflow_json(src.get("comfyui_workflow_json"))
    except AvatarPipelineError:
        wf_json_str = ""
    try:
        wf_path = validate_comfyui_workflow_path(src.get("comfyui_workflow_path"))
    except AvatarPipelineError:
        wf_path = ""
    try:
        prompt_node = sanitize_comfyui_prompt_node(src.get("comfyui_prompt_node"))
    except AvatarPipelineError:
        prompt_node = ""
    return {
        "alpha_auto_pfp_enabled": bool(src.get("alpha_auto_pfp_enabled", False)),
        "style_words": sanitize_style_words(src.get("style_words")),
        "max_concurrent": _clamp_concurrency(src.get("max_concurrent", DEFAULT_MAX_CONCURRENT)),
        "min_interval_sec": _clamp_interval(src.get("min_interval_sec", DEFAULT_MIN_INTERVAL_SEC)),
        "image_provider": image_provider,
        "comfyui_url": comfyui_url,
        "comfyui_workflow_json": wf_json_str,
        "comfyui_workflow_path": wf_path,
        "comfyui_prompt_node": prompt_node,
        "comfyui_fallback_to_nano_banana": bool(src.get("comfyui_fallback_to_nano_banana", False)),
        "alpha_custom_prompts": sanitize_alpha_custom_prompts(src.get("alpha_custom_prompts")),
    }


# ---------------------------------------------------------------------------
# Config read / write
# ---------------------------------------------------------------------------


def load_config(path: pathlib.Path | str | None = None) -> dict[str, Any]:
    """Read the avatar config, repaired and validated; missing/corrupt -> defaults.

    Never raises and never creates the file: reading a config must be safe on a
    machine that has never enabled the feature.
    """
    target = pathlib.Path(path) if path is not None else get_config_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return dict(DEFAULT_CONFIG)
    if isinstance(raw, dict) and isinstance(raw.get("config"), dict):
        # Tolerate a ``{"config": {...}}`` wrapper (the shape the GET route returns).
        raw = raw["config"]
    return normalize_config(raw)


def save_config(patch: dict[str, Any], path: pathlib.Path | str | None = None) -> dict[str, Any]:
    """Merge *patch* into the stored config and write it atomically.

    Returns the normalized config that was written. The parent directory is
    created on demand, and the write goes through a temp file + ``os.replace``
    so a crash can never leave a half-written config behind.
    """
    if not isinstance(patch, dict):
        raise AvatarPipelineError("config patch must be an object")
    target = pathlib.Path(path) if path is not None else get_config_path()
    merged = load_config(target)
    merged.update(patch)
    final = normalize_config(merged)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".avatar-config-", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(final, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return final


def get_avatar_config() -> dict[str, Any]:
    """The public config view: the stored config plus the resolved cache directory."""
    cfg = load_config()
    return {
        **cfg,
        "avatars_dir": str(get_avatars_dir()),
        "size": AVATAR_SIZE,
        "max_user_prompt_chars": MAX_USER_PROMPT_CHARS,
        "allowed_image_providers": sorted(ALLOWED_IMAGE_PROVIDERS),
    }


# ---------------------------------------------------------------------------
# Provider guard ($0 only: Nano Banana or local ComfyUI)
# ---------------------------------------------------------------------------


def assert_provider_allowed(provider: Any) -> str:
    """Return *provider* when it is an allowed $0 provider, else refuse.

    Raises :class:`AvatarProviderForbiddenError` — a ``ValueError`` — with the
    stable ``openrouter_image_gen_forbidden`` code for every other provider
    (OpenRouter, Claude, OpenAI, empty, or unknown), so a paid/external image
    provider can never be reached by accident or by omission.
    """
    name = str(provider or "").strip().lower()
    if name in ALLOWED_IMAGE_PROVIDERS:
        return name
    raise AvatarProviderForbiddenError(
        "openrouter_image_gen_forbidden: only Antigravity Nano Banana or "
        "local ComfyUI ($0 OpenRouter) are permitted"
    )


# ---------------------------------------------------------------------------
# Prompt derivation
# ---------------------------------------------------------------------------

#: Field aliases, most-specific first: a record may carry the persona under
#: either name depending on which roster version wrote it.
_PRONOUN_FIELDS = ("pronouns", "gender")
_PACK_FIELDS = ("pack_affinity", "pack_id", "pack")
_ROLE_FIELDS = ("role", "tier")
_TRAIT_FIELDS = ("traits", "personality")


def _first_text(rec: dict, fields: Sequence[str], default: str = "") -> str:
    """The first non-blank string among *fields*, else *default*."""
    for field in fields:
        value = rec.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)) and value:
            joined = ", ".join(str(v).strip() for v in value if str(v).strip())
            if joined:
                return joined
    return default


def _list_text(rec: dict, fields: Sequence[str]) -> list[str]:
    """Every trait-ish value on *rec* as a flat list of non-blank strings."""
    out: list[str] = []
    for field in fields:
        value = rec.get(field)
        if isinstance(value, str):
            out.extend(part.strip() for part in value.split(",") if part.strip())
        elif isinstance(value, (list, tuple)):
            out.extend(str(part).strip() for part in value if str(part).strip())
    return out


def derive_alpha_pfp_prompt(
    alpha_rec: dict,
    style_words: list[str] = (),
    custom_prompt: str = "",
) -> str:
    """Derive a deterministic 512x512 portrait prompt from one Alpha record.

    Reads the Alpha's own persona — ``name``/``handle``, ``traits`` (or
    ``personality``), ``pronouns`` (or ``gender``) and ``pack_affinity``/``role``
    — optionally enriches it with a sanitized ``custom_prompt`` (up to 750
    chars), and appends up to three sanitized aesthetic ``style_words``. The
    trailing clause fixes the composition (square, centered, no text or
    watermark) so every Alpha's portrait stays usable behind a circular avatar
    crop.
    """
    rec = alpha_rec if isinstance(alpha_rec, dict) else {}
    handle = str(rec.get("handle") or "").strip().lower()
    name = str(rec.get("name") or "").strip() or (handle.capitalize() if handle else "Alpha")
    traits = _list_text(rec, _TRAIT_FIELDS)
    pronouns = _first_text(rec, _PRONOUN_FIELDS)
    pack = _first_text(rec, _PACK_FIELDS)
    role = _first_text(rec, _ROLE_FIELDS, default="alpha")
    styles = sanitize_style_words(style_words)
    clean_custom = _sanitize_user_prompt(custom_prompt)

    subject = f"Square {AVATAR_SIZE}x{AVATAR_SIZE} profile portrait of {name}"
    if handle:
        subject += f" (@{handle})"
    parts = [subject + f", an {role} of the {pack} pack." if pack else subject + f", an {role}."]
    if clean_custom:
        parts.append(f"Custom direction: {clean_custom}.")
    elif traits:
        parts.append(f"Character: {', '.join(traits)}.")
    if pronouns:
        parts.append(f"Pronouns: {pronouns}.")
    if styles:
        parts.append(f"Style: {' '.join(styles)}.")
    parts.append(
        "Head-and-shoulders composition, centered, calm uncluttered background, "
        "clean silhouette for a circular avatar crop. "
        "No text, no letters, no watermark, no logo."
    )
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Cache paths & metadata
# ---------------------------------------------------------------------------


def get_avatar_path(handle: str) -> pathlib.Path:
    """``<avatars_dir>/<handle>.webp`` — the durable cached avatar."""
    return get_avatars_dir() / (normalize_handle(handle) + ".webp")


def get_avatar_meta_path(handle: str) -> pathlib.Path:
    """``<avatars_dir>/<handle>.meta.json`` — the prompt/provenance sidecar."""
    return get_avatars_dir() / (normalize_handle(handle) + ".meta.json")


def avatar_exists(handle: str) -> bool:
    """True when a non-empty cached ``.webp`` exists for *handle*."""
    try:
        path = get_avatar_path(handle)
    except AvatarPipelineError:
        return False
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def get_avatar_meta(handle: str) -> dict[str, Any] | None:
    """The metadata sidecar for *handle*, or ``None`` when absent/unreadable."""
    try:
        target = get_avatar_meta_path(handle)
    except AvatarPipelineError:
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _write_meta(handle: str, meta: dict[str, Any]) -> pathlib.Path:
    """Write the metadata sidecar atomically next to the avatar."""
    target = get_avatar_meta_path(handle)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".avatar-meta-", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(meta, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _sha256_file(path: pathlib.Path) -> str:
    """Streaming sha256 of a file, so the tooltip can prove what was rendered."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Default generator: Antigravity Nano Banana via the `agy` CLI
# ---------------------------------------------------------------------------


def _find_agy_bin() -> str | None:
    """Locate the Antigravity ``agy`` CLI, or ``None`` when it is not installed.

    Mirrors ``providers._find_agy_bin`` but stays stdlib-local so this module
    can be imported on its own. ``WOLFE_AGY_BIN`` / ``WOLFEPACK_AGY_BIN`` win,
    which is also how a test or a non-default install points at its own binary.
    """
    for env_name in ("WOLFEPACK_AGY_BIN", "WOLFE_AGY_BIN"):
        override = str(os.environ.get(env_name) or "").strip()
        if override:
            try:
                return override if pathlib.Path(override).is_file() else None
            except OSError:
                return None
    found = shutil.which("agy")
    if found:
        return found
    candidates: list[pathlib.Path] = []
    if os.name == "nt":
        local_app = pathlib.Path(
            os.environ.get("LOCALAPPDATA") or (pathlib.Path.home() / "AppData" / "Local")
        )
        candidates.extend([
            local_app / "agy" / "bin" / "agy.exe",
            local_app / "agy" / "bin" / "agy.cmd",
        ])
    candidates.extend([
        pathlib.Path.home() / ".local" / "bin" / "agy",
        pathlib.Path("/usr/local/bin/agy"),
    ])
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
    return None


def _nano_banana_args() -> list[str]:
    """The ``agy`` argument vector, honouring ``WOLFEPACK_NANO_BANANA_ARGS``.

    Even when overridden, any arg referencing a forbidden external image
    provider (e.g. OpenRouter) raises :class:`AvatarProviderForbiddenError`.
    """
    raw = str(os.environ.get("WOLFEPACK_NANO_BANANA_ARGS") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, list) and parsed and all(isinstance(p, str) for p in parsed):
            joined = " ".join(parsed).lower()
            for token in ("openrouter", "openai", "anthropic", "dall-e", "dalle",
                          "midjourney", "ideogram", "replicate", "stability"):
                if token in joined:
                    raise AvatarProviderForbiddenError(
                        f"WOLFEPACK_NANO_BANANA_ARGS may not reference forbidden provider '{token}'; "
                        "Alpha avatars are strictly Antigravity Nano Banana ONLY"
                    )
            return list(parsed)
    return list(_DEFAULT_NANO_BANANA_ARGS)


# ---------------------------------------------------------------------------
# Nano Banana CLI capability (wp-l4a.5)
# ---------------------------------------------------------------------------

#: Signatures of an ``agy`` build rejecting the *command line itself* — an
#: unknown subcommand, an undefined flag, a usage dump — rather than failing
#: while generating. Hitting one of these with the default ``image generate``
#: vector means the machine has no Nano Banana support: that is a 503
#: (``nano_banana_unavailable``), not a generic 500 ``generation_failed``.
_UNSUPPORTED_AGY_CLI_MARKERS = (
    "usage of agy",
    "unknown command",
    "unknown subcommand",
    "no such subcommand",
    "flag provided but not defined",
    "unknown flag",
    "unrecognized command",
    "unrecognized flag",
    "unrecognized argument",
)

#: The capability probe is a cheap ``image --help``: it must not outlast a
#: healthy CLI's start-up, and a verdict stays cached only briefly so an
#: ``agy`` upgrade is picked up without a restart.
_AGY_PROBE_TIMEOUT_SEC = 5.0
_AGY_PROBE_TTL_SEC = 300.0


def _build_nano_banana_cli_prompt(prompt: str, size: int = AVATAR_SIZE) -> str:
    """Build the stdin prompt instructing ``agy`` to run its Nano Banana subagent.

    Strictly Antigravity ``image-generator`` ($0) only — explicitly forbids
    calling OpenRouter or any other paid/external image API.
    """
    brief = str(prompt or "").strip()
    return (
        "Use your built-in `image-generator` subagent (Antigravity Nano Banana, $0) "
        f"to generate a 1:1 square editorial portrait ({size}x{size} target) matching "
        "the visual brief below. Do NOT call OpenRouter or any external or paid image API. "
        "Wait for the subagent to finish and reply with ONLY the saved image file path.\n\n"
        f"Visual brief:\n{brief}\n"
    )


_IMAGE_EXT_PATTERN = r"(?:\.png|\.jpe?g|\.webp)"
_FILE_URI_RE = re.compile(
    r"file://[^\s\"'`<>()\[\]]+" + _IMAGE_EXT_PATTERN,
    re.IGNORECASE,
)
_ABS_WIN_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/][^\r\n\"'`<>|?*]+" + _IMAGE_EXT_PATTERN,
    re.IGNORECASE,
)
_ABS_POSIX_PATH_RE = re.compile(
    r"/(?:[^\s\"'`<>()\[\]:]+/)*[^\s\"'`<>()\[\]:/]+" + _IMAGE_EXT_PATTERN,
    re.IGNORECASE,
)
_PATH_TRAVERSAL_RE = re.compile(r"(^|[\\/])\.\.([\\/]|$)")

_UNAVAILABLE_AGY_AUTH_MARKERS = (
    "not logged in",
    "please login",
    "agy login",
    "unauthenticated",
    "authentication required",
    "no credentials",
    "sign in required",
)


def _strip_candidate_wrapper(raw: str) -> str:
    """Remove surrounding markdown/quote/bracket wrappers from a path token."""
    return str(raw or "").strip().strip("`'\"").lstrip("([<").rstrip(")]>.,;")


def _file_uri_to_path(uri: str) -> str:
    """Convert a ``file:///...`` URI to a local filesystem path string."""
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme.lower() != "file":
        return uri
    decoded = urllib.parse.unquote(parsed.path or "")
    # Windows drive letter URIs arrive as `/C:/path/to/file.png`.
    if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
        decoded = decoded[1:]
    return decoded


def _collect_strings_from_json(value: Any, out: list[str]) -> None:
    """Recursively collect string leaves from parsed ``agy --output-format json``."""
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        # Prefer fields most likely to hold the final answer first.
        preferred = ("path", "file_path", "image_path", "result", "response", "text", "content", "message")
        seen = set()
        for key in preferred:
            if key in value:
                seen.add(key)
                _collect_strings_from_json(value[key], out)
        for key, item in value.items():
            if key not in seen:
                _collect_strings_from_json(item, out)
    elif isinstance(value, list):
        for item in value:
            _collect_strings_from_json(item, out)


def _extract_image_path_candidates(text: str) -> list[str]:
    """Extract candidate image file paths from ``agy`` JSON or plain text output."""
    raw = str(text or "").strip()
    if not raw:
        return []
    chunks: list[str] = []
    # Try JSON first (agy --output-format json), including JSON lines.
    if raw.startswith("{") or raw.startswith("["):
        try:
            _collect_strings_from_json(json.loads(raw), chunks)
        except ValueError:
            pass
    if not chunks:
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    _collect_strings_from_json(json.loads(s), chunks)
                except ValueError:
                    pass
    chunks.append(raw)

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        cleaned = _strip_candidate_wrapper(item)
        if not cleaned:
            return
        if cleaned.lower().startswith("file://"):
            cleaned = _file_uri_to_path(cleaned)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)

    for chunk in chunks:
        stripped = _strip_candidate_wrapper(chunk)
        # If the whole chunk looks like a direct path/URI, try it first.
        if stripped and "\n" not in stripped:
            cand = _file_uri_to_path(stripped) if stripped.lower().startswith("file://") else stripped
            if pathlib.PureWindowsPath(cand).suffix.lower() in _ALLOWED_IMAGE_EXTENSIONS or (
                pathlib.PurePosixPath(cand).suffix.lower() in _ALLOWED_IMAGE_EXTENSIONS
            ):
                _add(stripped)
        for match in _FILE_URI_RE.findall(chunk):
            _add(match)
        for match in _ABS_WIN_PATH_RE.findall(chunk):
            _add(match)
        for match in _ABS_POSIX_PATH_RE.findall(chunk):
            _add(match)
    return candidates


def _validate_image_candidate(
    raw_candidate: str,
    work_dir: pathlib.Path | None = None,
) -> tuple[pathlib.Path | None, str]:
    """Validate a candidate image path returned by ``agy``.

    Rejects traversal (``..``), symlinks, non-image extensions,
    missing/non-regular files, empty files, and files larger than
    :data:`_MAX_RAW_IMAGE_BYTES`. Relative paths are resolved against
    *work_dir* when provided.
    """
    cleaned = _strip_candidate_wrapper(raw_candidate)
    if not cleaned:
        return None, "empty image path"
    if _PATH_TRAVERSAL_RE.search(cleaned):
        return None, f"rejected path traversal in image path: {cleaned!r}"
    candidate_path = pathlib.Path(cleaned)
    if not candidate_path.is_absolute() and work_dir is not None:
        candidate_path = pathlib.Path(work_dir) / candidate_path
    suffix = candidate_path.suffix.lower()
    if suffix not in _ALLOWED_IMAGE_EXTENSIONS:
        return None, f"unsupported image extension {suffix!r}"
    try:
        if candidate_path.is_symlink():
            return None, f"rejected symlink image path: {candidate_path}"
        resolved = candidate_path.resolve()
    except (OSError, ValueError) as exc:
        return None, f"invalid image path: {exc}"
    if resolved.suffix.lower() not in _ALLOWED_IMAGE_EXTENSIONS:
        return None, f"unsupported resolved image extension {resolved.suffix!r}"
    try:
        if not resolved.is_file():
            return None, f"image file does not exist: {resolved}"
        size = resolved.stat().st_size
    except OSError as exc:
        return None, f"image file unreadable: {exc}"
    if size <= 0:
        return None, f"image file is empty: {resolved}"
    if size > _MAX_RAW_IMAGE_BYTES:
        return None, f"image file exceeds size limit ({size} > {_MAX_RAW_IMAGE_BYTES} bytes)"
    return resolved, ""


def _resolve_generated_image_path(
    stdout_text: str,
    stderr_text: str,
    fallback_path: pathlib.Path | None = None,
    work_dir: pathlib.Path | None = None,
) -> tuple[pathlib.Path | None, str]:
    """Find and validate the generated image path from ``agy`` output or fallback."""
    if fallback_path is not None:
        try:
            if fallback_path.is_file() or fallback_path.is_symlink():
                valid, reason = _validate_image_candidate(str(fallback_path), work_dir=work_dir)
                if valid is not None:
                    return valid, ""
                return None, reason
        except OSError:
            pass
    last_reason = ""
    for source in (stdout_text, stderr_text):
        for candidate in _extract_image_path_candidates(source):
            valid, reason = _validate_image_candidate(candidate, work_dir=work_dir)
            if valid is not None:
                return valid, ""
            if reason:
                last_reason = reason
    return None, last_reason or "no valid generated image path found in `agy` output"


def _is_unsupported_agy_cli_error(detail: str) -> bool:
    """True when *detail* is the CLI rejecting the invocation itself.

    Matches the usage/unknown-subcommand/unknown-flag signatures Go and Cobra
    CLIs print (``Usage of agy.EXE:``, ``unknown command "image"``,
    ``flag provided but not defined: -provider``, ...). Generic runtime
    failures ("boom", a network error, a model refusal) never match, so they
    keep their existing ``generation_failed`` contract.
    """
    text = str(detail or "").lower()
    return any(marker in text for marker in _UNSUPPORTED_AGY_CLI_MARKERS)


def _is_agy_auth_error(detail: str) -> bool:
    """True when *detail* indicates ``agy`` is unauthenticated."""
    text = str(detail or "").lower()
    return any(marker in text for marker in _UNAVAILABLE_AGY_AUTH_MARKERS)


def _agy_missing_result() -> dict[str, Any]:
    """The structured failure for "no ``agy`` CLI on this machine"."""
    return {
        "ok": False,
        "code": "nano_banana_unavailable",
        "error": "Antigravity `agy` CLI not found; Nano Banana image generation is unavailable",
        "provider": PROVIDER_NANO_BANANA,
    }


def _unsupported_agy_cli_result(detail: str) -> dict[str, Any]:
    """The structured failure for an ``agy`` build without usable Nano Banana support.

    The message is actionable: it says what is missing and names the
    ``WOLFEPACK_NANO_BANANA_ARGS`` override as the way to point the pipeline at
    the argument vector the installed build does support.
    """
    snippet = " ".join(str(detail or "").split())[:200]
    hint = f" ({snippet})" if snippet else ""
    return {
        "ok": False,
        "code": "nano_banana_unavailable",
        "error": (
            "the installed `agy` CLI could not run Nano Banana image generation"
            f"{hint}; verify `agy` is updated and signed in, or set "
            "WOLFEPACK_NANO_BANANA_ARGS (a JSON array of strings) to the "
            "argument vector your `agy` build supports"
        ),
        "provider": PROVIDER_NANO_BANANA,
    }


def _probe_agy_image_support(agy_bin: str) -> bool | None:
    """Fast capability check: does ``agy`` have an ``image`` subcommand?

    ``True`` when a probed ``image --help`` succeeds cleanly, ``False`` only on
    definitive evidence (usage/unknown-command output), and ``None`` when the
    probe could not run or proved nothing — callers must then fall through to
    the real generation, whose own error output is classified. The verdict is
    cached briefly per binary path (:data:`_AGY_IMAGE_PROBE_CACHE`);
    :func:`reset_rate_limit_state` clears the cache for tests.
    """
    now = time.monotonic()
    cached = _AGY_IMAGE_PROBE_CACHE.get(agy_bin)
    if cached is not None and (now - cached[0]) < _AGY_PROBE_TTL_SEC:
        return cached[1]
    try:
        proc = subprocess.run(
            [agy_bin, "image", "--help"], capture_output=True,
            timeout=_AGY_PROBE_TIMEOUT_SEC, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = ((proc.stderr or b"") + b"\n" + (proc.stdout or b"")).decode("utf-8", "replace")
    if _is_unsupported_agy_cli_error(output):
        verdict = False
    elif proc.returncode == 0:
        verdict = True
    else:
        # Non-zero without a usage signature is not definitive evidence about
        # the subcommand (auth, network, ...): stay fail-open and uncached.
        return None
    _AGY_IMAGE_PROBE_CACHE[agy_bin] = (now, verdict)
    return verdict


def _encode_webp(raw_path: pathlib.Path, out_path: pathlib.Path, size: int) -> dict[str, Any]:
    """Turn the generator's raw image into a ``size``x``size`` WebP at *out_path*.

    Writes into a sibling temporary file and atomically replaces *out_path*
    via ``os.replace`` so a mid-write crash can never leave a partial WebP.
    Prefers Pillow (``ImageOps.fit`` gives the square center-crop an avatar
    needs), then the ``cwebp``/ImageMagick CLIs. A raw file that is *already*
    a WebP is passed through untouched. Returns a structured result; when no
    encoder is available it reports ``webp_encoder_unavailable`` rather than
    writing a mislabelled file.
    """
    head = b""
    try:
        with open(raw_path, "rb") as fh:
            head = fh.read(16)
    except OSError as exc:
        return {"ok": False, "code": "generation_failed", "error": f"raw output unreadable: {exc}"}

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".avatar-", suffix=".webp.tmp", dir=str(out_path.parent)
    )
    os.close(tmp_fd)
    tmp_path = pathlib.Path(tmp_name)

    def _commit(encoder_name: str) -> dict[str, Any]:
        os.replace(tmp_path, out_path)
        return {"ok": True, "encoder": encoder_name}

    def _has_webp_magic(path: pathlib.Path) -> bool:
        try:
            with open(path, "rb") as fh:
                header = fh.read(12)
        except OSError:
            return False
        return len(header) >= 12 and header[:4] == _WEBP_MAGIC and header[8:12] == b"WEBP"

    try:
        if head[:4] == _WEBP_MAGIC and head[8:12] == b"WEBP":
            try:
                shutil.copyfile(raw_path, tmp_path)
                return _commit("passthrough")
            except OSError as exc:
                return {"ok": False, "code": "generation_failed", "error": f"could not cache webp: {exc}"}

        try:
            from PIL import Image, ImageOps  # type: ignore[import-not-found]
        except Exception:
            Image = ImageOps = None  # type: ignore[assignment]

        if Image is not None and ImageOps is not None:
            try:
                with Image.open(raw_path) as img:
                    fitted = ImageOps.fit(img.convert("RGB"), (size, size))
                    fitted.save(tmp_path, format="WEBP", quality=88, method=4)
                return _commit("pillow")
            except Exception as exc:
                return {"ok": False, "code": "generation_failed", "error": f"webp encode failed: {exc}"}

        cwebp = shutil.which("cwebp")
        if cwebp:
            try:
                proc = subprocess.run(
                    [cwebp, "-quiet", "-resize", str(size), str(size), "-q", "88",
                     str(raw_path), "-o", str(tmp_path)],
                    capture_output=True, timeout=120, check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {"ok": False, "code": "generation_failed", "error": f"cwebp failed: {exc}"}
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0 and _has_webp_magic(tmp_path):
                return _commit("cwebp")

        magick = shutil.which("magick") or shutil.which("convert")
        if magick:
            try:
                proc = subprocess.run(
                    [magick, str(raw_path), "-resize", f"{size}x{size}^",
                     "-gravity", "center", "-extent", f"{size}x{size}", str(tmp_path)],
                    capture_output=True, timeout=120, check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {"ok": False, "code": "generation_failed", "error": f"imagemagick failed: {exc}"}
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0 and _has_webp_magic(tmp_path):
                return _commit("imagemagick")

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            try:
                proc = subprocess.run(
                    [
                        ffmpeg, "-y", "-i", str(raw_path),
                        "-vf", f"scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size}",
                        "-c:v", "libwebp", "-quality", "88", "-f", "webp", str(tmp_path),
                    ],
                    capture_output=True, timeout=120, check=False, shell=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {"ok": False, "code": "generation_failed", "error": f"ffmpeg failed: {exc}"}
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0 and _has_webp_magic(tmp_path):
                return _commit("ffmpeg")

        return {
            "ok": False,
            "code": "webp_encoder_unavailable",
            "error": "no WebP encoder available (install Pillow, cwebp, ImageMagick, or ffmpeg with libwebp)",
        }
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def default_generator(prompt: str, out_path: pathlib.Path, size: int = AVATAR_SIZE) -> dict[str, Any]:
    """Render *prompt* to a ``size``x``size`` WebP at *out_path* with Nano Banana.

    The default ``generator_fn``. Shells out to the Antigravity ``agy`` CLI in
    headless print mode (``--input-format text --output-format json``), asking
    ``agy`` to invoke its built-in ``image-generator`` subagent (Nano Banana,
    ``$0``). Never calls OpenRouter or any paid image provider, and there is no
    fallback path that could do so. Failures are always structured so the route
    answers with a clear status instead of a traceback:

    * ``agy`` missing, unauthenticated, rejecting the CLI vector, or failing to
      return a valid generated image path: ``nano_banana_unavailable`` — HTTP
      503, because the request was fine and the machine cannot render right now.
    * Everything else that stops a render: ``generation_failed`` /
      ``generation_timeout``, exactly as before.
    """
    agy_bin = _find_agy_bin()
    if not agy_bin:
        return _agy_missing_result()
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = pathlib.Path(tempfile.mkdtemp(prefix="nano-banana-"))
    raw_path = work_dir / "raw.png"
    prompt_file = work_dir / "prompt.txt"
    try:
        prompt_file.write_text(str(prompt), encoding="utf-8", newline="\n")
        cli_prompt = _build_nano_banana_cli_prompt(prompt, size)
        args = [
            part.replace("{prompt_file}", str(prompt_file))
                .replace("{out}", str(raw_path))
                .replace("{size}", f"{size}x{size}")
            for part in _nano_banana_args()
        ]
        try:
            proc = subprocess.run(
                [agy_bin, *args],
                input=cli_prompt.encode("utf-8"),
                capture_output=True,
                timeout=300,
                check=False,
                cwd=str(work_dir),
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "code": "generation_timeout",
                    "error": "Nano Banana generation timed out", "provider": PROVIDER_NANO_BANANA}
        except OSError as exc:
            return {"ok": False, "code": "nano_banana_unavailable",
                    "error": f"could not run `agy`: {exc}", "provider": PROVIDER_NANO_BANANA}
        stdout_text = (proc.stdout or b"").decode("utf-8", "replace").strip()
        stderr_text = (proc.stderr or b"").decode("utf-8", "replace").strip()
        detail = stderr_text or stdout_text
        if proc.returncode != 0:
            if _is_unsupported_agy_cli_error(detail) or _is_agy_auth_error(detail):
                return _unsupported_agy_cli_result(detail)
            return {
                "ok": False,
                "code": "generation_failed",
                "error": f"`agy` exited {proc.returncode}: {detail[:500] or 'no output'}",
                "provider": PROVIDER_NANO_BANANA,
            }
        resolved_image, reason = _resolve_generated_image_path(
            stdout_text, stderr_text, fallback_path=raw_path, work_dir=work_dir,
        )
        if resolved_image is None:
            if _is_unsupported_agy_cli_error(detail) or _is_agy_auth_error(detail):
                return _unsupported_agy_cli_result(detail)
            return {
                "ok": False,
                "code": "nano_banana_unavailable",
                "error": f"Nano Banana did not produce a valid image ({reason})",
                "provider": PROVIDER_NANO_BANANA,
            }
        encoded = _encode_webp(resolved_image, out_path, size)
        if not encoded.get("ok"):
            return {**encoded, "provider": PROVIDER_NANO_BANANA}
        return {"ok": True, "provider": PROVIDER_NANO_BANANA, "encoder": encoded.get("encoder")}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


#: Identity anchor for the pre-lock fast-fail in :func:`generate_alpha_avatar`:
#: the *real* default generator. A test that patches ``default_generator`` (the
#: HTTP harness does) is never mistaken for it, so the hermetic stubs keep
#: running even on a machine where ``agy`` is not installed.
_DEFAULT_GENERATOR_FN = default_generator


# ---------------------------------------------------------------------------
# Local ComfyUI Provider (wp-l4a.11) — SSRF-safe, Basalt-idle VRAM guard
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect blocker so ComfyUI HTTP calls never bounce to SSRF targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"ComfyUI redirect blocked ({code})",
            headers,
            fp,
        )


def _is_negative_prompt_node(node: dict[str, Any], text_val: str) -> bool:
    """Heuristic check for negative prompt CLIPTextEncode nodes."""
    meta = node.get("_meta")
    if isinstance(meta, dict):
        title = str(meta.get("title") or "").lower()
        if "negative" in title or "neg prompt" in title:
            return True
    low = text_val.lower()
    if any(hint in low for hint in _NEGATIVE_TEXT_HINTS):
        return True
    return False


def inject_comfyui_prompt(
    workflow: dict[str, Any],
    prompt: str,
    *,
    prompt_node: str = "",
    seed: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Inject *prompt* (and fresh seed) into a deep copy of an API-format ComfyUI workflow.

    Priority:
    1. Explicit ``{{PROMPT}}`` placeholder anywhere in string inputs.
    2. Explicit ``prompt_node`` (``node_id`` or ``node_id.field``).
    3. Auto-detect positive ``CLIPTextEncode*`` / ``TextEncode*`` node, skipping
       negative nodes when another candidate exists.
    """
    if not isinstance(workflow, dict) or not workflow:
        raise AvatarPipelineError("ComfyUI workflow must be a non-empty dict")
    wf = copy.deepcopy(workflow)
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        raise AvatarPipelineError("ComfyUI prompt must not be empty")

    fresh_seed = int(seed) if seed is not None else (secrets.randbelow(2**31 - 1) + 1)
    for node in wf.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for key in ("seed", "noise_seed"):
            val = inputs.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                inputs[key] = fresh_seed

    # 1. Explicit {{PROMPT}} placeholder replacement.
    placeholder_hits: list[str] = []
    for node_id, node in wf.items():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for key, val in list(inputs.items()):
            if isinstance(val, str) and "{{PROMPT}}" in val:
                inputs[key] = val.replace("{{PROMPT}}", clean_prompt)
                placeholder_hits.append(f"{node_id}.{key}")
    if placeholder_hits:
        return wf, {
            "mode": "placeholder",
            "targets": placeholder_hits,
            "node_id": placeholder_hits[0].split(".", 1)[0],
            "field": placeholder_hits[0].split(".", 1)[1],
            "seed": fresh_seed,
        }

    # 2. Explicit prompt_node (e.g. "6" or "6.text").
    spec = sanitize_comfyui_prompt_node(prompt_node)
    if spec:
        if "." in spec:
            target_id, target_field = spec.split(".", 1)
        else:
            target_id, target_field = spec, ""
        node = wf.get(target_id)
        if not isinstance(node, dict):
            raise AvatarPipelineError(f"ComfyUI prompt node {target_id!r} not found in workflow")
        inputs = node.setdefault("inputs", {})
        if not isinstance(inputs, dict):
            raise AvatarPipelineError(f"ComfyUI prompt node {target_id!r} inputs must be an object")
        if not target_field:
            for candidate_key in _POSITIVE_INPUT_KEYS:
                if candidate_key in inputs and isinstance(inputs[candidate_key], str):
                    target_field = candidate_key
                    break
            if not target_field:
                target_field = "text"
        inputs[target_field] = clean_prompt
        return wf, {
            "mode": "explicit",
            "node_id": target_id,
            "field": target_field,
            "seed": fresh_seed,
        }

    # 3. Auto-detect positive CLIPTextEncode / TextEncode* node.
    candidates: list[tuple[bool, int, str, str]] = []
    for node_id, node in wf.items():
        if not isinstance(node, dict):
            continue
        class_type = str(node.get("class_type") or "").strip().lower()
        is_text_encode = (
            class_type in ("cliptextencode", "cliptextencodeflux", "cliptextencodesdxl")
            or class_type.startswith("textencode")
            or "textencode" in class_type
        )
        if not is_text_encode:
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        chosen_key = ""
        chosen_text = ""
        for idx, key in enumerate(_POSITIVE_INPUT_KEYS):
            val = inputs.get(key)
            if isinstance(val, str):
                chosen_key = key
                chosen_text = val
                is_neg = _is_negative_prompt_node(node, chosen_text)
                candidates.append((is_neg, idx, str(node_id), chosen_key))
                break
        _ = chosen_text

    if not candidates:
        raise AvatarPipelineError(
            "Could not auto-detect a positive prompt node in ComfyUI workflow; "
            "set comfyui_prompt_node or include {{PROMPT}}"
        )
    # Prefer non-negative nodes first, then preferred field order.
    candidates.sort(key=lambda item: (1 if item[0] else 0, item[1]))
    _, _, chosen_id, chosen_field = candidates[0]
    wf[chosen_id]["inputs"][chosen_field] = clean_prompt
    return wf, {
        "mode": "auto",
        "node_id": chosen_id,
        "field": chosen_field,
        "seed": fresh_seed,
    }


def _packrun_runs_dirs() -> list[pathlib.Path]:
    """Candidate directories containing packrun ``*.meta.json`` sidecars."""
    dirs: list[pathlib.Path] = []
    env_dir = _env_path("WOLFEPACK_PACKRUN_RUNS_DIR")
    if env_dir is not None:
        dirs.append(env_dir)
    repo_runs = pathlib.Path(__file__).resolve().parents[1] / "packrun" / "runs"
    dirs.append(repo_runs)
    home_runs = pathlib.Path.home() / ".wolfepack" / "packrun" / "runs"
    dirs.append(home_runs)
    return dirs


def is_basalt_busy() -> bool:
    """Return True if any active ``local-basalt`` run is currently in progress.

    Fail-closed on running Basalt metadata so ComfyUI never competes for VRAM
    with Qwen4-35B-A3B (~25.5GB on a 32GB local GPU).
    """
    for runs_dir in _packrun_runs_dirs():
        try:
            if not runs_dir.is_dir():
                continue
            for meta_file in runs_dir.glob("*.meta.json"):
                try:
                    data = json.loads(meta_file.read_text(encoding="utf-8"))
                except (OSError, ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                status = str(data.get("status") or "").strip().lower()
                model = str(data.get("model") or "").strip().lower()
                if status == "running" and model in ("local-basalt", "basalt"):
                    return True
        except OSError:
            continue
    return False


def _sanitize_comfyui_image_part(value: Any, *, allow_empty: bool = False) -> str:
    """Validate ComfyUI ``filename`` / ``subfolder`` query parts against traversal."""
    text = str(value or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise AvatarPipelineError("ComfyUI output image filename is empty")
    if _CTRL_CHARS_RE.search(text) or "\x00" in text:
        raise AvatarPipelineError("ComfyUI output image path contains control characters")
    if _PATH_TRAVERSAL_RE.search(text) or "\\" in text:
        raise AvatarPipelineError("ComfyUI output image path contains unsafe traversal")
    if not allow_empty and "/" in text:
        raise AvatarPipelineError("ComfyUI output image filename must not contain slashes")
    return text


def _free_comfyui_vram(base_url: str, opener: urllib.request.OpenerDirector, timeout: float = 10.0) -> bool:
    """Best-effort ``POST <base_url>/free`` to unload models and release GPU VRAM."""
    payload = json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/free",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read(1024)
        return True
    except Exception:
        return False


def _load_comfyui_workflow(config: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Load and validate ComfyUI workflow from config JSON string or safe ``.json`` path."""
    raw_json = config.get("comfyui_workflow_json")
    if isinstance(raw_json, dict) and raw_json:
        try:
            wf, _ = validate_comfyui_workflow_json(raw_json)
            return wf, None, None
        except AvatarPipelineError as exc:
            return None, "comfyui_workflow_invalid", str(exc)
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            wf, _ = validate_comfyui_workflow_json(raw_json)
            return wf, None, None
        except AvatarPipelineError as exc:
            return None, "comfyui_workflow_invalid", str(exc)

    raw_path = config.get("comfyui_workflow_path")
    if isinstance(raw_path, str) and raw_path.strip():
        try:
            safe_path = validate_comfyui_workflow_path(raw_path)
            p = pathlib.Path(safe_path)
            data = p.read_bytes()
            if len(data) > MAX_COMFYUI_WORKFLOW_BYTES:
                return (
                    None,
                    "comfyui_workflow_invalid",
                    f"workflow file exceeds the {MAX_COMFYUI_WORKFLOW_BYTES // 1024} KB limit",
                )
            wf, _ = validate_comfyui_workflow_json(data.decode("utf-8"))
            return wf, None, None
        except (AvatarPipelineError, OSError, UnicodeDecodeError) as exc:
            return None, "comfyui_workflow_invalid", str(exc)

    return None, "comfyui_workflow_missing", "No ComfyUI API-format workflow JSON configured"


def comfyui_generator(
    prompt: str,
    out_path: pathlib.Path,
    size: int = AVATAR_SIZE,
    *,
    config: dict[str, Any] | None = None,
    is_basalt_busy_fn: Callable[[], bool] | None = None,
    timeout_sec: float = DEFAULT_COMFYUI_TIMEOUT_SEC,
    poll_interval_sec: float = DEFAULT_COMFYUI_POLL_INTERVAL_SEC,
    http_opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, Any]:
    """Render *prompt* via a local SSRF-validated ComfyUI server (wp-l4a.11).

    Guards:
    - Strict SSRF URL check (loopback, RFC1918, Tailscale CGNAT only).
    - No-redirect HTTP opener.
    - Basalt-idle VRAM guard (refuses with ``comfyui_basalt_busy`` unless
      ``comfyui_fallback_to_nano_banana`` is enabled).
    - Mandatory ``finally:`` ``POST /free`` (`unload_models=true, free_memory=true`)
      even on timeout, HTTP error, or exception.
    - 20 MB image download cap + filename/subfolder traversal sanitization.
    """
    cfg = config if isinstance(config, dict) else load_config()
    try:
        base_url = validate_comfyui_url(cfg.get("comfyui_url") or DEFAULT_COMFYUI_URL)
    except AvatarPipelineError as exc:
        return {
            "ok": False,
            "code": "invalid_comfyui_url",
            "error": str(exc),
            "provider": PROVIDER_LOCAL_COMFYUI,
        }

    busy_check = is_basalt_busy_fn or is_basalt_busy
    try:
        basalt_busy = bool(busy_check())
    except Exception:
        basalt_busy = False
    if basalt_busy:
        if bool(cfg.get("comfyui_fallback_to_nano_banana", False)):
            return default_generator(prompt, out_path, size)
        return {
            "ok": False,
            "code": "comfyui_basalt_busy",
            "error": (
                "Local GPU is busy running Basalt — wait until Basalt is idle "
                "or enable Nano Banana fallback"
            ),
            "provider": PROVIDER_LOCAL_COMFYUI,
        }

    workflow, wf_err_code, wf_err_msg = _load_comfyui_workflow(cfg)
    if workflow is None:
        return {
            "ok": False,
            "code": wf_err_code or "comfyui_workflow_missing",
            "error": wf_err_msg or "ComfyUI workflow JSON is missing",
            "provider": PROVIDER_LOCAL_COMFYUI,
        }

    try:
        patched_wf, _ = inject_comfyui_prompt(
            workflow,
            prompt,
            prompt_node=str(cfg.get("comfyui_prompt_node") or ""),
        )
    except AvatarPipelineError as exc:
        return {
            "ok": False,
            "code": "comfyui_prompt_node_invalid",
            "error": str(exc),
            "provider": PROVIDER_LOCAL_COMFYUI,
        }

    opener = http_opener or urllib.request.build_opener(_NoRedirectHandler())
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = pathlib.Path(tempfile.mkdtemp(prefix="comfyui-avatar-"))
    deadline = time.monotonic() + max(0.5, float(timeout_sec))

    try:
        # 1. Submit workflow prompt.
        submit_body = json.dumps(
            {"prompt": patched_wf, "client_id": "wolfeden-avatar"},
            ensure_ascii=False,
        ).encode("utf-8")
        submit_req = urllib.request.Request(
            f"{base_url}/prompt",
            data=submit_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(submit_req, timeout=30) as resp:
                raw_submit = resp.read(1024 * 1024)
            submit_json = json.loads(raw_submit.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return {
                "ok": False,
                "code": "comfyui_unavailable",
                "error": f"ComfyUI /prompt returned HTTP {exc.code}: {exc.reason}",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            return {
                "ok": False,
                "code": "comfyui_unavailable",
                "error": f"Could not submit prompt to ComfyUI: {exc}",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }

        prompt_id = str((submit_json or {}).get("prompt_id") or "").strip()
        if not prompt_id or _CTRL_CHARS_RE.search(prompt_id) or "/" in prompt_id or ".." in prompt_id:
            return {
                "ok": False,
                "code": "comfyui_error",
                "error": "ComfyUI did not return a valid prompt_id",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }

        # 2. Poll /history/<prompt_id> until an output image appears.
        first_image: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            hist_req = urllib.request.Request(
                f"{base_url}/history/{urllib.parse.quote(prompt_id, safe='')}",
                method="GET",
            )
            try:
                with opener.open(hist_req, timeout=15) as resp:
                    raw_hist = resp.read(4 * 1024 * 1024)
                hist_json = json.loads(raw_hist.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return {
                    "ok": False,
                    "code": "comfyui_error",
                    "error": f"ComfyUI /history returned HTTP {exc.code}: {exc.reason}",
                    "provider": PROVIDER_LOCAL_COMFYUI,
                }
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                return {
                    "ok": False,
                    "code": "comfyui_unavailable",
                    "error": f"Failed polling ComfyUI history: {exc}",
                    "provider": PROVIDER_LOCAL_COMFYUI,
                }

            entry = hist_json.get(prompt_id) if isinstance(hist_json, dict) else None
            if isinstance(entry, dict):
                status = entry.get("status")
                if isinstance(status, dict) and str(status.get("status_str") or "").lower() == "error":
                    return {
                        "ok": False,
                        "code": "comfyui_error",
                        "error": "ComfyUI workflow execution failed",
                        "provider": PROVIDER_LOCAL_COMFYUI,
                    }
                outputs = entry.get("outputs")
                if isinstance(outputs, dict):
                    for node_out in outputs.values():
                        if not isinstance(node_out, dict):
                            continue
                        images = node_out.get("images")
                        if isinstance(images, list) and images:
                            if isinstance(images[0], dict):
                                first_image = images[0]
                                break
                    if first_image is not None:
                        break
            time.sleep(max(0.01, float(poll_interval_sec)))

        if first_image is None:
            return {
                "ok": False,
                "code": "generation_timeout",
                "error": "ComfyUI generation timed out waiting for output image",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }

        # 3. Validate image metadata and download via /view.
        try:
            filename = _sanitize_comfyui_image_part(first_image.get("filename"), allow_empty=False)
            subfolder = _sanitize_comfyui_image_part(first_image.get("subfolder"), allow_empty=True)
            img_type = str(first_image.get("type") or "output").strip().lower()
            if img_type not in ("output", "temp", "input"):
                img_type = "output"
        except AvatarPipelineError as exc:
            return {
                "ok": False,
                "code": "comfyui_error",
                "error": str(exc),
                "provider": PROVIDER_LOCAL_COMFYUI,
            }

        qs = urllib.parse.urlencode(
            {"filename": filename, "subfolder": subfolder, "type": img_type}
        )
        view_req = urllib.request.Request(f"{base_url}/view?{qs}", method="GET")
        try:
            with opener.open(view_req, timeout=30) as resp:
                img_bytes = resp.read(MAX_COMFYUI_IMAGE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            return {
                "ok": False,
                "code": "comfyui_error",
                "error": f"ComfyUI /view returned HTTP {exc.code}: {exc.reason}",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }
        except OSError as exc:
            return {
                "ok": False,
                "code": "comfyui_unavailable",
                "error": f"Failed downloading image from ComfyUI: {exc}",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }

        if not img_bytes:
            return {
                "ok": False,
                "code": "comfyui_error",
                "error": "ComfyUI returned an empty image payload",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }
        if len(img_bytes) > MAX_COMFYUI_IMAGE_BYTES:
            return {
                "ok": False,
                "code": "comfyui_error",
                "error": f"ComfyUI image exceeds the {MAX_COMFYUI_IMAGE_BYTES // (1024 * 1024)} MB cap",
                "provider": PROVIDER_LOCAL_COMFYUI,
            }

        ext = pathlib.Path(filename).suffix.lower()
        if ext not in _ALLOWED_IMAGE_EXTENSIONS:
            ext = ".png"
        raw_path = work_dir / f"comfyui{ext}"
        raw_path.write_bytes(img_bytes)

        encoded = _encode_webp(raw_path, out_path, size)
        if not encoded.get("ok"):
            return {**encoded, "provider": PROVIDER_LOCAL_COMFYUI}
        return {"ok": True, "provider": PROVIDER_LOCAL_COMFYUI, "encoder": encoded.get("encoder")}
    finally:
        # CRITICAL: Always release ComfyUI VRAM so it never camps on the local GPU.
        _free_comfyui_vram(base_url, opener)
        shutil.rmtree(work_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


def _respect_min_interval(min_interval_sec: float) -> None:
    """Sleep until ``min_interval_sec`` has passed since the last *successful* render.

    Called while holding ``_GEN_LOCK``, so two concurrent callers space out
    instead of racing. Only a prior success (``_LAST_GEN_TS > 0``) creates a
    wait, and with nothing ever rendered successfully there is nothing to wait
    for: a failed attempt never paces the next caller. ``time.sleep`` is used
    directly (tests patch it). The timestamp itself is stamped by
    :func:`_stamp_last_generation` once ``generate()`` returns ``ok=True``.
    """
    if min_interval_sec > 0 and _LAST_GEN_TS > 0:
        remaining = float(min_interval_sec) - (time.monotonic() - _LAST_GEN_TS)
        if remaining > 0:
            time.sleep(remaining)


def _stamp_last_generation() -> None:
    """Record that a render just succeeded — call while holding ``_GEN_LOCK``.

    wp-l4a.5: only a success consumes the rate-limit slot. Previously the
    timestamp was stamped *before* generation, so a failed ``agy`` invocation
    (missing or unsupported CLI) still paced every following caller: each
    clicked regenerate slept ``min_interval_sec`` under ``_GEN_LOCK`` for work
    that never happened — the 15-second stall behind the queue of 500s.
    """
    global _LAST_GEN_TS
    _LAST_GEN_TS = time.monotonic()


def generate_alpha_avatar(
    alpha_rec: dict,
    *,
    force: bool = False,
    generator_fn: Callable[..., dict] | None = None,
    style_words: Sequence[str] | None = None,
    prompt_override: str | None = None,
    custom_prompt: str | None = None,
    is_basalt_busy_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Generate (or serve from cache) one Alpha's 512x512 WebP avatar.

    * A cached ``.webp`` is returned as-is unless ``force=True`` — a regenerate
      is the only thing that re-renders.
    * The opt-in toggle is enforced whenever ``force`` is false: with
      ``alpha_auto_pfp_enabled`` off, an un-forced call refuses with
      ``auto_pfp_disabled``. ``force=True`` (a Human pressing regenerate, or an
      Alpha regenerating its own portrait) is the explicit single-Alpha bypass.
    * ``style_words`` overrides the configured words for this one render.
    * ``custom_prompt`` (up to 750 chars) overrides ``alpha_custom_prompts[handle]``
      from config and still appends global ``style_words``.
    * The generator's reported provider is checked against
      ``ALLOWED_IMAGE_PROVIDERS`` *after* it runs, so a callback that reached for
      OpenRouter is refused rather than cached.

    Returns a structured result: ``{"ok": True, handle, path, meta, cached}`` or
    ``{"ok": False, code, error}``. Never raises for a provider/caller error
    that the HTTP layer can map to a status — except the forbidden-provider
    ``ValueError``, which is deliberately loud.
    """
    handle = normalize_handle((alpha_rec or {}).get("handle"))
    out_path = get_avatar_path(handle)
    meta_path = get_avatar_meta_path(handle)

    if not force and avatar_exists(handle):
        return {
            "ok": True,
            "handle": handle,
            "path": str(out_path),
            "meta": get_avatar_meta(handle),
            "cached": True,
        }

    config = load_config()
    if not force and not config["alpha_auto_pfp_enabled"]:
        return {
            "ok": False,
            "handle": handle,
            "code": "auto_pfp_disabled",
            "error": "Alpha auto-PFP generation is disabled; enable it or pass force=true",
        }

    styles = sanitize_style_words(
        style_words if style_words is not None else config["style_words"]
    )
    if prompt_override:
        prompt = str(prompt_override).strip()
    else:
        effective_custom = (
            custom_prompt
            if custom_prompt is not None
            else (config.get("alpha_custom_prompts") or {}).get(handle, "")
        )
        prompt = derive_alpha_pfp_prompt(alpha_rec or {}, styles, custom_prompt=str(effective_custom or ""))

    use_comfyui = (
        generator_fn is None
        and config.get("image_provider") == PROVIDER_LOCAL_COMFYUI
    )
    if generator_fn is not None:
        generate = generator_fn
    elif use_comfyui:
        def _run_comfy(p: str, op: pathlib.Path, sz: int) -> dict[str, Any]:
            return comfyui_generator(
                p, op, sz, config=config, is_basalt_busy_fn=is_basalt_busy_fn,
            )
        generate = _run_comfy
    else:
        generate = default_generator

    # Pre-lock fast-fail (wp-l4a.5): the real default generator cannot render
    # at all without the `agy` CLI. A guaranteed-immediate failure must not
    # acquire _GEN_LOCK, sleep out min_interval_sec, or touch the pacing
    # timestamp, so repeated clicks on a machine without Nano Banana answer
    # 503 instantly instead of stalling one another. Patched generators (the
    # HTTP test harness) are never the real function, so this stays hermetic.
    if not use_comfyui and generate is _DEFAULT_GENERATOR_FN and _find_agy_bin() is None:
        return {"handle": handle, **_agy_missing_result()}

    with _GEN_LOCK:
        _respect_min_interval(float(config["min_interval_sec"]))
        try:
            result = generate(prompt, out_path, AVATAR_SIZE)
        except AvatarProviderForbiddenError:
            raise
        except Exception as exc:
            return {
                "ok": False,
                "handle": handle,
                "code": "generation_failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        # wp-l4a.5: the pacing timestamp is stamped only after a render that
        # actually succeeded. A failed attempt never consumes the rate-limit
        # slot, so the next caller is not made to sleep min_interval_sec for
        # work that never happened.
        if isinstance(result, dict) and result.get("ok"):
            _stamp_last_generation()

    if not isinstance(result, dict):
        return {
            "ok": False,
            "handle": handle,
            "code": "generation_failed",
            "error": "generator returned a non-dict result",
        }
    if not result.get("ok"):
        return {
            "ok": False,
            "handle": handle,
            "code": str(result.get("code") or "generation_failed"),
            "error": str(result.get("error") or "avatar generation failed"),
            "provider": result.get("provider"),
        }

    # $0 guard: whatever the generator claims, only Nano Banana may have run.
    # Checked before anything is cached, so a refused provider leaves no trace
    # behind for a later request to serve as if it were legitimate.
    try:
        provider = assert_provider_allowed(result.get("provider"))
    except AvatarProviderForbiddenError:
        try:
            out_path.unlink()
        except OSError:
            pass
        raise

    try:
        stat = out_path.stat()
    except OSError as exc:
        return {
            "ok": False,
            "handle": handle,
            "code": "generation_failed",
            "error": f"generator reported success but wrote no avatar: {exc}",
        }
    if stat.st_size <= 0:
        return {
            "ok": False,
            "handle": handle,
            "code": "generation_failed",
            "error": "generator wrote an empty avatar file",
        }

    meta = {
        "handle": handle,
        "prompt": prompt,
        "style_words": styles,
        "provider": provider,
        "size": AVATAR_SIZE,
        "generated_at": _utc_now_iso(),
        "sha256": _sha256_file(out_path),
        "bytes": stat.st_size,
        "path": str(out_path),
    }
    _write_meta(handle, meta)
    return {
        "ok": True,
        "handle": handle,
        "path": str(out_path),
        "meta_path": str(meta_path),
        "meta": meta,
        "cached": False,
    }


# ---------------------------------------------------------------------------
# Human / CEO profile picture helpers (wp-l4a.9)
# ---------------------------------------------------------------------------


def _ensure_safe_avatar_target(handle: str) -> tuple[pathlib.Path, pathlib.Path, str | None]:
    """Return ``(avatar_path, meta_path, error)`` rejecting symlinks or escapes."""
    avatars_dir = get_avatars_dir()
    if avatars_dir.is_symlink():
        return avatars_dir, avatars_dir, "avatars directory must not be a symlink"
    out_path = get_avatar_path(handle)
    meta_path = get_avatar_meta_path(handle)
    if out_path.is_symlink() or meta_path.is_symlink():
        return out_path, meta_path, "avatar path must not be a symlink"
    try:
        base_resolved = avatars_dir.resolve()
        out_resolved = out_path.resolve()
        meta_resolved = meta_path.resolve()
        if out_resolved.parent != base_resolved or meta_resolved.parent != base_resolved:
            return out_path, meta_path, "avatar path escapes avatars directory"
    except OSError:
        return out_path, meta_path, "could not resolve avatar path"
    return out_path, meta_path, None


def validate_uploaded_image_bytes(
    data: bytes,
    *,
    source_mime: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Validate uploaded image bytes strictly by size + magic header.

    Returns ``(ext, err_code, err_msg)`` where *ext* is one of ``.png``,
    ``.jpg``, ``.webp`` on success. Never trusts filename or MIME alone;
    rejects SVG, HTML, scripts, corrupted headers, and payloads > 5 MiB.
    """
    if source_mime is not None and str(source_mime).strip():
        norm_mime = str(source_mime).strip().lower().split(";", 1)[0].strip()
        if norm_mime not in _ALLOWED_UPLOAD_MIMES:
            return (
                None,
                "unsupported_image_type",
                "Only PNG, JPEG, and WebP images are allowed (SVG/HTML/other types are rejected).",
            )
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        return None, "invalid_image_data", "Uploaded image is empty."
    if len(data) > MAX_UPLOAD_IMAGE_BYTES:
        return (
            None,
            "image_too_large",
            f"Uploaded image exceeds the {MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MB limit.",
        )
    head = bytes(data[:16])
    if head.startswith(_PNG_MAGIC):
        return ".png", None, None
    if head.startswith(_JPEG_MAGIC):
        return ".jpg", None, None
    if len(head) >= 12 and head[:4] == _WEBP_MAGIC and head[8:12] == b"WEBP":
        return ".webp", None, None
    return (
        None,
        "unsupported_image_type",
        "Unsupported or corrupted image file. Only valid PNG, JPEG, and WebP files are accepted.",
    )


def save_uploaded_avatar(
    handle: str,
    data: bytes,
    *,
    source_mime: str | None = None,
) -> dict[str, Any]:
    """Validate, normalize to 512x512 WebP, and atomically persist an uploaded avatar."""
    norm_handle = normalize_handle(handle)
    ext, err_code, err_msg = validate_uploaded_image_bytes(data, source_mime=source_mime)
    if ext is None:
        return {"ok": False, "handle": norm_handle, "code": err_code or "invalid_image_data", "error": err_msg or "invalid image"}

    out_path, meta_path, path_err = _ensure_safe_avatar_target(norm_handle)
    if path_err is not None:
        return {"ok": False, "handle": norm_handle, "code": "invalid_path", "error": path_err}

    stage_dir = pathlib.Path(tempfile.mkdtemp(prefix="avatar-upload-"))
    raw_path = stage_dir / f"upload{ext}"
    try:
        raw_path.write_bytes(bytes(data))
        encoded = _encode_webp(raw_path, out_path, AVATAR_SIZE)
        if not encoded.get("ok"):
            return {
                "ok": False,
                "handle": norm_handle,
                "code": str(encoded.get("code") or "generation_failed"),
                "error": str(encoded.get("error") or "could not encode uploaded image to WebP"),
            }
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    try:
        stat = out_path.stat()
    except OSError as exc:
        return {"ok": False, "handle": norm_handle, "code": "generation_failed", "error": f"saved avatar missing: {exc}"}

    meta = {
        "handle": norm_handle,
        "source": "upload",
        "provider": "human_upload",
        "prompt": "Custom uploaded profile picture",
        "style_words": [],
        "size": AVATAR_SIZE,
        "encoder": encoded.get("encoder"),
        "generated_at": _utc_now_iso(),
        "sha256": _sha256_file(out_path),
        "bytes": stat.st_size,
        "path": str(out_path),
    }
    _write_meta(norm_handle, meta)
    return {
        "ok": True,
        "handle": norm_handle,
        "path": str(out_path),
        "meta_path": str(meta_path),
        "meta": meta,
    }


def delete_avatar(handle: str) -> dict[str, Any]:
    """Safely delete a cached avatar and its metadata sidecar."""
    norm_handle = normalize_handle(handle)
    out_path, meta_path, path_err = _ensure_safe_avatar_target(norm_handle)
    if path_err is not None:
        return {"ok": False, "handle": norm_handle, "code": "invalid_path", "error": path_err}
    deleted = False
    for target in (out_path, meta_path):
        try:
            if target.exists():
                target.unlink()
                deleted = True
        except OSError as exc:
            return {"ok": False, "handle": norm_handle, "code": "delete_failed", "error": f"could not remove avatar: {exc}"}
    return {"ok": True, "handle": norm_handle, "deleted": deleted}


def _sanitize_user_prompt(raw: Any) -> str:
    if raw is None:
        return ""
    text = _HTML_TAG_RE.sub(" ", str(raw))
    text = "".join(" " if (ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F) else ch for ch in text)
    text = _WS_RE.sub(" ", text).strip()
    return text[:MAX_USER_PROMPT_CHARS].strip()


def derive_human_pfp_prompt(user_prompt: str = "", style_words: Sequence[str] = ()) -> str:
    """Build a Nano Banana portrait prompt for the Human / CEO profile picture."""
    clean_prompt = _sanitize_user_prompt(user_prompt)
    styles = sanitize_style_words(style_words)
    parts = ["Square editorial portrait avatar for the human CEO / creative director."]
    if clean_prompt:
        parts.append(f"Persona & visual cues: {clean_prompt}.")
    if styles:
        parts.append("Aesthetic style: " + ", ".join(styles) + ".")
    parts.append("Clean centered head-and-shoulders framing, expressive lighting, no text, no watermark.")
    return " ".join(parts)


def generate_human_avatar(
    user_prompt: str = "",
    *,
    style_words: Sequence[str] | None = None,
    generator_fn: Callable[..., dict] | None = None,
) -> dict[str, Any]:
    """Generate the Human / CEO avatar via the $0 Antigravity Nano Banana pipeline."""
    _, _, path_err = _ensure_safe_avatar_target(HUMAN_AVATAR_HANDLE)
    if path_err is not None:
        return {"ok": False, "handle": HUMAN_AVATAR_HANDLE, "code": "invalid_path", "error": path_err}
    config = load_config()
    styles = sanitize_style_words(style_words if style_words is not None else config["style_words"])
    prompt = derive_human_pfp_prompt(user_prompt, styles)
    return generate_alpha_avatar(
        {"handle": HUMAN_AVATAR_HANDLE, "name": "Human", "role": "CEO"},
        force=True,
        generator_fn=generator_fn,
        style_words=styles,
        prompt_override=prompt,
    )


# ---------------------------------------------------------------------------
# Gentle rate-limited backfill
# ---------------------------------------------------------------------------


def is_avatar_style_stale(handle: str, style_words: Sequence[str] | None = None) -> bool:
    """True when *handle* is missing a portrait or its cached ``style_words`` differ.

    Uploaded portraits (``meta.source == "upload"``) are NEVER considered stale so
    automated style sweeps cannot overwrite a user-uploaded photo.
    """
    try:
        norm_handle = normalize_handle(handle)
    except AvatarPipelineError:
        return False
    if not avatar_exists(norm_handle):
        return True
    meta = get_avatar_meta(norm_handle)
    if meta is None:
        return True
    if str(meta.get("source") or "").strip().lower() == "upload":
        return False
    target_styles = sanitize_style_words(
        style_words if style_words is not None else load_config()["style_words"]
    )
    cached_styles = sanitize_style_words(meta.get("style_words"))
    return cached_styles != target_styles


def get_stale_style_handles(
    alphas: Sequence[dict],
    style_words: Sequence[str] | None = None,
) -> list[str]:
    """Return deduplicated handles from *alphas* whose cached portrait style is stale."""
    target_styles = sanitize_style_words(
        style_words if style_words is not None else load_config()["style_words"]
    )
    seen: set[str] = set()
    stale: list[str] = []
    for rec in (alphas or []):
        if not isinstance(rec, dict):
            continue
        try:
            handle = normalize_handle(rec.get("handle"))
        except AvatarPipelineError:
            continue
        if handle in seen:
            continue
        seen.add(handle)
        if is_avatar_style_stale(handle, target_styles):
            stale.append(handle)
    return stale


def run_rate_limited_backfill(
    alphas: Sequence[dict],
    *,
    max_batch: int = 2,
    force: bool = False,
    only_stale_style: bool = False,
    handles: Sequence[str] | None = None,
    skip_handles: Sequence[str] | None = None,
    style_words: Sequence[str] | None = None,
    generator_fn: Callable[..., dict] | None = None,
) -> dict[str, Any]:
    """Render at most ``1..2`` Alpha avatars in one gentle sweep.

    Enforces ``alpha_auto_pfp_enabled`` unless ``force=True`` (explicit user
    Regenerate All / style sweep). Skips cached ``.webp`` files unless
    ``force=True`` or ``only_stale_style=True``. Uploaded portraits
    (``source == "upload"``) are never overwritten.

    Optional ``handles`` restricts candidates to that allowlist; optional
    ``skip_handles`` skips already-processed handles so the frontend can drain
    the full roster cleanly across rate-limited requests.

    Returns ``{"ok", enabled, generated[], skipped[], errors[], failed[],
    batch, remaining, total_targets, processed_handles[]}``.
    """
    config = load_config()
    if not force and not config["alpha_auto_pfp_enabled"]:
        return {
            "ok": False,
            "enabled": False,
            "code": "auto_pfp_disabled",
            "error": "Alpha auto-PFP generation is disabled",
            "generated": [],
            "skipped": [],
            "errors": [],
            "failed": [],
            "batch": 0,
            "remaining": 0,
            "total_targets": 0,
            "processed_handles": [],
        }

    try:
        requested = int(max_batch)
    except (TypeError, ValueError):
        requested = DEFAULT_MAX_CONCURRENT
    batch = max(1, min(MAX_CONCURRENT_LIMIT, requested, int(config["max_concurrent"])))

    target_styles = sanitize_style_words(
        style_words if style_words is not None else config["style_words"]
    )

    allowed_handles: set[str] | None = None
    if handles is not None:
        allowed_handles = set()
        for raw_h in handles:
            try:
                allowed_handles.add(normalize_handle(raw_h))
            except AvatarPipelineError:
                continue

    skipped_set: set[str] = set()
    if skip_handles is not None:
        for raw_h in skip_handles:
            try:
                skipped_set.add(normalize_handle(raw_h))
            except AvatarPipelineError:
                continue

    records = [rec for rec in (alphas or []) if isinstance(rec, dict)]
    generated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    processed_handles: list[str] = []
    total_targets = 0
    remaining = 0

    for rec in records:
        try:
            handle = normalize_handle(rec.get("handle"))
        except AvatarPipelineError as exc:
            errors.append({"handle": str(rec.get("handle") or ""), "code": "invalid_handle",
                           "error": str(exc)})
            continue

        if allowed_handles is not None and handle not in allowed_handles:
            continue

        meta = get_avatar_meta(handle) if avatar_exists(handle) else None
        if isinstance(meta, dict) and str(meta.get("source") or "").strip().lower() == "upload":
            skipped.append({"handle": handle, "reason": "upload_protected"})
            continue

        if handle in skipped_set:
            total_targets += 1
            skipped.append({"handle": handle, "reason": "already_processed"})
            continue

        if only_stale_style:
            if not is_avatar_style_stale(handle, target_styles):
                skipped.append({"handle": handle, "reason": "style_current"})
                continue
        elif not force and avatar_exists(handle):
            skipped.append({"handle": handle, "reason": "cached"})
            continue

        total_targets += 1

        if len(processed_handles) >= batch:
            remaining += 1
            continue

        processed_handles.append(handle)
        outcome = generate_alpha_avatar(
            rec,
            force=True,
            generator_fn=generator_fn,
            style_words=target_styles,
        )
        if outcome.get("ok"):
            generated.append({
                "handle": outcome.get("handle"),
                "path": outcome.get("path"),
                "meta": outcome.get("meta"),
                "cached": bool(outcome.get("cached")),
            })
        else:
            errors.append({
                "handle": outcome.get("handle") or handle,
                "code": outcome.get("code"),
                "error": outcome.get("error"),
            })

    return {
        "ok": True,
        "enabled": bool(config["alpha_auto_pfp_enabled"]),
        "generated": generated,
        "skipped": skipped,
        "errors": errors,
        "failed": list(errors),
        "batch": batch,
        "remaining": remaining,
        "total_targets": total_targets,
        "processed_handles": processed_handles,
    }


# ---------------------------------------------------------------------------
# CLI-ish convenience (kept tiny; the routes are the real entry point)
# ---------------------------------------------------------------------------


def _main(argv: Sequence[str] | None = None) -> int:  # pragma: no cover - manual use
    """Minimal ``python avatar_pipeline.py <handle> [style words...]`` helper."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: avatar_pipeline.py <handle> [style word ...]", file=sys.stderr)
        return 2
    rec = {"handle": args[0], "name": args[0].capitalize()}
    out = generate_alpha_avatar(rec, force=True, style_words=args[1:])
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover - manual use
    raise SystemExit(_main())
