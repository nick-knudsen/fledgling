# Drive-time graph

How driving-time search works, and how to rebuild its data. Replaces the earlier
self-hosted OSRM setup, which needed ~183GB of RAM to build and ~61GB of disk to serve
North America.

## How it works

The question the app asks is narrow: *which hotspots are within N minutes' drive of this
point?* That's a single-source search with a time limit, so instead of a routing server
answering many point-to-point queries, the app runs one Dijkstra search over a road graph
and stops at the limit.

- **Graph** (`data/drivegraph/`): every drivable OSM way, cut into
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

Approximates OSRM's car profile: per-highway-class default speeds; OSM `maxspeed` (where
tagged) x0.8; caps for gravel/dirt surfaces; `access=private/no/...` roads excluded;
one-ways respected; ferries use their `duration` tag plus a fixed 20-minute wait. All
constants are at the top of `scripts/build_drive_graph.py` and recorded in `meta.json`.

Not modelled: turn restrictions and turn/traffic-light delays (results run ~1 minute
optimistic versus OSRM on an hour's drive), traffic, ferry schedules.

Validated against OSRM on the same Vermont extract (1,146 hotspots, 4 origins, 30/60/120
min): hotspot sets agree apart from a handful within a minute of the limit; median
difference -0.1 to -1.1 min; ~1% of hotspots differ by more than 5 minutes, all far from a
road or on logging roads where the two snap to different roads.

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
   `data/drivegraph-build-artifacts/node_osm_ids.npy` (graph node -> OSM node id), which
   lets new hotspots be snapped onto this graph later without a rebuild. Keep it with the
   build's `roads-loc` pbf; it isn't needed at runtime, so don't copy it to the VPS.

4. **Copy to the VPS** and restart the app (it loads the graph once per process):

   ```bash
   rsync -av --delete data/drivegraph/ <vps>:/opt/fledgling/data/drivegraph/
   ssh <vps> 'cd /opt/fledgling && docker compose restart fledgling'
   ```

5. **Smoke test:** an in-region `/api/optimize` request with `center_lat`/`center_lon`/
   `max_driving_minutes` returns candidates; an out-of-region one returns 422.

## Rebuilding for local development

Any regional extract works; small ones can skip osmium-tool:

```bash
uv run --group graph-build python scripts/build_drive_graph.py --with-locations \
  vermont-latest.osm.pbf data/combined.duckdb data/drivegraph
```
