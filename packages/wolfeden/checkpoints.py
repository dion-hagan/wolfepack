#!/usr/bin/env python3
"""Turn-level workspace checkpoints and /undo rollback for WolfeDen.

Uses Git plumbing (``GIT_INDEX_FILE`` + ``git add -A`` + ``git write-tree``)
to snapshot the working tree (tracked + non-ignored untracked files) before
each agent turn:
  - Never pollutes git commit history
  - Never uses ``git stash`` (safe across parallel worktrees)
  - Never mutates the repository's real ``.git/index`` staging area
  - Never snapshots or deletes ``.gitignore``d files (like ``.env`` or ``node_modules``)
  - Automatically saves a safety backup checkpoint before every restore so an
    undo itself can be undone.

Stdlib-only. Never reads .env or credential files.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import re
import subprocess
import tempfile
import threading
import uuid
from typing import Any

DEFAULT_CHECKPOINTS_DIR = pathlib.Path.home() / ".claude" / "wolfeden-checkpoints"
MAX_CHECKPOINTS_PER_SESSION = 40
MAX_DIFF_CHARS = 24_000
_LOCK = threading.RLock()


def default_checkpoints_dir() -> pathlib.Path:
    override = os.environ.get("WOLFEPACK_CHECKPOINTS_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return DEFAULT_CHECKPOINTS_DIR


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _session_file_name(session_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", (session_id or "").strip())
    if not clean:
        raise ValueError("Invalid session_id")
    if len(clean) > 80:
        h = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
        clean = f"{clean[:64]}_{h}"
    return f"{clean}.json"


def _atomic_write_json(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))
    os.replace(tmp, path)


def _run_git(args: list[str], cwd: pathlib.Path, *, env_extra: dict[str, str] | None = None, timeout: int = 20) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "capture_output": True,
        "timeout": timeout,
    }
    if os.name == "nt":
        # git is a console program: never let it flash a window on Windows.
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(["git", *args], **kwargs)


def resolve_git_root(cwd: str | pathlib.Path | None) -> pathlib.Path | None:
    if not cwd:
        return None
    p = pathlib.Path(cwd)
    if not p.is_dir():
        return None
    try:
        proc = _run_git(["rev-parse", "--show-toplevel"], p, timeout=8)
        if proc.returncode != 0:
            return None
        root_str = proc.stdout.decode("utf-8", errors="replace").strip()
        if not root_str:
            return None
        root = pathlib.Path(root_str)
        return root if root.is_dir() else None
    except Exception:
        return None


def _snapshot_tree_sha(git_root: pathlib.Path) -> tuple[str, str]:
    """Snapshot tracked + non-ignored untracked files into a Git tree object.

    Returns ``(tree_sha, head_sha)`` without touching ``.git/index`` or ``git stash``.
    """
    head_sha = ""
    head_proc = _run_git(["rev-parse", "--verify", "HEAD"], git_root, timeout=8)
    if head_proc.returncode == 0:
        head_sha = head_proc.stdout.decode("utf-8", errors="replace").strip()

    with tempfile.TemporaryDirectory(prefix="wolfe-cp-") as td:
        tmp_index = str(pathlib.Path(td) / "index")
        env_extra = {"GIT_INDEX_FILE": tmp_index}
        add_proc = _run_git(["add", "-A"], git_root, env_extra=env_extra, timeout=30)
        if add_proc.returncode != 0:
            err = add_proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git add -A failed: {err}")
        wt_proc = _run_git(["write-tree"], git_root, env_extra=env_extra, timeout=20)
        if wt_proc.returncode != 0:
            err = wt_proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git write-tree failed: {err}")
        tree_sha = wt_proc.stdout.decode("utf-8", errors="replace").strip()
        if not re.match(r"^[0-9a-f]{40}$", tree_sha):
            raise RuntimeError(f"Unexpected tree SHA: {tree_sha!r}")
        return tree_sha, head_sha


def _load_session_checkpoints(session_id: str, checkpoints_dir: pathlib.Path | None = None) -> list[dict[str, Any]]:
    base = pathlib.Path(checkpoints_dir) if checkpoints_dir is not None else default_checkpoints_dir()
    fp = base / _session_file_name(session_id)
    if not fp.is_file():
        return []
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("checkpoints"), list):
            return [x for x in raw["checkpoints"] if isinstance(x, dict)]
    except (OSError, ValueError):
        pass
    return []


def _save_session_checkpoints(session_id: str, items: list[dict[str, Any]], checkpoints_dir: pathlib.Path | None = None) -> None:
    base = pathlib.Path(checkpoints_dir) if checkpoints_dir is not None else default_checkpoints_dir()
    fp = base / _session_file_name(session_id)
    _atomic_write_json(fp, {"session_id": session_id, "checkpoints": items[:MAX_CHECKPOINTS_PER_SESSION]})


def list_checkpoints(session_id: str, *, checkpoints_dir: pathlib.Path | None = None) -> list[dict[str, Any]]:
    with _LOCK:
        return list(_load_session_checkpoints(session_id, checkpoints_dir))


def capture_checkpoint(
    session_id: str,
    cwd: str | pathlib.Path | None,
    *,
    prompt_preview: str = "",
    label: str = "",
    turn_index: int | None = None,
    is_backup: bool = False,
    checkpoints_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Capture a turn checkpoint if ``cwd`` is inside a Git repository.

    Returns the saved checkpoint dict, or ``None`` if ``cwd`` is not a Git repo.
    """
    git_root = resolve_git_root(cwd)
    if git_root is None:
        return None

    tree_sha, head_sha = _snapshot_tree_sha(git_root)
    clean_prompt = re.sub(r"\s+", " ", (prompt_preview or "").strip())[:160]

    with _LOCK:
        items = _load_session_checkpoints(session_id, checkpoints_dir)
        next_turn = turn_index if turn_index is not None else (
            max((int(x.get("turn_index") or 0) for x in items), default=0) + 1
        )
        rec: dict[str, Any] = {
            "id": f"cp-{uuid.uuid4().hex[:10]}",
            "session_id": session_id,
            "turn_index": next_turn,
            "created_at": _utc_now_iso(),
            "cwd": str(pathlib.Path(cwd)),
            "git_root": str(git_root),
            "tree_sha": tree_sha,
            "head_sha": head_sha,
            "prompt_preview": clean_prompt,
            "label": (label or "").strip()[:120],
            "is_backup": bool(is_backup),
        }
        items.insert(0, rec)
        _save_session_checkpoints(session_id, items, checkpoints_dir)
        return rec


