#!/usr/bin/env python3
"""Interactive & agent-native setup wizard for WolfePack (packrun + WolfeDen).

Human usage:
  python setup.py                         Full guided interactive walkthrough
  python setup.py --demo                  Non-interactive preview of all 7 acts
  python setup.py --check                 Run only the live preflight system check
  python setup.py --glossary              Print the Jargon Decoder & architecture diagrams
  python setup.py --default-provider P    Set default provider (claude, neon, codex, hybrid)
  python setup.py --add-provider P        Add an enabled provider without changing default
  python setup.py --no-color              Disable ANSI colors

Agent-native usage (non-interactive structured JSON):
  python setup.py --agent                  Run safe local installs, output JSON
  python setup.py --agent --dry-run        Inspect state & required human steps
  python setup.py --agent --skip-install   Skip install.ps1/install.sh execution
  python setup.py --agent --add-provider neon --dry-run

Unified OOB bootstrap (delegated to by install.ps1 / install.sh):
  python setup.py --bootstrap-hooks-and-presets [--claude-home D] [--wolfepack-dir D]
      Stages the shipped hooks into <claude-home>/scripts, registers them in
      settings.json (never clobbering user hooks/permissions), seeds the starter
      Den Lead config and the safe headless permissions preset. Honors
      --dry-run and --json/--agent. Every path flag keeps the run hermetic:
      nothing outside the given directories is ever read or written.
"""

from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

REPO_DIR = Path(__file__).resolve().parent
PACKRUN_DIR = REPO_DIR / "packages" / "packrun"
WOLFEDEN_DIR = REPO_DIR / "packages" / "wolfeden"
WOLFE_PACK_REPO = "https://github.com/dion-hagan/wolfepack.git"
DEFAULT_WOLFEDEN_PORT = 4100
WOLFEDEN_CONFIG_PATH = Path.home() / ".claude" / "wolfeden.json"
PROFILES_CONFIG_PATH = Path.home() / ".claude" / "wolfeden-profiles.json"
SUPPORTED_PROVIDERS = ("claude", "neon", "codex", "hybrid")

# --- Unified OOB bootstrap starter presets -----------------------------------
# These mirror packages/wolfeden/projects.py::default_den_lead(),
# packages/wolfeden/permissions.py::PROTECTED_DENY_PATTERNS and the Go
# installer in packages/howl/internal/setupcmd/setup.go. setup.py does not
# import those modules at runtime; keep the literals in sync by hand.

# Starter Den Lead config seeded at <wolfepack_dir>/den-lead.json. The real
# record is normalized/validated by projects.py on first use.
DEFAULT_DEN_LEAD_CONFIG: dict[str, object] = {
    "version": 1,
    "alpha_handle": None,
    "thread_id": None,
    "model_stack_id": "claude",
    "scope": "den",
    "direct_wake_policy": "only_when_no_live_lead",
    "can_solve_alpha_permissions": True,
    "updated_at": "",
}

# Safe, headless-friendly starter permission preset for ~/.claude/settings.json.
# Every ALLOW rule must pass permissions.validate_rule(); the DENY rules are the
# repo's protected secret-file patterns plus the classic destructive commands.
STARTER_PERMISSIONS_ALLOW: list[str] = [
    "Bash(git status:*)",
    "Bash(git diff:*)",
    "Bash(git log:*)",
    "Bash(git branch --show-current)",
    "Bash(git rev-parse:*)",
    "Bash(python -m pytest:*)",
    "Bash(python -m unittest:*)",
    "Bash(go test:*)",
    "Bash(howl doctor:*)",
    "Bash(bd ready:*)",
    "Bash(bd list:*)",
    "Bash(bd show:*)",
]
STARTER_PERMISSIONS_DENY: list[str] = [
    "Read(//**/.env)",
    "Read(//**/staging.env)",
    "Read(//**/.env.*)",
    "Bash(git push --force:*)",
    "Bash(git reset --hard:*)",
    "Bash(rm -rf:*)",
]

# Shipped hooks: (repo-relative source, scripts/ basename, settings event, matcher).
# The matcher is omitted for UserPromptSubmit groups, mirroring the Go installer.
HOOK_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("packages/wolfeden/spend-guard-hook.py", "wolfeden-spend-guard.py", "UserPromptSubmit", ""),
    ("hooks/project-fence-hook.py", "project-fence-hook.py", "PreToolUse", "Edit|Write|MultiEdit|NotebookEdit|Read|Glob|Grep|Bash"),
    ("hooks/block-python-stdin.py", "block-python-stdin.py", "PreToolUse", "Bash"),  # Windows only
)

BUILTIN_PROVIDER_PROFILES: dict[str, dict[str, object]] = {
    "claude": {
        "id": "claude",
        "name": "Claude (Wolfe · Opus)",
        "provider": "claude",
        "alpha_model": "claude-opus-4-6",
        "pup_models": ["deepseek", "glm", "glm-pro", "local-basalt", "local-vllm"],
        "description": "Wolfe (Alpha / Opus) with packrun Pups via CCR or local GPU",
    },
    "neon": {
        "id": "neon",
        "name": "Neon (Antigravity / Gemini)",
        "provider": "neon",
        "alpha_model": "antigravity-pro",
        "pup_models": ["antigravity-pro", "antigravity-flash", "antigravity-flash-lite"],
        "description": "Gemini 2.5 Pro / Flash / Flash-Lite via OpenRouter CCR or google-antigravity SDK",
    },
    "codex": {
        "id": "codex",
        "name": "Codex (GPT)",
        "provider": "codex",
        "alpha_model": "codex-gpt",
        "pup_models": ["codex-gpt", "codex-mini"],
        "description": "OpenAI GPT-5.4 / GPT-5.4-mini via OpenRouter CCR or codex CLI",
    },
    "hybrid": {
        "id": "hybrid",
        "name": "Hybrid Pack",
        "provider": "hybrid",
        "alpha_model": "claude-opus-4-6",
        "pup_models": [
            "deepseek", "glm", "glm-pro",
            "antigravity-pro", "antigravity-flash", "antigravity-flash-lite",
            "codex-gpt", "codex-mini",
            "local-basalt", "local-vllm",
        ],
        "description": "Multi-provider pack combining Claude, Neon (Gemini), Codex (GPT), and local GPUs",
    },
}


class Theme:
    """Warm ANSI palette with Windows VT & NO_COLOR support."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and not os.environ.get("NO_COLOR")
        self.utf8 = self._configure_terminal()

    def _configure_terminal(self) -> bool:
        if os.name == "nt":
            try:
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            except Exception:
                pass
        try:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            enc = (sys.stdout.encoding or "").lower()
            return "utf" in enc
        except Exception:
            return False

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def amber(self, text: str) -> str:
        return self._wrap("38;5;215", text)

    def cyan(self, text: str) -> str:
        return self._wrap("38;5;81", text)

    def emerald(self, text: str) -> str:
        return self._wrap("38;5;78", text)

    def violet(self, text: str) -> str:
        return self._wrap("38;5;141", text)

    def rose(self, text: str) -> str:
        return self._wrap("38;5;204", text)

    def gold(self, text: str) -> str:
        return self._wrap("38;5;221", text)

    def slate(self, text: str) -> str:
        return self._wrap("38;5;245", text)


ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def visible_len(text: str) -> int:
    return len(ANSI_RE.sub("", text))


def pad_ansi(text: str, width: int) -> str:
    extra = max(0, width - visible_len(text))
    return text + (" " * extra)


def box(
    t: Theme,
    title: str,
    lines: list[str],
    color_fn: Callable[[str], str] | None = None,
    width: int = 78,
) -> str:
    paint = color_fn or t.cyan
    tl, tr, bl, br, h, v = (
        ("╭", "╮", "╰", "╯", "─", "│") if t.utf8 else ("+", "+", "+", "+", "-", "|")
    )
    inner = width - 4
    title_str = f" {title} " if title else ""
    top_fill = max(1, width - 2 - len(title_str) - 1)
    top = paint(f"{tl}{h}") + t.bold(paint(title_str)) + paint(f"{h * top_fill}{tr}")
    out = [top]
    for raw in lines:
        if raw == "---":
            out.append(paint(f"{v}{h * (width - 2)}{v}"))
            continue
        if visible_len(raw) <= inner:
            out.append(f"{paint(v)} {pad_ansi(raw, inner)} {paint(v)}")
        else:
            wrapped = textwrap.wrap(ANSI_RE.sub("", raw), width=inner) or [""]
            for wline in wrapped:
                out.append(f"{paint(v)} {pad_ansi(wline, inner)} {paint(v)}")
    out.append(paint(f"{bl}{h * (width - 2)}{br}"))
    return "\n".join(out)


def print_act_header(t: Theme, act_num: int, total: int, title: str, subtitle: str) -> None:
    bar_fill = ("█" if t.utf8 else "#") * act_num + ("░" if t.utf8 else "-") * (total - act_num)
    print()
    print(t.slate(f"[{bar_fill}] Act {act_num} of {total}"))
    print(t.bold(t.amber(f"=== {title} ===")))
    print(t.dim(subtitle))
    print()


def ask(t: Theme, prompt: str, default: str = "", demo: bool = False) -> str:
    suffix = f" [{default}]" if default else ""
    if demo:
        print(f"{t.cyan('?')} {prompt}{suffix}: {t.dim(default or '(demo)')}")
        return default
    try:
        ans = input(f"{t.cyan('?')} {prompt}{suffix}: ").strip()
        return ans if ans else default
    except EOFError:
        return default


def ask_yes_no(t: Theme, prompt: str, default: bool = True, demo: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    ans = ask(t, f"{prompt} ({hint})", "y" if default else "n", demo=demo).lower()
    return ans in ("y", "yes", "true", "1")


def pause_step(t: Theme, msg: str = "Press Enter to continue (or 'q' to quit)...", demo: bool = False) -> None:
    if demo:
        print(t.dim(f"  -> {msg} [auto-advance in --demo]"))
        return
    try:
        ans = input(f"\n{t.slate(msg)} ").strip().lower()
        if ans in ("q", "quit", "exit"):
            print(t.amber("\nSetup paused. Re-run `python setup.py` anytime to pick up where you left off!"))
            sys.exit(0)
    except EOFError:
        pass


def run_quiet(cmd: list[str], timeout: int = 15) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return proc.returncode, out
    except Exception as exc:
        return 1, str(exc)


def print_welcome_banner(t: Theme) -> None:
    wolf = [
        r"          / \      / \                                                ",
        r"         /   \____/   \      WOLFE-PACK  //  packrun + WolfeDen       ",
        r"        /  _        _  \     Your Cozy AI Coding Pack                 ",
        r"       |  (o)  /\  (o)  |    Built for Claude users new to agents     ",
        r"        \     /  \     /                                              ",
        r"         \___(____)___/      Alpha Lead + Beta Leads + Cheap/Local Pups  ",
    ]
    print()
    for i, line in enumerate(wolf):
        if i in (1, 2):
            print(t.bold(t.amber(line)))
        elif i == 3:
            print(t.cyan(line))
        else:
            print(t.gold(line))
    print()
    print(
        box(
            t,
            "Welcome to the Pack!",
            [
                "Normally, chatting with Claude is like texting one smart friend.",
                "WolfePack turns Claude into your ALPHA AGENT ('Wolfe') who directs",
                "Beta managers and delegates bounded work via `packrun` to fast,",
                "inexpensive Pups — saving 70-90% of Claude API quota while keeping",
                "Opus quality.",
                "",
                "And `WolfeDen` gives you a warm, cozy home base to watch Alpha,",
                "Beta, and Pup threads live and jump into any conversation anytime.",
            ],
            color_fn=t.amber,
        )
    )


def print_glossary_cards(t: Theme, interactive: bool = False, demo: bool = False) -> None:
    arch = [
        "  +------------------------------------------------------------------+",
        "  |  YOU (Human Owner) -- set goals, approve PRs, answer hard calls  |",
        "  +----------------------------------+-------------------------------+",
        "                                     |",
        "                                     v  (Claude Pro/Max subscription)",
        "  +------------------------------------------------------------------+",
        "  |  WOLFE (Alpha Agent / Claude Code Opus)                          |",
        "  |  Plans work, writes tight briefs, reviews diffs, merges safe PRs |",
        "  +-----------------+--------------------------------+---------------+",
        "                    |                                |",
        "     domain teams   |                                |  bounded tasks",
        "                    v                                v  (packrun)",
        "  +-------------------------+    +-----------------------------------+",
        "  | Beta Agents             |    | packrun Pups (CCR / Basalt / vLLM)|",
        "  | (Domain Managers)       |    | DeepSeek / GLM-5.4 / Local Qwen4  |",
        "  +-------------------------+    +--+----------------+---------------+",
        "                                    |                |",
        "                                    v                v",
        "                            [worktree-A]      [worktree-B]",
        "                                    \\                /",
        "                                     v              v",
        "                         WolfeDen UI (http://127.0.0.1:4100)",
    ]
    print(t.bold(t.cyan("HOW THE PIECES FIT TOGETHER:")))
    for line in arch:
        if "YOU" in line or "WOLFE" in line or "Alpha" in line:
            print(t.amber(line))
        elif "WolfeDen" in line or "Beta" in line:
            print(t.gold(line))
        elif "CCR" in line or "packrun Pups" in line or "worktree" in line:
            print(t.emerald(line))
        else:
            print(t.slate(line))
    print()

    worktree_art = [
        "  main checkout (clean!)     ~/code/my-app",
        "     |",
        "     +--> worktree-1         .claude/worktrees/fix-login   (Pup A)",
        "     +--> worktree-2         .claude/worktrees/add-tests   (Pup B)",
        "     +--> worktree-3         .claude/worktrees/docs-polish (Pup C)",
    ]
    print(
        box(
            t,
            "JARGON DECODER #1: Alpha, Beta, Pups & Worktrees",
            [
                f"{t.bold('Agent vs. Chat:')} Chat answers one question. An agent has tools",
                "  (read files, edit code, run tests, use git) so it works in a loop",
                "  until the job is verified.",
                "",
                f"{t.bold('Alpha / Beta / Pups:')} Instead of letting one flagship model burn",
                "  quota reading 50 files, Wolfe (Alpha) leads strategy and merges,",
                "  Beta agents own larger domain streams, and Pups execute bounded",
                "  tasks cheaply.",
                "",
                f"{t.bold('Git Worktree:')} A separate checked-out folder of your same git repo.",
                "  It lets 3 Pups edit 3 branches at once without stepping on",
                "  each other's files:",
                *worktree_art,
            ],
            color_fn=t.cyan,
        )
    )
    print()

    if interactive and not demo:
        if not ask_yes_no(t, "Show Jargon Decoder #2 (WolfePack, packrun, WolfeDen & CCR)?", default=True, demo=demo):
            return

    print(
        box(
            t,
            "JARGON DECODER #2: WolfePack, packrun, WolfeDen & CCR",
            [
                f"{t.bold('WolfePack:')} The team playbook & rules (Alpha, Beta, Pups,",
                "  Reviewers, Beads task graphs, and safe-to-merge checklists).",
                "",
                f"{t.bold('packrun (packages/packrun):')} The Pup harness that dispatches",
                "  tasks to cheap cloud models or local GPUs and logs every event.",
                "",
                f"{t.bold('WolfeDen (packages/wolfeden):')} Your warm, cozy home base",
                "  on http://127.0.0.1:4100 to watch Alpha, Beta & Pup threads live.",
                "",
                f"{t.bold('CCR (Claude Code Router):')} A local translator on port 3456.",
                "  Claude Code speaks Anthropic's API; CCR translates that so",
                "  packrun can drive OpenRouter (DeepSeek / GLM) or local vLLM.",
            ],
            color_fn=t.emerald,
        )
    )


def load_wolfeden_config() -> dict[str, object]:
    if not WOLFEDEN_CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(WOLFEDEN_CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_profiles_config() -> dict[str, object]:
    """Load ~/.claude/wolfeden-profiles.json if present and valid."""
    if not PROFILES_CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(PROFILES_CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _build_profiles_state(
    base: dict[str, object],
    provider: str,
    add_only: bool = False,
) -> dict[str, object]:
    """Return updated wolfeden-profiles.json state without mutating inputs or disk."""
    prov = provider.strip().lower()
    data: dict[str, object] = dict(base)
    data["version"] = 1

    raw_profiles = base.get("profiles")
    profiles: dict[str, object] = dict(raw_profiles) if isinstance(raw_profiles, dict) else {}
    for key, template in BUILTIN_PROVIDER_PROFILES.items():
        if key not in profiles:
            profiles[key] = dict(template)

    raw_enabled = base.get("enabled_providers")
    existing_enabled: list[str] = []
    if isinstance(raw_enabled, list):
        for item in raw_enabled:
            s = str(item).strip().lower()
            if s and s not in existing_enabled:
                existing_enabled.append(s)

    if add_only:
        raw_active = base.get("active_profile_id")
        active_id = (
            str(raw_active).strip().lower()
            if isinstance(raw_active, str) and raw_active.strip()
            else "claude"
        )
        raw_vm = base.get("view_mode")
        view_mode = (
            str(raw_vm).strip().lower()
            if isinstance(raw_vm, str) and raw_vm.strip()
            else ("isolated" if active_id in ("neon", "codex") else "all")
        )
        new_enabled = list(existing_enabled)
        if active_id in SUPPORTED_PROVIDERS and active_id not in new_enabled:
            new_enabled.append(active_id)
        if "claude" not in new_enabled and active_id == "claude":
            new_enabled.insert(0, "claude")
        if prov not in new_enabled:
            new_enabled.append(prov)
    else:
        active_id = prov
        view_mode = "isolated" if prov in ("neon", "codex") else "all"
        new_enabled = ["claude"]
        if prov in ("neon", "codex"):
            new_enabled.append(prov)
        elif prov == "hybrid":
            for extra in ("neon", "codex", "hybrid"):
                if extra not in new_enabled:
                    new_enabled.append(extra)
        for existing in existing_enabled:
            if existing not in new_enabled:
                new_enabled.append(existing)

    data["active_profile_id"] = active_id
    data["view_mode"] = view_mode
    data["enabled_providers"] = new_enabled
    data["profiles"] = profiles
    return data


def configure_provider_profile(
    provider: str,
    add_only: bool = False,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Initialize or update ~/.claude/wolfeden-profiles.json for a provider pack."""
    prov = (provider or "").strip().lower()
    if prov not in SUPPORTED_PROVIDERS:
        return False, f"unsupported provider '{provider}'; choose one of: {', '.join(SUPPORTED_PROVIDERS)}"

    base = load_profiles_config()
    raw_prev_enabled = base.get("enabled_providers")
    prev_enabled = (
        {str(p).strip().lower() for p in raw_prev_enabled}
        if isinstance(raw_prev_enabled, list)
        else set()
    )
    updated = _build_profiles_state(base, prov, add_only=add_only)
    active_id = str(updated["active_profile_id"])
    view_mode = str(updated["view_mode"])
    enabled_list = [str(p) for p in updated["enabled_providers"]]  # type: ignore[union-attr]
    enabled_str = ", ".join(enabled_list)

    if dry_run:
        if add_only:
            return True, f"would add provider '{prov}' (active_profile_id={active_id}, enabled={enabled_str}) -> {PROFILES_CONFIG_PATH}"
        return True, f"would configure default provider '{prov}' (view_mode={view_mode}, enabled={enabled_str}) -> {PROFILES_CONFIG_PATH}"

    PROFILES_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROFILES_CONFIG_PATH.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8", newline="\n")

    if add_only:
        verb = "already enabled, ensured profile for" if prov in prev_enabled and PROFILES_CONFIG_PATH.exists() else "added provider"
        return True, f"{verb} '{prov}' (active_profile_id={active_id}, enabled={enabled_str}) -> {PROFILES_CONFIG_PATH}"
    return True, f"configured default provider '{prov}' (view_mode={view_mode}, enabled={enabled_str}) -> {PROFILES_CONFIG_PATH}"


