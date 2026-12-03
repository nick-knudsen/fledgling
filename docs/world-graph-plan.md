# World drive-time graph: implementation plan

Status: phases 0-2 implemented and tested on the Australia/Oceania extract; phase 3 (the
rented-machine build) is next, after the hotspot refresh (2026-12-01). Today driving-time search covers North America and New
Zealand, one graph per region (`DRIVE_REGIONS` in `api.py`, see `drive-time-graph.md`).
This plan replaces those graphs with a single planet graph, so every hotspot in the
database can be searched by driving time.

## Why one graph and not more regions

Adding continents as separate regions works where they are separated by sea: the Americas,
Oceania, and Africa apart from Sinai. It breaks where continents are joined by road. A
search can't cross from one graph into another, so an 8-hour search from eastern Turkey or
from Israel would stop at an arbitrary line. Bounding boxes also can't draw that line
cleanly. A single graph removes the problem, and it costs nothing at query time:

- **Search cost** depends on the road area reachable in the time limit, not on the size of
  the graph.
- **Graph files** are memory-mapped, so only the region a search explores is read from disk.
- **Per-search memory** follows the area searched, after the lazy-allocation change on
  `feature/lazy-search-memory`. North America measurements: ~10MB for a 2-hour search
  from Midtown Manhattan and ~46MB at 8 hours. Before that change, every graph held a
  working array sized to the whole graph for the life of the process: 252MB for North
  America, and it would have been ~1GB for the planet. That change is a prerequisite.

## Expected size (estimates - firm them up with a continent build first)

| | North America (measured) | Planet (estimate) |
|---|---|---|
| OSM extract | ~19GB | ~85-90GB |
| Drivable ways | 39M | 150-180M |
| Graph nodes / directed edges | 63M / 148M | 250-300M / 600-750M |
| Graph on disk (incl. reversed graph) | 4.0GB | 15-20GB |
| Build artifacts (for reweighting) | 2.5GB | 10-12GB |
| Builder peak RAM | 12.9GB | 40-50GB |

The table scales North America by its share of OSM, adjusted down because US roads are
unusually dense (they come from the TIGER import). Builder RAM is ~3.4GB fixed (the
node-id bitmaps) plus ~100-150 bytes per graph node: North America 12.9GB for 63M nodes,
Australia/Oceania 3.75GB for 3.6M. Existing limits are fine at planet scale:

- **Node indices** are int32, good to 2.1B.
- **Edge offsets** are int64.
- **Morton keys** quantise lat/lon globally.
- **Pass 1 bitmaps** (`seen`, `multi`) are indexed by OSM node id, so they are already
  planet-sized for any extract (~1.7GB each).
- **Snap grid** at 0.05° grows to ~26M cells; `snap_cell_start` is ~200MB as int64
  (~100MB as int32), memory-mapped.

## Phases

### 0. Lazy per-search memory (done, on `feature/lazy-search-memory`)

`bounded_dijkstra` takes a zero-initialised array and stores `time + 1`, with 0 meaning
not reached. `reachable()` allocates a fresh `np.zeros` per search. The OS backs only the
pages the search writes, and returns them when the array is freed. Results are identical,
and searches are as fast or slightly faster because there's no reset loop.

### 1. Country-aware speed model (done)

Speeds need to vary by country rather than by graph: the North America and NZ fits already
differ (posted-limit factor 0.97 vs 0.84 on motorways). Germany, Albania, India and
Indonesia will differ more.

- **Country per road piece.** Rasterise a public-domain admin-0 boundary set (Natural
  Earth 1:10m) to a ~0.02° grid of country codes, and look up each piece's midpoint during
  pass 3. Save it as `piece_country.npy` (uint16) in the build artifacts. Pieces at
  borders may get the neighbouring country, which is harmless for speeds.
- **Model format.** Keep today's model as the global default, and add optional per-group
  overrides with a mapping from country to group:

  ```json
  {"speeds_kmh": {...}, "maxspeed_factor": {...}, "surface_caps_kmh": {...},
   "country_groups": {"NZ": "nz", "US": "na", "CA": "na", "DE": "w_europe", ...},
   "groups": {"nz": {"speeds_kmh": {...}, "maxspeed_factor": {...}}, ...}}
  ```
- **Code changes.** `piece_speeds`, `reweight_drive_graph.py` and the builder's pass 1/2
  speed calculation take the country into account. The builder needs a way's country in
  pass 1, which the raster lookup on its first node gives cheaply. The calibration
  script's `fit` fits one group at a time, with ridge toward the global default.
  `scripts/drive_models/new-zealand.json` becomes the `nz` group.
- **Housekeeping.**
  - Store `snap_cell_start` as int32.
  - Check that ferries with `motor_vehicle=no` / `motorcar=no` (foot ferries) are
    excluded. They matter much more outside North America.
