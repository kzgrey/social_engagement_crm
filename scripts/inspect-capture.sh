#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="python"
else
  echo "Error: 'python3' (or 'python') not found on PATH." >&2
  exit 1
fi

export PYTHONPATH="${REPO_ROOT}/packages/contracts/src:${REPO_ROOT}/packages/canonical-model/src:${REPO_ROOT}/services/ingestor/src${PYTHONPATH:+:${PYTHONPATH}}"
exec "$PYTHON_BIN" -m kass_ingestor.cli "$@"
