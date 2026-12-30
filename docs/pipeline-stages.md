# Pipeline stages

`ebird_pipeline.py` runs these stages in order. Each one resumes, and the ones after the
observation pass are cheap to rerun on their own.

| stage | reads | writes | rerun alone |
|---|---|---|---|
| 1. Split | the world EBD file | `data/raw/split/` Parquet by country | delete the split |
| 2. Synthetic hotspots | the split, personal locations only | `data/synthetic/` | delete `data/synthetic/` and the staging DB |
| 3. Observations | each country (or state, or county) of the split | `data/combined_staging.duckdb` | (the long pass) |
| 4. Finalize | staging | `data/combined_new.duckdb` | `--finalize-only` |
| 5. Small stages | the `hotspots` and region tables, `subnational1.csv`, `region_data/major_regions.csv` | hotspot flags, inferred counties, `regions`, `major_regions`, `major_region_members`, major-region frequency rows | `--hotspots-only [DB]`, seconds |

Stage 5 runs inside finalize too. It reads no observations, so new flag patterns, county fixes or
major regions apply with `--hotspots-only` without touching observations. It writes to the database it's given, so run it
on `combined_new.duckdb` before the swap, or stop the app first if you point it at the live one.

## What the split keeps

Complete checklists only, at every locality type (hotspots and personal locations), with:
species, exotic code, region codes and names, locality id, name, type and position, date, start
time, observer, checklist and group ids, protocol, duration, distance and party size. An older
split lacks some of these, and resuming from one stops with instructions to redo it.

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
- The region tables (`region_checklists`, `region_detections`, `region_years`,
  `region_species_years`) keep one row per window in a `window_years` column (0, 10 or 5). They are
  small, and Birdbrain's endpoint reads one window at a time.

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
  HDBSCAN on haversine distance, one county at a time, in a process pool (`--workers`).
- Tiles are counties, not a grid: the observation pass works in county-sized pieces at the finest,
  and a hotspot must live in one piece. So there is no overlap or stitching; a spot right on a
  county line is split, and each side stands or falls on its own.
- Coordinates are rounded to ~10 m first, so many pins on one spot count once. Clusters closer
  than 250 m are merged, locations over 1.5 km from a cluster's median are trimmed, and a cluster
  must have at least 5 distinct observers and a 90th-percentile radius of at most 1.5 km.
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
- Overlap (`--overlap-rule`): each cluster is compared with the nearest real hotspot in its county
  (distance, and Jaccard similarity of their species lists). `keep` (default for now) keeps every
  cluster separate; `merge` folds a cluster within 1 km whose Jaccard is at least 0.5 into that
  hotspot; `discard` drops clusters within 1 km. Open until the EDA.
- A synthetic hotspot's `locality_id` is minus the smallest personal locality id in it: negative,
  never an eBird id, and mostly stable between builds. `hotspots.synthetic` is true for them, the
  API returns `synthetic` per hotspot, the result cards tag them "Unofficial", and the recent
  sightings lookup skips them (they aren't on eBird).

`data/synthetic/clusters.parquet` keeps every cluster with the numbers behind its outcome.

## Years present (vagrant cutoff)

`region_years` (`years_with_data`) and `region_species_years` (`years_present`) count, per region and
window, the distinct years with any checklist and the distinct years each species was reported. A
species reported in only a year or two of the window is likely a vagrant; the cutoff is still open
and gets chosen from the Vermont and Massachusetts test runs (the Vagrant cutoff section of
`notebooks/pipeline_test_runs.py`). Unlike the hotspot tables, nothing is dropped here, so the
cutoff can be applied and changed later without a rebuild.

Both tables keep a `year_mask` too: bit i is set when there's data in the release year minus i.
Partial rows from a country processed in pieces, and the rows of major regions, combine with a
bitwise OR, so the counts stay exact. The mask holds 64 years, so for the all-years window the
count covers the latest 64.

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
its tar, which it extracts) for the world build, or `ebd_<release>_sampling.txt` for a test run.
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
letters, or a dash). Each major region also gets rows in `region_checklists` and
`region_detections`, keyed by its code: the sums of its members' rows, which is exact because a
checklist is in exactly one country and state, so they can be queried like any other region.

## Hotspots without a county

eBird leaves the county blank on some hotspots, mostly large ones that straddle counties. The
small stage fills it in from the 5 nearest hotspots in the same state that have a county, within
50 km (a vote, ties to the closest), and sets `county_inferred`. Anything with no neighbour that
close (far offshore, say) keeps no county. This uses data already in the pipeline and works the
same everywhere. County polygons would be exact at borders, but no permissively licensed
worldwide set uses eBird's county codes: US counties match by FIPS code (Census TIGER/Line,
public domain), and elsewhere they'd have to be matched by name.

## Data behind a number

For the settings panel line "from 212 checklists, 2015 to 2025": `hotspots` and `regions` carry
`first_year` and `last_year`; the exact number of checklists behind a hotspot search is a count of
`hotspot_checklists` rows in the date range and window; for a region it's the sum of
`region_checklists.n` over the weeks (weeks don't overlap, so the sum is exact). Detection counts
keep their rolling-window n as before.

## Hotspot flags

`restricted_access`, `stakeout` and `general_area` are matched case-insensitively against hotspot
names. Patterns are in `frequency_data_pipeline.py` (`RESTRICTED_ACCESS_PATTERNS`,
`STAKEOUT_PATTERNS`, `GENERAL_AREA_PATTERNS`): things like "restricted access", "limited access",
"private property", "by permission", "permit required", "closed to the public", "no trespassing";
"stakeout" or "stake-out"; and "general area" or "please use more specific hotspots". The flags
are data only: nothing filters on them yet (each is meant for an advanced setting).

The patterns are English for now. Names in other languages say the same things ("acceso
restringido"), so before they're settled, run the name EDA on the world database:

```bash
uv run python scripts/hotspot_access_names_eda.py data/combined.duckdb --out data/eda/hotspot-names
```

It lists every bracketed tag in hotspot names by how many hotspots and countries use it, phrases
around access-like, general-area and stakeout words from lists in many languages and scripts, and
what the current patterns already catch, for all three flags. It also takes an EBD file or the other EDA's observations.parquet.

## EDA on a state file

Before the world build, run `scripts/synthetic_hotspots_eda.py` on a state's EBD download (it
reads `.txt` or `.txt.gz` and converts it to Parquet once):

```bash
uv run --group pipeline python scripts/synthetic_hotspots_eda.py \
    data/raw/ebd_US-VT_relNov-2026.txt.gz --out data/eda/US-VT --check-name gore
```

Its `report.md` has the synthetic hotspot numbers (distance to the nearest hotspot, Jaccard by
distance, what each overlap rule would do, names, the most-birded clusters, and any `--check
LAT,LON` or `--check-name` you ask for), every name each hotspot flag matches plus near misses to
check, the rows the recent-years windows add for that state, and the file's columns (to spot an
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

`subnational1.csv` still comes from `data/` when the run folder has none. The Marimo notebook
`notebooks/pipeline_test_runs.py` (`uv run --group eda marimo edit notebooks/pipeline_test_runs.py`)
reads every run under `data/test-runs/`: timing and warnings from the log, table sizes, hotspot
flags, synthetic hotspots, regions, window sizes, effort, the EDA report, and a bar chart for any
species and region to check against eBird's. It writes `data/test-runs/summary.md` to share.
