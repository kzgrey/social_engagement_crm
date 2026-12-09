#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

REMOVE_AFTER=0
TIMEOUT=10
CLI_CONTAINER_NAME=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Stop the running DOM capture server Docker container.

Options:
  --rm                Remove the container after stopping it
  --timeout <sec>     Seconds to wait before killing (default: 10)
  --name <name>       Container name (default: kass-dom-capture-server)
  --env-file <path>   Path to .env file (default: services/collector/receiver/.env)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --rm)
      REMOVE_AFTER=1
      shift
      ;;
    --timeout)
      [[ $# -lt 2 ]] && { echo "Error: --timeout requires a value" >&2; exit 1; }
      TIMEOUT="$2"
      shift 2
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

if ! container_exists "$CONTAINER_NAME"; then
  echo "Container '${CONTAINER_NAME}' does not exist."
  exit 0
fi

if container_running "$CONTAINER_NAME"; then
  echo "Stopping container '${CONTAINER_NAME}'..."
  docker stop -t "$TIMEOUT" "$CONTAINER_NAME" >/dev/null
  echo "Stopped '${CONTAINER_NAME}'."
else
  echo "Container '${CONTAINER_NAME}' is already stopped."
fi

if [[ "$REMOVE_AFTER" -eq 1 ]]; then
  docker rm "$CONTAINER_NAME" >/dev/null
  echo "Removed '${CONTAINER_NAME}'."
fi
