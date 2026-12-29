#!/usr/bin/env bash
set -euo pipefail

# m4-lan-server.sh — Fail-closed macOS Apple Silicon LAN inference launcher.
# Default / Primary Target Profile: Apple M4 Pro (48 GB unified memory).
#   - Recommended model: Qwen4-35B-A3B (4-bit MLX or Q4_K_M GGUF)
#   - Defaults: DEFAULT_MAX_SLOTS=2, DEFAULT_CTX=65536 (65536-98304 safe on 48 GB)
# Supports mlx-lm, llama.cpp (llama-server), and ollama.
# Defaults to 127.0.0.1 so the server is never accidentally exposed to a LAN.

DEFAULT_MAX_SLOTS="2"
DEFAULT_CTX="65536"

ENGINE="llama-cpp"
MODEL=""
HOST="127.0.0.1"
PORT="8086"
MAX_SLOTS="$DEFAULT_MAX_SLOTS"
CTX="$DEFAULT_CTX"
AUTH_TOKEN_ENV="WOLFEPACK_LAN_M4_TOKEN"
ALLOW_WILDCARD=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: scripts/m4-lan-server.sh [options]

Options:
  --engine <mlx|llama-cpp|ollama>   Inference backend (default: llama-cpp)
  --model <id-or-path>              Model ID or local GGUF/MLX path (required unless ollama;
                                    recommended for M4 Pro 48 GB: Qwen4-35B-A3B 4-bit)
  --host <ip-or-host>               Bind address: loopback, RFC1918, Tailscale 100.64/10,
                                    .ts.net, or .local (default: 127.0.0.1)
  --port <port>                     Listen port 1..65535 (default: 8086)
  --max-slots <1|2>                 Concurrency cap, clamped to 1..2 (default: 2; M4 Pro 48 GB)
  --ctx <tokens>                    KV-safe context ceiling (default: 65536; 65536-98304 on 48 GB)
  --auth-token-env <ENV_NAME>       Env var holding bearer token (default: WOLFEPACK_LAN_M4_TOKEN)
  --allow-wildcard                  Permit 0.0.0.0 or :: (emits warning; unsafe on public Wi-Fi)
  --dry-run                         Print redacted launch command without starting a server
  -h, --help                        Show this help text
EOF
}

die() {
  echo "[m4-lan-server] ERROR: $*" >&2
  exit 2
}

