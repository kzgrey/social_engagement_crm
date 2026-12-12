#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

load_stack_config ""
export_stack_env 0

export DATABASE_URL="${DATABASE_URL:-postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@127.0.0.1:${POSTGRES_PORT}/${POSTGRES_DB}}"
export PYTHONPATH="${REPO_ROOT}/packages/contracts/src:${REPO_ROOT}/packages/canonical-model/src:${REPO_ROOT}/services/enricher/src${PYTHONPATH:+:${PYTHONPATH}}"

PYTHON_BIN="$(resolve_python)"
exec "$PYTHON_BIN" -m kass_enricher.one_liners_cli "$@"
