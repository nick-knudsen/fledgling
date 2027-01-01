#!/usr/bin/env bash
# Run Fledgling with auto-reload, locally or in a Codespace: ./run.sh [port]
# Uses the database at data/combined.duckdb. To use another one:
#   FLEDGLING_DB=path/to/other.duckdb ./run.sh
# Other devices on the network, such as a phone, can open it too. To prevent that:
#   UVICORN_HOST=127.0.0.1 ./run.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

command -v uv >/dev/null || python3 -m pip install uv

# In WSL, .venv may belong to Windows, so use .venv-wsl if there is one.
if [ -n "${WSL_DISTRO_NAME:-}" ] && [ -d .venv-wsl ]; then
  export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-.venv-wsl}"
fi

if [ -f .env ]; then
  set -a
  . ./.env
  set +a
fi

# Otherwise use the key in secrets.toml, the file fetch_taxonomy.py reads. It's gitignored,
# so a git worktree doesn't have its own copy: look in the main checkout too.
if [ -z "${EBIRD_API_KEY:-}" ]; then
  main_checkout="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)/.."
  for secrets in secrets.toml "$main_checkout/secrets.toml"; do
    if [ -f "$secrets" ]; then
      EBIRD_API_KEY="$(sed -nE "s/^[[:space:]]*api_key[[:space:]]*=[[:space:]]*[\"']([^\"']+)[\"'].*/\1/p" "$secrets" | head -n 1)"
      export EBIRD_API_KEY
      break
    fi
  done
fi

# api.py won't start without this variable, so fall back to a placeholder.
if [ -z "${EBIRD_API_KEY:-}" ]; then
  echo "Warning: no eBird API key in EBIRD_API_KEY, .env or secrets.toml, so recent eBird sightings won't load." >&2
  export EBIRD_API_KEY=not-set
fi

export FLEDGLING_DB="${FLEDGLING_DB:-data/combined.duckdb}"
echo "Using database: $FLEDGLING_DB" >&2
if [ ! -f "$FLEDGLING_DB" ]; then
  echo "Warning: $FLEDGLING_DB is missing. The page will load, but searches will fail." >&2
fi

export UVICORN_HOST="${UVICORN_HOST:-0.0.0.0}"

exec uv run --locked uvicorn api:app --reload --port "${1:-8000}"
