#!/usr/bin/env python3
"""PreToolUse hook: enforce project isolation fences (write_fenced / strict / advisory).

Reads the Claude Code hook payload on stdin, loads the calling thread's project
manifest (``WOLFEDEN_PROJECT_ID`` -> ``<projects-dir>/<project_id>/project.json``)
and checks every target path the tool call touches against the project's fence.

- write_fenced: writes outside the fence are blocked (exit 2); reads are audited.
- strict:       writes AND reads outside the fence are blocked (exit 2).
- advisory:     nothing is blocked; every outside-fence touch is audited only.

Blocked message format (both write and read):
    Blocked by project fence (<name>): write outside <root_cwd> (<target_path>). Escalate to your Project Alpha.

Every violation is appended to ``<projects_dir>/<project_id>/fence-events.jsonl``
with ``kind`` ``write_blocked`` / ``write_outside_fence`` / ``read_blocked`` /
``read_outside_fence`` and the effective ``mode``.

Safe exemptions (never blocked, never audited): the WolfeDen sidebar preview
writer (``scripts/set-preview.py``), explicit WolfeDen scratch/temp/handoff
dirs, per-pup brief files, and the Antigravity ``brain`` scratch dir. Unit tests
create fake repos inside the system temp dir, so arbitrary subdirectories of the
temp dir are NOT exempt — only the exact WolfeDen scratch roots below.

Stdlib-only; works both as a subprocess hook and imported by unit tests.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import sys
import tempfile

WRITE_TOOLS = {"edit", "write", "multiedit", "notebookedit", "write_file", "edit_file"}
READ_TOOLS = {"read", "glob", "grep", "read_file", "list_dir", "find_by_name", "grep_search"}
SHELL_TOOLS = {"bash", "powershell", "run_command"}

VALID_ISOLATION_MODES = ("write_fenced", "strict", "advisory")
DEFAULT_ISOLATION_MODE = "write_fenced"

SET_PREVIEW_BASENAME = "set-preview.py"
SCRATCH_DIR_NAMES = ("wolfeden-scratch", "wolfepack-scratch", "wolfepack-handoff")
SCRATCH_FILE_PREFIXES = ("wolfeden-", "wolfepack-", "pup-brief")
BRAIN_SCRATCH_MARKER = "/.gemini/antigravity-cli/brain/"

_WRITE_KEYS = ("file_path", "path", "notebook_path", "TargetFile", "Path", "AbsolutePath")
_READ_KEYS = ("file_path", "path", "directory", "Path", "SearchPath", "AbsolutePath")
_SHELL_KEYS = ("command", "CommandLine", "cmd")
_SHELL_REDIR_TOKENS = (">>", ">")
_SHELL_WRITE_CMDS = ("set-content", "out-file", "add-content", "tee", "tee-object")
_SHELL_COPY_CMDS = ("cp", "mv", "rsync", "copy-item", "move-item")
_SHELL_CREATE_CMDS = ("touch", "mkdir", "new-item")
_SHELL_PATH_FLAGS = ("-path", "-filepath", "-literalpath")
_ENV_SECRET_BASENAMES = (".env", "staging.env", "id_rsa", "id_ed25519", ".netrc", ".npmrc")


def _norm(value) -> str:
    """Windows case-insensitive, forward-slash normalized path string."""
    text = str(value or "").replace("\\", "/")
    return text.lower() if os.name == "nt" else text


def _resolve(value, *bases) -> pathlib.Path | None:
    """Resolve a raw target path string, relative to the given bases."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        p = pathlib.Path(text).expanduser()
    except (OSError, RuntimeError, ValueError):
        return None
    if not p.is_absolute():
        for base in bases:
            if not base:
                continue
            p = pathlib.Path(base) / p
            break
    try:
        return p.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _is_within_dir(target: pathlib.Path, directory) -> bool:
    try:
        dir_resolved = pathlib.Path(directory).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    t, d = _norm(target), _norm(dir_resolved)
    if not d or d == "/":
        return False
    if t == d:
        return True
    return t.startswith(d.rstrip("/") + "/")


