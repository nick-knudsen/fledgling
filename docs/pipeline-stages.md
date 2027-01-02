# Pipeline stages

`ebird_pipeline.py` runs these stages in order. Each one resumes, and the ones after the
observation pass are cheap to rerun on their own.

| stage | reads | writes | rerun alone |
|---|---|---|---|
| 1. Split | the world EBD file | `data/raw/split/` Parquet by country | delete the split |
| 2. Synthetic hotspots | the split, personal locations only | `data/synthetic/` | delete `data/synthetic/` and the staging DB |
| 3. Observations | each country (or state, or batch of counties) of the split | `data/combined_staging.duckdb`, counts in `data/combined_staging_counts/` | (the long pass) |
| 4. Finalize | staging | `data/combined_new.duckdb` | `--finalize-only` |
| 5. Small stages | the `hotspots` and region tables, `subnational1.csv`, `region_data/major_regions.csv` | hotspot flags, inferred counties, `regions`, `major_regions`, `major_region_members` | `--hotspots-only [DB]`, seconds |

Stage 5 runs inside finalize too. It reads no observations, so new flag patterns, county fixes or major regions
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
`detection_counts` and clustering.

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

`--exclude-exotic` drops observations with these eBird exotic codes: X escapee, P provisional, N naturalized. The default drops `X` only: escapees go,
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
- Name: the typed name the most observers agree on, at least 3, after normalizing ("Gore Road" =
  "Gore Rd."). House numbers, postcodes and eBird's region codes are dropped first, so "483 Gore
  Rd, Highgate Center US-VT" counts as "Gore Rd, Highgate Center". Names that look like a home or
  someone's land ("my yard", "Mom's house", "Miller Farm") are never used. The map script names
  spots by the same rule. Otherwise `--geocode-url`, a Nominatim-compatible
  `/reverse` endpoint, gives "road or park, town"; without one the name is "Unnamed spot (lat,
  lon)". The public Nominatim server doesn't allow bulk jobs, so a world build needs a
  self-hosted server or a paid provider.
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
  API returns `synthetic` per hotspot, the result cards tag them "Unofficial", and their recent
  sightings are eBird's within 1 km, since they have no page there.

Memory: `--memory` (2 GB) is meant to hold the whole stage, workers included, however many locations
there are. Sightings are first cut down to one row per checklist, which DuckDB can spill to disk,
and each location's observer lists, which it can't, are built for 250,000 locations at a time.
Python then reads whole counties in batches of about 100,000 locations, and which location went
where is kept in the scratch database. DuckDB gets half of the limit, because it also uses memory it
doesn't count, and a fifth while the workers are clustering. The workers start before anything else,
because each keeps whatever memory the main process had then. Each one adds to the total, so use
fewer `--workers` if the machine is tight.

`data/synthetic/clusters.parquet` keeps every cluster with the numbers behind its outcome.

## Regions and major regions

`regions.py` builds `regions` (country, subnational1, subnational2, with name and parent) from the regions in the eBird data plus eBird's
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

## Hotspot flags

`restricted_access`, `private`, `stakeout`, `general_area`, `pelagic` and `historical` are matched against hotspot names, ignoring case
and accents, and `pelagic` uses coordinates too. The patterns are in `frequency_data_pipeline.py`:

| flag | matches names with |
|---|---|
| `restricted_access` | "restricted access", "limited access", "(restricted)", "by permission", "permit required", "closed to the public", "no trespassing", "members only", "by appointment", "registration required", "(closed)", "military zone", "acceso restringido", "acesso condicionado", "accès restreint", "wstęp ograniczony" |
| `private` | "private", "privado" or "privé" in a bracketed note, such as "(private park)"; "private property", "private land", "private road", "private residence", "private access" or "propiedad privada" anywhere; "- private" at the end |
| `stakeout` | "stakeout" or "stake-out" |
| `general_area` | "general area", "general location", "(general)", "please use more specific hotspots", "área general", "área geral", "obszar ogólny", "localidade mais precisa", "genel alan", "全區" (whole area) |
| `pelagic` | "pelagic" in many languages; "offshore" as a place ("Tarifa--Offshore", "offshore waters") or after a distance ("2+ mi offshore"); "nmi" or "nautical miles"; "seamount"; "(at sea)"; "au large", "ao largo", "mar adentro" |
| `historical` | "(historical)", "historical data only", "listas históricas", "do not use", "no usar", "no longer exists", "(retired)"; not "Historic Park" or "do not use for whole refuge" |

