#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

NO_CACHE=0
CLI_ENV_FILE=""
SERVICES=()

usage() {
  cat <<EOF
Usage: $(basename "$0") [options] [service...]

Build the Docker Compose images for ${COMPOSE_PROJECT_NAME}
(default: all buildable active services: collector-receiver, ingestor).

Options:
  --no-cache          Build images without using Docker layer cache
  --service <name>    Limit build to a specific Compose service (repeatable)
  --env-file <path>   Path to .env file (default: .env at repository root)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-cache)
      NO_CACHE=1
      shift
      ;;
    --service)
      [[ $# -lt 2 ]] && { echo "Error: --service requires a value" >&2; exit 1; }
      SERVICES+=("$2")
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
    -*)
      echo "Error: Unknown option '$1'" >&2
      usage >&2
      exit 1
      ;;
    *)
      SERVICES+=("$1")
      shift
      ;;
  esac
done

require_docker
enable_script_timing
load_stack_config "$CLI_ENV_FILE"
export_stack_env 0

BUILD_ARGS=(-f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" build)
[[ "$NO_CACHE" -eq 1 ]] && BUILD_ARGS+=(--no-cache)
if [[ ${#SERVICES[@]} -gt 0 ]]; then
  BUILD_ARGS+=("${SERVICES[@]}")
fi

echo "Building Docker Compose images for '${COMPOSE_PROJECT_NAME}'..."
docker compose "${BUILD_ARGS[@]}"
echo "Successfully built Compose images for '${COMPOSE_PROJECT_NAME}'."