def _detect_ccr_installed() -> bool:
    if platform.system() == "Windows":
        ccr_wrapper = Path(os.environ.get("APPDATA", "")) / "claude-code-router" / "bin" / "ccr-claude-code-wrapper-claude-code.cmd"
        return ccr_wrapper.exists()
    ccr_dir = Path.home() / ".claude-code-router"
    return ccr_dir.exists() or bool(shutil.which("ccr"))


def _has_python_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except Exception:
        return False


def get_provider_readiness_hints(provider: str, env: dict[str, object] | None = None) -> list[str]:
    """Return concise setup/readiness hints for a WolfeDen provider pack."""
    prov = (provider or "claude").strip().lower()
    ccr_found = bool(env.get("ccr_found")) if env is not None else _detect_ccr_installed()
    claude_ok = bool(shutil.which("claude"))
    codex_cli = bool(shutil.which("codex"))
    gemini_cli = bool(shutil.which("antigravity") or shutil.which("gemini"))
    antigravity_sdk = _has_python_module("google_antigravity") or _has_python_module("google.genai")

    hints: list[str] = []
    if prov in ("claude", "hybrid"):
        hints.append(
            "Claude CLI: detected (`claude` ready for Wolfe / Alpha)"
            if claude_ok
            else "Claude CLI: not found — install `npm install -g @anthropic-ai/claude-code` and run `/login`"
        )
        hints.append(
            "OpenRouter/CCR: detected (ready for deepseek / glm / glm-pro Pups)"
            if ccr_found
            else "OpenRouter/CCR: not configured yet — install CCR and add your OpenRouter profile for Pups"
        )
    if prov in ("neon", "hybrid"):
        hints.append(
            "Neon via OpenRouter/CCR: ready for `packrun.ps1 -Model antigravity-pro|antigravity-flash|antigravity-flash-lite`"
            if ccr_found
            else "Neon via OpenRouter/CCR: configure CCR + OpenRouter to run `antigravity-pro/flash/flash-lite` via packrun"
        )
        hints.append(
            "Neon native SDK/CLI: detected (`google-antigravity` / Gemini CLI available)"
            if (antigravity_sdk or gemini_cli)
            else "Neon native path (optional): install `google-antigravity` SDK or `gemini` CLI if bypassing OpenRouter/CCR"
        )
    if prov in ("codex", "hybrid"):
        hints.append(
            "Codex via OpenRouter/CCR: ready for `packrun.ps1 -Model codex-gpt|codex-mini`"
            if ccr_found
            else "Codex via OpenRouter/CCR: configure CCR + OpenRouter to run `codex-gpt/codex-mini` via packrun"
        )
        hints.append(
            "Codex native CLI: detected (`codex` on PATH)"
            if codex_cli
            else "Codex native path (optional): install `npm install -g @openai/codex` if using native `codex` CLI instead of OpenRouter/CCR"
        )
    return hints


def detect_default_projects_dir() -> str:
    cfg_val = load_wolfeden_config().get("default_cwd")
    if isinstance(cfg_val, str) and cfg_val.strip():
        return cfg_val.strip()
    parent = REPO_DIR.parent
    if parent.exists() and parent != parent.parent:
        return str(parent)
    home = Path.home()
    for name in ("projects", "code", "dev", "src", "workspace", "repos"):
        cand = home / name
        if cand.is_dir():
            return str(cand)
    return str(home)


def save_wolfeden_config(default_cwd: str, dry_run: bool = False) -> tuple[bool, str]:
    normalized = str(Path(default_cwd.strip()).expanduser())
    if not normalized:
        return False, "default projects directory cannot be empty"
    data = load_wolfeden_config()
    if data.get("default_cwd") == normalized:
        return True, f"default projects dir already set to {normalized}"
    if dry_run:
        return True, f"would save default_cwd={normalized} -> {WOLFEDEN_CONFIG_PATH}"
    data["default_cwd"] = normalized
    WOLFEDEN_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    WOLFEDEN_CONFIG_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return True, f"saved default_cwd={normalized} -> {WOLFEDEN_CONFIG_PATH}"


def save_auto_update_config(enabled: bool, dry_run: bool = False) -> tuple[bool, str]:
    data = load_wolfeden_config()
    target = bool(enabled)
    if bool(data.get("auto_update", False)) is target and "auto_update" in data:
        return True, f"auto_update already {'enabled' if target else 'disabled'}"
    if dry_run:
        return True, f"would set auto_update={str(target).lower()} -> {WOLFEDEN_CONFIG_PATH}"
    data["auto_update"] = target
    WOLFEDEN_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    WOLFEDEN_CONFIG_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return True, f"saved auto_update={str(target).lower()} -> {WOLFEDEN_CONFIG_PATH}"


def save_ngrok_config(
    enabled: bool,
    domain: str = "",
    oauth_provider: str = "google",
    oauth_email: str = "",
    dry_run: bool = False,
) -> tuple[bool, str]:
    data = load_wolfeden_config()
    clean_domain = re.sub(r"^https?://", "", (domain or "").strip(), flags=re.I).split("/", 1)[0].strip().lower()
    clean_email = (oauth_email or "").strip()
    clean_prov = (oauth_provider or "google").strip().lower()
    target = bool(enabled)
    if dry_run:
        return True, f"would save ngrok_enabled={str(target).lower()} -> {WOLFEDEN_CONFIG_PATH}"
    data["ngrok_enabled"] = target
    if clean_domain or "ngrok_domain" in data:
        data["ngrok_domain"] = clean_domain
    data["ngrok_oauth_provider"] = clean_prov
    if clean_email or "ngrok_oauth_email" in data:
        data["ngrok_oauth_email"] = clean_email
    WOLFEDEN_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    WOLFEDEN_CONFIG_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return True, f"saved ngrok_enabled={str(target).lower()} -> {WOLFEDEN_CONFIG_PATH}"


