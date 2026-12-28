#!/usr/bin/env python3
"""Safe, opt-in updater for the WolfePack monorepo.

Supports three release channels configured via ``~/.claude/wolfeden.json``
(``update_channel``) or ``--channel``:

- ``stable`` (default): updates to the highest ``vX.Y.Z`` release tag.
- ``beta``: updates to the highest release tag including ``-beta.N`` prereleases.
- ``latest``: fast-forwards a clean ``main`` checkout from ``origin/main``.

Never discards local tracked work, and optionally re-syncs the installed
``delegate-worker`` skill when present.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
VERSION_PATH = REPO_DIR / "VERSION"
CHANGELOG_PATH = REPO_DIR / "CHANGELOG.md"
WOLFEDEN_CONFIG_PATH = Path.home() / ".claude" / "wolfeden.json"
SKILL_SRC = REPO_DIR / "skills" / "delegate-worker" / "SKILL.md"
SKILL_DST = Path.home() / ".claude" / "skills" / "delegate-worker" / "SKILL.md"
PACKRUN_PS1 = REPO_DIR / "packages" / "packrun" / "packrun.ps1"
WOLFEDEN_DIR = REPO_DIR / "packages" / "wolfeden"

VALID_CHANNELS = ("stable", "beta", "latest")
DEFAULT_CHANNEL = "stable"
SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?$")


@dataclass(frozen=True)
class SemVer:
    """Comparable SemVer value with optional ``-beta.N`` prerelease."""

    major: int
    minor: int
    patch: int
    beta: int | None = None

    @property
    def is_prerelease(self) -> bool:
        return self.beta is not None

    @property
    def sort_key(self) -> tuple[int, int, int, int, int]:
        return (self.major, self.minor, self.patch, 1 if self.beta is None else 0, self.beta or 0)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key < other.sort_key

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key <= other.sort_key

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key > other.sort_key

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key >= other.sort_key

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-beta.{self.beta}" if self.beta is not None else base


def parse_semver(tag_str: str | None) -> SemVer | None:
    """Parse ``vX.Y.Z`` or ``X.Y.Z[-beta.N]``; return ``None`` if invalid."""
    if not tag_str:
        return None
    match = SEMVER_RE.match(tag_str.strip())
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    beta = int(match.group(4)) if match.group(4) is not None else None
    return SemVer(major=major, minor=minor, patch=patch, beta=beta)


def read_current_version(path: Path = VERSION_PATH) -> str:
    """Read the current SemVer string from ``VERSION`` (defaults to ``0.0.0``)."""
    try:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            parsed = parse_semver(raw)
            if parsed is not None:
                return str(parsed)
            if raw:
                return raw.lstrip("vV")
    except OSError:
        pass
    return "0.0.0"


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def read_config() -> dict:
    if not WOLFEDEN_CONFIG_PATH.is_file():
        return {}
    try:
        data = json.loads(WOLFEDEN_CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_auto_update_enabled() -> bool:
    return bool(read_config().get("auto_update", False))


def get_update_channel(channel: str | None = None) -> str:
    """Resolve the active release channel from override or ``wolfeden.json``."""
    if channel is not None:
        normalized = channel.strip().lower()
        if normalized not in VALID_CHANNELS:
            raise ValueError(
                f"Invalid update channel '{channel}'. Expected one of: {', '.join(VALID_CHANNELS)}."
            )
        return normalized
    cfg_val = read_config().get("update_channel")
    if isinstance(cfg_val, str):
        normalized = cfg_val.strip().lower()
        if normalized in VALID_CHANNELS:
            return normalized
    return DEFAULT_CHANNEL


def _git(args: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        run_kw: dict = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(["git", "-C", str(REPO_DIR), *args], **run_kw)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _sync_installed_skill_if_present() -> bool:
    if not SKILL_DST.is_file() or not SKILL_SRC.is_file():
        return False
    try:
        packrun_path = str(PACKRUN_PS1)
        desired = SKILL_SRC.read_text(encoding="utf-8").replace(
            "<wolfepack-path>\\packages\\packrun\\packrun.ps1", packrun_path
        )
        desired = desired.replace(r"C:\code\wolfepack\packages\packrun\packrun.ps1", packrun_path)
        current = SKILL_DST.read_text(encoding="utf-8")
        if current == desired:
            return False
        SKILL_DST.write_text(desired, encoding="utf-8", newline="\n")
        return True
    except OSError:
        return False


def _extract_changelog_section(text: str, version: str | None = None, max_chars: int = 1200) -> str:
    if not text:
        return ""
    lines = text.splitlines()
    start_idx: int | None = None
    target_prefix = f"## [{version.lstrip('vV')}]" if version else "## ["
    for idx, line in enumerate(lines):
        if version and line.startswith(target_prefix):
            start_idx = idx
            break
        if not version and line.startswith("## ["):
            start_idx = idx
            break
    if start_idx is None and version:
        for idx, line in enumerate(lines):
            if line.startswith("## ["):
                start_idx = idx
                break
    if start_idx is None:
        return ""

    collected = [lines[start_idx]]
    for line in lines[start_idx + 1 :]:
        if line.startswith("## ["):
            break
        collected.append(line)
    section = "\n".join(collected).strip()
    if len(section) > max_chars:
        return section[: max_chars - 3].rstrip() + "..."
    return section


def _read_changelog_preview(ref: str | None = None, version: str | None = None) -> str:
    if ref:
        rc, out, _ = _git(["show", f"{ref}:CHANGELOG.md"])
        if rc == 0 and out:
            preview = _extract_changelog_section(out, version=version)
            if preview:
                return preview
    try:
        if CHANGELOG_PATH.is_file():
            return _extract_changelog_section(
                CHANGELOG_PATH.read_text(encoding="utf-8"), version=version
            )
    except OSError:
        pass
    return ""


def _find_highest_tag(include_prereleases: bool) -> tuple[str | None, SemVer | None]:
    rc, out, _ = _git(["tag", "-l"])
    if rc != 0 or not out:
        return None, None
    best_tag: str | None = None
    best_sv: SemVer | None = None
    for raw_tag in out.splitlines():
        tag = raw_tag.strip()
        if not tag:
            continue
        sv = parse_semver(tag)
        if sv is None:
            continue
        if not include_prereleases and sv.is_prerelease:
            continue
        if best_sv is None or sv > best_sv:
            best_sv = sv
            best_tag = tag
    return best_tag, best_sv


def _collect_post_update_info(prev_sha: str) -> tuple[str, str, list[str], bool, bool]:
    _, new_sha, _ = _git(["rev-parse", "--short", "HEAD"])
    rc_br, new_branch, _ = _git(["rev-parse", "--abbrev-ref", "HEAD"])
    if rc_br != 0:
        new_branch = ""
    changed: list[str] = []
    if prev_sha:
        rc_diff, diff_out, _ = _git(["diff", "--name-only", prev_sha, "HEAD"])
        if rc_diff == 0 and diff_out:
            changed = [line.strip() for line in diff_out.splitlines() if line.strip()]
    restart_needed = any(f.startswith("packages/wolfeden/server.py") for f in changed)
    skill_synced = _sync_installed_skill_if_present()
    return new_sha, new_branch, changed, restart_needed, skill_synced


def _check_dirty_error(base: dict) -> dict | None:
    rc_st, dirty, err_st = _git(["status", "--porcelain", "--untracked-files=no"])
    if rc_st != 0:
        return {**base, "state": "error", "detail": f"git status failed: {err_st}"}
    if dirty:
        return {
            **base,
            "state": "skipped_dirty",
            "detail": "Skipped auto-update because tracked files have uncommitted changes.",
        }
    return None


def _run_latest_channel(base: dict, branch: str, commit: str, apply: bool) -> dict:
    current_version = base["current_version"]
    latest_tag, latest_sv = _find_highest_tag(include_prereleases=False)
    base = {**base, "latest_tag": latest_tag}

    if branch not in ("main", "HEAD"):
        return {
            **base,
            "state": "skipped_branch",
            "detail": f"Skipped auto-update on branch '{branch}' (only updates 'main').",
        }

    if apply:
        dirty_res = _check_dirty_error(base)
        if dirty_res is not None:
            return dirty_res

    rc_fetch, _, err_fetch = _git(["fetch", "origin", "main", "--quiet"], timeout=15)
    if rc_fetch != 0:
        return {**base, "state": "error", "detail": f"Could not reach origin/main: {err_fetch}"}

    if branch == "HEAD" and apply:
        rc_co, _, err_co = _git(["checkout", "main"])
        if rc_co != 0:
            return {
                **base,
                "state": "skipped_branch",
                "detail": f"Skipped auto-update on detached HEAD (could not switch to 'main': {err_co}).",
            }
        branch = "main"
        base = {**base, "branch": branch}

    rc_cnt, cnt_out, err_cnt = _git(["rev-list", "--count", "HEAD..origin/main"])
    if rc_cnt != 0:
        return {**base, "state": "error", "detail": f"Could not compare with origin/main: {err_cnt}"}
    try:
        behind = int(cnt_out or "0")
    except ValueError:
        behind = 0

    remote_version = current_version
    rc_ver, ver_out, _ = _git(["show", "origin/main:VERSION"])
    if rc_ver == 0 and ver_out:
        parsed_remote = parse_semver(ver_out)
        if parsed_remote is not None:
            remote_version = str(parsed_remote)
    elif latest_sv is not None and behind > 0:
        remote_version = str(latest_sv)

    preview = _read_changelog_preview(
        ref="origin/main" if behind > 0 else None,
        version=remote_version,
    )

    if behind == 0:
        return {
            **base,
            "state": "up_to_date",
            "available_version": current_version,
            "up_to_date": True,
            "changelog_preview": preview,
            "detail": f"Already up to date ({commit}).",
        }

    if not apply:
        return {
            **base,
            "state": "update_available",
            "behind": behind,
            "available_version": remote_version,
            "up_to_date": False,
            "changelog_preview": preview,
            "detail": f"{behind} update(s) available on origin/main.",
        }

    prev_sha = commit
    rc_pull, _, err_pull = _git(["pull", "--ff-only", "origin", "main"], timeout=20)
    if rc_pull != 0:
        return {
            **base,
            "state": "error",
            "behind": behind,
            "available_version": remote_version,
            "up_to_date": False,
            "changelog_preview": preview,
            "detail": f"Fast-forward pull failed (local branch diverged): {err_pull}",
        }

    new_sha, new_branch, changed, restart_needed, skill_synced = _collect_post_update_info(prev_sha)
    new_version = read_current_version()
    detail = f"Updated {prev_sha} -> {new_sha}"
    if restart_needed:
        detail += " (restart WolfeDen to load server changes)"

    return {
        **base,
        "state": "updated",
        "updated": True,
        "previous_commit": prev_sha,
        "commit": new_sha,
        "branch": new_branch or branch,
        "behind": 0,
        "current_version": new_version,
        "available_version": new_version,
        "up_to_date": True,
        "changelog_preview": _read_changelog_preview(version=new_version),
        "changed_files": changed,
        "skill_synced": skill_synced,
        "restart_needed": restart_needed,
        "detail": detail,
    }


def _checkout_or_ff_tag(best_tag: str, branch: str) -> tuple[bool, str]:
    rc_tag_sha, tag_sha, err_sha = _git(["rev-parse", f"{best_tag}^{{commit}}"])
    if rc_tag_sha != 0 or not tag_sha:
        return False, f"Could not resolve tag '{best_tag}': {err_sha}"

    rc_head_sha, head_sha, _ = _git(["rev-parse", "HEAD"])
    if rc_head_sha == 0 and head_sha == tag_sha:
        return True, ""

    if branch == "main":
        rc_anc, _, _ = _git(["merge-base", "--is-ancestor", "HEAD", tag_sha])
        if rc_anc == 0:
            rc_ff, _, _ = _git(["merge", "--ff-only", tag_sha], timeout=20)
            if rc_ff == 0:
                return True, ""

    rc_main, main_sha, _ = _git(["rev-parse", "main^{commit}"])
    if rc_main == 0 and main_sha == tag_sha:
        rc_co_main, _, err_co_main = _git(["checkout", "main"])
        if rc_co_main == 0:
            return True, ""
        return False, f"Could not checkout main at {best_tag}: {err_co_main}"

    rc_co, _, err_co = _git(["checkout", "--detach", best_tag])
    if rc_co != 0:
        return False, f"Could not check out tag '{best_tag}': {err_co}"
    return True, ""


def _run_tag_channel(base: dict, branch: str, commit: str, apply: bool, include_prereleases: bool) -> dict:
    current_version = base["current_version"]
    current_sv = parse_semver(current_version)

    if branch not in ("main", "HEAD"):
        return {
            **base,
            "state": "skipped_branch",
            "detail": f"Skipped auto-update on branch '{branch}' (only updates 'main' or tagged checkout).",
        }

    if apply:
        dirty_res = _check_dirty_error(base)
        if dirty_res is not None:
            return dirty_res

    rc_fetch, _, err_fetch = _git(["fetch", "--tags", "origin", "--quiet"], timeout=15)
    if rc_fetch != 0:
        return {**base, "state": "error", "detail": f"Could not fetch tags from origin: {err_fetch}"}

    best_tag, best_sv = _find_highest_tag(include_prereleases=include_prereleases)
    if best_tag is None or best_sv is None:
        preview = _read_changelog_preview(version=current_version)
        return {
            **base,
            "state": "up_to_date",
            "available_version": current_version,
            "latest_tag": None,
            "up_to_date": True,
            "changelog_preview": preview,
            "detail": f"No release tags yet — up to date on v{current_version}",
        }

    available_version = str(best_sv)
    preview = _read_changelog_preview(ref=best_tag, version=available_version)

    rc_tag_sha, tag_sha, _ = _git(["rev-parse", f"{best_tag}^{{commit}}"])
    rc_head_sha, head_sha, _ = _git(["rev-parse", "HEAD"])
    at_target_commit = bool(rc_tag_sha == 0 and rc_head_sha == 0 and tag_sha == head_sha)

    if current_sv is not None and (best_sv < current_sv or (best_sv == current_sv and (at_target_commit or branch == "main"))):
        return {
            **base,
            "state": "up_to_date",
            "available_version": available_version,
            "latest_tag": best_tag,
            "up_to_date": True,
            "changelog_preview": _read_changelog_preview(version=current_version),
            "detail": f"Already up to date on v{current_version} ({best_tag}).",
        }

    rc_cnt, cnt_out, _ = _git(["rev-list", "--count", f"HEAD..{best_tag}"])
    try:
        behind = int(cnt_out) if rc_cnt == 0 and cnt_out else 1
    except ValueError:
        behind = 1
    if behind == 0 and not at_target_commit:
        behind = 1

    if not apply:
        return {
            **base,
            "state": "update_available",
            "behind": behind,
            "available_version": available_version,
            "latest_tag": best_tag,
            "up_to_date": False,
            "changelog_preview": preview,
            "detail": f"Release {best_tag} available (current v{current_version}).",
        }

    prev_sha = commit
    ok, err_checkout = _checkout_or_ff_tag(best_tag, branch)
    if not ok:
        return {
            **base,
            "state": "error",
            "behind": behind,
            "available_version": available_version,
            "latest_tag": best_tag,
            "up_to_date": False,
            "changelog_preview": preview,
            "detail": err_checkout,
        }

    new_sha, new_branch, changed, restart_needed, skill_synced = _collect_post_update_info(prev_sha)
    new_version = read_current_version()
    detail = f"Updated v{current_version} -> {best_tag} ({new_sha})"
    if restart_needed:
        detail += " (restart WolfeDen to load server changes)"

    return {
        **base,
        "state": "updated",
        "updated": True,
        "previous_commit": prev_sha,
        "commit": new_sha,
        "branch": new_branch or branch,
        "behind": 0,
        "current_version": new_version,
        "available_version": available_version,
        "latest_tag": best_tag,
        "up_to_date": True,
        "changelog_preview": _read_changelog_preview(version=new_version),
        "changed_files": changed,
        "skill_synced": skill_synced,
        "restart_needed": restart_needed,
        "detail": detail,
    }


def run_update(apply: bool = True, only_if_enabled: bool = False, channel: str | None = None) -> dict:
    """Check or apply a WolfePack update on the configured release channel."""
    checked_at = _iso_now()
    enabled = is_auto_update_enabled()
    current_version = read_current_version()

    try:
        active_channel = get_update_channel(channel)
    except ValueError as exc:
        return {
            "state": "error",
            "enabled": enabled,
            "updated": False,
            "commit": "",
            "branch": "",
            "behind": 0,
            "restart_needed": False,
            "checked_at": checked_at,
            "current_version": current_version,
            "channel": channel or DEFAULT_CHANNEL,
            "available_version": None,
            "latest_tag": None,
            "up_to_date": False,
            "changelog_preview": "",
            "detail": str(exc),
        }

    rc_sha, commit, _ = _git(["rev-parse", "--short", "HEAD"])
    if rc_sha != 0:
        commit = ""
    rc_br, branch, err_br = _git(["rev-parse", "--abbrev-ref", "HEAD"])
    if rc_br != 0:
        return {
            "state": "error",
            "enabled": enabled,
            "updated": False,
            "commit": commit,
            "branch": "",
            "behind": 0,
            "restart_needed": False,
            "checked_at": checked_at,
            "current_version": current_version,
            "channel": active_channel,
            "available_version": None,
            "latest_tag": None,
            "up_to_date": False,
            "changelog_preview": _read_changelog_preview(version=current_version),
            "detail": f"Could not inspect git repository: {err_br}",
        }

    base = {
        "enabled": enabled,
        "updated": False,
        "commit": commit,
        "branch": branch,
        "behind": 0,
        "restart_needed": False,
        "checked_at": checked_at,
        "current_version": current_version,
        "channel": active_channel,
        "available_version": current_version,
        "latest_tag": None,
        "up_to_date": False,
        "changelog_preview": _read_changelog_preview(version=current_version),
    }

    if only_if_enabled and not enabled:
        return {**base, "state": "disabled", "detail": "Auto-update is off."}

    if active_channel == "latest":
        return _run_latest_channel(base, branch, commit, apply=apply)
    if active_channel == "beta":
        return _run_tag_channel(base, branch, commit, apply=apply, include_prereleases=True)
    return _run_tag_channel(base, branch, commit, apply=apply, include_prereleases=False)


# ---------------------------------------------------------------------------
# A/B preflight runner (Bead wp-3qi.6, spec §7 step 1)
# ---------------------------------------------------------------------------


def _import_wolfeden_modules():
    """Lazily import the Zone C transaction modules from packages/wolfeden."""
    wolfeden = str(WOLFEDEN_DIR)
    if wolfeden not in sys.path:
        sys.path.insert(0, wolfeden)
    import update_tx
    import plugin_contracts

    return update_tx, plugin_contracts


def _run_git(args: list[str], cwd: Path | None = None, timeout: int = 30) -> tuple[int, str, str]:
    """``_git`` with an explicit working directory (worktree ops need it)."""
    try:
        run_kw: dict = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(["git", "-C", str(cwd or REPO_DIR), *args], **run_kw)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _resolve_preflight_target(git_runner, channel: str, target_ref: str | None) -> tuple[str | None, str | None]:
    """Return ``(ref, error)``: explicit ref wins, else the channel's best tag."""
    if target_ref:
        return target_ref.strip(), None
    include_prereleases = channel in ("beta", "latest")
    rc, out, err = git_runner(["tag", "-l"])
    if rc != 0:
        return None, f"git tag -l failed: {err}"
    best_tag: str | None = None
    best_sv = None
    for raw_tag in (out or "").splitlines():
        tag = raw_tag.strip()
        sv = parse_semver(tag)
        if sv is None:
            continue
        if not include_prereleases and sv.is_prerelease:
            continue
        if best_sv is None or sv > best_sv:
            best_sv, best_tag = sv, tag
    if best_tag is None:
        return None, f"no {'beta/latest' if include_prereleases else 'stable'} release tags found"
    return best_tag, None


