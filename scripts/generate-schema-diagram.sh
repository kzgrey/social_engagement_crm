#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

PY_SCRIPT="${SCRIPT_DIR}/generate_schema_diagram.py"
PYTHON_BIN="$(resolve_python)"

exec "$PYTHON_BIN" "$PY_SCRIPT" "$@"
