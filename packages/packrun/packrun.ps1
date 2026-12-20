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
    [ValidatePattern('^(qwen4|deepseek|glm|glm-pro|local-vllm|local-basalt|antigravity-pro|antigravity-carbon|antigravity-flash|antigravity-flash-lite|codex-astra|codex-gpt|codex-mini|OpenRouter/[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+(\[1m\])?|vLLM/[A-Za-z0-9._:-]+|basalt/[A-Za-z0-9._:-]+|Basalt/[A-Za-z0-9._:-]+|Qwen4-35B-A3B-NVFP4|qwen4-35b-a3b-nvfp4)$')]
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

    [switch]$ForceModel,

    [int]$MaxTurns = 30,

    [string[]]$AllowedTools = @(
        "Read", "Edit", "Write", "Glob", "Grep",
        "Bash(python -m unittest *)",
        "Bash(python -m pytest *)",
        "Bash(pytest *)",
        "Bash(python scripts/check.py *)",
        "Bash(python scripts/*)",
        "Bash(python -m *)",
        "Bash(ruff *)",
        "Bash(deno task *)",
        "Bash(go test *)",
        "Bash(go vet *)",
        "Bash(go build *)",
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
        "Bash(gofmt -l *)",
        "Bash(gofmt -d *)",
        "Bash(go fmt *)",
        "Bash(python -m mypy*)",
        "Bash(mypy *)",
        "Bash(git rev-parse *)",
        "Bash(git branch --show-current)",
        "Bash(python .wolfepack-tmp/*)",
        "PowerShell(python -m unittest *)",
        "PowerShell(python -m pytest *)",
        "PowerShell(pytest *)",
        "PowerShell(python scripts/check.py *)",
        "PowerShell(python scripts/*)",
        "PowerShell(python -m *)",
        "PowerShell(ruff *)",
        "PowerShell(deno task *)",
        "PowerShell(go test *)",
        "PowerShell(go vet *)",
        "PowerShell(go build *)",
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
        "PowerShell(gofmt -l *)",
        "PowerShell(gofmt -d *)",
        "PowerShell(go fmt *)",
        "PowerShell(python -m mypy*)",
        "PowerShell(mypy *)",
        "PowerShell(git rev-parse *)",
        "PowerShell(git branch --show-current)",
        "PowerShell(python .wolfepack-tmp/*)"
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
        AllowOpenRouterSpillover = $true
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
                    break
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

function Acquire-LocalBasaltSlot {
    param(
        [string]$RunsDir,
        [string]$RunId,
        [string]$ModelName,
        [int]$Cap
    )

    $slotsDir = Join-Path $RunsDir ".local-basalt-slots"
    if (-not (Test-Path -LiteralPath $slotsDir)) {
        New-Item -ItemType Directory -Path $slotsDir -Force | Out-Null
    }

    $lastActive = 0

    for ($attempt = 0; $attempt -lt 6; $attempt++) {
        $liveRunIds = @()
        $liveCount = 0

        # Scan slot-*.lock files
        $lockFiles = Get-ChildItem -LiteralPath $slotsDir -Filter "slot-*.lock" -ErrorAction SilentlyContinue
        foreach ($f in $lockFiles) {
            $entry = $null
            try {
                $raw = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8
                if ($raw -and $raw.Trim()) {
                    $entry = $raw | ConvertFrom-Json
                }
            } catch { }

            if ($entry -and $entry.PSObject.Properties["pid"]) {
                $ownerPid = 0
                if ([int]::TryParse([string]$entry.pid, [ref]$ownerPid) -and $ownerPid -gt 0 -and (Test-PidAlive -TargetPid $ownerPid)) {
                    $liveCount++
                    if ($entry.PSObject.Properties["run_id"] -and $entry.run_id) {
                        $liveRunIds += [string]$entry.run_id
                    }
                    continue
                }
            }

            # Unparseable or empty: check write grace
            if (-not $entry) {
                $age = ([DateTime]::UtcNow - $f.LastWriteTimeUtc).TotalSeconds
                if ($age -lt 2.0) {
                    # Mid-write contender, count as live
                    $liveCount++
                    continue
                }
            }

            # Stale lock: reap it
            Remove-Item -LiteralPath $f.FullName -Force -ErrorAction SilentlyContinue
        }

        # Scan *.meta.json for external active Basalt runs
        $externalActive = 0
        $metaFiles = Get-ChildItem -LiteralPath $RunsDir -Filter "*.meta.json" -ErrorAction SilentlyContinue
        foreach ($mf in $metaFiles) {
            $m = $null
            try {
                $raw = Get-Content -LiteralPath $mf.FullName -Raw -Encoding UTF8
                if ($raw -and $raw.Trim()) {
                    $m = $raw | ConvertFrom-Json
                }
            } catch { }

            if (-not $m) { continue }
            if ($m.status -ne "running") { continue }

            $modelMatch = (Test-IsBasaltModel -ModelName $m.model) -or (Test-IsBasaltModel -ModelName $m.resolved_model)
            if (-not $modelMatch) { continue }

            if (-not $m.PSObject.Properties["run_id"] -or $m.run_id -eq $RunId) { continue }
            if ($m.run_id -in $liveRunIds) { continue }

            if ($m.PSObject.Properties["pid"]) {
                $metaPid = 0
                if ([int]::TryParse([string]$m.pid, [ref]$metaPid) -and $metaPid -gt 0 -and (Test-PidAlive -TargetPid $metaPid)) {
                    $externalActive++
                }
            }
        }

        $totalActive = $liveCount + $externalActive
        $lastActive = $totalActive

        if ($totalActive -ge $Cap) {
            return @{
                Acquired = $false
                LeasePath = $null
                Slot = 0
                ActiveAtLaunch = $totalActive
            }
        }

        # Try to acquire a slot
        for ($i = 1; $i -le ($Cap - $externalActive); $i++) {
            $slotPath = Join-Path $slotsDir "slot-$i.lock"

            try {
                # Atomic create with O_CREATE|O_EXCL
                $fs = [System.IO.File]::Open($slotPath, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)

                $payload = @{
                    slot = $i
                    pid = $PID
                    run_id = $RunId
                    model = $ModelName
                    acquired_at = (Get-IsoTimestampUtc)
                } | ConvertTo-Json -Compress

                $bytes = [System.Text.Encoding]::UTF8.GetBytes($payload + "`n")
                $fs.Write($bytes, 0, $bytes.Length)
                $fs.Close()

                return @{
                    Acquired = $true
                    LeasePath = $slotPath
                    Slot = $i
                    ActiveAtLaunch = $totalActive
                }
            } catch [System.IO.IOException] {
                # Already exists, try next slot
                continue
            } catch {
                # Other error, try next slot
                continue
            }
        }

        # All slots lost to race, retry
        Start-Sleep -Milliseconds 10
    }

    return @{
        Acquired = $false
        LeasePath = $null
        Slot = 0
        ActiveAtLaunch = $lastActive
    }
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

# --- Local-Basalt cap enforcement (wp-4yc.1) ------------------------------------
$basaltLeasePath = $null
$spilledOver = $false
$spilloverFrom = $null
$spilloverTo = $null
$spilloverActiveAtLaunch = 0
$spilloverCap = 0
$spilloverChainAttempted = @()

if (Test-IsBasaltModel -ModelName $Model) {
    $repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    $basaltCapCfg = Get-LocalBasaltCapConfig -RepoRoot $repoRoot
    $slotRes = Acquire-LocalBasaltSlot -RunsDir $runsDir -RunId $RunId -ModelName $Model -Cap $basaltCapCfg.MaxConcurrent

    if ($slotRes.Acquired) {
        $basaltLeasePath = $slotRes.LeasePath
    } else {
        if (-not $basaltCapCfg.AllowOpenRouterSpillover) {
            Write-Error "local-basalt concurrent cap reached ($($slotRes.ActiveAtLaunch)/$($basaltCapCfg.MaxConcurrent) active) and OpenRouter spillover is disabled in fleet policy."
            exit 2
        }

        $spilledOver = $true
        $spilloverFrom = $Model
        $Model = $basaltCapCfg.SpilloverModel
        $spilloverTo = $Model
        $spilloverActiveAtLaunch = [int]$slotRes.ActiveAtLaunch
        $spilloverCap = [int]$basaltCapCfg.MaxConcurrent
        $spilloverChainAttempted = @($Model)

        $spillMsg = "[local-basalt-cap] $spilloverActiveAtLaunch/$spilloverCap local-basalt slots in use; spilling over $spilloverFrom -> $spilloverTo (fallback chain: $($basaltCapCfg.EffectiveChain -join ' -> '))."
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
# Resolved after resume restores the inherited effort: --effort max raises the
# default turn budget to 50, unless -MaxTurns was passed explicitly.
if (-not $maxTurnsExplicitlySet -and $Effort -eq "max") {
    $MaxTurns = 50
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
    $meta["spillover_reason"] = "local_basalt_cap_reached"
    $meta["local_basalt_active_at_launch"] = $spilloverActiveAtLaunch
    $meta["local_basalt_cap"] = $spilloverCap
    $meta["spillover_chain_attempted"] = $spilloverChainAttempted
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
    $headlessHint = "[HEADLESS PUP GUARDRAIL: Prefer native Read, Grep, and Glob tools over shell pipelines for searching/inspecting files. If a shell command is denied for approval, never retry it more than once — switch to native tools or report the limitation. On unexpected errors, missing files/dependencies, ambiguous requirements, or 2 failed attempts on the same fix/test, STOP immediately instead of spinning wheels. Preserve partial work and end your turn with a concise structured block starting with STATUS: BLOCKED containing: 1. Done so far: what was completed 2. Blocker: exact error / unexpected finding 3. Question for Beta: concrete 1-2 questions or options needed to proceed. Bash discipline: 1) Run one command per Bash call (never chain with && or ;). 2) Write scratch scripts in .wolfepack-tmp/ inside the worktree (never %TEMP% or /tmp) and run via python .wolfepack-tmp/<script>.py. 3) When scripts/source-index.py exists in the repo, run python scripts/source-index.py <file> before Reading any Python file >400 lines.]"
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