def _gen_bump(gen: str) -> str:
    """``G_0007`` -> ``G_0008`` (staging copy names the generation being prepared)."""
    match = re.match(r"^G_(\d{4})$", gen or "")
    return f"G_{int(match.group(1)) + 1:04d}" if match else "G_0001"


def run_preflight(
    *,
    target_ref: str | None = None,
    channel: str | None = None,
    local_dir: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    zone_c_dir: Path | str | None = None,
    repo_dir: Path | str | None = None,
    sandbox_root: Path | str | None = None,
    git_runner=None,
    probe_runner=None,
    now=None,
    keep_sandbox: bool = False,
) -> dict:
    """Isolated A/B preflight for the update-transaction state machine.

    Clones Zone A at the target ref into a detached temporary worktree,
    copies Zone C into ``staging/G_<n+1>/state-copy/``, classifies every
    installed Zone B plugin through ``plugin_contracts.preflight_plugin``,
    freezes the ``G_n`` snapshot and advances ``update-tx.json`` from
    ``PREFLIGHT`` to ``STAGED`` (no open conditions) or ``GATE_BLOCKED``.

    ``git_runner(args, cwd=None) -> (rc, stdout, stderr)`` and
    ``probe_runner(manifest, staging_dir) -> {"ok": bool, "detail": str}``
    are injectable so tests never touch the real repo, live ``~/.wolfepack``
    or spawn plugin processes.
    """
    update_tx, plugin_contracts = _import_wolfeden_modules()
    git = git_runner or _run_git
    repo = Path(repo_dir) if repo_dir else REPO_DIR
    try:
        active_channel = get_update_channel(channel)
    except ValueError as exc:
        return {"ok": False, "state": "error", "detail": str(exc)}

    rc, prev_sha, err = git(["rev-parse", "--short", "HEAD"])
    if rc != 0:
        return {"ok": False, "state": "error", "detail": f"cannot read HEAD sha: {err}"}
    prev_sha = prev_sha.strip()

    ref, ref_err = _resolve_preflight_target(git, active_channel, target_ref)
    if ref is None:
        return {"ok": False, "state": "error", "detail": ref_err or "target unresolvable"}
    rc, target_sha, err_sha = git(["rev-parse", "--short", ref])
    if rc != 0 or not target_sha:
        return {"ok": False, "state": "error", "detail": f"cannot resolve target ref {ref!r}: {err_sha}"}
    target_sha = target_sha.strip()

    # 1) Open (or reject over) the transaction, then move to PREFLIGHT.
    try:
        tx = update_tx.create_tx(
            channel=active_channel,
            target_ref=ref,
            prev_core_sha=prev_sha,
            target_core_sha=target_sha,
            local_dir=local_dir,
            now=now,
        )
    except update_tx.UpdateTxError as exc:
        return {"ok": False, "state": "conflict", "detail": str(exc)}
    try:
        tx = update_tx.transition_tx(tx, update_tx.STAGE_PREFLIGHT, local_dir=local_dir, now=now)
    except update_tx.UpdateTxError as exc:
        return {"ok": False, "state": "error", "detail": str(exc)}

    # 2) Isolated detached worktree + Zone C staging copy in a temp sandbox.
    sandbox = Path(sandbox_root) if sandbox_root else Path(tempfile.mkdtemp(prefix="wolfepack-preflight-"))
    sandbox.mkdir(parents=True, exist_ok=True)
    worktree = sandbox / "core"
    rc_wt, out_wt, err_wt = git(["worktree", "add", "--detach", str(worktree), ref])
    if rc_wt != 0:
        if not keep_sandbox:
            shutil.rmtree(sandbox, ignore_errors=True)
        return {"ok": False, "state": "error", "detail": f"detached worktree at {ref!r} failed: {err_wt}",
                "txId": tx["txId"]}
    ref_sv = parse_semver(ref)
    if ref_sv is not None:
        target_version = str(ref_sv)
    else:
        target_version = read_current_version(worktree / "VERSION")

    zone_c = Path(zone_c_dir) if zone_c_dir else (
        Path(local_dir) if local_dir else update_tx.resolve_local_dir(local_dir)
    )
    staging_gen = _gen_bump(tx.get("snapshotGen") or _live_generation_id(update_tx, local_dir))
    staging_copy = sandbox / "staging" / staging_gen / "state-copy"
    staging_copy.parent.mkdir(parents=True, exist_ok=True)
    if zone_c.is_dir():
        shutil.copytree(
            zone_c,
            staging_copy,
            ignore=shutil.ignore_patterns("update-tx.json", "generations"),
            dirs_exist_ok=False,
        )
    else:
        staging_copy.mkdir(parents=True, exist_ok=True)

    # 3) Classify every installed Zone B plugin against the target contracts.
    try:
        contracts = plugin_contracts.load_core_contracts()
        moves = plugin_contracts.load_symbol_moves()
    except plugin_contracts.ContractRegistryError as exc:
        if not keep_sandbox:
            shutil.rmtree(sandbox, ignore_errors=True)
        return {"ok": False, "state": "error", "detail": f"core contract registry unreadable: {exc}",
                "txId": tx["txId"]}
    slot_store = plugin_contracts.SlotBindingsStore(update_tx.slot_bindings_path(local_dir=local_dir))
    try:
        slot_bindings = slot_store.load()
    except plugin_contracts.SlotBindingsError as exc:
        if not keep_sandbox:
            shutil.rmtree(sandbox, ignore_errors=True)
        return {"ok": False, "state": "error", "detail": f"slot-bindings.json unreadable: {exc}",
                "txId": tx["txId"]}

    zone_b = Path(plugins_dir) if plugins_dir else Path.home() / ".wolfepack" / "plugins"
    manifests: dict[str, dict] = {}
    if zone_b.is_dir():
        for child in sorted(zone_b.iterdir()):
            manifest_path = child / "plugin.json"
            if manifest_path.is_file():
                try:
                    data = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict):
                    pid = str(data.get("id") or child.name)
                    manifests[pid] = data

    preflight_results: list[dict] = []
    for pid, manifest in manifests.items():
        result = plugin_contracts.preflight_plugin(
            manifest,
            core_contracts=contracts,
            symbol_moves=moves,
            slot_bindings=slot_bindings,
            installed_plugins=list(manifests.values()),
            target_core_version=target_version,
            tx_id=tx["txId"],
            pending_state_migration=bool(manifest.get("migrations")),
        )
        if probe_runner is not None:
            try:
                probe = probe_runner(manifest, staging_copy)
            except Exception as exc:  # noqa: BLE001 — a probe crash blocks, never crashes preflight
                probe = {"ok": False, "detail": f"probe raised {exc!r}"}
            if isinstance(probe, dict) and not probe.get("ok", True):
                detail = str(probe.get("detail") or "probe failed")
                result["verdict"] = "BLOCKED"
                result["blocksUpdate"] = True
                result.setdefault("reasons", []).append(
                    {"code": "PROBE_FAILED", "class": "BLOCKED", "message": detail}
                )
                result.setdefault("conditions", []).append(
                    {
                        "id": f"cond_probe_{pid}",
                        "pluginId": pid,
                        "state": "open",
                        "class": "BLOCKED",
                        "mode": "human_only",
                        "reason": f"Headless probe failed: {detail}",
                        "canAgentResolve": False,
                        "actions": [
                            {"label": "Quarantine & Proceed",
                             "api": f"/api/updates/tx/{tx['txId']}/quarantine/{pid}", "tier": 3},
                            {"label": "Stay Pinned on Current Version",
                             "api": f"/api/updates/tx/{tx['txId']}/cancel", "tier": 2},
                        ],
                    }
                )
            else:
                result.setdefault("probe", {"ok": True})
        preflight_results.append(result)

    gate = plugin_contracts.build_update_gate(
        tx_id=tx["txId"],
        target_version=target_version,
        target_core_sha=target_sha,
        preflight_results=preflight_results,
    )

    # 4) Freeze the G_n snapshot (core SHA + manifests + bindings + Zone C hash).
    try:
        snapshot = update_tx.snapshot_generation(
            local_dir=local_dir,
            core_sha=prev_sha,
            plugin_manifests=manifests,
            slot_bindings=slot_bindings,
            zone_c_dir=zone_c,
            now=now,
        )
    except update_tx.UpdateTxError as exc:
        if not keep_sandbox:
            shutil.rmtree(sandbox, ignore_errors=True)
        return {"ok": False, "state": "error", "detail": f"G_n snapshot failed: {exc}", "txId": tx["txId"]}

    # 5) Advance PREFLIGHT -> STAGED | GATE_BLOCKED with the gate payload.
    final_stage = update_tx.STAGE_STAGED if gate["status"] == update_tx.STAGE_STAGED else update_tx.STAGE_GATE_BLOCKED
    try:
        tx = update_tx.transition_tx(
            tx,
            final_stage,
            local_dir=local_dir,
            now=now,
            fields={
                "gate": gate,
                "snapshotGen": snapshot["generation"],
                "targetVersion": target_version,
                "targetCoreSha": target_sha,
                "preflight": [
                    {"pluginId": r.get("pluginId"), "verdict": r.get("verdict"),
                     "blocksUpdate": bool(r.get("blocksUpdate"))}
                    for r in preflight_results
                ],
            },
        )
    except update_tx.UpdateTxError as exc:
        if not keep_sandbox:
            shutil.rmtree(sandbox, ignore_errors=True)
        return {"ok": False, "state": "error", "detail": f"stage transition failed: {exc}", "txId": tx["txId"]}

    # 6) Clean up the isolated worktree + sandbox (best effort).
    git(["worktree", "remove", "--force", str(worktree)])
    if not keep_sandbox:
        shutil.rmtree(sandbox, ignore_errors=True)

    condition_count = len(gate.get("conditions") or [])
    return {
        "ok": True,
        "state": final_stage,
        "txId": tx["txId"],
        "stage": tx["stage"],
        "channel": active_channel,
        "targetRef": ref,
        "targetVersion": target_version,
        "targetCoreSha": target_sha,
        "prevCoreSha": prev_sha,
        "snapshotGen": snapshot["generation"],
        "stagingGen": staging_gen,
        "gate": gate,
        "conditions": condition_count,
        "plugins": len(preflight_results),
        "detail": (
            f"Preflight {final_stage}: {len(preflight_results)} plugin(s) checked, "
            f"{condition_count} gate condition(s), snapshot {snapshot['generation']} frozen."
        ),
    }


