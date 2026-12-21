<#
.SYNOPSIS
    packrun: Dispatches a bounded coding or research task as a Pup (worker) on
    a low-cost CCR (OpenRouter) or local (Basalt / vLLM) model without touching
    your main Alpha (Wolfe) Claude Max subscription session.

    Every run streams JSON events under runs\ (<RunId>.meta.json +
    <RunId>.events.jsonl) so WolfeDen can display the conversation live while
    printing the final assistant text cleanly to stdout for Alpha (Wolfe).

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
        -Model deepseek -Cwd C:\code\my-repo -Task "Add unit tests for foo.py and run pytest"

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
        -Model local-basalt -Effort max -PermissionMode plan -Cwd C:\code\my-repo -TaskFile C:\Temp\brief.md

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
        -Model local-vllm -Cwd C:\code\my-repo -TaskFile C:\Temp\brief.md `
        -Label "Refactor payment service" -ResumeSessionId 4355c30e-e207-4407-98b5-fdb9dea8a811
#>
[CmdletBinding()]
param(
    [ValidatePattern('^(auto|qwen4|deepseek|glm|glm-pro|local-vllm|local-basalt|antigravity-pro|antigravity-carbon|antigravity-flash|antigravity-flash-lite|codex-astra|codex-gpt|codex-mini|OpenRouter/[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+(\[1m\])?|vLLM/[A-Za-z0-9._:-]+|basalt/[A-Za-z0-9._:-]+|Basalt/[A-Za-z0-9._:-]+|Qwen4-35B-A3B-NVFP4|qwen4-35b-a3b-nvfp4)$')]
    [string]$Model = "qwen4",

    [string]$Task = "",

    [string]$TaskFile = "",

    [string]$Cwd = (Get-Location).Path,

    [ValidateSet("acceptEdits", "plan", "default")]
    [string]$PermissionMode = "acceptEdits",

    # Human-readable title shown in the WolfeDen sidebar (defaults to prompt's first 60 chars).
    [string]$Label = "",

    # Run log id (defaults to a timestamp + short guid).
    [string]$RunId = "",

    # Resume an existing Claude Code session (appends --resume <id>).
    [string]$ResumeSessionId = "",

    # Recorded on the synthetic user turn ("orchestrator" or "user").
    [string]$Sender = "orchestrator",

    # Optional parent Claude session_id, project_id & explicit role for WolfeDen tree nesting.
    [string]$ParentSessionId = "",

    [string]$ProjectId = "",

    [ValidateSet("", "alpha", "beta", "pup", "reviewer", "wolfe", "manager", "worker")]
    [string]$Role = "",

    [ValidateSet("", "low", "medium", "high", "xhigh", "max")]
    [string]$Effort = "",

    [ValidateSet("", "auto", "routine", "deep")]
    [string]$ReviewTier = "",

    [int]$BasaltWaitSeconds = 0,

    [switch]$ForceModel,

    [int]$MaxTurns = 30,

    [string[]]$AllowedTools = @(
        "Read", "Edit", "Write", "Glob", "Grep",
        "Bash(python -m unittest *)",
        "Bash(python -m pytest *)",
        "Bash(pytest *)",
        "Bash(python scripts/check.py *)",
        "Bash(python scripts/*)",
        "Bash(python scripts\*)",
        "Bash(python -m *)",
        "Bash(python -B -m *)",
        "Bash(python -B scripts/*)",
        "Bash(python -B scripts\*)",
        "Bash(python -B .wolfepack-tmp/*)",
        "Bash(python -B .wolfepack-tmp\*)",
        "Bash(ruff *)",
        "Bash(deno task *)",
        "Bash(go test *)",
        "Bash(go vet *)",
        "Bash(go build *)",
        "Bash(go version)",
        "Bash(go -C * test *)",
        "Bash(go -C * vet *)",
        "Bash(go -C * build *)",
        "Bash(git status*)",
        "Bash(git diff*)",
        "Bash(git log*)",
        "Bash(git show*)",
        "Bash(git -C * status*)",
        "Bash(git -C * diff*)",
        "Bash(git -C * log*)",
        "Bash(git -C * show*)",
        "Bash(git --no-pager status*)",
        "Bash(git --no-pager diff*)",
        "Bash(git --no-pager log*)",
        "Bash(git --no-pager show*)",
        "Bash(gofmt -l *)",
        "Bash(gofmt -d *)",
        "Bash(go fmt *)",
        "Bash(python -m mypy*)",
        "Bash(mypy *)",
        "Bash(git rev-parse *)",
        "Bash(git -C * rev-parse *)",
        "Bash(git rev-list *)",
        "Bash(git -C * rev-list *)",
        "Bash(git branch --show-current)",
        "Bash(git -C * branch --show-current)",
        "Bash(git branch --list*)",
        "Bash(git -C * branch --list*)",
        "Bash(git ls-files*)",
        "Bash(git -C * ls-files*)",
        "Bash(python .wolfepack-tmp/*)",
        "Bash(python .wolfepack-tmp\*)",
        "PowerShell(python -m unittest *)",
        "PowerShell(python -m pytest *)",
        "PowerShell(pytest *)",
        "PowerShell(python scripts/check.py *)",
        "PowerShell(python scripts/*)",
        "PowerShell(python scripts\*)",
        "PowerShell(python -m *)",
        "PowerShell(python -B -m *)",
        "PowerShell(python -B scripts/*)",
        "PowerShell(python -B scripts\*)",
        "PowerShell(python -B .wolfepack-tmp/*)",
        "PowerShell(python -B .wolfepack-tmp\*)",
        "PowerShell(ruff *)",
        "PowerShell(deno task *)",
        "PowerShell(go test *)",
        "PowerShell(go vet *)",
        "PowerShell(go build *)",
        "PowerShell(go version)",
        "PowerShell(go -C * test *)",
        "PowerShell(go -C * vet *)",
        "PowerShell(go -C * build *)",
        "PowerShell(git status*)",
        "PowerShell(git diff*)",
        "PowerShell(git log*)",
        "PowerShell(git show*)",
        "PowerShell(git -C * status*)",
        "PowerShell(git -C * diff*)",
        "PowerShell(git -C * log*)",
        "PowerShell(git -C * show*)",
        "PowerShell(git --no-pager status*)",
        "PowerShell(git --no-pager diff*)",
        "PowerShell(git --no-pager log*)",
        "PowerShell(git --no-pager show*)",
        "PowerShell(gofmt -l *)",
        "PowerShell(gofmt -d *)",
        "PowerShell(go fmt *)",
        "PowerShell(python -m mypy*)",
        "PowerShell(mypy *)",
        "PowerShell(git rev-parse *)",
        "PowerShell(git -C * rev-parse *)",
        "PowerShell(git rev-list *)",
        "PowerShell(git -C * rev-list *)",
        "PowerShell(git branch --show-current)",
        "PowerShell(git -C * branch --show-current)",
        "PowerShell(git branch --list*)",
        "PowerShell(git -C * branch --list*)",
        "PowerShell(git ls-files*)",
        "PowerShell(git -C * ls-files*)",
        "PowerShell(python .wolfepack-tmp/*)",
        "PowerShell(python .wolfepack-tmp\*)"
    ),

    # Extra safe commands appended to $AllowedTools (merged + deduplicated).
    # Use this to widen pre-approval for one run without replacing the defaults.
    [string[]]$ExtraAllowedTools = @()
)

$ErrorActionPreference = "Stop"

if (-not $Task -and -not $TaskFile) {
    Write-Error "Provide either -Task or -TaskFile."
    exit 2
}

if ($TaskFile) {
    if (-not (Test-Path -LiteralPath $TaskFile)) {
        Write-Error "TaskFile not found: $TaskFile"
        exit 2
    }
    $promptText = [System.IO.File]::ReadAllText((Resolve-Path -LiteralPath $TaskFile).Path, [System.Text.Encoding]::UTF8)
} else {
    $promptText = $Task.ToString()
}

if (-not (Test-Path -LiteralPath $Cwd)) {
    Write-Error "Working directory not found: $Cwd"
    exit 2
}

# --- Run logging (WolfeDen) ----------------------------------------------------------
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)

if (-not $RunId) {
    $RunId = "$(Get-Date -Format 'yyyyMMdd-HHmmss')-$([guid]::NewGuid().ToString('N').Substring(0,6))"
}
if (-not $Label) {
    $oneLine = ($promptText -replace '\s+', ' ').Trim()
    if ($oneLine.Length -gt 60) { $oneLine = $oneLine.Substring(0, 60) }
    $Label = $oneLine
}

$runsDir = Join-Path $PSScriptRoot "runs"
if (-not (Test-Path -LiteralPath $runsDir)) {
    New-Item -ItemType Directory -Path $runsDir -Force | Out-Null
}

$metaPath = Join-Path $runsDir "$RunId.meta.json"
$eventsPath = Join-Path $runsDir "$RunId.events.jsonl"

function Get-IsoTimestampUtc {
    return [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.fffZ")
}

function Write-RunMeta {
    param([Parameter(Mandatory = $true)][System.Collections.Specialized.OrderedDictionary]$Meta)
    [System.IO.File]::WriteAllText($metaPath, ($Meta | ConvertTo-Json -Depth 8) + "`n", $utf8NoBom)
}

function Write-StderrEvent {
    param([string]$Text)
    $evt = [ordered]@{
        type      = "harness_stderr"
        timestamp = (Get-IsoTimestampUtc)
        text      = $Text
    } | ConvertTo-Json -Compress
    [System.IO.File]::AppendAllText($eventsPath, $evt + "`n", $utf8NoBom)
}