def _is_secret_path(path_obj: pathlib.Path | None) -> bool:
    if path_obj is None:
        return False
    name = path_obj.name.lower()
    if name in _ENV_SECRET_BASENAMES or name.endswith(".env") or ".env." in name:
        return True
    if name.endswith((".pem", ".p12", ".pfx")):
        return True
    return False


def _is_set_preview(path_obj: pathlib.Path | None) -> bool:
    if path_obj is None:
        return False
    parts = [part.lower() for part in path_obj.parts]
    return (
        path_obj.name.lower() == SET_PREVIEW_BASENAME
        and len(parts) >= 2
        and parts[-2] == "scripts"
    )


def _is_wolfe_scratch(path_obj: pathlib.Path | None) -> bool:
    if path_obj is None:
        return False
    p = _norm(path_obj)
    env_scratch = os.environ.get("WOLFEDEN_SCRATCH_DIR", "").strip()
    if env_scratch and _is_within_dir(path_obj, env_scratch):
        return True
    if BRAIN_SCRATCH_MARKER in p and "/scratch/" in p:
        return True
    try:
        temp_root = pathlib.Path(tempfile.gettempdir()).resolve(strict=False)
        system_temp = _norm(temp_root)
    except (OSError, RuntimeError, ValueError):
        return False
    # Anchor named scratch directories strictly under the real system temp root.
    for name in SCRATCH_DIR_NAMES:
        if _is_within_dir(path_obj, temp_root / name):
            return True
    parent = _norm(path_obj.parent)
    if parent == system_temp:
        name = path_obj.name.lower()
        return any(name.startswith(prefix) for prefix in SCRATCH_FILE_PREFIXES)
    return False


def is_exempt(path_obj: pathlib.Path | None) -> bool:
    """True for safe WolfeDen scratch/preview paths (never exempting secret files)."""
    if _is_secret_path(path_obj):
        return False
    return _is_set_preview(path_obj) or _is_wolfe_scratch(path_obj)


def _extract_paths(tool_input: dict, keys) -> list:
    out = []
    for key in keys:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
    for key in ("edits", "paths", "files", "targets"):
        items = tool_input.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    for sub in ("file_path", "path", "notebook_path", "Path", "AbsolutePath"):
                        v = item.get(sub)
                        if isinstance(v, str) and v.strip():
                            out.append(v.strip())
                elif isinstance(item, str) and item.strip():
                    out.append(item.strip())
    return out


