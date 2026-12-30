<#
.SYNOPSIS
  Launch Basalt v0.9.0 serving Qwen4-35B-A3B-NVFP4 on the local GPU.

.DESCRIPTION
  Starts Basalt serving either a single model file (default:
  %WOLFEPACK_MODELS_DIR%\Qwen4-35B-A3B-NVFP4.basalt, falling back to
  ~\.wolfepack\models\Qwen4-35B-A3B-NVFP4.basalt) or a Basalt v2 multi-model
  router JSON (-ConfigPath or WOLFEPACK_BASALT_CONFIG) on the local CUDA GPU. Once
  up, the endpoint exposes BOTH OpenAI-compatible routes (/v1/chat/completions,
  /v1/models) AND native Anthropic routes (/v1/messages,
  /v1/messages/count_tokens), plus /health, on http://<Host>:<Port> - the model
  the WolfeDen UI wires up as "local-basalt".

  Recommended flags:
    --kv int8        8-bit KV cache (default here). Use -KvFormat fp8 (or -Fp8)
                     for FP8 KV cache, -KvFormat nvfp4 for NVFP4 KV cache with
                     all experts resident in VRAM (up to 1M context), or fp16.
    --config         Basalt v2 multi-model router JSON path (-ConfigPath).
                     Defines per-model aliases, so --alias is omitted unless
                     -Alias is passed explicitly.
    --diag-tier-vram Emit tier VRAM diagnostics (-DiagTierVram).
    --resident-budget-gib
                     Cap resident VRAM budget in GiB (-ResidentBudgetGib).
    --max-context    Default 262144 tokens (the value WolfeDen advertises).
                     Raise to 1048576 when running nvfp4 KV.
    --ple-io ram     Locks the 10.7 GiB prompt-lookup n-gram table in system RAM
                     for peak speculative speed. Use -PleIo direct to read the
                     table from the NVMe SSD instead (zero RAM locked).
    --max-running 4  Concurrent request slots, sized for parallel WolfePack Pups.
    --drafter dflash2  Default DFlash 2 speculative drafter (fastest on this
                     setup). -Drafter mtp uses the model's MTP head instead;
                     -Drafter off passes --spec 0 to disable speculation.

  Preflight checks (skipped with -SkipPreflight): binary present, model file or
  router config present, free VRAM (warns under 28 GiB free - e.g. when the vLLM
  container on :8100 still holds VRAM), cuBLAS 13 DLLs, and whether the port is
  already listening. -DryRun prints the exact command and exits without
  launching.

.EXAMPLE
  .\scripts\start-basalt.ps1 -DryRun          # print command, launch nothing
  .\scripts\start-basalt.ps1                  # defaults: 127.0.0.1:8085, int8 KV, 256k ctx
  .\scripts\start-basalt.ps1 -KvFormat nvfp4 -MaxContext 1048576
  .\scripts\start-basalt.ps1 -ConfigPath $HOME\.wolfepack\models\wolfepack-router.json -Fp8 -DiagTierVram -ResidentBudgetGib 24.5
  .\scripts\start-basalt.ps1 -Host 0.0.0.0 -Port 8085

.NOTES
  PowerShell 5.1-compatible. LF line endings, no BOM.