# --- Local-Basalt slot management (wp-4yc.1) ------------------------------------

function Test-IsBasaltModel {
    param([string]$ModelName)
    $text = $ModelName.Trim().ToLower()
    return ($text -eq "local-basalt" -or $text.StartsWith("basalt/") -or $text -eq "qwen4-35b-a3b-nvfp4")
}

function Test-IsGLMProModel {
    param([string]$ModelName)
    $text = ($ModelName -as [string]).Trim().ToLower()
    return ($text -eq "glm-pro" -or $text -eq "openrouter/z-ai/glm-5.4" -or $text.StartsWith("openrouter/z-ai/glm-5.4["))
}

function Get-BasaltSlotRoleBucket {
    param([string]$RoleName)
    $low = ($RoleName -as [string]).Trim().ToLower()
    if ($low -eq "reviewer") { return "reviewer" }
    if ($low -in @("pup", "worker", "builder")) { return "builder" }
    return ""
}

function Test-PidAlive {
    param([int]$TargetPid)
    if ($TargetPid -le 0) { return $false }
    try {
        $proc = [System.Diagnostics.Process]::GetProcessById($TargetPid)
        try {
            return (-not $proc.HasExited)
        } catch [System.ComponentModel.Win32Exception] {
            # Access denied on HasExited means the process exists
            return $true
        }
    } catch [System.ArgumentException] {
        # Process does not exist
        return $false
    } catch [System.ComponentModel.Win32Exception] {
        # Access denied opening the process means it exists
        return $true
    } catch {
        # Other errors: assume not alive
        return $false
    }
}

