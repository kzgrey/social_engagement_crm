#!/usr/bin/env bash
# Shared configuration loader and helpers for managing the server Docker container.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SERVER_DIR="${REPO_ROOT}/services/collector/receiver"
DEFAULT_ENV_FILE="${REPO_ROOT}/.env"
CONTAINER_DATA_PATH="/data"

# Capture caller-provided env overrides before reading .env
_OVERRIDE_HOST="${HOST-}"
_OVERRIDE_PORT="${PORT-}"
_OVERRIDE_PROJECT_REPOSITORY_PATH="${PROJECT_REPOSITORY_PATH-}"
_OVERRIDE_CAPTURE_API_KEY="${CAPTURE_API_KEY-}"
_OVERRIDE_IMAGE_NAME="${DOCKER_IMAGE_NAME-}"
_OVERRIDE_CONTAINER_NAME="${DOCKER_CONTAINER_NAME-}"
_OVERRIDE_POSTGRES_USER="${POSTGRES_USER-}"
_OVERRIDE_POSTGRES_PASSWORD="${POSTGRES_PASSWORD-}"
_OVERRIDE_POSTGRES_DB="${POSTGRES_DB-}"
_OVERRIDE_POSTGRES_PORT="${POSTGRES_PORT-}"
_OVERRIDE_INGESTOR_PORT="${INGESTOR_PORT-}"
_OVERRIDE_INGEST_POLL_INTERVAL_SECONDS="${INGEST_POLL_INTERVAL_SECONDS-}"
_OVERRIDE_ENRICHER_PORT="${ENRICHER_PORT-}"
_OVERRIDE_VIEWER_PORT="${VIEWER_PORT-}"
_OVERRIDE_ENRICH_POLL_INTERVAL_SECONDS="${ENRICH_POLL_INTERVAL_SECONDS-}"
_OVERRIDE_ENRICH_BATCH_SIZE="${ENRICH_BATCH_SIZE-}"
_OVERRIDE_OPENAI_API_KEY="${OPENAI_API_KEY-}"
_OVERRIDE_OPENAI_MODEL="${OPENAI_MODEL-}"
_OVERRIDE_OPENAI_BASE_URL="${OPENAI_BASE_URL-}"
_OVERRIDE_ENRICH_REPLY_TONE_GUIDE="${ENRICH_REPLY_TONE_GUIDE-}"
_OVERRIDE_DB_BACKUP_DIR="${DB_BACKUP_DIR-}"
_OVERRIDE_PUBLISHER_PORT="${PUBLISHER_PORT-}"
_OVERRIDE_MONDAY_API_TOKEN="${MONDAY_API_TOKEN-}"
_OVERRIDE_MONDAY_API_VERSION="${MONDAY_API_VERSION-}"
_OVERRIDE_MONDAY_PUBLISH_PROJECT_ID="${MONDAY_PUBLISH_PROJECT_ID-}"
_OVERRIDE_MONDAY_DESTINATION_CONNECTION_ID="${MONDAY_DESTINATION_CONNECTION_ID-}"
_OVERRIDE_MONDAY_WORKSPACE_ID="${MONDAY_WORKSPACE_ID-}"
_OVERRIDE_MONDAY_CONVERSATIONS_BOARD_ID="${MONDAY_CONVERSATIONS_BOARD_ID-}"

COMPOSE_FILE="${REPO_ROOT}/infra/docker-compose.yml"
COMPOSE_PROJECT_NAME="kass-crm"