def detect_environment() -> dict[str, object]:
    system = platform.system()
    is_win = system == "Windows"
    config_path = Path.home() / ".claude" / "wolfepack.config.yaml"
    config_placeholders: list[str] = []
    if config_path.exists():
        try:
            cfg_text = config_path.read_text(encoding="utf-8", errors="replace")
            config_placeholders = sorted(set(re.findall(r"<[A-Z0-9_]+>", cfg_text)))
        except Exception:
            pass

    profiles_cfg = load_profiles_config()
    raw_enabled_provs = profiles_cfg.get("enabled_providers")
    enabled_provs = (
        [str(p) for p in raw_enabled_provs if str(p).strip()]
        if isinstance(raw_enabled_provs, list)
        else []
    )
    active_prov = (
        str(profiles_cfg.get("active_profile_id") or "claude")
        if PROFILES_CONFIG_PATH.exists() and profiles_cfg
        else None
    )

    info: dict[str, object] = {
        "os": system,
        "arch": platform.machine(),
        "tools": {},
        "gpu": "None detected",
        "ccr_found": False,
        "settings_override": False,
        "skill_installed": (Path.home() / ".claude" / "skills" / "delegate-worker" / "SKILL.md").exists(),
        "wolfepack_installed": config_path.exists(),
        "config_placeholders": config_placeholders,
        "default_cwd": detect_default_projects_dir(),
        "wolfeden_config_exists": WOLFEDEN_CONFIG_PATH.exists(),
        "profiles_config_exists": PROFILES_CONFIG_PATH.exists(),
        "active_provider": active_prov,
        "enabled_providers": enabled_provs,
        "auto_update": bool(load_wolfeden_config().get("auto_update", False)),
        "ngrok_enabled": bool(load_wolfeden_config().get("ngrok_enabled", False)),
        "beads_initialized": False,
        "project_fence_hook_installed": False,
        "den_lead_config_exists": False,
    }

    checks = {
        "python": ["python" if is_win else "python3", "--version"],
        "git": ["git", "--version"],
        "gh": ["gh", "--version"],
        "claude": ["claude", "--version"],
        "node": ["node", "--version"],
        "docker": ["docker", "--version"],
        "ngrok": ["ngrok", "version"],
    }
    tools: dict[str, tuple[bool, str]] = {}
    for name, cmd in checks.items():
        exe = shutil.which(cmd[0])
        if not exe and name == "python":
            exe = sys.executable
            cmd[0] = sys.executable
        if exe:
            rc, out = run_quiet(cmd, timeout=5)
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            first_line = next((ln for ln in lines if "version" in ln.lower()), lines[0] if lines else "installed")
            tools[name] = (rc == 0, first_line[:46])
        else:
            tools[name] = (False, "not installed")

    if tools["gh"][0]:
        rc, _out = run_quiet(["gh", "auth", "status"], timeout=6)
        tools["gh_auth"] = (rc == 0, "logged in" if rc == 0 else "run: gh auth login")
    else:
        tools["gh_auth"] = (False, "install gh first")

    if is_win:
        ccr_wrapper = Path(os.environ.get("APPDATA", "")) / "claude-code-router" / "bin" / "ccr-claude-code-wrapper-claude-code.cmd"
        info["ccr_found"] = ccr_wrapper.exists()
    else:
        ccr_dir = Path.home() / ".claude-code-router"
        info["ccr_found"] = ccr_dir.exists() or bool(shutil.which("ccr"))

    if shutil.which("nvidia-smi"):
        rc, out = run_quiet(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"], timeout=5)
        if rc == 0 and out:
            info["gpu"] = out.splitlines()[0].strip()
    elif system == "Darwin":
        rc, out = run_quiet(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=4)
        if rc == 0 and out:
            info["gpu"] = out.strip()

    settings_path = Path.home() / ".claude" / "settings.json"
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            env_map = data.get("env") or {}
            if "ANTHROPIC_BASE_URL" in env_map or "apiKeyHelper" in data:
                info["settings_override"] = True
        except Exception:
            pass

    # Unified OOB bootstrap status (informational only, never fatal).
    try:
        hw = check_howl_binary()
        tools["howl"] = (bool(hw.get("installed")), str(hw.get("detail") or hw.get("status") or ""))
        bd = check_beads_cli()
        tools["bd"] = (bool(bd.get("installed")), str(bd.get("detail") or ""))
        info["beads_initialized"] = bool(bd.get("beads_initialized"))
    except Exception:
        tools.setdefault("howl", (False, "check failed"))
        tools.setdefault("bd", (False, "check failed"))
    try:
        resolved = _resolve_bootstrap_paths()
        info["project_fence_hook_installed"] = _hook_command_registered(
            Path(resolved["claude_home"]) / "settings.json", "project-fence-hook.py"
        )
        info["den_lead_config_exists"] = bool(resolved["wolfepack_dir"]) and (
            Path(resolved["wolfepack_dir"]) / "den-lead.json"
        ).is_file()
    except Exception:
        pass

    info["tools"] = tools
    return info


def print_preflight(t: Theme, env: dict[str, object]) -> None:
    tools: dict[str, tuple[bool, str]] = env["tools"]  # type: ignore[assignment]
    required = {"python", "git", "gh", "gh_auth", "claude"}
    rows = [
        f"  OS / Arch : {env['os']} ({env['arch']})",
        f"  GPU / SoC : {env['gpu']}",
        "---",
    ]
    missing_req: list[str] = []
    for key, label in [
        ("python", "Python 3"),
        ("git", "Git"),
        ("gh", "GitHub CLI (gh)"),
        ("gh_auth", "GitHub Auth"),
        ("claude", "Claude Code CLI"),
        ("node", "Node.js (for CCR)"),
        ("docker", "Docker (for vLLM)"),
        ("ngrok", "ngrok (optional mobile)"),
        ("howl", "howl CLI"),
        ("bd", "Beads CLI (bd)"),
    ]:
        ok, detail = tools.get(key, (False, "not checked"))
        if ok:
            badge = t.emerald("[OK]      ")
        elif key in required:
            badge = t.rose("[MISSING] ")
            missing_req.append(key)
        else:
            badge = t.gold("[OPTIONAL]")
        rows.append(f"  {badge} {label:<20} {t.dim(detail)}")

    ccr_badge = t.emerald("[OK]      ") if env["ccr_found"] else t.gold("[SETUP]   ")
    rows.append(f"  {ccr_badge} {'Claude Code Router':<20} {t.dim('detected' if env['ccr_found'] else 'configured in Act 4')}")

    skill_badge = t.emerald("[OK]      ") if env["skill_installed"] else t.gold("[PENDING] ")
    rows.append(f"  {skill_badge} {'delegate-worker':<20} {t.dim('installed' if env['skill_installed'] else 'installed in Act 5')}")

    fence_ok = bool(env.get("project_fence_hook_installed"))
    fence_badge = t.emerald("[OK]      ") if fence_ok else t.gold("[SETUP]   ")
    rows.append(f"  {fence_badge} {'Project Fence Hook':<20} {t.dim('registered in settings.json' if fence_ok else 'installed in Act 5 / setup.py')}")

    den_ok = bool(env.get("den_lead_config_exists"))
    den_badge = t.emerald("[OK]      ") if den_ok else t.cyan("[AUTO]    ")
    rows.append(f"  {den_badge} {'Den Lead config':<20} {t.dim('present' if den_ok else 'seeded on first bootstrap run')}")

    placeholders: list[str] = env["config_placeholders"]  # type: ignore[assignment]
    if env["wolfepack_installed"]:
        wp_detail = f"needs {len(placeholders)} placeholders" if placeholders else "configured"
        wp_badge = t.gold("[FILL IN] ") if placeholders else t.emerald("[OK]      ")
    else:
        wp_detail = "installed in Act 3"
        wp_badge = t.gold("[PENDING] ")
    rows.append(f"  {wp_badge} {'WolfePack config':<20} {t.dim(wp_detail)}")

    proj_badge = t.emerald("[OK]      ") if env["wolfeden_config_exists"] else t.cyan("[AUTO]    ")
    rows.append(f"  {proj_badge} {'Projects directory':<20} {t.dim(str(env['default_cwd']))}")

    if env["profiles_config_exists"]:
        enabled_list = env.get("enabled_providers") or []
        enabled_txt = ", ".join(str(p) for p in enabled_list) if isinstance(enabled_list, list) and enabled_list else str(env.get("active_provider") or "claude")
        prov_badge = t.emerald("[OK]      ")
        prov_detail = f"default={env.get('active_provider') or 'claude'} (enabled: {enabled_txt})"
    else:
        prov_badge = t.gold("[SETUP]   ")
        prov_detail = "configured in Act 4"
    rows.append(f"  {prov_badge} {'Provider profile':<20} {t.dim(prov_detail)}")

    au_on = bool(env["auto_update"])
    au_badge = t.emerald("[ON]      ") if au_on else t.dim("[OFF]     ")
    rows.append(f"  {au_badge} {'Auto-updates':<20} {t.dim('enabled (fast-forward main)' if au_on else 'opt-in via setup.py')}")

    ng_on = bool(env["ngrok_enabled"])
    ng_badge = t.emerald("[ON]      ") if ng_on else t.dim("[OFF]     ")
    rows.append(f"  {ng_badge} {'Remote ngrok':<20} {t.dim('enabled (starts with WolfeDen)' if ng_on else 'off by default (opt-in)')}")

    print(box(t, "LIVE PREFLIGHT CHECK", rows, color_fn=t.cyan))

    if missing_req:
        print()
        is_win = env["os"] == "Windows"
        install_hints = {
            "git": "winget install --id Git.Git -e" if is_win else "brew install git",
            "gh": "winget install --id GitHub.cli -e" if is_win else "brew install gh",
            "gh_auth": "gh auth login   (choose GitHub.com -> HTTPS -> Browser)",
            "claude": "npm install -g @anthropic-ai/claude-code   (or claude.ai/download)",
        }
        hint_lines = ["Install the missing required tools before running live Pups:", ""]
        for key in missing_req:
            if key in install_hints:
                hint_lines.append(f"  * {key}: {t.bold(install_hints[key])}")
        print(box(t, "ACTION NEEDED FOR MISSING TOOLS", hint_lines, color_fn=t.rose))


def install_wolfepack_base(dry_run: bool = False) -> tuple[bool, str]:
    """Run WolfePack's root install.ps1 / install.sh cleanly."""
    is_win = platform.system() == "Windows"
    installer = REPO_DIR / ("install.ps1" if is_win else "install.sh")
    if not installer.exists():
        return False, f"installer not found: {installer}"
    if dry_run:
        return True, f"would run {installer.name}"
    cmd = (
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer)]
        if is_win
        else ["bash", str(installer)]
    )
    rc, out = run_quiet(cmd, timeout=60)
    return rc == 0, out


def install_delegate_skill(dry_run: bool = False) -> tuple[bool, str]:
    """Install skills/delegate-worker/SKILL.md to ~/.claude/skills/ with local packrun path."""
    src = REPO_DIR / "skills" / "delegate-worker" / "SKILL.md"
    dst_dir = Path.home() / ".claude" / "skills" / "delegate-worker"
    dst = dst_dir / "SKILL.md"
    if not src.exists():
        return False, f"missing source skill at {src}"

    packrun_path = str(PACKRUN_DIR / "packrun.ps1")
    desired = src.read_text(encoding="utf-8").replace("<wolfepack-path>\\packages\\packrun\\packrun.ps1", packrun_path)
    desired = desired.replace("<wolfepack-path>", REPO_DIR.as_posix())

    if dst.exists():
        try:
            if dst.read_text(encoding="utf-8") == desired:
                return True, "delegate-worker skill already up to date"
        except Exception:
            pass

    if dry_run:
        return True, f"would install delegate-worker skill -> {dst}"

    dst_dir.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = dst_dir / f"SKILL.md.bak-{stamp}"
        shutil.copy2(dst, backup)
    dst.write_text(desired, encoding="utf-8", newline="\n")
    return True, f"installed delegate-worker skill -> {dst}"


def _import_recommender():
    if str(WOLFEDEN_DIR) not in sys.path:
        sys.path.insert(0, str(WOLFEDEN_DIR))
    import recommender  # type: ignore[import-not-found]
    return recommender


def build_pack_recommendation(
    workload: str = "medium",
    budget: float = 50.0,
    budget_period: str = "monthly",
    preferred_cloud: str = "auto",
    refresh_catalog: bool = False,
) -> dict:
    rec_mod = _import_recommender()
    return rec_mod.recommend_pack_config(
        workload=workload,
        budget_amount=float(budget),
        budget_period=budget_period,
        preferred_cloud=preferred_cloud,
        refresh_remote=refresh_catalog,
    )


def save_recommended_profile(rec: dict, dry_run: bool = False) -> tuple[bool, str]:
    if str(WOLFEDEN_DIR) not in sys.path:
        sys.path.insert(0, str(WOLFEDEN_DIR))
    import providers  # type: ignore[import-not-found]
    prof = rec.get("recommended_profile") or {}
    if dry_run:
        return True, f"would save recommended profile '{prof.get('name')}' -> {PROFILES_CONFIG_PATH}"
    state = providers.save_profile(prof, path=PROFILES_CONFIG_PATH)
    providers.set_active_profile(profile_id=prof.get("id"), path=PROFILES_CONFIG_PATH)
    return True, f"saved & activated '{prof.get('name')}' ({len(state.get('profiles', []))} packs)"


def print_recommendation_summary(t: Theme, rec: dict) -> None:
    hw = rec.get("hardware") or {}
    cat = rec.get("catalog_stats") or {}
    est = rec.get("estimated_cost") or {}
    rb = rec.get("role_breakdown") or {}
    lines = [
        f"Hardware : {hw.get('gpu_name', 'CPU')} ({hw.get('vram_gb', 0)} GB VRAM, {hw.get('ram_gb', 0)} GB RAM, tier={hw.get('tier')})",
        f"Catalog  : {cat.get('total_models', 0)} models ({cat.get('openrouter_count', 0)} OpenRouter/cloud, {cat.get('local_count', 0)} local)",
        f"Est Cost : ${est.get('weekly_usd', 0):.2f}/wk (${est.get('monthly_usd', 0):.2f}/mo, fit={est.get('budget_fit')}, {est.get('savings_vs_all_flagship_pct', 0)}% below all-flagship)",
        "",
    ]
    for role in ("alpha", "beta", "pup", "reviewer", "scout"):
        info = rb.get(role) or {}
        alts = ", ".join(a.get("route_key", "") for a in (info.get("alternatives") or [])[:2])
        lines.append(f"  {role.title():<9} -> {info.get('route_key', '?')} (${info.get('weekly_cost_usd', 0):.2f}/wk)" + (f" [alts: {alts}]" if alts else ""))
    print(box(t, "SMART PACK ADVISOR RECOMMENDATION", lines, color_fn=t.emerald))


def install_init_skill(dry_run: bool = False) -> tuple[bool, str]:
    """Install skills/init/SKILL.md to ~/.claude/skills/init/SKILL.md."""
    src = REPO_DIR / "skills" / "init" / "SKILL.md"
    dst_dir = Path.home() / ".claude" / "skills" / "init"
    dst = dst_dir / "SKILL.md"
    if not src.exists():
        return False, f"missing source skill at {src}"

    desired = src.read_text(encoding="utf-8")
    if dst.exists():
        try:
            if dst.read_text(encoding="utf-8") == desired:
                return True, "init skill already up to date"
        except Exception:
            pass

    if dry_run:
        return True, f"would install init skill -> {dst}"

    dst_dir.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = dst_dir / f"SKILL.md.bak-{stamp}"
        shutil.copy2(dst, backup)
    dst.write_text(desired, encoding="utf-8", newline="\n")
    return True, f"installed init skill -> {dst}"


def install_all_skills(
    dry_run: bool = False,
    *,
    repo_dir: str | os.PathLike[str] | None = None,
    claude_home: str | os.PathLike[str] | None = None,
    gemini_config: str | os.PathLike[str] | None = None,
    codex_home: str | os.PathLike[str] | None = None,
    targets: list[str] | None = None,
    all_targets: bool = False,
) -> tuple[bool, str]:
    """Sync all canonical skills/* across Claude Code, Antigravity, and Codex via scripts/sync-skills.py.

    Isolation: when ``claude_home`` is given explicitly without any other
    provider override, only the ``claude`` target is synced so a hermetic run
    never touches the live ``~/.gemini`` / ``~/.codex``.
    """
    resolved_repo = Path(repo_dir) if repo_dir else REPO_DIR
    sync_script = resolved_repo / "scripts" / "sync-skills.py"
    if not sync_script.is_file():
        return False, f"missing skill sync script at {sync_script}"
    cmd = [sys.executable, str(sync_script), "--repo", str(resolved_repo), "--json"]
    if claude_home:
        cmd += ["--claude-home", str(claude_home)]
    if gemini_config:
        cmd += ["--gemini-config", str(gemini_config)]
    if codex_home:
        cmd += ["--codex-home", str(codex_home)]
    for target in targets or []:
        cmd += ["--targets", str(target)]
    if all_targets:
        cmd.append("--all-targets")
    if claude_home and not (gemini_config or codex_home or targets or all_targets):
        # Hermetic isolation: never fan out to a live ~/.gemini / ~/.codex.
        cmd += ["--targets", "claude"]
    if dry_run:
        cmd.append("--dry-run")
    rc, out = run_quiet(cmd, timeout=60)
    if rc != 0:
        return False, f"sync-skills failed (exit {rc}): {(out or '').strip()[:240]}"
    try:
        report = json.loads(out or "{}")
    except Exception:
        return True, "synced skills across providers"
    synced_targets = ", ".join(report.get("targets") or []) or "providers"
    skills = report.get("skills") or []
    return True, f"synced {len(skills)} skill(s) across {synced_targets}"


