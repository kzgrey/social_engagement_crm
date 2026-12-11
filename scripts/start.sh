#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

BUILD_IMAGES=1
RECREATE=0
TRIGGER_SCAN=0
CLI_HOST=""
CLI_PORT=""
CLI_DATA_DIR=""
CLI_ENV_FILE=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Build (unless --no-build) and start the full Docker Compose deployment
(PostgreSQL, Collector Capture Receiver, and PostgreSQL Ingestor),
bind-mounting host PROJECT_REPOSITORY_PATH to ${CONTAINER_DATA_PATH}.

Options:
  --build               Rebuild Docker images before starting (default)
  --no-build            Skip rebuilding Docker images before starting
  --recreate, -f        Force-recreate all Compose containers
  --scan                Trigger POST /ingest/scan after services are healthy
  --host <host>         Host IP to bind receiver port on (default from .env or 127.0.0.1)
  --port <port>         Host and container receiver port (default from .env or 8787)
  --data-dir <path>     Override host PROJECT_REPOSITORY_PATH for this run
  --env-file <path>     Path to .env file (default: .env at repository root)
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --build)
      BUILD_IMAGES=1
      shift
      ;;
    --no-build)
      BUILD_IMAGES=0
      shift
      ;;
    --recreate|-f)
      RECREATE=1
      shift
      ;;
    --scan)
      TRIGGER_SCAN=1
      shift
      ;;
    --host)
      [[ $# -lt 2 ]] && { echo "Error: --host requires a value" >&2; exit 1; }
      CLI_HOST="$2"
      shift 2
      ;;
    --port)
      [[ $# -lt 2 ]] && { echo "Error: --port requires a value" >&2; exit 1; }
      CLI_PORT="$2"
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

[[ -n "$CLI_HOST" ]] && HOST="$CLI_HOST"
[[ -n "$CLI_PORT" ]] && PORT="$CLI_PORT"
[[ -n "$CLI_DATA_DIR" ]] && PROJECT_REPOSITORY_PATH="$CLI_DATA_DIR"

export_stack_env 1
remove_legacy_standalone_container

ARGS=(-f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" up -d --wait)
[[ "$BUILD_IMAGES" -eq 1 ]] && ARGS+=(--build)
[[ "$RECREATE" -eq 1 ]] && ARGS+=(--force-recreate)

echo "Starting Compose stack '${COMPOSE_PROJECT_NAME}' (data: ${PROJECT_REPOSITORY_PATH})..."
docker compose "${ARGS[@]}"

if [[ "$TRIGGER_SCAN" -eq 1 ]]; then
  trigger_ingest_scan
fi

print_stack_summary
