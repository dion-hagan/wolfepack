#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOWL_DIR="$REPO_ROOT/packages/howl"
DIST_DIR="$REPO_ROOT/dist/howl"
BIN_DIR="$HOWL_DIR/bin"

VERSION="$(tr -d '[:space:]' < "$REPO_ROOT/VERSION" 2>/dev/null || echo 1.0.0)"
COMMIT="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo dev)"
BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)"
PKG="github.com/dion-hagan/wolfepack/packages/howl/internal/version"
LDFLAGS="-s -w -X '${PKG}.Version=${VERSION}' -X '${PKG}.Commit=${COMMIT}' -X '${PKG}.BuildDate=${BUILD_DATE}'"

mkdir -p "$BIN_DIR" "$DIST_DIR"
cd "$HOWL_DIR"

export CGO_ENABLED=0
echo "[howl] Building native binary -> packages/howl/bin/howl (v${VERSION} ${COMMIT})"
go build -ldflags "$LDFLAGS" -o "$BIN_DIR/howl" ./cmd/howl

if [[ "${1:-}" != "--local-only" ]]; then
  targets=(
    "windows amd64 howl-windows-amd64.exe"
    "windows arm64 howl-windows-arm64.exe"
    "darwin  arm64 howl-darwin-arm64"
    "darwin  amd64 howl-darwin-amd64"
    "linux   amd64 howl-linux-amd64"
    "linux   arm64 howl-linux-arm64"
  )
  for entry in "${targets[@]}"; do
    read -r goos goarch outname <<<"$entry"
    echo "[howl] Cross-compiling ${goos}/${goarch} -> ${outname}"
    GOOS="$goos" GOARCH="$goarch" go build -ldflags "$LDFLAGS" -o "$DIST_DIR/$outname" ./cmd/howl
  done
  (cd "$DIST_DIR" && rm -f checksums.txt && sha256sum howl-* > checksums.txt)
  echo "[howl] All 6 targets + checksums.txt ready in dist/howl/"
fi
