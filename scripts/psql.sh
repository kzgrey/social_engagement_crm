#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

require_docker
load_stack_config

PG_CONTAINER_ID="$(docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" ps -q postgres | tr -d '[:space:]')"
if [[ -z "$PG_CONTAINER_ID" ]]; then
  echo "Error: Postgres container in Compose project '${COMPOSE_PROJECT_NAME}' is not running. Start with ./scripts/deploy.sh." >&2
  exit 1
fi

if [[ $# -eq 0 ]]; then
  exec docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"
else
  exec docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"
fi
