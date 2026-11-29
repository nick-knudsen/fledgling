# Fledgling

Hotspot search and trip planning for birders, backed by the eBird Basic Dataset. Given a
life list, a date range, and a geographic area, Fledgling ranks eBird hotspots by expected
new species ("lifers") using a submodular greedy optimizer over per-hotspot, per-species
detection probabilities.

## How it works

- **Data pipeline** (`ebird_pipeline.py` and friends) processes the eBird Basic Dataset
  (EBD) into a DuckDB database of hotspots and rolling 7-day detection counts (k detections
  out of n checklists) per species/hotspot/day-of-year.
- **Optimizer** (`hotspot_optimizer.py`) loads the relevant slice of that probability matrix
  for a query (date range + geographic filter) and greedily selects hotspots that maximize
  expected new species, down-weighting species already picked up by earlier selections.
  Detection probabilities are Wilson score lower bounds computed from the counts at query
  time, at a user-selected confidence level (90/75/60%).
- **API** (`api.py`) is a FastAPI app exposing search/optimize endpoints over the DuckDB
  database, serving a static frontend (`static/`, Leaflet-based) with no separate frontend
  build step.

## Local development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-groups
```

### Data

The app expects a DuckDB database at `data/combined.duckdb`, built by the ingestion
pipeline below. `data/` is gitignored — it's tens of GB and isn't distributed with the repo.
Building it from scratch requires an [eBird Basic Dataset](https://ebird.org/data/download)
account.

```bash
uv run python ebird_pipeline.py --release relOct-2026   # full world build -> data/combined_new.duckdb
uv run python ebird_pipeline.py --swap-only             # combined_new -> combined (keeps combined_old)
uv run python frequency_data_pipeline.py <ebd_region.txt> [out.duckdb]  # small DB from one region
uv run python fetch_taxonomy.py [db_path]               # (re)fetch the species taxonomy table
```

The world build downloads the EBD tar, splits the observations by country into pre-filtered
Parquet (reading the `.gz` directly), processes each region into
`data/combined_staging.duckdb`, then writes the serving database and fetches the current
taxonomy into it. `ebird_pipeline.py --help` lists resume/dry-run flags; re-running with
`--skip-extract` resumes after the last completed region.

Serving schema (`combined.duckdb`):

| table | contents |
|---|---|
| `hotspots` | one row per hotspot; `hotspot_idx` is a surrogate key assigned in geographic order |
| `taxa` | `species_idx` ↔ `common_name` for every observed taxon |
| `detection_counts` | `(day_of_year, hotspot_idx, species_idx, k, n)`, sorted by `(day_of_year, hotspot_idx)` |
| `species` | eBird taxonomy from the API (species picker, codes) |
| `dataset_info` | build metadata such as the EBD `release`, shown in the data citation |

### Secrets

- `fetch_taxonomy.py` reads an eBird API key from a gitignored `secrets.toml`:
  ```toml
  [ebird]
  api_key = "..."
  ```
- The running app reads its eBird API key from the `EBIRD_API_KEY` environment variable
  instead (see `docker-compose.yml`).

### Running the app

```bash
export EBIRD_API_KEY=...
uv run python run.py
```

This starts the FastAPI app with auto-reload at `http://localhost:8000`.

## Testing & linting

```bash
uv run pytest        # test suite
uv run ruff check .  # lint
uv run mypy .        # type check
```

All three run in CI on every PR and are required to pass before merging to `main`.

## Deployment

Built and run via Docker:

```bash
docker compose up -d --build
```

`docker-compose.yml` mounts `./data` read-only into the container and expects
`EBIRD_API_KEY` in the environment.

## License

[AGPL-3.0](LICENSE)
