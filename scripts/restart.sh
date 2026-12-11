#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

RECREATE=0
BUILD_IMAGES=0
NO_BUILD=0
TRIGGER_SCAN=0
TIMEOUT=10
CLI_DATA_DIR=""
CLI_ENV_FILE=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Restart all services in the Docker Compose deployment (${COMPOSE_PROJECT_NAME}).

Options:
  --recreate          Recreate Compose containers to apply .env or config changes
  --build             Rebuild images and recreate Compose containers
  --no-build          Skip rebuilding images if containers must be created first
  --scan              Trigger POST /ingest/scan after restart
  --timeout <sec>     Seconds to wait when stopping containers during restart (default: 10)
  --data-dir <path>   Override host PROJECT_REPOSITORY_PATH (used when recreating/starting)
  --env-file <path>   Path to .env file (default: .env at repository root)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --recreate)
      RECREATE=1
      shift
      ;;
    --build)
      BUILD_IMAGES=1
      RECREATE=1
      shift
      ;;
    --no-build)
      NO_BUILD=1
      shift
      ;;
    --scan)
      TRIGGER_SCAN=1
      shift
      ;;
    --timeout)
      [[ $# -lt 2 ]] && { echo "Error: --timeout requires a value" >&2; exit 1; }
      TIMEOUT="$2"
      shift 2
      ;;
    --data-dir)
      [[ $# -lt 2 ]] && { echo "Error: --data-dir requires a value" >&2; exit 1; }
      CLI_DATA_DIR="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -lt 2 ]] && { echo "Error: --env-file requires a value" >&2; exit 1; }
      CLI_ENV_FILE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'" >&2
      usage >&2
      exit 1
      ;;
  esac
done

require_docker
enable_script_timing
load_stack_config "$CLI_ENV_FILE"
[[ -n "$CLI_DATA_DIR" ]] && PROJECT_REPOSITORY_PATH="$CLI_DATA_DIR"
export_stack_env 0

if [[ "$RECREATE" -eq 1 ]] || ! compose_has_containers; then
  START_ARGS=()
  if [[ "$RECREATE" -eq 1 ]]; then
    START_ARGS+=(--recreate)
    if [[ "$BUILD_IMAGES" -eq 1 ]]; then
      START_ARGS+=(--build)
    else
      START_ARGS+=(--no-build)
    fi
  elif [[ "$NO_BUILD" -eq 1 ]]; then
    START_ARGS+=(--no-build)
  fi
  [[ "$TRIGGER_SCAN" -eq 1 ]] && START_ARGS+=(--scan)
  [[ -n "$CLI_DATA_DIR" ]] && START_ARGS+=(--data-dir "$CLI_DATA_DIR")
  [[ -n "$CLI_ENV_FILE" ]] && START_ARGS+=(--env-file "$CLI_ENV_FILE")
  exec "${SCRIPT_DIR}/start.sh" "${START_ARGS[@]}"
fi

echo "Restarting Compose stack '${COMPOSE_PROJECT_NAME}'..."
docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" restart -t "$TIMEOUT"

if [[ "$TRIGGER_SCAN" -eq 1 ]]; then
  trigger_ingest_scan
fi

print_stack_summary
