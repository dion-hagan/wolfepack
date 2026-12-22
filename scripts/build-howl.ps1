<#
.SYNOPSIS
    Cross-compiles `howl` (CGO_ENABLED=0) for Windows, macOS, and Linux into dist/howl/,
    builds local packages/howl/bin/howl.exe, installs into %LOCALAPPDATA%\wolfepack\bin,
    and writes dist/howl/checksums.txt.
#>
[CmdletBinding()]
param(
    [switch]$LocalOnly,
    [switch]$SkipInstall,
    [switch]$StripWindows
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$HowlDir = Join-Path $RepoRoot "packages\howl"
$DistDir = Join-Path $RepoRoot "dist\howl"
$BinDir = Join-Path $HowlDir "bin"

$goBin = Get-Command go -ErrorAction SilentlyContinue
if (-not $goBin) {
    $cand = Join-Path $env:LOCALAPPDATA "Programs\Go\bin"
    if (Test-Path (Join-Path $cand "go.exe")) {
        $env:PATH = "$cand;$env:PATH"
        $goBin = Get-Command go -ErrorAction SilentlyContinue
    }
}
if (-not $goBin) {
    Write-Error "Go toolchain not found on PATH."
    exit 1
}

$verFile = Join-Path $RepoRoot "VERSION"
$version = if (Test-Path $verFile) { (Get-Content -LiteralPath $verFile -Raw).Trim() } else { "1.0.0" }
$commit = "dev"
try { $commit = (git -C $RepoRoot rev-parse --short HEAD 2>$null).Trim() } catch { }
if (-not $commit) { $commit = "dev" }
$buildDate = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
$pkg = "github.com/dion-hagan/wolfepack/packages/howl/internal/version"
$baseLdflags = "-X '$pkg.Version=$version' -X '$pkg.Commit=$commit' -X '$pkg.BuildDate=$buildDate'"
# Keeping symbol/DWARF tables on unsigned Windows Go binaries avoids Defender Bearfoos.A!ml false positives.
$winLdflags = if ($StripWindows) { "-s -w $baseLdflags" } else { $baseLdflags }
$unixLdflags = "-s -w $baseLdflags"

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null

Push-Location $HowlDir
try {
    $env:CGO_ENABLED = "0"

    Write-Host "[howl] Building local binary -> packages\howl\bin\howl.exe (v$version $commit)" -ForegroundColor Cyan
    & go build -ldflags $winLdflags -o (Join-Path $BinDir "howl.exe") .\cmd\howl
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    if (-not $SkipInstall) {
        $userBin = Join-Path $env:LOCALAPPDATA "wolfepack\bin"
        New-Item -ItemType Directory -Force -Path $userBin | Out-Null
        Copy-Item -Path (Join-Path $BinDir "howl.exe") -Destination (Join-Path $userBin "howl.exe") -Force
        Write-Host "[howl] Installed -> $userBin\howl.exe" -ForegroundColor Green
    }

    if (-not $LocalOnly) {
        $targets = @(
            @{ os = "windows"; arch = "amd64"; out = "howl-windows-amd64.exe" },
            @{ os = "windows"; arch = "arm64"; out = "howl-windows-arm64.exe" },
            @{ os = "darwin";  arch = "arm64"; out = "howl-darwin-arm64" },
            @{ os = "darwin";  arch = "amd64"; out = "howl-darwin-amd64" },
            @{ os = "linux";   arch = "amd64"; out = "howl-linux-amd64" },
            @{ os = "linux";   arch = "arm64"; out = "howl-linux-arm64" }
        )
        $checksumLines = @()
        foreach ($t in $targets) {
            $env:GOOS = $t.os
            $env:GOARCH = $t.arch
            $outPath = Join-Path $DistDir $t.out
            Write-Host "[howl] Cross-compiling $($t.os)/$($t.arch) -> $($t.out)" -ForegroundColor DarkCyan
            $targetLdflags = if ($t.os -eq "windows") { $winLdflags } else { $unixLdflags }
            & go build -ldflags $targetLdflags -o $outPath .\cmd\howl
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            $hash = (Get-FileHash -Path $outPath -Algorithm SHA256).Hash.ToLower()
            $checksumLines += "$hash  $($t.out)"
        }
        Remove-Item Env:GOOS -ErrorAction SilentlyContinue
        Remove-Item Env:GOARCH -ErrorAction SilentlyContinue
        $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
        [System.IO.File]::WriteAllText((Join-Path $DistDir "checksums.txt"), ($checksumLines -join "`n") + "`n", $utf8NoBom)
        Write-Host "[howl] All 6 targets + checksums.txt ready in dist\howl\" -ForegroundColor Green
    }
} finally {
    Pop-Location
}
