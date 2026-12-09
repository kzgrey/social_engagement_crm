#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

BUILD_FIRST=0
RECREATE=0
CLI_HOST=""
CLI_PORT=""
CLI_DATA_DIR=""
CLI_CONTAINER_NAME=""
CLI_IMAGE_NAME=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Create and start the Docker container running the DOM capture server,
bind-mounting host PROJECT_REPOSITORY_PATH to ${CONTAINER_DATA_PATH} inside the container.

Options:
  --build               Build the Docker image before starting
  --recreate, -f        Remove any existing container and create a fresh one
  --host <host>         Host IP to bind port on (default from .env or 127.0.0.1)
  --port <port>         Host and container port (default from .env or 8787)
  --data-dir <path>     Host directory to mount (default: PROJECT_REPOSITORY_PATH)
  --name <name>         Container name (default: kass-dom-capture-server)
  --image <image:tag>   Docker image to run (default: kass-dom-capture-server:latest)
  --env-file <path>     Path to .env file (default: services/collector/receiver/.env)
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --build)
      BUILD_FIRST=1
      shift
      ;;
    --recreate|-f)
      RECREATE=1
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

[[ -n "$CLI_HOST" ]] && HOST="$CLI_HOST"
[[ -n "$CLI_PORT" ]] && PORT="$CLI_PORT"
[[ -n "$CLI_DATA_DIR" ]] && PROJECT_REPOSITORY_PATH="$CLI_DATA_DIR"
[[ -n "$CLI_CONTAINER_NAME" ]] && CONTAINER_NAME="$CLI_CONTAINER_NAME"
[[ -n "$CLI_IMAGE_NAME" ]] && IMAGE_NAME="$CLI_IMAGE_NAME"

HOST_DATA_PATH="$(resolve_host_path "$PROJECT_REPOSITORY_PATH")"

if [[ "$BUILD_FIRST" -eq 1 ]] || ! docker image inspect "$IMAGE_NAME" >/dev/null 2>&1; then
  "${SCRIPT_DIR}/build.sh" --tag "$IMAGE_NAME" --env-file "$ENV_FILE"
fi

if container_exists "$CONTAINER_NAME"; then
  if container_running "$CONTAINER_NAME"; then
    if [[ "$RECREATE" -eq 1 ]]; then
      echo "Recreating running container '${CONTAINER_NAME}'..."
      docker rm -f "$CONTAINER_NAME" >/dev/null
    else
      echo "Container '${CONTAINER_NAME}' is already running."
      echo "Use --recreate to replace it with updated configuration, or run scripts/status.sh."
      exit 0
    fi
  else
    echo "Removing stopped container '${CONTAINER_NAME}' to apply current configuration..."
    docker rm "$CONTAINER_NAME" >/dev/null
  fi
fi

RUN_ARGS=(
  -d
  --init
  --name "$CONTAINER_NAME"
  --restart unless-stopped
  -p "${HOST}:${PORT}:${PORT}"
  -v "${HOST_DATA_PATH}:${CONTAINER_DATA_PATH}"
  -e "HOST=0.0.0.0"
  -e "PORT=${PORT}"
  -e "PROJECT_REPOSITORY_PATH=${CONTAINER_DATA_PATH}"
)

if [[ -n "$CAPTURE_API_KEY" ]]; then
  RUN_ARGS+=(-e "CAPTURE_API_KEY=${CAPTURE_API_KEY}")
fi

echo "Starting container '${CONTAINER_NAME}'..."
CONTAINER_ID="$(docker run "${RUN_ARGS[@]}" "$IMAGE_NAME")"

echo "Container started: ${CONTAINER_NAME} (${CONTAINER_ID:0:12})"
echo "  Server URL : http://${HOST}:${PORT}"
echo "  Health URL : http://${HOST}:${PORT}/health"
echo "  Host Mount : ${HOST_DATA_PATH} -> ${CONTAINER_DATA_PATH}"
