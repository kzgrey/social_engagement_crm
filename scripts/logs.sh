#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

FOLLOW=1
TAIL="100"
CLI_CONTAINER_NAME=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

View logs from the DOM capture server Docker container.

Options:
  --no-follow         Print logs and exit instead of streaming
  --tail <lines>      Number of trailing log lines to show (default: 100)
  --name <name>       Container name (default: kass-dom-capture-server)
  --env-file <path>   Path to .env file (default: services/collector/receiver/.env)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-follow)
      FOLLOW=0
      shift
      ;;
    --tail)
      [[ $# -lt 2 ]] && { echo "Error: --tail requires a value" >&2; exit 1; }
      TAIL="$2"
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
  echo "Error: Container '${CONTAINER_NAME}' does not exist." >&2
  exit 1
fi

LOG_ARGS=(--tail "$TAIL")
[[ "$FOLLOW" -eq 1 ]] && LOG_ARGS+=(-f)

docker logs "${LOG_ARGS[@]}" "$CONTAINER_NAME"
