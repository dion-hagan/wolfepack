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
  missing it returns a structured ``nano_banana_unavailable`` error.

Layout on disk (overridable by env for tests and non-default installs)::

    ~/.wolfepack/avatar-config.json     # the opt-in toggle, style words, pacing
    ~/.wolfepack/avatars/<handle>.webp  # the durable cached avatar
    ~/.wolfepack/avatars/<handle>.meta.json   # prompt + provenance for the tooltip

The ``.meta.json`` sidecar is what lets the UI hover tooltip show the exact
prompt an avatar was generated from, so a surprising portrait is explainable
without re-running anything.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Sequence

__all__ = [
    "ALLOWED_IMAGE_PROVIDERS",
    "AVATAR_SIZE",
    "DEFAULT_AVATAR_CONFIG_PATH",
    "DEFAULT_AVATARS_DIR",
    "DEFAULT_CONFIG",
    "MAX_CONCURRENT_LIMIT",
    "MAX_STYLE_WORDS",
    "MAX_STYLE_WORD_CHARS",
    "PROVIDER_NANO_BANANA",
    "AvatarPipelineError",
    "AvatarProviderForbiddenError",
    "assert_provider_allowed",
    "avatar_exists",
    "derive_alpha_pfp_prompt",
    "generate_alpha_avatar",
    "get_avatar_config",
    "get_avatar_meta",
    "get_avatar_path",
    "get_avatars_dir",
    "get_config_path",
    "load_config",
    "normalize_handle",
    "reset_rate_limit_state",
    "run_rate_limited_backfill",
    "sanitize_style_words",
    "save_config",
]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: The durable avatar cache and its config, next to the rest of ``~/.wolfepack``.
DEFAULT_AVATARS_DIR = pathlib.Path.home() / ".wolfepack" / "avatars"
DEFAULT_AVATAR_CONFIG_PATH = pathlib.Path.home() / ".wolfepack" / "avatar-config.json"

#: The only image provider this pipeline may ever call: Antigravity Nano Banana,
#: which costs ``$0`` of OpenRouter spend. Anything else is refused.
PROVIDER_NANO_BANANA = "antigravity_nano_banana"
ALLOWED_IMAGE_PROVIDERS = frozenset({PROVIDER_NANO_BANANA})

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
}

#: ``agy`` (Antigravity) CLI arguments for a Nano Banana image generation.
#: ``{prompt_file}`` / ``{out}`` / ``{size}`` are substituted. Overridable with
#: the ``WOLFEPACK_NANO_BANANA_ARGS`` env var (a JSON array of strings) so an
#: ``agy`` version with different flags can be supported without a code change —
#: the default never names a paid provider.
_DEFAULT_NANO_BANANA_ARGS: tuple[str, ...] = (
    "image",
    "generate",
    "--prompt-file",
    "{prompt_file}",
    "--out",
    "{out}",
    "--size",
    "{size}",
    "--provider",
    PROVIDER_NANO_BANANA,
)

#: RIFF....WEBP: enough to recognise a WebP without decoding it.
_WEBP_MAGIC = b"RIFF"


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


def reset_rate_limit_state() -> None:
    """Forget the last generation timestamp (tests, and a fresh server boot)."""
    global _LAST_GEN_TS
    with _GEN_LOCK:
        _LAST_GEN_TS = 0.0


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