#>
[CmdletBinding()]
param(
    # Bind address. Aliased as -Host; named $BindHost so it never shadows the
    # automatic $Host variable PowerShell provides in every runspace.
    [Alias("Host")]
    [string]$BindHost = "127.0.0.1",

    [int]$Port = 8085,

    # Context window in tokens (262144 default; up to 1048576 with nvfp4 KV).
    [int]$MaxContext = 262144,

    # Model file. Empty (default) resolves after the param block to
    # $env:WOLFEPACK_MODELS_DIR\Qwen4-35B-A3B-NVFP4.basalt or, when that env
    # var is unset, ~\.wolfepack\models\Qwen4-35B-A3B-NVFP4.basalt.
    [string]$ModelPath = "",

    # Basalt v2 multi-model router JSON path (overrides single-model $ModelPath).
    # Empty (default) resolves after the param block to $env:WOLFEPACK_BASALT_CONFIG
    # when set; otherwise falls back to single-model $ModelPath.
    [string]$ConfigPath = "",

    # Basalt binary. Empty (default) resolves after the param block to
    # $env:WOLFEPACK_BASALT_BIN, then basalt.exe on PATH, then
    # ~\.wolfepack\bin\basalt.exe.
    [string]$BasaltBin = "",

    # KV cache format: int8 (default), fp8, nvfp4 (all experts in VRAM, up to 1M ctx), or fp16.
    [Alias("KvCacheQuant", "KvQuant")]
    [ValidateSet("int8", "fp8", "nvfp4", "fp16")]
    [string]$KvFormat = "int8",

    # Shorthand switch for FP8 KV cache (--kv fp8).
    [switch]$Fp8,

    # Emit tier VRAM diagnostic output (--diag-tier-vram).
    [switch]$DiagTierVram,

    # Resident VRAM budget cap in GiB (--resident-budget-gib); 0 omits the flag.
    [double]$ResidentBudgetGib = 0,

    # Prompt-lookup n-gram table I/O: ram (locks 10.7 GiB, fastest) or direct (NVMe, no RAM lock).
    [ValidateSet("ram", "direct")]
    [string]$PleIo = "ram",

    # Concurrent request slots for parallel WolfePack Pups.
    [int]$MaxRunning = 4,

    # Speculative drafter: dflash2 (default), mtp, or off (--spec 0).
    [ValidateSet("dflash2", "mtp", "off")]
    [string]$Drafter = "dflash2",

    # Model alias Basalt reports under /v1/models.
    [string]$Alias = "qwen4-35b-a3b",

    # Extra Host-header values Basalt must accept (--allowed-host, one flag per
    # entry). Default "host.docker.internal" lets Dockerized Harbor containers
    # reach local Basalt directly without an ephemeral Host-rewriting relay.
    # Empty/whitespace entries are skipped.
    [string[]]$AllowedHosts = @("host.docker.internal"),

    # Enable multimodal input (--vision dynamic).
    [switch]$Vision,

    # Skip the preflight checks below.
    [switch]$SkipPreflight,

    # Print the resolved command and URLs, then exit without launching.
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# ---------------------------------------------------------------------------
# Resolve default paths (wp-pi2.3: environment first, then home directory -
# no machine-specific install roots). Explicit -ModelPath / -ConfigPath /
# -BasaltBin win.
# ---------------------------------------------------------------------------
if ([string]::IsNullOrWhiteSpace($ConfigPath) -and -not [string]::IsNullOrWhiteSpace($env:WOLFEPACK_BASALT_CONFIG)) {
    $ConfigPath = $env:WOLFEPACK_BASALT_CONFIG.Trim()
}

if ([string]::IsNullOrWhiteSpace($ModelPath)) {
    $modelsDir = if (-not [string]::IsNullOrWhiteSpace($env:WOLFEPACK_MODELS_DIR)) {
        $env:WOLFEPACK_MODELS_DIR
    } else {
        Join-Path $HOME ".wolfepack\models"
    }
    $ModelPath = Join-Path $modelsDir "Qwen4-35B-A3B-NVFP4.basalt"
}

if ([string]::IsNullOrWhiteSpace($BasaltBin)) {
    if (-not [string]::IsNullOrWhiteSpace($env:WOLFEPACK_BASALT_BIN)) {
        $BasaltBin = $env:WOLFEPACK_BASALT_BIN
    } else {
        $basaltOnPath = Get-Command "basalt.exe" -ErrorAction SilentlyContinue
        if ($null -ne $basaltOnPath) {
            $BasaltBin = $basaltOnPath.Source
        } else {
            $BasaltBin = Join-Path $HOME ".wolfepack\bin\basalt.exe"
        }
    }
}

function Write-Warn([string]$Message) {
    Write-Host $Message -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
if (-not $SkipPreflight) {
    if (-not (Test-Path -LiteralPath $BasaltBin -PathType Leaf)) {
        Write-Warn "ERROR: basalt.exe not found at: $BasaltBin"
        Write-Host "Install Basalt v0.9.0 (windows-x64) on PATH, set the WOLFEPACK_BASALT_BIN env var, or pass -BasaltBin <path>."
        exit 1
    }

    if (-not [string]::IsNullOrWhiteSpace($ConfigPath)) {
        if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
            Write-Warn "ERROR: router config not found at: $ConfigPath"
            Write-Host "Provide a valid Basalt v2 router JSON via -ConfigPath <path> or the WOLFEPACK_BASALT_CONFIG env var."
            exit 1
        }
    } elseif (-not (Test-Path -LiteralPath $ModelPath -PathType Leaf)) {
        Write-Warn "ERROR: model not found at: $ModelPath"
        Write-Host "Download Qwen4-35B-A3B-NVFP4.basalt into the models dir (WOLFEPACK_MODELS_DIR or ~/.wolfepack/models) or pass -ModelPath <path>."
        exit 1
    }

    # VRAM check: warn when free VRAM is below the ~28 GiB this model wants.
    # Missing nvidia-smi is not fatal - just warn that we could not check.
    $nvidiaSmi = Get-Command "nvidia-smi" -ErrorAction SilentlyContinue
    if ($null -eq $nvidiaSmi) {
        Write-Warn "WARNING: nvidia-smi not found - skipping VRAM check."
    } else {
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $vramLines = @(& nvidia-smi "--query-gpu=memory.free,memory.total" "--format=csv,noheader,nounits" 2>$null)
            $smiExit = $LASTEXITCODE
            $vramLine = if ($vramLines.Count -gt 0) { $vramLines[0] } else { "" }
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($smiExit -ne 0 -or -not $vramLine) {
            Write-Warn "WARNING: could not query VRAM via nvidia-smi."
        } else {
            $parts = ($vramLine -split ",") | ForEach-Object { ($_ -replace "[^0-9]", "").Trim() }
            if ($parts.Count -ge 2) {
                $freeMiB = [int]$parts[0]
                $totalMiB = [int]$parts[1]
                $freeGiB = [math]::Round($freeMiB / 1024.0, 1)
                $totalGiB = [math]::Round($totalMiB / 1024.0, 1)
                Write-Host ("VRAM: {0} / {1} GiB free" -f $freeGiB, $totalGiB)
                if ($freeMiB -lt 28672) {
                    Write-Warn ("WARNING: only {0} GiB of {1} GiB VRAM is free - Qwen4-35B-A3B-NVFP4 wants ~28 GiB." -f $freeGiB, $totalGiB)
                    Write-Warn "Another process (e.g. the vLLM server on port 8100 - 'docker stop packrun-vllm') may still be holding VRAM."
                }
            }
        }
    }

    # cuBLAS 13 DLL check: Basalt needs CUDA 13 cuBLAS beside the binary or on PATH.
    $dllNames = @("cublas64_13.dll", "cublasLt64_13.dll")
    $missingDlls = @()
    foreach ($dll in $dllNames) {
        $found = $null
        $besideBin = Join-Path (Split-Path -Parent $BasaltBin) $dll
        if (Test-Path -LiteralPath $besideBin -PathType Leaf) {
            $found = $besideBin
        } else {
            foreach ($dir in ($env:PATH -split ";")) {
                if (-not $dir) { continue }
                $candidate = Join-Path $dir $dll
                if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                    $found = $candidate
                    break
                }
            }
        }
        if ($null -eq $found) { $missingDlls += $dll }
    }
    if ($missingDlls.Count -gt 0) {
        Write-Warn ("WARNING: missing cuBLAS 13 DLL(s): {0}" -f ($missingDlls -join ", "))
        Write-Warn "Basalt will fail to start without them - install the CUDA 13 toolkit / cuBLAS runtime package."
    }

    # Port check: non-blocking probe so we warn before Basalt trips over it.
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $connect = $client.BeginConnect($BindHost, $Port, $null, $null)
        $connected = $connect.AsyncWaitHandle.WaitOne(500)
        if ($connected -and $client.Connected) {
            Write-Warn "WARNING: $BindHost`:$Port is already accepting TCP connections - Basalt may fail to bind (existing Basalt or another service?)."
        }
    } catch {
        # Connection refused / unreachable is the expected "port is free" case.
    } finally {
        $client.Close()
    }
}

