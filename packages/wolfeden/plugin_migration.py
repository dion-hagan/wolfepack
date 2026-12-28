#!/usr/bin/env python3
"""Isolated worktree Migration Pup runner + content-addressed L4 overlay cache
(wp-3qi.7, wolfeden-plugin-system-spec §8 & §10).

Spec §8's Condition Classification Matrix sends an ``AUTO_MIGRATABLE`` condition
in ``pup_worktree_tier3`` mode to a **Migration Pup**: a short-lived agent that
patches the plugin's Zone B L4 overlay inside an isolated ``targetRef`` git
worktree, using ``source-index`` + ``core-symbol-moves.json`` + the patch's own
``intent`` plus hermetic tests, and then hands the diff to a Human for Tier-3
approval.

Hard rules this module enforces (never optional):

* **Zone B only.** Staging reads exclusively ``<home>/plugins/<id>/``. Zone C
  (``<home>/local/**``) and Zone D (``<home>/vault/**``, plugin RPC pipes) are
  never mounted, copied or read. :func:`zone_fence.pup_zone_denial` is used as a
  two-sided assertion (Zone B reachable by a Pup role, Zone C/D HARD DENY), and
  the staged tree is re-audited with ``plugin_export``'s 3-gate scrubber — a
  Gate 3 zone-boundary hit refuses the migration outright.
* **No live write without Tier-3 approval.** :meth:`MigrationPupRunner.run_migration`
  produces a patch, a verification result and a ``migration-gate.v1`` Action
  Card and always returns ``applied=False``. Only
  :meth:`MigrationPupRunner.apply_approved_patch` touches Zone B, and only with
  an explicit approval record bound to the exact ``patchSha256``.
* **Mocked host requirements.** The staged manifest's ``hostRequirements`` is
  replaced with a synthetic mock, so a migration never needs the real hardware
  (a Hue bridge, ``hue-cli``, ...) present and never probes a binary.
* **Determinism.** Briefs sort every mapping, carry no wall-clock timestamp
  unless a ``clock`` is injected, and are content-hashed, so identical inputs
  always yield an identical ``patchSha256``.

Python stdlib only. Git, the Pup itself, the verification run and the
source-index extractor are injectable hooks, so the whole module is testable
hermetically without a real repository, agent or hardware. ``server.py`` and
``index.html`` are never touched (Monolith Freeze).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import plugin_contracts as pc  # noqa: E402
import zone_fence  # noqa: E402

#: Repo root (``<repo>/packages/wolfeden`` -> ``<repo>``).
REPO_ROOT = _HERE.parent.parent
SOURCE_INDEX_SCRIPT = REPO_ROOT / "scripts" / "source-index.py"

# --------------------------------------------------------------------------
# Schemas & spec §8 constants
# --------------------------------------------------------------------------
MIGRATION_BRIEF_SCHEMA = "migration-pup-brief.v1"
MIGRATION_RESULT_SCHEMA = "migration-pup-result.v1"
MIGRATION_GATE_SCHEMA = "migration-gate.v1"
OVERLAY_CACHE_SCHEMA = "overlay-cache.v1"

#: Spec §8 classification matrix rows handled by this module.
CLASS_AUTO_MIGRATABLE = "AUTO_MIGRATABLE"
MODE_PUP_WORKTREE_TIER3 = "pup_worktree_tier3"

STATUS_MIGRATED = "MIGRATED"
STATUS_FAILED = "FAILED"

#: Tier-3 is the Human approval tier for every Zone B write (spec §8).
TIER3 = 3

DEFAULT_OVERLAY_TTL_RELEASES = pc.DEFAULT_L4_MAX_TTL_RELEASES  # 3
DEFAULT_GIT_TIMEOUT_S = 30.0
DEFAULT_STAGE_MAX_FILES = 512
DEFAULT_STAGE_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_VERIFICATION_TIMEOUT_MS = 60_000

# --------------------------------------------------------------------------
# Key / path safety
# --------------------------------------------------------------------------
_KEY_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PERCENT_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_SOURCE_INDEX_MOD: Any = None
_SOURCE_INDEX_LOCK = threading.Lock()


class MigrationPupError(ValueError):
    """A migration could not be prepared, verified or approved."""


class OverlayCacheError(ValueError):
    """An overlay-cache key, payload or entry is unsafe or corrupt."""


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json_bytes(value: Any) -> bytes:
    """Deterministic JSON encoding: sorted keys, compact separators, UTF-8."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _safe_component(value: Any, *, what: str) -> str:
    """Validate ONE overlay-cache key component (strict, fail closed).

    Rejects empty values, control characters, ``..``, any path separator
    (``/`` or ``\\``), percent-encoding (which could re-introduce them),
    leading/trailing dots and anything outside ``[A-Za-z0-9._+-]``.
    """
    text = str(value if value is not None else "").strip()
    if not text:
        raise OverlayCacheError(f"{what} must be a non-empty string")
    if _CONTROL_RE.search(text):
        raise OverlayCacheError(f"{what} {text!r} contains control characters")
    if ".." in text:
        raise OverlayCacheError(f"{what} {text!r} contains a '..' traversal sequence")
    if "/" in text or "\\" in text:
        raise OverlayCacheError(f"{what} {text!r} contains a path separator")
    if _PERCENT_RE.search(text):
        raise OverlayCacheError(f"{what} {text!r} contains percent-encoding")
    if text.startswith(".") or text.endswith("."):
        raise OverlayCacheError(f"{what} {text!r} must not start or end with '.'")
    if not _KEY_COMPONENT_RE.match(text):
        raise OverlayCacheError(
            f"{what} {text!r} is not safe (allowed: [A-Za-z0-9._+-], max 64 chars)"
        )
    return text


def ref_to_component(ref: Any) -> str:
    """Normalize a git ref / branch / sha into ONE safe overlay-cache component.

    ``origin/main`` -> ``origin-main``. Separators become ``-``, any other
    unsafe character becomes ``-``, runs of dots collapse, and an over-long
    value is truncated with a content hash suffix so two long refs can never
    collide on their prefix.
    """
    text = str(ref if ref is not None else "").strip()
    if not text:
        raise OverlayCacheError("ref must be a non-empty string")
    if _CONTROL_RE.search(text):
        raise OverlayCacheError(f"ref {text!r} contains control characters")
    normalized = text.replace("/", "-").replace("\\", "-")
    normalized = re.sub(r"[^A-Za-z0-9._+-]", "-", normalized)
    normalized = re.sub(r"\.{2,}", ".", normalized).strip("-.")
    if not normalized:
        raise OverlayCacheError(f"ref {ref!r} has no safe characters")
    if len(normalized) > 64:
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
        normalized = f"{normalized[:48]}-{digest}"
    return normalized


