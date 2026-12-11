#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

FORMAT="plain"
OUTPUT_DIR=""
KEEP_LAST=0
ENV_FILE=""

usage() {
  cat <<'EOF'
Usage: ./scripts/db-backup.sh [--format plain|custom] [--output-dir <path>] [--keep-last <n>] [--env-file <path>] [-h|--help]

Creates a timestamped PostgreSQL backup from the running Compose 'postgres'
container onto the host machine via pg_dump + docker cp.

Options:
  --format <plain|custom>  'plain' writes .sql (default); 'custom' writes compressed .dump for pg_restore
  --output-dir <path>      Host backup directory (default: $DB_BACKUP_DIR from .env/shell, or <repo>/backups)
  --keep-last <n>          Optional retention count to prune older backups (0 = keep all)
  --env-file <path>        Path to .env file (default: .env at repository root)
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --format) FORMAT="${2:-plain}"; shift 2 ;;
    --output-dir) OUTPUT_DIR="${2:-}"; shift 2 ;;
    --keep-last) KEEP_LAST="${2:-0}"; shift 2 ;;
    --env-file) ENV_FILE="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ "$FORMAT" != "plain" && "$FORMAT" != "custom" ]]; then
  echo "Error: --format must be 'plain' or 'custom'." >&2
  exit 1
fi

require_docker
enable_script_timing
load_stack_config "$ENV_FILE"

TARGET_DIR="${OUTPUT_DIR:-$DB_BACKUP_DIR}"
RESOLVED_DIR="$(resolve_host_path "$TARGET_DIR" "$REPO_ROOT")"

PG_CONTAINER_ID="$(docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" ps -q postgres | tr -d '[:space:]')"
if [[ -z "$PG_CONTAINER_ID" ]]; then
  echo "Error: Postgres container in Compose project '${COMPOSE_PROJECT_NAME}' is not running. Start with ./scripts/start.sh." >&2
  exit 1
fi

STAMP="$(date '+%Y-%m-%d_%H%M%S')"
EXT="sql"
[[ "$FORMAT" == "custom" ]] && EXT="dump"
FILENAME="${POSTGRES_DB}_${STAMP}.${EXT}"
HOST_FILE="${RESOLVED_DIR}/${FILENAME}"
CONTAINER_TMP="/tmp/${FILENAME}"

cleanup() {
  local rc="$?"
  docker exec "$PG_CONTAINER_ID" rm -f "$CONTAINER_TMP" >/dev/null 2>&1 || true
  _print_script_end "$rc"
}
trap cleanup EXIT

echo "Backing up database '${POSTGRES_DB}' (${FORMAT}) -> ${HOST_FILE} ..."
if [[ "$FORMAT" == "custom" ]]; then
  docker exec "$PG_CONTAINER_ID" pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges -Fc -f "$CONTAINER_TMP"
else
  docker exec "$PG_CONTAINER_ID" pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges --format=plain --clean --if-exists -f "$CONTAINER_TMP"
fi
docker cp "${PG_CONTAINER_ID}:${CONTAINER_TMP}" "$HOST_FILE"

SIZE_BYTES="$(wc -c < "$HOST_FILE" | tr -d '[:space:]')"
echo "Backup complete (${SIZE_BYTES} bytes): ${HOST_FILE}"

if [[ "$KEEP_LAST" -gt 0 ]]; then
  count=0
  for file in $(ls -1t "${RESOLVED_DIR}/${POSTGRES_DB}_"*."${EXT}" 2>/dev/null || true); do
    count=$((count + 1))
    if [[ "$count" -gt "$KEEP_LAST" ]]; then
      rm -f "$file"
      echo "Pruned old backup: $(basename "$file")"
    fi
  done
fi