def normalize_config(raw: Any) -> dict[str, Any]:
    """Coerce any stored/partial config into the canonical, validated shape.

    Unknown keys are dropped and every field is repaired rather than rejected:
    a hand-edited ``avatar-config.json`` that gained a typo still yields a
    usable config with the feature safely off.
    """
    src = raw if isinstance(raw, dict) else {}
    return {
        "alpha_auto_pfp_enabled": bool(src.get("alpha_auto_pfp_enabled", False)),
        "style_words": sanitize_style_words(src.get("style_words")),
        "max_concurrent": _clamp_concurrency(src.get("max_concurrent", DEFAULT_MAX_CONCURRENT)),
        "min_interval_sec": _clamp_interval(src.get("min_interval_sec", DEFAULT_MIN_INTERVAL_SEC)),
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
    return {**cfg, "avatars_dir": str(get_avatars_dir()), "size": AVATAR_SIZE}


# ---------------------------------------------------------------------------
# Provider guard ($0 only)
# ---------------------------------------------------------------------------


def assert_provider_allowed(provider: Any) -> str:
    """Return *provider* when it is Antigravity Nano Banana, else refuse.

    Raises :class:`AvatarProviderForbiddenError` — a ``ValueError`` — with the
    stable ``openrouter_image_gen_forbidden`` code for every other provider,
    including an empty/unknown one, so a paid image provider can never be
    reached by accident or by omission.
    """
    name = str(provider or "").strip().lower()
    if name in ALLOWED_IMAGE_PROVIDERS:
        return name
    raise AvatarProviderForbiddenError(
        "openrouter_image_gen_forbidden: only Antigravity Nano Banana "
        "($0 OpenRouter) is permitted"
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


def derive_alpha_pfp_prompt(alpha_rec: dict, style_words: list[str] = ()) -> str:
    """Derive a deterministic 512x512 portrait prompt from one Alpha record.

    Reads the Alpha's own persona — ``name``/``handle``, ``traits`` (or
    ``personality``), ``pronouns`` (or ``gender``) and ``pack_affinity``/``role``
    — and appends up to three sanitized aesthetic ``style_words``. The trailing
    clause fixes the composition (square, centered, no text or watermark) so
    every Alpha's portrait stays usable behind a circular avatar crop.

    Deterministic: the same record and style words always produce the same
    string, which is what makes the stored ``.meta.json`` prompt a faithful
    record of what was rendered.
    """
    rec = alpha_rec if isinstance(alpha_rec, dict) else {}
    handle = str(rec.get("handle") or "").strip().lower()
    name = str(rec.get("name") or "").strip() or (handle.capitalize() if handle else "Alpha")
    traits = _list_text(rec, _TRAIT_FIELDS)
    pronouns = _first_text(rec, _PRONOUN_FIELDS)
    pack = _first_text(rec, _PACK_FIELDS)
    role = _first_text(rec, _ROLE_FIELDS, default="alpha")
    styles = sanitize_style_words(style_words)

    subject = f"Square {AVATAR_SIZE}x{AVATAR_SIZE} profile portrait of {name}"
    if handle:
        subject += f" (@{handle})"
    parts = [subject + f", an {role} of the {pack} pack." if pack else subject + f", an {role}."]
    if traits:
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
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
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
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                return _commit("imagemagick")

        return {
            "ok": False,
            "code": "webp_encoder_unavailable",
            "error": "no WebP encoder available (install Pillow, cwebp or ImageMagick)",
        }
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def default_generator(prompt: str, out_path: pathlib.Path, size: int = AVATAR_SIZE) -> dict[str, Any]:
    """Render *prompt* to a ``size``x``size`` WebP at *out_path* with Nano Banana.

    The default ``generator_fn``. Shells out to the Antigravity ``agy`` CLI —
    never to OpenRouter or any paid image provider, and there is no fallback
    path that could do so. When ``agy`` is unavailable the failure is
    structured (``{"ok": False, "code": "nano_banana_unavailable"}``) so the
    route can answer with a clear message instead of a traceback.
    """
    agy_bin = _find_agy_bin()
    if not agy_bin:
        return {
            "ok": False,
            "code": "nano_banana_unavailable",
            "error": "Antigravity `agy` CLI not found; Nano Banana image generation is unavailable",
            "provider": PROVIDER_NANO_BANANA,
        }
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = pathlib.Path(tempfile.mkdtemp(prefix="nano-banana-"))
    raw_path = work_dir / "raw.png"
    prompt_file = work_dir / "prompt.txt"
    try:
        prompt_file.write_text(str(prompt), encoding="utf-8", newline="\n")
        args = [
            part.replace("{prompt_file}", str(prompt_file))
                .replace("{out}", str(raw_path))
                .replace("{size}", f"{size}x{size}")
            for part in _nano_banana_args()
        ]
        try:
            proc = subprocess.run(
                [agy_bin, *args], capture_output=True, timeout=300, check=False,
                cwd=str(work_dir),
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "code": "generation_timeout",
                    "error": "Nano Banana generation timed out", "provider": PROVIDER_NANO_BANANA}
        except OSError as exc:
            return {"ok": False, "code": "nano_banana_unavailable",
                    "error": f"could not run `agy`: {exc}", "provider": PROVIDER_NANO_BANANA}
        if proc.returncode != 0 or not raw_path.is_file():
            detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
            return {
                "ok": False,
                "code": "generation_failed",
                "error": f"`agy` exited {proc.returncode}: {detail[:500] or 'no output'}",
                "provider": PROVIDER_NANO_BANANA,
            }
        encoded = _encode_webp(raw_path, out_path, size)
        if not encoded.get("ok"):
            return {**encoded, "provider": PROVIDER_NANO_BANANA}
        return {"ok": True, "provider": PROVIDER_NANO_BANANA, "encoder": encoded.get("encoder")}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


def _respect_min_interval(min_interval_sec: float) -> None:
    """Sleep until ``min_interval_sec`` has passed since the last generation.

    Called while holding ``_GEN_LOCK``, so two concurrent callers space out
    instead of racing. ``time.sleep`` is used directly (tests patch it).
    """
    global _LAST_GEN_TS
    if min_interval_sec > 0 and _LAST_GEN_TS > 0:
        remaining = float(min_interval_sec) - (time.monotonic() - _LAST_GEN_TS)
        if remaining > 0:
            time.sleep(remaining)
    _LAST_GEN_TS = time.monotonic()


def generate_alpha_avatar(
    alpha_rec: dict,
    *,
    force: bool = False,
    generator_fn: Callable[..., dict] | None = None,
    style_words: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Generate (or serve from cache) one Alpha's 512x512 WebP avatar.

    * A cached ``.webp`` is returned as-is unless ``force=True`` — a regenerate
      is the only thing that re-renders.
    * The opt-in toggle is enforced whenever ``force`` is false: with
      ``alpha_auto_pfp_enabled`` off, an un-forced call refuses with
      ``auto_pfp_disabled``. ``force=True`` (a Human pressing regenerate, or an
      Alpha regenerating its own portrait) is the explicit single-Alpha bypass.
    * ``style_words`` overrides the configured words for this one render.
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
    prompt = derive_alpha_pfp_prompt(alpha_rec or {}, styles)
    generate = generator_fn or default_generator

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
# Gentle rate-limited backfill
# ---------------------------------------------------------------------------


def run_rate_limited_backfill(
    alphas: Sequence[dict],
    *,
    max_batch: int = 2,
    force: bool = False,
    generator_fn: Callable[..., dict] | None = None,
) -> dict[str, Any]:
    """Render at most ``1..2`` missing Alpha avatars in one gentle sweep.

    Enforces ``alpha_auto_pfp_enabled`` (the backfill never runs unasked), skips
    every Alpha that already has a cached ``.webp`` unless ``force=True``, and
    stops after ``max_batch`` renders — clamped into ``1..2`` and further capped
    by the configured ``max_concurrent``. Renders happen one at a time, spaced
    by ``min_interval_sec``, so a sweep is a trickle rather than a burst.

    Returns ``{"ok", enabled, generated[], skipped[], errors[], batch, remaining}``
    with ``ok=False`` + ``code="auto_pfp_disabled"`` when the toggle is off.
    """
    config = load_config()
    if not config["alpha_auto_pfp_enabled"]:
        return {
            "ok": False,
            "enabled": False,
            "code": "auto_pfp_disabled",
            "error": "Alpha auto-PFP generation is disabled",
            "generated": [],
            "skipped": [],
            "errors": [],
            "batch": 0,
            "remaining": 0,
        }

    try:
        requested = int(max_batch)
    except (TypeError, ValueError):
        requested = DEFAULT_MAX_CONCURRENT
    batch = max(1, min(MAX_CONCURRENT_LIMIT, requested, int(config["max_concurrent"])))

    records = [rec for rec in (alphas or []) if isinstance(rec, dict)]
    generated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    remaining = 0

    for rec in records:
        try:
            handle = normalize_handle(rec.get("handle"))
        except AvatarPipelineError as exc:
            errors.append({"handle": str(rec.get("handle") or ""), "code": "invalid_handle",
                           "error": str(exc)})
            continue
        if not force and avatar_exists(handle):
            skipped.append({"handle": handle, "reason": "cached"})
            continue
        if len(generated) >= batch:
            remaining += 1
            continue
        # force=True here: the toggle was already checked above, and the
        # per-Alpha cache decision (skip vs render) is this loop's job.
        outcome = generate_alpha_avatar(rec, force=True, generator_fn=generator_fn)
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
        "enabled": True,
        "generated": generated,
        "skipped": skipped,
        "errors": errors,
        "batch": batch,
        "remaining": remaining,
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
