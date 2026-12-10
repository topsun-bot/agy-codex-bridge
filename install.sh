#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "[agy-codex-bridge] ERROR: Python 3.9+ is required." >&2
  exit 1
fi

exec "$PY" "$SCRIPT_DIR/install.py" "$@"
