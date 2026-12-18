#!/usr/bin/env bash
# Run the FULL test suite — unit tests plus the db-marked integration tests —
# against a throwaway local Postgres (pgserver wheel; no Docker, no credentials,
# never touches Supabase). See docs/INTEGRATION_TESTS.md.
#
#   scripts/integration_db.sh            # everything
#   scripts/integration_db.sh -k lista   # forwarded to pytest
#
# In CI, set INTEGRATION_DSN to a disposable server (its `public` schema is
# DROPPED and recreated) and pgserver is not needed.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VENV="${INTEGRATION_VENV:-$ROOT/.venv-integration}"

if [ ! -x "$VENV/bin/python" ]; then
    echo "[integration] creating venv at $VENV (python 3.12 to match the Docker image)"
    if command -v uv >/dev/null 2>&1; then
        uv venv --python 3.12 "$VENV"
    else
        python3 -m venv "$VENV"
    fi
fi

# Same pins as the image (requirements.txt) and CI (requirements-dev.txt).
NEED=(-r "$ROOT/requirements.txt" -r "$ROOT/requirements-dev.txt")
if [ -z "${INTEGRATION_DSN:-}" ]; then NEED+=("pgserver==0.1.4"); fi
if command -v uv >/dev/null 2>&1; then
    uv pip install --quiet --python "$VENV/bin/python" "${NEED[@]}"
else
    "$VENV/bin/pip" install --quiet "${NEED[@]}"
fi

exec "$VENV/bin/python" "$ROOT/scripts/_integration_db.py" "$@"
