import asyncio
import csv
import hashlib
import json
import logging
import os
import re
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, cast
from urllib.request import Request, urlopen

import duckdb
import numpy as np
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from drive_time import DriveTimeGraph, HotspotAccess, get_graph
from hotspot_optimizer import (
    DEFAULT_CONFIDENCE,
    RecentDataUnavailable,
    date_range_to_days_of_year,
    load_probability_matrix,
    optimize_hotspots,
    table_columns,
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
# FLEDGLING_DB points the app at another database. subnational1.csv is read from
# the same folder.
DB_PATH = os.environ.get("FLEDGLING_DB") or str(BASE_DIR / "data" / "combined.duckdb")

EBIRD_API_KEY = os.environ["EBIRD_API_KEY"]

with open(BASE_DIR / "pyproject.toml", "rb") as f:
    VERSION: str = tomllib.load(f)["project"]["version"]

app = FastAPI(title="Fledgling", version=VERSION)

# Must match hotspot_optimizer.CONFIDENCE_LEVELS (asserted in tests).
Confidence = Literal[90, 75, 60]

# One read-only database instance for the life of the process, so DuckDB's
# buffer pool (decompressed column segments, catalog) stays warm across
# requests. Each request gets its own cursor - a lightweight connection to the
# same instance - which is safe to use from FastAPI's worker threads.
# Swapping in a new database file therefore requires a process restart.
_db: duckdb.DuckDBPyConnection | None = None
_db_lock = threading.Lock()


def get_cursor() -> duckdb.DuckDBPyConnection:
    global _db
    with _db_lock:
        if _db is None:
            _db = duckdb.connect(DB_PATH, read_only=True)
        return _db.cursor()


RecentYears = Literal[5, 10]


class StateCounty(BaseModel):
    state: str
    county: str


class OptimizeRequest(BaseModel):
    life_list: list[str] = []
    start_date: date
    end_date: date
    k: int = 5
    # How many of the best hotspots to skip, for loading more results.
    offset: int = Field(default=0, ge=0)
    state_counties: list[StateCounty] | None = None
    states: list[str] | None = None
    country: str | None = None
    countries: list[str] | None = None  # takes precedence over country
    center_lat: float | None = None
    center_lon: float | None = None
    # Same range the UI allows (static/index.html #max-driving-minutes).
    max_driving_minutes: int | None = Field(default=None, ge=1, le=480)
    target_species: list[str] | None = None
    exclude_locality_ids: list[int] | None = None
    confidence: Confidence = DEFAULT_CONFIDENCE
    # Only the last 5 or 10 years of data; None uses all years.
    recent_years: RecentYears | None = None
    # Leave out synthetic hotspots (clusters of personal locations).
    exclude_synthetic: bool = False
    # False skips the eBird lookups, which can be slow. Fetch each hotspot's
    # sightings from /api/hotspots/{locality_id}/recent-species instead.
    include_recent: bool = True


EBIRD_TIMEOUT_SECONDS = 30

# The recent-species endpoint's eBird requests run in their own threads. In the
# pool FastAPI runs the other endpoints in, a hanging eBird could use up every
# thread and block searches too.
_ebird_pool = ThreadPoolExecutor(max_workers=20, thread_name_prefix="ebird")


def fetch_recent_species(locality_id: int) -> set[str] | None:
    """Fetch species recently observed at a hotspot from the eBird API.

    Returns a set of common names, or None if the lookup failed. Synthetic
    hotspots (negative ids) aren't on eBird, so they always return None.
    """
    if locality_id < 0:
        return None
    url = f"https://api.ebird.org/v2/data/obs/L{locality_id}/recent?back=30"
    req = Request(url, headers={"X-eBirdApiToken": EBIRD_API_KEY})
    try:
        with urlopen(req, timeout=EBIRD_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read())
            return {obs["comName"] for obs in data}
    except Exception:
        return None


def add_recent_observations(hotspots: list[dict]) -> list[dict]:
    """For each hotspot, check which target species were recently observed.

    Also sets recently_birded: whether anything was reported there at all, or
    None if eBird couldn't be reached.
    """
    locality_ids = [h["locality_id"] for h in hotspots]

    with ThreadPoolExecutor(max_workers=5) as pool:
        recent_by_hotspot = dict(
            zip(locality_ids, pool.map(fetch_recent_species, locality_ids), strict=True)
        )

    for h in hotspots:
        found = recent_by_hotspot[h["locality_id"]]
        h["recently_birded"] = None if found is None else bool(found)
        recent = found or set()
        for sp in h["target_species"]:
            sp["recently_observed"] = sp["common_name"] in recent

    return hotspots


class RecentSpecies(BaseModel):
    species: list[str] | None  # None if eBird couldn't be reached


@app.get("/api/hotspots/{locality_id}/recent-species")
async def get_recent_species(locality_id: int) -> RecentSpecies:
    """Common names of the species reported at a hotspot in the last 30 days."""
    lookup = asyncio.get_running_loop().run_in_executor(
        _ebird_pool, fetch_recent_species, locality_id
    )
    try:
        # urlopen's timeout restarts whenever data arrives, so a response that
        # trickles in needs an overall limit. This also covers waiting for a thread.
        found = await asyncio.wait_for(lookup, EBIRD_TIMEOUT_SECONDS)
    except TimeoutError:
        found = None
    return RecentSpecies(species=None if found is None else sorted(found))


@app.get("/api/region-names")
def get_region_names():
    """Return a mapping of region codes to display names: eBird's countries
    and states, and our own major regions (Lower 48, ABA Area)."""
    con = get_cursor()
    try:
        if "name" in table_columns(con, "regions"):
            rows = con.execute(
                "SELECT region_code, name FROM regions "
                "WHERE level IN ('country', 'subnational1')").fetchall()
            if "name" in table_columns(con, "major_regions"):
                rows += con.execute("SELECT major_code, name FROM major_regions").fetchall()
            if rows:
                return dict(rows)
    finally:
        con.close()
    # Databases built before the regions table: the CSV kept in the database's folder.
    lookup = {}
    with open(Path(DB_PATH).parent / "subnational1.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            code = row["country_code"]
            lookup[code] = row["country_name"]
            sub_code = row["subnational1_code"]
            if sub_code and sub_code != f"{code}-":
                lookup[sub_code] = row["subnational1_name"]
    return lookup


# --- Region frequency, for Birdbrain ---------------------------------------
#
# Birdbrain builds a study set for one region and a date range by calling
# /api/region-frequency once, and keeps the answer on the phone. Nothing about
# the person is sent or stored: the request is a region, two dates and a window.

WEEKS_PER_YEAR = 48
REGION_WINDOWS = (0, 5, 10)  # window_years the pipeline builds: all years, the latest 5, 10


def ebird_week(d: date) -> int:
    """The 1-48 eBird bar chart week of a date: days 1-7, 8-14, 15-21 and
    22 to the end of each month (twin of frequency_data_pipeline.ebird_week)."""
    return (d.month - 1) * 4 + min(3, (d.day - 1) // 7) + 1


def ebird_weeks_between(start: date, end: date) -> list[int]:
    """Every eBird week touched from start to end, both days included, in
    order. A range of a year or more touches all 48."""
    if (end - start).days >= 365:
        return list(range(1, WEEKS_PER_YEAR + 1))
    weeks: list[int] = []
    day = start
    while day <= end:
        week = ebird_week(day)
        if week not in weeks:
            weeks.append(week)
        day = date.fromordinal(day.toordinal() + 1)
    return weeks


class RegionInfo(BaseModel):
    region_code: str
    name: str
    level: str  # major, country, subnational1 or subnational2
    has_data: bool  # any complete checklist in the region, all years


class RegionSpecies(BaseModel):
    species_code: str  # eBird species code, e.g. amerob
    common_name: str
    # Share of the region's complete checklists in the weeks asked for that
    # report the species: all detections over all checklists, as eBird's bar
    # chart gives it for a date range.
    frequency: float
    # Distinct years, within the window, with a report in the region. For
    # telling regulars from vagrants; no cutoff is applied here yet.
    years_present: int | None


class RegionFrequency(BaseModel):
    region_code: str
    name: str
    level: str
    window_years: int
    weeks: list[int]
    checklists: int  # complete checklists in the region over those weeks
    years_with_data: int | None
    ebd_release: str | None
    species: list[RegionSpecies]  # taxonomic order; only species reported in those weeks


def _region_lookup(con: duckdb.DuckDBPyConnection, region: str) -> tuple[str, str] | None:
    """(level, name) of an eBird region or one of our major regions."""
    row = con.execute("SELECT level, name FROM regions WHERE region_code = ?", [region]).fetchone()
    if row is None and "name" in table_columns(con, "major_regions"):
        major = con.execute("SELECT name FROM major_regions WHERE major_code = ?",
                            [region]).fetchone()
        row = ("major", major[0]) if major else None
    return (row[0], row[1]) if row else None


@app.get("/api/regions")
def get_regions(parent: str | None = None) -> list[RegionInfo]:
    """Regions to build a study set for: without parent, every country and our
    own major regions; with one, the regions directly inside it (a country's
    states, a state's counties)."""
    con = get_cursor()
    try:
        if "level" not in table_columns(con, "regions") or \
                "n" not in table_columns(con, "region_checklists"):
            raise HTTPException(status_code=503,
                                detail="Region frequency isn't available yet.")
        with_data = "(SELECT DISTINCT region_code FROM region_checklists WHERE window_years = 0)"
        if parent is None:
            rows = con.execute(f"""
                SELECT r.region_code, r.name, r.level, d.region_code IS NOT NULL
                FROM regions r LEFT JOIN {with_data} d USING (region_code)
                WHERE r.level = 'country'
                ORDER BY r.name
            """).fetchall()
            if "name" in table_columns(con, "major_regions"):
                rows = con.execute(f"""
                    SELECT m.major_code, m.name, 'major', d.region_code IS NOT NULL
                    FROM major_regions m LEFT JOIN {with_data} d
                        ON d.region_code = m.major_code
                    ORDER BY m.name
                """).fetchall() + rows
        else:
            rows = con.execute(f"""
                SELECT r.region_code, r.name, r.level, d.region_code IS NOT NULL
                FROM regions r LEFT JOIN {with_data} d USING (region_code)
                WHERE r.parent_code = ?
                ORDER BY r.name
            """, [parent]).fetchall()
    finally:
        con.close()
    return [RegionInfo(region_code=r[0], name=r[1], level=r[2], has_data=bool(r[3]))
            for r in rows]


@app.get("/api/region-frequency")
def get_region_frequency(
    region: str,
    start: date | None = None,
    end: date | None = None,
    years: int = 10,
) -> RegionFrequency:
    """Each species' frequency in one region over a date range (the whole year
    without dates), from the region tables, for the latest `years` years of
    data (0 for all years)."""
    if years not in REGION_WINDOWS:
        raise HTTPException(status_code=422, detail="years must be 0 (all years), 5 or 10.")
    if (start is None) != (end is None):
        raise HTTPException(status_code=422, detail="Give both start and end, or neither.")
    if start is not None and end is not None and end < start:
        raise HTTPException(status_code=422, detail="end is before start.")
    weeks = (ebird_weeks_between(start, end) if start is not None and end is not None
             else list(range(1, WEEKS_PER_YEAR + 1)))

    con = get_cursor()
    try:
        tables = {t: table_columns(con, t) for t in (
            "regions", "region_checklists", "region_detections", "region_years",
            "region_species_years")}
        if not ({"level"} <= tables["regions"] and {"n"} <= tables["region_checklists"]
                and {"k"} <= tables["region_detections"]):
            raise HTTPException(status_code=503,
                                detail="Region frequency isn't available yet.")
        found = _region_lookup(con, region)
        if found is None:
            raise HTTPException(status_code=404, detail=f"No region {region!r}.")
        level, name = found

        row = con.execute("""
            SELECT COALESCE(SUM(n), 0) FROM region_checklists
            WHERE region_code = ? AND window_years = ?
              AND week IN (SELECT UNNEST(?::UTINYINT[]))
        """, [region, years, weeks]).fetchone()
        checklists = int(row[0]) if row else 0

        years_with_data = None
        if "years_with_data" in tables["region_years"]:
            row = con.execute("SELECT years_with_data FROM region_years "
                              "WHERE region_code = ? AND window_years = ?",
                              [region, years]).fetchone()
            years_with_data = int(row[0]) if row else None

        species: list[RegionSpecies] = []
        if checklists > 0:
            has_years = "years_present" in tables["region_species_years"]
            years_join = ("LEFT JOIN region_species_years y ON y.region_code = d.region_code "
                          "AND y.window_years = d.window_years AND y.common_name = d.common_name"
                          if has_years else "")
            years_col = "ANY_VALUE(y.years_present)" if has_years else "NULL"
            rows = con.execute(f"""
                SELECT s.species_code, d.common_name, SUM(d.k) AS k, {years_col}
                FROM region_detections d
                JOIN species s ON s.common_name = d.common_name AND s.category = 'species'
                {years_join}
                WHERE d.region_code = ? AND d.window_years = ?
                  AND d.week IN (SELECT UNNEST(?::UTINYINT[]))
                GROUP BY s.species_code, d.common_name
                HAVING SUM(d.k) > 0
                ORDER BY ANY_VALUE(s.taxon_order)
            """, [region, years, weeks]).fetchall()
            species = [
                RegionSpecies(species_code=r[0], common_name=r[1],
                              frequency=round(min(1.0, r[2] / checklists), 6),
                              years_present=None if r[3] is None else int(r[3]))
                for r in rows
            ]
    finally:
        con.close()

    return RegionFrequency(
        region_code=region, name=name, level=level, window_years=years, weeks=weeks,
        checklists=checklists, years_with_data=years_with_data,
        ebd_release=get_dataset_info().get("release"), species=species,
    )


_search_areas_cache: dict[str, dict[str | None, list[str | None]]] | None = None


@app.get("/api/search-areas")
def get_search_areas():
    """Return nested country/state/county hierarchy from the hotspots table.

    Cached like the taxonomy: the database is read-only, and every page load
    asks for this, so a shared link's region lists don't wait on the query."""
    global _search_areas_cache
    if _search_areas_cache is None:
        con = get_cursor()
        try:
            rows = con.execute(
                "SELECT DISTINCT country, state, county FROM hotspots "
                "ORDER BY country, state, county"
            ).fetchall()
        finally:
            con.close()
        result: dict[str, dict[str | None, list[str | None]]] = {}
        for country, state, county in rows:
            result.setdefault(country, {}).setdefault(state, []).append(county)
        _search_areas_cache = result
    return _search_areas_cache


_taxonomy_cache: list[dict] | None = None


@app.get("/api/species")
def get_species():
    """Return bird species from the species table."""
    global _taxonomy_cache
    if _taxonomy_cache is None:
        con = get_cursor()
        try:
            rows = con.execute(
                "SELECT species_code, common_name, scientific_name, category, "
                "banding_codes, com_name_codes, sci_name_codes "
                "FROM species WHERE category == 'species' ORDER BY taxon_order"
            ).fetchall()
        finally:
            con.close()
        _taxonomy_cache = [
            {
                "comName": row[1],
                "sciName": row[2],
                "speciesCode": row[0],
                "bandingCodes": row[4] or [],
                "comNameCodes": row[5] or [],
                "sciNameCodes": row[6] or [],
            }
            for row in rows
        ]
    return _taxonomy_cache


_dataset_info_cache: dict[str, str] | None = None


@app.get("/api/dataset-info")
def get_dataset_info():
    """Return metadata recorded by the pipeline (e.g. the EBD release), used
    for the data citation in the frontend."""
    global _dataset_info_cache
    if _dataset_info_cache is None:
        con = get_cursor()
        try:
            rows = con.execute("SELECT key, value FROM dataset_info").fetchall()
        except duckdb.CatalogException:
            rows = []
        finally:
            con.close()
        _dataset_info_cache = dict(rows)
    return _dataset_info_cache


class ChangelogSection(BaseModel):
    title: str
    items: list[str]


class ChangelogEntry(BaseModel):
    version: str | None  # None for entries that predate 1.0.0
    date: str
    sections: list[ChangelogSection]


def parse_changelog(text: str) -> list[ChangelogEntry]:
    """Parse the user-facing entries of CHANGELOG.md in file order (no Unreleased or Internal)."""
    entries: list[ChangelogEntry] = []
    entry: ChangelogEntry | None = None
    section: ChangelogSection | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            entry = section = None
            match = re.fullmatch(r"(?:(\d+\.\d+\.\d+) - )?(\d{4}-\d{2}-\d{2})", heading)
            if match:
                entry = ChangelogEntry(version=match[1], date=match[2], sections=[])
                entries.append(entry)
        elif entry is None:
            continue
        elif line.startswith("### "):
            title = line[4:].strip()
            section = None
            if title != "Internal":
                section = ChangelogSection(title=title, items=[])
                entry.sections.append(section)
        elif section is not None:
            if line.startswith("- "):
                section.items.append(line[2:].strip())
            elif line.startswith("  ") and line.strip() and section.items:
                section.items[-1] += " " + line.strip()
    return [e for e in entries if e.sections]


@app.get("/api/changelog")
def get_changelog() -> list[ChangelogEntry]:
    """Return released changelog entries, newest first."""
    return parse_changelog((BASE_DIR / "CHANGELOG.md").read_text(encoding="utf-8"))


Box = tuple[float, float, float, float]  # (min_lat, max_lat, min_lon, max_lon)

# North America bounding boxes for the drive-time graph's coverage,
# derived from the Geofabrik north-america-latest .poly extent (fetched
# 2026-09-02). Covers CONUS, Alaska (mainland), Hawaii, Puerto Rico, Canada,
# and Mexico. Known gaps, not solved here: the western Aleutian islands cross
# the antimeridian (positive longitude past 180°) and aren't representable by
# a plain (min_lon, max_lon) box; Greenland is present in the underlying OSM
# extract but isn't worth a dedicated box given near-zero relevance - both
# will 422 as out-of-region even though the graph could theoretically answer
# them.
_NORTH_AMERICA_BOXES: tuple[Box, ...] = (
    (24.5, 49.5, -125.0, -66.9),    # CONUS
    (51.0, 71.5, -180.0, -129.0),   # Alaska (mainland)
    (18.5, 22.5, -161.0, -154.5),   # Hawaii
    (17.8, 18.6, -67.5, -65.2),     # Puerto Rico
    (41.6, 83.5, -141.0, -52.6),    # Canada
    (14.5, 32.7, -118.4, -86.7),    # Mexico
)
# New Zealand (Geofabrik new-zealand-latest). The Chatham Islands sit east of
# the antimeridian, so they get their own box; the subantarctic and Kermadec
# islands have no roads and are left out.
_NEW_ZEALAND_BOXES: tuple[Box, ...] = (
    (-47.4, -34.1, 166.3, 178.7),   # North, South and Stewart Islands
    (-44.4, -43.6, -177.0, -176.1),  # Chatham Islands
)


@dataclass(frozen=True)
class DriveRegion:
    """One precomputed road graph (scripts/build_drive_graph.py) and its coverage."""

    name: str
    graph_dir: Path
    boxes: tuple[Box, ...]

    def contains(self, lat: float, lon: float) -> bool:
        return any(
            min_lat <= lat <= max_lat and min_lon <= lon <= max_lon
            for min_lat, max_lat, min_lon, max_lon in self.boxes
        )


# Regions' boxes must not overlap: a search runs on the one graph covering its center.
DRIVE_REGIONS: tuple[DriveRegion, ...] = (
    DriveRegion("North America", BASE_DIR / "data" / "drivegraph", _NORTH_AMERICA_BOXES),
    DriveRegion("New Zealand", BASE_DIR / "data" / "drivegraph-nz", _NEW_ZEALAND_BOXES),
)


# A planet graph (docs/world-graph-plan.md). When installed it serves every
# search, and the regional graphs above are only a fallback.
WORLD_REGION = DriveRegion(
    "World", BASE_DIR / "data" / "drivegraph-world", ((-90.0, 90.0, -180.0, 180.0),)
)


def driving_region(lat: float, lon: float) -> DriveRegion | None:
    """The drive-time region covering (lat, lon), if any."""
    if (WORLD_REGION.graph_dir / "meta.json").exists():
        return WORLD_REGION
    return next((r for r in DRIVE_REGIONS if r.contains(lat, lon)), None)


def is_in_supported_driving_region(lat: float, lon: float) -> bool:
    """Whether (lat, lon) falls within a drive-time graph's coverage."""
    return driving_region(lat, lon) is not None


_SUPPORTED_REGIONS_TEXT = " and ".join(r.name for r in DRIVE_REGIONS)


class DriveTimeUnavailable(Exception):
    """The region's drive-time graph isn't installed on this server."""


# Road positions of each region's hotspots, computed once per process:
# region name -> (graph, ids, access points).
_hotspot_positions: dict[str, tuple[DriveTimeGraph, np.ndarray, HotspotAccess]] = {}
_hotspot_positions_lock = threading.Lock()


def _get_hotspot_positions(
    region: DriveRegion,
) -> tuple[DriveTimeGraph, np.ndarray, HotspotAccess]:
    cached = _hotspot_positions.get(region.name)
    if cached is None:
        with _hotspot_positions_lock:
            cached = _hotspot_positions.get(region.name)
            if cached is None:
                graph = get_graph(region.graph_dir)
                if graph is None:
                    raise DriveTimeUnavailable(region.name)
                con = get_cursor()
                try:
                    rows = con.execute(
                        "SELECT locality_id, latitude, longitude FROM hotspots"
                    ).fetchall()
                finally:
                    con.close()
                rows = [r for r in rows if region.contains(r[1], r[2])]
                ids = np.array([r[0] for r in rows], np.int64)
                lats = np.array([r[1] for r in rows], np.float64)
                lons = np.array([r[2] for r in rows], np.float64)
                cached = (graph, ids, graph.hotspot_positions(ids, lats, lons))
                _hotspot_positions[region.name] = cached
    return cached


# Off-road distances shorter than this aren't worth showing (most hotspots are
# a few hundred metres from their road point - a park's centroid, a trailhead).
MIN_OFF_ROAD_KM_SHOWN = 1.0


@dataclass(frozen=True)
class DriveInfo:
    """How a hotspot is reached from the search center."""

    minutes: int  # travel time to the hotspot's access point (road, or ferry landing)
    off_road_km: float | None  # straight-line km from there, if worth showing
    by_ferry: bool  # the route crosses a ferry
    from_landing: bool = False  # the access point is a ferry landing, not a road


def drive_time_filter_hotspots(
    center_lat: float,
    center_lon: float,
    max_minutes: int,
) -> dict[int, DriveInfo]:
    """Hotspots within ``max_minutes`` drive of the center, by locality_id.

    One time-bounded Dijkstra search over the precomputed road graph (see
    drive_time.py) on the graph of the region covering the center; returns {}
    if the center isn't near a routable road. Raises DriveTimeUnavailable if
    that region's graph isn't installed.
    """
    region = driving_region(center_lat, center_lon)
    if region is None:
        return {}
    graph, ids, access = _get_hotspot_positions(region)
    reach = graph.reachable(center_lat, center_lon, max_minutes * 60, access)
    if reach is None:
        return {}
    found = np.flatnonzero(np.isfinite(reach.seconds))
    out = {}
    for i in found:
        km = float(reach.off_road_m[i]) / 1000
        out[int(ids[i])] = DriveInfo(
            minutes=max(1, round(float(reach.seconds[i]) / 60)),
            off_road_km=round(km, 1) if km >= MIN_OFF_ROAD_KM_SHOWN else None,
            by_ferry=bool(reach.by_ferry[i]),
            from_landing=bool(reach.via_landing[i]),
        )
    return out


def _drive_fields(info: DriveInfo | None) -> dict:
    """Per-hotspot drive details for a driving-time search's results."""
    if info is None:
        return {}
    return {"drive_minutes": info.minutes, "off_road_km": info.off_road_km,
            "by_ferry": info.by_ferry, "from_landing": info.from_landing}


@app.post("/api/optimize")
def run_optimization(req: OptimizeRequest):
    """Run the hotspot optimization.

    The client sends the user's life list (species names) along with
    the search parameters. No user data is stored on the server.
    """
    locality_ids = None
    drive_info: dict[int, DriveInfo] = {}
    if (
        req.center_lat is not None
        and req.center_lon is not None
        and req.max_driving_minutes is not None
    ):
        if not is_in_supported_driving_region(req.center_lat, req.center_lon):
            raise HTTPException(
                status_code=422,
                detail="Driving-time filtering isn't supported for this location yet "
                       f"(currently limited to {_SUPPORTED_REGIONS_TEXT}).",
            )
        try:
            drive_info = drive_time_filter_hotspots(
                req.center_lat, req.center_lon, req.max_driving_minutes
            )
        except DriveTimeUnavailable:
            raise HTTPException(
                status_code=503,
                detail="Driving-time search is temporarily unavailable.",
            ) from None
        locality_ids = list(drive_info)
        if not locality_ids:
            return {
                "total_expected_lifers": 0,
                "num_candidate_hotspots": 0,
                "num_potential_lifers": 0,
                "date_range": [req.start_date.isoformat(), req.end_date.isoformat()],
                "geographic_filter": f"Within {req.max_driving_minutes} min drive",
                "hotspots": [],
                "species_combined_probs": [],
                "has_more": False,
            }

    con = get_cursor()
    try:
        result = optimize_hotspots(
            con,
            life_list_names=req.life_list,
            start_date=req.start_date,
            end_date=req.end_date,
            k=req.k,
            offset=req.offset,
            state_counties=(
                [(sc.state, sc.county) for sc in req.state_counties] if req.state_counties else None
            ),
            states=req.states,
            countries=req.countries or ([req.country] if req.country else None),
            locality_ids=locality_ids,
            target_species=req.target_species,
            exclude_locality_ids=req.exclude_locality_ids,
            confidence=req.confidence,
            recent_years=req.recent_years,
            exclude_synthetic=req.exclude_synthetic,
        )
    except RecentDataUnavailable as e:
        raise HTTPException(status_code=422, detail="Recent-years data isn't available yet.") from e
    except Exception as e:
        logger.exception("Optimization failed")
        raise HTTPException(
            status_code=500, detail="Search failed. Try a smaller area or date range."
        ) from e
    finally:
        con.close()

    hotspots = [
        {
            "rank": h.rank,
            "locality": h.locality,
            "locality_id": h.locality_id,
            "latitude": h.latitude,
            "longitude": h.longitude,
            "county": h.county,
            "state": h.state,
            "synthetic": h.synthetic,
            "marginal_gain": round(h.marginal_gain, 2),
            "cumulative_expected": round(h.cumulative_expected, 2),
            "target_species": [
                {"common_name": sp.common_name, "probability": round(sp.probability, 4)}
                for sp in h.target_species
            ],
            **_drive_fields(drive_info.get(h.locality_id)),
        }
        for h in result.selected_hotspots
    ]

    hotspots = [h for h in hotspots if h["target_species"]]
    for i, h in enumerate(hotspots):
        h["rank"] = req.offset + i + 1

    if req.include_recent:
        hotspots = add_recent_observations(hotspots)

    return {
        "total_expected_lifers": round(result.total_expected_lifers, 2),
        "num_candidate_hotspots": result.num_candidate_hotspots,
        "num_potential_lifers": result.num_potential_lifers,
        "date_range": [result.date_range[0].isoformat(), result.date_range[1].isoformat()],
        "geographic_filter": result.geographic_filter,
        "hotspots": hotspots,
        "species_combined_probs": [
            {"common_name": sp.common_name, "probability": round(sp.probability, 4)}
            for sp in result.species_combined_probs
        ],
        "has_more": result.has_more,
    }


@app.get("/api/search-hotspots")
def search_hotspots(
    q: str,
    country: str | None = None,
    countries: Annotated[list[str] | None, Query()] = None,
    states: str | None = None,
    state_counties: str | None = None,
    exclude_synthetic: bool = False,
):
    """Search hotspots by name for autocomplete.

    Repeat countries to search several (some country names contain commas). It
    takes precedence over country. states is comma-separated. exclude_synthetic
    leaves out synthetic hotspots, as in /api/optimize.
    """
    if len(q) < 2:
        return []

    params = [f"%{q}%"]
    country_list = countries or ([country] if country else [])
    country_filter = f"country IN ({', '.join('?' for _ in country_list)})"

    geo_filter = "1=1"
    if state_counties:
        pairs = []
        for pair in state_counties.split(","):
            parts = pair.split("|")
            if len(parts) == 2:
                pairs.append("(state = ? AND county = ?)")
                params.extend(parts)
        if pairs:
            geo_filter = f"({' OR '.join(pairs)})"
    elif states:
        state_list = states.split(",")
        placeholders = ", ".join("?" for _ in state_list)
        geo_filter = f"state IN ({placeholders})"
        params.extend(state_list)
        if country_list:
            geo_filter += f" AND {country_filter}"
            params.extend(country_list)
    elif country_list:
        geo_filter = country_filter
        params.extend(country_list)

    con = get_cursor()
    try:
        if exclude_synthetic and "synthetic" in table_columns(con, "hotspots"):
            geo_filter += " AND NOT COALESCE(synthetic, false)"
        rows = con.execute(
            f"SELECT locality_id, locality, latitude, longitude, county, state "
            f"FROM hotspots WHERE locality ILIKE ? AND {geo_filter} "
            f"ORDER BY locality",
            params,
        ).fetchall()
    finally:
        con.close()

    return [
        {
            "locality_id": r[0],
            "locality": r[1],
            "latitude": r[2],
            "longitude": r[3],
            "county": r[4],
            "state": r[5],
        }
        for r in rows
    ]


class HotspotDetailRequest(BaseModel):
    locality_id: int
    start_date: date
    end_date: date
    life_list: list[str] = []
    target_species: list[str] | None = None
    confidence: Confidence = DEFAULT_CONFIDENCE
    recent_years: RecentYears | None = None  # as in OptimizeRequest
    include_recent: bool = True  # as in OptimizeRequest


@app.post("/api/hotspot-details")
def get_hotspot_details(req: HotspotDetailRequest):
    """Fetch full species probability data for a single hotspot."""
    days_of_year = date_range_to_days_of_year(req.start_date, req.end_date)

    con = get_cursor()
    try:
        try:
            hotspot_info, prob_matrix, species_list = load_probability_matrix(
                con, days_of_year, req.life_list,
                locality_ids=[req.locality_id],
                target_species=req.target_species,
                confidence=req.confidence,
                recent_years=req.recent_years,
            )
        except RecentDataUnavailable as e:
            raise HTTPException(
                status_code=422, detail="Recent-years data isn't available yet.") from e
        basic_row = None
        if prob_matrix.size == 0:
            synthetic = "synthetic" if "synthetic" in table_columns(con, "hotspots") else "false"
            basic_row = con.execute(
                "SELECT locality_id, locality, latitude, longitude, county, state, "
                f"COALESCE({synthetic}, false) FROM hotspots WHERE locality_id = ?",
                [req.locality_id],
            ).fetchone()
    finally:
        con.close()

    if prob_matrix.size == 0:
        # No species data — return basic hotspot info
        if not basic_row:
            raise HTTPException(status_code=404, detail="Hotspot not found")
        return {
            "locality_id": basic_row[0],
            "locality": basic_row[1],
            "latitude": basic_row[2],
            "longitude": basic_row[3],
            "county": basic_row[4],
            "state": basic_row[5],
            "synthetic": bool(basic_row[6]),
            "target_species": [],
        }

    target_species = []
    for s_idx, sp_name in enumerate(species_list):
        p = float(prob_matrix[0, s_idx])
        if p >= 0.001:
            target_species.append({"common_name": sp_name, "probability": round(p, 4)})
    target_species.sort(key=lambda x: cast(float, x["probability"]), reverse=True)

    row = hotspot_info.iloc[0]
    result = {
        "locality_id": int(row["locality_id"]),
        "locality": row["locality"],
        "latitude": float(row["latitude"]),
        "longitude": float(row["longitude"]),
        "county": row["county"],
        "state": row["state"],
        "synthetic": bool(row["synthetic"]),
        "target_species": target_species,
    }

    if req.include_recent:
        result = add_recent_observations([result])[0]
    return result


# Serve the frontend
STATIC_DIR = BASE_DIR / "static"


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/index.html", methods=["GET", "HEAD"], include_in_schema=False)
def index() -> HTMLResponse:
    """The page, with a content hash in its script and stylesheet URLs.

    Cloudflare and browsers keep copies of those files for hours. A changed file
    gets a new URL, so a deploy never leaves anyone on the old one. The page
    itself has to be checked on every visit for that to work.
    """
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "styles.css"):
        digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:12]
        html = html.replace(f'"/{name}"', f'"/{name}?v={digest}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")

