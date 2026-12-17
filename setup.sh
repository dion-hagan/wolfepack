#!/usr/bin/env bash
# Launches the interactive & agent-native WolfePack setup wizard (including
# standalone Edge/Chrome WolfeDen app launchers; pass --no-app-shortcut to skip).
# Pass --default-provider {claude|neon|codex|hybrid} or --add-provider {claude|neon|codex|hybrid}
# to set or add WolfeDen provider profiles.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if command -v python3 >/dev/null 2>&1; then
  exec python3 "$SCRIPT_DIR/setup.py" "$@"
elif command -v python >/dev/null 2>&1; then
  exec python "$SCRIPT_DIR/setup.py" "$@"
else
  echo "Python 3 is required to run the WolfePack setup wizard." >&2
  echo "macOS: brew install python" >&2
  exit 1
fi
