# Changelog

Notable changes to Fledgling. Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/):
entries are grouped as `Added`, `Changed`, `Fixed`, or `Removed`. Changes that only matter to developers
go under `Internal`, which the site's "What's New" popup leaves out.

Releases follow [Semantic Versioning](https://semver.org/), with the HTTP API (`/api/*`) as the public interface.
Entries from before 1.0.0 are grouped by date only.

## Unreleased

### Added
- Leave out types of hotspot in Advanced Settings: private, restricted access, stakeouts, general areas, pelagic and
  historical, as well as unofficial ones. Your browser remembers your choices.

### Fixed
- Changing an advanced setting after opening a shared link or a saved trip no longer saves that search's other settings
  as your own.

### Internal
- `exclude_types` on `/api/optimize` and `/api/search-hotspots` leaves out hotspots with those flags.
- `hotspots.restricted_access`, `hotspots.private`, `hotspots.stakeout`, `hotspots.general_area` (catch-all hotspots
  that ask for a more specific one) `hotspots.pelagic` (out at sea) and
  `hotspots.historical` (kept for old checklists), matched from hotspot names.
  `pelagic` also covers hotspots whose coordinates are at sea (`coast_distance.py`, with the coastline in the `pipeline`
  dependency group). `--hotspots-only`
  adds or updates them in seconds.
- `notebooks/hotspot_names_eda.py`, a Marimo notebook, and `scripts/hotspot_access_names_eda.py` count how hotspot names
  say restricted access, private, general area, stakeout or pelagic, in any language, to settle those flags' patterns.
  With `--sampling`, the script also compares finding pelagic hotspots by name and by eBird's pelagic protocol.

## 1.5.2 - 2027-01-02

### Internal
- Searches are logged for 90 days in the `search-log` Docker volume (`search_log.py`): every parameter except the life
  list, plus time taken and result count. Starting points are rounded to about 10 km, and IP addresses aren't logged.
- With `DIGEST_TO` and `RESEND_API_KEY` set, the server emails a digest of the previous day's searches every morning.

## 1.5.1 - 2027-01-02

### Added
- Search a whole major region: a continent, the Lower 48, or an ABA or AOU listing area. List Scope can be one too.

### Internal
- New `/api/major-regions` lists the major regions and their members. `/api/optimize` and `/api/search-hotspots` take
  an optional `major_region` code.

## 1.5.0 - 2027-01-02

### Added
- Search results can include unofficial spots: places with many clustered personal locations. They're tagged "Unofficial".
- Advanced Settings in the search panel: use only the last 5 or 10 years of data, choose how many hotspots a search
  shows, and leave out unofficial hotspots.

### Changed
- The Confidence setting is now in Advanced Settings.

### Internal
- `/api/optimize` and `/api/hotspot-details` take an optional `recent_years` (5 or 10), and return 422 for it on a
  database built before this. `/api/optimize` and `/api/search-hotspots` take an optional `exclude_synthetic`.
  Hotspots have a `synthetic` field.
- `/api/hotspots/{locality_id}/recent-species` and `include_recent` answer for synthetic hotspots with eBird's
  sightings within `NEARBY_KM` (1) of their coordinates.
- `/api/region-names` reads the new `regions` table, and includes major regions.
- A new pipeline stage clusters personal locations (HDBSCAN, per county) into synthetic hotspots, after giving the ones
  near a real hotspot to it. `hotspots.synthetic` marks them. `docs/pipeline-stages.md` has the rules and how to
  reproduce the map of them. Needs the new `pipeline` dependency group (scikit-learn, isal).
- `detection_counts` also holds the latest 10 and 5 years, as `k_10y, n_10y, k_5y, n_5y` beside `k, n`.
- The app's database connection uses at most 600 MB of memory, then temporary files, instead of 80% of the machine's.
- New `regions`, `major_regions` and `major_region_members` tables. Major regions, such as Lower 48 and ABA Area, are
  defined in `region_data/major_regions.csv`.
- Hotspots eBird leaves without a county get the county of their nearest hotspots (`county_inferred`).
- Escapees (eBird exotic code X) are dropped by default; `--exclude-exotic` changes which codes are.
- The world split keeps personal locations, the exotic code and the protocol, so an existing split must be redone.
  Resuming from an old one stops with instructions.
- The world build reads the observations file inside the downloaded tar instead of extracting it, which nearly halves
  the disk space needed, and unpacks it with isal (`world_reader.py`). The tar is no longer deleted automatically.
- The pipeline is faster and uses less memory: rolling counts run in compiled code (`rolling_counts.py`), large
  countries are split by state and large regions processed in batches of counties, small regions run side by side
  (`--parallel-regions`), and each region's counts are staged in a Parquet file of their own.
- The taxonomy step stores the species table in one statement (13 s to 0.3 s).
- `ebird_pipeline.py --data-dir DIR` runs the pipeline in its own folder, for a test run on one state's file, and
  `--hotspots-only` reruns only the counties and regions stages.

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
