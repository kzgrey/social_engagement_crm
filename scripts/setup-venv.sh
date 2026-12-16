#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/_common.sh
source "${SCRIPT_DIR}/_common.sh"

VENV_DIR="${VENV_PATH:-${REPO_ROOT}/.venv}"
PYTHON_OVERRIDE=""
SKIP_PIP_UPGRADE=0

usage() {
  cat <<'EOF'
Usage: ./scripts/setup-venv.sh [options]

Create (or update) the repository Python >=3.10 virtual environment (.venv)
and install all workspace packages and services in editable mode:
  - packages/contracts
  - packages/canonical-model
  - services/collector/automation
  - services/ingestor
  - services/enricher
  - services/publisher

Options:
  --venv-path <path>    Virtual environment path (default: <repo>/.venv)
  --python <exe>        Python >=3.10 interpreter to use when creating .venv
  --skip-pip-upgrade    Skip 'pip install --upgrade pip'
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --venv-path)
      [[ $# -lt 2 ]] && { echo "Error: --venv-path requires a value" >&2; exit 1; }
      VENV_DIR="$2"
      shift 2
      ;;
    --python)
      [[ $# -lt 2 ]] && { echo "Error: --python requires a value" >&2; exit 1; }
      PYTHON_OVERRIDE="$2"
      shift 2
      ;;
    --skip-pip-upgrade)
      SKIP_PIP_UPGRADE=1
      shift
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

enable_script_timing

find_python310() {
  local candidates=()
  if [[ -n "$PYTHON_OVERRIDE" ]]; then
    candidates+=("$PYTHON_OVERRIDE")
  else
    candidates+=(python3.13 python3.12 python3.11 python3.10 python3 python)
  fi
  local cand
  for cand in "${candidates[@]}"; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
        command -v "$cand"
        return 0
      fi
    fi
  done
  return 1
}

if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  BASE_PY="$(find_python310 || true)"
  if [[ -z "$BASE_PY" ]]; then
    echo "Error: Python 3.10+ was not found on PATH." >&2
    exit 1
  fi
  echo "Creating virtual environment at ${VENV_DIR} using ${BASE_PY}..."
  if ! "$BASE_PY" -m venv "$VENV_DIR"; then
    rm -rf "$VENV_DIR" 2>/dev/null || true
    echo "Error: Failed to create venv. On Ubuntu/WSL, try: sudo apt-get update && sudo apt-get install -y python3-venv" >&2
    exit 1
  fi
fi

VENV_PY="${VENV_DIR}/bin/python"
if [[ ! -x "$VENV_PY" ]]; then
  echo "Error: Virtual environment Python not found at ${VENV_PY}" >&2
  exit 1
fi

if [[ "$SKIP_PIP_UPGRADE" -eq 0 ]]; then
  echo "Upgrading pip..."
  "$VENV_PY" -m pip install --upgrade pip
fi

echo "Installing workspace packages and services into ${VENV_DIR}..."
"$VENV_PY" -m pip install \
  -e "${REPO_ROOT}/packages/contracts" \
  -e "${REPO_ROOT}/packages/canonical-model" \
  -e "${REPO_ROOT}/services/collector/automation" \
  -e "${REPO_ROOT}/services/ingestor" \
  -e "${REPO_ROOT}/services/enricher" \
  -e "${REPO_ROOT}/services/publisher" \
  -e "${REPO_ROOT}/services/viewer"

"$VENV_PY" -c "import kass_contracts, kass_canonical, kass_ingestor, kass_enricher, kass_publisher, kass_viewer, httpx, psycopg; print('All workspace packages verified cleanly.')"

echo ""
echo "Setup complete. All scripts in ./scripts/ automatically use ${VENV_DIR}."
echo "To activate manually in your shell: source ${VENV_DIR}/bin/activate"
