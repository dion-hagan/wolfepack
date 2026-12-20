# Installs the wolfepack setup into ~\.claude (Windows PowerShell 5.1 or PowerShell 7):
#   CLAUDE.md          -> ~\.claude\CLAUDE.md            (an existing, different one is backed up first)
#   skills\*           -> ~\.claude\skills\*             (an existing, different one is backed up first)
#   config.example.yaml  -> ~\.claude\wolfepack.config.yaml  (only if you have none; never overwritten)
#   hooks + presets    -> ~\.claude\scripts\* and ~\.claude\settings.json  (Step 4, delegated to
#                        `python setup.py --bootstrap-hooks-and-presets`: MERGES the shipped hooks in
#                        and seeds starter permissions/den-lead presets; existing user hooks, env and
#                        permissions are never clobbered, and no secret is ever written)
#   memory             -> canonical ~\.wolfepack\memory + provider fan-out  (Step 5, via
#                        `python scripts/sync-memory.py`)
#
# Safe to run again: unchanged files are left alone, nothing is deleted. settings.json is only ever
# merged by setup.py (hooks registered, permissions seeded only when you have none).
#
# Usage:  powershell -ExecutionPolicy Bypass -File .\install.ps1 [-DryRun]
# Set $env:CLAUDE_HOME to install somewhere other than ~\.claude (used for testing).
# Optional overrides: $env:WOLFEPACK_DIR, $env:WOLFEPACK_MEMORY_DIR, $env:GEMINI_CONFIG_DIR,
# $env:CODEX_HOME -- when CLAUDE_HOME points somewhere isolated and the gemini/codex dirs are not
# set, the memory sync is limited to the claude target so the real ~\.gemini / ~\.codex are untouched.

param([switch]$DryRun)

$ErrorActionPreference = 'Stop'

$Src = $PSScriptRoot
if ($env:CLAUDE_HOME) { $Dest = $env:CLAUDE_HOME } else { $Dest = Join-Path $HOME '.claude' }
$Stamp = Get-Date -Format 'yyyyMMdd-HHmmss'

# Preset + memory targets (never hardcoded to one checkout).
if ($env:WOLFEPACK_DIR) {
    $WolfepackDir = $env:WOLFEPACK_DIR
} elseif ($env:CLAUDE_HOME) {
    $WolfepackDir = Join-Path (Split-Path -Parent $Dest) '.wolfepack'
} else {
    $WolfepackDir = Join-Path $HOME '.wolfepack'
}
if ($env:WOLFEPACK_MEMORY_DIR) { $MemoryDir = $env:WOLFEPACK_MEMORY_DIR } else { $MemoryDir = Join-Path $WolfepackDir 'memory' }

# Python lookup, shared by Steps 2b, 4 and 5.
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) { $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue }

function Say($m) { Write-Host $m }

function Act([scriptblock]$block, [string]$what) {
    if ($DryRun) { Write-Host "  [dry-run] $what" } else { & $block }
}