is_valid_env_name() {
  [[ "$1" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]
}

is_valid_port() {
  [[ "$1" =~ ^[0-9]+$ ]] && (( "$1" >= 1 && "$1" <= 65535 ))
}

is_valid_positive_int() {
  [[ "$1" =~ ^[0-9]+$ ]] && (( "$1" >= 1 ))
}

is_ipv4() {
  local ip="$1"
  [[ "$ip" =~ ^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$ ]] || return 1
  local o1="${BASH_REMATCH[1]}" o2="${BASH_REMATCH[2]}" o3="${BASH_REMATCH[3]}" o4="${BASH_REMATCH[4]}"
  (( 10#$o1 <= 255 && 10#$o2 <= 255 && 10#$o3 <= 255 && 10#$o4 <= 255 ))
}

validate_host() {
  local h="$1"
  local h_lower
  h_lower="$(printf '%s' "$h" | tr '[:upper:]' '[:lower:]')"
  h_lower="${h_lower%.}"

  if [[ "$h_lower" == "0.0.0.0" || "$h_lower" == "::" ]]; then
    if (( ALLOW_WILDCARD == 1 )); then
      echo "[m4-lan-server] WARNING: binding to wildcard address '${h}' (--allow-wildcard). Never use on public Wi-Fi!" >&2
      return 0
    fi
    die "refusing wildcard host '${h}' without explicit --allow-wildcard"
  fi

  if [[ "$h_lower" == "localhost" || "$h_lower" == "::1" || "$h_lower" == "[::1]" ]]; then
    return 0
  fi

  if [[ "$h_lower" == *.ts.net || "$h_lower" == *.local ]]; then
    return 0
  fi

  if is_ipv4 "$h_lower"; then
    local IFS='.'
    read -r o1 o2 o3 o4 <<<"$h_lower"
    # Loopback 127.0.0.0/8
    if (( o1 == 127 )); then
      return 0
    fi
    # RFC1918: 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16
    if (( o1 == 10 )); then
      return 0
    fi
    if (( o1 == 172 && o2 >= 16 && o2 <= 31 )); then
      return 0
    fi
    if (( o1 == 192 && o2 == 168 )); then
      return 0
    fi
    # Tailscale CGNAT: 100.64.0.0/10
    if (( o1 == 100 && o2 >= 64 && o2 <= 127 )); then
      return 0
    fi
    die "refusing non-private host IP '${h}'. Use loopback, RFC1918, or Tailscale 100.64.0.0/10."
  fi

  die "refusing unapproved host '${h}'. Use loopback, RFC1918, Tailscale 100.64.0.0/10, .ts.net, or .local."
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --engine)
      [[ $# -ge 2 ]] || die "--engine requires a value"
      ENGINE="$2"
      shift 2
      ;;
    --model)
      [[ $# -ge 2 ]] || die "--model requires a value"
      MODEL="$2"
      shift 2
      ;;
    --host)
      [[ $# -ge 2 ]] || die "--host requires a value"
      HOST="$2"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || die "--port requires a value"
      PORT="$2"
      shift 2
      ;;
    --max-slots)
      [[ $# -ge 2 ]] || die "--max-slots requires a value"
      MAX_SLOTS="$2"
      shift 2
      ;;
    --ctx)
      [[ $# -ge 2 ]] || die "--ctx requires a value"
      CTX="$2"
      shift 2
      ;;
    --auth-token-env)
      [[ $# -ge 2 ]] || die "--auth-token-env requires a value"
      AUTH_TOKEN_ENV="$2"
      shift 2
      ;;
    --allow-wildcard)
      ALLOW_WILDCARD=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "unknown option: $1"
      ;;
  esac
done

case "$ENGINE" in
  mlx|llama-cpp|ollama) ;;
  *) die "unsupported --engine '${ENGINE}' (expected mlx, llama-cpp, or ollama)" ;;
esac

is_valid_port "$PORT" || die "invalid --port '${PORT}' (expected 1..65535)"
is_valid_positive_int "$CTX" || die "invalid --ctx '${CTX}' (expected positive integer)"
is_valid_env_name "$AUTH_TOKEN_ENV" || die "invalid --auth-token-env '${AUTH_TOKEN_ENV}'"

if ! [[ "$MAX_SLOTS" =~ ^-?[0-9]+$ ]]; then
  die "invalid --max-slots '${MAX_SLOTS}' (expected integer 1..2)"
fi
if (( MAX_SLOTS < 1 )); then
  echo "[m4-lan-server] WARNING: clamping --max-slots from ${MAX_SLOTS} to 1" >&2
  MAX_SLOTS=1
elif (( MAX_SLOTS > 2 )); then
  echo "[m4-lan-server] WARNING: clamping --max-slots from ${MAX_SLOTS} to 2 to prevent unified-memory swap thrash" >&2
  MAX_SLOTS=2
fi

validate_host "$HOST"

if [[ "$ENGINE" != "ollama" && -z "$MODEL" ]]; then
  die "--model is required for engine '${ENGINE}'"
fi

# Read bearer token indirectly from env without ever printing its value.
TOKEN_VALUE="${!AUTH_TOKEN_ENV:-}"
TOKEN_SET=0
if [[ -n "$TOKEN_VALUE" ]]; then
  TOKEN_SET=1
fi

if [[ "$ENGINE" == "llama-cpp" ]]; then
  DISPLAY_CMD=(llama-server -m "$MODEL" --host "$HOST" --port "$PORT" -np "$MAX_SLOTS" -c "$CTX" -fa on)
  EXEC_CMD=(llama-server -m "$MODEL" --host "$HOST" --port "$PORT" -np "$MAX_SLOTS" -c "$CTX" -fa on)
  if (( TOKEN_SET == 1 )); then
    DISPLAY_CMD+=(--api-key "<redacted:${AUTH_TOKEN_ENV}>")
    EXEC_CMD+=(--api-key "$TOKEN_VALUE")
  fi
elif [[ "$ENGINE" == "mlx" ]]; then
  if (( MAX_SLOTS > 1 )); then
    echo "[m4-lan-server] WARNING: mlx_lm.server does not enforce -np slot caps; keep concurrency <=${MAX_SLOTS} in caller." >&2
  fi
  if (( TOKEN_SET == 1 )); then
    echo "[m4-lan-server] WARNING: mlx_lm.server does not enforce bearer auth natively; protect port ${PORT} with Tailscale ACLs or a local proxy." >&2
  fi
  DISPLAY_CMD=(python3 -m mlx_lm.server --model "$MODEL" --host "$HOST" --port "$PORT")
  EXEC_CMD=(python3 -m mlx_lm.server --model "$MODEL" --host "$HOST" --port "$PORT")
else
  if (( TOKEN_SET == 1 )); then
    echo "[m4-lan-server] WARNING: ollama serve does not enforce bearer auth natively; protect port ${PORT} with Tailscale ACLs or a local proxy." >&2
  fi
  DISPLAY_CMD=(env "OLLAMA_HOST=${HOST}:${PORT}" "OLLAMA_NUM_PARALLEL=${MAX_SLOTS}" "OLLAMA_KEEP_ALIVE=30m" ollama serve)
  EXEC_CMD=(env "OLLAMA_HOST=${HOST}:${PORT}" "OLLAMA_NUM_PARALLEL=${MAX_SLOTS}" "OLLAMA_KEEP_ALIVE=30m" ollama serve)
fi

if (( DRY_RUN == 1 )); then
  echo "[m4-lan-server] dry-run engine=${ENGINE} host=${HOST} port=${PORT} max_slots=${MAX_SLOTS} ctx=${CTX} auth_env=${AUTH_TOKEN_ENV} auth_set=${TOKEN_SET}"
  printf '[m4-lan-server] command:'
  for arg in "${DISPLAY_CMD[@]}"; do
    printf ' %q' "$arg"
  done
  printf '\n'
  if [[ "$ENGINE" == "ollama" && -n "$MODEL" ]]; then
    echo "[m4-lan-server] note: pull/preload model with: ollama run $(printf '%q' "$MODEL")"
  fi
  exit 0
fi

BIN_NAME="${EXEC_CMD[0]}"
if [[ "$BIN_NAME" == "env" ]]; then
  BIN_NAME="ollama"
fi
command -v "$BIN_NAME" >/dev/null 2>&1 || die "required binary '${BIN_NAME}' not found in PATH"

echo "[m4-lan-server] starting engine=${ENGINE} host=${HOST} port=${PORT} max_slots=${MAX_SLOTS} ctx=${CTX} auth_env=${AUTH_TOKEN_ENV} auth_set=${TOKEN_SET}" >&2
exec "${EXEC_CMD[@]}"
