#!/usr/bin/env python3
"""Cross-platform shell alias/function manager (stdlib only, UTF-8 no BOM, LF).

Backs the canonical ``/alias`` skill (``skills/alias/SKILL.md``) with safe,
deterministic, idempotent operations across:
- Windows: PowerShell 5.1 (``powershell``), PowerShell 7+ (``pwsh``), Git Bash (``bash``)
- macOS:   ``zsh`` (default), ``bash``, ``fish``
- Linux:   ``bash`` (default), ``zsh``, ``fish``

All profile writes use UTF-8 without BOM and LF line endings while preserving
every byte of surrounding user profile content verbatim.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

VALID_SHELLS = ("powershell", "pwsh", "bash", "zsh", "fish")
ALIAS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*\Z")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")

BLOCK_START = "# >>> wolfepack-aliases >>>"
BLOCK_END = "# <<< wolfepack-aliases <<<"
ENTRY_START_PREFIX = "# wolfepack-alias:start "
ENTRY_END_PREFIX = "# wolfepack-alias:end "
FISH_MANAGED_MARKER = "# wolfepack-alias: managed"

SHELL_BUILTINS: dict[str, frozenset[str]] = {
    "powershell": frozenset({
        "cd", "chdir", "ls", "dir", "cp", "copy", "mv", "move", "rm", "del",
        "erase", "rd", "rmdir", "md", "mkdir", "cat", "type", "gc", "gi", "gl",
        "gm", "gp", "sc", "ac", "ni", "ri", "mi", "ci", "si", "sl", "sp", "sv",
        "gv", "rv", "nv", "ft", "fl", "fw", "oh", "ogv", "oss", "echo", "write",
        "pwd", "cls", "clear", "exit", "history", "h", "kill", "ps", "sleep",
        "sort", "where", "select", "foreach", "man", "help", "prompt", "pushd",
        "popd", "curl", "wget", "set", "iex", "irm", "iwr", "diff", "compare",
        "tee", "measure", "group", "export", "import", "alias", "sal", "gal",
        "nal", "fc", "r",
    }),
    "bash": frozenset({
        "cd", "echo", "exit", "export", "unset", "alias", "unalias", "source",
        "eval", "exec", "set", "shift", "test", "true", "false", "pwd", "type",
        "command", "builtin", "hash", "help", "history", "jobs", "bg", "fg",
        "kill", "local", "read", "readonly", "return", "trap", "umask", "wait",
        "printf", "pushd", "popd", "dirs", "fc", "getopts", "let", "shopt",
        "typeset", "declare", "compgen", "complete", "disown", "enable", "ulimit",
        "times", "suspend", "logout", "mapfile", "readarray",
    }),
    "zsh": frozenset({
        "cd", "echo", "exit", "export", "unset", "alias", "unalias", "source",
        "eval", "exec", "set", "shift", "test", "true", "false", "pwd", "type",
        "command", "builtin", "hash", "history", "jobs", "bg", "fg", "kill",
        "local", "read", "readonly", "return", "trap", "umask", "wait", "printf",
        "pushd", "popd", "dirs", "fc", "getopts", "let", "typeset", "declare",
        "autoload", "emulate", "setopt", "unsetopt", "zparseopts", "rehash",
        "whence", "where", "which", "disown", "enable", "ulimit", "times",
        "suspend", "logout", "bindkey", "compdef", "compinit", "print",
    }),
    "fish": frozenset({
        "cd", "echo", "exit", "set", "set_color", "alias", "source", "eval",
        "exec", "test", "pwd", "type", "command", "builtin", "return", "read",
        "pushd", "popd", "dirs", "history", "jobs", "bg", "fg", "printf", "true",
        "false", "functions", "funcsave", "funced", "abbr", "bind", "complete",
        "contains", "count", "emit", "end", "begin", "if", "else", "switch",
        "case", "for", "while", "break", "continue", "math", "random", "realpath",
        "status", "string", "ulimit", "umask", "wait", "argparse", "block",
        "breakpoint", "disown", "fish_config", "help", "not", "or", "and",
        "prevd", "nextd", "dirh", "cdh", "open", "fish_prompt", "fish_title",
    }),
}
SHELL_BUILTINS["pwsh"] = SHELL_BUILTINS["powershell"]

EXT_INTERPRETERS: dict[str, str] = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
    ".ts": "npx tsx",
    ".ps1": "powershell",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "zsh",
    ".fish": "fish",
}

ENV_HINT_PATTERNS = (
    re.compile(r"""os\.environ(?:\.get)?\s*[\[\(]\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]"""),
    re.compile(r"""os\.getenv\s*\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]"""),
    re.compile(r"""process\.env\.([A-Za-z_][A-Za-z0-9_]*)"""),
    re.compile(r"""\$env:([A-Za-z_][A-Za-z0-9_]*)"""),
)
CWD_HINT_PATTERN = re.compile(r"""\b(os\.getcwd|Path\.cwd|os\.chdir|Set-Location|Push-Location|process\.cwd|REPO_DIR)\b""")
PORT_HINT_PATTERN = re.compile(r"""(?:--port\b[^\n]{0,40}\b(\d{2,5})\b|\bPORT\b\s*[:=]\s*(\d{2,5})\b|127\.0\.0\.1:(\d{2,5})|localhost:(\d{2,5}))""")


def _normalize_os(platform_name: str | None = None) -> str:
    raw = (platform_name if platform_name is not None else sys.platform).lower()
    if raw.startswith("win"):
        return "windows"
    if raw.startswith("darwin") or raw == "macos":
        return "macos"
    return "linux"


def _resolve_home(env: Mapping[str, str], os_name: str, home: Path | None = None) -> Path:
    if home is not None:
        return Path(home)
    if os_name == "windows":
        candidate = env.get("USERPROFILE") or env.get("HOME")
    else:
        candidate = env.get("HOME") or env.get("USERPROFILE")
    return Path(candidate) if candidate else Path.home()


def validate_alias_name(name: str) -> None:
    if not ALIAS_NAME_RE.match(name):
        raise ValueError(
            f"Invalid alias name {name!r}: must match {ALIAS_NAME_RE.pattern}"
        )


def parse_env_pairs(pairs: list[str] | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"Invalid --env value {item!r}: expected KEY=VAL")
        key, val = item.split("=", 1)
        if not ENV_KEY_RE.match(key):
            raise ValueError(f"Invalid environment variable name {key!r}")
        parsed[key] = val
    return parsed


def _single_line(value: str) -> str:
    return " ".join(value.replace("\x00", "").splitlines()).strip()


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _posix_quote(value: str) -> str:
    return shlex.quote(value)


def _fish_quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _default_python_cmd(os_name: str | None = None) -> str:
    norm = _normalize_os(os_name)
    if norm == "windows":
        return "python"
    return "python3"


def reload_command_for(
    shell: str,
    profile_path: Path | None = None,
    *,
    alias_name: str | None = None,
    is_default: bool = True,
) -> str:
    if shell in ("powershell", "pwsh"):
        if profile_path is not None and not is_default:
            return f". {_ps_quote(str(profile_path))}"
        return ". $PROFILE"
    if shell == "zsh":
        if profile_path is not None and not is_default:
            return f"source {_posix_quote(str(profile_path))}"
        return "source ~/.zshrc"
    if shell == "bash":
        if profile_path is not None and not is_default:
            return f"source {_posix_quote(str(profile_path))}"
        return "source ~/.bashrc"
    if shell == "fish":
        if alias_name:
            return f"exec fish  # or verify with: functions -q {alias_name}"
        return "exec fish"
    return ""


def _detect_active_shell(env: Mapping[str, str], os_name: str) -> str:
    shell_env = (env.get("SHELL") or "").lower()
    if "fish" in shell_env:
        return "fish"
    if "zsh" in shell_env:
        return "zsh"
    if "bash" in shell_env:
        return "bash"
    if os_name == "windows":
        ps_channel = (env.get("POWERSHELL_DISTRIBUTION_CHANNEL") or "").lower()
        ps_mod = (env.get("PSModulePath") or "").lower()
        if "pscore" in ps_channel or "powershell 7" in ps_channel or "\\powershell\\7" in ps_mod or "/powershell/7" in ps_mod:
            return "pwsh"
        return "powershell"
    if os_name == "macos":
        return "zsh"
    return "bash"


def detect_environment(
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Detect OS, active shell, and candidate profile paths without mutating anything."""
    actual_env = os.environ if env is None else env
    os_name = _normalize_os(platform_name)
    home_dir = _resolve_home(actual_env, os_name, home)
    xdg_config = Path(actual_env["XDG_CONFIG_HOME"]) if actual_env.get("XDG_CONFIG_HOME") else home_dir / ".config"
    active_shell = _detect_active_shell(actual_env, os_name)

    profiles: list[dict[str, Any]] = []
    if os_name == "windows":
        ps5_path = home_dir / "Documents" / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"
        ps7_path = home_dir / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1"
        bash_path = home_dir / ".bashrc"
        profiles.extend([
            {
                "shell": "powershell",
                "label": "PowerShell 5.1",
                "path": str(ps5_path),
                "exists": ps5_path.is_file(),
                "is_default": active_shell == "powershell",
                "reload_cmd": reload_command_for("powershell", ps5_path, is_default=True),
                "managed_dir": False,
            },
            {
                "shell": "pwsh",
                "label": "PowerShell 7+",
                "path": str(ps7_path),
                "exists": ps7_path.is_file(),
                "is_default": active_shell == "pwsh",
                "reload_cmd": reload_command_for("pwsh", ps7_path, is_default=True),
                "managed_dir": False,
            },
            {
                "shell": "bash",
                "label": "Git Bash",
                "path": str(bash_path),
                "exists": bash_path.is_file(),
                "is_default": active_shell == "bash",
                "reload_cmd": reload_command_for("bash", bash_path, is_default=True),
                "managed_dir": False,
            },
        ])
    elif os_name == "macos":
        zsh_path = home_dir / ".zshrc"
        bash_profile = home_dir / ".bash_profile"
        bashrc = home_dir / ".bashrc"
        bash_primary = bash_profile if bash_profile.is_file() or not bashrc.is_file() else bashrc
        fish_dir = xdg_config / "fish" / "functions"
        profiles.extend([
            {
                "shell": "zsh",
                "label": "zsh",
                "path": str(zsh_path),
                "exists": zsh_path.is_file(),
                "is_default": active_shell == "zsh",
                "reload_cmd": reload_command_for("zsh", zsh_path, is_default=True),
                "managed_dir": False,
            },
            {
                "shell": "bash",
                "label": "bash",
                "path": str(bash_primary),
                "exists": bash_primary.is_file(),
                "is_default": active_shell == "bash",
                "reload_cmd": f"source ~/{bash_primary.name}",
                "managed_dir": False,
                "alternate_paths": [str(p) for p in (bash_profile, bashrc) if p != bash_primary],
            },
            {
                "shell": "fish",
                "label": "fish",
                "path": str(fish_dir),
                "exists": fish_dir.is_dir(),
                "is_default": active_shell == "fish",
                "reload_cmd": reload_command_for("fish"),
                "managed_dir": True,
            },
        ])
    else:
        bashrc = home_dir / ".bashrc"
        zsh_path = home_dir / ".zshrc"
        fish_dir = xdg_config / "fish" / "functions"
        profiles.extend([
            {
                "shell": "bash",
                "label": "bash",
                "path": str(bashrc),
                "exists": bashrc.is_file(),
                "is_default": active_shell == "bash",
                "reload_cmd": reload_command_for("bash", bashrc, is_default=True),
                "managed_dir": False,
            },
            {
                "shell": "zsh",
                "label": "zsh",
                "path": str(zsh_path),
                "exists": zsh_path.is_file(),
                "is_default": active_shell == "zsh",
                "reload_cmd": reload_command_for("zsh", zsh_path, is_default=True),
                "managed_dir": False,
            },
            {
                "shell": "fish",
                "label": "fish",
                "path": str(fish_dir),
                "exists": fish_dir.is_dir(),
                "is_default": active_shell == "fish",
                "reload_cmd": reload_command_for("fish"),
                "managed_dir": True,
            },
        ])

    both_ps_exist = False
    if os_name == "windows":
        ps5_exists = any(p["shell"] == "powershell" and p["exists"] for p in profiles)
        ps7_exists = any(p["shell"] == "pwsh" and p["exists"] for p in profiles)
        both_ps_exist = ps5_exists and ps7_exists

    notes: list[str] = []
    if both_ps_exist:
        notes.append(
            "Both PowerShell 5.1 and PowerShell 7+ profiles exist; consider syncing the alias to both."
        )

    return {
        "os": os_name,
        "platform": platform_name if platform_name is not None else sys.platform,
        "home": str(home_dir),
        "active_shell": active_shell,
        "both_powershell_exist": both_ps_exist,
        "profiles": profiles,
        "notes": notes,
    }


