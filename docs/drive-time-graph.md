# Drive-time graph

How driving-time search works, and how to rebuild its data. Replaces the earlier
self-hosted OSRM setup, which needed ~183GB of RAM to build and ~61GB of disk to serve
North America.

## How it works

The question the app asks is narrow: *which hotspots are within N minutes' drive of this
point?* That's a single-source search with a time limit, so instead of a routing server
answering many point-to-point queries, the app runs one Dijkstra search over a road graph
and stops at the limit.

- **Regions**: one graph per region, chosen by which region's bounding boxes contain the
  search center (`DRIVE_REGIONS` in `api.py`): North America in `data/drivegraph/`, New
  Zealand in `data/drivegraph-nz/`. Origins outside every region get a 422; a region whose
  graph isn't installed gets a 503. Each region loads lazily on its first search.
- **Graph**: every drivable OSM way, cut into
  intersection-to-intersection edges weighted by travel seconds. Stored as CSR numpy
  arrays (`indptr`, `indices`, `weights`) and memory-mapped, so a query only pages in the
  region it explores. Nodes are stored in Morton (Z-order) so that region is mostly
  contiguous on disk.
- **Hotspot positions** (`hotspots.npz`): computed at build time - each hotspot's nearest
  point *along* a road (not just the nearest intersection), stored as the edge it's on plus
  travel time from each end. Hotspots added after the last build fall back to the nearest
  intersection at runtime (slightly less accurate; rebuild to refresh).
- **Query** (`drive_time.py`): snap the origin to the nearest intersection (uniform grid
  index), run a numba Dijkstra bounded by the time limit, read off times at hotspot
  positions. Cost scales with the road area reachable in the time limit, not with how many
  hotspots there are.

### Speed model

Per-highway-class default speeds where a road has no `maxspeed` tag, and the posted limit
times a per-class factor where it does (motorway 0.97, trunk 0.93, primary/secondary/tertiary
0.87, everything else 0.73); caps for gravel/dirt surfaces; `access=private/no/...` roads
excluded; one-ways respected; ferries use their `duration` tag plus a fixed 20-minute wait.
All constants are at the top of `scripts/build_drive_graph.py` and recorded in `meta.json`.

Not modelled: turn restrictions, turn/traffic-light delays, traffic, ferry schedules.

The speeds are calibrated against Google Maps traffic-free times on 200 sampled North
American origin -> hotspot routes (`scripts/calibrate_drive_speeds.py`; 50 held out). Our
times are within ~5-10% of Google's on trips of 90 minutes or more and ~13% at 45 minutes;
20-minute trips are noisier (~30% mean error, running ~10% fast) because the unmodelled
intersection delays and where each side places the hotspot dominate short trips. Before
calibration the OSRM-style model ran ~20-25% slower than Google on trips of 45 minutes or more.

### Changing the speed model

The build also writes per-piece road attributes (class, tagged `maxspeed`, surface cap,
length) to `<graph>-build-artifacts/`, so a new speed model can be applied in minutes
without re-reading the OSM file:

```bash
uv run --group graph-build python scripts/reweight_drive_graph.py \
  data/drivegraph model.json data/drivegraph-new
```

`model.json` has the shape of `meta.json`'s `"model"` entry. To recalibrate, sample routes
with `calibrate_drive_speeds.py sample` (needs `GOOGLE_MAPS_API_KEY` with the Routes API
enabled; 200 routes fit in the free monthly allowance), fit with
`calibrate_drive_speeds.py fit`, apply with `reweight_drive_graph.py`, then copy the fitted
values into the builder's `SPEEDS` / `MAXSPEED_FACTOR` (North America) or the region's
`scripts/drive_models/<region>.json` (built with `--model`). Keep the sampled routes local - they
contain Google results.

## Rebuilding (North America)

Occasional work - refresh when OSM data or the hotspot table has changed meaningfully. Runs
on a 16GB laptop, no cloud machine needed: the graph step peaks at ~12.5GB of RAM (in WSL,
check `free -g` shows at least that much). Roughly 2.5 hours end to end on a laptop, not
counting the download: ~12 min filter, ~70 min embedding locations, ~75 min graph build.
Keep the machine from sleeping - sleep pauses the build rather than breaking it.

