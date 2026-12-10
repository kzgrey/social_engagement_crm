#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

NO_BUILD=0
ACTION="up"
TRIGGER_SCAN=0
ENV_FILE=""
DATA_DIR_OVERRIDE=""

usage() {
  cat <<'EOF'
Usage: ./scripts/deploy.sh [options]

Push-button Docker Compose deployment for PostgreSQL, Collector Capture Receiver,
and PostgreSQL Ingestor (with host PROJECT_REPOSITORY_PATH bind mount).

Options:
  --no-build          Skip rebuilding images before starting containers
  --down              Stop and remove Compose containers (preserves postgres_data & host captures)
  --status            Show container status
  --logs              Follow service logs
  --scan              Trigger POST /ingest/scan after deploy
  --data-dir <path>   Override host PROJECT_REPOSITORY_PATH for this run
  --env-file <path>   Optional receiver .env file path
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-build) NO_BUILD=1; shift ;;
    --down) ACTION="down"; shift ;;
    --status) ACTION="status"; shift ;;
    --logs) ACTION="logs"; shift ;;
    --scan) TRIGGER_SCAN=1; shift ;;
    --data-dir) DATA_DIR_OVERRIDE="${2:-}"; shift 2 ;;
    --env-file) ENV_FILE="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

require_docker
load_stack_config "$ENV_FILE"
RAW_DATA_DIR="${DATA_DIR_OVERRIDE:-$PROJECT_REPOSITORY_PATH}"
HOST_DATA_PATH="$(resolve_host_path "$RAW_DATA_DIR")"

export HOST PORT CAPTURE_API_KEY
export PROJECT_REPOSITORY_PATH="$HOST_DATA_PATH"
export POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB POSTGRES_PORT INGESTOR_PORT INGEST_POLL_INTERVAL_SECONDS

case "$ACTION" in
  down)
    echo "Stopping Compose stack '${COMPOSE_PROJECT_NAME}'..."
    docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" down
    exit 0
    ;;
  status)
    docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" ps
    exit 0
    ;;
  logs)
    docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" logs -f --tail 100
    exit 0
    ;;
esac

if container_exists "$CONTAINER_NAME"; then
  compose_label="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$CONTAINER_NAME" 2>/dev/null || true)"
  if [[ "$compose_label" != "$COMPOSE_PROJECT_NAME" ]]; then
    echo "Removing standalone container '$CONTAINER_NAME' before starting Compose stack..."
    docker rm -f "$CONTAINER_NAME" >/dev/null
  fi
fi

ARGS=(-f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" up -d --wait)
if [[ "$NO_BUILD" -eq 0 ]]; then
  ARGS+=(--build)
fi

echo "Deploying '${COMPOSE_PROJECT_NAME}' (data: ${HOST_DATA_PATH})..."
docker compose "${ARGS[@]}"

if [[ "$TRIGGER_SCAN" -eq 1 ]]; then
  echo "Triggering immediate ingest scan..."
  curl -fsS -X POST "http://127.0.0.1:${INGESTOR_PORT}/ingest/scan" || true
  echo ""
fi

echo ""
echo "Stack is running:"
echo "  Capture Receiver : http://${HOST}:${PORT}/health"
echo "  Ingestor Health  : http://127.0.0.1:${INGESTOR_PORT}/health"
echo "  Ingestor Stats   : http://127.0.0.1:${INGESTOR_PORT}/stats"
echo "  Postgres         : 127.0.0.1:${POSTGRES_PORT} (db=${POSTGRES_DB}, user=${POSTGRES_USER})"
echo "  Captures Folder  : ${HOST_DATA_PATH}"
echo ""
echo "Helpful commands:"
echo "  ./scripts/psql.sh        Open interactive psql session"
echo "  ./scripts/db-backup.sh   Back up Postgres database to host"
