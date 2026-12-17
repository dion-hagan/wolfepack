<#
.SYNOPSIS
    Starts WolfeDen, the warm local web UI for packrun workers and Wolfe sessions,
    on http://127.0.0.1:4100.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\start-wolfeden.ps1 -OpenBrowser
#>
[CmdletBinding()]
param(
    [string]$ListenHost = "127.0.0.1",
    [int]$Port = 4100,
    [switch]$OpenBrowser,
    [string[]]$ExtraRunsDir = @()
)

$ErrorActionPreference = "Stop"

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    $py = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $py) {
    Write-Error "Python 3 is required to run WolfeDen."
    exit 1
}

$serverScript = Join-Path $PSScriptRoot "server.py"
$url = "http://${ListenHost}:${Port}"

if ($OpenBrowser) {
    Start-Job -ScriptBlock {
        param($u)
        Start-Sleep -Milliseconds 800
        Start-Process $u
    } -ArgumentList $url | Out-Null
}

$serverArgs = @($serverScript, "--host", $ListenHost, "--port", $Port.ToString())
foreach ($d in $ExtraRunsDir) {
    if ($d) { $serverArgs += @("--extra-runs-dir", $d) }
}

Write-Host "Starting WolfeDen at $url ..." -ForegroundColor Cyan
if ($py.Name -eq "py.exe") {
    & py -3 @serverArgs
} else {
    & $py.Source @serverArgs
}
exit $LASTEXITCODE
