<#
.SYNOPSIS
    packrun: Dispatches a bounded coding or research task as a Pup (worker) on
    a low-cost CCR (OpenRouter) or local (Ollama / vLLM) model without touching
    your main Alpha (Wolfe) Claude Max subscription session.

    Every run streams JSON events under runs\ (<RunId>.meta.json +
    <RunId>.events.jsonl) so WolfeDen can display the conversation live while
    printing the final assistant text cleanly to stdout for Alpha (Wolfe).

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
        -Model deepseek -Cwd C:\code\my-repo -Task "Add unit tests for foo.py and run pytest"

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
        -Model local-qwen -PermissionMode plan -Cwd C:\code\my-repo -TaskFile C:\Temp\brief.md

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
        -Model local-vllm -Cwd C:\code\my-repo -TaskFile C:\Temp\brief.md `
        -Label "Refactor payment service" -ResumeSessionId 4355c30e-e207-4407-98b5-fdb9dea8a811
#>
[CmdletBinding()]
param(
    [ValidatePattern('^(deepseek|glm|glm-pro|local-qwen|local-vllm|antigravity-pro|antigravity-flash|antigravity-flash-lite|codex-gpt|codex-mini|OpenRouter/[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+(\[1m\])?|ollama/[A-Za-z0-9._:-]+|vLLM/[A-Za-z0-9._:-]+)$')]
    [string]$Model = "deepseek",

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

    # Optional parent Claude session_id & explicit role for WolfeDen tree nesting.
    [string]$ParentSessionId = "",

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
        "Bash(ruff *)",
        "Bash(deno task *)",
        "Bash(git status*)",
        "Bash(git diff*)",
        "PowerShell(python -m unittest *)",
        "PowerShell(python -m pytest *)",
        "PowerShell(pytest *)",
        "PowerShell(python scripts/check.py *)",
        "PowerShell(ruff *)",
        "PowerShell(deno task *)",
        "PowerShell(git status*)",
        "PowerShell(git diff*)"
    )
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

$ccrWrapper = Join-Path $env:APPDATA "claude-code-router\bin\ccr-claude-code-wrapper-claude-code.cmd"
$localConfigDir = Join-Path $env:USERPROFILE ".claude\worker-profiles\local-qwen"

$modelExplicitlySet = $PSBoundParameters.ContainsKey("Model")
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
        if ($Model -notin @("local-vllm", "local-qwen")) {
            $Model = "glm-pro"
        }
        $PermissionMode = "plan"
    } elseif ($PermissionMode -eq "plan") {
        if ($Model -notin @("local-vllm", "local-qwen", "glm-pro")) {
            $Model = "local-vllm"
        }
    } else {
        if ($Model -in @("local-vllm", "local-qwen")) {
            $qWarn = "[low-spend] Qwen4 ($Model) is read-only/tests only in Low-Spend Mode; routing build -> deepseek (pass -ForceModel to bypass)."
            Write-Warning $qWarn
            Write-StderrEvent -Text $qWarn
            $Model = "deepseek"
        } elseif ($Model -notin @("deepseek", "glm")) {
            $Model = "deepseek"
        }
    }
    if ($modelExplicitlySet -and ($origModel -ne $Model -or $origPerm -ne $PermissionMode)) {
        $ovMsg = "[low-spend] Routed $origModel ($origPerm) -> $Model ($PermissionMode) (pass -ForceModel to bypass)."
        Write-Warning $ovMsg
        Write-StderrEvent -Text $ovMsg
    }
}

$modelMap = @{
    "deepseek"               = "OpenRouter/deepseek/deepseek-v4.1-flash[1m]"
    "glm"                    = "OpenRouter/z-ai/glm-5.3-flash[1m]"
    "glm-pro"                = "OpenRouter/z-ai/glm-5.4"
    "local-vllm"             = "vLLM/qwen4-35b-a3b"
    "antigravity-pro"        = "OpenRouter/google/gemini-2.5-pro"
    "antigravity-flash"      = "OpenRouter/google/gemini-2.5-flash"
    "antigravity-flash-lite" = "OpenRouter/google/gemini-2.5-flash-lite"
    "codex-gpt"              = "OpenRouter/openai/gpt-5.4"
    "codex-mini"             = "OpenRouter/openai/gpt-5.4-mini"
}

$resolvedModel = if ($modelMap.ContainsKey($Model)) {
    $modelMap[$Model]
} elseif ($Model -eq "local-qwen") {
    "ollama/qwen4:35b-a3b"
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
        if (-not $PSBoundParameters.ContainsKey("Role") -and $prevMeta.role) {
            $Role = [string]$prevMeta.role
        }
        if (-not $PSBoundParameters.ContainsKey("Effort") -and $prevMeta.effort) {
            $Effort = [string]$prevMeta.effort
        }
    } catch { }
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
Write-RunMeta -Meta $meta

if ($lowSpendActive) {
    $lsWarn = "[low-spend] Alpha-gated Low-Spend Mode active (Builders->deepseek/glm max 2 retries, Reviewers->glm-pro plan git-status gate, Qwen4->read-only/tests; running $Model/$PermissionMode)."
    Write-Warning $lsWarn
    Write-StderrEvent -Text $lsWarn

    $activeRoleLow = ($Role -as [string]).Trim().ToLower()
    if ($activeRoleLow -eq "reviewer") {
        $revContract = "[LOW-SPEND REVIEWER CONTRACT: Read-only first pass. Run 'git status' to flag any stray scratch files or out-of-scope edits, then end with ONLY: Must-fix / Scope-check / Verified.]"
        if ($promptText -notlike "*LOW-SPEND REVIEWER CONTRACT*") {
            $promptText = "$revContract`n`n$promptText"
        }
    } elseif ($activeRoleLow -notin @("beta", "manager") -and $PermissionMode -ne "plan") {
        $bldContract = "[LOW-SPEND BUILDER GUARDRAIL: Never run git fetch/commit/merge/push. Cap retries at 2 failed attempts on the same error, then stop and report the blocker cleanly for escalation (deepseek -> glm -> Alpha).]"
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

# Mutable run state, shared with the pipeline's process block (reference type).
$runState = @{
    finalResultText   = ""
    lastAssistantText = ""
    usage             = $null
    hitMaxTurns       = $false
    subtype           = $null
    lastExitCode      = $null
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
                $runState.usage = [ordered]@{
                    usage          = $ev.usage
                    total_cost_usd = $ev.total_cost_usd
                    num_turns      = $ev.num_turns
                    duration_ms    = $ev.duration_ms
                    is_error       = $ev.is_error
                    subtype        = $ev.subtype
                }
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
    if ($Model -eq "local-qwen" -or $Model -like "ollama/*") {
        if (-not (Test-Path -LiteralPath $localConfigDir)) {
            New-Item -ItemType Directory -Path $localConfigDir -Force | Out-Null
        }
        $prevBaseUrl = $env:ANTHROPIC_BASE_URL
        $prevAuthToken = $env:ANTHROPIC_AUTH_TOKEN
        $prevApiKey = $env:ANTHROPIC_API_KEY
        $prevConfigDir = $env:CLAUDE_CONFIG_DIR
        $prevMaxCtx = $env:CLAUDE_CODE_MAX_CONTEXT_TOKENS
        $prevEap = $ErrorActionPreference
        try {
            $env:ANTHROPIC_BASE_URL = "http://127.0.0.1:11434"
            $env:ANTHROPIC_AUTH_TOKEN = "ollama"
            $env:ANTHROPIC_API_KEY = ""
            $env:CLAUDE_CONFIG_DIR = $localConfigDir
            $env:CLAUDE_CODE_MAX_CONTEXT_TOKENS = "60000"
            $ErrorActionPreference = "Continue"

            $ollamaTag = ($resolvedModel -replace '^ollama/', '')
            if (-not $ollamaTag) { $ollamaTag = "qwen4:35b-a3b" }
            $PromptBody | & claude --model $ollamaTag @CliArgs 2>&1 | & $processStream
            $runState.lastExitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
            $env:ANTHROPIC_BASE_URL = $prevBaseUrl
            $env:ANTHROPIC_AUTH_TOKEN = $prevAuthToken
            $env:ANTHROPIC_API_KEY = $prevApiKey
            $env:CLAUDE_CONFIG_DIR = $prevConfigDir
            $env:CLAUDE_CODE_MAX_CONTEXT_TOKENS = $prevMaxCtx
        }
    } else {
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
        $claudeArgs += @("--allowedTools", ($AllowedTools -join ","))
    }

    $tag = $(if ($Model -eq "local-qwen") { "$resolvedModel (local-qwen)" } else { $resolvedModel })
    Write-Host "[packrun] model=$tag mode=$PermissionMode cwd=$Cwd" -ForegroundColor Cyan
    Invoke-WorkerCli -PromptBody $promptText -CliArgs $claudeArgs
    $exitCode = $runState.lastExitCode

    if ($runState.hitMaxTurns -and (-not $runState.finalResultText -or -not $runState.finalResultText.Trim())) {
        Write-StderrEvent -Text "Worker reached MaxTurns ($MaxTurns) without a final report — requesting a read-only wrap-up summary."
        Write-Host "[packrun] MaxTurns ($MaxTurns) reached — requesting wrap-up summary..." -ForegroundColor Yellow
        if ($meta["session_id"]) {
            $wrapArgs = @(
                "-p",
                "--resume", [string]$meta["session_id"],
                "--permission-mode", "plan",
                "--max-turns", "2",
                "--output-format", "stream-json",
                "--verbose"
            )
            if ($Effort) {
                $wrapArgs += @("--effort", $Effort)
            }
            $wrapPrompt = "You reached your turn limit ($MaxTurns turns). Without calling any more tools, write a concise final report: (1) what you completed, (2) files modified, (3) test/check results so far, and (4) anything still unfinished."
            try {
                Invoke-WorkerCli -PromptBody $wrapPrompt -CliArgs $wrapArgs | Out-Null
            } catch { }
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
    Pop-Location
    $sw.Stop()

    $endStamp = Get-IsoTimestampUtc
    $meta["status"] = $(if ($null -ne $exitCode -and $exitCode -eq 0) { "done" } else { "failed" })
    $meta["finished_at"] = $endStamp
    $meta["updated_at"] = $endStamp
    $meta["exit_code"] = $exitCode
    $meta["duration_s"] = [math]::Round($sw.Elapsed.TotalSeconds, 1)
    $meta["usage"] = $runState.usage
    Write-RunMeta -Meta $meta

    Write-Host "[packrun] finished in $([math]::Round($sw.Elapsed.TotalSeconds, 1))s (exit=$exitCode)" -ForegroundColor DarkGray
}

# Clean text output for orchestrators: the final result, or the last assistant text as a fallback.
$textOut = $runState.finalResultText
if (-not $textOut) { $textOut = $runState.lastAssistantText }
if ($textOut) {
    Write-Output $textOut
}

if ($null -eq $exitCode) { $exitCode = 1 }
exit $exitCode
