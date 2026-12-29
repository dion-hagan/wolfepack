<#
.SYNOPSIS
    Silently ensures the WolfeDen server is running, then opens the installed
    Microsoft Edge web app (or falls back to Edge app mode / default browser).
#>
[CmdletBinding()]
param(
    [string]$ListenHost = "",
    [int]$Port = 4100,
    [string[]]$ExtraRunsDir = @(),
    [string]$DefaultCwd = "",
    [string]$EdgeAppId = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

function Test-WolfeDenUp {
    param(
        [string]$Url,
        [string]$FallbackUrl = ""
    )
    try {
        $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 4 -ErrorAction Stop
        return ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 400)
    } catch {
        $statusCode = $null
        try {
            if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
                $statusCode = [int]$_.Exception.Response.StatusCode
            }
        } catch { }
        if ($statusCode -eq 404 -and $FallbackUrl) {
            try {
                $fb = Invoke-WebRequest -Uri $FallbackUrl -UseBasicParsing -TimeoutSec 4 -ErrorAction Stop
                return ($fb.StatusCode -ge 200 -and $fb.StatusCode -lt 400)
            } catch {
                return $false
            }
        }
        return $false
    }
}

function Test-WolfeDenUpWithRetry {
    param(
        [string]$Url,
        [string]$FallbackUrl = ""
    )
    # Two attempts before treating server.py as wedged: a cold Python boot can
    # legitimately take longer than a single probe window.
    for ($attempt = 1; $attempt -le 2; $attempt++) {
        if (Test-WolfeDenUp -Url $Url -FallbackUrl $FallbackUrl) {
            return $true
        }
        if ($attempt -lt 2) {
            Start-Sleep -Milliseconds 500
        }
    }
    return $false
}

function Rotate-LogIfOversized {
    param(
        [string]$Path,
        [int]$MaxBytes = 10485760
    )
    # Start-Process -RedirectStandard* truncates its target; rotating an
    # oversized log first keeps the previous run's diagnostics on disk.
    try {
        if (Test-Path -LiteralPath $Path) {
            $len = (Get-Item -LiteralPath $Path -ErrorAction Stop).Length
            if ($len -gt $MaxBytes) {
                $rotated = "$Path.1"
                if (Test-Path -LiteralPath $rotated) {
                    Remove-Item -LiteralPath $rotated -Force -ErrorAction SilentlyContinue
                }
                Move-Item -LiteralPath $Path -Destination $rotated -Force -ErrorAction Stop
            }
        }
    } catch { }
}

function Format-ProcessArg {
    param([string]$Value)
    if ($null -eq $Value) { return '""' }
    if ($Value -match '[\s"]') {
        return '"' + ($Value -replace '"', '\"') + '"'
    }
    return $Value
}

$healthHost = if ($ListenHost -eq "0.0.0.0" -or -not $ListenHost) { "127.0.0.1" } else { $ListenHost }
$healthUrl = "http://${healthHost}:${Port}/api/health"
$fallbackHealthUrl = "http://${healthHost}:${Port}/api/config"