A name can have several: "(Private/Restricted Access)" is both private and restricted. "Private" as part of a name, such
as "Little Private Beach" or "Pumba Private Game Reserve", isn't flagged, nor is "roadside access only". Searches
leave these out when asked to (`exclude_types` in `/api/optimize`, and the boxes in Advanced Settings).

Hotspots at sea are `pelagic` too, such as "Veatch Canyon". `coast_distance.py` measures how far each hotspot is from
land with GSHHG's full-resolution coastline, in about 10 seconds for the world. A hotspot counts from 3 km out if its
name has a word for water or a boat ("ferry", "bank", "channel"), and from 10 km out if it has no word for land. The
words are needed because the coastline lacks some small islands (Monhegan) and land reclaimed since (China's coast).
Ferry routes count. The Great Lakes are on land here. The coastline comes with the `pipeline` dependency group; without
it, `pelagic` goes by name only and a warning says so.

The pelagic protocol finds few pelagic hotspots. In relFeb-2026, 375 of the 468 hotspots named pelagic (with 5 or more
checklists) had it on under 10% of them, and some names ask people not to use it at hotspots. Hotspots with it on half or
more of their checklists would add 14 to the 525 found by name.

The patterns come from counting the wording in the world's hotspot names. To count it again after a new build:

```bash
uv run python scripts/hotspot_access_names_eda.py data/combined.duckdb --out data/eda/hotspot-names
```

With `uv run --group pipeline`, it also compares finding pelagic hotspots by name and by distance from land. It lists every bracketed tag in hotspot names by how many hotspots and countries use it, phrases around words for each
flag from lists in many languages and scripts, and what the current patterns already catch. `unflagged_by_country.csv` has the
tags each country uses more than once that no flag covers: read it after a new build to find wording used in one country. It also takes an EBD file.

With `--sampling` and eBird's sampling event file, it also counts each hotspot's pelagic-protocol checklists and compares
finding pelagic hotspots by name, by protocol, by either and by both, at several cuts, with the hotspots each one adds:

```bash
uv run python scripts/hotspot_access_names_eda.py data/combined.duckdb --out data/eda/hotspot-names \
    --sampling data/ebd_sampling_relFeb-2026.txt
```

It reads that file once and keeps the counts in `--out`, so a later run is quick.

## Test runs on one state

`--data-dir` keeps a test run's split, staging database, synthetic stage, output database and log in
a folder of its own, so a state's file can run through the whole pipeline without touching the world
build:

```bash
STATE=US-VT
mkdir -p data/test-runs/$STATE/raw
ln -sf /path/to/ebd_${STATE}_relNov-2026.txt data/test-runs/$STATE/raw/ebd_relNov-2026.txt
time uv run --all-groups python ebird_pipeline.py --release relNov-2026 --data-dir data/test-runs/$STATE
```

Each country's split partition is deleted once it's processed, so a finished run leaves the split
empty. A rerun after clearing the staging database splits the observations file again, so keep it
(or its link) in `raw/`.

`subnational1.csv` still comes from `data/` when the run folder has none.

## The synthetic hotspot map

`scripts/synthetic_hotspots_map.py` draws a state's synthetic hotspots: the ones kept, the ones dropped and why, and
the pins behind each. It uses the pipeline's own functions and settings, and `--build` checks that a test run put
every location in the same place:

```bash
uv run --group pipeline python scripts/synthetic_hotspots_map.py /path/to/ebd_US-VT_relNov-2026.txt \
    --out data/eda/US-VT --build data/test-runs/US-VT/synthetic
```

Vermont with relNov-2026 gives 694 synthetic hotspots, 623 of them with a name. To see what another setting would
do, leave out `--build` and pass any field of `SyntheticConfig`, such as `--set min_observers=15`. The map holds the
coordinates of personal locations, so don't publish it.
