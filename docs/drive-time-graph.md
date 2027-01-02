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
  graph isn't installed gets a 503. Each region loads lazily on its first search. A planet
  graph in `data/drivegraph-world/` (`WORLD_REGION`), once installed, serves every search
  and the regional graphs are ignored.
- **Graph**: every drivable OSM way, cut into
  intersection-to-intersection edges weighted by travel seconds. Stored as CSR numpy
  arrays (`indptr`, `indices`, `weights`) and memory-mapped, so a query only pages in the
  region it explores. Nodes are stored in Morton (Z-order) so that region is mostly
  contiguous on disk.
- **Hotspot access points** (`hotspots.npz`): computed at build time, up to 20km away in
  a straight line. Each hotspot gets its nearest point *along* a public road (the edge it's
  on plus travel time from each end) and its nearest ferry terminal. A search counts a
  hotspot by the travel time to its access point; the API also returns the remaining
  straight-line distance (shown on the result card from 1km, e.g. "1h 20m drive · 6 km from
  nearest road") and whether the route crossed a ferry. Hotspots added after the last build
  fall back to the nearest intersection at runtime (rebuild to refresh).
- **Ferries and islands**: a passenger ferry (tagged no cars, or `foot=yes` with no vehicle
  allowed) ends the drive - it leads to a landing node whose only way on is another
  passenger ferry, so a search can reach the island (or hop on to the next one, or
  continue a route OSM splits at a junction in the water) but not drive its roads.
  Untagged ferries count as car ferries, as in OSRM.
  Ferries that start at a pier off the road network get a walking link (5km/h) from the
  nearest road within 2km. A hotspot uses its ferry terminal instead of its road when the
  terminal is nearer *and* on another landmass (connected by road only via a ferry) - so a
  roadless island's hotspots aren't attached to a road across the water - and falls back
  to a passenger landing within 5km of its road when that road can't be reached (a
  car-free island's own roads, seen from the mainland). Known limit: with no water data, an
  island hotspot whose own terminal is further away than a mainland shore road attaches to
  that road (the distance on the card shows it).
- **Query** (`drive_time.py`): snap the origin to the nearest intersection (uniform grid
  index), run a numba Dijkstra bounded by the time limit, read off times at hotspot
  positions. Cost scales with the road area reachable in the time limit, not with how many
  hotspots there are. Each search's working array is a fresh `np.zeros` sized to the graph,
  but the OS only backs the pages the search writes and frees them afterwards, so memory
  follows the area searched rather than graph size, and nothing is held between searches.
  Thanks to the Morton node order the pages written are dense: in North America, ~10MB for
  a 2-hour search from Midtown Manhattan and ~46MB at 8 hours (the old whole-graph array
  was 252MB, held for the life of the process).

### Shortcuts

A long search over every road is slow: New York to Los Angeles reaches 50 of North America's
63 million nodes. `scripts/prepare_shortcuts.py` works out shortcuts ahead of time (the idea of
contraction hierarchies, as in OSRM), into `shortcuts/` inside the graph's folder:

- Round by round, it takes out the nodes that matter least and links their neighbours directly
  wherever the quickest way went through them, until about 1% are left: the *core*.
- A search climbs from its start to the core (a few hundred nodes), searches the core, and works
  out times at the nodes hotspots are on from the nodes above them. An along-route search does
  this both ways at once. See `road_shortcuts.py`.
- Times are the same as a search over every road, apart from rounding (within 0.14s of exact at
  48 hours, where a plain search is up to 0.5s off).
- `done.json` ties them to one build of the graph. Without shortcuts, or with ones from another
  build, the app logs a warning and searches every road, as described below and above.
- Drive times between stops near each other still search the roads themselves, so the graph's
  other files are all still needed.

`build_drive_graph.py` and `reweight_drive_graph.py` prepare them as their last step
(`--no-shortcuts` leaves that out of a build). For a graph built before, run it on its own; no
rebuild needed. North America takes about 4 minutes, 3GB of memory and 8GB of free disk, 3GB of it
for the result:

```bash
uv run python scripts/prepare_shortcuts.py data/drivegraph
```

### Along-route search

Birding along a route (`/api/route-plan`) needs each hotspot's *detour*: t(origin -> hotspot)
\+ t(hotspot -> destination) - t(origin -> destination). `DriveTimeGraph.route_detours` gets the
direct time with an A* search, then runs one search out from the origin and one back from the
destination over the reversed graph (`rev_*.npy`, so one-ways count both ways), each limited to
the direct time plus the budget. Both are *aimed* at the other end: straight-line distance at
`GOAL_SPEED_KMH` (150 km/h, above any edge's speed) is a lower bound on the time still to go, so
nodes that can't be on a route within the limit are skipped and the search covers an ellipse
around the route instead of a disc. Every node it keeps still gets its exact time. A hotspot
reached by its ferry landing in either direction uses the landing both ways. Ferries are reported
both ways (`rev_edge_ferry.npy`; graphs built before it report none on the way back) and on the
direct drive. A passenger ferry carries no car, so in the graph its landing is a dead end: a stop
reached only that way is priced as a round trip on foot from the road terminal where the car is
parked (found by walking back over the edges into the landing), both crossings and both boarding
waits included. Ferry schedules aren't known. `DriveTimeGraph.hotspot_times` gives drive times
from or to one hotspot, which the planner uses for stops near each other. On a synthetic road grid at
North America's average density (12M nodes, 1,800 x 2,400 km), a 7.6-hour route takes ~1.5s at
a 30-minute budget and ~2.3s at 2 hours, each aimed search ~3x faster than an unaimed one.
`scripts/time_route_plan.py` times it on a real graph and database.

### Speed model

Per-highway-class default speeds where a road has no `maxspeed` tag, and the posted limit
times a per-class factor where it does (motorway 0.97, trunk 0.93, primary/secondary/tertiary
0.87, everything else 0.73); caps for gravel/dirt surfaces; `access=private/no/...` roads
excluded; one-ways respected; ferries use their `duration` tag (capped at the time a 3km/h
crossing would take: ~2% of tagged ferries imply less, e.g. 1800 minutes for 20km), or
without one the model's
`ferry_kmh` (15km/h by default for car and passenger ferries, a provisional value from
tagged North American and Oceanian ferries; reweightable like road speeds), plus a fixed
20-minute wait on boarding from the road network (a route made of several ferry segments
pays it once; changing ferries at a pier with roads pays it again).
All constants are at the top of `scripts/build_drive_graph.py` and recorded in `meta.json`.

Not modelled: turn restrictions, turn delays, traffic, ferry schedules.

### Delays

A model's optional `"delays"` adds seconds for what slows drivers down along a road. The default
model has none yet: its speeds were fitted without them, so they already hold the average delay,
and adding delays means raising the speeds to match.

```json
{"delays": {"signal": 8, "stop": 6, "yield": 2, "crossing": 1, "curves": 1.0}}
```

- **Controls** are traffic lights, stop signs, give way signs and mini roundabouts (`yield`), and
  marked crossings. One at a junction counts half on each road that meets there, and one that faces
  one direction of a two-way road counts half each way, so driving through costs it once on average.
- **Bends**: the builder works out the speed each bend can be driven at (2.5 m/s2 sideways) and
  records the share of each piece in four speed bands. `curves` is how much of the time lost counts.
- **Built-up areas**: road junctions per km2 around each piece (`piece_density.npy`). Recorded for
  speeds that differ between town and country; nothing uses it yet.

All of it is in the build artifacts (about 10 bytes per road piece), not the graph: the live
server's files are the same size. `reweight_drive_graph.py` can add or change delays without the
map. A graph built before this was recorded has to be rebuilt first.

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

### Per-country speeds

A model can vary by country: `"groups"` holds named overrides of `speeds_kmh` /
`maxspeed_factor` / `ferry_kmh`, and `"country_groups"` maps ISO 3166-1 alpha-2 codes to a group;
unlisted countries use the base model (`scripts/drive_models/world.json`). The builder then
needs `--countries` - Natural Earth's public-domain admin-0 GeoJSON
(`scripts/country_grid.py` has the URL) - which it rasterises to a 0.05° country grid
(cached beside the file). Each way takes its first node's country; roads within ~15km
offshore of a coast still count. The country of every piece is saved in the build
artifacts, so reweighting handles groups too. Calibrate one group at a time:

```bash
calibrate_drive_speeds.py sample <graph> pairs-de.json --country DE --country AT --n 150
calibrate_drive_speeds.py fit <graph> pairs-de.json --group central_europe
```

`fit --group` prints only that group's overrides; merge them into `world.json`'s `groups`
and add its countries to `country_groups`.

## Rebuilding the world

Needs a rented machine (the builder peaks at an estimated 50-65GB of RAM for the planet);
`scripts/planet_build.sh` does everything on it. Plan: `docs/world-graph-plan.md`.

1. **Export the hotspots** (on the laptop, after the eBird pipeline has refreshed them) -
   the build needs only this table, not the 21GB database:

   ```bash
   uv run python -c "import duckdb; c = duckdb.connect('hotspots.duckdb'); \
     c.execute(\"ATTACH 'data/combined.duckdb' AS s (READ_ONLY); CREATE TABLE hotspots AS \
     SELECT locality_id, latitude, longitude, country, state_code, total_checklists \
     FROM s.hotspots\")"
   ```

2. **Rent a server** in the VPS's location (Hetzner Ashburn) so the copy to the VPS is fast:
   dedicated vCPU, 128GB RAM (64GB minimum), >= 350GB disk, Ubuntu 24.04, your SSH key.

3. **Run the build** in tmux (re-runnable; each step skips itself once done):

   ```bash
   scp hotspots.duckdb root@<build>:
   ssh root@<build>
   tmux new -s build
   git clone https://github.com/nick-knudsen/fledgling && cd fledgling && mv ~/hotspots.duckdb .
   scripts/planet_build.sh
   ```

   Do a dry run with Europe first (`SOURCE_URL=https://download.geofabrik.de/europe-latest.osm.pbf
   OUT_NAME=drivegraph-europe`) to check memory and time at a third of the size.

4. **Copy** the graph to the VPS from the build server (`ssh -A` to the build server lets it
   use your key), and the build artifacts somewhere durable (needed to reweight later):

   ```bash
   rsync -av --delete /build/drivegraph-world/ root@<vps>:/opt/fledgling/data/drivegraph-world/
   ssh root@<vps> 'chown -R deploy:deploy /opt/fledgling/data/drivegraph-world && \
     cd /opt/fledgling && docker compose restart fledgling'
   ```

   The app serves every search from `data/drivegraph-world/` as soon as it exists (see
   `WORLD_REGION` in `api.py`); the regional graphs become unused and can be deleted once
   it's checked.

5. **Delete the server.**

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