function Get-LocalBasaltCapConfig {
    param([string]$RepoRoot)

    $cfg = @{
        MaxConcurrent = 4
        MaxBuilders = 2
        MaxReviewers = 2
        WaitSeconds = 0
        AllowOpenRouterSpillover = $true
        BuilderSpilloverPolicy = "queue"
        SpilloverModel = "qwen4"
        SpilloverChain = @("qwen4", "deepseek", "glm")
        Source = "default"
    }

    # 1. wolfepack.config.yaml: ~/.claude/ first, then repo root
    $yamlPaths = @(
        (Join-Path $env:USERPROFILE ".claude\wolfepack.config.yaml"),
        $(if ($RepoRoot) { Join-Path $RepoRoot "wolfepack.config.yaml" })
    ) | Where-Object { $_ }

    foreach ($yamlPath in $yamlPaths) {
        if (-not (Test-Path -LiteralPath $yamlPath)) { continue }
        try {
            $lines = Get-Content -LiteralPath $yamlPath -Encoding UTF8
            foreach ($line in $lines) {
                if ($line -match '^\s*(?:LOCAL_BASALT_MAX_CONCURRENT_PUPS|max_local_basalt_pups)\s*:\s*(\d+)\s*(?:#.*)?$') {
                    $cap = [int]$matches[1]
                    if ($cap -ge 1) {
                        if ($cap -gt 12) { $cap = 12 }
                        $cfg.MaxConcurrent = $cap
                        $cfg.Source = "wolfepack.config.yaml"
                    }
                } elseif ($line -match '^\s*(?:LOCAL_BASALT_MAX_BUILDERS|max_basalt_builders)\s*:\s*(\d+)\s*(?:#.*)?$') {
                    $cap = [int]$matches[1]
                    if ($cap -ge 1) {
                        if ($cap -gt 12) { $cap = 12 }
                        $cfg.MaxBuilders = $cap
                    }
                } elseif ($line -match '^\s*(?:LOCAL_BASALT_MAX_REVIEWERS|max_basalt_reviewers)\s*:\s*(\d+)\s*(?:#.*)?$') {
                    $cap = [int]$matches[1]
                    if ($cap -ge 1) {
                        if ($cap -gt 12) { $cap = 12 }
                        $cfg.MaxReviewers = $cap
                    }
                }
            }
        } catch { }
    }

    # 2. ~/.claude/wolfeden.json
    $wolfedenPath = Join-Path $env:USERPROFILE ".claude\wolfeden.json"
    if (Test-Path -LiteralPath $wolfedenPath) {
        try {
            $wdCfg = Get-Content -LiteralPath $wolfedenPath -Raw -Encoding UTF8 | ConvertFrom-Json
            foreach ($key in @("local_basalt_max_concurrent_pups", "max_local_basalt_pups", "basalt_pup_cap")) {
                if ($wdCfg.PSObject.Properties[$key]) {
                    $cap = $wdCfg.$key
                    if ($cap -is [int] -and $cap -ge 1) {
                        if ($cap -gt 12) { $cap = 12 }
                        $cfg.MaxConcurrent = $cap
                        $cfg.Source = "wolfeden.json"
                        break
                    }
                }
            }
            foreach ($key in @("max_basalt_builders", "local_basalt_max_builders")) {
                if ($wdCfg.PSObject.Properties[$key]) {
                    $cap = $wdCfg.$key
                    if ($cap -is [int] -and $cap -ge 1) {
                        if ($cap -gt 12) { $cap = 12 }
                        $cfg.MaxBuilders = $cap
                        break
                    }
                }
            }
            foreach ($key in @("max_basalt_reviewers", "local_basalt_max_reviewers")) {
                if ($wdCfg.PSObject.Properties[$key]) {
                    $cap = $wdCfg.$key
                    if ($cap -is [int] -and $cap -ge 1) {
                        if ($cap -gt 12) { $cap = 12 }
                        $cfg.MaxReviewers = $cap
                        break
                    }
                }
            }
        } catch { }
    }

    # 3. Fleet policy file
    $policyPath = if ($env:WOLFEPACK_FLEET_POLICY_FILE) {
        $env:WOLFEPACK_FLEET_POLICY_FILE
    } else {
        Join-Path $env:USERPROFILE ".claude\wolfeden-fleet-policy.json"
    }

    if (Test-Path -LiteralPath $policyPath) {
        try {
            $policy = Get-Content -LiteralPath $policyPath -Raw -Encoding UTF8 | ConvertFrom-Json

            if ($policy.PSObject.Properties["basalt_pup_cap"]) {
                $cap = $policy.basalt_pup_cap
                if ($cap -is [int] -and $cap -ge 1) {
                    if ($cap -gt 12) { $cap = 12 }
                    $cfg.MaxConcurrent = $cap
                    $cfg.Source = "fleet_policy"
                }
            }
            if ($policy.PSObject.Properties["max_basalt_builders"]) {
                $cap = $policy.max_basalt_builders
                if ($cap -is [int] -and $cap -ge 1) {
                    if ($cap -gt 12) { $cap = 12 }
                    $cfg.MaxBuilders = $cap
                }
            }
            if ($policy.PSObject.Properties["max_basalt_reviewers"]) {
                $cap = $policy.max_basalt_reviewers
                if ($cap -is [int] -and $cap -ge 1) {
                    if ($cap -gt 12) { $cap = 12 }
                    $cfg.MaxReviewers = $cap
                }
            }
            if ($policy.PSObject.Properties["builder_spillover_policy"]) {
                $bsp = ($policy.builder_spillover_policy -as [string]).Trim().ToLower()
                if ($bsp -in @("queue", "spillover")) {
                    $cfg.BuilderSpilloverPolicy = $bsp
                }
            }

            if ($policy.PSObject.Properties["allow_openrouter_spillover"]) {
                $allow = $policy.allow_openrouter_spillover
                if ($allow -is [bool]) {
                    $cfg.AllowOpenRouterSpillover = $allow
                }
            }

            if ($policy.PSObject.Properties["spillover_model"]) {
                $model = $policy.spillover_model
                if ($model -is [string] -and $model.Trim()) {
                    $cfg.SpilloverModel = $model.Trim()
                }
            }

            if ($policy.PSObject.Properties["spillover_chain"] -and $policy.spillover_chain -is [array]) {
                $chain = @()
                foreach ($item in $policy.spillover_chain) {
                    if ($item -is [string] -and $item.Trim()) {
                        $chain += $item.Trim()
                    }
                }
                if ($chain.Count -gt 0) {
                    $cfg.SpilloverChain = $chain
                }
            }
        } catch { }
    }

    # 4. Environment variables (highest precedence)
    foreach ($envVar in @("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "LOCAL_BASALT_MAX_CONCURRENT_PUPS")) {
        $envValue = [Environment]::GetEnvironmentVariable($envVar)
        if ($envValue) {
            $cap = 0
            if ([int]::TryParse($envValue.Trim(), [ref]$cap)) {
                if ($cap -ge 1) {
                    if ($cap -gt 12) { $cap = 12 }
                    $cfg.MaxConcurrent = $cap
                    $cfg.Source = "env"
                    break
                }
            }
        }
    }
    $envB = [Environment]::GetEnvironmentVariable("WOLFE_LOCAL_BASALT_MAX_BUILDERS")
    if ($envB) {
        $capB = 0
        if ([int]::TryParse($envB.Trim(), [ref]$capB) -and $capB -ge 1) {
            if ($capB -gt 12) { $capB = 12 }
            $cfg.MaxBuilders = $capB
        }
    }
    $envR = [Environment]::GetEnvironmentVariable("WOLFE_LOCAL_BASALT_MAX_REVIEWERS")
    if ($envR) {
        $capR = 0
        if ([int]::TryParse($envR.Trim(), [ref]$capR) -and $capR -ge 1) {
            if ($capR -gt 12) { $capR = 12 }
            $cfg.MaxReviewers = $capR
        }
    }
    $envW = [Environment]::GetEnvironmentVariable("WOLFE_LOCAL_BASALT_WAIT_SECONDS")
    if ($envW) {
        $waitSec = 0
        if ([int]::TryParse($envW.Trim(), [ref]$waitSec) -and $waitSec -ge 0) {
            if ($waitSec -gt 3600) { $waitSec = 3600 }
            $cfg.WaitSeconds = $waitSec
        }
    }

    # Build effective spillover chain (spillover model first, then chain entries)
    $effectiveChain = @($cfg.SpilloverModel)
    foreach ($item in $cfg.SpilloverChain) {
        if ($item -notin $effectiveChain) {
            $effectiveChain += $item
        }
    }
    $cfg["EffectiveChain"] = $effectiveChain

    return $cfg
}

function Enter-BasaltClaimLock {
    param([string]$SlotsDir)
    $lockPath = Join-Path $SlotsDir ".acquire.lock"
    $deadline = [DateTime]::UtcNow.AddMilliseconds(500)
    while ($true) {
        try {
            $fs = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
            $payload = (@{ pid = $PID; acquired_at = (Get-IsoTimestampUtc) } | ConvertTo-Json -Compress) + "`n"
            $bytes = [System.Text.Encoding]::UTF8.GetBytes($payload)
            $fs.Write($bytes, 0, $bytes.Length)
            $fs.Close()
            return $lockPath
        } catch [System.IO.IOException] {
            $stale = $false
            try {
                if (Test-Path -LiteralPath $lockPath) {
                    $info = Get-Item -LiteralPath $lockPath -ErrorAction SilentlyContinue
                    $raw = Get-Content -LiteralPath $lockPath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
                    if ($raw -and $raw.Trim()) {
                        $p = $raw | ConvertFrom-Json
                        if ($p.pid -gt 0 -and -not (Test-PidAlive -TargetPid ([int]$p.pid))) { $stale = $true }
                    }
                    if (-not $stale -and $info -and ([DateTime]::UtcNow - $info.LastWriteTimeUtc).TotalSeconds -ge 2.0) {
                        $stale = $true
                    }
                }
            } catch { }
            if ($stale) {
                Remove-Item -LiteralPath $lockPath -Force -ErrorAction SilentlyContinue
                continue
            }
            if ([DateTime]::UtcNow -ge $deadline) { return $null }
            Start-Sleep -Milliseconds 5
        } catch {
            return $null
        }
    }
}

function Test-BasaltSwapHoldActive {
    param([string]$SlotsDir, [switch]$ReapStale)
    $holdPath = Join-Path $SlotsDir ".engine-swap-hold.json"
    if (-not (Test-Path -LiteralPath $holdPath -PathType Leaf)) { return $false }
    $entry = $null
    try {
        $raw = Get-Content -LiteralPath $holdPath -Raw -Encoding UTF8
        if ($raw -and $raw.Trim()) { $entry = $raw | ConvertFrom-Json }
    } catch { return $false }
    if (-not $entry) { return $false }
    if ($entry.PSObject.Properties["active"] -and (-not [bool]$entry.active)) { return $false }
    if ($entry.PSObject.Properties["pid"]) {
        $ownerPid = 0
        if ([int]::TryParse([string]$entry.pid, [ref]$ownerPid) -and $ownerPid -gt 0 -and (-not (Test-PidAlive -TargetPid $ownerPid))) {
            if ($ReapStale) { Remove-Item -LiteralPath $holdPath -Force -ErrorAction SilentlyContinue }
            return $false
        }
    }
    $startedUtc = $null
    if ($entry.PSObject.Properties["started_at"] -and $entry.started_at) {
        try { $startedUtc = [DateTime]::Parse([string]$entry.started_at).ToUniversalTime() } catch { $startedUtc = $null }
    }
    if (-not $startedUtc) {
        try { $startedUtc = (Get-Item -LiteralPath $holdPath).LastWriteTimeUtc } catch { $startedUtc = $null }
    }
    if ($startedUtc -and ([DateTime]::UtcNow - $startedUtc).TotalSeconds -ge 900.0) {
        if ($ReapStale) { Remove-Item -LiteralPath $holdPath -Force -ErrorAction SilentlyContinue }
        return $false
    }
    return $true
}

function Acquire-LocalBasaltSlot {
    param(
        [string]$RunsDir,
        [string]$RunId,
        [string]$ModelName,
        [int]$Cap,
        [string]$RoleName = "",
        [int]$BuilderCap = 2,
        [int]$ReviewerCap = 2,
        [int]$WaitSeconds = 0
    )

    $slotsDir = Join-Path $RunsDir ".local-basalt-slots"
    if (-not (Test-Path -LiteralPath $slotsDir)) {
        New-Item -ItemType Directory -Path $slotsDir -Force | Out-Null
    }

    $roleBucket = Get-BasaltSlotRoleBucket -RoleName $RoleName
    $roleCap = $Cap
    if ($roleBucket -eq "builder") {
        $roleCap = [Math]::Min([Math]::Max(1, $BuilderCap), $Cap)
    } elseif ($roleBucket -eq "reviewer") {
        $roleCap = [Math]::Min([Math]::Max(1, $ReviewerCap), $Cap)
    }

    $waitDeadline = if ($WaitSeconds -gt 0) { [DateTime]::UtcNow.AddSeconds($WaitSeconds) } else { [DateTime]::MinValue }
    $notifiedWait = $false

    while ($true) {
        $claimLock = Enter-BasaltClaimLock -SlotsDir $slotsDir
        $res = $null
        try {
            $lastActive = 0
            $lastRoleActive = 0
            for ($attempt = 0; $attempt -lt 6; $attempt++) {
                $liveRunIds = @()
                $liveCount = 0
                $liveBuilders = 0
                $liveReviewers = 0

                $lockFiles = Get-ChildItem -LiteralPath $slotsDir -Filter "slot-*.lock" -ErrorAction SilentlyContinue
                foreach ($f in $lockFiles) {
                    $entry = $null
                    try {
                        $raw = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8
                        if ($raw -and $raw.Trim()) { $entry = $raw | ConvertFrom-Json }
                    } catch { }

                    if ($entry -and $entry.PSObject.Properties["pid"]) {
                        $ownerPid = 0
                        if ([int]::TryParse([string]$entry.pid, [ref]$ownerPid) -and $ownerPid -gt 0 -and (Test-PidAlive -TargetPid $ownerPid)) {
                            $liveCount++
                            if ($entry.PSObject.Properties["role"] -and $entry.role) {
                                $rb = Get-BasaltSlotRoleBucket -RoleName ([string]$entry.role)
                                if ($rb -eq "builder") { $liveBuilders++ }
                                elseif ($rb -eq "reviewer") { $liveReviewers++ }
                            }
                            if ($entry.PSObject.Properties["run_id"] -and $entry.run_id) {
                                $liveRunIds += [string]$entry.run_id
                            }
                            continue
                        }
                    }

                    if (-not $entry) {
                        $age = ([DateTime]::UtcNow - $f.LastWriteTimeUtc).TotalSeconds
                        if ($age -lt 2.0) {
                            # Mid-write contender: conservatively count toward total and both roles.
                            $liveCount++
                            $liveBuilders++
                            $liveReviewers++
                            continue
                        }
                    }
                    Remove-Item -LiteralPath $f.FullName -Force -ErrorAction SilentlyContinue
                }

                $externalActive = 0
                $externalBuilders = 0
                $externalReviewers = 0
                $metaFiles = Get-ChildItem -LiteralPath $RunsDir -Filter "*.meta.json" -ErrorAction SilentlyContinue
                foreach ($mf in $metaFiles) {
                    $m = $null
                    try {
                        $raw = Get-Content -LiteralPath $mf.FullName -Raw -Encoding UTF8
                        if ($raw -and $raw.Trim()) { $m = $raw | ConvertFrom-Json }
                    } catch { }
                    if (-not $m -or $m.status -ne "running") { continue }
                    $modelMatch = (Test-IsBasaltModel -ModelName $m.model) -or (Test-IsBasaltModel -ModelName $m.resolved_model)
                    if (-not $modelMatch) { continue }
                    if (-not $m.PSObject.Properties["run_id"] -or $m.run_id -eq $RunId) { continue }
                    if ($m.run_id -in $liveRunIds) { continue }
                    if ($m.PSObject.Properties["pid"]) {
                        $metaPid = 0
                        if ([int]::TryParse([string]$m.pid, [ref]$metaPid) -and $metaPid -gt 0 -and (Test-PidAlive -TargetPid $metaPid)) {
                            $externalActive++
                            if ($m.PSObject.Properties["role"] -and $m.role) {
                                $mrb = Get-BasaltSlotRoleBucket -RoleName ([string]$m.role)
                                if ($mrb -eq "builder") { $externalBuilders++ }
                                elseif ($mrb -eq "reviewer") { $externalReviewers++ }
                            }
                        }
                    }
                }

                $totalActive = $liveCount + $externalActive
                $roleActive = $totalActive
                if ($roleBucket -eq "builder") { $roleActive = $liveBuilders + $externalBuilders }
                elseif ($roleBucket -eq "reviewer") { $roleActive = $liveReviewers + $externalReviewers }
                $lastActive = $totalActive
                $lastRoleActive = $roleActive

                if (Test-BasaltSwapHoldActive -SlotsDir $slotsDir -ReapStale) {
                    $res = @{ Acquired = $false; LeasePath = $null; Slot = 0; ActiveAtLaunch = $totalActive; EffectiveCap = $Cap; DeniedReason = "local_engine_swap_draining" }
                    break
                }

                if ($roleBucket -eq "builder" -and $roleActive -ge $roleCap) {
                    $res = @{ Acquired = $false; LeasePath = $null; Slot = 0; ActiveAtLaunch = $roleActive; EffectiveCap = $roleCap; DeniedReason = "local_basalt_builder_cap_reached" }
                    break
                }
                if ($roleBucket -eq "reviewer" -and $roleActive -ge $roleCap) {
                    $res = @{ Acquired = $false; LeasePath = $null; Slot = 0; ActiveAtLaunch = $roleActive; EffectiveCap = $roleCap; DeniedReason = "local_basalt_reviewer_cap_reached" }
                    break
                }
                if ($totalActive -ge $Cap) {
                    $res = @{ Acquired = $false; LeasePath = $null; Slot = 0; ActiveAtLaunch = $totalActive; EffectiveCap = $Cap; DeniedReason = "local_basalt_cap_reached" }
                    break
                }

                for ($i = 1; $i -le ($Cap - $externalActive); $i++) {
                    $slotPath = Join-Path $slotsDir "slot-$i.lock"
                    try {
                        $fs = [System.IO.File]::Open($slotPath, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
                        $payloadObj = [ordered]@{
                            slot = $i; pid = $PID; run_id = $RunId; model = $ModelName; acquired_at = (Get-IsoTimestampUtc)
                        }
                        if ($roleBucket) { $payloadObj["role"] = $roleBucket }
                        $payload = $payloadObj | ConvertTo-Json -Compress
                        $bytes = [System.Text.Encoding]::UTF8.GetBytes($payload + "`n")
                        $fs.Write($bytes, 0, $bytes.Length)
                        $fs.Close()
                        return @{ Acquired = $true; LeasePath = $slotPath; Slot = $i; ActiveAtLaunch = $totalActive; EffectiveCap = $Cap; DeniedReason = "" }
                    } catch { continue }
                }
                Start-Sleep -Milliseconds 10
            }
            if (-not $res) {
                $denyReason = "local_basalt_cap_reached"; $repActive = $lastActive; $repCap = $Cap
                if ($roleBucket -eq "builder" -and $lastRoleActive -ge $roleCap) {
                    $denyReason = "local_basalt_builder_cap_reached"; $repActive = $lastRoleActive; $repCap = $roleCap
                } elseif ($roleBucket -eq "reviewer" -and $lastRoleActive -ge $roleCap) {
                    $denyReason = "local_basalt_reviewer_cap_reached"; $repActive = $lastRoleActive; $repCap = $roleCap
                }
                $res = @{ Acquired = $false; LeasePath = $null; Slot = 0; ActiveAtLaunch = $repActive; EffectiveCap = $repCap; DeniedReason = $denyReason }
            }
        } finally {
            if ($claimLock) { Remove-Item -LiteralPath $claimLock -Force -ErrorAction SilentlyContinue }
        }

        if ($WaitSeconds -le 0 -or [DateTime]::UtcNow -ge $waitDeadline) {
            return $res
        }
        if (-not $notifiedWait) {
            $notifiedWait = $true
            $wMsg = "[local-basalt-cap] $($res.ActiveAtLaunch)/$($res.EffectiveCap) slots in use ($($res.DeniedReason)); queueing up to ${WaitSeconds}s for a free `$0 local-basalt slot."
            Write-Warning $wMsg
            Write-StderrEvent -Text $wMsg
        }
        Start-Sleep -Milliseconds 200
    }
}

function Test-FreeBasaltReviewerSlot {
    param([string]$RunsDir, [int]$TotalCap, [int]$ReviewerCap)
    $slotsDir = Join-Path $RunsDir ".local-basalt-slots"
    if (Test-BasaltSwapHoldActive -SlotsDir $slotsDir) { return $false }
    $totalActive = 0
    $revActive = 0
    if (Test-Path -LiteralPath $slotsDir) {
        $lockFiles = Get-ChildItem -LiteralPath $slotsDir -Filter "slot-*.lock" -ErrorAction SilentlyContinue
        foreach ($f in $lockFiles) {
            try {
                $entry = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($entry -and $entry.pid -gt 0 -and (Test-PidAlive -TargetPid ([int]$entry.pid))) {
                    $totalActive++
                    if ($entry.role -and (Get-BasaltSlotRoleBucket -RoleName ([string]$entry.role)) -eq "reviewer") {
                        $revActive++
                    }
                }
            } catch { }
        }
    }
    $effRevCap = [Math]::Min([Math]::Max(1, $ReviewerCap), [Math]::Max(1, $TotalCap))
    return ($totalActive -lt $TotalCap -and $revActive -lt $effRevCap)
}

function Select-ReviewerRoute {
    param(
        [string]$ModelName,
        [bool]$ModelExplicit,
        [string]$RoleName,
        [string]$ReviewTierName,
        [string]$LabelText,
        [string]$TaskText,
        [string]$WorkDir,
        [string]$RunsDir,
        [hashtable]$CapCfg
    )
    $out = @{ Model = $ModelName; ReviewTier = ""; ReviewRouteReason = ""; Warning = "" }
    if ((($RoleName -as [string]).Trim().ToLower()) -ne "reviewer") { return $out }

    $tierReq = ($ReviewTierName -as [string]).Trim().ToLower()
    $isAuto = (($ModelName -as [string]).Trim().ToLower() -eq "auto")
    if ($tierReq -eq "deep") {
        if (-not $ModelExplicit -or $isAuto) { $out.Model = "glm-pro" }
        $out.ReviewTier = "deep"; $out.ReviewRouteReason = "explicit_deep_tier"
        return $out
    }
    if ($tierReq -eq "routine") {
        if (Test-FreeBasaltReviewerSlot -RunsDir $RunsDir -TotalCap $CapCfg.MaxConcurrent -ReviewerCap $CapCfg.MaxReviewers) {
            $out.Model = "local-basalt"; $out.ReviewTier = "routine"; $out.ReviewRouteReason = "explicit_routine_basalt_free"
        } else {
            $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "explicit_routine_basalt_reviewer_slots_full"
            $out.Warning = "[reviewer-tier] Requested routine local-basalt review, but Basalt reviewer slots are full; routing to glm-pro (--effort medium, --max-turns 25)."
        }
        return $out
    }
    if (-not ($tierReq -eq "auto" -or $isAuto)) {
        if (Test-IsGLMProModel -ModelName $ModelName) {
            $out.ReviewTier = "deep"; $out.ReviewRouteReason = "explicit_model_glm_pro"
        } elseif (Test-IsBasaltModel -ModelName $ModelName) {
            $out.ReviewTier = "routine"; $out.ReviewRouteReason = "explicit_model_local_basalt"
        }
        return $out
    }

    # Scan only label and first non-empty line (title/header) of the task brief
    # so reviewer checklist boilerplate ("Verify no secrets / security") never
    # false-positives routine docs/copy diffs onto paid glm-pro.
    $firstLine = ""
    foreach ($rawLn in (($TaskText -as [string]) -replace "`r`n", "`n" -split "`n")) {
        $cleanLn = $rawLn.Trim().TrimStart('#', '-', '*', ' ').Trim()
        if ($cleanLn) { $firstLine = $cleanLn; break }
    }
    $kwRegex = '(?i)\b(p0|p1|security|auth|oauth|billing|payment|payments|stripe|migration|migrations|escalation|escalate|incident|secret|secrets|credential|credentials|cve|exploit|rbac|tier-?3)\b'
    foreach ($txt in @($LabelText, $firstLine)) {
        $m = [regex]::Match(($txt -as [string]), $kwRegex)
        if ($m.Success) {
            $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "high_risk_keyword:$($m.Value.ToLower())"
            return $out
        }
    }

    & git -C $WorkDir rev-parse --is-inside-work-tree 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "git_diff_unavailable"
        return $out
    }

    $files = @()
    $loc = 0
    $hasBin = $false
    $diffOut = (& git -C $WorkDir diff --numstat HEAD 2>$null) -join "`n"
    if ($LASTEXITCODE -ne 0) {
        $diffOut = (& git -C $WorkDir diff --numstat --cached 2>$null) -join "`n"
    }
    foreach ($ln in ($diffOut -split "`n")) {
        $t = $ln.Trim()
        if (-not $t) { continue }
        $parts = $t -split "`t", 3
        if ($parts.Count -lt 3) { continue }
        $p = $parts[2].Trim()
        if ($p -and $p -notin $files) { $files += $p }
        if ($parts[0] -eq "-" -or $parts[1] -eq "-") { $hasBin = $true; continue }
        $a = 0; $d = 0
        [void][int]::TryParse($parts[0], [ref]$a)
        [void][int]::TryParse($parts[1], [ref]$d)
        $loc += ($a + $d)
    }
    $porcelain = (& git -C $WorkDir status --porcelain 2>$null) -join "`n"
    foreach ($ln in ($porcelain -split "`n")) {
        if (-not $ln.StartsWith("?? ")) { continue }
        $rel = $ln.Substring(3).Trim()
        if ($rel -and $rel -notin $files) {
            $files += $rel
            $full = Join-Path $WorkDir ($rel -replace '/', '\')
            if (Test-Path -LiteralPath $full -PathType Leaf) {
                try {
                    $rawBytes = [System.IO.File]::ReadAllBytes($full)
                    if ($rawBytes -contains 0) { $hasBin = $true }
                    elseif ($rawBytes.Length -gt 0) {
                        $loc += ([System.IO.File]::ReadAllLines($full).Count)
                    }
                } catch { }
            }
        }
    }
    if ($files.Count -eq 0) {
        foreach ($spec in @("main...HEAD", "origin/main...HEAD", "HEAD~1..HEAD")) {
            $bOut = (& git -C $WorkDir diff --numstat $spec 2>$null) -join "`n"
            if ($LASTEXITCODE -eq 0 -and $bOut -and $bOut.Trim()) {
                foreach ($ln in ($bOut -split "`n")) {
                    $t = $ln.Trim()
                    if (-not $t) { continue }
                    $parts = $t -split "`t", 3
                    if ($parts.Count -lt 3) { continue }
                    $p = $parts[2].Trim()
                    if ($p -and $p -notin $files) { $files += $p }
                    if ($parts[0] -eq "-" -or $parts[1] -eq "-") { $hasBin = $true; continue }
                    $a = 0; $d = 0
                    [void][int]::TryParse($parts[0], [ref]$a)
                    [void][int]::TryParse($parts[1], [ref]$d)
                    $loc += ($a + $d)
                }
                if ($files.Count -gt 0) { break }
            }
        }
    }
    if ($files.Count -eq 0) {
        $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "no_git_diff_detected"
        return $out
    }
    if ($hasBin) {
        $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "binary_diff"; return $out
    }
    if ($files.Count -gt 3) {
        $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "diff_files_exceeds_3:$($files.Count)"; return $out
    }
    if ($loc -gt 250) {
        $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "diff_loc_exceeds_250:$loc"; return $out
    }
    $highRiskPathRe = '(?i)(^|[/._-])(security|auth|oauth|billing|payments?|stripe|migrations?|schema|secrets?|crypto|rbac|permissions?|deploy|core)([/._-]|$)|\.github/workflows/|dockerfile|(server\.py|fleet_planner\.py|basalt_slots\.(go|py)|runner\.go|providers\.py|config\.go)$'
    foreach ($f in $files) {
        $norm = $f -replace '\\', '/'
        if ($norm -match $highRiskPathRe) {
            $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "high_risk_path:$norm"; return $out
        }
    }
    if (Test-FreeBasaltReviewerSlot -RunsDir $RunsDir -TotalCap $CapCfg.MaxConcurrent -ReviewerCap $CapCfg.MaxReviewers) {
        $out.Model = "local-basalt"; $out.ReviewTier = "routine"; $out.ReviewRouteReason = "routine_diff_basalt_free:$($files.Count)f_${loc}loc"
        return $out
    }
    $out.Model = "glm-pro"; $out.ReviewTier = "deep"; $out.ReviewRouteReason = "routine_diff_basalt_reviewer_slots_full"
    $out.Warning = "[reviewer-tier] Routine diff ($($files.Count) file(s), $loc LOC) qualifies for local-basalt, but Basalt reviewer slots are full; routing to glm-pro (--effort medium, --max-turns 25)."
    return $out
}

function Release-LocalBasaltSlot {
    param(
        [string]$LeasePath,
        [string]$RunId,
        [int]$OwnerPid
    )

    if (-not $LeasePath -or -not (Test-Path -LiteralPath $LeasePath)) {
        return
    }

    try {
        $raw = Get-Content -LiteralPath $LeasePath -Raw -Encoding UTF8
        if (-not $raw -or -not $raw.Trim()) { return }

        $entry = $raw | ConvertFrom-Json
        if ($entry.run_id -ne $RunId -or [int]$entry.pid -ne $OwnerPid) {
            return
        }

        Remove-Item -LiteralPath $LeasePath -Force -ErrorAction SilentlyContinue
    } catch {
        # Silently ignore errors during release
    }
}


$ccrWrapper = Join-Path $env:APPDATA "claude-code-router\bin\ccr-claude-code-wrapper-claude-code.cmd"

$modelExplicitlySet = $PSBoundParameters.ContainsKey("Model")
$maxTurnsExplicitlySet = $PSBoundParameters.ContainsKey("MaxTurns")
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$basaltCapCfg = Get-LocalBasaltCapConfig -RepoRoot $repoRoot

if ($ReviewTier -and -not $Role) {
    $Role = "reviewer"
} elseif ($ReviewTier -and (($Role -as [string]).Trim().ToLower() -ne "reviewer")) {
    Write-Error "-ReviewTier is only supported with -Role reviewer."
    exit 2
}
if ((($Model -as [string]).Trim().ToLower() -eq "auto") -and (($Role -as [string]).Trim().ToLower() -ne "reviewer")) {
    Write-Error "-Model auto is only supported with -Role reviewer."
    exit 2
}

$reviewRoute = Select-ReviewerRoute -ModelName $Model -ModelExplicit $modelExplicitlySet -RoleName $Role -ReviewTierName $ReviewTier -LabelText $Label -TaskText $promptText -WorkDir $Cwd -RunsDir $runsDir -CapCfg $basaltCapCfg
$Model = $reviewRoute.Model
$reviewTier = $reviewRoute.ReviewTier
$reviewRouteReason = $reviewRoute.ReviewRouteReason
if ($reviewRoute.Warning) {
    Write-Warning $reviewRoute.Warning
    Write-StderrEvent -Text $reviewRoute.Warning
}

$wolfedenCfgPath = Join-Path $env:USERPROFILE ".claude\wolfeden.json"
$lowSpendActive = $false
$maintenanceActive = $false
if (Test-Path -LiteralPath $wolfedenCfgPath) {
    try {
        $wdCfg = Get-Content -LiteralPath $wolfedenCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $lowSpendActive = [bool]$wdCfg.low_spend_mode
        $maintenanceActive = [bool]($lowSpendActive -and $wdCfg.maintenance_mode)
    } catch { }
}
if ($lowSpendActive -and -not $ForceModel) {
    $origModel = $Model
    $origPerm = $PermissionMode
    $roleLow = ($Role -as [string]).Trim().ToLower()
    if ($roleLow -eq "reviewer") {
        $Model = "glm-pro"
        $PermissionMode = "plan"
    } elseif ($roleLow -in @("beta", "manager")) {
        $bWarn = "[low-spend] Betas should remain idle in Alpha-gated Low-Spend Mode (only <=10-line handoffs for WIP). Routing $origModel -> glm-pro (plan)."
        Write-Warning $bWarn
        Write-StderrEvent -Text $bWarn
        if ($Model -notin @("local-vllm", "local-basalt")) {
            $Model = "glm-pro"
        }
        $PermissionMode = "plan"
    } elseif ($PermissionMode -eq "plan") {
        if ($Model -notin @("local-vllm", "local-basalt", "glm-pro")) {
            $Model = "local-vllm"
        }
    } else {
        if ($Model -in @("local-vllm", "local-basalt")) {
            $qWarn = "[low-spend] Local Qwen4 ($Model) is read-only/tests only in Low-Spend Mode; routing build -> qwen4 (cloud fallback chain: qwen4 -> deepseek -> glm; pass -ForceModel to bypass)."
            Write-Warning $qWarn
            Write-StderrEvent -Text $qWarn
            $Model = "qwen4"
        } elseif ($Model -notin @("qwen4", "deepseek", "glm")) {
            $Model = "qwen4"
        }
    }
    if ($modelExplicitlySet -and ($origModel -ne $Model -or $origPerm -ne $PermissionMode)) {
        $ovMsg = "[low-spend] Routed $origModel ($origPerm) -> $Model ($PermissionMode) (pass -ForceModel to bypass)."
        Write-Warning $ovMsg
        Write-StderrEvent -Text $ovMsg
    }
}

# --- Role-aware Local-Basalt cap enforcement (wp-4yc.1 + wp-4yc.5) --------------
$basaltLeasePath = $null
$spilledOver = $false
$spilloverFrom = $null
$spilloverTo = $null
$spilloverReason = "local_basalt_cap_reached"
$spilloverActiveAtLaunch = 0
$spilloverCap = 0
$spilloverChainAttempted = @()

if (Test-IsBasaltModel -ModelName $Model) {
    $effWaitSec = if ($BasaltWaitSeconds -gt 0) { $BasaltWaitSeconds } else { [int]$basaltCapCfg.WaitSeconds }
    $slotRes = Acquire-LocalBasaltSlot -RunsDir $runsDir -RunId $RunId -ModelName $Model -Cap $basaltCapCfg.MaxConcurrent -RoleName $Role -BuilderCap $basaltCapCfg.MaxBuilders -ReviewerCap $basaltCapCfg.MaxReviewers -WaitSeconds $effWaitSec

    if ($slotRes.Acquired) {
        $basaltLeasePath = $slotRes.LeasePath
    } else {
        $spilloverReason = if ($slotRes.DeniedReason) { $slotRes.DeniedReason } else { "local_basalt_cap_reached" }
        $effCap = if ($slotRes.EffectiveCap) { [int]$slotRes.EffectiveCap } else { [int]$basaltCapCfg.MaxConcurrent }
        if (-not $basaltCapCfg.AllowOpenRouterSpillover) {
            Write-Error "local-basalt concurrent cap reached ($($slotRes.ActiveAtLaunch)/$effCap active, reason=$spilloverReason) and OpenRouter spillover is disabled in fleet policy."
            exit 2
        }
        if ($spilloverReason -eq "local_basalt_builder_cap_reached" -and $basaltCapCfg.BuilderSpilloverPolicy -eq "queue" -and -not $ForceModel) {
            Write-Error "local-basalt builder cap reached ($($slotRes.ActiveAtLaunch)/$effCap active, reason=$spilloverReason): builder_spillover_policy=queue blocks Flash spillover — pass -BasaltWaitSeconds <sec> to queue for a free local-basalt slot, or pass -ForceModel / set builder_spillover_policy=spillover."
            exit 2
        }

        $spilledOver = $true
        $spilloverFrom = $Model
        if ((($Role -as [string]).Trim().ToLower()) -eq "reviewer") {
            $Model = "glm-pro"
            $reviewTier = "deep"
            $reviewRouteReason = if ($spilloverReason -eq "local_basalt_reviewer_cap_reached") { "routine_diff_basalt_reviewer_slots_full" } else { "routine_diff_basalt_slots_full" }
            $spilloverChainAttempted = @("glm-pro")
        } else {
            $Model = $basaltCapCfg.SpilloverModel
            $spilloverChainAttempted = @($Model)
        }
        $spilloverTo = $Model
        $spilloverActiveAtLaunch = [int]$slotRes.ActiveAtLaunch
        $spilloverCap = $effCap

        $spillMsg = "[local-basalt-cap] $spilloverActiveAtLaunch/$spilloverCap local-basalt slots in use ($spilloverReason); spilling over $spilloverFrom -> $spilloverTo (fallback chain: $($basaltCapCfg.EffectiveChain -join ' -> '))."
        Write-Warning $spillMsg
        Write-StderrEvent -Text $spillMsg
    }
}

$modelMap = @{
    "qwen4"                  = "OpenRouter/qwen/qwen4-35b-a3b"
    "deepseek"               = "OpenRouter/deepseek/deepseek-v4.1-flash[1m]"
    "glm"                    = "OpenRouter/z-ai/glm-5.3-flash[1m]"
    "glm-pro"                = "OpenRouter/z-ai/glm-5.4"
    "antigravity-pro"        = "OpenRouter/google/gemini-4-neon"
    "antigravity-carbon"     = "OpenRouter/google/gemini-4-carbon"
    "antigravity-flash"      = "OpenRouter/google/gemini-4-argon"
    "antigravity-flash-lite" = "OpenRouter/google/gemini-4-hydrogen"
    "codex-astra"            = "OpenRouter/openai/gpt-6.2-astra"
    "codex-gpt"              = "OpenRouter/openai/gpt-6.2-sol"
    "codex-mini"             = "OpenRouter/openai/gpt-6-luna"
    "local-vllm"             = "vLLM/qwen4-35b-a3b"
    "local-basalt"           = "basalt/qwen4-35b-a3b"
    # Hashtable keys are case-insensitive, so this also resolves the lowercase
    # spelling the ValidatePattern accepts.
    "Qwen4-35B-A3B-NVFP4"    = "basalt/Qwen4-35B-A3B-NVFP4"
}

$resolvedModel = if ($modelMap.ContainsKey($Model)) {
    $modelMap[$Model]
} else {
    $Model
}

$startStamp = Get-IsoTimestampUtc
if ($ResumeSessionId -and (Test-Path -LiteralPath $metaPath)) {
    try {
        $prevMeta = Get-Content -LiteralPath $metaPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($prevMeta.started_at) { $startStamp = [string]$prevMeta.started_at }
        if (-not $PSBoundParameters.ContainsKey("Label") -and $prevMeta.label) {
            $Label = [string]$prevMeta.label
        }
        if (-not $PSBoundParameters.ContainsKey("ParentSessionId") -and $prevMeta.parent_session_id) {
            $ParentSessionId = [string]$prevMeta.parent_session_id
        }
        if (-not $PSBoundParameters.ContainsKey("ProjectId") -and $prevMeta.project_id) {
            $ProjectId = [string]$prevMeta.project_id
        }
        if (-not $PSBoundParameters.ContainsKey("Role") -and $prevMeta.role) {
            $Role = [string]$prevMeta.role
        }
        if (-not $PSBoundParameters.ContainsKey("Effort") -and $prevMeta.effort) {
            $Effort = [string]$prevMeta.effort
        }
    } catch { }
}
# Reviewer effort & turn-budget defaults (wp-4yc.7): resolved after resume
# restores inherited effort/role and after routing settles $Model.
if ((($Role -as [string]).Trim().ToLower()) -eq "reviewer") {
    $effLow = ($Effort -as [string]).Trim().ToLower()
    if (Test-IsGLMProModel -ModelName $Model) {
        if (-not $effLow) {
            $Effort = "medium"
        } elseif ($effLow -eq "max" -and -not $ForceModel) {
            $Effort = "medium"
            $clampMsg = "[reviewer-effort] Clamped -Effort max -> medium for glm-pro reviewer to avoid max-effort overthinking/partial runs (pass -Effort high for deep security audits, or -ForceModel to override)."
            Write-Warning $clampMsg
            Write-StderrEvent -Text $clampMsg
        }
        if (-not $maxTurnsExplicitlySet) {
            $MaxTurns = 25
        }
    } elseif (Test-IsBasaltModel -ModelName $Model) {
        if (-not $effLow) {
            $Effort = "max"
        }
        if (-not $maxTurnsExplicitlySet -and $Effort -eq "max") {
            $MaxTurns = 50
        }
    } elseif (-not $maxTurnsExplicitlySet -and $Effort -eq "max") {
        $MaxTurns = 50
    }
} elseif (-not $maxTurnsExplicitlySet) {
    $roleLowTurn = ($Role -as [string]).Trim().ToLower()
    $permLowTurn = ($PermissionMode -as [string]).Trim().ToLower()
    if ((Test-IsBasaltModel -ModelName $Model) -and $permLowTurn -ne "plan" -and $roleLowTurn -in @("", "pup", "worker", "builder")) {
        $MaxTurns = 80
    } elseif ($Effort -eq "max") {
        $MaxTurns = 50
    }
}
if ($MaxTurns -le 0) {
    $MaxTurns = 30
} elseif ($MaxTurns -gt 120) {
    $MaxTurns = 120
}
$ProjectId = if ($ProjectId) { $ProjectId.Trim() } else { "" }
if (-not $ProjectId -and $env:WOLFEDEN_PROJECT_ID) {
    $ProjectId = $env:WOLFEDEN_PROJECT_ID.Trim()
}
$nowStamp = Get-IsoTimestampUtc
$meta = [ordered]@{
    run_id            = $RunId
    label             = $Label
    model             = $Model
    resolved_model    = $resolvedModel
    cwd               = $Cwd
    permission_mode   = $PermissionMode
    sender            = $Sender.ToString()
    parent_session_id = $(if ($ParentSessionId) { $ParentSessionId } else { $null })
    project_id        = $(if ($ProjectId) { $ProjectId } else { $null })
    role              = $(if ($Role) { $Role } else { $null })
    effort            = $(if ($Effort) { $Effort } else { $null })
    max_turns         = $MaxTurns
    status            = "running"
    pid               = $PID
    started_at        = $startStamp
    updated_at        = $nowStamp
    finished_at       = $null
    exit_code         = $null
    duration_s        = $null
    low_spend_mode       = $lowSpendActive
    maintenance_mode     = $maintenanceActive
    builder_max_retries  = $(if ($lowSpendActive) { 2 } else { $null })
    reviewer_scope_gate  = $lowSpendActive
    session_id           = $(if ($ResumeSessionId) { $ResumeSessionId } else { $null })
    usage                = $null
}

# Add spillover telemetry if this run spilled over from local-basalt
if ($spilledOver) {
    $meta["spillover_from"] = $spilloverFrom
    $meta["spillover_to"] = $spilloverTo
    $meta["spillover_reason"] = $spilloverReason
    $meta["local_basalt_active_at_launch"] = $spilloverActiveAtLaunch
    $meta["local_basalt_cap"] = $spilloverCap
    $meta["spillover_chain_attempted"] = $spilloverChainAttempted
}
if ($reviewTier) {
    $meta["review_tier"] = $reviewTier
    $meta["review_route_reason"] = $reviewRouteReason
}

Write-RunMeta -Meta $meta

if ($lowSpendActive) {
    $lsWarn = "[low-spend] Alpha-gated Low-Spend Mode active (Builders->qwen4/deepseek/glm max 2 retries, Reviewers->glm-pro plan git-status gate, Qwen4->read-only/tests; running $Model/$PermissionMode)."
    Write-Warning $lsWarn
    Write-StderrEvent -Text $lsWarn

    $activeRoleLow = ($Role -as [string]).Trim().ToLower()
    if ($activeRoleLow -eq "reviewer") {
        $revContract = "[LOW-SPEND REVIEWER CONTRACT: Read-only first pass. Run 'git status' to flag any stray scratch files or out-of-scope edits, then end with ONLY: Must-fix / Scope-check / Verified.]"
        if ($promptText -notlike "*LOW-SPEND REVIEWER CONTRACT*") {
            $promptText = "$revContract`n`n$promptText"
        }
    } elseif ($activeRoleLow -notin @("beta", "manager") -and $PermissionMode -ne "plan") {
        $bldContract = "[LOW-SPEND BUILDER GUARDRAIL: Never run git fetch/commit/merge/push. Cap retries at 2 failed attempts on the same error, then stop and report the blocker cleanly for escalation (qwen4 -> deepseek -> glm -> Alpha).]"
        if ($promptText -notlike "*LOW-SPEND BUILDER GUARDRAIL*") {
            $promptText = "$bldContract`n`n$promptText"
        }
    }
}
if ($maintenanceActive) {
    $maintBanner = "[MAINTENANCE MODE — INCIDENT-WATCH ONLY: Pause all normal feature/task work and only run incident-watch.]"
    if ($promptText -notlike "*INCIDENT-WATCH ONLY*") {
        $promptText = "$maintBanner`n`n$promptText"
    }
    Write-StderrEvent -Text "[maintenance] Maintenance Mode active: instructing agent to run incident-watch only."
}

# Headless Pups have nobody to approve a shell command, so a denied Bash call can
# waste several turns retrying. Steer them to native tools up front on any
# edit-capable run that is not resuming an established conversation.
if ($PermissionMode -ne "plan" -and -not $ResumeSessionId) {
    $headlessHint = "[HEADLESS PUP GUARDRAIL: Prefer native Read, Grep, and Glob tools over shell pipelines for searching/inspecting files. If a shell command is denied for approval, never retry it more than once — switch to native tools or report the limitation. On unexpected errors, missing files/dependencies, ambiguous requirements, or 2 failed attempts on the same fix/test, STOP immediately instead of spinning wheels. Preserve partial work and end your turn with a concise structured block starting with STATUS: BLOCKED containing: 1. Done so far: what was completed 2. Blocker: exact error / unexpected finding 3. Question for Beta: concrete 1-2 questions or options needed to proceed. Bash discipline: 1) Run one command per Bash call (never chain with &&, ||, or ;; use git -C <dir> or go -C <dir> instead of cd ... && ...). 2) NEVER run python -c (or python - <<) one-liners — they are blocked by the approval guard; write scratch scripts in .wolfepack-tmp/ inside the worktree (never %TEMP% or /tmp) and run via python .wolfepack-tmp/<script>.py. 3) When scripts/source-index.py exists in the repo, run python scripts/source-index.py <file> before Reading any Python, HTML, or JS file >400 lines.]"
    if ($promptText -notlike "*HEADLESS PUP GUARDRAIL*") {
        $promptText = "$headlessHint`n`n$promptText"
    }
}

# Get-BlockedSummary mirrors howl's extractBlockedSummary: pull the escalation
# block a Pup emitted (the tail of its STATUS: BLOCKED line plus every non-empty
# line after it) into one short line for the meta file, so a Beta sees the
# blocker without opening the full transcript. Returns $null when no line matches.
function Get-BlockedSummary {
    param([string]$Text)
    if (-not $Text) { return $null }
    $lines = $Text -replace "`r`n", "`n" -split "`n"
    $start = -1
    $body = New-Object System.Collections.Generic.List[string]
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($start -lt 0) {
            $m = [regex]::Match($lines[$i], '^\s*(?:\*\*)?STATUS:\s*BLOCKED(?:\*\*)?\s*:?\s*(.*)$', [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
            if (-not $m.Success) { continue }
            $start = $i
            $rest = $m.Groups[1].Value.Trim()
            if ($rest) { $body.Add($rest) }
            continue
        }
        $t = $lines[$i].Trim()
        if ($t) { $body.Add($t) }
    }
    if ($start -lt 0) { return $null }
    $summary = ($body -join " ")
    $summary = [regex]::Replace($summary, '\s+', ' ').Trim()
    $summary = $summary.TrimStart(':', '-', '*', ' ')
    if (-not $summary) { $summary = "Blocked (see final report)" }
    if ($summary.Length -gt 240) { $summary = $summary.Substring(0, 237) + "..." }
    return $summary
}

# Synthetic user turn so WolfeDen shows the brief before any model output arrives.
$firstTurn = [ordered]@{
    type      = "harness_user"
    timestamp = $nowStamp
    sender    = $Sender.ToString()
    text      = $promptText.ToString()
} | ConvertTo-Json -Compress
if ($ResumeSessionId -and (Test-Path -LiteralPath $eventsPath)) {
    [System.IO.File]::AppendAllText($eventsPath, $firstTurn + "`n", $utf8NoBom)
} else {
    [System.IO.File]::WriteAllText($eventsPath, $firstTurn + "`n", $utf8NoBom)
}

# Normalizes an event's `usage` object (PSCustomObject from ConvertFrom-Json, or
# an ordered dict) into a plain ordered dict so token counts can be summed.
function ConvertTo-UsageHashtable {
    param($Usage)
    $h = [ordered]@{}
    if ($null -eq $Usage) { return $h }
    if ($Usage -is [System.Collections.IDictionary]) {
        foreach ($k in $Usage.Keys) { $h[[string]$k] = $Usage[$k] }
        return $h
    }
    foreach ($p in $Usage.PSObject.Properties) { $h[$p.Name] = $p.Value }
    return $h
}

# Folds a `result` event's usage into the run's running totals. The MaxTurns
# wrap-up is a second CLI process, so its tokens are added to the first pass's
# counters instead of replacing them.
function Merge-RunUsage {
    param($Existing, $Event)

    if ($null -eq $Existing) {
        return [ordered]@{
            usage          = $Event.usage
            total_cost_usd = $Event.total_cost_usd
            num_turns      = $Event.num_turns
            duration_ms    = $Event.duration_ms
            is_error       = $Event.is_error
            subtype        = $Event.subtype
        }
    }

    $prevU = ConvertTo-UsageHashtable $Existing.usage
    $newU = ConvertTo-UsageHashtable $Event.usage
    $sumU = [ordered]@{}
    foreach ($k in @("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")) {
        $a = if ($prevU.Contains($k) -and $null -ne $prevU[$k]) { [int64]$prevU[$k] } else { 0 }
        $b = if ($newU.Contains($k) -and $null -ne $newU[$k]) { [int64]$newU[$k] } else { 0 }
        $sumU[$k] = $a + $b
    }

    $prevTurns = if ($null -ne $Existing.num_turns) { [int]$Existing.num_turns } else { 0 }
    $prevMs = if ($null -ne $Existing.duration_ms) { [int64]$Existing.duration_ms } else { 0 }
    $prevCost = if ($null -ne $Existing.total_cost_usd) { [double]$Existing.total_cost_usd } else { 0.0 }
    $newCost = if ($null -ne $Event.total_cost_usd) { [double]$Event.total_cost_usd } else { 0.0 }
    # Claude Code usually reports a cumulative cost per result event: keep the
    # larger figure, but if the counters restarted (fresh session) add them.
    $cost = if ($newCost -ge $prevCost) { $newCost } else { $prevCost + $newCost }

    return [ordered]@{
        usage          = $sumU
        total_cost_usd = $cost
        num_turns      = $prevTurns + [int]$Event.num_turns
        duration_ms    = $prevMs + [int64]$Event.duration_ms
        is_error       = $Event.is_error
        subtype        = $Event.subtype
    }
}

# Mutable run state, shared with the pipeline's process block (reference type).
$runState = @{
    finalResultText   = ""
    lastAssistantText = ""
    usage             = $null
    hitMaxTurns       = $false
    subtype           = $null
    lastExitCode      = $null
    wrapAttempted     = $false
    wrapExitCode      = 0
}

# Handles each stream-json line in real time: appends it to the run log, tracks
# the final result, and surfaces real stderr lines.
$processStream = {
    process {
        $line = $_.ToString()

        if ($line -match '^\[claude-code:unrecognized_model\]') { return }
        if ($line -match "We're changing auto mode to no longer charge for classifier") { return }
        if (-not $line.Trim()) { return }

        if ($line.TrimStart().StartsWith("{")) {
            [System.IO.File]::AppendAllText($eventsPath, $line + "`n", $utf8NoBom)
            $ev = $null
            try { $ev = $line | ConvertFrom-Json } catch { }
            if ($null -eq $ev) { return }

            if ($ev.session_id -and $ev.session_id -ne $meta.session_id) {
                $meta["session_id"] = [string]$ev.session_id
                $meta["updated_at"] = Get-IsoTimestampUtc
                Write-RunMeta -Meta $meta
            }

            if ($ev.type -eq "assistant" -and $ev.message) {
                $textParts = @()
                foreach ($b in @($ev.message.content)) {
                    if ($b -and $b.type -eq "text" -and $b.text) { $textParts += [string]$b.text }
                }
                if ($textParts.Count -gt 0) { $runState.lastAssistantText = ($textParts -join "") }
            }

            if ($ev.type -eq "result") {
                $runState.subtype = $ev.subtype
                if ($ev.subtype -eq "error_max_turns") {
                    $runState.hitMaxTurns = $true
                }
                if ($null -ne $ev.result -and [string]$ev.result -ne "") {
                    $runState.finalResultText = [string]$ev.result
                }
                $runState.usage = Merge-RunUsage -Existing $runState.usage -Event $ev
                # The wrap-up pass re-emits `result` with subtype "success" and carries
                # no error_max_turns marker, so the flag survives as an explicit field.
                $runState.usage["hit_max_turns"] = [bool]$runState.hitMaxTurns
                $meta["usage"] = $runState.usage
                $meta["updated_at"] = Get-IsoTimestampUtc
                Write-RunMeta -Meta $meta
            }
            return
        }

        # Non-JSON line (real stderr or a CLI banner): log it and echo it.
        Write-StderrEvent -Text $line
        Write-Output $line
    }
}

function Invoke-WorkerCli {
    param(
        [Parameter(Mandatory = $true)][string]$PromptBody,
        [Parameter(Mandatory = $true)][string[]]$CliArgs
    )
    if (-not (Test-Path -LiteralPath $ccrWrapper)) {
        $errMsg = "CCR wrapper not found at $ccrWrapper. Open Claude Code Router and save your Open Router profile first."
        Write-StderrEvent -Text $errMsg
        $runState.lastExitCode = 2
        Write-Error $errMsg
        return
    }
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $PromptBody | & $ccrWrapper --model $resolvedModel @CliArgs 2>&1 | & $processStream
        $runState.lastExitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

$sw = [System.Diagnostics.Stopwatch]::StartNew()
$exitCode = $null
Push-Location -LiteralPath $Cwd
try {
    $claudeArgs = @(
        "-p",
        "--permission-mode", $PermissionMode,
        "--max-turns", $MaxTurns.ToString(),
        "--output-format", "stream-json",
        "--verbose"
    )
    if ($ResumeSessionId) {
        $claudeArgs += @("--resume", $ResumeSessionId)
    }
    if ($Effort) {
        $claudeArgs += @("--effort", $Effort)
    }
    if ($PermissionMode -ne "plan" -and $AllowedTools -and $AllowedTools.Count -gt 0) {
        # Merge extras onto the defaults, deduplicated, order-stable.
        $effectiveTools = @($AllowedTools)
        foreach ($extra in @($ExtraAllowedTools)) {
            if (-not $extra) { continue }
            $t = $extra.Trim()
            if ($t -and $t -notin $effectiveTools) { $effectiveTools += $t }
        }
        # Mirror runner.go's ValidateAllowedTools guard so packrun.ps1 never accepts
        # blocked python -c, compound shell chains, blanket wildcards, or destructive ops.
        foreach ($rule in $effectiveTools) {
            $inner = $rule.Trim()
            if ($inner -match '^(?:Bash|PowerShell)\((.*)\)$') { $inner = $Matches[1].Trim() }
            if (-not $inner) { continue }
            if ($inner -match '^(?::?\*+|\*+:?)$') {
                Write-Error "blocked allowed-tool pattern '$rule': blanket shell wildcard grants are disallowed."
                exit 1
            }
            if ($inner -match '(&&|\|\||;)') {
                Write-Error "blocked allowed-tool pattern '$rule': compound shell chaining (&&, ||, ;) is disallowed; use git -C <dir> or go -C <dir>."
                exit 1
            }
            if ($inner -imatch '(?:^|[\s/\\])(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?\s+(?:-[A-Za-z]+\s+)*(?:-[A-Za-z]*c(?:[\s:*]|$)|-\s*<<)' -or
                $inner -imatch '^(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?(?:\s+-[BuIEsvqO]+)*(?:\s*(?:-?\*+|:?\*+))?$') {
                Write-Error "blocked allowed-tool pattern '$rule': inline python -c / heredoc and blanket python * grants are disallowed; write scripts under .wolfepack-tmp/<name>.py instead."
                exit 1
            }
            if ($inner -imatch '^git(?:\.exe)?(?:\s+(?:-C\s+(?:"[^"]+"|''[^'']+''|\S+)|--no-pager))*(?:\s*(?:\*+|:?\*+))?$' -or
                $inner -imatch '(?:^|\s)git(?:\.exe)?(?:\s+(?:-C\s+(?:"[^"]+"|''[^'']+''|\S+)|--no-pager))*\s+(?:push|reset|clean|commit|merge|rebase|fetch|pull|checkout|switch|cherry-pick|rm|restore|stash|worktree|tag|remote)(?:[\s:*]|$)' -or
                $inner -imatch '(?:^|\s)git(?:\.exe)?(?:\s+(?:-C\s+(?:"[^"]+"|''[^'']+''|\S+)|--no-pager))*\s+branch\s+(?:[^\s]*\s+)*(?:-[dDmMf]|--delete|--move|--force)(?:[\s:*]|$)') {
                Write-Error "blocked allowed-tool pattern '$rule': blanket git grants and mutating/remote git subcommands stay outside Pup auto-approval."
                exit 1
            }
            if ($inner -imatch '(?:^|\s)(?:rm|rd|del|erase|rmdir|remove-item)(?:[\s:*]|$)|(?:^|\s)find(?:\.exe)?\s+.*\s-delete(?:[\s:*]|$)') {
                Write-Error "blocked allowed-tool pattern '$rule': destructive file-removal commands stay outside Pup auto-approval."
                exit 1
            }
        }
        $claudeArgs += @("--allowedTools", ($effectiveTools -join ","))
    }

    $tag = $resolvedModel
    Write-Host "[packrun] model=$tag mode=$PermissionMode cwd=$Cwd" -ForegroundColor Cyan
    Invoke-WorkerCli -PromptBody $promptText -CliArgs $claudeArgs
    $exitCode = $runState.lastExitCode

    if ($runState.hitMaxTurns -and (-not $runState.finalResultText -or -not $runState.finalResultText.Trim())) {
        Write-StderrEvent -Text "Worker reached MaxTurns ($MaxTurns) without a final report — requesting a read-only wrap-up summary."
        Write-Host "[packrun] MaxTurns ($MaxTurns) reached — requesting wrap-up summary..." -ForegroundColor Yellow
        if ($meta["session_id"]) {
            # Tool-free single turn: the Pup must summarise, not keep working, and
            # must not settle into plan mode or drop a plan file in the repo.
            $wrapArgs = @(
                "-p",
                "--resume", [string]$meta["session_id"],
                "--tools", "",
                "--max-turns", "1",
                "--output-format", "stream-json",
                "--verbose"
            )
            if ($Effort) {
                $wrapArgs += @("--effort", $Effort)
            }
            $wrapPrompt = "You reached your turn limit ($MaxTurns turns). Without calling any more tools, write a concise final report: (1) what you completed, (2) files modified, (3) test/check results so far, and (4) anything still unfinished."
            $runState.wrapAttempted = $true
            try {
                Invoke-WorkerCli -PromptBody $wrapPrompt -CliArgs $wrapArgs | Out-Null
                $runState.wrapExitCode = $(if ($null -ne $runState.lastExitCode) { [int]$runState.lastExitCode } else { 0 })
            } catch {
                $runState.wrapExitCode = 1
            }
        }
        $gitShort = ""
        try {
            $prevEapGit = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            $gitLines = & git status --short 2>$null
            $ErrorActionPreference = $prevEapGit
            if ($LASTEXITCODE -eq 0 -and $gitLines) {
                $gitShort = ($gitLines -join "`n").Trim()
            }
        } catch { }
        if ($gitShort) {
            $footer = "`n`n[packrun] Note: hit MaxTurns ($MaxTurns). Working tree status:`n$gitShort"
            if ($runState.finalResultText) {
                $runState.finalResultText = $runState.finalResultText.TrimEnd() + $footer
            } elseif ($runState.lastAssistantText) {
                $runState.lastAssistantText = $runState.lastAssistantText.TrimEnd() + $footer
            } else {
                $runState.finalResultText = "[packrun] Note: hit MaxTurns ($MaxTurns). Working tree status:`n$gitShort"
            }
        }
    }

    $resolvedOut = $(if ($runState.finalResultText -and $runState.finalResultText.Trim()) { $runState.finalResultText } else { $runState.lastAssistantText })
    if ($exitCode -eq 0 -and (-not $resolvedOut -or -not $resolvedOut.Trim())) {
        $emptyMsg = "Worker exited 0 with empty output (possible upstream stream drop)."
        Write-StderrEvent -Text $emptyMsg
        Write-Host "[packrun] ERROR: $emptyMsg" -ForegroundColor Red
        $exitCode = 3
    }
} catch {
    $exitCode = $(if ($null -ne $exitCode) { $exitCode } else { 1 })
    $errText = $_.ToString()
    Write-StderrEvent -Text $errText
    Write-Error $errText
} finally {
    # Release the local-basalt slot if we acquired one
    if ($basaltLeasePath) {
        Release-LocalBasaltSlot -LeasePath $basaltLeasePath -RunId $RunId -OwnerPid $PID
    }

    Pop-Location
    $sw.Stop()

    $endStamp = Get-IsoTimestampUtc
    # A MaxTurns run that still handed back a usable report is "partial": the work
    # is worth reading and resuming, unlike a crash. A failed wrap-up means the
    # report never arrived, so it stays "failed". A clean (or usable wrap-up)
    # report that carries an explicit STATUS: BLOCKED escalation is "blocked",
    # with the Pup's own summary copied out for the Beta.
    $usableWrap = ($runState.hitMaxTurns -and $resolvedOut -and $resolvedOut.Trim() -and (-not $runState.wrapAttempted -or $runState.wrapExitCode -eq 0))
    $cleanExit = (($null -ne $exitCode -and $exitCode -eq 0) -and $resolvedOut -and $resolvedOut.Trim())
    $blockedSummary = if (($cleanExit -and -not $runState.hitMaxTurns) -or $usableWrap) { Get-BlockedSummary -Text $resolvedOut } else { $null }
    if ($null -ne $blockedSummary) {
        $meta["status"] = "blocked"
        $meta["blocker_summary"] = $blockedSummary
    } elseif ($usableWrap) {
        $meta["status"] = "partial"
        $meta.Remove("blocker_summary")
    } elseif ($cleanExit) {
        $meta["status"] = "done"
        $meta.Remove("blocker_summary")
    } else {
        $meta["status"] = "failed"
        $meta.Remove("blocker_summary")
    }
    $meta["hit_max_turns"] = [bool]$runState.hitMaxTurns
    $meta["finished_at"] = $endStamp
    $meta["updated_at"] = $endStamp
    $meta["exit_code"] = $exitCode
    $meta["duration_s"] = [math]::Round($sw.Elapsed.TotalSeconds, 1)
    $meta["usage"] = $runState.usage
    Write-RunMeta -Meta $meta

    Write-Host "[packrun] finished in $([math]::Round($sw.Elapsed.TotalSeconds, 1))s (status=$($meta['status']), exit=$exitCode)" -ForegroundColor DarkGray
}

# Clean text output for orchestrators: the final result, or the last assistant text as a fallback.
$textOut = $runState.finalResultText
if (-not $textOut) { $textOut = $runState.lastAssistantText }
if ($textOut) {
    Write-Output $textOut
}

if ($null -eq $exitCode) { $exitCode = 1 }
exit $exitCode
