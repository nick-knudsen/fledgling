# Changelog

Notable changes to Fledgling. Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/):
entries are grouped as `Added`, `Changed`, `Fixed`, or `Removed`. Changes that only matter to developers
go under `Internal`, which the site's "What's New" popup leaves out.

Releases follow [Semantic Versioning](https://semver.org/), with the HTTP API (`/api/*`) as the public interface.
Entries from before 1.0.0 are grouped by date only.

## Unreleased

### Added
- Search results can include unofficial spots: places where several birders log their own
  locations, which aren't eBird hotspots. They're tagged "Unofficial".
- Advanced Settings in the search panel: use only the last 5 or 10 years of data, choose how many hotspots a search
  shows, and leave out unofficial hotspots.

### Changed
- The Confidence setting is now in Advanced Settings.
- Only complete checklists of the Traveling, Stationary, pelagic and nocturnal flight call protocols count, in every
  table and in synthetic hotspot clustering. Complete Incidental, Historical, Area and project-protocol checklists are
  dropped.
- "Use my current location" now shows your coordinates in the location box, and a link to that search carries just
  the coordinates. Links made earlier that say "Current location" open with the coordinates too.
- On phones, a link that runs a search opens with the search panel folded away, instead of filling it in and then
  folding it while the search runs.
- Hotspots now include checklists birders logged at their own locations nearby (within 1 km), so they have more data
  behind them.

### Internal
- New `/api/region-frequency` and `/api/regions` for Birdbrain's study sets. `/api/region-frequency` takes a
  region (country, state, county or major region), optional `start` and `end` dates and `years` (0, 5 or 10,
  default 10), and returns each species' eBird code, frequency over the eBird weeks those dates touch (all
  detections over all complete checklists) and years present. `/api/regions` lists countries and major regions,
  or the regions inside a `parent`. Both answer 503 on a database built before the region tables.
- `/api/optimize` and `/api/search-hotspots` take an optional `exclude_synthetic`, which leaves out synthetic hotspots.
  It changes nothing on a database built before them.
- Each country's pass counts each checklist once per hotspot and day of year, with the latest year it has there,
  then sums those into the window columns, instead of copying every sighting once per window first. It rolls the
  seven-day counts only onto days that have checklists, reads only hotspot rows and the personal locations synthetic
  hotspots take in instead of copying every observation, and keeps its scratch database in memory (spilling to the
  temp folder past the memory limit). detection_counts is unchanged; on 15M generated rows the pass went from 41 s
  to 17 s, and a dense 10M-row piece from 10 s to 3.4 s.
- Synthetic hotspots: `--hotspot-km` (default 1) lets real hotspots take the personal locations near them before the
  rest are clustered, `--hotspot-density-pins` (default 25) shrinks that distance where locations are dense, and
  `--hotspot-name-km` (off by default) reaches further for names that share a rare, local word.
- Synthetic hotspots: `--cleanup-km` (default 1) moves locations to a real hotspot after clustering when it is closer
  than their cluster's centre, or when they are in no kept cluster. It repeats until no location moves, and a location
  whose closer hotspot is out of reach is in neither.
- Synthetic hotspots need at least 10 pins and 10 observers, up from 3 and 5, and are dropped if one observer logged
  more than half of the checklists (`--max-observer-share`). Those locations don't join a real hotspot either.
  Checklists shared with others don't count towards that half; `--no-solo-observer-share` counts them.
