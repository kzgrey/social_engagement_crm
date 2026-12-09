#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

REMOVE_IMAGE=0
CLI_CONTAINER_NAME=""
CLI_IMAGE_NAME=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Stop and remove the DOM capture server Docker container.
Host data in PROJECT_REPOSITORY_PATH is never deleted.

Options:
  --rmi               Also remove the Docker image
  --name <name>       Container name (default: kass-dom-capture-server)
  --image <image:tag> Docker image name (default: kass-dom-capture-server:latest)
  --env-file <path>   Path to .env file (default: services/collector/receiver/.env)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --rmi)
      REMOVE_IMAGE=1
      shift
      ;;
    --name)
      [[ $# -lt 2 ]] && { echo "Error: --name requires a value" >&2; exit 1; }
      CLI_CONTAINER_NAME="$2"
      shift 2
      ;;
    --image)
      [[ $# -lt 2 ]] && { echo "Error: --image requires a value" >&2; exit 1; }
      CLI_IMAGE_NAME="$2"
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
[[ -n "$CLI_IMAGE_NAME" ]] && IMAGE_NAME="$CLI_IMAGE_NAME"

if container_exists "$CONTAINER_NAME"; then
  echo "Removing container '${CONTAINER_NAME}'..."
  docker rm -f "$CONTAINER_NAME" >/dev/null
  echo "Removed container '${CONTAINER_NAME}'."
else
  echo "Container '${CONTAINER_NAME}' does not exist."
fi

if [[ "$REMOVE_IMAGE" -eq 1 ]]; then
  if docker image inspect "$IMAGE_NAME" >/dev/null 2>&1; then
    echo "Removing image '${IMAGE_NAME}'..."
    docker rmi "$IMAGE_NAME" >/dev/null
    echo "Removed image '${IMAGE_NAME}'."
  else
    echo "Image '${IMAGE_NAME}' does not exist."
  fi
fi
