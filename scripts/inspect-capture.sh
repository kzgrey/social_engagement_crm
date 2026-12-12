#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

export PYTHONPATH="${REPO_ROOT}/packages/contracts/src:${REPO_ROOT}/packages/canonical-model/src:${REPO_ROOT}/services/ingestor/src${PYTHONPATH:+:${PYTHONPATH}}"

PYTHON_BIN="$(resolve_python)"
exec "$PYTHON_BIN" -m kass_ingestor.cli "$@"
