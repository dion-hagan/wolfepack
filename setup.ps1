<#
.SYNOPSIS
    Launches the interactive & agent-native WolfePack setup wizard (including
    automated Edge/Chrome standalone WolfeDen app shortcuts; pass --no-app-shortcut to skip).
    Pass --agent for non-interactive JSON output for AI coding agents.
    Pass --default-provider {claude|neon|codex|hybrid} or --add-provider {claude|neon|codex|hybrid}
    to set or add WolfeDen provider profiles.
#>
$ErrorActionPreference = "Stop"

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    $py = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $py) {
    Write-Host "Python 3 is required to run the WolfePack setup wizard." -ForegroundColor Red
    Write-Host "Install it with: winget install --id Python.Python.3.13 -e" -ForegroundColor Yellow
    exit 1
}

$setupScript = Join-Path $PSScriptRoot "setup.py"
if ($py.Name -eq "py.exe") {
    & py -3 $setupScript @args
} else {
    & $py.Source $setupScript @args
}
exit $LASTEXITCODE