# ---------------------------------------------------------------------------
# Build the exact command line
# ---------------------------------------------------------------------------
$effectiveKv = if ($Fp8) { "fp8" } else { $KvFormat }

if (-not [string]::IsNullOrWhiteSpace($ConfigPath)) {
    $basaltArgs = @(
        "serve",
        "--config", $ConfigPath,
        "--host", $BindHost,
        "--port", "$Port"
    )
    if ($PSBoundParameters.ContainsKey("Alias")) {
        $basaltArgs += @("--alias", $Alias)
    }
    $basaltArgs += @(
        "--kv", $effectiveKv,
        "--max-context", "$MaxContext",
        "--ple-io", $PleIo,
        "--max-running", "$MaxRunning"
    )
} else {
    $basaltArgs = @(
        "serve",
        $ModelPath,
        "--host", $BindHost,
        "--port", "$Port",
        "--alias", $Alias,
        "--kv", $effectiveKv,
        "--max-context", "$MaxContext",
        "--ple-io", $PleIo,
        "--max-running", "$MaxRunning"
    )
}
if ($DiagTierVram) {
    $basaltArgs += "--diag-tier-vram"
}
if ($ResidentBudgetGib -gt 0) {
    $budgetText = [string]::Format(
        [System.Globalization.CultureInfo]::InvariantCulture,
        "{0:0.##}",
        $ResidentBudgetGib
    )
    $basaltArgs += @("--resident-budget-gib", $budgetText)
}
if ($Drafter -eq "mtp") {
    $basaltArgs += @("--drafter", "mtp")
}
if ($Drafter -eq "off") {
    $basaltArgs += @("--spec", "0")
}
if ($Vision) {
    $basaltArgs += @("--vision", "dynamic")
}
foreach ($allowedHost in $AllowedHosts) {
    if (-not [string]::IsNullOrWhiteSpace($allowedHost)) {
        $basaltArgs += @("--allowed-host", $allowedHost.Trim())
    }
}

$baseUrl = "http://${BindHost}:${Port}"
Write-Host "Basalt endpoint (OpenAI-compatible): $baseUrl/v1/chat/completions"
Write-Host "Basalt endpoint (OpenAI models):     $baseUrl/v1/models"
Write-Host "Basalt endpoint (Anthropic-native):  $baseUrl/v1/messages"
Write-Host "Basalt endpoint (token counting):    $baseUrl/v1/messages/count_tokens"
Write-Host "Health check:                        $baseUrl/health"
Write-Host "Command:  & `"$BasaltBin`" $($basaltArgs -join ' ')"

if ($DryRun) {
    Write-Host "DryRun: not launching basalt.exe."
    exit 0
}

& $BasaltBin @basaltArgs
exit $LASTEXITCODE