- **Testing.**
  - Unit tests: country lookup, group overrides, and that reweighting with a group model
    equals building with it.
  - End to end: the `australia-oceania` extract (1.6GB) built on the laptop in 6.5 min at
    3.75GB peak - 3.6M nodes, 256MB graph, roads tagged AU/NZ/PG/FJ/NC/... correctly, and
    NZ built with `world.json` matches the NZ-only build on 100% of edges. Spot checks:
    Brisbane -> Gold Coast 56 min, Melbourne -> Phillip Island 100 min, Sydney ->
    Katoomba 81 min (Google ~90; Australia isn't calibrated yet).

### 2. World graph in the app (done)

- Implemented as `WORLD_REGION` (`data/drivegraph-world/`): when that graph is installed
  it serves every search, otherwise the regional graphs do - so the code can ship first.
  (Originally: `DRIVE_REGIONS` collapses to one entry.) The 422 ("not supported here") becomes rare. An origin more than 10km from
  any road already returns no candidates. Keep the region mechanism in place: it costs
  nothing, and it allows a fallback.
- Check startup: hotspot positions for all ~335k hotspots are read from `hotspots.npz`
  (fast). Measure the first-search latency per continent.
- Review the UI copy that assumes North America.
- **Antimeridian.** Grid snapping doesn't wrap at ±180°. Fiji, Chukotka and the western
  Aleutians would only miss nodes across the line within 10km of it. Leave this unless it
  shows up.

### 3. Planet build on a rented machine

Rent a Hetzner dedicated-vCPU cloud server in Ashburn (same location as the VPS, so the
copy to the VPS is fast): 64GB RAM minimum, 128GB safer. `scripts/planet_build.sh` runs
every step on it; the runbook is in `drive-time-graph.md` ("Rebuilding the world"). A CCX43/CCX53-class machine is
roughly €0.30-0.60/hour, and it needs about 300GB of disk:

| Item | Disk |
|---|---|
| Planet file | 85-90GB |
| Roads-only file | ~25GB |
| Roads with locations | ~30GB |
| osmium node-location index (planet node ids x 8 bytes) | ~110GB, sparse |
| Graph + artifacts + temporary files | ~30GB |

Steps, following the North America runbook in `drive-time-graph.md`:

1. Download the planet file from a planet.openstreetmap.org mirror (~1-2h) and verify its
   checksum.
2. Run `osmium tags-filter` to keep roads and ferries (~45 min).
3. Run `osmium add-locations-to-ways` (~2-4h).
4. Run `build_drive_graph.py` (~4-6h).
5. Rsync the graph directly to the VPS (15-20GB within the same datacentre). Bring the
   build artifacts back to the laptop or a Hetzner Storage Box: they're needed for future
   reweighting.
6. Delete the server.

Expect ~10-12 hours of machine time end to end, and about €5-10. Do a dry run with the
Europe extract (the largest continent, ~30GB) on the same machine first. It firms up the
size and RAM estimates in a third of the time.

Optional, only if renting becomes a nuisance: make the builder's pass 2 accumulate pieces
in disk-backed arrays (`np.memmap`) so it fits a 32GB machine. This isn't needed for an
occasional rebuild.

### 4. Per-country-group calibration

- **Groups.** About 15-25, for example: North America, NZ, Australia, UK/Ireland,
  western/central Europe, Nordics, southern Europe, eastern Europe, Russia/Central Asia,
  Turkey/Middle East, India/South Asia, Southeast Asia, Japan, Latin America (2-3 groups),
  and Africa (2-3 groups).
- **Sampling.** Draw 100-150 routes per group with `calibrate_drive_speeds.py sample
  --country ...`, for 2,000-3,000 routes in total. Check current Routes API pricing first;
  this was within the free monthly allowance at the time of the NA and NZ runs.
- **Gaps.** Google gives no driving directions in South Korea and has poor data in China.
  Those countries use the nearest similar group's model.
- **Fitting.** Fit each group, reweight the world graph (minutes; no rebuild), spot-check,
  and copy the result into the model file.

### 5. Deploy and cut over

- The VPS has ~36GB free. The world graph (15-20GB) fits beside the NA and NZ graphs
  during the switch.
- Deploy the app change with the world graph present. Then smoke-test one origin per
  continent, plus the region edges that motivated this: Istanbul, Sinai, Panama,
  Vladivostok.
- After a few days, remove `data/drivegraph/` and `data/drivegraph-nz/`.

## Open questions

- **Google terms.** The Maps Platform terms restrict using Google content to create or
  improve other mapping datasets. Calibrating our speed model against Google times may
  fall under that. This already applies to the NA and NZ calibrations. Review it before
  scaling to ~3,000 routes. The alternatives are weaker: OSRM or Valhalla times are models
  themselves, and published average-speed studies are coarse.
- **Refresh cadence.** Hotspots added after a build fall back to the nearest junction, so
  a rebuild every 6-12 months is probably enough. Each rebuild is ~€10 of machine time
  plus a day of attention.
- **Ferry model.** Long or scheduled ferries (Greece, Indonesia, the Philippines,
  Tasmania) get only a fixed 20-minute wait plus their `duration` tag. Should timetabled
  ferries count at all for birding trips?
- **Reversed graph.** It roughly doubles the graph size, and only the planned along-route
  search uses it. Keep it, or build it only when that feature lands?

## Rough effort

| Phase | Work |
|---|---|
| 0. Lazy search memory | done |
| 1. Country-aware model + australia-oceania test build | 1-2 sessions |
| 2. World region in the app | < 1 session |
| 3. Europe dry run + planet build | 2 sessions spread over a day of machine time |
| 4. Calibration | 1-2 sessions |
| 5. Deploy | < 1 session (you run the server steps) |
