#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

CLI_ENV_FILE=""
SERVICES=()

usage() {
  cat <<EOF
Usage: $(basename "$0") [options] [service...]

Show container status, mounts, and health endpoints for the Docker Compose
deployment (${COMPOSE_PROJECT_NAME}).

Options:
  --service <name>    Limit container listing to a specific Compose service (repeatable)
  --env-file <path>   Path to .env file (default: .env at repository root)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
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

if ! compose_has_containers; then
  echo "Compose stack '${COMPOSE_PROJECT_NAME}': not created (run ./scripts/start.sh)"
  exit 1
fi

echo "Compose Stack : ${COMPOSE_PROJECT_NAME} (${COMPOSE_FILE})"
echo "Captures Host : ${PROJECT_REPOSITORY_PATH}"
echo ""

PS_ARGS=(-f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" ps -a)
if [[ ${#SERVICES[@]} -gt 0 ]]; then
  PS_ARGS+=("${SERVICES[@]}")
fi
docker compose "${PS_ARGS[@]}"

if command -v curl >/dev/null 2>&1; then
  echo ""
  echo "Endpoint Checks:"
  printf '  Capture Receiver (%s): ' "http://${HOST}:${PORT}/health"
  curl -fsS "http://${HOST}:${PORT}/health" 2>/dev/null || printf '(unreachable)'
  echo ""

  printf '  Ingestor Health  (%s): ' "http://127.0.0.1:${INGESTOR_PORT}/health"
  curl -fsS "http://127.0.0.1:${INGESTOR_PORT}/health" 2>/dev/null || printf '(unreachable)'
  echo ""

  printf '  Ingestor Stats   (%s): ' "http://127.0.0.1:${INGESTOR_PORT}/stats"
  curl -fsS "http://127.0.0.1:${INGESTOR_PORT}/stats" 2>/dev/null || printf '(unreachable)'
  echo ""

  printf '  Enricher Health  (%s): ' "http://127.0.0.1:${ENRICHER_PORT}/health"
  curl -fsS "http://127.0.0.1:${ENRICHER_PORT}/health" 2>/dev/null || printf '(unreachable)'
  echo ""

  printf '  Enricher Stats   (%s): ' "http://127.0.0.1:${ENRICHER_PORT}/stats"
  curl -fsS "http://127.0.0.1:${ENRICHER_PORT}/stats" 2>/dev/null || printf '(unreachable)'
  echo ""
  printf '  Viewer Health    (%s): ' "http://127.0.0.1:${VIEWER_PORT}/health"
  curl -fsS "http://127.0.0.1:${VIEWER_PORT}/health" 2>/dev/null || printf '(unreachable)'
  echo ""
fi