The North America graph is ~4GB on disk (63M nodes, 148M directed edges; half of that is
the reversed graph, used for along-route search). Searches from a metro take ~10-100ms
at 30 min, ~200-500ms at 2 hours, and 1.5-3.5s at the 8-hour maximum; rural origins are
much faster.

1. **Download** the extract (~20GB) and verify it:

   ```bash
   curl -LO https://download.geofabrik.de/north-america-latest.osm.pbf
   curl -LO https://download.geofabrik.de/north-america-latest.osm.pbf.md5
   md5sum -c north-america-latest.osm.pbf.md5
   ```

   Geofabrik rate-limits per connection (~1-1.5MB/s); several parallel ranged downloads
   (`curl -r start-end`) are much faster. Mirror: `download.openstreetmap.fr/extracts/`.

2. **Filter to roads and embed node locations** with osmium-tool (Debian's package, in a
   throwaway container if it isn't installed locally):

   ```bash
   docker run --rm -u $(id -u):$(id -g) -v $PWD:/w <image-with-osmium-tool> \
     tags-filter -o /w/na-roads.osm.pbf /w/north-america-latest.osm.pbf w/highway w/route=ferry
   docker run --rm -u $(id -u):$(id -g) -v $PWD:/w <image-with-osmium-tool> \
     add-locations-to-ways -i sparse_file_array,/w/nodes.idx \
     -o /w/na-roads-loc.osm.pbf /w/na-roads.osm.pbf
   rm nodes.idx
   ```

   Run these on a Linux filesystem (in WSL: under `~`, not `/mnt/c`).

3. **Build the graph:**

   ```bash
   uv run --group graph-build python scripts/build_drive_graph.py \
     na-roads-loc.osm.pbf data/combined.duckdb data/drivegraph
   ```

   Writes to `data/drivegraph.tmp/` and swaps it in at the end. Also writes
   `data/drivegraph-build-artifacts/` (~2.5GB): `node_osm_ids.npy` (graph node -> OSM node
   id), which lets new hotspots be snapped onto this graph later without a rebuild, and the
   per-piece road attributes used by `reweight_drive_graph.py`. It isn't needed at runtime,
   so don't copy it to the VPS.

4. **Copy to the VPS** and restart the app (it loads the graph once per process):

   ```bash
   rsync -av --delete data/drivegraph/ <vps>:/opt/fledgling/data/drivegraph/
   ssh <vps> 'cd /opt/fledgling && docker compose restart fledgling'
   ```

5. **Smoke test:** an in-region `/api/optimize` request with `center_lat`/`center_lon`/
   `max_driving_minutes` returns candidates; an out-of-region one returns 422.

## Rebuilding New Zealand

Small enough to build in one step on a laptop (~4 min, ~7GB RAM peak; the graph is ~50MB):

```bash
curl -LO https://download.geofabrik.de/australia-oceania/new-zealand-latest.osm.pbf
uv run --group graph-build python scripts/build_drive_graph.py --with-locations \
  --model scripts/drive_models/new-zealand.json \
  new-zealand-latest.osm.pbf data/combined.duckdb data/drivegraph-nz
rsync -av --delete data/drivegraph-nz/ <vps>:/opt/fledgling/data/drivegraph-nz/
ssh <vps> 'cd /opt/fledgling && docker compose restart fledgling'
```

NZ has its own speed model (`scripts/drive_models/new-zealand.json`), calibrated on 120 NZ
routes: posted limits x0.81-0.84 on state highways and main roads (they're winding and
mostly single-lane). The North America model ran ~6% fast there; the NZ model is within ~5%
on trips of 90+ minutes, ~8% at 45 minutes and ~13% at 20 (held-out error 10.3% -> 8.1%).
~2,970 of NZ's ~3,220 mainland and Chatham hotspots get a road position; the rest are on
offshore islands or tramping tracks.

To add another region: build its graph into `data/drivegraph-<region>/` (with
`calibrate_drive_speeds.py sample --country ...` and `fit` for its own model if the North
America one doesn't fit, saved under `scripts/drive_models/`) and add a `DriveRegion` with
non-overlapping bounding boxes to `DRIVE_REGIONS`.

## Rebuilding for local development

Any regional extract works; small ones can skip osmium-tool:

```bash
uv run --group graph-build python scripts/build_drive_graph.py --with-locations \
  vermont-latest.osm.pbf data/combined.duckdb data/drivegraph
```