def _is_safe_rel_path(rel: Any) -> bool:
    """True when *rel* is a plugin-relative path that cannot escape Zone B."""
    text = str(rel if rel is not None else "")
    if not text or _CONTROL_RE.search(text):
        return False
    if text.startswith("/") or _WIN_DRIVE_RE.match(text) or text.startswith("\\\\"):
        return False
    if "\\" in text:
        return False
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return True


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    """Write *data* to *path* atomically (tmp file + ``os.replace``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        tmp.write_bytes(data)
        os.replace(str(tmp), str(path))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _atomic_write_json(path: pathlib.Path, payload: Any) -> None:
    _atomic_write_bytes(path, _canonical_json_bytes(payload))


def _default_local_dir(local_dir: Any = None) -> pathlib.Path:
    """Resolve the Zone C local dir exactly like ``update_tx`` does."""
    if local_dir is not None:
        return pathlib.Path(str(local_dir))
    try:
        import update_tx  # noqa: PLC0415 — lazy: keeps this module's import graph light

        return update_tx.resolve_local_dir(None)
    except Exception:  # noqa: BLE001 — fall back to the documented default
        env = os.environ.get("WOLFEPACK_LOCAL_DIR")
        if env and env.strip():
            return pathlib.Path(env.strip())
        return pathlib.Path.home() / ".wolfepack" / "local"


def _load_source_index_module() -> Any:
    """Import ``scripts/source-index.py`` (a dash-named script) once, best effort."""
    global _SOURCE_INDEX_MOD
    if _SOURCE_INDEX_MOD is not None:
        return _SOURCE_INDEX_MOD
    with _SOURCE_INDEX_LOCK:
        if _SOURCE_INDEX_MOD is not None:
            return _SOURCE_INDEX_MOD
        if not SOURCE_INDEX_SCRIPT.is_file():
            return None
        try:
            spec = importlib.util.spec_from_file_location(
                "wp_source_index_for_migration", str(SOURCE_INDEX_SCRIPT)
            )
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
            _SOURCE_INDEX_MOD = mod
        except Exception:  # noqa: BLE001 — indexing is an aid, never a hard dependency
            return None
    return _SOURCE_INDEX_MOD


def _default_source_index(path: Any) -> str:
    """Structural index for *path*, or ``""`` when indexing is unavailable."""
    file_path = pathlib.Path(str(path))
    if not file_path.is_file():
        return ""
    mod = _load_source_index_module()
    if mod is None:
        return ""
    try:
        return str(mod.extract_index(file_path))
    except Exception:  # noqa: BLE001 — never fail a migration over an index hint
        return ""


def _default_git_runner(
    args: list[str], *, cwd: str | None = None, timeout_s: float = DEFAULT_GIT_TIMEOUT_S
) -> tuple[int, str, str]:
    """Run ``git <args>`` and return ``(returncode, stdout, stderr)``."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except FileNotFoundError:
        return (127, "", "git executable not found")
    except subprocess.TimeoutExpired:
        return (124, "", f"git timed out after {timeout_s}s")
    except OSError as exc:
        return (126, "", str(exc))
    return (int(proc.returncode), proc.stdout or "", proc.stderr or "")