def install_thread_preview_skill(dry_run: bool = False) -> tuple[bool, str]:
    """Install skills/thread-preview/SKILL.md to ~/.claude/skills/thread-preview/ with local script path."""
    src = REPO_DIR / "skills" / "thread-preview" / "SKILL.md"
    dst_dir = Path.home() / ".claude" / "skills" / "thread-preview"
    dst = dst_dir / "SKILL.md"
    if not src.exists():
        return False, f"missing source skill at {src}"

    script_path = (REPO_DIR / "scripts" / "set-preview.py").as_posix()
    desired = src.read_text(encoding="utf-8").replace("<wolfepack-path>/scripts/set-preview.py", script_path)
    desired = desired.replace("<wolfepack-path>", REPO_DIR.as_posix())

    if dst.exists():
        try:
            if dst.read_text(encoding="utf-8") == desired:
                return True, "thread-preview skill already up to date"
        except Exception:
            pass

    if dry_run:
        return True, f"would install thread-preview skill -> {dst}"

    dst_dir.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = dst_dir / f"SKILL.md.bak-{stamp}"
        shutil.copy2(dst, backup)
    dst.write_text(desired, encoding="utf-8", newline="\n")
    return True, f"installed thread-preview skill -> {dst}"


def install_spend_guard_hook(dry_run: bool = False) -> tuple[bool, str]:
    """Backward-compatible wrapper: stages all shipped hooks (spend-guard included).

    Historically this installed only ``wolfeden-spend-guard.py`` and registered
    the UserPromptSubmit hook in ``~/.claude/settings.json``. It now delegates
    to :func:`install_hooks`, which installs the same hook (idempotently, same
    command string and timeout) plus the project-fence and Windows
    block-python-stdin hooks. Existing user hooks, env and permissions are
    never clobbered.
    """
    return install_hooks(dry_run=dry_run)


# --- Unified OOB bootstrap ----------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write ``text`` to ``path``: UTF-8 without BOM, LF endings.

    Writes to a sibling temp file in the same directory and swaps it in with
    ``os.replace`` so readers never observe a half-written JSON/Markdown file.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _resolve_bootstrap_paths(
    *,
    repo_dir: str | os.PathLike[str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    claude_home: str | os.PathLike[str] | None = None,
    gemini_config: str | os.PathLike[str] | None = None,
    codex_home: str | os.PathLike[str] | None = None,
    wolfepack_dir: str | os.PathLike[str] | None = None,
    memory_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Path | None]:
    """Resolve bootstrap target paths with strict hermetic-isolation rules.

    - ``home_dir`` given: every default derives inside it, so an isolated run
      never touches the real ``~/.claude``, ``~/.gemini`` or ``~/.codex``.
      ``codex_home`` is only derived when ``<home_dir>/.codex`` already exists.
    - else ``claude_home`` given: ``wolfepack_dir`` / ``memory_dir`` derive
      beside it; ``gemini_config`` / ``codex_home`` stay ``None`` unless passed
      explicitly (again so isolated runs never touch real provider homes).
    - else: ``CLAUDE_HOME`` / ``GEMINI_CONFIG_DIR`` / ``CODEX_HOME`` /
      ``WOLFEPACK_DIR`` / ``WOLFEPACK_MEMORY_DIR`` env vars or ``Path.home()``.
    """

    def _p(value) -> Path | None:
        if value is None:
            return None
        text = str(value).strip()
        return Path(text).expanduser() if text else None

    repo = _p(repo_dir) or REPO_DIR
    home = _p(home_dir)

    if home is not None:
        claude = _p(claude_home) or home / ".claude"
        gemini = _p(gemini_config) or home / ".gemini" / "config"
        codex = _p(codex_home)
        if codex is None and (home / ".codex").is_dir():
            codex = home / ".codex"
        wolfepack = _p(wolfepack_dir) or home / ".wolfepack"
        memory = _p(memory_dir) or wolfepack / "memory"
        return {
            "repo_dir": repo,
            "home_dir": home,
            "claude_home": claude,
            "gemini_config": gemini,
            "codex_home": codex,
            "wolfepack_dir": wolfepack,
            "memory_dir": memory,
        }

    claude_explicit = _p(claude_home)
    if claude_explicit is not None:
        wolfepack = _p(wolfepack_dir) or claude_explicit.parent / ".wolfepack"
        memory = _p(memory_dir) or wolfepack / "memory"
        return {
            "repo_dir": repo,
            "home_dir": None,
            "claude_home": claude_explicit,
            "gemini_config": _p(gemini_config),
            "codex_home": _p(codex_home),
            "wolfepack_dir": wolfepack,
            "memory_dir": memory,
        }

    # Live defaults: explicit parameters, then env vars, then the real home.
    home_real = Path.home()
    claude_env = os.environ.get("CLAUDE_HOME", "").strip()
    gemini_env = os.environ.get("GEMINI_CONFIG_DIR", "").strip()
    codex_env = os.environ.get("CODEX_HOME", "").strip()
    wp_env = os.environ.get("WOLFEPACK_DIR", "").strip()
    mem_env = os.environ.get("WOLFEPACK_MEMORY_DIR", "").strip()
    claude = claude_explicit or (Path(claude_env).expanduser() if claude_env else home_real / ".claude")
    gemini = _p(gemini_config) or (Path(gemini_env).expanduser() if gemini_env else home_real / ".gemini" / "config")
    codex = _p(codex_home)
    if codex is None:
        if codex_env:
            codex = Path(codex_env).expanduser()
        elif (home_real / ".codex").is_dir():
            codex = home_real / ".codex"
    wolfepack = _p(wolfepack_dir) or (Path(wp_env).expanduser() if wp_env else home_real / ".wolfepack")
    memory = _p(memory_dir) or (Path(mem_env).expanduser() if mem_env else wolfepack / "memory")
    return {
        "repo_dir": repo,
        "home_dir": home_real,
        "claude_home": claude,
        "gemini_config": gemini,
        "codex_home": codex,
        "wolfepack_dir": wolfepack,
        "memory_dir": memory,
    }


def _load_settings_dict(settings_path: Path) -> tuple[dict[str, object] | None, str | None]:
    """Parse a settings file into a dict.

    Returns ``(settings, None)`` when the file is missing or parses cleanly,
    and ``(None, error)`` when it exists but cannot be understood. An existing
    unparseable file is never overwritten by callers.
    """
    if not settings_path.is_file():
        return {}, None
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except Exception:
        return None, f"could not parse existing {settings_path}"
    if not isinstance(data, dict):
        return None, f"could not parse existing {settings_path}"
    return data, None


def _hook_command_registered(settings_path: Path, basename: str) -> bool:
    """True when any registered hook command under ``settings_path`` mentions ``basename``.

    Missing or corrupt files simply answer ``False`` (status is informational).
    """
    try:
        settings, err = _load_settings_dict(Path(settings_path))
        if err or not isinstance(settings, dict):
            return False
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict):
            return False
        for groups in hooks.values():
            if not isinstance(groups, list):
                continue
            for entry in groups:
                if not isinstance(entry, dict):
                    continue
                entries = entry.get("hooks")
                if not isinstance(entries, list):
                    continue
                for h in entries:
                    if isinstance(h, dict) and basename in str(h.get("command") or ""):
                        return True
    except Exception:
        return False
    return False


def _hook_group_exists(hooks: dict, event: str, basename: str) -> bool:
    """True when ``hooks[event]`` already registers a command mentioning ``basename``."""
    groups = hooks.get(event)
    if not isinstance(groups, list):
        return False
    for entry in groups:
        if not isinstance(entry, dict):
            continue
        entries = entry.get("hooks")
        if not isinstance(entries, list):
            continue
        for h in entries:
            if isinstance(h, dict) and basename in str(h.get("command") or ""):
                return True
    return False


def _hook_specs(*, is_windows: bool) -> list[tuple[str, str, str, str]]:
    """Shipped hooks for this platform: (repo-relative source, scripts/ basename, event, matcher)."""
    specs = [spec for spec in HOOK_SPECS if spec[1] != "block-python-stdin.py" or is_windows]
    return list(specs)


def install_hooks(
    dry_run: bool = False,
    *,
    repo_dir: str | os.PathLike[str] | None = None,
    claude_home: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
) -> tuple[bool, str]:
    """Ship the repo's hooks into ``<claude_home>/scripts`` and register them in ``settings.json``.

    Idempotent (dedupes by script basename inside existing command strings),
    non-destructive (user hooks, ``env``, ``apiKeyHelper`` and ``permissions``
    all survive), and refuses to touch a ``settings.json`` it cannot parse --
    it never overwrites one. ``dry_run`` writes zero files.

    Registered hooks:
      - ``packages/wolfeden/spend-guard-hook.py`` -> ``wolfeden-spend-guard.py``
        (UserPromptSubmit, timeout 5)
      - ``hooks/project-fence-hook.py`` -> ``project-fence-hook.py``
        (PreToolUse, matcher Edit|Write|MultiEdit|NotebookEdit|Read|Glob|Grep|Bash, timeout 5)
      - Windows only: ``hooks/block-python-stdin.py`` -> ``block-python-stdin.py``
        (PreToolUse, matcher Bash, timeout 5)
    """
    resolved_repo = Path(repo_dir) if repo_dir else REPO_DIR
    resolved_claude = _resolve_bootstrap_paths(claude_home=claude_home).get("claude_home") or (Path.home() / ".claude")
    if is_windows is None:
        is_windows = platform.system() == "Windows"

    specs = _hook_specs(is_windows=is_windows)
    available = [
        (resolved_repo / Path(rel), dst_name, event, matcher)
        for rel, dst_name, event, matcher in specs
        if (resolved_repo / Path(rel)).is_file()
    ]
    if not available:
        return False, "no hook sources found in repo (spend-guard, project-fence, block-python-stdin)"

    settings_path = Path(resolved_claude) / "settings.json"
    scripts_dir = Path(resolved_claude) / "scripts"

    settings, err = _load_settings_dict(settings_path)
    if err:
        return False, err
    assert settings is not None
    if "hooks" in settings:
        hooks = settings["hooks"]
        if not isinstance(hooks, dict):
            return False, f"unexpected hooks format in {settings_path}"
    else:
        hooks = {}

    staged: list[str] = []
    registered: list[str] = []
    for src, dst_name, event, matcher in available:
        dst = scripts_dir / dst_name
        try:
            same = dst.is_file() and dst.read_bytes() == src.read_bytes()
        except OSError:
            same = False
        if not same:
            staged.append(dst_name)
            if not dry_run:
                scripts_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        if not _hook_group_exists(hooks, event, dst_name):
            group: dict[str, object] = {
                "hooks": [{"type": "command", "command": f'python "{dst.as_posix()}"', "timeout": 5}]
            }
            if matcher:
                group["matcher"] = matcher
            event_list = hooks.get(event)
            if event_list is None:
                event_list = []
            elif not isinstance(event_list, list):
                return False, f"unexpected hooks format in {settings_path}"
            event_list.append(group)
            hooks[event] = event_list
            registered.append(f"{event}:{dst_name}")

    if dry_run:
        parts: list[str] = []
        if staged:
            parts.append(f"would stage {len(staged)} hook script(s) into {scripts_dir} ({', '.join(staged)})")
        if registered:
            parts.append(f"would register {len(registered)} hook(s) in {settings_path} ({', '.join(registered)})")
        if not parts:
            parts.append(f"{len(available)} hook(s) already staged & registered; left alone")
        return True, "dry run: " + "; ".join(parts)

    if registered:
        settings["hooks"] = hooks
        _atomic_write_text(settings_path, json.dumps(settings, indent=2) + "\n")
    if staged or registered:
        detail = (
            f"staged {len(staged)} hook script(s) into {scripts_dir}; "
            f"registered {len(registered)} in {settings_path}"
        )
    else:
        detail = f"{len(available)} hook(s) already staged & registered; left alone"
    return True, detail


def seed_den_lead_config(dry_run: bool = False, *, wolfepack_dir: str | os.PathLike[str] | None = None) -> tuple[bool, str]:
    """Seed the starter Den Lead config at ``<wolfepack_dir>/den-lead.json``. Never overwrites."""
    resolved = _resolve_bootstrap_paths(wolfepack_dir=wolfepack_dir)
    wp_dir = Path(resolved["wolfepack_dir"]) if resolved.get("wolfepack_dir") else Path.home() / ".wolfepack"
    dst = wp_dir / "den-lead.json"
    if dst.exists():
        return True, f"den-lead.json already exists; left alone -> {dst}"
    if dry_run:
        return True, f"would seed starter Den Lead config -> {dst}"
    text = json.dumps(DEFAULT_DEN_LEAD_CONFIG, indent=2) + "\n"
    _atomic_write_text(dst, text)
    return True, f"seeded starter Den Lead config -> {dst}"


def seed_starter_permissions(dry_run: bool = False, *, claude_home: str | os.PathLike[str] | None = None) -> tuple[bool, str]:
    """Seed the safe headless permissions preset into ``<claude_home>/settings.json``.

    Never touches an existing ``permissions`` key, and never overwrites a
    ``settings.json`` it cannot parse. All other settings keys survive.
    """
    resolved = _resolve_bootstrap_paths(claude_home=claude_home)
    ch = Path(resolved["claude_home"]) if resolved.get("claude_home") else Path.home() / ".claude"
    settings_path = ch / "settings.json"
    settings, err = _load_settings_dict(settings_path)
    if err:
        return False, f"{err}; permissions left untouched"
    assert settings is not None
    if "permissions" in settings:
        return True, f"permissions already configured; left alone -> {settings_path}"
    if dry_run:
        return True, f"would seed safe starter headless permissions -> {settings_path}"
    settings["permissions"] = {"allow": list(STARTER_PERMISSIONS_ALLOW), "deny": list(STARTER_PERMISSIONS_DENY)}
    _atomic_write_text(settings_path, json.dumps(settings, indent=2) + "\n")
    return True, f"seeded safe starter headless permissions -> {settings_path}"


