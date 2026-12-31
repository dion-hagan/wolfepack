#!/usr/bin/env python3
"""Interactive Day-0 First-Run New-User Sandbox for WolfeDen (wp-kzl.10).

Launches an isolated WolfeDen instance in Browser mode (default) or Electron
Desktop mode (--desktop) with ZERO reads or writes to live ~/.wolfepack,
~/.claude, ~/.gemini, ~/.codex, packages/packrun/runs/, or live Den :4100.

Stdlib-only and cross-platform (Windows, macOS, Linux).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from typing import Any, Mapping

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4199
LIVE_DEN_PORT = 4100
DEFAULT_TIMEOUT = 30.0
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

STRIP_ENV_VARS: tuple[str, ...] = (
    "WOLFEDEN_THREAD_ID",
    "WOLFEDEN_THREAD_TOKEN",
    "WOLFEDEN_PROJECT_ID",
    "WOLFEDEN_TIER",
    "WOLFEDEN_SCOPE",
    "WOLFEDEN_ALPHA_HANDLE",
)

# Live path-override variables stripped so caller shell state cannot escape
# the isolated sandbox root.
STRIP_PATH_OVERRIDE_VARS: tuple[str, ...] = (
    "WOLFE_PACK_RUNS_DIR",
    "WOLFEPACK_PACKRUN_RUNS_DIR",
    "WOLFEPACK_ONBOARDING_STATE_PATH",
    "WOLFEPACK_PROJECTS_DIR",
    "WOLFEPACK_DEN_LEAD_PATH",
    "WOLFEPACK_EXTRA_PROJECTS_DIR",
    "WOLFEPACK_RECALL_DB",
    "WOLFEPACK_BRIDGE_LOG",
    "WOLFEPACK_LAN_TOKEN_PATH",
    "WOLFEPACK_LAN_DEVICES_PATH",
    "WOLFEPACK_CONFIG_PATH",
    "GEMINI_CONFIG_DIR",
)


def _pick_free_port(host: str = DEFAULT_HOST) -> int:
    """Bind an ephemeral loopback port that is guaranteed != LIVE_DEN_PORT."""
    for _ in range(16):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, 0))
            port = int(sock.getsockname()[1])
        if port != LIVE_DEN_PORT and port > 0:
            return port
    raise RuntimeError(f"Could not allocate a free loopback port on {host}.")


def _is_port_available(port: int, host: str = DEFAULT_HOST) -> bool:
    """Return True if nothing is listening on (host, port) and bind succeeds."""
    try:
        with socket.create_connection((host, port), timeout=0.2):
            return False
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, port))
        return True
    except OSError:
        return False


def resolve_sandbox_port(requested_port: int, *, host: str = DEFAULT_HOST) -> int:
    """Resolve the loopback port for the sandbox, hard-refusing live Den :4100."""
    port = int(requested_port)
    if port == LIVE_DEN_PORT:
        raise ValueError(
            f"Refusing to run first-run sandbox on live WolfeDen port {LIVE_DEN_PORT}. "
            f"Use --port {DEFAULT_PORT} (default) or --port 0 for auto-pick."
        )
    if port < 0 or port > 65535:
        raise ValueError(f"Invalid port {port}: must be 0 or 1..65535 (excluding {LIVE_DEN_PORT}).")
    if port == 0:
        return _pick_free_port(host)
    if _is_port_available(port, host):
        return port
    return _pick_free_port(host)


def prepare_sandbox_tree(sandbox_root: pathlib.Path) -> dict[str, pathlib.Path]:
    """Create the isolated directory tree inside sandbox_root and return its paths."""
    root = pathlib.Path(sandbox_root).expanduser().resolve()
    home = root / "home"
    paths = {
        "root": root,
        "home": home,
        "wolfepack": home / ".wolfepack",
        "claude": home / ".claude",
        "gemini": home / ".gemini",
        "codex": home / ".codex",
        "appdata": root / "appdata" / "Roaming",
        "localappdata": root / "appdata" / "Local",
        "xdg_config": root / "xdg" / "config",
        "xdg_data": root / "xdg" / "data",
        "runs": root / "runs",
        "electron_userdata": root / "electron-userdata",
        "workspace": root / "workspace",
    }
    for dir_path in paths.values():
        dir_path.mkdir(parents=True, exist_ok=True)
    return paths


def build_sandbox_env(
    sandbox_root: pathlib.Path,
    port: int,
    *,
    base_env: Mapping[str, str] | None = None,
    host: str = DEFAULT_HOST,
) -> dict[str, str]:
    """Build an isolated subprocess environment pointing all state into sandbox_root."""
    port_int = int(port)
    if port_int == LIVE_DEN_PORT:
        raise ValueError(f"Refusing to build sandbox env for live WolfeDen port {LIVE_DEN_PORT}.")
    if port_int < 1 or port_int > 65535:
        raise ValueError(f"Invalid resolved sandbox port: {port_int}.")

    tree = prepare_sandbox_tree(sandbox_root)
    env = dict(os.environ if base_env is None else base_env)

    for key in STRIP_ENV_VARS:
        env.pop(key, None)
    for key in STRIP_PATH_OVERRIDE_VARS:
        env.pop(key, None)

    home_str = str(tree["home"])
    drive, tail = os.path.splitdrive(home_str)

    env["HOME"] = home_str
    env["USERPROFILE"] = home_str
    if drive:
        env["HOMEDRIVE"] = drive
        env["HOMEPATH"] = tail or "\\"
    else:
        env["HOMEDRIVE"] = ""
        env["HOMEPATH"] = home_str

    env["APPDATA"] = str(tree["appdata"])
    env["LOCALAPPDATA"] = str(tree["localappdata"])
    env["XDG_CONFIG_HOME"] = str(tree["xdg_config"])
    env["XDG_DATA_HOME"] = str(tree["xdg_data"])
    env["CLAUDE_HOME"] = str(tree["claude"])
    env["CODEX_HOME"] = str(tree["codex"])
    env["WOLFEPACK_HOME"] = str(tree["wolfepack"])
    env["WOLFEDEN_RUNS_DIR"] = str(tree["runs"])
    env["WOLFEDEN_HOST"] = host
    env["WOLFEDEN_PORT"] = str(port_int)
    env["WOLFEDEN_SANDBOX"] = "1"
    env["WOLFEDEN_ELECTRON_USER_DATA"] = str(tree["electron_userdata"])
    env["WOLFEDEN_NO_PROXY"] = "1"
    return env


def resolve_desktop_launch_cmd(
    repo_root: pathlib.Path,
    *,
    desktop_exe: str = "",
) -> list[str]:
    """Resolve the Electron desktop launch command for --desktop mode.

    Precedence:
    1. Explicit --desktop-exe override.
    2. Packaged binary (packages/desktop/dist/win-unpacked/WolfeDen.exe, mac/linux equivalents).
    3. Local Electron binary (packages/desktop/node_modules/.bin/electron[.cmd]).
    """
    desktop_dir = pathlib.Path(repo_root).resolve() / "packages" / "desktop"

    if desktop_exe.strip():
        candidate = pathlib.Path(desktop_exe.strip()).expanduser().resolve()
        if not candidate.is_file():
            raise FileNotFoundError(f"Desktop executable not found: {candidate}")
        if candidate.name.lower() in ("electron", "electron.cmd", "electron.exe"):
            return [str(candidate), str(desktop_dir)]
        return [str(candidate)]

    packaged_candidates = [
        desktop_dir / "dist" / "win-unpacked" / "WolfeDen.exe",
        desktop_dir / "dist" / "mac" / "WolfeDen.app" / "Contents" / "MacOS" / "WolfeDen",
        desktop_dir / "dist" / "mac-arm64" / "WolfeDen.app" / "Contents" / "MacOS" / "WolfeDen",
        desktop_dir / "dist" / "linux-unpacked" / "wolfeden",
        desktop_dir / "dist" / "linux-unpacked" / "WolfeDen",
    ]
    for candidate in packaged_candidates:
        if candidate.is_file():
            return [str(candidate)]

    electron_candidates = (
        [
            desktop_dir / "node_modules" / ".bin" / "electron.cmd",
            desktop_dir / "node_modules" / ".bin" / "electron",
        ]
        if os.name == "nt"
        else [
            desktop_dir / "node_modules" / ".bin" / "electron",
            desktop_dir / "node_modules" / ".bin" / "electron.cmd",
        ]
    )
    for candidate in electron_candidates:
        if candidate.is_file():
            return [str(candidate), str(desktop_dir)]

    raise FileNotFoundError(
        "No WolfeDen desktop executable or local Electron binary found.\n"
        f"Looked under:\n"
        f"  - {desktop_dir / 'dist' / 'win-unpacked' / 'WolfeDen.exe'}\n"
        f"  - {desktop_dir / 'node_modules' / '.bin' / 'electron'}\n"
        "Run `cd packages/desktop && npm install` (or `npm run pack:win`), "
        "or pass `--desktop-exe <path>`."
    )


def terminate_process_tree(proc: subprocess.Popen[Any] | None, *, timeout: float = 5.0) -> None:
    """Terminate a process and all its children cleanly with zero orphans."""
    if proc is None or proc.poll() is not None:
        return

    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(1.0, timeout),
                check=False,
                creationflags=creationflags,
            )
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=max(1.0, timeout))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
        return

    try:
        pgid = os.getpgid(proc.pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            pgid = os.getpgid(proc.pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _write_json_atomic(target: pathlib.Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ready-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _tail_file(path: pathlib.Path, max_lines: int = 30) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def _wait_for_onboarding_ready(
    host: str,
    port: int,
    server_proc: subprocess.Popen[Any],
    server_log: pathlib.Path,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Poll GET /api/onboarding bypassing proxies until HTTP 200 JSON."""
    url = f"http://{host}:{port}/api/onboarding"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + max(1.0, timeout)
    last_err = ""

    while time.monotonic() < deadline:
        rc = server_proc.poll()
        if rc is not None:
            tail = _tail_file(server_log)
            raise RuntimeError(
                f"Sandbox WolfeDen server exited prematurely with code {rc}.\n{tail}"
            )
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with opener.open(req, timeout=2.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict):
                        return data
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_err = str(exc)
        time.sleep(0.2)

    tail = _tail_file(server_log)
    raise TimeoutError(
        f"Timed out after {timeout:.1f}s waiting for {url} ({last_err}).\n{tail}"
    )