# Trim leading/trailing whitespace
_trim() {
  local val="$1"
  val="${val#"${val%%[![:space:]]*}"}"
  val="${val%"${val##*[![:space:]]}"}"
  printf '%s' "$val"
}

# Safely parse KEY=VALUE pairs from a .env file without executing shell code
load_env_file() {
  local env_file="$1"
  if [[ ! -f "$env_file" ]]; then
    return 0
  fi

  local line key val first_char last_char
  while IFS= read -r line || [[ -n "$line" ]]; do
    # Strip trailing CR for CRLF files
    line="${line%$'\r'}"
    line="$(_trim "$line")"

    # Skip empty lines and comments
    [[ -z "$line" || "$line" == \#* ]] && continue

    # Strip optional leading "export "
    if [[ "$line" == export[[:space:]]* ]]; then
      line="$(_trim "${line#export}")"
    fi

    # Must contain '='
    [[ "$line" != *=* ]] && continue

    key="$(_trim "${line%%=*}")"
    val="$(_trim "${line#*=}")"

    # Validate key name
    if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
      continue
    fi

    # Strip matching surrounding quotes
    if [[ ${#val} -ge 2 ]]; then
      first_char="${val:0:1}"
      last_char="${val: -1}"
      if [[ ( "$first_char" == '"' && "$last_char" == '"' ) || ( "$first_char" == "'" && "$last_char" == "'" ) ]]; then
        val="${val:1:${#val}-2}"
      fi
    fi

    printf -v "$key" '%s' "$val"
  done < "$env_file"
}

init_config() {
  local explicit_env="${ENV_FILE:-}"
  if [[ -n "$explicit_env" ]]; then
    ENV_FILE="$explicit_env"
    load_env_file "$ENV_FILE"
  else
    ENV_FILE="$DEFAULT_ENV_FILE"
    load_env_file "${SERVER_DIR}/.env"
    load_env_file "${REPO_ROOT}/services/enricher/.env"
    load_env_file "${REPO_ROOT}/services/publisher/.env"
    load_env_file "${REPO_ROOT}/infra/.env"
    load_env_file "$DEFAULT_ENV_FILE"
  fi

  # Re-apply explicit environment overrides if they were set by the caller
  [[ -n "$_OVERRIDE_HOST" ]] && HOST="$_OVERRIDE_HOST"
  [[ -n "$_OVERRIDE_PORT" ]] && PORT="$_OVERRIDE_PORT"
  [[ -n "$_OVERRIDE_PROJECT_REPOSITORY_PATH" ]] && PROJECT_REPOSITORY_PATH="$_OVERRIDE_PROJECT_REPOSITORY_PATH"
  [[ -n "$_OVERRIDE_CAPTURE_API_KEY" ]] && CAPTURE_API_KEY="$_OVERRIDE_CAPTURE_API_KEY"
  [[ -n "$_OVERRIDE_IMAGE_NAME" ]] && DOCKER_IMAGE_NAME="$_OVERRIDE_IMAGE_NAME"
  [[ -n "$_OVERRIDE_CONTAINER_NAME" ]] && DOCKER_CONTAINER_NAME="$_OVERRIDE_CONTAINER_NAME"

  HOST="${HOST:-127.0.0.1}"
  PORT="${PORT:-8787}"
  PROJECT_REPOSITORY_PATH="${PROJECT_REPOSITORY_PATH:-/tmp/kass-dom-captures}"
  CAPTURE_API_KEY="${CAPTURE_API_KEY:-}"
  IMAGE_NAME="${DOCKER_IMAGE_NAME:-kass-dom-capture-server:latest}"
  CONTAINER_NAME="${DOCKER_CONTAINER_NAME:-kass-dom-capture-server}"
}

resolve_host_path() {
  local p="$1"
  local base_dir="${2:-$SERVER_DIR}"
  # Expand leading ~/
  if [[ "$p" == "~/"* ]]; then
    p="${HOME}/${p#\~/}"
  elif [[ "$p" == "~" ]]; then
    p="${HOME}"
  fi

  # Convert relative path to absolute relative to base_dir
  if [[ "$p" != /* ]]; then
    p="${base_dir}/${p}"
  fi

  mkdir -p "$p"
  (cd "$p" && pwd)
}

require_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "Error: 'docker' command not found. Please install Docker first." >&2
    exit 1
  fi
}

container_exists() {
  docker ps -a --format '{{.Names}}' | grep -Fxq "$1"
}

container_running() {
  docker ps --format '{{.Names}}' | grep -Fxq "$1"
}

load_stack_config() {
  local env_file="${1:-}"
  if [[ -n "$env_file" ]]; then
    ENV_FILE="$env_file"
  fi
  init_config

  [[ -n "$_OVERRIDE_POSTGRES_USER" ]] && POSTGRES_USER="$_OVERRIDE_POSTGRES_USER"
  [[ -n "$_OVERRIDE_POSTGRES_PASSWORD" ]] && POSTGRES_PASSWORD="$_OVERRIDE_POSTGRES_PASSWORD"
  [[ -n "$_OVERRIDE_POSTGRES_DB" ]] && POSTGRES_DB="$_OVERRIDE_POSTGRES_DB"
  [[ -n "$_OVERRIDE_POSTGRES_PORT" ]] && POSTGRES_PORT="$_OVERRIDE_POSTGRES_PORT"
  [[ -n "$_OVERRIDE_INGESTOR_PORT" ]] && INGESTOR_PORT="$_OVERRIDE_INGESTOR_PORT"
  [[ -n "$_OVERRIDE_INGEST_POLL_INTERVAL_SECONDS" ]] && INGEST_POLL_INTERVAL_SECONDS="$_OVERRIDE_INGEST_POLL_INTERVAL_SECONDS"
  [[ -n "$_OVERRIDE_ENRICHER_PORT" ]] && ENRICHER_PORT="$_OVERRIDE_ENRICHER_PORT"
  [[ -n "$_OVERRIDE_VIEWER_PORT" ]] && VIEWER_PORT="$_OVERRIDE_VIEWER_PORT"
  [[ -n "$_OVERRIDE_ENRICH_POLL_INTERVAL_SECONDS" ]] && ENRICH_POLL_INTERVAL_SECONDS="$_OVERRIDE_ENRICH_POLL_INTERVAL_SECONDS"
  [[ -n "$_OVERRIDE_ENRICH_BATCH_SIZE" ]] && ENRICH_BATCH_SIZE="$_OVERRIDE_ENRICH_BATCH_SIZE"
  [[ -n "$_OVERRIDE_OPENAI_API_KEY" ]] && OPENAI_API_KEY="$_OVERRIDE_OPENAI_API_KEY"
  [[ -n "$_OVERRIDE_OPENAI_MODEL" ]] && OPENAI_MODEL="$_OVERRIDE_OPENAI_MODEL"
  [[ -n "$_OVERRIDE_OPENAI_BASE_URL" ]] && OPENAI_BASE_URL="$_OVERRIDE_OPENAI_BASE_URL"
  [[ -n "$_OVERRIDE_ENRICH_REPLY_TONE_GUIDE" ]] && ENRICH_REPLY_TONE_GUIDE="$_OVERRIDE_ENRICH_REPLY_TONE_GUIDE"
  [[ -n "$_OVERRIDE_DB_BACKUP_DIR" ]] && DB_BACKUP_DIR="$_OVERRIDE_DB_BACKUP_DIR"
  [[ -n "$_OVERRIDE_PUBLISHER_PORT" ]] && PUBLISHER_PORT="$_OVERRIDE_PUBLISHER_PORT"
  [[ -n "$_OVERRIDE_MONDAY_API_TOKEN" ]] && MONDAY_API_TOKEN="$_OVERRIDE_MONDAY_API_TOKEN"
  [[ -n "$_OVERRIDE_MONDAY_API_VERSION" ]] && MONDAY_API_VERSION="$_OVERRIDE_MONDAY_API_VERSION"
  [[ -n "$_OVERRIDE_MONDAY_PUBLISH_PROJECT_ID" ]] && MONDAY_PUBLISH_PROJECT_ID="$_OVERRIDE_MONDAY_PUBLISH_PROJECT_ID"
  [[ -n "$_OVERRIDE_MONDAY_DESTINATION_CONNECTION_ID" ]] && MONDAY_DESTINATION_CONNECTION_ID="$_OVERRIDE_MONDAY_DESTINATION_CONNECTION_ID"
  [[ -n "$_OVERRIDE_MONDAY_WORKSPACE_ID" ]] && MONDAY_WORKSPACE_ID="$_OVERRIDE_MONDAY_WORKSPACE_ID"
  [[ -n "$_OVERRIDE_MONDAY_CONVERSATIONS_BOARD_ID" ]] && MONDAY_CONVERSATIONS_BOARD_ID="$_OVERRIDE_MONDAY_CONVERSATIONS_BOARD_ID"

  POSTGRES_USER="${POSTGRES_USER:-kass}"
  POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-kass}"
  POSTGRES_DB="${POSTGRES_DB:-kass_crm}"
  POSTGRES_PORT="${POSTGRES_PORT:-5432}"
  INGESTOR_PORT="${INGESTOR_PORT:-8791}"
  INGEST_POLL_INTERVAL_SECONDS="${INGEST_POLL_INTERVAL_SECONDS:-5.0}"
  ENRICHER_PORT="${ENRICHER_PORT:-8792}"
  VIEWER_PORT="${VIEWER_PORT:-8794}"
  ENRICH_POLL_INTERVAL_SECONDS="${ENRICH_POLL_INTERVAL_SECONDS:-10.0}"
  ENRICH_BATCH_SIZE="${ENRICH_BATCH_SIZE:-25}"
  OPENAI_API_KEY="${OPENAI_API_KEY:-}"
  OPENAI_MODEL="${OPENAI_MODEL:-gpt-4o-mini}"
  OPENAI_BASE_URL="${OPENAI_BASE_URL:-https://api.openai.com/v1}"
  ENRICH_REPLY_TONE_GUIDE="${ENRICH_REPLY_TONE_GUIDE:-}"
  DB_BACKUP_DIR="${DB_BACKUP_DIR:-${REPO_ROOT}/backups}"
  PUBLISHER_PORT="${PUBLISHER_PORT:-8793}"
  MONDAY_API_TOKEN="${MONDAY_API_TOKEN:-}"
  MONDAY_API_VERSION="${MONDAY_API_VERSION:-2024-10}"
  MONDAY_PUBLISH_PROJECT_ID="${MONDAY_PUBLISH_PROJECT_ID:-}"
  MONDAY_DESTINATION_CONNECTION_ID="${MONDAY_DESTINATION_CONNECTION_ID:-monday-content-workspace}"
  MONDAY_WORKSPACE_ID="${MONDAY_WORKSPACE_ID:-}"
  MONDAY_CONVERSATIONS_BOARD_ID="${MONDAY_CONVERSATIONS_BOARD_ID:-}"
}

export_stack_env() {
  local resolve_data_dir="${1:-0}"
  if [[ "$resolve_data_dir" -eq 1 ]]; then
    PROJECT_REPOSITORY_PATH="$(resolve_host_path "$PROJECT_REPOSITORY_PATH")"
  fi
  export HOST PORT PROJECT_REPOSITORY_PATH CAPTURE_API_KEY
  export POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB POSTGRES_PORT INGESTOR_PORT INGEST_POLL_INTERVAL_SECONDS
  export ENRICHER_PORT VIEWER_PORT ENRICH_POLL_INTERVAL_SECONDS ENRICH_BATCH_SIZE OPENAI_API_KEY OPENAI_MODEL OPENAI_BASE_URL ENRICH_REPLY_TONE_GUIDE
  export PUBLISHER_PORT MONDAY_API_TOKEN MONDAY_API_VERSION MONDAY_PUBLISH_PROJECT_ID MONDAY_DESTINATION_CONNECTION_ID MONDAY_WORKSPACE_ID MONDAY_CONVERSATIONS_BOARD_ID
}

remove_legacy_standalone_container() {
  if container_exists "$CONTAINER_NAME"; then
    local compose_label
    compose_label="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$CONTAINER_NAME" 2>/dev/null || true)"
    if [[ "$compose_label" != "$COMPOSE_PROJECT_NAME" ]]; then
      echo "Removing standalone container '$CONTAINER_NAME' before starting Compose stack..."
      docker rm -f "$CONTAINER_NAME" >/dev/null
    fi
  fi
}

compose_has_containers() {
  local ids
  ids="$(docker compose -f "$COMPOSE_FILE" -p "$COMPOSE_PROJECT_NAME" ps -a -q | tr -d '[:space:]')"
  [[ -n "$ids" ]]
}

trigger_ingest_scan() {
  if ! command -v curl >/dev/null 2>&1; then
    echo "Warning: 'curl' not found; skipping --scan request." >&2
    return 0
  fi
  local health_url="http://127.0.0.1:${INGESTOR_PORT}/health"
  local scan_url="http://127.0.0.1:${INGESTOR_PORT}/ingest/scan"
  local i=0
  while [[ "$i" -lt 15 ]]; do
    if curl -fsS "$health_url" >/dev/null 2>&1; then
      break
    fi
    sleep 1
    i=$((i + 1))
  done
  echo "Triggering immediate ingest scan..."
  curl -fsS -X POST "$scan_url" || true
  echo ""
}

print_stack_summary() {
  echo ""
  echo "Stack '${COMPOSE_PROJECT_NAME}' is running:"
  echo "  Capture Receiver : http://${HOST}:${PORT}/health"
  echo "  Ingestor Health  : http://127.0.0.1:${INGESTOR_PORT}/health"
  echo "  Ingestor Stats   : http://127.0.0.1:${INGESTOR_PORT}/stats"
  echo "  Enricher Health  : http://127.0.0.1:${ENRICHER_PORT}/health"
  echo "  Enricher Stats   : http://127.0.0.1:${ENRICHER_PORT}/stats"
  echo "  CRM Viewer       : http://127.0.0.1:${VIEWER_PORT}/"
  echo "  Postgres         : 127.0.0.1:${POSTGRES_PORT} (db=${POSTGRES_DB}, user=${POSTGRES_USER})"
  echo "  Captures Folder  : ${PROJECT_REPOSITORY_PATH}"
  echo ""
  echo "Helpful commands:"
  echo "  ./scripts/psql.sh        Open interactive psql session"
  echo "  ./scripts/db-backup.sh   Back up Postgres database to host"
  echo "  ./scripts/restart.sh     Restart all Compose services"
  echo "  ./scripts/stop.sh        Stop all Compose services"
}

_SCRIPT_TIMING_LABEL=""
_SCRIPT_START_EPOCH=""

_print_script_end() {
  local rc="${1:-0}"
  local end_epoch elapsed
  end_epoch="$(date +%s)"
  elapsed=$((end_epoch - ${_SCRIPT_START_EPOCH:-$end_epoch}))
  echo "[${_SCRIPT_TIMING_LABEL}] Finished at $(date '+%Y-%m-%d %H:%M:%S %Z') (exit=${rc}, elapsed=${elapsed}s)"
}

enable_script_timing() {
  local label="${1:-$(basename "$0")}"
  _SCRIPT_TIMING_LABEL="$label"
  _SCRIPT_START_EPOCH="$(date +%s)"
  echo "[${label}] Started at $(date '+%Y-%m-%d %H:%M:%S %Z')"
  trap '_print_script_end "$?"' EXIT
}

resolve_python() {
  if [[ -n "${VENV_PATH-}" && -x "${VENV_PATH}/bin/python" ]]; then
    printf '%s' "${VENV_PATH}/bin/python"
    return 0
  fi
  if [[ -n "${VENV_PATH-}" && -x "${VENV_PATH}/Scripts/python.exe" ]]; then
    printf '%s' "${VENV_PATH}/Scripts/python.exe"
    return 0
  fi
  if [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    printf '%s' "${REPO_ROOT}/.venv/bin/python"
    return 0
  fi
  if [[ -x "${REPO_ROOT}/.venv/Scripts/python.exe" ]]; then
    printf '%s' "${REPO_ROOT}/.venv/Scripts/python.exe"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return 0
  fi
  if command -v python >/dev/null 2>&1; then
    command -v python
    return 0
  fi
  echo "Error: Python not found. Run ./scripts/setup-venv.sh first or ensure python3 is on PATH." >&2
  exit 1
}
