#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

REMOVE_AFTER=0
TIMEOUT=10
CLI_ENV_FILE=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Stop all running services in the Docker Compose deployment (${COMPOSE_PROJECT_NAME}).
Named volumes (postgres_data) and host captures are always preserved.

Options:
  --rm, --down        Stop and remove Compose containers and network ('docker compose down')
  --timeout <sec>     Seconds to wait before killing containers on stop (default: 10)
  --env-file <path>   Path to .env file (default: .env at repository root)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --rm|--down)
      REMOVE_AFTER=1
      shift
      ;;
    --timeout)
      [[ $# -lt 2 ]] && { echo "Error: --timeout requires a value" >&2; exit 1; }
      TIMEOUT="$2"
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
export_stack_env 0

if ! compose_has_containers; then
  echo "Compose stack '${COMPOSE_PROJECT_NAME}' has no containers."
  exit 0
fi

if [[ "$REMOVE_AFTER" -eq 1 ]]; then
  echo "Stopping and removing Compose stack '${COMPOSE_PROJECT_NAME}' containers (preserving volumes and host data)..."
  docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" down
  echo "Stopped and removed '${COMPOSE_PROJECT_NAME}' containers."
else
  echo "Stopping Compose stack '${COMPOSE_PROJECT_NAME}'..."
  docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" stop -t "$TIMEOUT"
  echo "Stopped '${COMPOSE_PROJECT_NAME}'."
fi
