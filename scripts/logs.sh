#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

FOLLOW=1
TAIL="100"
CLI_ENV_FILE=""
SERVICES=()

usage() {
  cat <<EOF
Usage: $(basename "$0") [options] [service...]

View logs from the Docker Compose deployment (${COMPOSE_PROJECT_NAME}).
Pass one or more service names (e.g. postgres, collector-receiver, ingestor)
to filter output, or omit to show logs across the full stack.

Options:
  --no-follow         Print logs and exit instead of streaming
  --tail <lines>      Number of trailing log lines per service (default: 100)
  --service <name>    Filter logs to a specific Compose service (repeatable)
  --env-file <path>   Path to receiver .env file (default: services/collector/receiver/.env)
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
load_stack_config "$CLI_ENV_FILE"
export_stack_env 0

if ! compose_has_containers; then
  echo "Error: Compose stack '${COMPOSE_PROJECT_NAME}' has no containers. Start with ./scripts/start.sh." >&2
  exit 1
fi

LOG_ARGS=(-f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" logs --tail "$TAIL")
[[ "$FOLLOW" -eq 1 ]] && LOG_ARGS+=(-f)
if [[ ${#SERVICES[@]} -gt 0 ]]; then
  LOG_ARGS+=("${SERVICES[@]}")
fi

docker compose "${LOG_ARGS[@]}"