def check_howl_binary(
    *,
    repo_dir: str | os.PathLike[str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    howl_bin: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Locate the ``howl`` CLI without running it. Non-fatal: always returns ``ok=True``.

    Checks (in order): explicit ``howl_bin``, PATH, the user install dir
    (``%LOCALAPPDATA%\\wolfepack\\bin\\howl.exe`` on Windows / ``~/.local/bin/howl``
    elsewhere -- or the same layout inside ``home_dir`` when given), and the
    repo build dir ``<repo_dir>/packages/howl/bin/howl(.exe)``. Also reports
    whether the Go toolchain is available for a local build.
    """
    is_win = platform.system() == "Windows"
    bin_name = "howl.exe" if is_win else "howl"
    repo = Path(repo_dir) if repo_dir else REPO_DIR

    candidates: list[tuple[str, Path]] = []
    if howl_bin:
        candidates.append(("explicit", Path(howl_bin)))
    on_path = shutil.which("howl")
    if on_path:
        candidates.append(("PATH", Path(on_path)))
    if home_dir is not None:
        home = Path(home_dir)
        if is_win:
            install_bin = home / "AppData" / "Local" / "wolfepack" / "bin" / bin_name
        else:
            install_bin = home / ".local" / "bin" / bin_name
        candidates.append(("install dir", install_bin))
    elif is_win:
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
        candidates.append(("install dir", base / "wolfepack" / "bin" / bin_name))
    else:
        candidates.append(("install dir", Path.home() / ".local" / "bin" / bin_name))
    prebuilt = repo / "packages" / "howl" / "bin" / bin_name
    candidates.append(("repo build", prebuilt))

    found_path = ""
    found_source = ""
    for source, cand in candidates:
        if cand.is_file():
            found_path, found_source = str(cand), source
            break

    go_available = shutil.which("go") is not None
    prebuilt_path = str(prebuilt) if prebuilt.is_file() else ""
    if found_path:
        status = "ok"
        detail = f"howl found at {found_path} ({found_source})"
        hint = ""
    else:
        status = "missing"
        detail = "howl binary not found on PATH, in the install dir, or in the repo build dir"
        hint = (
            f"Go is on PATH: build it with `go build -o {bin_name} ./cmd/howl` inside packages/howl, or run scripts/build-howl"
            if go_available
            else "install the Go toolchain (or a released howl binary), then build packages/howl via scripts/build-howl"
        )
    return {
        "ok": True,
        "installed": bool(found_path),
        "path": found_path,
        "prebuilt_path": prebuilt_path,
        "go_available": go_available,
        "status": status,
        "detail": detail,
        "hint": hint,
    }


def check_beads_cli(*, repo_dir: str | os.PathLike[str] | None = None, project_dir: str | os.PathLike[str] | None = None) -> dict[str, object]:
    """Detect the Beads CLI (``bd``) and an initialized ``.beads/`` store. Non-fatal."""
    bd_path = shutil.which("bd") or ""
    repo = Path(repo_dir) if repo_dir else REPO_DIR
    beads_dir = ""
    for base in (project_dir, repo):
        if not base:
            continue
        cand = Path(base) / ".beads"
        if cand.is_dir():
            beads_dir = str(cand)
            break
    if bd_path and beads_dir:
        status = "ok"
        detail = f"bd at {bd_path}; .beads initialized at {beads_dir}"
        hint = ""
    elif bd_path:
        status = "warning"
        detail = "bd found, but no .beads/ in the project dir or repo root"
        hint = "run 'bd init' in your project repo for WolfeDen Tasks"
    else:
        status = "missing"
        detail = "Beads CLI (bd) not found on PATH"
        hint = "install Beads (bd), then run 'bd init' in your project repo for WolfeDen Tasks"
    return {
        "ok": True,
        "installed": bool(bd_path),
        "path": bd_path,
        "beads_initialized": bool(beads_dir),
        "beads_dir": beads_dir,
        "status": status,
        "detail": detail,
        "hint": hint,
    }


def sync_memory_all_providers(
    dry_run: bool = False,
    *,
    repo_dir: str | os.PathLike[str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    memory_dir: str | os.PathLike[str] | None = None,
    claude_home: str | os.PathLike[str] | None = None,
    gemini_config: str | os.PathLike[str] | None = None,
    codex_home: str | os.PathLike[str] | None = None,
    targets: list[str] | None = None,
    all_targets: bool = False,
) -> tuple[bool, str]:
    """Sync canonical USER.md + MEMORY.md across providers via scripts/sync-memory.py.

    Isolation: when ``claude_home`` is given explicitly without any other
    provider/store override, only the ``claude`` target is synced so a hermetic
    run never touches the live ``~/.gemini`` / ``~/.codex``.
    """
    resolved_repo = Path(repo_dir) if repo_dir else REPO_DIR
    sync_script = resolved_repo / "scripts" / "sync-memory.py"
    if not sync_script.is_file():
        return False, f"missing memory sync script at {sync_script}"
    cmd = [sys.executable, str(sync_script), "--repo", str(resolved_repo), "--json"]
    if home_dir:
        cmd += ["--home", str(home_dir)]
    if memory_dir:
        cmd += ["--memory-dir", str(memory_dir)]
    if claude_home:
        cmd += ["--claude-home", str(claude_home)]
    if gemini_config:
        cmd += ["--gemini-config", str(gemini_config)]
    if codex_home:
        cmd += ["--codex-home", str(codex_home)]
    for target in targets or []:
        cmd += ["--targets", str(target)]
    if all_targets:
        cmd.append("--all-targets")
    if claude_home and not (home_dir or memory_dir or gemini_config or codex_home or targets or all_targets):
        # Hermetic isolation: never fan out to a live ~/.gemini / ~/.codex.
        cmd += ["--targets", "claude"]
    if dry_run:
        cmd.append("--dry-run")
    rc, out = run_quiet(cmd, timeout=60)
    if rc != 0:
        return False, f"sync-memory failed (exit {rc}): {(out or '').strip()[:240]}"
    try:
        report = json.loads(out or "{}")
    except Exception:
        return True, "synced bounded memory across providers"
    written = report.get("written") or []
    return True, f"synced bounded memory to {len(written)} provider(s)"


def run_unified_bootstrap(
    *,
    dry_run: bool = False,
    repo_dir: str | os.PathLike[str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    claude_home: str | os.PathLike[str] | None = None,
    gemini_config: str | os.PathLike[str] | None = None,
    codex_home: str | os.PathLike[str] | None = None,
    wolfepack_dir: str | os.PathLike[str] | None = None,
    memory_dir: str | os.PathLike[str] | None = None,
    project_dir: str | os.PathLike[str] | None = None,
    all_targets: bool = False,
) -> list[dict[str, object]]:
    """Run the unified 7-step first-run checklist and return one dict per step.

    Mirrors ``packages/howl/internal/setupcmd/setup.go``. Every step is
    non-fatal; the list is returned in order with per-step ``ok``/``detail``:
    howl_binary, beads_cli, skills_sync, hooks_install, den_lead_config,
    starter_permissions, memory_sync.

    When ``home_dir`` or ``claude_home`` is given the run is hermetic: every
    provider target is resolved inside the given directories and passed
    explicitly, so nothing under the real home is ever read or written.
    """
    resolved = _resolve_bootstrap_paths(
        repo_dir=repo_dir,
        home_dir=home_dir,
        claude_home=claude_home,
        gemini_config=gemini_config,
        codex_home=codex_home,
        wolfepack_dir=wolfepack_dir,
        memory_dir=memory_dir,
    )
    resolved_repo = Path(resolved["repo_dir"]) if resolved.get("repo_dir") else REPO_DIR
    isolated = home_dir is not None or claude_home is not None

    # Provider fan-out targets: when isolated, name them explicitly so the
    # child scripts never auto-detect providers under the real home.
    if isolated:
        if all_targets:
            fan_targets: list[str] | None = ["claude", "antigravity", "codex"]
        else:
            fan_targets = ["claude"]
            if resolved.get("gemini_config") is not None:
                fan_targets.append("antigravity")
            if resolved.get("codex_home") is not None:
                fan_targets.append("codex")
    else:
        fan_targets = None

    steps: list[dict[str, object]] = []

    hw = check_howl_binary(repo_dir=resolved_repo, home_dir=home_dir)
    steps.append({"step": "howl_binary", **hw})

    bd = check_beads_cli(repo_dir=resolved_repo, project_dir=project_dir)
    steps.append({"step": "beads_cli", **bd})

    if isolated:
        skill_kwargs: dict[str, object] = {
            "claude_home": resolved.get("claude_home"),
            "gemini_config": resolved.get("gemini_config"),
            "codex_home": resolved.get("codex_home"),
            "targets": fan_targets,
        }
        mem_kwargs: dict[str, object] = {
            "home_dir": home_dir,
            "memory_dir": resolved.get("memory_dir"),
            "claude_home": resolved.get("claude_home"),
            "gemini_config": resolved.get("gemini_config"),
            "codex_home": resolved.get("codex_home"),
            "targets": fan_targets,
        }
    else:
        skill_kwargs = {"claude_home": claude_home, "gemini_config": gemini_config, "codex_home": codex_home}
        mem_kwargs = {
            "home_dir": home_dir,
            "memory_dir": memory_dir,
            "claude_home": claude_home,
            "gemini_config": gemini_config,
            "codex_home": codex_home,
        }

    ok_skills, msg_skills = install_all_skills(dry_run=dry_run, repo_dir=resolved_repo, all_targets=all_targets, **skill_kwargs)  # type: ignore[arg-type]
    steps.append({"step": "skills_sync", "ok": ok_skills, "detail": msg_skills})

    ok_hooks, msg_hooks = install_hooks(dry_run=dry_run, repo_dir=resolved_repo, claude_home=resolved.get("claude_home"))
    steps.append({"step": "hooks_install", "ok": ok_hooks, "detail": msg_hooks})

    ok_den, msg_den = seed_den_lead_config(dry_run=dry_run, wolfepack_dir=resolved.get("wolfepack_dir"))
    steps.append({"step": "den_lead_config", "ok": ok_den, "detail": msg_den})

    ok_perm, msg_perm = seed_starter_permissions(dry_run=dry_run, claude_home=resolved.get("claude_home"))
    steps.append({"step": "starter_permissions", "ok": ok_perm, "detail": msg_perm})

    ok_mem, msg_mem = sync_memory_all_providers(
        dry_run=dry_run, repo_dir=resolved_repo, all_targets=all_targets, **mem_kwargs  # type: ignore[arg-type]
    )
    steps.append({"step": "memory_sync", "ok": ok_mem, "detail": msg_mem})

    return steps


def ensure_wolf_icon_ico(dry_run: bool = False) -> Path | None:
    """Create packages/wolfeden/assets/wolf-icon.ico from wolf-icon-192.png if needed."""
    assets_dir = WOLFEDEN_DIR / "assets"
    ico_path = assets_dir / "wolf-icon.ico"
    if ico_path.is_file():
        return ico_path
    png_path = assets_dir / "wolf-icon-192.png"
    if not png_path.is_file() or dry_run:
        return ico_path if ico_path.is_file() else None
    png = png_path.read_bytes()
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 192, 192, 0, 0, 1, 32, len(png), 22)
    ico_path.write_bytes(header + entry + png)
    return ico_path


def install_desktop_app_shortcuts(
    create_desktop: bool = True,
    create_startup: bool = False,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Create standalone Edge/Chrome app-mode shortcuts that auto-start WolfeDen server first."""
    sys_name = platform.system()
    if sys_name == "Windows":
        vbs_path = WOLFEDEN_DIR / "launch-wolfeden.vbs"
        if not vbs_path.is_file():
            return False, f"missing Windows launcher at {vbs_path}"
        ico_path = ensure_wolf_icon_ico(dry_run=dry_run)
        icon_loc = f"{ico_path},0" if ico_path and (ico_path.is_file() or dry_run) else ""
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        targets = [appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "WolfeDen.lnk"]
        if create_desktop:
            desk = Path.home() / "Desktop"
            onedrive_desk = Path.home() / "OneDrive" / "Desktop"
            desk_dir = onedrive_desk if (onedrive_desk.is_dir() and not (desk / "desktop.ini").is_file()) else desk
            targets.append(desk_dir / "WolfeDen.lnk")
        if create_startup:
            targets.append(appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "WolfeDen.lnk")
        if dry_run:
            return True, "would create app shortcuts: " + ", ".join(str(p) for p in targets)
        wscript = str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "wscript.exe")
        vbs_q = json.dumps(str(vbs_path))
        wd_q = json.dumps(str(WOLFEDEN_DIR))
        icon_q = json.dumps(icon_loc)
        wscript_q = json.dumps(wscript)
        ps_lines = ["$shell = New-Object -ComObject WScript.Shell"]
        for lp in targets:
            lp.parent.mkdir(parents=True, exist_ok=True)
            lp_q = json.dumps(str(lp))
            ps_lines.extend([
                f"$sc = $shell.CreateShortcut({lp_q})",
                f"$sc.TargetPath = {wscript_q}",
                f"$sc.Arguments = {vbs_q}",
                f"$sc.WorkingDirectory = {wd_q}",
                "$sc.Description = \"Start WolfeDen server and open WolfeDen web app\"",
            ])
            if icon_loc:
                ps_lines.append(f"$sc.IconLocation = {icon_q}")
            ps_lines.append("$sc.Save()")
        rc, out = run_quiet(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "; ".join(ps_lines)], timeout=20)
        if rc != 0:
            return False, f"shortcut creation failed: {out}"
        return True, "created WolfeDen app shortcuts -> " + ", ".join(p.name for p in targets)

    launcher_cmd = (
        f'python3 -c "import urllib.request,subprocess,time,sys;'
        f"u='http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT}/';"
        f"ok=False\ntry:\n ok=urllib.request.urlopen(u,timeout=1.5).status<400\nexcept Exception: pass\n"
        f"if not ok: subprocess.Popen([sys.executable,{json.dumps(str(WOLFEDEN_DIR / 'server.py'))},'--port','{DEFAULT_WOLFEDEN_PORT}'],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        f'for _ in range(40):\n try:\n  if urllib.request.urlopen(u,timeout=1).status<400: break\n except Exception: time.sleep(0.2)\n"'
    )
    if sys_name == "Darwin":
        app_cmd = Path.home() / "Applications" / "WolfeDen.command"
        if dry_run:
            return True, f"would create macOS launcher -> {app_cmd}"
        app_cmd.parent.mkdir(parents=True, exist_ok=True)
        script = (
            "#!/usr/bin/env bash\n"
            f"{launcher_cmd}\n"
            f'if [ -d "/Applications/Microsoft Edge.app" ]; then\n'
            f'  open -na "Microsoft Edge" --args --app="http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT}/"\n'
            f'elif [ -d "/Applications/Google Chrome.app" ]; then\n'
            f'  open -na "Google Chrome" --args --app="http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT}/"\n'
            f"else\n"
            f'  open "http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT}/"\n'
            f"fi\n"
        )
        app_cmd.write_text(script, encoding="utf-8", newline="\n")
        app_cmd.chmod(app_cmd.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
        return True, f"created macOS app launcher -> {app_cmd}"

    desktop_file = Path.home() / ".local" / "share" / "applications" / "wolfeden.desktop"
    if dry_run:
        return True, f"would create desktop entry -> {desktop_file}"
    desktop_file.parent.mkdir(parents=True, exist_ok=True)
    helper_sh = Path.home() / ".local" / "bin" / "wolfeden-app"
    helper_sh.parent.mkdir(parents=True, exist_ok=True)
    helper_sh.write_text(
        "#!/usr/bin/env bash\n"
        f"{launcher_cmd}\n"
        "for br in microsoft-edge google-chrome chromium chromium-browser; do\n"
        "  if command -v \"$br\" >/dev/null 2>&1; then\n"
        f"    nohup \"$br\" --app=\"http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT}/\" >/dev/null 2>&1 &\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
        f"xdg-open \"http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT}/\" >/dev/null 2>&1 &\n",
        encoding="utf-8",
        newline="\n",
    )
    helper_sh.chmod(helper_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    icon_png = WOLFEDEN_DIR / "assets" / "wolf-icon-192.png"
    desktop_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=WolfeDen\n"
        "Comment=Start WolfeDen server and open standalone app\n"
        f"Exec={helper_sh}\n"
        f"Icon={icon_png}\n"
        "Terminal=false\n"
        "Categories=Development;Utility;\n",
        encoding="utf-8",
        newline="\n",
    )
    return True, f"created desktop entry -> {desktop_file}"


def run_act3_wolfepack(t: Theme, env: dict[str, object], demo: bool) -> None:
    print_act_header(
        t, 3, 7, "WolfePack: Your Team Playbook",
        "Install Wolfe's global rules, skills, and Beads task workflow into ~/.claude."
    )
    kanban = [
        "  +--------------+--------------+--------------+--------------+",
        "  |    Ready     | In Progress  |  In Review   |     Done     |",
        "  +--------------+--------------+--------------+--------------+",
        "  | [Card #12]   | [Card #11]   | [PR #44]     | [PR #43]     |",
        "  | Add tests    | Fix auth     | DeepSeek ->  | Merged by    |",
        "  |              | (GLM-5.4)    | GLM reviewed | Wolfe!       |",
        "  +--------------+--------------+--------------+--------------+",
    ]
    for line in kanban:
        print(t.cyan(line))
    print()

    if env["wolfepack_installed"]:
        print(t.emerald("  [OK] ~/.claude/wolfepack.config.yaml is already present!"))
    else:
        print("  Running this repo's installer copies CLAUDE.md, Beads & Pack skills,")
        print("  and a starter wolfepack.config.yaml into ~/.claude/ (safely backing up any diffs).\n")

    installer_name = "install.ps1" if env["os"] == "Windows" else "install.sh"
    if demo:
        print(t.dim(f"  [demo] Would offer to run ./{installer_name} from {REPO_DIR}"))
        return

    if ask_yes_no(t, f"Run {installer_name} now?", default=not bool(env["wolfepack_installed"]), demo=demo):
        ok, out = install_wolfepack_base(dry_run=False)
        if ok:
            print(t.emerald("  [OK] WolfePack base installed!"))
        else:
            print(t.rose(f"  Installer output:\n{out}"))
    else:
        print(
            box(
                t,
                "Finish WolfePack Config Anytime",
                [
                    f"1. Run ./{installer_name} in {REPO_DIR}",
                    "2. Fill in ~/.claude/wolfepack.config.yaml (<OWNER>/<REPO> + CI command)",
                    "3. Optional: install Beads (`bd`) and run `bd init` in your project repo",
                ],
                color_fn=t.gold,
            )
        )


def run_act4_ccr(
    t: Theme,
    env: dict[str, object],
    demo: bool,
    default_provider: str | None = None,
) -> tuple[str, str]:
    print_act_header(
        t, 4, 7, "Provider Pack & Pup Brains (CCR + OpenRouter)",
        "Choose your default WolfeDen provider and where packrun Pups run."
    )

    provider_menu = {
        "1": "claude",
        "2": "neon",
        "3": "codex",
        "4": "hybrid",
    }
    reverse_menu = {v: k for k, v in provider_menu.items()}

    if default_provider:
        chosen_provider = default_provider
        if demo:
            print(t.dim(f"  [demo] Would configure default provider '{chosen_provider}' -> {PROFILES_CONFIG_PATH}\n"))
        else:
            ok_p, msg_p = configure_provider_profile(chosen_provider, add_only=False, dry_run=False)
            print(t.emerald(f"  [OK] {msg_p}\n") if ok_p else t.rose(f"  {msg_p}\n"))
    elif not PROFILES_CONFIG_PATH.exists() or not default_provider:
        print("  Choose your first / default provider pack:")
        print(f"    {t.bold('1.')} {t.amber('Claude (Wolfe · Opus)')}          (Recommended: Alpha on Claude sub + Pups)")
        print(f"    {t.bold('2.')} {t.cyan('Neon (Antigravity / Gemini)')}    (Gemini 2.5 Pro / Flash isolated workspace)")
        print(f"    {t.bold('3.')} {t.emerald('Codex (GPT)')}                  (OpenAI GPT-5.4 / Mini isolated workspace)")
        print(f"    {t.bold('4.')} {t.violet('Hybrid Pack')}                  (Claude + Neon + Codex all enabled)")
        cur_active = str(env.get("active_provider") or "")
        default_num = reverse_menu.get(cur_active, "1") if PROFILES_CONFIG_PATH.exists() else "1"
        p_choice = ask(t, "Choose 1, 2, 3, or 4", default=default_num, demo=demo)
        chosen_provider = provider_menu.get(p_choice.strip(), "claude")
        if demo:
            print(t.dim(f"  [demo] Would save default provider '{chosen_provider}' -> {PROFILES_CONFIG_PATH}\n"))
        else:
            ok_p, msg_p = configure_provider_profile(chosen_provider, add_only=False, dry_run=False)
            print(t.emerald(f"  [OK] {msg_p}\n") if ok_p else t.rose(f"  {msg_p}\n"))

    readiness_hints = get_provider_readiness_hints(chosen_provider, env)
    print(
        box(
            t,
            f"PROVIDER READINESS ({chosen_provider.upper()})",
            [f"  * {hint}" for hint in readiness_hints],
            color_fn=t.cyan,
        )
    )
    print()

    chart = [
        "  Weekly spend for heavy multi-agent coding (after your Claude sub):",
        "",
        f"  Raw Claude API (all agents) : {t.rose('####################')} ~$500/wk",
        f"  GLM-5.4 + DeepSeek Hybrid   : {t.emerald('##')}                   ~$15-45/wk",
        f"  Local GPU (RTX 5090 / Mac)  : {t.violet('$0')}                   $0/wk (electricity only)",
    ]
    for line in chart:
        print(line)
    print()

    print("  Pick your Pup routing strategy:")
    print(f"    {t.bold('1.')} {t.emerald('Cloud Flash via OpenRouter')} (Recommended start: fast, ~$15-45/wk, any laptop)")
    print(f"    {t.bold('2.')} {t.violet('Local GPU Only')} ($0/token via Basalt or vLLM; needs 24-32GB+ VRAM / Unified RAM)")
    print(f"    {t.bold('3.')} {t.cyan('Hybrid: OpenRouter + Local GPU')} (Best of both worlds!)")
    choice = ask(t, "Choose 1, 2, or 3", default="3", demo=demo)

    print()
    print(
        box(
            t,
            "IMPORTANT: Protect Your Claude Pro/Max Subscription",
            [
                "When configuring Claude Code Router (CCR):",
                f"  1. {t.rose('DO NOT')} set Effect Scope to 'System default'!",
                "     Leave vanilla `claude` untouched so Wolfe (Opus) stays on",
                "     your flat-rate Claude subscription.",
                "  2. Create an isolated profile named `Open Router` (CLI mode).",
                "  3. Map EVERY model slot so Pups never leak to Anthropic API:",
                "       * Default : deepseek/deepseek-v4.1-flash",
                "       * Sonnet  : z-ai/glm-5.3-flash",
                "       * Opus    : z-ai/glm-5.4",
                "       * Haiku   : deepseek/deepseek-v4.1-flash (or local Qwen4!)",
                "       * Fable   : z-ai/glm-5.4",
                "  4. Uncheck any `claude-*` models in the Allowed list.",
            ],
            color_fn=t.rose,
        )
    )

    if env["settings_override"]:
        print()
        print(
            box(
                t,
                "WARNING: ~/.claude/settings.json Currently Has a CCR Override",
                [
                    "Your vanilla `claude` command has `ANTHROPIC_BASE_URL` or",
                    "`apiKeyHelper` set, which routes your main sessions through CCR.",
                    "Open CCR -> Restore original settings if you want `claude`",
                    "to use your Claude Pro/Max subscription directly.",
                ],
                color_fn=t.amber,
            )
        )

    if not env["ccr_found"]:
        print()
        print(t.gold("  Install CCR: ") + t.bold("npm install -g @musistudio/claude-code-router@latest") + t.dim(" (or desktop app)"))
        print(t.gold("  Open CCR UI: ") + t.bold("ccr ui") + t.dim(" -> add OpenRouter provider -> save profile"))
    return choice, chosen_provider


def run_act5_install_skill(t: Theme, demo: bool) -> None:
    print_act_header(
        t, 5, 7, "Install the `delegate-worker` Skill",
        "Teaches Alpha (Wolfe) & Beta agents how and when to dispatch Pups via packrun."
    )
    src = REPO_DIR / "skills" / "delegate-worker" / "SKILL.md"
    dst = Path.home() / ".claude" / "skills" / "delegate-worker" / "SKILL.md"

    print(f"  Source : {src}")
    print(f"  Target : {dst}")
    print("  (packrun.ps1 path is rewritten to your local repo automatically.)\n")

    if demo:
        print(t.dim("  [demo] Would run the unified bootstrap: skills, hooks, presets, memory sync"))
        return

    if not ask_yes_no(t, "Install/update the `delegate-worker` skill now?", default=True, demo=demo):
        print(t.gold("  Skipped. You can copy skills/delegate-worker/SKILL.md anytime."))
        return

    # Unified bootstrap: skills across providers, shipped hooks, Den Lead config,
    # starter permissions and bounded memory sync -- all idempotent, non-fatal.
    for step in run_unified_bootstrap(dry_run=False):
        label = str(step.get("step") or "?")
        detail = str(step.get("detail") or "")
        if bool(step.get("ok")):
            print(t.emerald(f"  [OK] {label}: {detail}"))
        else:
            print(t.rose(f"  [ERR] {label}: {detail}"))
        hint = str(step.get("hint") or "")
        if hint:
            print(t.dim(f"       hint: {hint}"))


def run_act6_local_gpu(t: Theme, env: dict[str, object], strategy: str) -> None:
    print_act_header(
        t, 6, 7, "Local GPU Bonus (Basalt / vLLM + AI Jargon)",
        "Run $0/token local models on your own GPU or Mac Studio."
    )
    print(
        box(
            t,
            "JARGON DECODER #3: Context, Quantization & MoE",
            [
                f"{t.bold('Context Window:')} How much code + chat history fits in working",
                "  memory at once. Agents need 64k-131k+ tokens (start-vllm.ps1",
                "  runs 64k; Basalt defaults to 256k).",
                "",
                f"{t.bold('Quantization (4-bit / NVFP4):')} Compresses model weights from 16-bit",
                "  to 4-bit so big smart models fit in 32GB VRAM with minimal quality",
                "  loss. On RTX 5090, NVFP4 runs natively on Blackwell Tensor Cores.",
                "",
                f"{t.bold('MoE (Mixture-of-Experts):')} E.g. Qwen4-35B-A3B has 35B total",
                "  knowledge parameters, but only activates ~3.8B per token — giving",
                "  35B brains at 3B speed!",
                "",
                "  32GB VRAM Budget: [###### Weights ~21GB ######][### 64k KV ###]",
            ],
            color_fn=t.violet,
        )
    )
    print()
    if strategy == "1":
        print(t.dim("  Since you picked Cloud Flash, you can skip local GPU setup for now!"))
    print(f"  * {t.bold('Quick local start (Basalt):')}  powershell -File {REPO_DIR / 'scripts' / 'start-basalt.ps1'}  (port 8085)")
    print(f"  * {t.bold('Parallel Pups (vLLM):')}        powershell -File {PACKRUN_DIR / 'start-vllm.ps1'}  (port 8100)")
    print(f"  * {t.dim('Detected GPU:')} {t.cyan(str(env['gpu']))}")


def run_act7_launchpad(
    t: Theme,
    demo: bool,
    projects_dir: str | None = None,
    auto_update: bool | None = None,
    ngrok_enabled: bool | None = None,
    app_shortcut: bool | None = None,
    active_provider: str | None = None,
) -> None:
    print_act_header(
        t, 7, 7, "Launchpad: Step Into WolfeDen",
        "Start the cozy WolfeDen UI and watch your Alpha, Beta & Pup threads live."
    )
    profiles_cfg = load_profiles_config()
    resolved_provider = active_provider or str(profiles_cfg.get("active_profile_id") or "claude")
    raw_enabled = profiles_cfg.get("enabled_providers")
    enabled_list = (
        [str(p) for p in raw_enabled if str(p).strip()]
        if isinstance(raw_enabled, list) and raw_enabled
        else (["claude", resolved_provider] if resolved_provider in ("neon", "codex") else ["claude"])
    )
    print(f"  {t.bold('Active provider pack:')} {t.cyan(resolved_provider)} {t.dim('(enabled: ' + ', '.join(enabled_list) + ')')}")
    print(t.dim(f"  Add more anytime: python {REPO_DIR / 'setup.py'} --add-provider neon|codex|hybrid\n"))
    suggested = projects_dir or detect_default_projects_dir()
    print(box(t, "WHY ENABLE NGROK REMOTE ACCESS? (OPTIONAL)", [
        f"{t.bold('Check in on your Pack from your phone:')} WolfeDen can launch `ngrok`",
        "alongside the local server and expose your static HTTPS URL anywhere.",
        "  • Review long-running Alpha/Beta threads & approve or send follow-ups on the go",
        "  • Bookmark ONE static domain from your free ngrok dashboard instead of random URLs",
        f"  • Locked down by {t.emerald('OAuth email allow-list')} (defaults to OFF for local privacy)",
    ], color_fn=t.violet))
    print()
    if demo:
        print(t.dim(f"  [demo] Would save WolfeDen default projects directory (default: {suggested}) -> {WOLFEDEN_CONFIG_PATH}"))
        print(t.dim(f"  [demo] Would ask whether to opt into safe fast-forward auto-updates (default: No) -> {WOLFEDEN_CONFIG_PATH}"))
        print(t.dim(f"  [demo] Would offer opt-in ngrok static tunnel + Google/GitHub OAuth allow-list (default: No) -> {WOLFEDEN_CONFIG_PATH}\n"))
    else:
        if projects_dir:
            ok_cfg, msg_cfg = save_wolfeden_config(projects_dir, dry_run=False)
            print((t.emerald(f"  [OK] {msg_cfg}") if ok_cfg else t.rose(f"  {msg_cfg}")))
        else:
            chosen = ask(t, "Default projects directory for WolfeDen (+ Send a Pup)", default=suggested, demo=demo)
            ok_cfg, msg_cfg = save_wolfeden_config(chosen, dry_run=False)
            print((t.emerald(f"  [OK] {msg_cfg}") if ok_cfg else t.rose(f"  {msg_cfg}")))

        if auto_update is not None:
            ok_au, msg_au = save_auto_update_config(auto_update, dry_run=False)
            print((t.emerald(f"  [OK] {msg_au}\n") if ok_au else t.rose(f"  {msg_au}\n")))
        else:
            cur_au = bool(load_wolfeden_config().get("auto_update", False))
            opt_in = ask_yes_no(
                t,
                "Enable automatic updates for WolfePack (safe fast-forward pulls from main)?",
                default=cur_au,
                demo=demo,
            )
            ok_au, msg_au = save_auto_update_config(opt_in, dry_run=False)
            print((t.emerald(f"  [OK] {msg_au}\n") if ok_au else t.rose(f"  {msg_au}\n")))

        cfg_now = load_wolfeden_config()
        if ngrok_enabled is not None:
            ok_ng, msg_ng = save_ngrok_config(
                ngrok_enabled,
                domain=str(cfg_now.get("ngrok_domain") or ""),
                oauth_provider=str(cfg_now.get("ngrok_oauth_provider") or "google"),
                oauth_email=str(cfg_now.get("ngrok_oauth_email") or ""),
                dry_run=False,
            )
            print((t.emerald(f"  [OK] {msg_ng}\n") if ok_ng else t.rose(f"  {msg_ng}\n")))
        else:
            cur_ng = bool(cfg_now.get("ngrok_enabled", False))
            want_ng = ask_yes_no(
                t,
                "Enable ngrok remote access when WolfeDen starts? (access on your phone via static domain)",
                default=cur_ng,
                demo=demo,
            )
            if want_ng:
                ng_domain = ask(
                    t,
                    "Static ngrok domain from dashboard.ngrok.com (blank for ephemeral URL)",
                    default=str(cfg_now.get("ngrok_domain") or ""),
                    demo=demo,
                )
                ng_email = ask(
                    t,
                    "Google email to allow through OAuth gate (strongly recommended)",
                    default=str(cfg_now.get("ngrok_oauth_email") or ""),
                    demo=demo,
                )
                ok_ng, msg_ng = save_ngrok_config(True, domain=ng_domain, oauth_provider="google", oauth_email=ng_email, dry_run=False)
                print((t.emerald(f"  [OK] {msg_ng}") if ok_ng else t.rose(f"  {msg_ng}")))
                print(t.gold("  [TIP] Run `ngrok config add-authtoken <TOKEN>` once before starting WolfeDen.\n"))
            else:
                ok_ng, msg_ng = save_ngrok_config(
                    False,
                    domain=str(cfg_now.get("ngrok_domain") or ""),
                    oauth_provider=str(cfg_now.get("ngrok_oauth_provider") or "google"),
                    oauth_email=str(cfg_now.get("ngrok_oauth_email") or ""),
                    dry_run=False,
                )
                print((t.emerald(f"  [OK] {msg_ng}\n") if ok_ng else t.rose(f"  {msg_ng}\n")))

        want_sc = app_shortcut
        if want_sc is None:
            want_sc = ask_yes_no(
                t,
                "Create Start Menu / Desktop app shortcut for WolfeDen (auto-starts server when opened in Edge/Chrome app mode)?",
                default=True,
                demo=demo,
            )
        if want_sc:
            want_startup = ask_yes_no(
                t,
                "Also auto-start WolfeDen when you log in?",
                default=False,
                demo=demo,
            )
            ok_sc, msg_sc = install_desktop_app_shortcuts(create_desktop=True, create_startup=want_startup, dry_run=False)
            print((t.emerald(f"  [OK] {msg_sc}\n") if ok_sc else t.rose(f"  {msg_sc}\n")))
        else:
            print(t.dim("  Skipped app shortcut creation.\n"))

    cheat_sheet = [
        f"{t.bold('1. Start WolfeDen')} (warm home base for all agents):",
        f"   python {WOLFEDEN_DIR / 'server.py'} --port {DEFAULT_WOLFEDEN_PORT}",
        f"   Open: {t.cyan(f'http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT}')}",
        "",
        f"{t.bold('2. Run a safe read-only packrun smoke test')}:",
        "   powershell -NoProfile -ExecutionPolicy Bypass `",
        f"     -File {PACKRUN_DIR / 'packrun.ps1'} `",
        '     -Model deepseek -PermissionMode plan -Label "first-test" `',
        f'     -Cwd {REPO_DIR} -Task "Summarize the folders here."',
        "",
        f"{t.bold('3. Start Wolfe (Alpha Agent)')}:",
        "   Open `claude` in your repo, paste `agents/wolfe.md`, then paste",
        f"   {t.cyan('packages/packrun/prompts/smoke-test-orchestrator.md')}!",
    ]
    print(box(t, "CHEAT SHEET — SAVE THIS!", cheat_sheet, color_fn=t.emerald))
    print()

    server_script = WOLFEDEN_DIR / "server.py"
    if not demo and server_script.exists():
        if ask_yes_no(t, f"Launch WolfeDen on http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT} now?", default=False, demo=demo):
            print(t.cyan(f"\n  Launching WolfeDen at http://127.0.0.1:{DEFAULT_WOLFEDEN_PORT} ..."))
            print(t.dim("  Press Ctrl+C to stop when done.\n"))
            subprocess.run([sys.executable, str(server_script), "--port", str(DEFAULT_WOLFEDEN_PORT)])


def run_agent_mode(
    dry_run: bool,
    skip_install: bool,
    projects_dir: str | None = None,
    auto_update: bool | None = None,
    ngrok_enabled: bool | None = None,
    app_shortcut: bool | None = None,
    default_provider: str | None = None,
    add_provider: str | None = None,
    recommend: bool = False,
    workload: str = "medium",
    budget: float = 50.0,
    budget_period: str = "monthly",
    preferred_cloud: str = "auto",
    refresh_catalog: bool = False,
    claude_home: str | None = None,
    gemini_config: str | None = None,
    codex_home: str | None = None,
    wolfepack_dir: str | None = None,
    memory_dir: str | None = None,
) -> int:
    """Non-interactive setup mode returning structured JSON for AI coding agents."""
    env = detect_environment()
    tools: dict[str, tuple[bool, str]] = env["tools"]  # type: ignore[assignment]
    is_win = env["os"] == "Windows"

    actions_taken: list[dict[str, object]] = []
    effective_profiles = load_profiles_config()
    if default_provider:
        ok_prov, msg_prov = configure_provider_profile(default_provider, add_only=False, dry_run=dry_run)
        actions_taken.append({"step": "provider_setup", "ok": ok_prov, "detail": msg_prov})
        if ok_prov:
            effective_profiles = _build_profiles_state(effective_profiles, default_provider, add_only=False)
    if add_provider:
        ok_add, msg_add = configure_provider_profile(add_provider, add_only=True, dry_run=dry_run)
        actions_taken.append({"step": "provider_setup", "ok": ok_add, "detail": msg_add})
        if ok_add:
            effective_profiles = _build_profiles_state(effective_profiles, add_provider, add_only=True)
    if not default_provider and not add_provider:
        if not skip_install and not PROFILES_CONFIG_PATH.exists():
            ok_prov, msg_prov = configure_provider_profile("claude", add_only=False, dry_run=dry_run)
            actions_taken.append({"step": "provider_setup", "ok": ok_prov, "detail": msg_prov})
            if ok_prov:
                effective_profiles = _build_profiles_state(effective_profiles, "claude", add_only=False)
        elif PROFILES_CONFIG_PATH.exists():
            cur_act = str(effective_profiles.get("active_profile_id") or "claude")
            cur_en = [str(p) for p in (effective_profiles.get("enabled_providers") or [])] if isinstance(effective_profiles.get("enabled_providers"), list) else []
            actions_taken.append({
                "step": "provider_setup",
                "ok": True,
                "detail": f"provider profiles already configured (active={cur_act}, enabled={', '.join(cur_en)}) -> {PROFILES_CONFIG_PATH}",
            })
    rec_result = None
    if recommend:
        rec_result = build_pack_recommendation(
            workload=workload,
            budget=budget,
            budget_period=budget_period,
            preferred_cloud=preferred_cloud,
            refresh_catalog=refresh_catalog,
        )
        ok_rec, msg_rec = save_recommended_profile(rec_result, dry_run=dry_run)
        actions_taken.append({"step": "pack_advisor", "ok": ok_rec, "detail": msg_rec})

    target_dir = projects_dir or detect_default_projects_dir()
    if projects_dir or (not skip_install and not WOLFEDEN_CONFIG_PATH.exists()):
        ok_cfg, msg_cfg = save_wolfeden_config(target_dir, dry_run=dry_run)
        actions_taken.append({"step": "configure_wolfeden_default_cwd", "ok": ok_cfg, "detail": msg_cfg})
    if auto_update is not None:
        ok_au, msg_au = save_auto_update_config(auto_update, dry_run=dry_run)
        actions_taken.append({"step": "configure_auto_update", "ok": ok_au, "detail": msg_au})
    if ngrok_enabled is not None:
        cur_ng_cfg = load_wolfeden_config()
        ok_ng, msg_ng = save_ngrok_config(
            ngrok_enabled,
            domain=str(cur_ng_cfg.get("ngrok_domain") or ""),
            oauth_provider=str(cur_ng_cfg.get("ngrok_oauth_provider") or "google"),
            oauth_email=str(cur_ng_cfg.get("ngrok_oauth_email") or ""),
            dry_run=dry_run,
        )
        actions_taken.append({"step": "configure_ngrok", "ok": ok_ng, "detail": msg_ng})
    if not skip_install:
        ok_wp, msg_wp = install_wolfepack_base(dry_run=dry_run)
        actions_taken.append({"step": "install_wolfepack_base", "ok": ok_wp, "detail": msg_wp})
        # Unified OOB bootstrap: skills across providers, shipped hooks, Den Lead
        # config, starter permissions and bounded memory sync (idempotent, non-fatal).
        bootstrap_checklist = run_unified_bootstrap(
            dry_run=dry_run,
            claude_home=claude_home,
            gemini_config=gemini_config,
            codex_home=codex_home,
            wolfepack_dir=wolfepack_dir,
            memory_dir=memory_dir,
            project_dir=projects_dir,
        )
        ok_boot = all(bool(s.get("ok")) for s in bootstrap_checklist)
        n_ok = sum(1 for s in bootstrap_checklist if s.get("ok"))
        actions_taken.append({
            "step": "unified_bootstrap",
            "ok": ok_boot,
            "detail": f"{n_ok}/{len(bootstrap_checklist)} bootstrap steps ok (see bootstrap_checklist)",
        })
        if app_shortcut is not False:
            ok_sc, msg_sc = install_desktop_app_shortcuts(create_desktop=True, create_startup=False, dry_run=dry_run)
            actions_taken.append({"step": "install_desktop_app_shortcuts", "ok": ok_sc, "detail": msg_sc})
        # Re-detect after automated installs if not dry-run.
        if not dry_run:
            env = detect_environment()
            tools = env["tools"]  # type: ignore[assignment]
    else:
        # Even when installs are skipped, always report howl/bd availability
        # (read-only checks; nothing is written).
        bootstrap_checklist = [
            {"step": "howl_binary", **check_howl_binary()},
            {"step": "beads_cli", **check_beads_cli(project_dir=projects_dir)},
        ]

    install_cmds = {
        "git": "winget install --id Git.Git -e" if is_win else "brew install git",
        "gh": "winget install --id GitHub.cli -e" if is_win else "brew install gh",
        "gh_auth": "gh auth login",
        "claude": "npm install -g @anthropic-ai/claude-code",
        "node": "winget install --id OpenJS.NodeJS.LTS -e" if is_win else "brew install node",
        "docker": "winget install --id Docker.DockerDesktop -e" if is_win else "brew install --cask docker",
    }

    preflight: dict[str, object] = {}
    required = {"python", "git", "gh", "gh_auth", "claude"}
    for name, (ok, detail) in tools.items():
        preflight[name] = {
            "ok": ok,
            "detail": detail,
            "required": name in required,
            "install_cmd": install_cmds.get(name),
        }

    user_actions: list[dict[str, object]] = []
    if not tools["gh_auth"][0]:
        user_actions.append({
            "id": "github_auth",
            "priority": "required",
            "title": "Authenticate GitHub CLI",
            "why_human_needed": "Interactive browser OAuth login is required.",
            "instructions": "Run `gh auth login` (GitHub.com -> HTTPS -> Login with web browser).",
            "verify_cmd": "gh auth status",
        })
    if not tools["claude"][0]:
        user_actions.append({
            "id": "install_claude_code",
            "priority": "required",
            "title": "Install and sign in to Claude Code",
            "why_human_needed": "Requires installing Claude Code and logging into your Claude Pro/Max account.",
            "instructions": f"Run `{install_cmds['claude']}` and then run `claude` to complete `/login`.",
            "verify_cmd": "claude --version",
        })
    if env["settings_override"]:
        user_actions.append({
            "id": "restore_claude_settings",
            "priority": "required",
            "title": "Remove CCR global override from ~/.claude/settings.json",
            "why_human_needed": "Confirm user wants vanilla `claude` on their flat-rate Claude subscription.",
            "instructions": "In Claude Code Router, click 'Restore original settings' so Effect Scope is NOT 'System default'.",
            "verify_cmd": "python setup.py --check",
        })
    if not env["ccr_found"]:
        user_actions.append({
            "id": "configure_ccr",
            "priority": "recommended",
            "title": "Install & configure Claude Code Router (CCR) with OpenRouter",
            "why_human_needed": "Requires the user's OpenRouter API key (never read/stored by this script).",
            "instructions": (
                "1. Install CCR (`npm install -g @musistudio/claude-code-router@latest` or desktop app). "
                "2. Run `ccr ui` -> add OpenRouter provider + API key. "
                "3. Create an isolated profile named `Open Router` (NOT System default) mapping "
                "Default/Haiku=`deepseek/deepseek-v4.1-flash`, Sonnet=`z-ai/glm-5.3-flash`, Opus/Fable=`z-ai/glm-5.4`."
            ),
            "verify_cmd": "python setup.py --check",
        })

    placeholders: list[str] = env["config_placeholders"]  # type: ignore[assignment]
    if not env["wolfepack_installed"] or placeholders:
        user_actions.append({
            "id": "configure_wolfepack_config",
            "priority": "recommended",
            "title": "Fill in ~/.claude/wolfepack.config.yaml & optional Beads (`bd init`)",
            "why_human_needed": "Requires the user's GitHub <OWNER>/<REPO> and project CI command.",
            "instructions": (
                f"Edit {Path.home() / '.claude' / 'wolfepack.config.yaml'} to replace placeholders "
                f"({', '.join(placeholders) if placeholders else '<OWNER>/<REPO>, <CI_COMMAND>'}), "
                "and optionally install Beads (`bd`) + run `bd init` in your repo for WolfeDen Tasks."
            ),
            "verify_cmd": "python setup.py --check",
        })

    active_provider = str(effective_profiles.get("active_profile_id") or "claude") if effective_profiles else "claude"
    raw_eff_enabled = effective_profiles.get("enabled_providers") if effective_profiles else None
    enabled_providers = (
        [str(p) for p in raw_eff_enabled if str(p).strip()]
        if isinstance(raw_eff_enabled, list)
        else ["claude"]
    )
    provider_readiness = {
        prov: get_provider_readiness_hints(prov, env)
        for prov in (enabled_providers or [active_provider])
    }

    has_required_action = any(a["priority"] == "required" for a in user_actions) or bool(user_actions)
    payload = {
        "schema_version": 1,
        "mode": "agent",
        "dry_run": dry_run,
        "repo_dir": str(REPO_DIR),
        "default_cwd": target_dir,
        "auto_update": bool(auto_update if auto_update is not None else load_wolfeden_config().get("auto_update", False)),
        "ngrok_enabled": bool(ngrok_enabled if ngrok_enabled is not None else load_wolfeden_config().get("ngrok_enabled", False)),
        "wolfeden_config_path": str(WOLFEDEN_CONFIG_PATH),
        "profiles_config_path": str(PROFILES_CONFIG_PATH),
        "active_provider": active_provider,
        "enabled_providers": enabled_providers,
        "provider_readiness": provider_readiness,
        "os": env["os"],
        "arch": env["arch"],
        "gpu": env["gpu"],
        "preflight": preflight,
        "ccr_found": env["ccr_found"],
        "wolfepack_installed": env["wolfepack_installed"],
        "config_placeholders": placeholders,
        "skill_installed": env["skill_installed"],
        "settings_override": env["settings_override"],
        "actions_taken": actions_taken,
        "bootstrap_checklist": bootstrap_checklist,
        "user_actions_required": user_actions,
        "next_commands": {
            "start_wolfeden": f"python {WOLFEDEN_DIR / 'server.py'} --port {DEFAULT_WOLFEDEN_PORT}",
            "smoke_test": (
                f'powershell -NoProfile -ExecutionPolicy Bypass -File "{PACKRUN_DIR / "packrun.ps1"}" '
                f'-Model deepseek -PermissionMode plan -Label "first-test" -Cwd "{REPO_DIR}" '
                '-Task "Summarize the folders here."'
            ),
            "recheck": f"python {REPO_DIR / 'setup.py'} --agent --dry-run",
        },
        "status": "needs_user_action" if user_actions else "ready",
    }
    if rec_result is not None:
        payload["recommendation"] = rec_result
    print(json.dumps(payload, indent=2))
    if dry_run:
        return 0
    return 2 if has_required_action else 0


def run_bootstrap_presets(args: argparse.Namespace) -> int:
    """Handle ``--bootstrap-hooks-and-presets`` (delegated to by install.ps1/install.sh).

    Runs install_hooks + seed_den_lead_config + seed_starter_permissions against
    the resolved ``--claude-home`` / ``--wolfepack-dir`` (hermetic when the
    path flags are given), honoring ``--dry-run``. With ``--json``/``--agent``
    emits a structured report; exits 0 when every step succeeded, else 1.
    """
    resolved = _resolve_bootstrap_paths(
        claude_home=args.claude_home,
        gemini_config=args.gemini_config,
        codex_home=args.codex_home,
        wolfepack_dir=args.wolfepack_dir,
        memory_dir=args.memory_dir,
    )
    claude = resolved.get("claude_home")
    wolfepack = resolved.get("wolfepack_dir")

    presets: list[tuple[str, Callable[[], tuple[bool, str]]]] = [
        ("install_hooks", lambda: install_hooks(dry_run=args.dry_run, claude_home=claude)),
        ("seed_den_lead_config", lambda: seed_den_lead_config(dry_run=args.dry_run, wolfepack_dir=wolfepack)),
        ("seed_starter_permissions", lambda: seed_starter_permissions(dry_run=args.dry_run, claude_home=claude)),
    ]
    results: list[dict[str, object]] = []
    ok_all = True
    for name, fn in presets:
        try:
            ok, detail = fn()
        except Exception as exc:  # never fatal: report and continue
            ok, detail = False, f"{name} failed: {exc}"
        results.append({"step": name, "ok": ok, "detail": detail})
        ok_all = ok_all and bool(ok)

    if args.agent:  # --json and --agent share dest="agent"
        print(json.dumps({"ok": ok_all, "dry_run": bool(args.dry_run), "results": results}, indent=2))
    else:
        for res in results:
            mark = "[OK]" if res["ok"] else "[ERR]"
            print(f"  {mark} {res['step']}: {res['detail']}")
    return 0 if ok_all else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive & agent-native setup wizard for WolfePack.")
    parser.add_argument("--agent", "--json", dest="agent", action="store_true",
                        help="Agent-native non-interactive mode: run safe installs and emit structured JSON.")
    parser.add_argument("--dry-run", action="store_true",
                        help="With --agent: inspect environment without modifying files.")
    parser.add_argument("--skip-install", action="store_true",
                        help="With --agent: skip running install.ps1/install.sh and skill copy.")
    parser.add_argument("--projects-dir", default=None,
                        help="Default projects/code directory for WolfeDen (+ Send a Wolf), saved to ~/.claude/wolfeden.json.")
    au_group = parser.add_mutually_exclusive_group()
    au_group.add_argument("--auto-update", dest="auto_update", action="store_true", default=None,
                          help="Opt into automatic safe fast-forward pulls from origin/main.")
    au_group.add_argument("--no-auto-update", dest="auto_update", action="store_false",
                          help="Disable automatic pulls from origin/main.")
    ng_group = parser.add_mutually_exclusive_group()
    ng_group.add_argument("--ngrok", dest="ngrok_enabled", action="store_true", default=None,
                          help="Enable automatic ngrok static tunnel when WolfeDen starts.")
    ng_group.add_argument("--no-ngrok", dest="ngrok_enabled", action="store_false",
                          help="Keep ngrok remote tunnel disabled (default).")
    sc_group = parser.add_mutually_exclusive_group()
    sc_group.add_argument("--app-shortcut", dest="app_shortcut", action="store_true", default=None,
                          help="Create Start Menu / Desktop standalone Edge/Chrome app shortcuts for WolfeDen.")
    sc_group.add_argument("--no-app-shortcut", dest="app_shortcut", action="store_false",
                          help="Skip creating desktop/Start Menu app shortcuts.")
    parser.add_argument("--default-provider", choices=SUPPORTED_PROVIDERS, default=None,
                        help="Set the default WolfeDen provider pack (claude, neon, codex, hybrid).")
    parser.add_argument("--add-provider", choices=SUPPORTED_PROVIDERS, default=None,
                        help="Add an enabled provider (claude, neon, codex, hybrid) to ~/.claude/wolfeden-profiles.json without changing an existing default.")
    parser.add_argument("--recommend", action="store_true",
                        help="Run the hardware & budget Pack Advisor across all frontier CCR/OpenRouter models.")
    parser.add_argument("--workload", choices=("light", "medium", "heavy", "swarm"), default="medium",
                        help="Expected coding agent volume for --recommend.")
    parser.add_argument("--budget", type=float, default=50.0,
                        help="Target spend budget in USD for --recommend (default: 50).")
    parser.add_argument("--budget-period", choices=("weekly", "monthly"), default="monthly",
                        help="Budget period for --budget (default: monthly).")
    parser.add_argument("--preferred-cloud", choices=("auto", "claude", "antigravity", "codex", "openrouter", "local_only"), default="auto",
                        help="Preferred cloud family or local_only for --recommend.")
    parser.add_argument("--refresh-catalog", action="store_true",
                        help="Fetch fresh OpenRouter model catalog during --recommend.")
    parser.add_argument("--bootstrap-hooks-and-presets", dest="bootstrap_presets", action="store_true",
                        help="Install shipped hooks + seed starter Den Lead / permissions presets (used by install.ps1); honors --dry-run and --json.")
    parser.add_argument("--claude-home", default=None,
                        help="Override ~/.claude for bootstrap installs (hermetic runs / custom installs).")
    parser.add_argument("--gemini-config", default=None,
                        help="Override ~/.gemini/config for bootstrap installs.")
    parser.add_argument("--codex-home", default=None,
                        help="Override ~/.codex for bootstrap installs.")
    parser.add_argument("--wolfepack-dir", default=None,
                        help="Override ~/.wolfepack for bootstrap presets (den-lead.json).")
    parser.add_argument("--memory-dir", default=None,
                        help="Override ~/.wolfepack/memory for bounded-memory sync.")
    parser.add_argument("--demo", action="store_true", help="Non-interactive preview of the full 7-act walkthrough.")
    parser.add_argument("--check", action="store_true", help="Run only the live preflight system check.")
    parser.add_argument("--glossary", action="store_true", help="Print the Jargon Decoder & architecture diagrams.")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI terminal colors.")
    args = parser.parse_args()

    # Must run BEFORE the agent branch: --json aliases to dest="agent".
    if args.bootstrap_presets:
        return run_bootstrap_presets(args)

    if args.agent:
        return run_agent_mode(
            dry_run=args.dry_run,
            skip_install=args.skip_install,
            projects_dir=args.projects_dir,
            auto_update=args.auto_update,
            ngrok_enabled=args.ngrok_enabled,
            app_shortcut=args.app_shortcut,
            default_provider=args.default_provider,
            add_provider=args.add_provider,
            recommend=args.recommend,
            workload=args.workload,
            budget=args.budget,
            budget_period=args.budget_period,
            preferred_cloud=args.preferred_cloud,
            refresh_catalog=args.refresh_catalog,
            claude_home=args.claude_home,
            gemini_config=args.gemini_config,
            codex_home=args.codex_home,
            wolfepack_dir=args.wolfepack_dir,
            memory_dir=args.memory_dir,
        )

    t = Theme(enabled=not args.no_color)

    if args.recommend:
        rec = build_pack_recommendation(
            workload=args.workload,
            budget=args.budget,
            budget_period=args.budget_period,
            preferred_cloud=args.preferred_cloud,
            refresh_catalog=args.refresh_catalog,
        )
        print_recommendation_summary(t, rec)
        if not args.dry_run:
            ok_r, msg_r = save_recommended_profile(rec, dry_run=False)
            print(t.emerald(f"  [OK] {msg_r}") if ok_r else t.rose(f"  [ERR] {msg_r}"))
        return 0

    if args.add_provider:
        if args.default_provider:
            ok_def, msg_def = configure_provider_profile(args.default_provider, add_only=False, dry_run=args.dry_run)
            print(t.emerald(f"  [OK] {msg_def}") if ok_def else t.rose(f"  [ERR] {msg_def}"))
            if not ok_def:
                return 1
        ok_add, msg_add = configure_provider_profile(args.add_provider, add_only=True, dry_run=args.dry_run)
        print(t.emerald(f"  [OK] {msg_add}") if ok_add else t.rose(f"  [ERR] {msg_add}"))
        if ok_add:
            hints = get_provider_readiness_hints(args.add_provider)
            print(box(t, f"PROVIDER READY CHECK ({args.add_provider.upper()})", [f"  * {h}" for h in hints], color_fn=t.cyan))
            return 0
        return 1

    if args.check:
        print_welcome_banner(t)
        print_preflight(t, detect_environment())
        return 0

    if args.glossary:
        print_welcome_banner(t)
        print_glossary_cards(t, interactive=False, demo=True)
        return 0

    print_welcome_banner(t)

    print_act_header(
        t, 1, 7, "The Big Picture (Zero-Jargon Intro)",
        "How WolfePack, packrun, and WolfeDen turn one Claude chat into a cozy coding team."
    )
    print_glossary_cards(t, interactive=True, demo=args.demo)
    pause_step(t, demo=args.demo)

    print_act_header(
        t, 2, 7, "Preflight Check",
        "Scanning this machine for Git, GitHub CLI, Claude Code, CCR, and GPUs..."
    )
    env = detect_environment()
    print_preflight(t, env)
    pause_step(t, demo=args.demo)

    run_act3_wolfepack(t, env, demo=args.demo)
    pause_step(t, demo=args.demo)

    strategy, chosen_provider = run_act4_ccr(t, env, demo=args.demo, default_provider=args.default_provider)
    pause_step(t, demo=args.demo)

    run_act5_install_skill(t, demo=args.demo)
    pause_step(t, demo=args.demo)

    run_act6_local_gpu(t, env, strategy)
    pause_step(t, demo=args.demo)

    run_act7_launchpad(
        t,
        demo=args.demo,
        projects_dir=args.projects_dir,
        auto_update=args.auto_update,
        ngrok_enabled=args.ngrok_enabled,
        app_shortcut=args.app_shortcut,
        active_provider=chosen_provider,
    )
    print(t.bold(t.amber("\nAll set! Welcome to the Den.\n")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