if (-not (Test-WolfeDenUpWithRetry -Url $healthUrl -FallbackUrl $fallbackHealthUrl)) {
    # Clear any wedged wolfeden proxy or server process holding $Port if it failed our HTTP health check.
    try {
        $listeners = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        if ($listeners) {
            foreach ($ownPid in ($listeners | Select-Object -ExpandProperty OwningProcess -Unique)) {
                $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $ownPid" -ErrorAction SilentlyContinue
                if ($procInfo -and ($procInfo.CommandLine -like "*wolfeden*server.py*" -or $procInfo.CommandLine -like "*howl*den*serve*")) {
                    Stop-Process -Id $ownPid -Force -ErrorAction SilentlyContinue
                }
            }
            Start-Sleep -Milliseconds 300
        }
    } catch { }

    # An ngrok tunnel orphaned by the wedged server would keep holding the
    # public URL. Stop it via the PID file WolfeDen wrote, but only when the
    # PID is still an ngrok process, so a recycled PID is never harmed.
    try {
        $ngrokPidFile = Join-Path $env:USERPROFILE ".claude\wolfeden-ngrok.pid"
        if (Test-Path -LiteralPath $ngrokPidFile) {
            $ngrokPidRaw = Get-Content -LiteralPath $ngrokPidFile -ErrorAction SilentlyContinue | Select-Object -First 1
            $ngrokPid = 0
            if ($ngrokPidRaw -and [int]::TryParse($ngrokPidRaw.Trim(), [ref]$ngrokPid) -and $ngrokPid -gt 0) {
                $ngrokProc = Get-CimInstance Win32_Process -Filter "ProcessId = $ngrokPid" -ErrorAction SilentlyContinue
                if ($ngrokProc -and $ngrokProc.Name -like "ngrok*") {
                    Stop-Process -Id $ngrokPid -Force -ErrorAction SilentlyContinue
                }
                if (-not $ngrokProc -or $ngrokProc.Name -like "ngrok*") {
                    Remove-Item -LiteralPath $ngrokPidFile -Force -ErrorAction SilentlyContinue
                }
            }
        }
    } catch { }

    # Prefer `howl den start` (long-lived Go reverse proxy supervisor) when installed.
    $howlExe = $null
    $howlCmd = Get-Command howl -ErrorAction SilentlyContinue
    if ($howlCmd) {
        $howlExe = $howlCmd.Source
    } elseif ($env:LOCALAPPDATA) {
        $howlCand = Join-Path $env:LOCALAPPDATA "wolfepack\bin\howl.exe"
        if (Test-Path -LiteralPath $howlCand) {
            $howlExe = $howlCand
        }
    }

    $startedViaHowl = $false
    if ($howlExe) {
        $repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
        $howlArgs = @("den", "start", "--port", $Port.ToString(), "--repo", $repoRoot)
        if ($ListenHost) {
            $howlArgs += @("--host", $ListenHost)
        }
        if ($DefaultCwd) {
            $howlArgs += @("--default-cwd", $DefaultCwd)
        }
        foreach ($d in $ExtraRunsDir) {
            if ($d) { $howlArgs += @("--extra-runs-dir", $d) }
        }
        try {
            & $howlExe @howlArgs | Out-Null
            if ($LASTEXITCODE -eq 0 -and (Test-WolfeDenUp -Url $healthUrl -FallbackUrl $fallbackHealthUrl)) {
                $startedViaHowl = $true
            }
        } catch {
            $startedViaHowl = $false
        }
    }

    if (-not $startedViaHowl) {
        $py = Get-Command python -ErrorAction SilentlyContinue
        if (-not $py) {
            $py = Get-Command py -ErrorAction SilentlyContinue
        }
        if (-not $py) {
            Write-Error "Python 3 is required to run WolfeDen."
            exit 1
        }

        $stateDir = Join-Path $env:USERPROFILE ".claude"
        if (-not (Test-Path -LiteralPath $stateDir)) {
            New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
        }
        $stdoutLog = Join-Path $stateDir "wolfeden-server.log"
        $stderrLog = Join-Path $stateDir "wolfeden-server.err.log"
        Rotate-LogIfOversized -Path $stderrLog
        Rotate-LogIfOversized -Path $stdoutLog

        $serverScript = Join-Path $PSScriptRoot "server.py"
        $rawArgs = @()
        if ($py.Name -eq "py.exe") {
            $rawArgs += "-3"
        }
        $rawArgs += @($serverScript, "--port", $Port.ToString())
        if ($ListenHost) {
            $rawArgs += @("--host", $ListenHost, "--explicit-host")
        }
        foreach ($d in $ExtraRunsDir) {
            if ($d) { $rawArgs += @("--extra-runs-dir", $d) }
        }
        if ($DefaultCwd) {
            $rawArgs += @("--default-cwd", $DefaultCwd)
        }
        $quotedArgs = ($rawArgs | ForEach-Object { Format-ProcessArg $_ }) -join " "

        Start-Process -FilePath $py.Source `
            -ArgumentList $quotedArgs `
            -WorkingDirectory $PSScriptRoot `
            -WindowStyle Hidden `
            -RedirectStandardOutput $stdoutLog `
            -RedirectStandardError $stderrLog | Out-Null

        $deadline = (Get-Date).AddSeconds(12)
        while ((Get-Date) -lt $deadline) {
            if (Test-WolfeDenUp -Url $healthUrl -FallbackUrl $fallbackHealthUrl) {
                break
            }
            Start-Sleep -Milliseconds 200
        }
    }
}

if (-not $NoBrowser) {
    $detectedAppId = $EdgeAppId
    if (-not $detectedAppId) {
        $webAppsDir = Join-Path $env:LOCALAPPDATA "Microsoft\Edge\User Data\Default\Web Applications"
        if (Test-Path -LiteralPath $webAppsDir) {
            $matchDir = Get-ChildItem -LiteralPath $webAppsDir -Directory -Filter "_crx__*" -ErrorAction SilentlyContinue |
                Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName "WolfeDen.ico") } |
                Select-Object -First 1
            if ($matchDir) {
                $detectedAppId = $matchDir.Name -replace '^_crx__', ''
            }
        }
    }

    $edgeProxy = @(
        (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge_proxy.exe"),
        (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge_proxy.exe")
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1

    $edgeExe = @(
        (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
        (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe")
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1

    $chromeExe = @(
        (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe"),
        (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1

    $appUrl = "http://localhost:${Port}/"
    if ($edgeProxy -and $detectedAppId) {
        $proxyArgs = "--profile-directory=Default --app-id=$detectedAppId --app-url=$appUrl"
        Start-Process -FilePath $edgeProxy -ArgumentList $proxyArgs | Out-Null
    } elseif ($edgeExe) {
        Start-Process -FilePath $edgeExe -ArgumentList "--app=http://${healthHost}:${Port}/" | Out-Null
    } elseif ($chromeExe) {
        Start-Process -FilePath $chromeExe -ArgumentList "--app=http://${healthHost}:${Port}/" | Out-Null
    } else {
        Start-Process "http://${healthHost}:${Port}/" | Out-Null
    }
}
