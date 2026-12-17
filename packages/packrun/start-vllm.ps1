<#
.SYNOPSIS
    Stops Ollama (to free RTX 5090 VRAM) and starts the local vLLM server
    serving nvidia/Qwen4-35B-A3B-NVFP4 on http://127.0.0.1:8100/v1 with
    131k context and continuous batching for parallel subagents.
#>
$ErrorActionPreference = "Stop"

$ollamaProcs = Get-Process -Name "ollama*" -ErrorAction SilentlyContinue
if ($ollamaProcs) {
    Write-Host "Stopping Ollama to free RTX 5090 VRAM..." -ForegroundColor Yellow
    $ollamaProcs | Stop-Process -Force
    Start-Sleep -Seconds 2
}

$composeFile = Join-Path $PSScriptRoot "docker-compose.vllm.yml"
Write-Host "Starting vLLM container on http://127.0.0.1:8100/v1 ..." -ForegroundColor Cyan
docker compose -f $composeFile up -d

Write-Host ""
Write-Host "Follow startup/download logs with:" -ForegroundColor Green
Write-Host "  docker logs -f packrun-vllm"
Write-Host "Check readiness with:" -ForegroundColor Green
Write-Host "  curl http://127.0.0.1:8100/v1/models"
