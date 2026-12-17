<#
.SYNOPSIS
    Configures Ollama environment variables for 64k agentic coding context on a
    32 GB RTX 5090 (Flash Attention + q8_0 KV cache) and restarts Ollama cleanly.
#>
$ErrorActionPreference = "Stop"

[Environment]::SetEnvironmentVariable("OLLAMA_CONTEXT_LENGTH", "65536", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_FLASH_ATTENTION", "1", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_KV_CACHE_TYPE", "q8_0", "User")

Write-Host "Set User env vars:" -ForegroundColor Green
Write-Host "  OLLAMA_CONTEXT_LENGTH  = 65536"
Write-Host "  OLLAMA_FLASH_ATTENTION = 1"
Write-Host "  OLLAMA_KV_CACHE_TYPE   = q8_0"

$running = Get-Process -Name "ollama*" -ErrorAction SilentlyContinue
if ($running) {
    Write-Host "Restarting Ollama so the new context settings take effect..." -ForegroundColor Yellow
    $running | Stop-Process -Force
    Start-Sleep -Seconds 2
}

$ollamaApp = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama app.exe"
if (Test-Path -LiteralPath $ollamaApp) {
    Start-Process -FilePath $ollamaApp
    Write-Host "Ollama restarted with 64k context + q8_0 KV cache." -ForegroundColor Green
} else {
    Write-Host "Start Ollama manually (or run 'ollama serve') to apply the new settings." -ForegroundColor Yellow
}
