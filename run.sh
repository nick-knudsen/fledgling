#!/usr/bin/env bash
# Run Fledgling with auto-reload, locally or in a Codespace: ./run.sh [port]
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

if [ ! -f data/combined.duckdb ]; then
  echo "Warning: data/combined.duckdb is missing. The page will load, but searches will fail." >&2
fi

exec uv run --locked uvicorn api:app --reload --port "${1:-8000}"
