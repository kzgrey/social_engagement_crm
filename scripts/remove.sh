#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

REMOVE_IMAGES=0
REMOVE_VOLUMES=0
CLI_ENV_FILE=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Stop and remove all containers and networks for the Docker Compose deployment
(${COMPOSE_PROJECT_NAME}).
Host captures in PROJECT_REPOSITORY_PATH and the postgres_data volume are
preserved by default (pass --volumes to also delete postgres_data).

Options:
  --rmi               Also remove locally built Compose images ('--rmi local')
  --volumes           Also remove named Docker volumes (DELETES postgres_data!)
  --env-file <path>   Path to .env file (default: .env at repository root)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --rmi)
      REMOVE_IMAGES=1
      shift
      ;;
    --volumes)
      REMOVE_VOLUMES=1
      shift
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

remove_legacy_standalone_container

DOWN_ARGS=(-f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" down)
[[ "$REMOVE_IMAGES" -eq 1 ]] && DOWN_ARGS+=(--rmi local)
[[ "$REMOVE_VOLUMES" -eq 1 ]] && DOWN_ARGS+=(--volumes)

echo "Removing Compose stack '${COMPOSE_PROJECT_NAME}'..."
docker compose "${DOWN_ARGS[@]}"
echo "Compose stack '${COMPOSE_PROJECT_NAME}' removed."