def _shell_write_targets(command: str) -> list:
    """Explicit file-write redirections in a shell command (never /dev/null or nul)."""
    out = []
    if not isinstance(command, str) or not command.strip():
        return out
    lowered = command.lower()
    if "set-preview.py" in lowered and ">" not in lowered:
        return out
    spaced = command.replace(";", " ; ").replace("|", " | ").replace("&", " & ")
    tokens = spaced.split()
    n = len(tokens)
    for i, tok in enumerate(tokens):
        low_tok = tok.lower()
        stripped_fd = tok.lstrip("0123456789")
        matched_redir = None
        for redir in _SHELL_REDIR_TOKENS:
            if stripped_fd == redir:
                matched_redir = redir
                break
            if stripped_fd.startswith(redir) and len(stripped_fd) > len(redir):
                target = stripped_fd[len(redir):].strip("\"'")
                if target and not target.startswith("&") and target.lower() not in ("/dev/null", "nul"):
                    out.append(target)
                matched_redir = None
                break
        if matched_redir and i + 1 < n:
            target = tokens[i + 1].strip("\"'")
            if target and not target.startswith("&") and target.lower() not in ("/dev/null", "nul"):
                out.append(target)
            continue
        if low_tok in _SHELL_WRITE_CMDS:
            j = i + 1
            while j < n and tokens[j] not in (";", "|", "&") and tokens[j].startswith("-"):
                flag = tokens[j].lower()
                if flag in _SHELL_PATH_FLAGS and j + 1 < n:
                    target = tokens[j + 1].strip("\"'")
                    if target and target.lower() not in ("/dev/null", "nul"):
                        out.append(target)
                    j = n
                    break
                j += 1
            if j < n and tokens[j] not in (";", "|", "&"):
                target = tokens[j].strip("\"'")
                if target and target.lower() not in ("/dev/null", "nul"):
                    out.append(target)
            continue
        if low_tok in _SHELL_COPY_CMDS:
            non_flags = []
            dest_flag = None
            j = i + 1
            while j < n and tokens[j] not in (";", "|", "&"):
                flag = tokens[j].lower()
                if flag in ("-destination", "-t", "--target-directory") and j + 1 < n:
                    dest_flag = tokens[j + 1].strip("\"'")
                    j += 2
                    continue
                if tokens[j].startswith("-"):
                    j += 1
                    continue
                non_flags.append(tokens[j].strip("\"'"))
                j += 1
            if dest_flag and dest_flag.lower() not in ("/dev/null", "nul"):
                out.append(dest_flag)
            elif len(non_flags) >= 2 and non_flags[-1].lower() not in ("/dev/null", "nul"):
                out.append(non_flags[-1])
            continue
        if low_tok in _SHELL_CREATE_CMDS:
            j = i + 1
            while j < n and tokens[j] not in (";", "|", "&"):
                flag = tokens[j].lower()
                if flag in ("-path", "-itemtype", "-name", "-m", "-mode") and j + 1 < n:
                    if flag == "-path":
                        target = tokens[j + 1].strip("\"'")
                        if target and target.lower() not in ("/dev/null", "nul"):
                            out.append(target)
                    j += 2
                    continue
                if tokens[j].startswith("-"):
                    j += 1
                    continue
                target = tokens[j].strip("\"'")
                if target and target.lower() not in ("/dev/null", "nul"):
                    out.append(target)
                j += 1
            continue
        if low_tok == "sed":
            j = i + 1
            seg_toks = []
            while j < n and tokens[j] not in (";", "|", "&"):
                seg_toks.append(tokens[j])
                j += 1
            if any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in seg_toks):
                non_flags = [a.strip("\"'") for a in seg_toks if not a.startswith("-")]
                has_expr = any(a in ("-e", "-f") for a in seg_toks)
                for target in (non_flags if has_expr else non_flags[1:]):
                    if target and target.lower() not in ("/dev/null", "nul"):
                        out.append(target)
            continue
        if low_tok == "tar":
            j = i + 1
            while j < n and tokens[j] not in (";", "|", "&"):
                if tokens[j] in ("-C", "--directory") and j + 1 < n:
                    target = tokens[j + 1].strip("\"'")
                    if target and target.lower() not in ("/dev/null", "nul"):
                        out.append(target)
                    j += 2
                    continue
                if tokens[j].startswith("--directory="):
                    target = tokens[j].split("=", 1)[1].strip("\"'")
                    if target and target.lower() not in ("/dev/null", "nul"):
                        out.append(target)
                j += 1
            continue
    return out


def classify_tool(tool_name: str) -> str | None:
    name = str(tool_name or "").strip().lower()
    if name in WRITE_TOOLS:
        return "write"
    if name in READ_TOOLS:
        return "read"
    if name in SHELL_TOOLS:
        return "shell"
    return None


def _target_paths(kind: str, tool_input: dict) -> list:
    if kind == "shell":
        command = ""
        for key in _SHELL_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                command = val
                break
        return _shell_write_targets(command)
    return _extract_paths(tool_input, _WRITE_KEYS if kind == "write" else _READ_KEYS)


def _load_project(projects_dir, project_id):
    pdir = pathlib.Path(str(projects_dir or "").strip() or (pathlib.Path.home() / ".wolfepack" / "projects"))
    manifest = pdir / str(project_id) / "project.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None, pdir
    if not isinstance(data, dict):
        return None, pdir
    return data, pdir


