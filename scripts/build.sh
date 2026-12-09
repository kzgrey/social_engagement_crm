#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

NO_CACHE=0
CUSTOM_TAG=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Build the Docker image for the DOM capture server.

Options:
  --tag <image:tag>   Override the Docker image name/tag (default: kass-dom-capture-server:latest)
  --no-cache          Build the image without using Docker layer cache
  --env-file <path>   Path to .env file (default: services/collector/receiver/.env)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag)
      [[ $# -lt 2 ]] && { echo "Error: --tag requires a value" >&2; exit 1; }
      CUSTOM_TAG="$2"
      shift 2
      ;;
    --no-cache)
      NO_CACHE=1
      shift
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

if [[ -n "$CUSTOM_TAG" ]]; then
  IMAGE_NAME="$CUSTOM_TAG"
fi

BUILD_ARGS=(-f "${SERVER_DIR}/Dockerfile" -t "$IMAGE_NAME")
if [[ "$NO_CACHE" -eq 1 ]]; then
  BUILD_ARGS+=(--no-cache)
fi

echo "Building Docker image '${IMAGE_NAME}' from ${SERVER_DIR}..."
docker build "${BUILD_ARGS[@]}" "$SERVER_DIR"
echo "Successfully built '${IMAGE_NAME}'."
