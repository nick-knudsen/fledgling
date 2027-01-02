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

### Running the app

```bash
./run.sh          # or ./run.sh <port>
```

This starts the FastAPI app with auto-reload at `http://localhost:8000`, using the database
at `data/combined.duckdb` (see [Real data](#real-data)). Set `FLEDGLING_DB` to use another database:

```bash
FLEDGLING_DB=path/to/other.duckdb ./run.sh
```

To test on a phone, connect it to the same Wi-Fi and open `http://<your computer's IP>:8000`
(on a Mac, `ipconfig getifaddr en0` prints the IP). Anyone on that network can open it while it
runs; use `UVICORN_HOST=127.0.0.1 ./run.sh` to keep it to your computer.

### Real data

The app reads a DuckDB database at `data/combined.duckdb`, built by the ingestion pipeline below,
and region names from `subnational1.csv` in the same folder. `data/` is gitignored — it's tens of GB
and isn't distributed with the repo.
Building it from scratch requires an [eBird Basic Dataset](https://ebird.org/data/download)
account.

```bash
uv run python ebird_pipeline.py --release relOct-2026   # full world build -> data/combined_new.duckdb
uv run python ebird_pipeline.py --swap-only             # combined_new -> combined (keeps combined_old)
uv run python frequency_data_pipeline.py <ebd_region.txt> [out.duckdb]  # small DB from one region
uv run python fetch_taxonomy.py [db_path]               # (re)fetch the species taxonomy table
uv run python ebird_pipeline.py --hotspots-only [db]    # redo counties and regions only (seconds)
```

The world build needs the `pipeline` dependency group (scikit-learn, for synthetic hotspots):
`uv sync --group pipeline`. Its stages, flags and the synthetic hotspot map are described in
[`docs/pipeline-stages.md`](docs/pipeline-stages.md).

Download the world tar yourself before the world build. Log into eBird in a browser, start
the world EBD download, copy its link from the browser's downloads list, cancel it, then:

```bash
wget -c -O data/raw/ebd_relOct-2026.tar '<copied link>'   # re-run to resume if it drops
```

If that saves an HTML login page instead of the tar, add `--header='Cookie: ...'` with the
`Cookie` header your browser sends to `download.ebird.org`. That header is your logged-in
session: don't share it.

The world build reads the observations straight from the tar, without extracting it, and splits
them by country into pre-filtered Parquet, then processes each region into
`data/combined_staging.duckdb`, then writes the serving database and fetches the current
taxonomy into it. Every stage resumes: re-run the same command after a failure.
`ebird_pipeline.py --help` lists the other flags.

#### Rebuilding on the VPS

The VPS root disk is too small for a world build. Attach a volume of roughly 1.2× the tar plus
50 GB. (Without the `pipeline` dependency group the tar is extracted first, which needs about
2.2× the tar plus 50 GB, and takes longer.) Run the pipeline from a separate worktree so
CD's `git pull` in `/opt/fledgling` isn't affected, with its `data/` on the volume:

```bash
git -C /opt/fledgling worktree add /opt/fledgling-pipeline origin/<branch>
mkdir -p /mnt/ebd/data && ln -s /mnt/ebd/data /opt/fledgling-pipeline/data
cd /opt/fledgling-pipeline && uv sync --group pipeline
set -a; . /opt/fledgling/.env; set +a        # EBIRD_API_KEY for the taxonomy fetch
wget -c -O data/raw/ebd_relOct-2026.tar '<copied link>'
uv run python ebird_pipeline.py --release relOct-2026   # inside tmux; takes hours
```

To swap the result in, stop the app, move the new DB into the served `data/`, and restart:

```bash
docker compose -f /opt/fledgling/docker-compose.yml stop
uv run python ebird_pipeline.py --swap-only --live-dir /opt/fledgling/data
docker compose -f /opt/fledgling/docker-compose.yml start
```

`--live-dir` copies across filesystems, so the root disk needs room for the old and new
DBs at once until you delete `combined_old.duckdb`. Delete the volume afterwards.

Serving schema (`combined.duckdb`):

| table | contents |
|---|---|
| `hotspots` | one row per hotspot; `hotspot_idx` is a surrogate key assigned in geographic order; `synthetic` and `county_inferred` flags |
| `taxa` | `species_idx` ↔ `common_name` for every observed taxon |
| `detection_counts` | `(day_of_year, hotspot_idx, species_idx, k, n, k_10y, n_10y, k_5y, n_5y)`, sorted by `(day_of_year, hotspot_idx)`; `k, n` cover all years, the others the latest 10 and 5 years (0 where that window has no detection) |
| `species` | eBird taxonomy from the API (species picker, codes) |
| `dataset_info` | build metadata such as the EBD `release`, shown in the data citation |
| `regions` | every country, state (`subnational1`) and county (`subnational2`) with its name and parent, from the eBird data and `subnational1.csv` |
| `major_regions`, `major_region_members` | regions above countries (Lower 48, ABA Area, ABA Continental, AOU Area, the continents, Eurasia, Middle East, Western Palearctic) and the countries or states in each, from `region_data/major_regions.csv` |

### Drive-time graph (driving-time filtering)

The driving-time filter on `/api/optimize` runs a time-bounded Dijkstra search over a
precomputed North America road graph in `data/drivegraph/` (memory-mapped numpy arrays,
built from OpenStreetMap by `scripts/build_drive_graph.py`) - no routing server involved.
See [`docs/drive-time-graph.md`](docs/drive-time-graph.md) for how it works and how to
rebuild it.

For local development a small regional graph is enough, e.g. Vermont:

```bash
curl -LO https://download.geofabrik.de/north-america/us/vermont-latest.osm.pbf
uv run --group graph-build python scripts/build_drive_graph.py --with-locations \
  vermont-latest.osm.pbf data/combined.duckdb data/drivegraph
```

Without a graph present, driving-time searches return a 503; everything else in the app
works normally. Set `DRIVE_GRAPH_DIR` to load a graph from somewhere other than
`data/drivegraph/`.

### Secrets

- `fetch_taxonomy.py` reads an eBird API key from a gitignored `secrets.toml`:
  ```toml
  [ebird]
  api_key = "..."
  ```
- The running app reads its eBird API key from the `EBIRD_API_KEY` environment variable
  instead (see `docker-compose.yml`).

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

### Search log and daily digest

The server logs every search setting, including places and chosen species, along with the time
taken and number of results. The starting point of a driving search is rounded to about 10 km. It doesn't log IP addresses
or life lists (only their length), and the time of a search is rounded to the hour. Entries are
deleted after 90 days. They're in the `search-log` Docker volume, one JSON-lines file per day; `search_log.py`
has the details. Locally nothing is logged unless `SEARCH_LOG_DIR` is set.

To get a digest of the previous day by email at 7 AM Eastern:

1. Sign up at [resend.com](https://resend.com) (free) with the address the digest should go to.
   Without a verified domain, Resend only delivers to that address.
2. Create an API key there with "Sending access" only.
3. Add both to `/opt/fledgling/.env` on the server, then run `docker compose up -d`:
   ```bash
   DIGEST_TO=you@example.com
   RESEND_API_KEY=re_...
   ```
4. Check that it works by sending today's digest so far:
   ```bash
   docker compose exec fledgling python search_log.py --send
   ```

Leave out `--send` to only print it, which works without the email setup.

### Heavy traffic alert

With the same email setup, the server emails as soon as the last 10 minutes reach 200 page loads or 60 searches, or
10 searches run at once. It then stays quiet for 6 hours. The email includes drafts to the owners of the outside
services the site uses, which are never sent automatically. The limits are at the top of `traffic_alert.py`.

`docker compose exec fledgling python traffic_alert.py --send` emails an example. If the server itself goes down it
can't send anything, so that needs an outside uptime check.

## License

[AGPL-3.0](LICENSE)