def _audit(pdir, project_id, event: dict) -> None:
    """Best-effort append; a failed audit never escalates a tool decision."""
    try:
        target = pdir / str(project_id) / "fence-events.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        ts = event.get("ts") or datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        entry = {
            "id": "fev_" + os.urandom(5).hex(),
            "ts": ts,
            "thread_id": event.get("thread_id") or "",
            "tool": event.get("tool") or "",
            "target_path": event.get("target_path") or "",
            "kind": event.get("kind") or "read_outside_fence",
            "mode": event.get("mode") or DEFAULT_ISOLATION_MODE,
            "detail": event.get("detail") or "",
            "acked": False,
        }
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def evaluate(data: dict, *, projects_dir=None, project_id=None, thread_id=None) -> int:
    """Pure decision function (imported by unit tests). Returns the hook exit code."""
    if not isinstance(data, dict):
        return 0
    project_id = str(project_id or os.environ.get("WOLFEDEN_PROJECT_ID", "") or "").strip()
    if not project_id:
        return 0
    pdir = pathlib.Path(
        str(projects_dir or os.environ.get("WOLFEPACK_PROJECTS_DIR", "") or "").strip()
        or (pathlib.Path.home() / ".wolfepack" / "projects")
    )
    project, pdir = _load_project(pdir, project_id)
    if not project or not str(project.get("root_cwd") or "").strip():
        return 0

    root_cwd = str(project.get("root_cwd")).strip()
    name = str(project.get("name") or project.get("slug") or project_id).strip()
    mode = str(project.get("isolation_mode") or DEFAULT_ISOLATION_MODE).strip().lower()
    if mode not in VALID_ISOLATION_MODES:
        mode = DEFAULT_ISOLATION_MODE
    thread_id = str(thread_id if thread_id is not None else os.environ.get("WOLFEDEN_THREAD_ID", "") or "").strip()

    tool_name = str(data.get("tool_name") or data.get("toolName") or "").strip()
    tool_input = data.get("tool_input") or data.get("toolInput") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    call_cwd = str(data.get("cwd") or os.getcwd() or root_cwd).strip()
    kind = classify_tool(tool_name)
    if kind is None:
        return 0

    extra_dirs = project.get("extra_dirs") if isinstance(project.get("extra_dirs"), list) else []
    write_roots = [root_cwd] + [
        e.get("path") for e in extra_dirs if isinstance(e, dict) and e.get("mode") == "rw" and e.get("path")
    ]
    read_roots = write_roots + [
        e.get("path") for e in extra_dirs if isinstance(e, dict) and e.get("mode") == "ro" and e.get("path")
    ]

    effective_kind = "write" if kind in ("write", "shell") else "read"
    violation = None  # ("write" | "read", str_target)
    for raw in _target_paths(kind, tool_input):
        resolved = _resolve(raw, call_cwd, root_cwd)
        if resolved is None:
            continue
        if is_exempt(resolved):
            continue
        allowed = read_roots if effective_kind == "read" else write_roots
        if any(_is_within_dir(resolved, root) for root in allowed):
            continue
        violation = (effective_kind, str(resolved))
        break

    if violation is None:
        return 0
    vkind, target = violation

    if vkind == "write":
        blocked = mode in ("write_fenced", "strict")
        audit_kind = "write_blocked" if blocked else "write_outside_fence"
        verb = "write"
    else:
        blocked = mode == "strict"
        audit_kind = "read_blocked" if blocked else "read_outside_fence"
        verb = "read"

    _audit(
        pdir,
        project_id,
        {
            "ts": "",
            "thread_id": thread_id,
            "tool": tool_name,
            "target_path": target,
            "kind": audit_kind,
            "mode": mode,
            "detail": "%s outside %s" % (verb, root_cwd),
        },
    )
    if not blocked:
        if vkind == "write":
            print(
                "Project fence warning (%s): write outside %s (%s)."
                % (name, root_cwd, target),
                file=sys.stderr,
            )
        return 0
    print(
        "Blocked by project fence (%s): %s outside %s (%s). Escalate to your Project Alpha."
        % (name, verb, root_cwd, target),
        file=sys.stderr,
    )
    return 2


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    return evaluate(data)


if __name__ == "__main__":
    sys.exit(main())