def _get_checkpoint(session_id: str, checkpoint_id: str, checkpoints_dir: pathlib.Path | None = None) -> dict[str, Any]:
    cid = (checkpoint_id or "").strip()
    if not cid:
        raise ValueError("checkpoint_id is required")
    with _LOCK:
        items = _load_session_checkpoints(session_id, checkpoints_dir)
        if cid == "latest":
            for it in items:
                if not it.get("is_backup"):
                    return it
            if items:
                return items[0]
            raise LookupError("No checkpoints found for this session")
        for it in items:
            if it.get("id") == cid:
                return it
    raise LookupError(f"Checkpoint {cid} not found")


def diff_checkpoint(
    session_id: str,
    checkpoint_id: str = "latest",
    *,
    checkpoints_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Compare a saved checkpoint tree against the current working tree."""
    cp = _get_checkpoint(session_id, checkpoint_id, checkpoints_dir)
    git_root = pathlib.Path(cp["git_root"])
    if not git_root.is_dir():
        raise LookupError(f"Workspace directory no longer exists: {git_root}")

    target_tree = cp["tree_sha"]
    current_tree, _ = _snapshot_tree_sha(git_root)

    if current_tree == target_tree:
        return {
            "checkpoint": cp,
            "has_changes": False,
            "files": [],
            "stat": "Working tree matches checkpoint (no changes).",
            "diff": "",
        }

    ns_proc = _run_git(["diff", "--name-status", "-z", target_tree, current_tree], git_root)
    tokens = [t for t in ns_proc.stdout.decode("utf-8", errors="replace").split("\x00") if t]
    files: list[dict[str, str]] = []
    i = 0
    while i + 1 < len(tokens):
        status_code = tokens[i]
        path_str = tokens[i + 1]
        # Note: target -> current. So 'A' means added AFTER checkpoint (will be removed on undo),
        # 'D' means deleted AFTER checkpoint (will be restored on undo), 'M' means modified.
        undo_action = (
            "delete_file" if status_code.startswith("A")
            else "restore_file" if status_code.startswith("D")
            else "revert_file"
        )
        files.append({"status": status_code, "path": path_str, "undo_action": undo_action})
        i += 2

    stat_proc = _run_git(["diff", "--stat", target_tree, current_tree], git_root)
    diff_proc = _run_git(["diff", target_tree, current_tree], git_root)
    diff_text = diff_proc.stdout.decode("utf-8", errors="replace")
    truncated = len(diff_text) > MAX_DIFF_CHARS
    if truncated:
        diff_text = diff_text[:MAX_DIFF_CHARS] + "\n... (diff truncated)\n"

    return {
        "checkpoint": cp,
        "has_changes": bool(files),
        "files": files,
        "stat": stat_proc.stdout.decode("utf-8", errors="replace").strip(),
        "diff": diff_text,
        "truncated": truncated,
    }


def _safe_child_path(git_root: pathlib.Path, rel_path: str) -> pathlib.Path | None:
    if not rel_path or rel_path.startswith("/") or ".." in pathlib.PurePosixPath(rel_path).parts:
        return None
    parts = pathlib.PurePosixPath(rel_path).parts
    if not parts or parts[0] == ".git":
        return None
    resolved_root = git_root.resolve()
    candidate = (resolved_root / rel_path).resolve()
    if resolved_root == candidate or resolved_root not in candidate.parents:
        return None
    return candidate


def restore_checkpoint(
    session_id: str,
    checkpoint_id: str = "latest",
    *,
    create_backup: bool = True,
    checkpoints_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Roll the workspace back to ``checkpoint_id``.

    Automatically captures a safety backup checkpoint before mutating files,
    removes non-ignored files created after the checkpoint, and checks out
    modified/deleted files from the checkpoint tree without touching ``.git/index``.
    """
    cp = _get_checkpoint(session_id, checkpoint_id, checkpoints_dir)
    git_root = pathlib.Path(cp["git_root"])
    if not git_root.is_dir():
        raise LookupError(f"Workspace directory no longer exists: {git_root}")

    target_tree = cp["tree_sha"]
    verify = _run_git(["cat-file", "-t", target_tree], git_root)
    if verify.returncode != 0 or verify.stdout.decode("utf-8", errors="replace").strip() != "tree":
        raise RuntimeError(f"Checkpoint tree object {target_tree} is no longer available in git object store.")

    current_tree, _ = _snapshot_tree_sha(git_root)
    if current_tree == target_tree:
        return {
            "ok": True,
            "checkpoint": cp,
            "backup_checkpoint": None,
            "restored_files": [],
            "removed_files": [],
            "message": "Workspace already matches this checkpoint.",
        }

    backup_cp = None
    if create_backup:
        backup_cp = capture_checkpoint(
            session_id,
            git_root,
            prompt_preview=f"Auto-backup before undo to turn #{cp.get('turn_index')}",
            label="Pre-undo safety backup",
            is_backup=True,
            checkpoints_dir=checkpoints_dir,
        )

    # 1. Identify files added after the checkpoint (to delete) and modified/deleted files (to restore).
    added_proc = _run_git(
        ["diff", "--name-only", "--diff-filter=A", "-z", target_tree, current_tree],
        git_root,
    )
    added_paths = [p for p in added_proc.stdout.decode("utf-8", errors="replace").split("\x00") if p]

    restore_proc = _run_git(
        ["diff", "--name-only", "--diff-filter=MDTC", "-z", target_tree, current_tree],
        git_root,
    )
    restore_paths = [p for p in restore_proc.stdout.decode("utf-8", errors="replace").split("\x00") if p]

    removed: list[str] = []
    resolved_root = git_root.resolve()
    for rel in added_paths:
        target_p = _safe_child_path(git_root, rel)
        if target_p is None:
            continue
        if target_p.is_file() or target_p.is_symlink():
            target_p.unlink()
            removed.append(rel)
            # Clean up now-empty directories between the deleted file and git_root.
            parent = target_p.parent
            while parent != resolved_root and resolved_root in parent.parents:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    # 2. Restore modified/deleted files using a temporary GIT_INDEX_FILE so .git/index stays untouched.
    restored: list[str] = []
    if restore_paths:
        with tempfile.TemporaryDirectory(prefix="wolfe-restore-") as td:
            tmp_index = str(pathlib.Path(td) / "index")
            env_extra = {"GIT_INDEX_FILE": tmp_index}
            rt = _run_git(["read-tree", target_tree], git_root, env_extra=env_extra, timeout=20)
            if rt.returncode != 0:
                err = rt.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"git read-tree failed: {err}")
            # Chunk checkout-index args to avoid Windows command-line length limits on big diffs.
            chunk_size = 50
            for idx in range(0, len(restore_paths), chunk_size):
                chunk = restore_paths[idx : idx + chunk_size]
                co = _run_git(
                    ["checkout-index", "-f", "--", *chunk],
                    git_root,
                    env_extra=env_extra,
                    timeout=30,
                )
                if co.returncode != 0:
                    err = co.stderr.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"git checkout-index failed: {err}")
                restored.extend(chunk)

    return {
        "ok": True,
        "checkpoint": cp,
        "backup_checkpoint": backup_cp,
        "restored_files": restored,
        "removed_files": removed,
        "message": f"Restored {len(restored)} file(s) and removed {len(removed)} added file(s).",
    }
