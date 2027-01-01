# Pipeline stages

`ebird_pipeline.py` runs these stages in order. Each one resumes, and the ones after the
observation pass are cheap to rerun on their own.

| stage | reads | writes | rerun alone |
|---|---|---|---|
| 1. Split | the world EBD file | `data/raw/split/` Parquet by country | delete the split |
| 2. Synthetic hotspots | the split, personal locations only | `data/synthetic/` | delete `data/synthetic/` and the staging DB |
| 3. Observations | each country (or state, or batch of counties) of the split | `data/combined_staging.duckdb`, counts in `data/combined_staging_counts/` | (the long pass) |
| 4. Finalize | staging | `data/combined_new.duckdb` | `--finalize-only` |
| 5. Small stages | the `hotspots` and region tables, `subnational1.csv`, `region_data/major_regions.csv` | inferred counties, `regions`, `major_regions`, `major_region_members`, major-region frequency rows | `--hotspots-only [DB]`, seconds |

Stage 5 runs inside finalize too. It reads no observations, so county fixes or major regions
apply with `--hotspots-only` without touching observations. It writes to the database it's given, so run it
on `combined_new.duckdb` before the swap, or stop the app first if you point it at the live one.

## What the split keeps

Complete checklists only, at every locality type (hotspots and personal locations), with:
species, exotic code, region codes and names, locality id, name, type and position, date,
observer, checklist and group ids, and protocol. The largest countries (`LARGE_COUNTRIES`: US,
Canada, Australia, Britain, India, Spain) are written by state (`country_code=US/state_code=US-VT/`),
so a state can be processed from its own files. An older split lacks some of these, and resuming from one stops with instructions to redo it.

## Large regions

A state or country over `--max-region-rows` is processed in batches of whole counties, each up to
that many rows, read straight from its files in the split: nothing is written out by county first. A
batch that fails is tried again in halves, down to single counties. The finished counties are recorded
in staging, so a run that stops partway resumes with the rest, also if `--max-region-rows` changed.

Each region's (or batch's) counts go to a Parquet file of their own in `data/combined_staging_counts/`,
which the staging database lists and finalize reads. Kept in the staging database, they made every
region slower to save than the last one. Keep the two together; the folder alone is of no use.

## Regions side by side

Stage 3 first takes the small regions, those with at most a quarter of `--max-region-rows`, four at
a time (`--parallel-regions`, fewer on a machine with under 8 cores). Each gets an equal share of
`--memory` and the cores. One that fails is tried again on its own with all the memory, as the
larger regions are. Log lines from these start with the region's code.

## Which checklists count