# One hash for a whole folder: relative path + file hash, sorted.
function Get-TreeHash([string]$root) {
    $rootFull = (Resolve-Path $root).Path.TrimEnd('\')
    $lines = Get-ChildItem -Path $rootFull -Recurse -File | Sort-Object FullName | ForEach-Object {
        $rel = $_.FullName.Substring($rootFull.Length)
        $rel + ':' + (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash
    }
    return ($lines -join "`n")
}

if (-not (Test-Path (Join-Path $Src 'CLAUDE.md')) -or -not (Test-Path (Join-Path $Src 'skills'))) {
    Write-Error "Run this script from a wolfepack checkout (CLAUDE.md and skills\ not found in $Src)."
    exit 1
}

Say 'wolfepack install'
Say "  from: $Src"
Say "  to:   $Dest"
Say "  presets/memory: $WolfepackDir"
if ($DryRun) { Say '  (dry run: nothing will be written)' }

Act { New-Item -ItemType Directory -Force -Path (Join-Path $Dest 'skills') | Out-Null } "mkdir $Dest\skills"

# 1. CLAUDE.md
$srcClaude = Join-Path $Src 'CLAUDE.md'
$dstClaude = Join-Path $Dest 'CLAUDE.md'
if (Test-Path $dstClaude) {
    $a = (Get-FileHash -Path $srcClaude -Algorithm SHA256).Hash
    $b = (Get-FileHash -Path $dstClaude -Algorithm SHA256).Hash
    if ($a -eq $b) {
        Say 'CLAUDE.md: already up to date'
    } else {
        Say "CLAUDE.md: differs; backing up to CLAUDE.md.bak-$Stamp and replacing"
        Act { Copy-Item -Path $dstClaude -Destination "$dstClaude.bak-$Stamp" } "backup CLAUDE.md"
        Act { Copy-Item -Path $srcClaude -Destination $dstClaude -Force } "copy CLAUDE.md"
    }
} else {
    Say 'CLAUDE.md: installing'
    Act { Copy-Item -Path $srcClaude -Destination $dstClaude } "copy CLAUDE.md"
}

# 2. skills
foreach ($dir in Get-ChildItem -Path (Join-Path $Src 'skills') -Directory) {
    $name = $dir.Name
    $target = Join-Path (Join-Path $Dest 'skills') $name
    if (Test-Path $target) {
        if ((Get-TreeHash $dir.FullName) -eq (Get-TreeHash $target)) {
            Say "skill ${name}: already up to date"
        } else {
            $backup = Join-Path $Dest "skills-backup-$Stamp"
            Say "skill ${name}: differs; moving the old one to skills-backup-$Stamp\$name and replacing"
            Act { New-Item -ItemType Directory -Force -Path $backup | Out-Null } "mkdir $backup"
            Act { Move-Item -Path $target -Destination (Join-Path $backup $name) } "move old $name"
            Act { Copy-Item -Path $dir.FullName -Destination $target -Recurse } "copy $name"
        }
    } else {
        Say "skill ${name}: installing"
        Act { Copy-Item -Path $dir.FullName -Destination $target -Recurse } "copy $name"
    }
}

# 2b. cross-provider skill sync (Antigravity plugin + Codex CLI)
$syncScript = Join-Path (Join-Path $Src 'scripts') 'sync-skills.py'
$syncCrossProvider = (-not $env:CLAUDE_HOME) -or $env:GEMINI_CONFIG_DIR -or $env:CODEX_HOME
$isolatedTargets = @('claude')
if ($env:GEMINI_CONFIG_DIR) { $isolatedTargets += 'antigravity' }
if ($env:CODEX_HOME) { $isolatedTargets += 'codex' }
if ($syncCrossProvider -and (Test-Path $syncScript)) {
    if ($pyCmd) {
        $syncArgs = @($syncScript, '--repo', $Src, '--claude-home', $Dest)
        if ($env:GEMINI_CONFIG_DIR) { $syncArgs += @('--gemini-config', $env:GEMINI_CONFIG_DIR) }
        if ($env:CODEX_HOME) { $syncArgs += @('--codex-home', $env:CODEX_HOME) }
        if ($env:CLAUDE_HOME) { $syncArgs += @('--targets', ($isolatedTargets -join ',')) }
        if ($DryRun) { $syncArgs += '--dry-run' }
        Say 'skills (cross-provider sync -> Claude / Antigravity / Codex):'
        & $pyCmd.Source @syncArgs
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
        Say 'skills (cross-provider): python not found; skipped Antigravity/Codex sync (run scripts/sync-skills.py once Python is installed)'
    }
}

# 3. config (never overwritten)
$dstConfig = Join-Path $Dest 'wolfepack.config.yaml'
if (Test-Path $dstConfig) {
    Say 'wolfepack.config.yaml: exists; left alone'
} else {
    Say 'wolfepack.config.yaml: installing the example; fill it in'
    Act { Copy-Item -Path (Join-Path $Src 'config.example.yaml') -Destination $dstConfig } "copy config"
}

# 4. hooks + starter presets, delegated to setup.py (merges settings.json; never clobbers user settings)
$setupScript = Join-Path $Src 'setup.py'
if ($pyCmd -and (Test-Path $setupScript)) {
    $presetArgs = @($setupScript, '--bootstrap-hooks-and-presets', '--claude-home', $Dest, '--wolfepack-dir', $WolfepackDir)
    if ($DryRun) { $presetArgs += '--dry-run' }
    Say 'hooks + starter presets (settings.json merge, den-lead.json, permissions):'
    & $pyCmd.Source @presetArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    Say 'hooks + presets: python (or setup.py) not found; skipped (run: python setup.py --bootstrap-hooks-and-presets)'
}

# 5. bounded memory fan-out (canonical USER.md + MEMORY.md -> Claude rules / Antigravity / Codex)
$memScript = Join-Path (Join-Path $Src 'scripts') 'sync-memory.py'
if ($pyCmd -and (Test-Path $memScript)) {
    $memArgs = @($memScript, '--repo', $Src, '--claude-home', $Dest, '--memory-dir', $MemoryDir)
    if ($env:GEMINI_CONFIG_DIR) { $memArgs += @('--gemini-config', $env:GEMINI_CONFIG_DIR) }
    if ($env:CODEX_HOME) { $memArgs += @('--codex-home', $env:CODEX_HOME) }
    if ($env:CLAUDE_HOME) {
        # Isolated CLAUDE_HOME: scope strictly to explicitly configured targets so real ~\.gemini / ~\.codex stay untouched.
        $memArgs += @('--targets', ($isolatedTargets -join ','))
    }
    if ($DryRun) { $memArgs += '--dry-run' }
    Say 'memory (sync -> Claude / Antigravity / Codex):'
    & $pyCmd.Source @memArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    Say 'memory sync: python (or scripts\sync-memory.py) not found; skipped (run: python scripts/sync-memory.py)'
}

# 6. optional CLIs: howl + bd (informational only, never fatal)
$howlSrc = ''
$howlCmd = Get-Command howl -ErrorAction SilentlyContinue
if ($howlCmd) {
    $howlSrc = $howlCmd.Source
} else {
    if ($env:LOCALAPPDATA) {
        $howlInstalled = Join-Path $env:LOCALAPPDATA 'wolfepack\bin\howl.exe'
        if (Test-Path $howlInstalled) { $howlSrc = $howlInstalled }
    }
    if (-not $howlSrc) {
        $howlRepoBin = Join-Path $Src 'packages\howl\bin\howl.exe'
        if (Test-Path $howlRepoBin) { $howlSrc = $howlRepoBin }
    }
}
if ($howlSrc) {
    Say "howl: found ($howlSrc)"
} else {
    $goCmd = Get-Command go -ErrorAction SilentlyContinue
    if ($goCmd) {
        Say 'howl: not found (Go detected); build it locally with:  powershell -ExecutionPolicy Bypass -File scripts\build-howl.ps1 -LocalOnly'
    } else {
        Say 'howl: not found (Go not on PATH); install Go or a prebuilt howl binary, or build with scripts\build-howl.ps1 -LocalOnly'
    }
}
$bdCmd = Get-Command bd -ErrorAction SilentlyContinue
$hasBeadsDir = Test-Path (Join-Path $Src '.beads')
if ($bdCmd) {
    if ($hasBeadsDir) {
        Say "bd (Beads CLI): found ($($bdCmd.Source)) and .beads/ detected"
    } else {
        Say "bd (Beads CLI): found ($($bdCmd.Source)); run 'bd init' inside your project repo to enable WolfeDen Tasks"
    }
} else {
    Say 'bd (Beads CLI): not found (optional); install Beads and run `bd init` in your project repo for WolfeDen Tasks'
}

Say ''
Say 'Done. Next steps:'
Say "  1. Edit $dstConfig and replace every <PLACEHOLDER>."
Say '  2. Set the desktop app settings in docs\desktop-app-settings.md.'
Say '  3. Start a session and paste agents\wolfe.md.'
