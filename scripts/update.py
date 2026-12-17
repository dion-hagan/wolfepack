#!/usr/bin/env python3
"""Safe, opt-in updater for the WolfePack monorepo.

Only fast-forwards a clean `main` checkout from `origin/main`, optionally
re-syncs the installed `delegate-worker` skill when present, and never discards
local work. Settings live in `~/.claude/wolfeden.json` (`auto_update: true|false`).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
WOLFEDEN_CONFIG_PATH = Path.home() / ".claude" / "wolfeden.json"
SKILL_SRC = REPO_DIR / "skills" / "delegate-worker" / "SKILL.md"
SKILL_DST = Path.home() / ".claude" / "skills" / "delegate-worker" / "SKILL.md"
PACKRUN_PS1 = REPO_DIR / "packages" / "packrun" / "packrun.ps1"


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


def _git(args: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_DIR), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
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


def run_update(apply: bool = True, only_if_enabled: bool = False) -> dict:
    checked_at = _iso_now()
    enabled = is_auto_update_enabled()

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
    }

    if only_if_enabled and not enabled:
        return {**base, "state": "disabled", "detail": "Auto-update is off."}

    if branch != "main":
        return {
            **base,
            "state": "skipped_branch",
            "detail": f"Skipped auto-update on branch '{branch}' (only updates 'main').",
        }

    rc_st, dirty, err_st = _git(["status", "--porcelain", "--untracked-files=no"])
    if rc_st != 0:
        return {**base, "state": "error", "detail": f"git status failed: {err_st}"}
    if dirty:
        return {
            **base,
            "state": "skipped_dirty",
            "detail": "Skipped auto-update because tracked files have uncommitted changes.",
        }

    rc_fetch, _, err_fetch = _git(["fetch", "origin", "main", "--quiet"], timeout=15)
    if rc_fetch != 0:
        return {**base, "state": "error", "detail": f"Could not reach origin/main: {err_fetch}"}

    rc_cnt, cnt_out, err_cnt = _git(["rev-list", "--count", "HEAD..origin/main"])
    if rc_cnt != 0:
        return {**base, "state": "error", "detail": f"Could not compare with origin/main: {err_cnt}"}
    try:
        behind = int(cnt_out or "0")
    except ValueError:
        behind = 0

    if behind == 0:
        return {**base, "state": "up_to_date", "detail": f"Already up to date ({commit})."}

    if not apply:
        return {
            **base,
            "state": "update_available",
            "behind": behind,
            "detail": f"{behind} update(s) available on origin/main.",
        }

    prev_sha = commit
    rc_pull, _, err_pull = _git(["pull", "--ff-only", "origin", "main"], timeout=20)
    if rc_pull != 0:
        return {
            **base,
            "state": "error",
            "behind": behind,
            "detail": f"Fast-forward pull failed (local branch diverged): {err_pull}",
        }

    _, new_sha, _ = _git(["rev-parse", "--short", "HEAD"])
    changed: list[str] = []
    if prev_sha:
        rc_diff, diff_out, _ = _git(["diff", "--name-only", prev_sha, "HEAD"])
        if rc_diff == 0 and diff_out:
            changed = [line.strip() for line in diff_out.splitlines() if line.strip()]

    restart_needed = any(f.startswith("packages/wolfeden/server.py") for f in changed)
    skill_synced = _sync_installed_skill_if_present()
    detail = f"Updated {prev_sha} -> {new_sha}"
    if restart_needed:
        detail += " (restart WolfeDen to load server changes)"

    return {
        "state": "updated",
        "enabled": enabled,
        "updated": True,
        "previous_commit": prev_sha,
        "commit": new_sha,
        "branch": branch,
        "behind": 0,
        "changed_files": changed,
        "skill_synced": skill_synced,
        "restart_needed": restart_needed,
        "checked_at": checked_at,
        "detail": detail,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe opt-in updater for WolfePack.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check for updates without pulling.")
    mode.add_argument("--apply", action="store_true", help="Fast-forward pull from origin/main (default).")
    parser.add_argument("--if-enabled", action="store_true", help="Only run if ~/.claude/wolfeden.json sets auto_update=true.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON.")
    args = parser.parse_args(argv)

    result = run_update(apply=not args.check, only_if_enabled=args.if_enabled)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"[wolfepack] {result['detail']}")
    return 1 if result["state"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