def _remove_sandbox_dir(sandbox_root: pathlib.Path) -> None:
    """Best-effort cleanup of a temporary sandbox directory (handles Windows locks)."""
    for attempt in range(5):
        if not sandbox_root.exists():
            return
        try:
            shutil.rmtree(sandbox_root)
            return
        except OSError:
            if attempt == 4:
                shutil.rmtree(sandbox_root, ignore_errors=True)
                return
            time.sleep(0.2)


def _print_banner(
    *,
    onboarding_url: str,
    sandbox_root: pathlib.Path,
    mode_label: str,
    keep: bool,
    user_dir: bool,
) -> None:
    cleanup_note = (
        f"Sandbox directory will be kept at: {sandbox_root}"
        if (keep or user_dir)
        else "Press Ctrl+C to stop and clean up."
    )
    print("=" * 68)
    print("WolfeDen Day-0 First-Run Sandbox")
    print(f"  Mode:        {mode_label}")
    print(f"  Day-0 URL:   {onboarding_url}")
    print(f"  Sandbox dir: {sandbox_root}")
    print("  Isolation:   LIVE ~/.wolfepack, ~/.claude, ~/.gemini, ~/.codex untouched")
    print(f"  {cleanup_note}")
    print("=" * 68, flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Launch an isolated Day-0 First-Run WolfeDen sandbox (Browser or Desktop)."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Loopback port (default: {DEFAULT_PORT}; 0 = auto-pick; {LIVE_DEN_PORT} is forbidden).",
    )
    parser.add_argument(
        "--desktop",
        action="store_true",
        help="Launch the Electron desktop shell against the isolated sandbox.",
    )
    parser.add_argument(
        "--desktop-exe",
        default="",
        help="Optional explicit path to WolfeDen.exe or Electron binary for --desktop mode.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open a web browser in Browser mode.",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="Preserve the temporary sandbox directory on exit instead of deleting it.",
    )
    parser.add_argument(
        "--dir",
        default="",
        help="Optional explicit sandbox root directory (not auto-deleted on exit).",
    )
    parser.add_argument(
        "--ready-file",
        default="",
        help="Optional path to write a JSON ready file once the sandbox is verified healthy.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Startup wait timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    host = DEFAULT_HOST

    try:
        port = resolve_sandbox_port(args.port, host=host)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.port != 0 and port != args.port:
        print(f"Port {args.port} is busy; using free loopback port {port}.", flush=True)

    desktop_cmd: list[str] = []
    if args.desktop:
        try:
            desktop_cmd = resolve_desktop_launch_cmd(REPO_ROOT, desktop_exe=args.desktop_exe)
        except FileNotFoundError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    user_supplied_dir = bool(args.dir.strip())
    if user_supplied_dir:
        sandbox_root = pathlib.Path(args.dir.strip()).expanduser().resolve()
        sandbox_root.mkdir(parents=True, exist_ok=True)
    else:
        sandbox_root = pathlib.Path(tempfile.mkdtemp(prefix="wolfeden-first-run-sandbox-"))

    stop_event = threading.Event()

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_stop)
            except (OSError, ValueError):
                pass

    server_proc: subprocess.Popen[Any] | None = None
    desktop_proc: subprocess.Popen[Any] | None = None
    log_fh = None

    try:
        tree = prepare_sandbox_tree(sandbox_root)
        env = build_sandbox_env(sandbox_root, port, host=host)
        server_script = REPO_ROOT / "packages" / "wolfeden" / "server.py"
        server_log = sandbox_root / "server.log"
        log_fh = open(server_log, "w", encoding="utf-8", errors="replace")

        server_cmd = [
            sys.executable,
            str(server_script),
            "--host",
            host,
            "--port",
            str(port),
            "--explicit-host",
            "--default-cwd",
            str(tree["workspace"]),
        ]
        popen_kwargs: dict[str, Any] = {
            "env": env,
            "cwd": str(tree["workspace"]),
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True

        server_proc = subprocess.Popen(server_cmd, **popen_kwargs)

        onboarding_data = _wait_for_onboarding_ready(
            host,
            port,
            server_proc,
            server_log,
            timeout=args.timeout,
        )
        install_profile = str(onboarding_data.get("install_profile") or "")
        if install_profile != "fresh":
            raise RuntimeError(
                f"Isolation check failed: expected install_profile='fresh', got {install_profile!r}."
            )

        base_url = f"http://{host}:{port}/"
        onboarding_url = f"{base_url}?onboarding=1"

        if args.ready_file.strip():
            ready_payload = {
                "url": base_url,
                "onboarding_url": onboarding_url,
                "port": port,
                "host": host,
                "sandbox_dir": str(sandbox_root),
                "pid": server_proc.pid,
                "install_profile": install_profile,
                "desktop_mode": bool(args.desktop),
            }
            _write_json_atomic(pathlib.Path(args.ready_file.strip()).expanduser().resolve(), ready_payload)

        mode_label = "Electron Desktop" if args.desktop else "Browser"
        _print_banner(
            onboarding_url=onboarding_url,
            sandbox_root=sandbox_root,
            mode_label=mode_label,
            keep=bool(args.keep),
            user_dir=user_supplied_dir,
        )

        if args.desktop:
            desktop_kwargs: dict[str, Any] = {
                "env": env,
                "cwd": str(tree["workspace"]),
            }
            if os.name == "nt":
                desktop_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                desktop_kwargs["start_new_session"] = True

            desktop_proc = subprocess.Popen(desktop_cmd, **desktop_kwargs)
            while not stop_event.is_set():
                if desktop_proc.poll() is not None:
                    break
                if server_proc.poll() is not None:
                    print("Sandbox server stopped unexpectedly.", file=sys.stderr)
                    break
                stop_event.wait(0.2)
        else:
            if not args.no_browser:
                try:
                    webbrowser.open(onboarding_url)
                except Exception as exc:
                    print(f"Could not open browser automatically: {exc}", file=sys.stderr)
            while not stop_event.is_set():
                if server_proc.poll() is not None:
                    print("Sandbox server stopped unexpectedly.", file=sys.stderr)
                    return int(server_proc.returncode or 1)
                stop_event.wait(0.2)

        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        terminate_process_tree(desktop_proc)
        terminate_process_tree(server_proc)
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass
        if not user_supplied_dir and not args.keep:
            _remove_sandbox_dir(sandbox_root)


if __name__ == "__main__":
    raise SystemExit(main())
