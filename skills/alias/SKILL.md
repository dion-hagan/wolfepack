---
name: alias
description: >-
  Create, inspect, update, list, or remove persistent cross-platform shell
  aliases and wrapper functions for regularly run scripts and commands across
  Windows (PowerShell 5.1, PowerShell 7+, Git Bash), macOS (zsh, bash, fish),
  and Linux (bash, zsh, fish). Use whenever the user wants a memorable shell
  shortcut, wants to manage or clean up managed shell aliases, or asks to wrap
  a script with pass-through arguments, working directory, or environment setup.
---

# Cross-Platform Shell Alias Manager (`alias`)

Create, inspect, update, list, and remove durable shell aliases and wrapper
functions without hand-editing profiles blindly or breaking existing user
settings.

All profile inspection, collision checks, and idempotent edits are backed by
the stdlib-only helper:

```bash
python <wolfepack-path>/scripts/shell-alias.py <subcommand> --json
```

---

## Cross-Platform & Multi-Shell Matrix

| OS | Shell | Default Profile Location | Encoding / Style | Reload Command |
|---|---|---|---|---|
| **Windows** | PowerShell 5.1 (`powershell`) | `Documents\WindowsPowerShell\Microsoft.PowerShell_profile.ps1` | UTF-8 no BOM, LF, `@args` splatting | `. $PROFILE` |
| **Windows** | PowerShell 7+ (`pwsh`) | `Documents\PowerShell\Microsoft.PowerShell_profile.ps1` | UTF-8 no BOM, LF, `@args` splatting | `. $PROFILE` |
| **Windows** | Git Bash (`bash`) | `~/.bashrc` | UTF-8 no BOM, LF, `"$@"` | `source ~/.bashrc` |
| **macOS** | zsh (`zsh`, default) | `~/.zshrc` | UTF-8 no BOM, LF, `"$@"` | `source ~/.zshrc` |
| **macOS** | bash (`bash`) | `~/.bash_profile` / `~/.bashrc` | UTF-8 no BOM, LF, `"$@"` | `source ~/.bash_profile` |
| **macOS** | fish (`fish`) | `~/.config/fish/functions/<name>.fish` | UTF-8 no BOM, LF, `$argv` | Auto-loaded in new shells |
| **Linux** | bash (`bash`) | `~/.bashrc` | UTF-8 no BOM, LF, `"$@"` | `source ~/.bashrc` |
| **Linux** | zsh (`zsh`) | `~/.zshrc` | UTF-8 no BOM, LF, `"$@"` | `source ~/.zshrc` |
| **Linux** | fish (`fish`) | `~/.config/fish/functions/<name>.fish` | UTF-8 no BOM, LF, `$argv` | Auto-loaded in new shells |

**Windows PowerShell rules:**
- Always write **UTF-8 without BOM** and LF line endings (never `Set-Content` in PS 5.1, which adds a BOM).
- When both PowerShell 5.1 and PowerShell 7+ profiles exist, **offer to sync both** so shortcuts behave identically across every terminal window.
- Preserve existing profile style and formatting untouched.

---

## Safe 7-Step Workflow

### 1. Detect OS, active shell, and profile file(s)

```bash
python <wolfepack-path>/scripts/shell-alias.py detect --json
```

Review which shell is active, which profile files already exist, and whether
both PowerShell 5.1 and 7+ profiles exist on Windows.

### 2. Inspect the target script or command first

```bash
python <wolfepack-path>/scripts/shell-alias.py inspect <target> --json
```

Confirm:
- The target exists (for script paths).
- Its interpreter (`python`, `node`, `pwsh`, `bash`, `zsh`, `fish`, or direct executable).
- Available CLI flags from `--help` (pass `--no-exec` if executing `--help` is unsafe or slow).
- Any working directory (`cwd`), environment variable (`env`), or port hints.

### 3. Check for collisions

```bash
python <wolfepack-path>/scripts/shell-alias.py check <name> --shell <shell> --json
```

Equivalent manual checks if needed:
- PowerShell: `Get-Command <name> -All -ErrorAction SilentlyContinue`
- bash / zsh: `type -a <name>` or `command -v <name>`
- fish: `type -a <name>`

Warn the user before shadowing shell builtins (`cd`, `ls`, `dir`, `echo`, etc.),
existing `PATH` executables, or unmanaged profile definitions. Only pass
`--force` after explicit confirmation.

### 4. Insert with convention awareness

- **Existing shortcut section:** Before modifying a profile, inspect it. If the
  user already maintains a shortcut block or helper (for example,
  `### Server Start Shortcuts`, `Get-LocalServers`, or `Show-Help`), integrate
  cleanly matching their existing style and update their helper listing if
  requested.
- **Managed block (default):** Otherwise use the helper's idempotent managed
  block so updates and removals never touch surrounding user content:
  - PowerShell / bash / zsh:
    ```text
    # >>> wolfepack-aliases >>>
    # wolfepack-alias:start <name>
    ...
    # wolfepack-alias:end <name>
    # <<< wolfepack-aliases <<<
    ```
  - fish: dedicated `~/.config/fish/functions/<name>.fish` marked with
    `# wolfepack-alias: managed`.