# --------------------------------------------------------------------------
# Content-addressed L4 overlay cache
# --------------------------------------------------------------------------
class OverlayCache:
    """Content-addressed L4 overlay cache under ``<local_dir>/overlay-cache``.

    Layout::

        <local_dir>/overlay-cache/<core>-<tgt>-<patch>/
            entry.json          # key, blobSha256, addedRelease, ttlReleases, meta
            blobs/<sha256>.json # the immutable, content-addressed payload

    The directory name is the spec's ``<core>-<tgt>-<patch>`` key; the blob is
    addressed by the SHA-256 of its canonical JSON, so re-putting identical
    content is a no-op and a tampered blob is detected on read.

    Entries live at most :data:`DEFAULT_OVERLAY_TTL_RELEASES` (3) releases:
    :meth:`prune` drops every entry whose ``addedRelease`` is that far behind
    the current release, plus any unreadable/corrupt entry.
    """

    SCHEMA = OVERLAY_CACHE_SCHEMA
    ENTRY_NAME = "entry.json"
    BLOB_DIR = "blobs"

    def __init__(
        self,
        local_dir: Any = None,
        *,
        ttl_releases: int = DEFAULT_OVERLAY_TTL_RELEASES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        ttl = int(ttl_releases)
        if ttl < 1:
            raise OverlayCacheError(f"ttl_releases must be >= 1 (got {ttl_releases!r})")
        self._local_dir = _default_local_dir(local_dir)
        self._ttl = ttl
        self._clock = clock if clock is not None else time.time
        self._lock = threading.RLock()

    # -- paths -------------------------------------------------------------
    @property
    def local_dir(self) -> pathlib.Path:
        return self._local_dir

    @property
    def root(self) -> pathlib.Path:
        return self._local_dir / "overlay-cache"

    @property
    def ttl_releases(self) -> int:
        return self._ttl

    @staticmethod
    def build_key(core: Any, target: Any, patch: Any) -> str:
        """Build + validate the ``<core>-<tgt>-<patch>`` cache key.

        Each component is validated on its own (``_safe_component``). The
        joined key must ALSO be one safe component (<=64 chars), and a long
        core sha + long ref + long patch id is realistic, so an over-long
        join is compressed deterministically: the longest component is
        truncated and re-suffixed with a 12-hex content digest. Same inputs
        always produce the same key; two different inputs cannot collide on
        the surviving prefix.
        """
        core_c = _safe_component(core, what="core")
        tgt_c = _safe_component(target, what="target")
        patch_c = _safe_component(patch, what="patch")
        parts = [core_c, tgt_c, patch_c]
        limit = 64  # _KEY_COMPONENT_RE: 1 leading char + up to 63 more
        while sum(len(part) for part in parts) + len(parts) - 1 > limit:
            idx = max(range(len(parts)), key=lambda i: (len(parts[i]), -i))
            longest = parts[idx]
            others = sum(len(part) for j, part in enumerate(parts) if j != idx)
            others += len(parts) - 1  # separators
            keep = limit - others - 1 - 12  # "-" + 12-char digest
            if keep < 1:
                raise OverlayCacheError(
                    "overlay key components are too long to combine into one safe key"
                )
            digest = hashlib.sha256(longest.encode("utf-8")).hexdigest()[:12]
            parts[idx] = f"{longest[:keep]}-{digest}"
        return "-".join(parts)

    def entry_dir(self, key: Any) -> pathlib.Path:
        """Validate a full key (single safe component) and return its directory."""
        text = str(key if key is not None else "").strip()
        _safe_component(text, what="overlay key")
        return self.root / text

    def blob_path(self, key: Any, blob_sha: Any) -> pathlib.Path:
        sha = _safe_component(blob_sha, what="blobSha256")
        if not _SHA256_RE.match(sha):
            raise OverlayCacheError(f"blobSha256 {blob_sha!r} is not 64 hex chars")
        return self.entry_dir(key) / self.BLOB_DIR / f"{sha}.json"

    # -- write -------------------------------------------------------------
    def put(
        self,
        *,
        core: Any,
        target: Any,
        patch: Any,
        payload: Any,
        release: int = 0,
        meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store *payload* content-addressed under the validated key."""
        key = self.build_key(core, target, patch)
        rel = int(release)
        if rel < 0:
            raise OverlayCacheError(f"release must be >= 0 (got {release!r})")
        data = _canonical_json_bytes(payload)
        blob_sha = hashlib.sha256(data).hexdigest()
        with self._lock:
            entry_dir = self.entry_dir(key)
            blob = entry_dir / self.BLOB_DIR / f"{blob_sha}.json"
            if not blob.is_file():
                _atomic_write_bytes(blob, data)
            entry = {
                "schema": self.SCHEMA,
                "key": key,
                "blobSha256": blob_sha,
                "sizeBytes": len(data),
                "addedRelease": rel,
                "ttlReleases": self._ttl,
                "createdAtEpoch": float(self._clock()),
                "meta": dict(meta) if meta else {},
            }
            _atomic_write_json(entry_dir / self.ENTRY_NAME, entry)
            return dict(entry)

    # -- read --------------------------------------------------------------
    def _read_entry(self, key: Any) -> dict[str, Any] | None:
        entry_path = self.entry_dir(key) / self.ENTRY_NAME
        try:
            raw = entry_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise OverlayCacheError(f"cannot read overlay entry {key!r}: {exc}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise OverlayCacheError(f"overlay entry {key!r} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise OverlayCacheError(f"overlay entry {key!r} is not a JSON object")
        return data

    def get(self, key: Any) -> dict[str, Any] | None:
        """Return ``{"key", "entry", "payload"}``, or ``None`` when absent.

        Raises :class:`OverlayCacheError` when the entry exists but its blob is
        missing or its digest no longer matches (fail closed, never serve a
        tampered overlay).
        """
        text = str(key if key is not None else "").strip()
        entry = self._read_entry(text)
        if entry is None:
            return None
        blob_sha = str(entry.get("blobSha256") or "")
        if not _SHA256_RE.match(blob_sha):
            raise OverlayCacheError(f"overlay entry {text!r} has an invalid blobSha256")
        blob = self.entry_dir(text) / self.BLOB_DIR / f"{blob_sha}.json"
        try:
            data = blob.read_bytes()
        except FileNotFoundError as exc:
            raise OverlayCacheError(
                f"overlay entry {text!r} is missing its blob {blob_sha[:12]}..."
            ) from exc
        actual = hashlib.sha256(data).hexdigest()
        if actual != blob_sha:
            raise OverlayCacheError(
                f"overlay entry {text!r} blob digest mismatch "
                f"(expected {blob_sha[:12]}..., found {actual[:12]}...)"
            )
        try:
            payload = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise OverlayCacheError(f"overlay entry {text!r} payload is not valid JSON") from exc
        return {"key": text, "entry": entry, "payload": payload}

    def has(self, key: Any) -> bool:
        text = str(key if key is not None else "").strip()
        return (self.entry_dir(text) / self.ENTRY_NAME).is_file()

    def list_keys(self) -> list[str]:
        """Sorted cache keys currently on disk (``[]`` when the root is absent)."""
        root = self.root
        if not root.is_dir():
            return []
        keys: list[str] = []
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            if child.is_dir() and (child / self.ENTRY_NAME).is_file():
                keys.append(child.name)
        return keys

    # -- TTL pruning -------------------------------------------------------
    def prune(self, *, current_release: int) -> dict[str, Any]:
        """Drop entries at least :attr:`ttl_releases` releases old (default 3).

        An entry added at release ``R`` is evicted once ``current_release - R
        >= ttl``. Unreadable or corrupt entries are always removed so the cache
        can never serve junk. Returns the structured eviction report.
        """
        cur = int(current_release)
        root = self.root
        removed: list[str] = []
        corrupt: list[str] = []
        retained: list[str] = []
        if not root.is_dir():
            return {"pruned": removed, "corrupt": corrupt, "retained": retained, "ttlReleases": self._ttl}
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            if not child.is_dir():
                continue
            key = child.name
            try:
                _safe_component(key, what="overlay key")
                entry = self._read_entry(key)
            except OverlayCacheError:
                entry = None
            if entry is None:
                self._remove_dir(child)
                corrupt.append(key)
                continue
            try:
                added = int(entry.get("addedRelease") or 0)
            except (TypeError, ValueError):
                added = 0
            if cur - added >= self._ttl:
                self._remove_dir(child)
                removed.append(key)
            else:
                retained.append(key)
        return {
            "pruned": removed,
            "corrupt": corrupt,
            "retained": retained,
            "ttlReleases": self._ttl,
            "currentRelease": cur,
        }

    @staticmethod
    def _remove_dir(path: pathlib.Path) -> None:
        try:
            shutil.rmtree(path, ignore_errors=False)
        except OSError:
            shutil.rmtree(path, ignore_errors=True)

    def stats(self) -> dict[str, Any]:
        keys = self.list_keys()
        return {
            "root": str(self.root),
            "entries": len(keys),
            "keys": keys,
            "ttlReleases": self._ttl,
        }

    def __repr__(self) -> str:  # pragma: no cover - diagnostic
        return f"OverlayCache(root={str(self.root)!r}, ttl={self._ttl})"


# --------------------------------------------------------------------------
# Migration context
# --------------------------------------------------------------------------
@dataclass
class MigrationContext:
    """Everything a Migration Pup needs for ONE ``AUTO_MIGRATABLE`` condition."""

    tx_id: str
    plugin_id: str
    condition_id: str
    condition: dict[str, Any] = field(default_factory=dict)
    patch: dict[str, Any] = field(default_factory=dict)
    target_ref: str = ""
    target_version: str = ""
    target_core_sha: str = ""
    prev_core_sha: str = ""
    release: int = 0

    def __post_init__(self) -> None:
        self.tx_id = str(self.tx_id or "").strip()
        self.plugin_id = str(self.plugin_id or "").strip()
        self.condition_id = str(self.condition_id or "").strip()
        self.target_ref = str(self.target_ref or "").strip()
        if not self.tx_id:
            raise MigrationPupError("MigrationContext requires a non-empty tx_id")
        if not pc.is_valid_plugin_id(self.plugin_id):
            raise MigrationPupError(f"{self.plugin_id!r} is not a valid plugin id")
        if not self.condition_id:
            raise MigrationPupError("MigrationContext requires a non-empty condition_id")
        if not self.target_ref:
            raise MigrationPupError("MigrationContext requires a non-empty target_ref")
        if not isinstance(self.condition, dict):
            raise MigrationPupError("condition must be a dict")
        if not isinstance(self.patch, dict):
            raise MigrationPupError("patch must be a dict")


# --------------------------------------------------------------------------
# Deterministic default Migration Pup
# --------------------------------------------------------------------------
def _default_pup_reanchor(brief: Mapping[str, Any]) -> dict[str, Any]:
    """Default Migration Pup: re-anchor the L4 patch at the resolved core symbol.

    Deterministic and stdlib-only — it rewrites the plugin's Zone B
    ``plugin.json`` so ``contributes.l4Patches[]`` points at the anchor that
    ``core-symbol-moves.json`` resolved to, carries the freshly hashed
    ``expectedAnchorSha256`` from the target core, and records the previous
    anchor under ``migratedFrom`` for the Tier-3 reviewer. Real deployments swap
    this hook for an agent Pup; the contract (brief in, ``files`` out) is the
    same.
    """
    patch = dict(brief.get("l4Patch") or {})
    zone_b = brief.get("zoneB") if isinstance(brief.get("zoneB"), Mapping) else {}
    manifest = dict(zone_b.get("manifest") or {})
    anchor = brief.get("anchor") if isinstance(brief.get("anchor"), Mapping) else {}
    resolved = anchor.get("resolved") if isinstance(anchor.get("resolved"), Mapping) else {}

    new_file = str(resolved.get("file") or patch.get("targetFile") or "").strip()
    new_symbol = str(resolved.get("symbol") or patch.get("anchorSymbol") or "").strip()
    if not new_file or not new_symbol:
        return {"ok": False, "files": {}, "notes": ["no resolved anchor to re-anchor onto"]}

    anchor_sha = str(anchor.get("sha256") or brief.get("anchorSha256") or "").strip()
    if anchor_sha and not _SHA256_RE.match(anchor_sha):
        return {"ok": False, "files": {}, "notes": [f"anchorSha256 {anchor_sha!r} is not 64 hex chars"]}

    migrated = dict(patch)
    migrated["targetFile"] = new_file
    migrated["anchorSymbol"] = new_symbol
    if anchor_sha:
        migrated["expectedAnchorSha256"] = anchor_sha
    migrated["migratedFrom"] = {
        "targetFile": patch.get("targetFile"),
        "anchorSymbol": patch.get("anchorSymbol"),
        "expectedAnchorSha256": patch.get("expectedAnchorSha256"),
    }
    migrated["migratedBy"] = "migration-pup"

    if not manifest:
        return {"ok": False, "files": {}, "notes": ["staged Zone B manifest is empty"]}

    contributes = dict(manifest.get("contributes") or {})
    patches = [dict(p) for p in (contributes.get("l4Patches") or []) if isinstance(p, dict)]
    patch_id = str(patch.get("id") or patch.get("name") or "")
    replaced = False
    for idx, entry in enumerate(patches):
        if patch_id and str(entry.get("id") or entry.get("name") or "") == patch_id:
            patches[idx] = migrated
            replaced = True
            break
    if not replaced:
        patches.append(migrated)
    contributes["l4Patches"] = patches
    manifest["contributes"] = contributes

    text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    return {
        "ok": True,
        "files": {"plugin.json": text},
        "notes": [f"re-anchored {new_file}#{new_symbol}"],
    }


# --------------------------------------------------------------------------
# Migration Pup runner
# --------------------------------------------------------------------------
GitRunner = Callable[..., tuple[int, str, str]]
PupRunner = Callable[[Mapping[str, Any]], Mapping[str, Any]]
TestRunner = Callable[[Mapping[str, Any]], Mapping[str, Any]]
SourceIndexRunner = Callable[[Any], str]

#: Synthetic ``hostRequirements`` injected into the staged manifest so a
#: migration never needs (or probes for) real hardware. Spec §5: missing
#: hardware degrades to ``standby_degraded``, it never blocks an update.
MOCK_HOST_REQUIREMENTS: dict[str, Any] = {
    "mocked": True,
    "os": ["windows", "darwin", "linux"],
    "binaries": [],
    "hardwareProbes": [],
    "offlinePolicy": "standby_degraded",
}


class MigrationPupRunner:
    """Prepares an isolated ``targetRef`` worktree and runs one Migration Pup.

    Lifecycle of :meth:`run_migration` (spec §8, ``pup_worktree_tier3``):

    1. validate the gate condition is ``AUTO_MIGRATABLE`` / ``pup_worktree_tier3``;
    2. ``git worktree add --detach <isolated dir> <targetRef>``;
    3. stage **Zone B only** into ``<worktree>/plugins/<id>/`` — Zone C/D are
       never read, the staged tree is re-audited by ``plugin_export``'s 3 gates,
       and ``hostRequirements`` is replaced with a mock;
    4. build the deterministic brief (source-index + symbol moves + intent +
       contract diff + resolved anchor digest);
    5. run the Pup hook, then the verification hook;
    6. cache the successful patch in the :class:`OverlayCache` and emit a
       Tier-3 ``migration-gate.v1`` Action Card.

    The result ALWAYS carries ``applied=False``: nothing is written next to the
    live plugin until a Human Tier-3 approval bound to ``patchSha256`` arrives.
    """

    def __init__(
        self,
        *,
        repo_root: Any = None,
        plugins_dir: Any = None,
        local_dir: Any = None,
        worktree_root: Any = None,
        git_runner: GitRunner | None = None,
        pup_runner: PupRunner | None = None,
        test_runner: TestRunner | None = None,
        source_index_runner: SourceIndexRunner | None = None,
        overlay_cache: OverlayCache | None = None,
        core_contracts: Mapping[str, Any] | None = None,
        symbol_moves: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
        cleanup_worktrees: bool = True,
    ) -> None:
        self._repo_root = pathlib.Path(str(repo_root)) if repo_root is not None else REPO_ROOT
        self._env = dict(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
        self._local_dir = _default_local_dir(local_dir)
        self._plugins_root = (
            pathlib.Path(str(plugins_dir))
            if plugins_dir is not None
            else zone_fence.zone_b_root(self._env)
        )
        self._worktree_root = (
            pathlib.Path(str(worktree_root))
            if worktree_root is not None
            else self._local_dir / "migration-worktrees"
        )
        self._git_runner = git_runner if git_runner is not None else _default_git_runner
        self._pup_runner = pup_runner if pup_runner is not None else _default_pup_reanchor
        self._test_runner = test_runner if test_runner is not None else self._verify_patch
        self._source_index_runner = (
            source_index_runner if source_index_runner is not None else _default_source_index
        )
        self._overlay_cache = (
            overlay_cache
            if overlay_cache is not None
            else OverlayCache(self._local_dir, clock=clock)
        )
        self._core_contracts = (
            dict(core_contracts) if core_contracts is not None else pc.load_core_contracts()
        )
        self._symbol_moves = (
            dict(symbol_moves) if symbol_moves is not None else pc.load_symbol_moves()
        )
        self._clock = clock
        self._cleanup_worktrees = bool(cleanup_worktrees)
        self._lock = threading.RLock()

    # -- accessors ---------------------------------------------------------
    @property
    def plugins_root(self) -> pathlib.Path:
        return self._plugins_root

    @property
    def worktree_root(self) -> pathlib.Path:
        return self._worktree_root

    @property
    def overlay_cache(self) -> OverlayCache:
        return self._overlay_cache

    # -- context -----------------------------------------------------------
    @staticmethod
    def context_from_condition(
        *,
        tx_id: str,
        condition: Mapping[str, Any],
        patch: Mapping[str, Any],
        target_ref: str,
        target_version: str = "",
        target_core_sha: str = "",
        prev_core_sha: str = "",
        release: int = 0,
    ) -> MigrationContext:
        """Build a :class:`MigrationContext` from an ``update-gate.v1`` condition."""
        if not isinstance(condition, Mapping):
            raise MigrationPupError("condition must be a mapping")
        plugin_id = str(condition.get("pluginId") or "").strip()
        return MigrationContext(
            tx_id=tx_id,
            plugin_id=plugin_id,
            condition_id=str(condition.get("id") or "").strip(),
            condition=dict(condition),
            patch=dict(patch),
            target_ref=target_ref,
            target_version=target_version,
            target_core_sha=target_core_sha,
            prev_core_sha=prev_core_sha,
            release=int(release),
        )

    def _validate_context(self, ctx: MigrationContext) -> None:
        cond = ctx.condition or {}
        vclass = str(cond.get("class") or "")
        mode = str(cond.get("mode") or "")
        if vclass != CLASS_AUTO_MIGRATABLE:
            raise MigrationPupError(
                f"condition {ctx.condition_id!r} is class {vclass!r}; "
                f"only {CLASS_AUTO_MIGRATABLE} conditions migrate here"
            )
        if mode != MODE_PUP_WORKTREE_TIER3:
            raise MigrationPupError(
                f"condition {ctx.condition_id!r} is mode {mode!r}; "
                f"only {MODE_PUP_WORKTREE_TIER3!r} runs a Migration Pup"
            )
        if cond.get("canAgentResolve") is not True:
            raise MigrationPupError(
                f"condition {ctx.condition_id!r} is not agent-resolvable"
            )
        for req in ("targetFile", "anchorSymbol", "expectedAnchorSha256"):
            if not str(ctx.patch.get(req) or "").strip():
                raise MigrationPupError(f"l4Patch is missing required field {req!r}")

    # -- step 2: isolated worktree ----------------------------------------
    def prepare_worktree(self, ctx: MigrationContext) -> pathlib.Path:
        """Create the isolated ``targetRef`` worktree and return its path."""
        slug = _safe_component(
            f"{ctx.tx_id}-{ctx.condition_id}-{ctx.patch.get('id') or ctx.patch.get('name') or 'overlay'}",
            what="worktree slug",
        )
        dest = self._worktree_root / slug
        if dest.exists():
            raise MigrationPupError(f"worktree path already exists: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        code, _out, err = self._git_runner(
            ["worktree", "add", "--detach", str(dest), ctx.target_ref],
            cwd=str(self._repo_root),
        )
        if code != 0:
            raise MigrationPupError(
                f"git worktree add failed for {ctx.target_ref!r} (exit {code}): {err.strip()[:300]}"
            )
        if not dest.is_dir():
            raise MigrationPupError(f"git worktree add reported success but {dest} is missing")
        return dest

    def remove_worktree(self, path: Any) -> bool:
        """Drop an isolated worktree; never raises (cleanup is best effort)."""
        target = pathlib.Path(str(path))
        if not target.exists():
            return False
        code, _out, _err = self._git_runner(
            ["worktree", "remove", "--force", str(target)], cwd=str(self._repo_root)
        )
        if code == 0 and not target.exists():
            return True
        try:
            shutil.rmtree(target, ignore_errors=True)
        except OSError:
            return target.exists()
        return not target.exists()

    # -- step 3: Zone B only staging --------------------------------------
    def _assert_zone_boundaries(self, src_root: pathlib.Path) -> None:
        """Two-sided Gate 0 assertion: Zone B reachable, Zone C/D HARD DENY."""
        env = self._env
        b_root = zone_fence.zone_b_root(env)
        try:
            resolved = src_root.resolve(strict=False)
            resolved.relative_to(b_root.resolve(strict=False))
        except (ValueError, OSError) as exc:
            raise MigrationPupError(
                f"Zone B staging source {src_root!r} resolves outside {b_root!r}"
            ) from exc

        zone_b_denial = zone_fence.pup_zone_denial(
            "read", {"file_path": str(src_root)}, caller_role="pup", env=env
        )
        if zone_b_denial is not None:
            raise MigrationPupError(
                f"Zone B staging source is fenced for a Pup role: {zone_b_denial}"
            )
        for fenced in (zone_fence.zone_c_root(env), zone_fence.zone_d_root(env)):
            denial = zone_fence.pup_zone_denial(
                "read", {"file_path": str(fenced)}, caller_role="pup", env=env
            )
            if denial is None:
                raise MigrationPupError(
                    f"Gate 0 zone fence failed closed: {fenced} was NOT denied for role 'pup'"
                )

    def _copy_zone_b(
        self, src_root: pathlib.Path, dest_root: pathlib.Path
    ) -> list[str]:
        """Copy the portable Zone B package, refusing symlinks and oversize trees."""
        copied: list[str] = []
        total = 0
        for dirpath, dirnames, filenames in os.walk(src_root, followlinks=False):
            dirnames.sort()
            for name in sorted(dirnames):
                link = pathlib.Path(dirpath, name)
                if link.is_symlink():
                    raise MigrationPupError(
                        f"Zone B symlink {link!r} refused (staging copies real files only)"
                    )
            base = pathlib.Path(dirpath)
            for name in sorted(filenames):
                src = base / name
                if src.is_symlink():
                    raise MigrationPupError(f"Zone B symlink {src!r} refused")
                rel = src.relative_to(src_root).as_posix()
                if not _is_safe_rel_path(rel):
                    raise MigrationPupError(f"unsafe Zone B relative path {rel!r}")
                size = src.stat().st_size
                if size > DEFAULT_STAGE_MAX_FILE_BYTES:
                    raise MigrationPupError(
                        f"Zone B file {rel!r} is {size} bytes "
                        f"(limit {DEFAULT_STAGE_MAX_FILE_BYTES})"
                    )
                total += 1
                if total > DEFAULT_STAGE_MAX_FILES:
                    raise MigrationPupError(
                        f"Zone B package exceeds {DEFAULT_STAGE_MAX_FILES} files"
                    )
                dest = dest_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(src), str(dest))
                copied.append(rel)
        if not copied:
            raise MigrationPupError(f"Zone B package {src_root!r} is empty")
        return copied

    def _audit_staged(self, plugin_id: str, stage_root: pathlib.Path) -> dict[str, Any]:
        """Re-audit the staged tree with ``plugin_export``'s 3-gate scrubber."""
        import plugin_export  # noqa: PLC0415 — local import keeps the graph light

        report = plugin_export.export_plugin(
            plugin_id,
            plugins_dir=stage_root,
            output_dir=None,
            dry_run=True,
            env=self._env,
        )
        if str(report.get("verdict")) != "PASS":
            gates = report.get("gates") or {}
            detail = []
            for gate_name in ("gate2_secret_blocker", "gate3_zone_audit"):
                gate = gates.get(gate_name) if isinstance(gates, dict) else None
                for violation in (gate or {}).get("violations") or []:
                    detail.append(
                        f"{gate_name}: {violation.get('file')}:{violation.get('line')} "
                        f"[{violation.get('kind')}] {str(violation.get('detail'))[:120]}"
                    )
            bundle = (report.get("bundle_integrity") or {}).get("violations") or []
            for violation in bundle:
                detail.append(f"bundle_integrity: {str(violation)[:160]}")
            raise MigrationPupError(
                f"staged Zone B failed the export gate audit "
                f"({len(detail)} violation(s)): {'; '.join(detail) or 'unknown'}"
            )
        return report

    def stage_zone_b(self, ctx: MigrationContext, worktree: Any) -> dict[str, Any]:
        """Stage **sanitized Zone B ONLY** into the isolated worktree.

        Zone C (host-local state) and Zone D (OS vault / RPC pipes) are never
        mounted or copied. The staged manifest's ``hostRequirements`` is replaced
        with :data:`MOCK_HOST_REQUIREMENTS` so the Pup runs without real
        hardware.
        """
        plugin_id = ctx.plugin_id
        src_root = self._plugins_root / plugin_id
        self._assert_zone_boundaries(src_root)
        if not src_root.is_dir():
            raise MigrationPupError(f"Zone B plugin package not found: {src_root}")

        worktree_path = pathlib.Path(str(worktree))
        stage_root = worktree_path / "plugins"
        dest_root = stage_root / plugin_id
        if dest_root.exists():
            raise MigrationPupError(f"staging target already populated: {dest_root}")
        dest_root.mkdir(parents=True, exist_ok=True)

        copied = self._copy_zone_b(src_root, dest_root)
        report = self._audit_staged(plugin_id, stage_root)

        manifest_path = dest_root / "plugin.json"
        if not manifest_path.is_file():
            raise MigrationPupError(f"staged Zone B is missing plugin.json: {dest_root}")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise MigrationPupError(f"staged plugin.json is not valid JSON: {exc}") from exc
        if not isinstance(manifest, dict):
            raise MigrationPupError("staged plugin.json is not a JSON object")

        original_host_reqs = manifest.get("hostRequirements")
        staged_manifest = dict(manifest)
        staged_manifest["hostRequirements"] = json.loads(json.dumps(MOCK_HOST_REQUIREMENTS))
        manifest_path.write_text(
            json.dumps(staged_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        return {
            "pluginId": plugin_id,
            "sourceDir": str(src_root),
            "stagedDir": str(dest_root),
            "files": copied,
            "manifest": staged_manifest,
            "hostRequirementsOriginal": original_host_reqs,
            "hostRequirementsMocked": True,
            "exportVerdict": str(report.get("verdict")),
            "zoneBoundaryAssertions": {
                "zoneBReachable": True,
                "zoneCDenied": True,
                "zoneDDenied": True,
            },
        }

    # -- step 4: deterministic brief --------------------------------------
    def _anchor_sha256(self, worktree: Any, rel_file: str, symbol: str) -> str | None:
        """SHA-256 of the anchor lines mentioning *symbol* in the target core.

        Returns ``None`` when the file (or the symbol) is absent from the target
        core snapshot — the verification step then reports the drift explicitly
        instead of inventing a digest.
        """
        path = pathlib.Path(str(worktree)) / rel_file
        if not path.is_file():
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            try:
                text = path.read_bytes().decode("utf-8", errors="replace")
            except OSError:
                return None
        lines = [ln.rstrip() for ln in text.splitlines() if symbol and symbol in ln]
        if not lines:
            return None
        return _sha256_text("\n".join(lines))

    def _contract_diff(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        """Manifest ``contracts`` vs the core registry, deterministically sorted."""
        declared = manifest.get("contracts") if isinstance(manifest.get("contracts"), Mapping) else {}
        core = self._core_contracts.get("contracts") or {}
        satisfied: list[dict[str, Any]] = []
        unsatisfied: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        for surface in sorted(str(k) for k in declared):
            spec = str(declared.get(surface) or "")
            core_ver = core.get(surface)
            entry = {"surface": surface, "pluginSpec": spec}
            if core_ver is None:
                missing.append({**entry, "coreVersion": None})
            elif pc.semver_satisfies(str(core_ver), spec):
                satisfied.append({**entry, "coreVersion": str(core_ver)})
            else:
                unsatisfied.append({**entry, "coreVersion": str(core_ver)})
        extra = sorted(str(k) for k in core if k not in declared)
        return {
            "satisfied": satisfied,
            "unsatisfied": unsatisfied,
            "missing": missing,
            "coreOnly": extra,
            "ok": not unsatisfied and not missing,
        }

    def _matching_symbol_moves(self, rel_file: str, symbol: str) -> list[dict[str, Any]]:
        moves = self._symbol_moves.get("moves") or []
        norm = pc.normalize_repo_rel_path(rel_file) or rel_file
        out: list[dict[str, Any]] = []
        for entry in moves:
            if not isinstance(entry, dict):
                continue
            frm = entry.get("from")
            to = entry.get("to")
            if not isinstance(frm, Mapping) or not isinstance(to, Mapping):
                continue
            f_file = pc.normalize_repo_rel_path(str(frm.get("file", ""))) or str(frm.get("file", ""))
            if f_file.lower() != norm.lower():
                continue
            if str(frm.get("symbol", "")) != symbol:
                continue
            out.append(
                {
                    "from": {"file": f_file, "symbol": str(frm.get("symbol", ""))},
                    "to": {
                        "file": pc.normalize_repo_rel_path(str(to.get("file", "")))
                        or str(to.get("file", "")),
                        "symbol": str(to.get("symbol", "")),
                    },
                    "note": str(entry.get("note") or ""),
                }
            )
        return out

    def build_brief(
        self, ctx: MigrationContext, worktree: Any, staged: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Assemble the deterministic Migration Pup brief (spec §8)."""
        patch = dict(ctx.patch)
        target_file = (
            pc.normalize_repo_rel_path(str(patch.get("targetFile")))
            or str(patch.get("targetFile")).replace("\\", "/")
        )
        anchor_symbol = str(patch.get("anchorSymbol") or "")
        move = pc.resolve_symbol_move(target_file, anchor_symbol, self._symbol_moves)
        resolved = move["resolved"]
        anchor_sha = self._anchor_sha256(worktree, resolved["file"], resolved["symbol"])

        target_abs = pathlib.Path(str(worktree)) / resolved["file"]
        brief: dict[str, Any] = {
            "schema": MIGRATION_BRIEF_SCHEMA,
            "txId": ctx.tx_id,
            "pluginId": ctx.plugin_id,
            "conditionId": ctx.condition_id,
            "target": {
                "ref": ctx.target_ref,
                "version": ctx.target_version,
                "coreSha": ctx.target_core_sha,
                "prevCoreSha": ctx.prev_core_sha,
            },
            "l4Patch": patch,
            "intent": str(patch.get("intent") or ""),
            "anchor": {
                "original": move["original"],
                "resolved": resolved,
                "moved": bool(move["moved"]),
                "hops": [
                    {
                        "from": h.get("from"),
                        "to": h.get("to"),
                        "note": str(h.get("note") or ""),
                    }
                    for h in (move.get("hops") or [])
                    if isinstance(h, dict)
                ],
                "cycleDetected": bool(move["cycle_detected"]),
                "sha256": anchor_sha,
                "targetFilePresent": target_abs.is_file(),
            },
            "symbolMoves": self._matching_symbol_moves(target_file, anchor_symbol),
            "sourceIndex": self._source_index_runner(target_abs),
            "contractDiff": self._contract_diff(staged.get("manifest") or {}),
            "zoneB": {
                "pluginId": ctx.plugin_id,
                "stagedDir": staged.get("stagedDir"),
                "files": list(staged.get("files") or []),
                "manifest": dict(staged.get("manifest") or {}),
                "hostRequirementsMocked": True,
                "hostRequirementsOriginal": staged.get("hostRequirementsOriginal"),
            },
            "verification": {
                "timeoutMs": DEFAULT_VERIFICATION_TIMEOUT_MS,
                "requires": [
                    "zone_b_paths",
                    "manifest_valid",
                    "anchor_sha_matches",
                    "no_zone_cd_reference",
                ],
            },
            "gate": {
                "schema": MIGRATION_GATE_SCHEMA,
                "tier": TIER3,
                "required": True,
                "autoApply": False,
            },
        }
        brief["briefSha256"] = _sha256_json(brief)
        return brief

    # -- step 5: verification ---------------------------------------------
    def _verify_patch(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Default hermetic verification of a Pup-produced Zone B patch."""
        files = payload.get("files") if isinstance(payload.get("files"), Mapping) else {}
        brief = payload.get("brief") if isinstance(payload.get("brief"), Mapping) else {}
        checks: list[dict[str, Any]] = []

        for rel in sorted(str(k) for k in files):
            checks.append(
                {
                    "name": f"zone_b_path:{rel}",
                    "ok": _is_safe_rel_path(rel),
                    "detail": "plugin-relative path, no traversal or absolute root",
                }
            )

        if "plugin.json" in files:
            try:
                data = json.loads(str(files["plugin.json"]))
                validation = pc.validate_manifest(data, core_contracts=self._core_contracts)
                ok = bool(validation.get("ok"))
                detail = "manifest validates against wolfeden-plugin.v1"
                if not ok:
                    codes = [str(e.get("code")) for e in (validation.get("errors") or [])]
                    detail = f"manifest invalid: {', '.join(codes[:6])}"
            except ValueError as exc:
                ok, detail = False, f"plugin.json is not valid JSON: {exc}"
            checks.append({"name": "manifest_valid", "ok": ok, "detail": detail})

            expected_sha = str((brief.get("anchor") or {}).get("sha256") or "")
            try:
                patches = (data.get("contributes") or {}).get("l4Patches") or []
                found = [
                    p
                    for p in patches
                    if isinstance(p, dict)
                    and str(p.get("id") or p.get("name") or "")
                    == str((brief.get("l4Patch") or {}).get("id") or "")
                ]
            except (AttributeError, TypeError):
                found = []
            if expected_sha and found:
                ok_sha = str(found[0].get("expectedAnchorSha256") or "") == expected_sha
                checks.append(
                    {
                        "name": "anchor_sha_matches",
                        "ok": ok_sha,
                        "detail": f"expectedAnchorSha256 == resolved anchor digest {expected_sha[:12]}..."
                        if ok_sha
                        else "expectedAnchorSha256 does not match the resolved anchor digest",
                    }
                )
            elif not expected_sha:
                checks.append(
                    {
                        "name": "anchor_sha_matches",
                        "ok": True,
                        "detail": "anchor digest unavailable in target core; drift reported, not invented",
                    }
                )

        # Gate 1/2/3 audit of the PATCHED tree (real plugin_export scrubber),
        # seeded from the staged Zone B tree so the audit sees the whole package.
        zone_b = brief.get("zoneB") if isinstance(brief.get("zoneB"), Mapping) else {}
        staged_dir = zone_b.get("stagedDir") if isinstance(zone_b, Mapping) else None
        audit = self._audit_patched_files(
            str(brief.get("pluginId") or ""), files, base_dir=staged_dir
        )
        checks.extend(audit)

        return {
            "ok": all(bool(c.get("ok")) for c in checks),
            "checks": checks,
            "summary": f"{sum(1 for c in checks if c.get('ok'))}/{len(checks)} checks passed",
        }

    def _audit_patched_files(
        self, plugin_id: str, files: Mapping[str, Any], *, base_dir: Any = None
    ) -> list[dict[str, Any]]:
        """Run the 3-gate export audit over *files* overlaid on *base_dir*.

        *base_dir* is normally the staged Zone B tree, so the audit sees the
        package exactly as it will exist after the patch lands.
        """
        import plugin_export  # noqa: PLC0415

        if not plugin_id:
            return [
                {
                    "name": "no_zone_cd_reference",
                    "ok": False,
                    "detail": "cannot audit without a plugin id",
                }
            ]
        with _temp_plugin_tree(plugin_id, files, base_dir=base_dir) as plugins_dir:
            try:
                report = plugin_export.export_plugin(
                    plugin_id,
                    plugins_dir=plugins_dir,
                    output_dir=None,
                    dry_run=True,
                    env=self._env,
                )
            except plugin_export.ExportError as exc:
                return [
                    {
                        "name": "no_zone_cd_reference",
                        "ok": False,
                        "detail": f"export audit could not run: {exc}",
                    }
                ]
        violations = []
        gates = report.get("gates") if isinstance(report.get("gates"), Mapping) else {}
        for gate_name in ("gate1_pii_redaction", "gate2_secret_blocker", "gate3_zone_audit"):
            gate = gates.get(gate_name) if isinstance(gates, Mapping) else None
            for key in ("violations", "matches"):
                for item in (gate or {}).get(key) or []:
                    violations.append(
                        f"{gate_name}/{key}: {item.get('file')}:{item.get('line')} "
                        f"[{item.get('kind')}]"
                    )
        ok = str(report.get("verdict")) == "PASS"
        return [
            {
                "name": "no_zone_cd_reference",
                "ok": ok,
                "detail": "3-gate export audit clean"
                if ok
                else f"gate audit blocked: {'; '.join(violations[:4])}",
            }
        ]

    # -- step 6: run -------------------------------------------------------
    def run_migration(self, ctx: MigrationContext) -> dict[str, Any]:
        """Run one Migration Pup end to end; never writes to live Zone B."""
        self._validate_context(ctx)
        worktree = self.prepare_worktree(ctx)
        status = STATUS_FAILED
        result: dict[str, Any] = {}
        try:
            staged = self.stage_zone_b(ctx, worktree)
            brief = self.build_brief(ctx, worktree, staged)
            pup_out = self._pup_runner(brief)
            raw_files = pup_out.get("files") if isinstance(pup_out, Mapping) else None
            files = {
                str(k): str(v)
                for k, v in (raw_files or {}).items()
                if _is_safe_rel_path(k)
            }
            verification = self._test_runner(
                {"worktree": str(worktree), "files": dict(files), "brief": brief}
            )
            pup_ok = bool(isinstance(pup_out, Mapping) and pup_out.get("ok"))
            verify_ok = bool(isinstance(verification, Mapping) and verification.get("ok"))
            status = STATUS_MIGRATED if (pup_ok and verify_ok) else STATUS_FAILED

            patch_files = dict(files)
            patch_sha = _sha256_json(patch_files)
            result = {
                "schema": MIGRATION_RESULT_SCHEMA,
                "txId": ctx.tx_id,
                "pluginId": ctx.plugin_id,
                "conditionId": ctx.condition_id,
                "status": status,
                "target": {
                    "ref": ctx.target_ref,
                    "version": ctx.target_version,
                    "coreSha": ctx.target_core_sha,
                    "prevCoreSha": ctx.prev_core_sha,
                },
                "brief": brief,
                "patch": {
                    "files": patch_files,
                    "changedFiles": sorted(patch_files),
                    "patchSha256": patch_sha,
                    "notes": [str(n) for n in (pup_out.get("notes") or [])]
                    if isinstance(pup_out, Mapping)
                    else [],
                },
                "verification": verification if isinstance(verification, Mapping) else {},
                "staging": {
                    "stagedDir": staged.get("stagedDir"),
                    "files": list(staged.get("files") or []),
                    "hostRequirementsMocked": True,
                    "exportVerdict": staged.get("exportVerdict"),
                    "zoneBoundaryAssertions": staged.get("zoneBoundaryAssertions"),
                },
                "overlay": None,
                "gate": None,
                "applied": False,
                "appliedAt": None,
                "worktree": str(worktree),
            }

            if status == STATUS_MIGRATED:
                key_core = ref_to_component(ctx.target_core_sha or ctx.target_ref)
                key_target = ref_to_component(ctx.target_ref)
                key_patch = ref_to_component(
                    str(ctx.patch.get("id") or ctx.patch.get("name") or "overlay")
                )
                entry = self._overlay_cache.put(
                    core=key_core,
                    target=key_target,
                    patch=key_patch,
                    payload={"patch": result["patch"], "brief": brief},
                    release=ctx.release,
                    meta={
                        "txId": ctx.tx_id,
                        "pluginId": ctx.plugin_id,
                        "conditionId": ctx.condition_id,
                        "targetVersion": ctx.target_version,
                    },
                )
                result["overlay"] = {
                    "key": entry["key"],
                    "blobSha256": entry["blobSha256"],
                    "ttlReleases": entry["ttlReleases"],
                    "addedRelease": entry["addedRelease"],
                    "root": str(self._overlay_cache.root),
                }
        finally:
            if self._cleanup_worktrees:
                removed = self.remove_worktree(worktree)
                if result:
                    result["worktreeRemoved"] = removed
            else:
                if result:
                    result["worktreeRemoved"] = False

        result["gate"] = build_migration_gate_card(result)
        return result

    # -- Tier-3 gate -------------------------------------------------------
    def apply_approved_patch(
        self, result: Mapping[str, Any], *, approval: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Apply an approved Migration Pup patch to live Zone B (Tier-3 only).

        Refuses unless the approval is explicit, Tier-3, attributed, and bound to
        the exact ``patchSha256`` of the diff the Human saw. The patched tree is
        re-audited through the 3-gate scrubber BEFORE anything is written; a gate
        hit rolls every written file back.
        """
        if not isinstance(approval, Mapping):
            raise MigrationPupError("an approval record is required to apply a migration")
        if approval.get("approved") is not True:
            raise MigrationPupError("approval must carry approved: true")
        try:
            tier = int(approval.get("tier") or 0)
        except (TypeError, ValueError):
            tier = 0
        if tier != TIER3:
            raise MigrationPupError(
                f"applying a migration requires Tier-{TIER3} Human approval (got tier {tier})"
            )
        decided_by = str(approval.get("decidedBy") or "").strip()
        if not decided_by:
            raise MigrationPupError("approval must record decidedBy")
        patch = result.get("patch") if isinstance(result.get("patch"), Mapping) else {}
        expected_sha = str(patch.get("patchSha256") or "")
        if not expected_sha:
            raise MigrationPupError("result carries no patchSha256; nothing to approve")
        if str(approval.get("patchSha256") or "") != expected_sha:
            raise MigrationPupError(
                "approval is bound to a different diff (patchSha256 mismatch)"
            )
        if str(result.get("status")) != STATUS_MIGRATED:
            raise MigrationPupError(
                f"result status {result.get('status')!r} is not {STATUS_MIGRATED!r}"
            )

        plugin_id = str(result.get("pluginId") or "")
        files = {str(k): str(v) for k, v in (patch.get("files") or {}).items()}
        if not files:
            raise MigrationPupError("approved patch carries no files")

        dest_root = self._plugins_root / plugin_id
        if not dest_root.is_dir():
            raise MigrationPupError(f"live Zone B plugin dir is missing: {dest_root}")

        # Audit first: never write a tree the scrubber would reject.
        audit = self._audit_patched_files(plugin_id, files, base_dir=dest_root)
        if not all(bool(c.get("ok")) for c in audit):
            raise MigrationPupError(
                f"patched tree failed the gate audit: {'; '.join(str(c.get('detail')) for c in audit)}"
            )

        backups: dict[str, bytes | None] = {}
        written: list[str] = []
        try:
            for rel in sorted(files):
                if not _is_safe_rel_path(rel):
                    raise MigrationPupError(f"refusing unsafe patch path {rel!r}")
                dest = dest_root / rel
                backups[rel] = dest.read_bytes() if dest.is_file() else None
                dest.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(dest, files[rel].encode("utf-8"))
                written.append(rel)
        except Exception:
            for rel, data in backups.items():
                dest = dest_root / rel
                try:
                    if data is None:
                        if dest.is_file():
                            dest.unlink()
                    else:
                        dest.write_bytes(data)
                except OSError:
                    pass
            raise
        return {
            "applied": True,
            "pluginId": plugin_id,
            "written": written,
            "patchSha256": expected_sha,
            "decidedBy": decided_by,
            "rolledBack": False,
        }


# --------------------------------------------------------------------------
# Temp-tree helper (shared by verification and apply)
# --------------------------------------------------------------------------
class _temp_plugin_tree:
    """Throwaway ``plugins/<id>/`` tree for running the 3-gate audit.

    Optionally seeded from *base_dir* (the staged Zone B tree) so a patch is
    audited in the shape it will actually have, then *files* are overlaid.
    :attr:`plugins_dir` is what ``plugin_export.export_plugin`` wants.
    """

    def __init__(
        self,
        plugin_id: str,
        files: Mapping[str, Any],
        *,
        base_dir: Any = None,
    ) -> None:
        self._plugin_id = plugin_id
        self._files = dict(files)
        self._base_dir = pathlib.Path(str(base_dir)) if base_dir is not None else None
        self._root: pathlib.Path | None = None
        self.plugins_dir: pathlib.Path | None = None

    def __enter__(self) -> pathlib.Path:
        import tempfile  # noqa: PLC0415

        self._root = pathlib.Path(tempfile.mkdtemp(prefix="wp-overlay-audit-"))
        self.plugins_dir = self._root / "plugins"
        dest = self.plugins_dir / self._plugin_id
        dest.mkdir(parents=True, exist_ok=True)
        if self._base_dir is not None and self._base_dir.is_dir():
            shutil.copytree(str(self._base_dir), str(dest), dirs_exist_ok=True)
        for rel, text in self._files.items():
            if not _is_safe_rel_path(rel):
                continue
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(text), encoding="utf-8")
        return self.plugins_dir

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._root is not None:
            shutil.rmtree(self._root, ignore_errors=True)
            self._root = None
            self.plugins_dir = None


# --------------------------------------------------------------------------
# Tier-3 Action Card
# --------------------------------------------------------------------------
def build_migration_gate_card(result: Mapping[str, Any]) -> dict[str, Any]:
    """Render the Tier-3 Human Action Card for a Migration Pup run.

    The card is ``migration-gate.v1`` and deliberately shaped like
    ``update-gate.v1`` (``txId`` / ``status`` / ``target`` / ``headline`` /
    ``conditions[]`` / ``actions[]``) so WolfeDen's existing gate-card renderer
    and Task Ledger can show it unchanged. It NEVER carries an auto-apply path:
    every action is Tier-3 and the patch only lands after explicit approval.
    """
    tx_id = str(result.get("txId") or "")
    plugin_id = str(result.get("pluginId") or "")
    cond_id = str(result.get("conditionId") or "")
    status = str(result.get("status") or STATUS_FAILED)
    target = result.get("target") if isinstance(result.get("target"), Mapping) else {}
    patch = result.get("patch") if isinstance(result.get("patch"), Mapping) else {}
    overlay = result.get("overlay") if isinstance(result.get("overlay"), Mapping) else {}
    patch_sha = str(patch.get("patchSha256") or "")
    changed = [str(f) for f in (patch.get("changedFiles") or [])]

    if status == STATUS_MIGRATED:
        card_status = "AWAITING_TIER3_APPROVAL"
        headline = (
            f"Migration Pup prepared {len(changed)} Zone B file(s) for {plugin_id}; "
            f"Tier-3 approval required before anything is applied"
        )
        state = "migration_ready"
    else:
        card_status = "GATE_BLOCKED"
        headline = (
            f"Migration Pup could not produce a verified patch for {plugin_id}; "
            f"the update stays paused"
        )
        state = "open"

    condition = {
        "id": cond_id,
        "pluginId": plugin_id,
        "state": state,
        "class": CLASS_AUTO_MIGRATABLE,
        "mode": MODE_PUP_WORKTREE_TIER3,
        "reason": str((result.get("brief") or {}).get("intent")
                      if isinstance(result.get("brief"), Mapping) else "")
        or "L4 overlay anchor drift resolved in an isolated targetRef worktree",
        "canAgentResolve": status == STATUS_MIGRATED,
        "migration": {
            "status": status,
            "patchSha256": patch_sha,
            "changedFiles": changed,
            "verificationSummary": str(
                (result.get("verification") or {}).get("summary")
                if isinstance(result.get("verification"), Mapping)
                else ""
            ),
            "overlayKey": str(overlay.get("key") or ""),
            "autoApply": False,
        },
        "actions": [],
    }

    actions: list[dict[str, Any]] = [
        {
            "label": "Approve Migration & Apply to Zone B",
            "api": f"/api/updates/tx/{tx_id}/migrate/{cond_id}/apply",
            "tier": TIER3,
            "requires": {"approved": True, "tier": TIER3, "patchSha256": patch_sha},
        },
        {
            "label": "Reject Migration",
            "api": f"/api/updates/tx/{tx_id}/migrate/{cond_id}/reject",
            "tier": TIER3,
        },
        {
            "label": "Quarantine & Proceed",
            "api": f"/api/updates/tx/{tx_id}/quarantine/{plugin_id}",
            "tier": TIER3,
        },
    ]
    condition["actions"] = actions

    return {
        "schema": MIGRATION_GATE_SCHEMA,
        "updateGateCompatible": True,
        "txId": tx_id,
        "pluginId": plugin_id,
        "conditionId": cond_id,
        "status": card_status,
        "target": dict(target),
        "headline": headline,
        "tier": TIER3,
        "requiresHuman": True,
        "autoApply": False,
        "patchSha256": patch_sha,
        "overlayKey": str(overlay.get("key") or ""),
        "conditions": [condition],
        "actions": actions,
    }


__all__ = [
    "REPO_ROOT",
    "SOURCE_INDEX_SCRIPT",
    "MIGRATION_BRIEF_SCHEMA",
    "MIGRATION_RESULT_SCHEMA",
    "MIGRATION_GATE_SCHEMA",
    "OVERLAY_CACHE_SCHEMA",
    "CLASS_AUTO_MIGRATABLE",
    "MODE_PUP_WORKTREE_TIER3",
    "STATUS_MIGRATED",
    "STATUS_FAILED",
    "TIER3",
    "DEFAULT_OVERLAY_TTL_RELEASES",
    "DEFAULT_STAGE_MAX_FILES",
    "DEFAULT_STAGE_MAX_FILE_BYTES",
    "MOCK_HOST_REQUIREMENTS",
    "MigrationPupError",
    "OverlayCacheError",
    "OverlayCache",
    "MigrationContext",
    "MigrationPupRunner",
    "build_migration_gate_card",
    "ref_to_component",
]