Only complete checklists (eBird's "all species reported") of four protocols count: Traveling,
Stationary, eBird Pelagic Protocol and Nocturnal Flight Call Count (`KEPT_PROTOCOLS`, Nick, Dec
30). Completeness is filtered when the raw EBD is read, so the split holds complete lists only. The
protocol is filtered where each region's observations are read and where personal locations are
collected for synthetic hotspots, so an existing split stays usable. The rule applies to
`detection_counts`, the region tables and clustering.

`hotspot_checklists` is the exception: it counts incomplete checklists of those protocols too
(Nick, Dec 30), with a `complete` column to tell them apart. It's built from eBird's sampling event
file, not the observations, so it needs no incomplete rows in the split. See
[Hotspot insight data](#hotspot-insight-data).

## Recent years

Every count table holds each count for all years and for only the latest 10 and 5 years. The
windows end at the release's year: with relOct-2026, "5 years" is 2022 to 2026. The API's
`recent_years` (5 or 10) picks the window.

- `detection_counts` keeps one row per hotspot, day and species, with a `(k, n)` pair of columns per
  window: `k, n` for all years (the columns older databases have too), `k_10y, n_10y` and
  `k_5y, n_5y`. A recent pair is 0 where that window has no checklist on the day or no detection, so
  `k_10y > 0` picks the rows the 10-year window has. Every recent row is also an all-years row (its
  checklists are a subset), so storing the windows side by side keeps one row per key instead of up
  to three (Nick, Dec 30). Zeros rather than NULLs: they compress just as well, and the Wilson bound
  needs no NULL handling.

The alternative was per-period rows (e.g. 5-year bins) summed at query time. It allows any span,
but every all-years query would then sum several rows per hotspot, species and day. Windows keep
the default query as fast as today and offer exactly the two spans planned.

The hotspot vagrant filter (a species seen at a hotspot in 2 or fewer years is dropped) looks at
all years, so a species doesn't vanish from a recent window just for being rarer in it.

## Exotic species

`--exclude-exotic` drops observations with these eBird exotic codes everywhere (hotspot and
region tables): X escapee, P provisional, N naturalized. The default drops `X` only: escapees go,
naturalized species like House Sparrow stay, and provisional ones stay unless you pass
`--exclude-exotic X,P`. The code stays in the split, so the setting can change without a re-split.

## Synthetic hotspots

Stage 2 (`synthetic_hotspots.py`) clusters personal-location checklists into synthetic hotspots:

- One row per personal location (position, typed name, observers, checklists), clustered with
  HDBSCAN on straight-line distance, one county at a time, in a process pool (`--workers`).
- Tiles are counties, not a grid: the observation pass works in county-sized pieces at the finest,
  and a hotspot must live in one piece. So there is no overlap or stitching; a spot right on a
  county line is split, and each side stands or falls on its own.
- Coordinates are rounded to ~10 m first, so many pins on one spot count once. Clusters closer
  than 250 m are merged, locations over 1.5 km from a cluster's median are trimmed, and a cluster
  must have at least 10 pins, 10 distinct observers and a 90th-percentile radius of at most 1.5 km.
- A cluster is dropped if one observer logged more than half of its checklists
  (`--max-observer-share`): most of those are someone's home that a few others visited, and on
  Vermont they held three quarters of the synthetic checklists. Its locations go unused rather
  than to a real hotspot nearby, which one busy home would swamp. Only the observer's checklists
  without company count, so a guide who shares every checklist with guests doesn't get a lodge
  dropped; `--no-solo-observer-share` counts shared ones too. The 10 observers always include
  everyone on a shared checklist.
- Busy homes are left out first, of real hotspots too: a personal location with at least 200
  checklists (`--home-checklists`), over 90% of them one observer's, who was stationary for at
  least 80%. On Vermont a few such homes held nearly all the checklists of the hotspot next to
  them. Regular patches and walks have as few observers but are mostly travelling, so they stay.
- Name: the typed name at least 3 observers (and 40% of the cluster's) agree on, after
  normalizing ("Gore Road" = "Gore Rd."). Names that look like a home ("my yard", "Mom's house")
  or a street address are never used. Otherwise `--geocode-url`, a Nominatim-compatible
  `/reverse` endpoint, gives "road or park, town"; without one the name is "Unnamed spot (lat,
  lon)". The public Nominatim server doesn't allow bulk jobs, so a world build needs a
  self-hosted server or a paid provider.
- How many clusters each way: `clusters.parquet` keeps every cluster's best typed name
  (`top_name`) and how many observers typed it (`top_name_observers`), even when it falls short.
  The state EDA report and the test-run notebook count how many synthetic hotspots are named
  from typed names and how many would need Nominatim, under the current rule and under looser
  or stricter ones, with examples, without calling any geocoder.
- Real hotspots first: before clustering, each personal location within `--hotspot-km` (1 km) of the
  nearest real hotspot in its county joins it, on its own, with no minimum of pins or observers.
  Only the rest are clustered.
  - `--hotspot-density-pins N` (25) shrinks that distance where locations are dense: to the radius that
    would hold N at the density within 2.5 km, and at least 0.2 km. Every hotspot's locations stay
    nearer to it than to any other, so their areas never overlap.
  - `--hotspot-name-km` (off; it made hotspots overlap more on Vermont) also lets a location join a
    hotspot that far away when their names share a telling word: one that is in at most 1% of the
    county's names and used around one place. Town names and words like "park" fail that by
    themselves, so there is no list of places.
- Cleanup after clustering (`--cleanup-km`, 1 km): a clustered location leaves its cluster if a real
  hotspot is closer than the cluster's centre, however far that is. The centre moves as locations
  leave, so this repeats until none does. Those locations, and ones in no cluster or in one that is
  dropped, join their nearest real hotspot if it is within `--cleanup-km`, and otherwise go unused.
  Clusters are judged again on what they have left. Hotspots and locations are matched within a
  county, by the county eBird records for each.
- Overlap (`--overlap-rule`): `keep` (default) keeps every cluster separate; `discard` drops
  clusters within 1 km of a real hotspot in their county.
- A synthetic hotspot's `locality_id` is minus the smallest personal locality id in it: negative,
  never an eBird id, and mostly stable between builds. `hotspots.synthetic` is true for them, the
  API returns `synthetic` per hotspot, the result cards tag them "Unofficial", and the recent
  sightings lookup skips them (they aren't on eBird).

Memory: `--memory` (2 GB) is meant to hold the whole stage, workers included, however many locations
there are. Sightings are first cut down to one row per checklist, which DuckDB can spill to disk,
and each location's observer lists, which it can't, are built for 250,000 locations at a time.
Python then reads whole counties in batches of about 100,000 locations, and which location went
where is kept in the scratch database. DuckDB gets half of the limit, because it also uses memory it
doesn't count, and a fifth while the workers are clustering. The workers start before anything else,
because each keeps whatever memory the main process had then. Each one adds to the total, so use
fewer `--workers` if the machine is tight.

`data/synthetic/clusters.parquet` keeps every cluster with the numbers behind its outcome.

## Hotspot insight data

`hotspot_checklists` keeps one row per hotspot checklist (synthetic ones included): date, start
minute, duration, distance, protocol, party size and whether it was complete. Raw rows rather than
histogram counts, so the histogram bins can be chosen later without a rebuild. A group checklist
counts once, with its first member's effort. Stationary checklists, which eBird leaves without a
distance, get 0 km so the distance histogram includes them.

It's its own stage, after the regions and before finalize, reading eBird's sampling event file:
one row per checklist, complete or not, with no species. That file is a small fraction of the
observations file and is read once for the whole build, so the stage should be short next to the
regions. Only checklists of `KEPT_PROTOCOLS` count. A personal location counts where the synthetic
hotspot stage folded it into a hotspot (`synthetic/members.parquet`), and other personal locations
are left out, as in `detection_counts`. `effort_stage` in the staging database records which file
it was built from, so a re-run after a failed finalize skips it.

The run looks for the file in the raw folder, as `ebd_sampling_<release>.txt` (or `.txt.gz`, or
its tar, which it reads without extracting, like the world file, or extracts where the
`pipeline` group's isal isn't installed) for the world build, or `ebd_<release>_sampling.txt` for a test run.
eBird ships a state's sampling file with its observations file; for the world it's the separate
Sampling Event Data download. Without the file the run stops before any region work and says what
to download. `--no-effort` builds without it and leaves `hotspot_checklists` empty.

## Regions and major regions

`regions.py` builds `regions` (country, subnational1, subnational2, with name, parent, the first and
last year of data, and where the row came from) from the regions in the eBird data plus eBird's
`subnational1.csv` (kept at `data/subnational1.csv`, next to the served database), so every
country and state has a name even with no data. `/api/region-names` now reads it, falling back to
the CSV for an older database.

Major regions sit above countries but don't nest them (Lower 48 is part of one country, the ABA
Area spans three, and a state can be in both), so they get their own tables: `major_regions`
(code, name) and `major_region_members` (major code, member code, member level). A member is a
country or a state. They are defined in `region_data/major_regions.csv`, one row per region a
major region includes or excludes:

```
major_code,major_name,member_code,exclude
L48,Lower 48,US,false
L48,Lower 48,US-AK,true
L48,Lower 48,US-HI,true
ABA,ABA Area,US,false
ABA,ABA Area,CA,false
ABA,ABA Area,PM,false
```

The file also holds eBird's listing regions, as its glossary defines them (Dec 30, Nick): ABA Area
(with Midway), ABA Continental (no Hawaii), AOU Area, North America, South America, Europe, Asia,
Eurasia, Africa, Australasia, South Polar, Middle East and Western Palearctic. Our codes are
`ABA`, `ABAC`, `AOU`, `NAM`, `SAM`, `EUR`, `ASIA`, `EURASIA`, `AFR`, `AUSL`, `SPOLAR`, `MIDEAST`
and `WPAL`, since eBird's own ("na", "sa", "af") are two letters and clash with Namibia, Saudi
Arabia and Afghanistan. Where eBird splits a country, the rows name states: Russia east of the
Urals is Asia, Turkey west of the Bosporus and West Kazakhstan and Atyrau are Europe, Port Said and
the Sinai are Asia, the Canary Islands are Africa, Papua (`ID-IJ`) is Australasia and Maluku
(`ID-MA`) is both Australasia and Asia, as the glossary has it, and the Western Palearctic takes the
northern states of Mauritania, Mali, Niger, Chad (`TD-BET`) and Saudi Arabia. eBird has no code of
its own for Socotra, so all of Yemen is Asia. The glossary doesn't list the Western Palearctic's
states or which side Cyprus is on, so those rows are best guesses; the Middle East's 17 countries
were checked against eBird Explore (Nick, Dec 30). Every member code was checked against eBird's
`subnational1.csv` on Dec 30, and with that file loaded, members it doesn't list are logged.

An included region with an excluded part is replaced by its children, so Lower 48 becomes 49
states (DC included) and members never overlap. A country whose excluded parts have no known
subregions (no data and no `subnational1.csv`) is left out with a warning. Major codes can't look like eBird codes (two
letters, or a dash).

## Hotspots without a county

eBird leaves the county blank on some hotspots, mostly large ones that straddle counties. The
small stage fills it in from the 5 nearest hotspots in the same state that have a county, within
50 km (a vote, ties to the closest), and sets `county_inferred`. Anything with no neighbour that
close (far offshore, say) keeps no county. This uses data already in the pipeline and works the
same everywhere. County polygons would be exact at borders, but no permissively licensed
worldwide set uses eBird's county codes: US counties match by FIPS code (Census TIGER/Line,
public domain), and elsewhere they'd have to be matched by name.

