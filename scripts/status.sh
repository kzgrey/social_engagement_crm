#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

CLI_CONTAINER_NAME=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Show status, port bindings, mount configuration, and health of the server container.

Options:
  --name <name>       Container name (default: kass-dom-capture-server)
  --env-file <path>   Path to .env file (default: services/collector/receiver/.env)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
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
  echo "Container '${CONTAINER_NAME}': not created"
  exit 1
fi

STATE="$(docker inspect -f '{{.State.Status}}' "$CONTAINER_NAME")"
HEALTH="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}n/a{{end}}' "$CONTAINER_NAME")"
IMAGE="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER_NAME")"
MOUNTS="$(docker inspect -f '{{range .Mounts}}{{.Source}} -> {{.Destination}} ({{.Type}}){{"\n"}}{{end}}' "$CONTAINER_NAME")"
PORTS="$(docker port "$CONTAINER_NAME" 2>/dev/null || true)"

echo "Container : ${CONTAINER_NAME}"
echo "Image     : ${IMAGE}"
echo "State     : ${STATE} (health: ${HEALTH})"
if [[ -n "$PORTS" ]]; then
  echo "Ports     :"
  printf '  %s\n' "$PORTS"
fi
if [[ -n "$MOUNTS" ]]; then
  echo "Mounts    :"
  while IFS= read -r line; do
    [[ -n "$line" ]] && echo "  $line"
  done <<< "$MOUNTS"
fi

if [[ "$STATE" == "running" ]] && command -v curl >/dev/null 2>&1; then
  echo "Health    :"
  curl -fsS "http://${HOST}:${PORT}/health" 2>/dev/null || echo "  (unreachable on http://${HOST}:${PORT}/health)"
  echo ""
fi
