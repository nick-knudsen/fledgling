#!/usr/bin/env bash
# Run Fledgling with auto-reload, locally or in a Codespace: ./run.sh [port]
# Uses the synthetic database in sample_data/. To use a real one:
#   FLEDGLING_DB=data/combined.duckdb ./run.sh
# Other devices on the network, such as a phone, can open it too. To prevent that:
#   UVICORN_HOST=127.0.0.1 ./run.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

command -v uv >/dev/null || python3 -m pip install uv

if [ -f .env ]; then
  set -a
  . ./.env
  set +a
fi

# api.py won't start without this variable, so fall back to a placeholder.
if [ -z "${EBIRD_API_KEY:-}" ]; then
  echo "Warning: EBIRD_API_KEY is not set, so recent eBird sightings won't load." >&2
  export EBIRD_API_KEY=not-set
fi

export FLEDGLING_DB="${FLEDGLING_DB:-sample_data/sample.duckdb}"
echo "Using database: $FLEDGLING_DB" >&2
if [ ! -f "$FLEDGLING_DB" ]; then
  echo "Warning: $FLEDGLING_DB is missing. The page will load, but searches will fail." >&2
fi

export UVICORN_HOST="${UVICORN_HOST:-0.0.0.0}"

exec uv run --locked uvicorn api:app --reload --port "${1:-8000}"