def _resolve_target_shell_and_profile(
    *,
    shell: str | None = None,
    profile: str | Path | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[str, Path, bool]:
    info = detect_environment(platform_name=platform_name, env=env, home=home)
    chosen_shell = shell or info["active_shell"]
    if chosen_shell not in VALID_SHELLS:
        raise ValueError(f"Unsupported shell {chosen_shell!r}; choose from {', '.join(VALID_SHELLS)}")

    if profile is not None:
        return chosen_shell, Path(profile).expanduser(), False

    for entry in info["profiles"]:
        if entry["shell"] == chosen_shell:
            return chosen_shell, Path(entry["path"]), True
    raise ValueError(f"Could not determine default profile path for shell {chosen_shell!r}")


def _detect_interpreter(path: Path, text_head: str, os_name: str | None = None) -> str | None:
    ext = path.suffix.lower()
    if ext == ".py":
        return _default_python_cmd(os_name)
    if ext == ".ps1":
        return "pwsh" if (_normalize_os(os_name) != "windows" and shutil.which("pwsh")) else "powershell"
    if ext in EXT_INTERPRETERS:
        return EXT_INTERPRETERS[ext]

    if text_head.startswith("#!"):
        first_line = text_head.splitlines()[0][2:].strip()
        if "python" in first_line:
            return _default_python_cmd(os_name)
        if "node" in first_line:
            return "node"
        if "pwsh" in first_line:
            return "pwsh"
        if "bash" in first_line:
            return "bash"
        if "zsh" in first_line:
            return "zsh"
        if "fish" in first_line:
            return "fish"
        if first_line.endswith("/sh") or first_line.endswith(" sh"):
            return "sh"
        return first_line.split()[0] if first_line else None

    if os.access(path, os.X_OK) or ext in (".exe", ".cmd", ".bat"):
        return "executable"
    return None


def inspect_target(
    target: str,
    *,
    no_exec: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Inspect a script/executable target safely without mutating state."""
    path = Path(target).expanduser()
    exists = path.is_file()
    if not exists:
        return {
            "target": str(path),
            "exists": False,
            "error": f"Target file not found: {path}",
        }

    resolved = path.resolve()
    try:
        raw_head = resolved.read_bytes()[:16384]
        text_head = raw_head.decode("utf-8", errors="replace")
    except OSError as exc:
        return {
            "target": str(resolved),
            "exists": True,
            "error": f"Unable to read target: {exc}",
        }

    interpreter = _detect_interpreter(resolved, text_head)

    env_hints: set[str] = set()
    for pat in ENV_HINT_PATTERNS:
        for match in pat.findall(text_head):
            env_hints.add(match)

    cwd_hint = bool(CWD_HINT_PATTERN.search(text_head))
    port_hints: set[int] = set()
    for match in PORT_HINT_PATTERN.findall(text_head):
        for group in match:
            if group:
                port_num = int(group)
                if 1 <= port_num <= 65535:
                    port_hints.add(port_num)

    result: dict[str, Any] = {
        "target": str(resolved),
        "exists": True,
        "extension": resolved.suffix.lower(),
        "interpreter": interpreter,
        "cwd_hint": cwd_hint,
        "env_hints": sorted(env_hints)[:15],
        "port_hints": sorted(port_hints)[:10],
        "help_checked": False,
        "help_snippet": "",
        "help_exit_code": None,
        "help_error": None,
    }

    if not no_exec and interpreter is not None:
        cmd: list[str] | None = None
        if interpreter == "executable":
            cmd = [str(resolved), "--help"]
        elif interpreter in ("python", "python3"):
            cmd = [sys.executable, str(resolved), "--help"]
        elif interpreter == "powershell":
            exe = shutil.which("powershell") or shutil.which("pwsh")
            if exe:
                cmd = [exe, "-NoProfile", "-File", str(resolved), "-?"]
        elif interpreter == "pwsh":
            exe = shutil.which("pwsh") or shutil.which("powershell")
            if exe:
                cmd = [exe, "-NoProfile", "-File", str(resolved), "-?"]
        elif interpreter == "npx tsx":
            npx_exe = shutil.which("npx")
            if npx_exe:
                cmd = [npx_exe, "tsx", str(resolved), "--help"]
        else:
            exe = shutil.which(interpreter)
            if exe:
                cmd = [exe, str(resolved), "--help"]

        if cmd is not None:
            result["help_checked"] = True
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    stdin=subprocess.DEVNULL,
                    encoding="utf-8",
                    errors="replace",
                )
                result["help_exit_code"] = proc.returncode
                combined = (proc.stdout or proc.stderr or "").strip()
                lines = [ln for ln in combined.splitlines() if ln.strip()][:25]
                result["help_snippet"] = "\n".join(lines)[:2000]
            except subprocess.TimeoutExpired:
                result["help_error"] = f"--help timed out after {timeout}s"
            except OSError as exc:
                result["help_error"] = str(exc)

    return result


def _read_profile_text(path: Path) -> str:
    if not path.is_file():
        return ""
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8")


def _write_profile_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Guarantee UTF-8 without BOM and LF line endings on every OS.
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    path.write_bytes(normalized.encode("utf-8"))


def _fish_func_path(profile_path: Path, name: str) -> Path:
    if profile_path.suffix == ".fish":
        return profile_path
    return profile_path / f"{name}.fish"


def _parse_block_entries(block_body: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    lines = block_body.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(ENTRY_START_PREFIX):
            name = line[len(ENTRY_START_PREFIX):].strip()
            entry_lines = [line]
            meta: dict[str, str] = {}
            j = i + 1
            while j < len(lines):
                entry_lines.append(lines[j])
                cur = lines[j]
                if cur.startswith("# wolfepack-alias:target "):
                    meta["target"] = cur[len("# wolfepack-alias:target "):].strip()
                elif cur.startswith("# wolfepack-alias:command "):
                    meta["command"] = cur[len("# wolfepack-alias:command "):].strip()
                elif cur.startswith("# wolfepack-alias:description "):
                    meta["description"] = cur[len("# wolfepack-alias:description "):].strip()
                elif cur.startswith("# wolfepack-alias:cwd "):
                    meta["cwd"] = cur[len("# wolfepack-alias:cwd "):].strip()
                elif cur.startswith(ENTRY_END_PREFIX):
                    break
                j += 1
            entries.append({
                "name": name,
                "raw": "\n".join(entry_lines),
                "target": meta.get("target"),
                "command": meta.get("command"),
                "description": meta.get("description", ""),
                "cwd": meta.get("cwd"),
            })
            i = j + 1
        else:
            i += 1
    return entries


def _split_managed_block(content: str) -> tuple[str, str | None, str]:
    start_idx = content.find(BLOCK_START)
    if start_idx == -1:
        return content, None, ""
    end_idx = content.find(BLOCK_END, start_idx + len(BLOCK_START))
    if end_idx == -1:
        return content, None, ""
    body_start = start_idx + len(BLOCK_START)
    if body_start < len(content) and content[body_start] == "\n":
        body_start += 1
    elif body_start + 1 < len(content) and content[body_start:body_start + 2] == "\r\n":
        body_start += 2
    after_end = end_idx + len(BLOCK_END)
    if after_end < len(content) and content[after_end] == "\n":
        after_end += 1
    elif after_end + 1 < len(content) and content[after_end:after_end + 2] == "\r\n":
        after_end += 2
    prefix = content[:start_idx]
    body = content[body_start:end_idx]
    suffix = content[after_end:]
    return prefix, body, suffix


def _format_managed_block(entries: list[dict[str, Any]]) -> str:
    joined = "\n\n".join(e["raw"].strip("\n") for e in entries)
    return f"{BLOCK_START}\n{joined}\n{BLOCK_END}\n"


def _reassemble_profile(prefix: str, entries: list[dict[str, Any]], suffix: str) -> str:
    if not entries:
        if not prefix and not suffix:
            return ""
        if not suffix:
            # Strip only the blank separator line we inserted before BLOCK_START.
            if prefix.endswith("\n\n"):
                return prefix[:-1]
            return prefix
        if not prefix:
            return suffix.lstrip("\n")
        if prefix.endswith("\n\n") and suffix.startswith("\n"):
            return prefix[:-1] + suffix.lstrip("\n")
        return prefix + suffix

    block = _format_managed_block(entries)
    if not prefix:
        return block + suffix
    if prefix.endswith("\n\n") or prefix.endswith("\r\n\r\n"):
        return prefix + block + suffix
    if prefix.endswith("\n") or prefix.endswith("\r\n"):
        return prefix + "\n" + block + suffix
    return prefix + "\n\n" + block + suffix


def _parse_fish_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    text = _read_profile_text(path)
    if FISH_MANAGED_MARKER not in text:
        return None
    meta: dict[str, str] = {}
    name = path.stem
    for line in text.splitlines():
        if line.startswith("# wolfepack-alias:name "):
            name = line[len("# wolfepack-alias:name "):].strip()
        elif line.startswith("# wolfepack-alias:target "):
            meta["target"] = line[len("# wolfepack-alias:target "):].strip()
        elif line.startswith("# wolfepack-alias:command "):
            meta["command"] = line[len("# wolfepack-alias:command "):].strip()
        elif line.startswith("# wolfepack-alias:description "):
            meta["description"] = line[len("# wolfepack-alias:description "):].strip()
        elif line.startswith("# wolfepack-alias:cwd "):
            meta["cwd"] = line[len("# wolfepack-alias:cwd "):].strip()
    return {
        "name": name,
        "shell": "fish",
        "profile": str(path),
        "target": meta.get("target"),
        "command": meta.get("command"),
        "description": meta.get("description", ""),
        "cwd": meta.get("cwd"),
    }


def list_aliases(
    *,
    shell: str | None = None,
    profile: str | Path | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    chosen_shell, profile_path, is_default = _resolve_target_shell_and_profile(
        shell=shell, profile=profile, platform_name=platform_name, env=env, home=home
    )
    aliases: list[dict[str, Any]] = []
    if chosen_shell == "fish":
        if profile_path.is_file():
            entry = _parse_fish_file(profile_path)
            if entry:
                aliases.append(entry)
        elif profile_path.is_dir():
            for fp in sorted(profile_path.glob("*.fish")):
                entry = _parse_fish_file(fp)
                if entry:
                    aliases.append(entry)
    else:
        content = _read_profile_text(profile_path)
        _, body, _ = _split_managed_block(content)
        if body is not None:
            for e in _parse_block_entries(body):
                aliases.append({
                    "name": e["name"],
                    "shell": chosen_shell,
                    "profile": str(profile_path),
                    "target": e["target"],
                    "command": e["command"],
                    "description": e["description"],
                    "cwd": e["cwd"],
                })

    return {
        "shell": chosen_shell,
        "profile": str(profile_path),
        "reload_cmd": reload_command_for(chosen_shell, profile_path, is_default=is_default),
        "count": len(aliases),
        "aliases": aliases,
    }


def _has_unmanaged_definition(content: str, name: str, shell: str) -> bool:
    if shell in ("powershell", "pwsh"):
        prefix, _, suffix = _split_managed_block(content)
        outside = prefix + "\n" + suffix
        esc = re.escape(name)
        patterns = (
            re.compile(rf"(?im)^\s*function\s+{esc}\b"),
            re.compile(rf"(?im)^\s*Set-Alias\s+(?:-Name\s+)?['\"]?{esc}['\"]?\b"),
        )
        return any(p.search(outside) for p in patterns)
    if shell in ("bash", "zsh"):
        prefix, _, suffix = _split_managed_block(content)
        outside = prefix + "\n" + suffix
        esc = re.escape(name)
        patterns = (
            re.compile(rf"(?m)^\s*(?:function\s+)?{esc}\s*\(\s*\)"),
            re.compile(rf"(?m)^\s*alias\s+{esc}="),
        )
        return any(p.search(outside) for p in patterns)
    return False


def check_name(
    name: str,
    *,
    shell: str | None = None,
    profile: str | Path | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    validate_alias_name(name)
    chosen_shell, profile_path, _ = _resolve_target_shell_and_profile(
        shell=shell, profile=profile, platform_name=platform_name, env=env, home=home
    )

    builtins_set = SHELL_BUILTINS[chosen_shell]
    is_builtin = (name.lower() in builtins_set) if chosen_shell in ("powershell", "pwsh") else (name in builtins_set)
    path_env = env.get("PATH") if env is not None else None
    which_path = shutil.which(name, path=path_env) if env is not None else shutil.which(name)

    has_managed = False
    has_unmanaged = False
    if chosen_shell == "fish":
        fp = _fish_func_path(profile_path, name)
        if fp.is_file():
            text = _read_profile_text(fp)
            if FISH_MANAGED_MARKER in text:
                has_managed = True
            else:
                has_unmanaged = True
    else:
        content = _read_profile_text(profile_path)
        _, body, _ = _split_managed_block(content)
        if body is not None:
            has_managed = any(e["name"] == name for e in _parse_block_entries(body))
        has_unmanaged = _has_unmanaged_definition(content, name, chosen_shell)

    warnings: list[str] = []
    if is_builtin:
        warnings.append(f"{name!r} collides with a {chosen_shell} builtin or standard alias.")
    if which_path:
        warnings.append(f"{name!r} collides with existing executable on PATH: {which_path}")
    if has_managed:
        warnings.append(f"{name!r} already exists in the managed alias store; use 'update' or '--force'.")
    if has_unmanaged:
        warnings.append(f"{name!r} already has an unmanaged definition in {profile_path}.")

    return {
        "name": name,
        "shell": chosen_shell,
        "profile": str(profile_path),
        "has_builtin_collision": is_builtin,
        "which_path": which_path,
        "has_which_collision": bool(which_path),
        "has_managed_entry": has_managed,
        "has_unmanaged_entry": has_unmanaged,
        "has_collision": is_builtin or bool(which_path) or has_managed or has_unmanaged,
        "warnings": warnings,
    }


def _build_invocation(
    shell: str,
    *,
    script: str | None = None,
    command: str | None = None,
    interpreter: str | None = None,
) -> tuple[str, str | None, str | None]:
    if bool(script) == bool(command):
        raise ValueError("Specify exactly one of --script or --command")

    if command is not None:
        if shell in ("powershell", "pwsh"):
            return f"{command} @args", None, command
        if shell == "fish":
            return f"{command} $argv", None, command
        return f'{command} "$@"', None, command

    assert script is not None
    script_path = Path(script).expanduser()
    resolved = script_path.resolve() if script_path.exists() else script_path
    resolved_str = str(resolved)
    if interpreter is None:
        text_head = ""
        if resolved.is_file():
            try:
                text_head = resolved.read_bytes()[:4096].decode("utf-8", errors="replace")
            except OSError:
                text_head = ""
        interpreter = _detect_interpreter(resolved, text_head, os_name="windows" if shell in ("powershell", "pwsh") else None)

    if shell in ("powershell", "pwsh"):
        q_script = _ps_quote(resolved_str)
        if interpreter in (None, "executable"):
            return f"& {q_script} @args", resolved_str, None
        if interpreter in ("powershell", "pwsh"):
            return f"& {q_script} @args", resolved_str, None
        interp_parts = interpreter.split()
        if len(interp_parts) == 1 and "/" not in interpreter and "\\" not in interpreter:
            return f"{interpreter} {q_script} @args", resolved_str, None
        return f"{interpreter} {q_script} @args", resolved_str, None

    if shell == "fish":
        q_script = _fish_quote(resolved_str)
        if interpreter in (None, "executable"):
            return f"{q_script} $argv", resolved_str, None
        return f"{interpreter} {q_script} $argv", resolved_str, None

    # bash / zsh
    q_script = _posix_quote(resolved_str)
    if interpreter in (None, "executable"):
        return f'{q_script} "$@"', resolved_str, None
    return f'{interpreter} {q_script} "$@"', resolved_str, None


def render_alias_entry(
    name: str,
    shell: str,
    *,
    script: str | None = None,
    command: str | None = None,
    cwd: str | None = None,
    env_vars: Mapping[str, str] | None = None,
    description: str = "",
    interpreter: str | None = None,
) -> str:
    """Render a single managed function entry for the target shell."""
    validate_alias_name(name)
    if shell not in VALID_SHELLS:
        raise ValueError(f"Unsupported shell {shell!r}")

    env_map = dict(env_vars or {})
    for k in env_map:
        if not ENV_KEY_RE.match(k):
            raise ValueError(f"Invalid environment variable name {k!r}")

    if script is not None and "\x00" in script:
        raise ValueError("Invalid --script path: embedded null byte not allowed")
    if cwd is not None and "\x00" in cwd:
        raise ValueError("Invalid --cwd path: embedded null byte not allowed")

    invocation, target_str, cmd_str = _build_invocation(
        shell, script=script, command=command, interpreter=interpreter
    )
    clean_target = _single_line(target_str) if target_str else None
    clean_cmd = _single_line(cmd_str) if cmd_str else None
    clean_cwd = _single_line(cwd) if cwd else None
    clean_desc = _single_line(description)

    if shell == "fish":
        lines = [FISH_MANAGED_MARKER, f"# wolfepack-alias:name {name}"]
        if clean_target:
            lines.append(f"# wolfepack-alias:target {clean_target}")
        if clean_cmd:
            lines.append(f"# wolfepack-alias:command {clean_cmd}")
        if clean_cwd:
            lines.append(f"# wolfepack-alias:cwd {clean_cwd}")
        if clean_desc:
            lines.append(f"# wolfepack-alias:description {clean_desc}")
            lines.append(f"function {name} --description {_fish_quote(clean_desc)}")
        else:
            lines.append(f"function {name}")
        for k, v in env_map.items():
            lines.append(f"    set -lx {k} {_fish_quote(v)}")
        if cwd:
            lines.append("    set -l __wp_prev_dir (pwd)")
            lines.append(f"    cd {_fish_quote(cwd)}; or return $status")
            lines.append(f"    {invocation}")
            lines.append("    set -l __wp_status $status")
            lines.append("    cd $__wp_prev_dir")
            lines.append("    return $__wp_status")
        else:
            lines.append(f"    {invocation}")
        lines.append("end")
        return "\n".join(lines) + "\n"

    # Managed block header comments (PowerShell / bash / zsh)
    lines = [f"{ENTRY_START_PREFIX}{name}"]
    if clean_target:
        lines.append(f"# wolfepack-alias:target {clean_target}")
    if clean_cmd:
        lines.append(f"# wolfepack-alias:command {clean_cmd}")
    if clean_cwd:
        lines.append(f"# wolfepack-alias:cwd {clean_cwd}")
    if clean_desc:
        lines.append(f"# wolfepack-alias:description {clean_desc}")

    if shell in ("powershell", "pwsh"):
        lines.append(f"function {name} {{")
        if clean_desc:
            lines.append(f"    # {clean_desc}")
        if env_map or cwd:
            for k in env_map:
                lines.append(f"    $__wp_prev_{k} = $env:{k}")
            for k, v in env_map.items():
                lines.append(f"    $env:{k} = {_ps_quote(v)}")
            if cwd:
                lines.append("    $__wp_pushed = $false")
            lines.append("    try {")
            if cwd:
                lines.append(f"        Push-Location {_ps_quote(cwd)} -ErrorAction Stop")
                lines.append("        $__wp_pushed = $true")
            lines.append(f"        {invocation}")
            lines.append("    } finally {")
            if cwd:
                lines.append("        if ($__wp_pushed) { Pop-Location }")
            for k in env_map:
                lines.append(
                    f"        if ($null -eq $__wp_prev_{k}) {{ Remove-Item Env:{k} -ErrorAction SilentlyContinue }} "
                    f"else {{ $env:{k} = $__wp_prev_{k} }}"
                )
            lines.append("    }")
        else:
            lines.append(f"    {invocation}")
        lines.append("}")
    else:
        # bash / zsh
        lines.append(f"{name}() {{")
        if clean_desc:
            lines.append(f"    # {clean_desc}")
        if env_map or cwd:
            lines.append("    (")
            if cwd:
                lines.append(f"        cd {_posix_quote(cwd)} || exit $?")
            env_prefix = " ".join(f"{k}={_posix_quote(v)}" for k, v in env_map.items())
            if env_prefix:
                lines.append(f"        {env_prefix} {invocation}")
            else:
                lines.append(f"        {invocation}")
            lines.append("    )")
        else:
            lines.append(f"    {invocation}")
        lines.append("}")

    lines.append(f"{ENTRY_END_PREFIX}{name}")
    return "\n".join(lines)


def upsert_alias(
    name: str,
    *,
    shell: str | None = None,
    profile: str | Path | None = None,
    script: str | None = None,
    command: str | None = None,
    cwd: str | None = None,
    env_vars: Mapping[str, str] | None = None,
    description: str = "",
    force: bool = False,
    is_update: bool = False,
    upsert: bool = False,
    dry_run: bool = False,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    validate_alias_name(name)
    chosen_shell, profile_path, is_default = _resolve_target_shell_and_profile(
        shell=shell, profile=profile, platform_name=platform_name, env=env, home=home
    )
    collision = check_name(
        name, shell=chosen_shell, profile=profile_path, platform_name=platform_name, env=env, home=home
    )

    if is_update:
        if not collision["has_managed_entry"]:
            if not upsert:
                return {
                    "ok": False,
                    "action": "update",
                    "name": name,
                    "shell": chosen_shell,
                    "profile": str(profile_path),
                    "error": f"Managed alias {name!r} not found in {profile_path}. Use 'add' or '--upsert'.",
                }
            if collision["has_collision"] and not force:
                return {
                    "ok": False,
                    "action": "update",
                    "name": name,
                    "shell": chosen_shell,
                    "profile": str(profile_path),
                    "warnings": collision["warnings"],
                    "error": "; ".join(collision["warnings"]),
                }
    else:
        if collision["has_collision"] and not force:
            return {
                "ok": False,
                "action": "add",
                "name": name,
                "shell": chosen_shell,
                "profile": str(profile_path),
                "warnings": collision["warnings"],
                "error": "; ".join(collision["warnings"]),
            }

    snippet = render_alias_entry(
        name,
        chosen_shell,
        script=script,
        command=command,
        cwd=cwd,
        env_vars=env_vars,
        description=description,
    )

    target_file = _fish_func_path(profile_path, name) if chosen_shell == "fish" else profile_path
    action = "updated" if collision["has_managed_entry"] else "added"

    if not dry_run:
        if chosen_shell == "fish":
            _write_profile_text(target_file, snippet)
        else:
            existing = _read_profile_text(profile_path)
            prefix, body, suffix = _split_managed_block(existing)
            entries = _parse_block_entries(body) if body is not None else []
            new_entry = {"name": name, "raw": snippet}
            replaced = False
            for idx, entry in enumerate(entries):
                if entry["name"] == name:
                    entries[idx] = new_entry
                    replaced = True
                    break
            if not replaced:
                entries.append(new_entry)
            updated_text = _reassemble_profile(prefix, entries, suffix)
            _write_profile_text(profile_path, updated_text)

    return {
        "ok": True,
        "action": action,
        "dry_run": dry_run,
        "name": name,
        "shell": chosen_shell,
        "profile": str(target_file),
        "snippet": snippet,
        "warnings": collision["warnings"],
        "reload_cmd": reload_command_for(
            chosen_shell,
            profile_path,
            alias_name=name,
            is_default=is_default,
        ),
    }


def remove_alias(
    name: str,
    *,
    shell: str | None = None,
    profile: str | Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    validate_alias_name(name)
    chosen_shell, profile_path, is_default = _resolve_target_shell_and_profile(
        shell=shell, profile=profile, platform_name=platform_name, env=env, home=home
    )

    if chosen_shell == "fish":
        target_file = _fish_func_path(profile_path, name)
        if not target_file.is_file():
            return {
                "ok": False,
                "action": "remove",
                "name": name,
                "shell": chosen_shell,
                "profile": str(target_file),
                "error": f"Managed fish function {name!r} not found at {target_file}.",
            }
        text = _read_profile_text(target_file)
        if FISH_MANAGED_MARKER not in text and not force:
            return {
                "ok": False,
                "action": "remove",
                "name": name,
                "shell": chosen_shell,
                "profile": str(target_file),
                "error": f"{target_file} is not marked as managed; pass --force to delete.",
            }
        if not dry_run:
            target_file.unlink()
        return {
            "ok": True,
            "action": "removed",
            "dry_run": dry_run,
            "name": name,
            "shell": chosen_shell,
            "profile": str(target_file),
            "block_removed": True,
            "reload_cmd": reload_command_for(chosen_shell, profile_path, alias_name=name, is_default=is_default),
        }

    existing = _read_profile_text(profile_path)
    prefix, body, suffix = _split_managed_block(existing)
    if body is None:
        return {
            "ok": False,
            "action": "remove",
            "name": name,
            "shell": chosen_shell,
            "profile": str(profile_path),
            "error": f"No managed alias block found in {profile_path}.",
        }
    entries = _parse_block_entries(body)
    remaining = [e for e in entries if e["name"] != name]
    if len(remaining) == len(entries):
        return {
            "ok": False,
            "action": "remove",
            "name": name,
            "shell": chosen_shell,
            "profile": str(profile_path),
            "error": f"Managed alias {name!r} not found in {profile_path}.",
        }

    block_removed = len(remaining) == 0
    if not dry_run:
        updated_text = _reassemble_profile(prefix, remaining, suffix)
        _write_profile_text(profile_path, updated_text)

    return {
        "ok": True,
        "action": "removed",
        "dry_run": dry_run,
        "name": name,
        "shell": chosen_shell,
        "profile": str(profile_path),
        "remaining_count": len(remaining),
        "block_removed": block_removed,
        "reload_cmd": reload_command_for(chosen_shell, profile_path, alias_name=name, is_default=is_default),
    }


def _emit(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
        return
    if "error" in data and not data.get("ok", True):
        print(f"ERROR: {data['error']}", file=sys.stderr)
        return
    if "profiles" in data:
        print(f"OS: {data['os']} | Active shell: {data['active_shell']}")
        for p in data["profiles"]:
            mark = "exists" if p["exists"] else "missing"
            default_tag = " (default)" if p["is_default"] else ""
            print(f"  - {p['label']} [{p['shell']}]{default_tag}: {p['path']} ({mark})")
        for note in data.get("notes", []):
            print(f"Note: {note}")
        return
    if "aliases" in data:
        print(f"Managed aliases in {data['profile']} ({data['shell']}): {data['count']}")
        for a in data["aliases"]:
            desc = f" — {a['description']}" if a.get("description") else ""
            src = a.get("target") or a.get("command") or ""
            print(f"  - {a['name']}: {src}{desc}")
        return
    if "has_collision" in data:
        status = "COLLISION" if data["has_collision"] else "OK"
        print(f"{status}: {data['name']} ({data['shell']})")
        for w in data.get("warnings", []):
            print(f"  - {w}")
        return
    if "exists" in data:
        if not data["exists"]:
            print(f"MISSING: {data['target']}")
            return
        print(f"Target: {data['target']}")
        print(f"Interpreter: {data.get('interpreter')}")
        if data.get("cwd_hint"):
            print("Hint: script appears to inspect/change cwd")
        if data.get("env_hints"):
            print(f"Env hints: {', '.join(data['env_hints'])}")
        if data.get("port_hints"):
            print(f"Port hints: {', '.join(str(p) for p in data['port_hints'])}")
        if data.get("help_snippet"):
            print("--- --help ---")
            print(data["help_snippet"])
        return
    action = data.get("action", "ok")
    dry = " (dry-run)" if data.get("dry_run") else ""
    print(f"{action.upper()}{dry}: {data.get('name')} -> {data.get('profile')}")
    if data.get("reload_cmd"):
        print(f"Reload: {data['reload_cmd']}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cross-platform shell alias/function manager for WolfePack /alias skill."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_detect = sub.add_parser("detect", help="Detect OS, active shell, and profile paths.")
    p_detect.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_inspect = sub.add_parser("inspect", help="Inspect a target script or executable.")
    p_inspect.add_argument("target", help="Path to target script or executable.")
    p_inspect.add_argument("--no-exec", action="store_true", help="Do not run --help probe.")
    p_inspect.add_argument("--timeout", type=float, default=5.0, help="Timeout for --help probe.")
    p_inspect.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_check = sub.add_parser("check", help="Check alias name for collisions.")
    p_check.add_argument("name", help="Candidate alias/function name.")
    p_check.add_argument("--shell", choices=VALID_SHELLS)
    p_check.add_argument("--profile")
    p_check.add_argument("--json", action="store_true", help="Emit JSON output.")

    def _add_write_args(p: argparse.ArgumentParser, *, is_update: bool) -> None:
        p.add_argument("name", help="Alias/function name.")
        src = p.add_mutually_exclusive_group(required=True)
        src.add_argument("--script", help="Path to script to wrap.")
        src.add_argument("--command", help="Command string to wrap.")
        p.add_argument("--shell", choices=VALID_SHELLS)
        p.add_argument("--profile")
        p.add_argument("--cwd", help="Working directory to run inside.")
        p.add_argument("--env", action="append", default=[], metavar="KEY=VAL", help="Scoped environment variable.")
        p.add_argument("--description", default="", help="Short description comment.")
        if is_update:
            p.add_argument("--upsert", action="store_true", help="Create if not already present.")
        p.add_argument("--force", action="store_true", help="Overwrite existing alias or ignore collisions.")
        p.add_argument("--dry-run", action="store_true", help="Preview changes without writing files.")
        p.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_add = sub.add_parser("add", help="Add a managed shell alias/function.")
    _add_write_args(p_add, is_update=False)

    p_update = sub.add_parser("update", help="Update an existing managed shell alias/function.")
    _add_write_args(p_update, is_update=True)

    p_list = sub.add_parser("list", help="List managed shell aliases/functions.")
    p_list.add_argument("--shell", choices=VALID_SHELLS)
    p_list.add_argument("--profile")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_remove = sub.add_parser("remove", help="Remove a managed shell alias/function.")
    p_remove.add_argument("name", help="Managed alias/function name to remove.")
    p_remove.add_argument("--shell", choices=VALID_SHELLS)
    p_remove.add_argument("--profile")
    p_remove.add_argument("--force", action="store_true", help="Remove unmanaged fish file if requested.")
    p_remove.add_argument("--dry-run", action="store_true", help="Preview removal without writing files.")
    p_remove.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "detect":
            data = detect_environment()
            _emit(data, args.json)
            return 0
        if args.subcommand == "inspect":
            data = inspect_target(args.target, no_exec=args.no_exec, timeout=args.timeout)
            _emit(data, args.json)
            return 0 if data.get("exists") else 1
        if args.subcommand == "check":
            data = check_name(args.name, shell=args.shell, profile=args.profile)
            _emit(data, args.json)
            return 0
        if args.subcommand == "list":
            data = list_aliases(shell=args.shell, profile=args.profile)
            _emit(data, args.json)
            return 0
        if args.subcommand == "add":
            env_vars = parse_env_pairs(args.env)
            data = upsert_alias(
                args.name,
                shell=args.shell,
                profile=args.profile,
                script=args.script,
                command=args.command,
                cwd=args.cwd,
                env_vars=env_vars,
                description=args.description,
                force=args.force,
                is_update=False,
                dry_run=args.dry_run,
            )
            _emit(data, args.json)
            return 0 if data.get("ok") else 1
        if args.subcommand == "update":
            env_vars = parse_env_pairs(args.env)
            data = upsert_alias(
                args.name,
                shell=args.shell,
                profile=args.profile,
                script=args.script,
                command=args.command,
                cwd=args.cwd,
                env_vars=env_vars,
                description=args.description,
                force=args.force,
                is_update=True,
                upsert=args.upsert,
                dry_run=args.dry_run,
            )
            _emit(data, args.json)
            return 0 if data.get("ok") else 1
        if args.subcommand == "remove":
            data = remove_alias(
                args.name,
                shell=args.shell,
                profile=args.profile,
                force=args.force,
                dry_run=args.dry_run,
            )
            _emit(data, args.json)
            return 0 if data.get("ok") else 1
    except ValueError as exc:
        err = {"ok": False, "error": str(exc)}
        _emit(err, getattr(args, "json", False))
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
