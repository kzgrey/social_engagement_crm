#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

PY_PATHS="${REPO_ROOT}/packages/contracts/src:${REPO_ROOT}/packages/canonical-model/src:${REPO_ROOT}/services/publisher/src"
if [[ -n "${PYTHONPATH-}" ]]; then
  export PYTHONPATH="${PY_PATHS}:${PYTHONPATH}"
else
  export PYTHONPATH="${PY_PATHS}"
fi

PYTHON_BIN="$(resolve_python)"
exec "$PYTHON_BIN" -m kass_publisher.destinations.monday.cli "$@"