## Data behind a number

For a settings panel line like "from 212 checklists": the exact number of checklists behind a
hotspot search is a count of `hotspot_checklists` rows in the date range and window. Detection
counts keep their rolling-window n as before.

## EDA on a state file

Before the world build, run `scripts/synthetic_hotspots_eda.py` on a state's EBD download (it
reads `.txt` or `.txt.gz` and converts it to Parquet once):

```bash
uv run --group pipeline python scripts/synthetic_hotspots_eda.py \
    data/raw/ebd_US-VT_relNov-2026.txt.gz --out data/eda/US-VT --check-name gore
```

Its `report.md` has the synthetic hotspot numbers (distance to the nearest hotspot,
what each overlap rule would do, names, the most-birded clusters, and any `--check
LAT,LON` or `--check-name` you ask for), hotspots eBird left without a county, the rows each recent-years window has for that state, and the file's columns (to spot an
access or locality-feature column in a new release). `clusters.geojson` puts the clusters on a map.

## Test runs on one state

`--data-dir` keeps a test run's split, staging database, synthetic stage, output database and log in
a folder of its own, so a state's file can run through the whole pipeline without touching the world
build:

```bash
STATE=US-VT
mkdir -p data/test-runs/$STATE/raw
ln -sf /path/to/ebd_${STATE}_relNov-2026.txt data/test-runs/$STATE/raw/ebd_relNov-2026.txt
ln -sf /path/to/ebd_${STATE}_relNov-2026_sampling.txt data/test-runs/$STATE/raw/ebd_relNov-2026_sampling.txt
time uv run --all-groups python ebird_pipeline.py --release relNov-2026 --data-dir data/test-runs/$STATE
```

Each country's split partition is deleted once it's processed, so a finished run leaves the split
empty. A rerun after clearing the staging database splits the observations file again, so keep it
(or its link) in `raw/`.

`subnational1.csv` still comes from `data/` when the run folder has none. The Marimo notebook
`notebooks/pipeline_test_runs.py` (`uv run --group eda marimo edit notebooks/pipeline_test_runs.py`)
reads every run under `data/test-runs/` (or the folder, of runs or of one run, given with `-- --root DIR`): timing and warnings from the log, table sizes, hotspots
with an inferred county, synthetic hotspots, regions, window sizes, effort and the EDA report. It writes `data/test-runs/summary.md` to share.
