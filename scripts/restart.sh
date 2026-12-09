#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

RECREATE=0
BUILD_FIRST=0
CLI_CONTAINER_NAME=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Restart the DOM capture server Docker container.

Options:
  --recreate          Recreate the container to apply .env or image changes
  --build             Rebuild the image and recreate the container
  --name <name>       Container name (default: kass-dom-capture-server)
  --env-file <path>   Path to .env file (default: services/collector/receiver/.env)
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
      BUILD_FIRST=1
      RECREATE=1
      shift
      ;;
    --name)
      [[ $# -lt 2 ]] && { echo "Error: --name requires a value" >&2; exit 1; }
      CLI_CONTAINER_NAME="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -lt 2 ]] && { echo "Error: --env-file requires a value" >&2; exit 1; }
      ENV_FILE="$2"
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
init_config
[[ -n "$CLI_CONTAINER_NAME" ]] && CONTAINER_NAME="$CLI_CONTAINER_NAME"

if [[ "$RECREATE" -eq 1 ]] || ! container_exists "$CONTAINER_NAME"; then
  START_ARGS=(--recreate --name "$CONTAINER_NAME" --env-file "$ENV_FILE")
  [[ "$BUILD_FIRST" -eq 1 ]] && START_ARGS+=(--build)
  exec "${SCRIPT_DIR}/start.sh" "${START_ARGS[@]}"
fi

echo "Restarting container '${CONTAINER_NAME}'..."
docker restart "$CONTAINER_NAME" >/dev/null
echo "Restarted '${CONTAINER_NAME}'."