def _live_generation_id(update_tx, local_dir) -> str | None:
    """Current active generation pointer id, for naming the staging copy."""
    try:
        active = update_tx.read_active_generation(local_dir=local_dir)
    except update_tx.UpdateTxError:
        return None
    gen = str((active or {}).get("generation") or "")
    return gen or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe opt-in updater for WolfePack.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--status",
        "--check",
        dest="status",
        action="store_true",
        help="Check for updates without applying changes.",
    )
    mode.add_argument("--apply", action="store_true", help="Apply available update (default).")
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="Run the isolated A/B preflight (update-tx.json state machine, Bead wp-3qi.6).",
    )
    parser.add_argument(
        "--if-enabled",
        action="store_true",
        help="Only run if ~/.claude/wolfeden.json sets auto_update=true.",
    )
    parser.add_argument(
        "--channel",
        choices=VALID_CHANNELS,
        default=None,
        help="Override release channel (stable, beta, or latest).",
    )
    parser.add_argument(
        "--target-ref",
        default=None,
        help="Preflight target ref (tag or branch); defaults to the channel's best tag.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON.")
    args = parser.parse_args(argv)

    if args.preflight:
        result = run_preflight(target_ref=args.target_ref, channel=args.channel)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"[wolfepack] {result.get('detail', result)}")
        return 0 if result.get("ok") else 1

    result = run_update(apply=not args.status, only_if_enabled=args.if_enabled, channel=args.channel)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"[wolfepack] {result['detail']}")
    return 1 if result["state"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