- Busy homes (200 or more checklists, nearly all of them one observer's stationary counts) are left out of real and
  synthetic hotspots. `--home-checklists 0` turns that off.
- The world build reads the observations file inside the downloaded tar instead of extracting it first, which skips
  copying about 200 GB and nearly halves the disk space needed. The tar is no longer deleted automatically; the log
  says when it can be. Without isal it is extracted as before.
- The world split reads the `.gz` through `world_reader.py`, which unpacks it with isal (new in the `pipeline`
  dependency group), finds the columns it needs, and hands them to DuckDB in memory. It takes about a third less time,
  and a damaged or cut-off file stops the split. Without isal it reads as before.
- Computers with 3 cores, like the VPS, process two small regions at a time.
- The rolling seven-day counts are computed by compiled array code (`rolling_counts.py`) instead of SQL, and each
  region's names and positions are read once, per location. A Vermont-sized region takes about 5 s instead of 12-17 s
  and uses less memory. The first run after a change to that file compiles it, for about 10-20 s. Every table is
  unchanged.
- The pipeline processes a state or country over `--max-region-rows` in batches of counties read straight from the
  split, instead of writing it out again by county first. Vermont's pass went from about 40 s to 18 s, and its peak
  memory from 2.3 GB to 1.2 GB. A run that stops partway through such a region now resumes with its remaining counties.
- Each region's counts are staged in a Parquet file of their own (`combined_staging_counts/`) instead of in the staging
  database, where saving even a tiny region went from 0.3 s to 1.1 s over the world build as the database grew.
- The region tables are filled in one statement instead of one per row (6-15 s to 0.2 s in every build), and synthetic
  hotspot clustering hands its workers the observer lists in one piece and works out each cluster's name once. Every
  table is unchanged.
- The pipeline processes small regions (most counties and countries) four at a time, sharing the same memory limit;
  `--parallel-regions 1` turns it off.
- Each country's pass no longer copies place and species names onto every sighting it reads. Vermont, county by county,
  went from about 34 s to 25 s; every table is unchanged.
- Each country's pass counts species by number instead of by name, and puts the names back at the end. Vermont's pass
  went from about 32 s to 14 s; every table is unchanged.
- Synthetic hotspots are no longer compared with nearby hotspots by species, and `--overlap-rule merge`, the only thing
  that used it, is gone. `clusters.parquet` has no `jaccard` column.
- Synthetic hotspot clustering measures straight-line instead of great-circle distances, which are the same at these
  scales. On the largest Costa Rican province that step takes 2.7 s of processor time instead of 18.4 s. Vermont's
  clusters are unchanged, row for row; near-ties can move a few locations elsewhere.
- Synthetic hotspot clustering uses less memory: it builds each location's observer lists a part at a time and keeps
  which location went where in its scratch database instead of in Python, and it starts its workers before using
  memory. On Massachusetts the stage's peak, workers included, went from 2.45 GB to 0.97 GB. The clusters are
  unchanged, row for row.
- Synthetic hotspot clustering loads scikit-learn once before its worker processes start, instead of once in each, and
  summarizes each cluster in the worker that found it. The clusters are unchanged, row for row; on Vermont the stage
  went from 28-39 s to 18-30 s.
- The taxonomy step stores the species table in one statement instead of one per taxon (13 s to 0.3 s for
  17,500 taxa on a test machine). The table is unchanged, row for row and in the same order.
- The world split writes the largest countries (US, Canada, Australia, Britain, India, Spain) by state, so they no
  longer get rewritten by state before processing. A run that stops partway through one of them resumes with its
  remaining states.
- The synthetic hotspot join in each region uses a hash join instead of a nested loop join, which took most of each county's time in the Vermont test run.
- Region frequency counts aggregate per county, year, week and species before splitting into windows and region levels, so busy counties count about 2-3 times faster with the same results. The run log now calls processed pieces "pieces processed" and says the regions table lists every country and state.
- The pipeline builds region frequency tables (`regions`, `region_checklists`, `region_detections`): checklists (n)
  and detections (k) per country, state and county for each of eBird's 48 bar chart weeks, counted over every
  complete checklist like eBird's bar charts, personal locations included.
- The world split now keeps personal-location rows (with a `locality_type` column) and the hotspot tables drop them
  later, so an existing split must be redone. Resuming from an old split stops with instructions.
- Each region's staging inserts run in one transaction.
- Every count table also holds the latest 10 and 5 years: `detection_counts` as `k_10y, n_10y, k_5y, n_5y` beside
  `k, n` (one row per hotspot, day and species), the region tables as rows with `window_years`. `/api/optimize` and
  `/api/hotspot-details` take an optional `recent_years` (5 or 10), and return 422 for it on a database built before
  this.
- Synthetic hotspots: a pipeline stage clusters personal-location checklists (HDBSCAN, per county) into hotspots with
  their own counts; `--overlap-rule discard` drops those near a real hotspot. `hotspots.synthetic` and the
  API's `synthetic` field mark them. Adds scikit-learn in a new `pipeline` dependency group.
- Escapee observations (eBird exotic code X) are dropped by default; `--exclude-exotic X,P` also drops provisional
  ones. The split now keeps the exotic code.
- A `regions` table built from the eBird data and `subnational1.csv` (which `/api/region-names` now reads);
  major regions above countries in `major_regions` and `major_region_members` (Lower 48,
  ABA Area, ABA Continental, AOU Area, North America, South America, Europe, Asia, Eurasia, Africa, Australasia,
  South Polar, Middle East, Western Palearctic, following eBird's listing regions), defined in
  `region_data/major_regions.csv`, with frequency rows summed from their members. A member eBird's region list
  doesn't know is logged.
- Hotspots eBird leaves without a county get the county of their nearest hotspots (`county_inferred`).
- `region_years` and `region_species_years` count the distinct years with data per region and species and
  window, for choosing a vagrant cutoff; the test-run notebook compares cutoffs of 1 to 5 years.
- `scripts/synthetic_hotspots_eda.py` reports on one state's file before a world build. See
  `docs/pipeline-stages.md`.
- `ebird_pipeline.py --data-dir DIR` runs the pipeline in its own folder, for test runs on one state's file, and
  `notebooks/pipeline_test_runs.py` (Marimo, new `eda` dependency group) compares the Vermont and Massachusetts test runs. It also counts how many synthetic
  hotspots get a name from their personal locations' typed names and how many would need Nominatim. `--root` points it
  at another folder or a single run, and a failed run in the log no longer counts towards the next run's time.

## 1.4.2 - 2026-12-30

### Added
- The page address now holds your search: species, area, dates and confidence. Copy it to share a search, and
  whoever opens it sees the same search. A search against an uploaded life list does not include your data, the link opens ready for the other person to upload theirs.
- A link icon next to "Recommended Hotspots" copies that link.

### Internal
- `/api/search-areas` is cached in memory after its first request, like `/api/species`.

## 1.4.1 - 2026-12-29

### Changed
- On phones, the button that closes the full-screen map now matches the zoom-to-fit button: the same size, with two
  arrows pointing inward instead of an X.

## 1.4.0 - 2026-12-29

### Fixed
- Wide searches, such as worldwide or a whole country, no longer miss the best hotspots for your targets just because
  they have fewer checklists than busier places.

### Internal
- The optimizer now keeps only hotspots with a detection of a wanted species, and when more than 5,000 qualify it
  keeps the ones with the highest solo expected gain instead of the most checklists. If the greedy picks can't be
  shown to match an unlimited search, it widens the set to 20,000 once and logs a warning if they still can't.
- Removed the synthetic database in `sample_data/`, its generator and its tests. `run.sh` now uses
  `data/combined.duckdb` unless `FLEDGLING_DB` is set.

## 1.3.0 - 2026-12-29

### Added
- Hover over a recent sightings icon to see what it means.

### Changed
- When eBird can't be reached, recent sightings show a question mark emoji to match the check mark and X.

## 1.2.1 - 2026-12-27

### Fixed
- Searching for a species by banding code lists the exact match first.

## 1.2.0 - 2026-12-26

### Changed
- Search results no longer wait for eBird. Recent sightings fill in as they load.

### Internal
- Added `/api/hotspots/{locality_id}/recent-species`, with a 30-second overall limit on each eBird lookup.
- `/api/optimize` and `/api/hotspot-details` accept `include_recent: false` to skip the eBird lookups.

## 1.1.2 - 2026-12-26

### Changed
- Region search shows the first 10 matches, plus every place with an exact match.

### Internal
- `/` adds a content hash to the `app.js` and `styles.css` URLs and is served with `Cache-Control: no-cache`.

## 1.1.0 - 2026-12-26

### Added
- "Load more" button under the search results.
- "See all" button on hotspots with more than 25 targets.
- Full-screen map on phones.
- Clicking a hotspot's check mark in Explore removes it from your plan.
- A warning before you close or refresh the page with unsaved itinerary changes.

### Changed
- Searches always start with 10 hotspots, so the Number of Results setting is gone.
- Suggested hotspots are now numbered, and the stops in your plan are lettered.
- Hotspots nobody has birded in the last 30 days show a dash instead of a red X for each species.

### Removed
- The map's plus and minus buttons. Scroll, pinch or double-click to zoom.

### Fixed
- Selecting several countries searches those countries instead of the whole world.
- Region search shows every place with an exact match, not just the first 10.
- "Select All" and "Clear Selection" no longer scroll over "Select Multiple".
- Re-optimizing a saved trip after reloading the page searches the trip's own area instead of the whole world.
- The area around the map and the map's credits are dark in dark mode.
- Cancelling the Save Trip dialog no longer turns off the Save button.
- When recent sightings can't be loaded from eBird, species show a question mark instead of a red X.

### Internal
- `/api/optimize` accepts `offset` and `countries`, and returns `has_more` and a `recently_birded` for each hotspot.
  `/api/hotspot-details` also returns `recently_birded`, and `/api/search-hotspots` accepts `countries`.
- Removed a console error when the filters open or close on phones.
- Added a synthetic database in `sample_data/` for development, which `run.sh` now uses. `FLEDGLING_DB` selects another.
- `run.sh` accepts connections from other devices on the network, for testing on a phone.

## 1.0.1 - 2026-12-26

### Changed
- The walkthrough scrolls smoothly from stop to stop instead of jumping.
- The walkthrough has new stops for confidence, adding any hotspot, trip totals and the Discord.
- Reworded the welcome panel.

### Fixed
- On short desktop windows, the walkthrough scrolls the sidebar to stops that were out of view.
- The page behind the welcome panel and other popups no longer scrolls while they are open.
- The walkthrough's Back button no longer gets stuck when a stop isn't on the page.

### Internal
- `AGENTS.md` asks agents to raise walkthrough stop changes when a feature changes.

## 1.0.0 - 2026-12-25

### Added
- "What's New" popup showing changelog entries added since you last dismissed it.

### Internal
- Adopted semantic versioning. The running version is reported in `/openapi.json`.

## 2026-12-01

### Added
- Driving-time search in New Zealand, including the Chatham Islands, with speeds calibrated to NZ roads.

### Internal
- Pipeline: the world tar is downloaded by hand (resumable `wget -c`) instead of through a
  scripted eBird login, which broke on the VPS. `--swap-only --live-dir` swaps into a served
  `data/` on another filesystem.
- Removed the Playwright dependency.

## 2026-11-30

### Changed
- Driving-time filtering is faster: a 1-2 hour search takes 10-500ms (a few seconds at the 8-hour maximum).
- Ferry crossings now include a 20-minute wait, so a ferry no longer counts as a bridge.
- Driving speeds are calibrated against Google Maps traffic-free times. Drive times were ~21% longer than Google's; they're now within ~5-13% on trips of 45 minutes or more.

### Internal
- Driving-time filtering searches a precomputed North America road graph in-process instead of querying OSRM; the data is 4GB instead of ~61GB.
- `max_driving_minutes` outside 1–480 now returns a 422.
- Removed the `osrm` container.

## 2026-11-29

### Added
- User-selectable confidence level (90% / 75% / 60%) for detection probabilities.
- Data citation shows the EBD release of the database actually being served.

### Internal
- Database stores rolling detection counts instead of precomputed Wilson bounds, with integer
  hotspot/species keys in geographic order; regional searches scan far less data.
- API keeps one read-only database instance open across requests.
- Pipeline: world split runs in DuckDB straight from the `.gz` into pre-filtered Parquet;
  taxonomy is fetched fresh for each build; group checklists count once toward checklist
  totals.

## 2026-09-02

### Internal
- Driving-time filtering now uses a self-hosted OSRM instance scoped to North America, instead of the public OSRM demo API.
- A search center outside that coverage now returns a 422 instead of silently degrading to zero results.

## 2026-08-30

### Internal
- CI: typechecking, linting, testing
- CD: deploy on merge to main
- Carto API key

## 2026-08-16

### Internal
- This changelog.

## 2026-03-19

### Added
- Donation button.

### Internal
- Ingestion pipeline for eBird sampling-event data.

## 2026-03-11

### Added
- Named trips: save, rename, and reload itineraries, with a sidebar UI for managing saved trips and a
  walkthrough step introducing trip saving.
- Discord community button.

### Changed
- Save button disabled when a trip has no unsaved changes.

### Removed
- The closed-beta wall — Fledgling opened to the public.

## 2026-03-02

### Added
- Type-ahead search on search-area dropdowns, with parent-selection-driven backpropagation of child regions.
- Fuzzy species search (Fuse.js).
- Automatic sampling (every Nth day) and error handling for very large or open-ended time-span queries.

### Fixed
- Route points crossing the antimeridian no longer drew across separate copies of the world map.
- Disambiguated states, provinces, and counties that share a name across different countries/states.
- Added input validation on the number of search results, defaulting to 5.
- Long detection-probability percentages no longer wrapped/overflowed in the UI.
- Dropdown search no longer matched mid-string; child dropdowns stay hidden until a parent is selected; a new
  search now returns to the Explore tab.

### Removed
- Temporarily disabled driving-time search while the OSRM integration was reworked.

### Internal
- Automated, partitioned data pipeline with restartable stages, streaming processing for very large input
  files, and a single-world-file entry point with dry-run support.
- Retired the older standalone eBird data pipeline script in favor of the automated one.

## 2026-02-19

### Added
- Itinerary/plan tab: drag-and-drop hotspot ordering, a route line on the map, and a running count of
  expected and marginal potential lifers as hotspots are added or removed.
- Persistent map shared across tabs, with itinerary hotspots highlighted and ordered marker stacking.
- Welcome dialog and guided site tour for new users.
- Hotspot search within the plan tab.

### Changed
- Marginal potential-lifer counts recalculate and route data caches as the itinerary changes, instead of
  recomputing everything from scratch.
- Restyled the plan tab and stat cards; mobile styling improvements.

## 2026-02-11

### Added
- Hotspot ranking using a lower-bound Wilson score against a user's target species list.
- Map and hotspot-list frontend, with life/year list toggle, expandable per-hotspot species detail, and
  personal eBird checklist upload to compute a life list.
- Multi-select search areas across counties, states/provinces, and countries.
- Driving-time estimates via the OSRM API, including using the user's current location.
- Recently-observed species (last 30 days) per hotspot, via the eBird API.
- Species search backed by stored taxonomy.

### Internal
- Docker-based deployment, deploy script, and initial VPS hosting setup.
- Basic usage analytics (GoatCounter).