### 5. Prefer shell functions over bare aliases

Always use shell functions whenever pass-through arguments, working directory
switching, or scoped environment variables are needed:
- **PowerShell:** `function <name> { ... @args }` with `Push-Location` /
  `try { ... } finally { Pop-Location }` for `--cwd`, and save/restore
  `$env:KEY` for `--env`.
- **bash / zsh:** `<name>() { ( ... "$@" ); }` using a subshell `(...)` for
  `--cwd` and `--env` isolation with `shlex.quote`-escaped arguments.
- **fish:** `function <name> ... $argv ... end` using `set -lx` for scoped
  environment variables and restoring `pwd` while preserving `$status`.

### 6. Support the full lifecycle

- **Add (default):**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add <name> --script <path> --shell <shell> --description "<text>" [--cwd <dir>] [--env KEY=VAL] [--dry-run] [--force] --json
  ```
  (Use `--command "<cmd>"` instead of `--script <path>` for command wrappers.)
- **List:**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py list --shell <shell> --json
  ```
- **Update:**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py update <name> --script <path> --shell <shell> [--upsert] [--dry-run] --json
  ```
- **Remove:**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py remove <name> --shell <shell> [--dry-run] --json
  ```
  Removing the last managed entry removes the outer managed block cleanly (or
  deletes the managed `.fish` function file) without disturbing surrounding
  user profile lines.

Preview first with `--dry-run` whenever editing a live profile for the first
time or syncing multiple shells.

### 7. Verify in a fresh non-destructive subshell & print reload command

Verify without mutating anything or launching long-running servers:
- **PowerShell:** `powershell -NoProfile -Command ". '<profile>'; Get-Command <name>; <name> --help"` (or `pwsh`)
- **bash:** `bash --noprofile --norc -c "source '<profile>' && type <name> && <name> --help"`
- **zsh:** `zsh -f -c "source '<profile>' && type <name> && <name> --help"`
- **fish:** `fish --no-config -c "source '<func_file>' && type <name> && <name> --help"`

Always finish by printing the exact reload command for the user's current
terminal (for example `. $PROFILE`, `source ~/.zshrc`, or `source ~/.bashrc`).

---

## Concrete Examples

### Example 1: `den-sandbox` for `<wolfepack-path>/scripts/first-run-sandbox.py`

Inspect first:

```bash
python <wolfepack-path>/scripts/shell-alias.py inspect <wolfepack-path>/scripts/first-run-sandbox.py --json
```

Add as a cross-platform wrapper that forwards `--desktop`, `--port`, `--no-browser`, `--keep`, etc.:

- **Windows (PowerShell 5.1 / 7+):**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add den-sandbox --script <wolfepack-path>/scripts/first-run-sandbox.py --shell powershell --description "Launch isolated Day-0 WolfeDen sandbox" --json
  ```
  Generates:
  ```powershell
  function den-sandbox {
      # Launch isolated Day-0 WolfeDen sandbox
      python '<wolfepack-path>/scripts/first-run-sandbox.py' @args
  }
  ```
  Usage: `den-sandbox --desktop` or `den-sandbox --port 4205 --no-browser`

- **macOS (zsh):**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add den-sandbox --script <wolfepack-path>/scripts/first-run-sandbox.py --shell zsh --description "Launch isolated Day-0 WolfeDen sandbox" --json
  ```
  Generates:
  ```zsh
  den-sandbox() {
      # Launch isolated Day-0 WolfeDen sandbox
      python3 '<wolfepack-path>/scripts/first-run-sandbox.py' "$@"
  }
  ```

- **Linux (bash):**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add den-sandbox --script <wolfepack-path>/scripts/first-run-sandbox.py --shell bash --description "Launch isolated Day-0 WolfeDen sandbox" --json
  ```

- **fish (macOS / Linux):**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add den-sandbox --script <wolfepack-path>/scripts/first-run-sandbox.py --shell fish --description "Launch isolated Day-0 WolfeDen sandbox" --json
  ```
  Writes `~/.config/fish/functions/den-sandbox.fish`:
  ```fish
  # wolfepack-alias: managed
  function den-sandbox --description 'Launch isolated Day-0 WolfeDen sandbox'
      python3 '<wolfepack-path>/scripts/first-run-sandbox.py' $argv
  end
  ```

### Example 2: Generic script with `--cwd` and scoped `--env`

- **Windows PowerShell:**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add run-checks --script ./scripts/check.py --cwd ./app --env APP_ENV=dev --shell pwsh --json
  ```
- **macOS zsh / Linux bash:**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add run-checks --script ./scripts/check.py --cwd ./app --env APP_ENV=dev --shell bash --json
  ```
- **Command wrapper (any shell):**
  ```bash
  python <wolfepack-path>/scripts/shell-alias.py add dev-web --command "npm run dev" --cwd ./web --shell zsh --json
  ```

---

## Guardrails

- Never delete or rewrite unrelated lines in a user's shell profile.
- Always reject invalid alias names (must match `^[A-Za-z_][A-Za-z0-9_-]*$`).
- Never shadow builtins or existing tools silently — report collisions first.
- Never hardcode personal usernames or machine-specific home paths inside shared docs or templates.
