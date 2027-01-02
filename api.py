import asyncio
import copy
import csv
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import tomllib
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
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

import route_planner
import search_log
from drive_time import DriveTimeGraph, HotspotAccess, Reach, RouteReach, get_graph
from hotspot_optimizer import (
    DEFAULT_CONFIDENCE,
    RecentDataUnavailable,
    date_range_to_days_of_year,
    load_probability_matrix,
    major_region_filter,
    major_regions,
    optimize_hotspots,
    table_columns,
)
from route_planner import RouteCandidate, RouteStop, plan_route

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
# FLEDGLING_DB points the app at another database. subnational1.csv is read from
# the same folder.
DB_PATH = os.environ.get("FLEDGLING_DB") or str(BASE_DIR / "data" / "combined.duckdb")

# DuckDB would keep up to 80% of the machine's memory, much of it pages it can
# read again. The biggest searches need under 300 MB, so this leaves room for
# two. Past this limit it uses temporary files instead. Its default place for
# those is next to the database, which the container mounts read-only.
DB_CONFIG: dict[str, str | bool | int | float | list[str]] = {
    "memory_limit": "600MB",
    "temp_directory": str(Path(tempfile.gettempdir()) / "fledgling-duckdb"),
}
DB_TEMP_LIMIT = "10GB"

EBIRD_API_KEY = os.environ["EBIRD_API_KEY"]

with open(BASE_DIR / "pyproject.toml", "rb") as f:
    VERSION: str = tomllib.load(f)["project"]["version"]


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    search_log.start_digests()
    threading.Thread(target=_prepare_drive_times, daemon=True).start()
    yield


app = FastAPI(title="Fledgling", version=VERSION, lifespan=_lifespan)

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
            _db = duckdb.connect(DB_PATH, read_only=True, config=DB_CONFIG)
            # DuckDB 1.4.5 ignores this one in config.
            _db.execute(f"SET max_temp_directory_size = '{DB_TEMP_LIMIT}'")
        return _db.cursor()


RecentYears = Literal[5, 10]


class StateCounty(BaseModel):
    state: str
    county: str


class MajorRegion(BaseModel):
    code: str
    name: str
    members: list[str]  # codes of countries and states, which don't overlap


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
    # A code from /api/major-regions, used when no other region is given.
    major_region: str | None = None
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

# How far around a synthetic hotspot to look for recent sightings.
NEARBY_KM = 1

# The recent-species endpoint's eBird requests run in their own threads. In the
# pool FastAPI runs the other endpoints in, a hanging eBird could use up every
# thread and block searches too.
_ebird_pool = ThreadPoolExecutor(max_workers=20, thread_name_prefix="ebird")


def recent_species_url(locality_id: int) -> str | None:
    """The eBird request for a hotspot's sightings in the last 30 days.

    Synthetic hotspots (negative ids) aren't on eBird, so theirs asks for
    everything reported within NEARBY_KM. None if one isn't in the database,
    such as in a trip saved before the hotspots were rebuilt.
    """
    if locality_id >= 0:
        return f"https://api.ebird.org/v2/data/obs/L{locality_id}/recent?back=30"
    con = get_cursor()
    try:
        row = con.execute(
            "SELECT latitude, longitude FROM hotspots WHERE locality_id = ?", [locality_id]
        ).fetchone()
    finally:
        con.close()
    if row is None:
        return None
    return (
        "https://api.ebird.org/v2/data/obs/geo/recent"
        f"?lat={row[0]}&lng={row[1]}&dist={NEARBY_KM}&back=30"
    )


def fetch_recent_species(locality_id: int) -> set[str] | None:
    """Fetch species recently observed at a hotspot from the eBird API, or
    near it if it's synthetic.

    Returns a set of common names, or None if the lookup failed.
    """
    try:
        url = recent_species_url(locality_id)
        if url is None:
            return None
        req = Request(url, headers={"X-eBirdApiToken": EBIRD_API_KEY})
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
    """Common names of the species reported at a hotspot in the last 30 days,
    or within NEARBY_KM of it if it's synthetic."""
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


_search_areas_cache: dict[str, dict[str | None, list[str | None]]] | None = None


@app.get("/api/major-regions")
def get_major_regions() -> list[MajorRegion]:
    """Our own regions above countries (Lower 48, ABA Area), by name. Empty on
    a database built before they existed."""
    con = get_cursor()
    try:
        return [MajorRegion(**region) for region in major_regions(con)]
    finally:
        con.close()


def find_major_region(con: duckdb.DuckDBPyConnection, code: str) -> dict:
    region = next((r for r in major_regions(con) if r["code"] == code), None)
    if region is None:
        raise HTTPException(status_code=422, detail="This region isn't available.")
    return region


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
                    boxes = " OR ".join(
                        "(latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?)"
                        for _ in region.boxes)
                    rows = con.execute(
                        f"SELECT locality_id, latitude, longitude FROM hotspots WHERE {boxes}",
                        [x for box in region.boxes for x in box],
                    ).fetchnumpy()
                finally:
                    con.close()
                ids = np.asarray(rows["locality_id"], np.int64)
                lats = np.asarray(rows["latitude"], np.float64)
                lons = np.asarray(rows["longitude"], np.float64)
                access = graph.hotspot_positions(ids, lats, lons)
                graph.prepare(access)
                cached = (graph, ids, access)
                _hotspot_positions[region.name] = cached
    return cached


def _prepare_drive_times() -> None:
    """Open the road graphs and place their hotspots as the server starts, so
    the first search after a restart doesn't wait for it."""
    installed = [r for r in (WORLD_REGION, *DRIVE_REGIONS)
                 if (r.graph_dir / "meta.json").exists()]
    for region in installed[:1] if WORLD_REGION in installed else installed:
        try:
            _get_hotspot_positions(region)
        except Exception:  # the search itself reports what's wrong
            logger.exception("Couldn't prepare drive times for %s", region.name)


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
) -> Mapping[int, DriveInfo]:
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
    return ByHotspot({i: int(row) for i, row in zip(ids[found].tolist(), found, strict=True)},
                     lambda row: _drive_info(reach.seconds, reach, row))


class ByHotspot[T](Mapping[int, T]):
    """What a search found per locality_id, worked out from its arrays only for
    the hotspots asked about: a long search reaches over 100,000."""

    def __init__(self, index: dict[int, int], make: Callable[[int], T]):
        self.index, self.make = index, make  # locality_id -> row, row -> value

    def __getitem__(self, locality_id: int) -> T:
        return self.make(self.index[locality_id])

    def __iter__(self) -> Iterator[int]:
        return iter(self.index)

    def __len__(self) -> int:
        return len(self.index)


def _drive_info(seconds: np.ndarray, reach: Reach | RouteReach, row: int) -> DriveInfo:
    """How a hotspot is reached, ``seconds`` from the start."""
    km = float(reach.off_road_m[row]) / 1000
    return DriveInfo(
        minutes=max(1, round(float(seconds[row]) / 60)),
        off_road_km=round(km, 1) if km >= MIN_OFF_ROAD_KM_SHOWN else None,
        by_ferry=bool(reach.by_ferry[row]),
        from_landing=bool(reach.via_landing[row]),
    )


def _drive_fields(info: DriveInfo | None) -> dict:
    """Per-hotspot drive details for a driving-time search's results."""
    if info is None:
        return {}
    return {"drive_minutes": info.minutes, "off_road_km": info.off_road_km,
            "by_ferry": info.by_ferry, "from_landing": info.from_landing}


def _area_type(req: OptimizeRequest) -> str:
    """The kind of area a search covers, for the search log."""
    if req.max_driving_minutes is not None and None not in (req.center_lat, req.center_lon):
        return f"{req.max_driving_minutes} min drive"
    if req.state_counties:
        return "county" if len(req.state_counties) == 1 else "several counties"
    if req.states:
        return "state" if len(req.states) == 1 else "several states"
    if countries := req.countries or ([req.country] if req.country else []):
        return "country" if len(countries) == 1 else "several countries"
    return "major region" if req.major_region else "everywhere"


@app.post("/api/optimize")
@search_log.logged("hotspots", _area_type)
def run_optimization(req: OptimizeRequest):
    """Run the hotspot optimization.

    The client sends the user's life list (species names) along with
    the search parameters. The life list is never stored on the server;
    search_log records the other parameters and how the search went.
    """
    locality_ids = None
    drive_info: Mapping[int, DriveInfo] = {}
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
        locality_ids = np.fromiter(drive_info, np.int64, len(drive_info))
        if not len(locality_ids):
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
        major_region = find_major_region(con, req.major_region) if req.major_region else None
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
            major_region=major_region,
        )
    except HTTPException:
        raise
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


class PinnedStop(BaseModel):
    locality_id: int
    # The stay the user set, in minutes; leave out to let the optimizer pick it.
    stay_minutes: int | None = Field(default=None, ge=1, le=600)


class RoutePlanRequest(BaseModel):
    life_list: list[str] = []
    start_date: date
    end_date: date
    origin_lat: float
    origin_lon: float
    destination_lat: float
    destination_lon: float
    # Total extra time for every stop together, on top of the direct drive:
    # the detours, a few minutes per stop to park, and the time birding.
    extra_minutes: int = Field(ge=1, le=720)
    max_stops: int | None = Field(default=None, ge=1, le=20)  # None: what the time allows
    # Stops the user kept (their time comes out of the budget first) and
    # removed, for swapping stops in and out and setting their stays.
    pinned_stops: list[PinnedStop] = []
    exclude_locality_ids: list[int] = []
    target_species: list[str] | None = None
    confidence: Confidence = DEFAULT_CONFIDENCE
    recent_years: RecentYears | None = None  # as in OptimizeRequest
    exclude_synthetic: bool = False  # as in OptimizeRequest
    include_recent: bool = True  # as in OptimizeRequest; stops only, not alternatives


# Drive times between nearby hotspots, for stops near each other: searches go
# this far, enough for route_planner.PAIR_RADIUS_M on slow roads.
PAIR_SEARCH_SECONDS = 25 * 60.0


@dataclass(frozen=True)
class RouteDetours:
    direct_seconds: float
    # locality_id -> (drive times, how it's reached)
    hotspots: Mapping[int, tuple[RouteCandidate, DriveInfo]]
    direct_by_ferry: bool = False
    # (from, to) locality_id -> (seconds, by ferry) for nearby hotspots, or None
    drive_between: "DriveBetweenHotspots | None" = None
    # locality_ids, seconds from the origin and to the destination, in the
    # order of ``hotspots``.
    drive_times: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None


class DriveBetweenHotspots:
    """Drive times between hotspots near each other, searched on first use.

    A search out from a hotspot gives the times from it to the others; once
    a hotspot is a stop, a search back to it gives the times to it as well.
    ``set_nearby`` says which hotspots each one will be asked about with, so
    its searches can stop when they have those. Without it they cover
    everything in ``ids``, up to ``PAIR_SEARCH_SECONDS``.

    One of these serves one request. ``again`` makes one for a later request
    about the same hotspots, which shares the times found so far.
    """

    def __init__(self, graph: DriveTimeGraph, index: dict[int, int], access: HotspotAccess):
        self.graph, self.access = graph, access
        self.index = index  # locality_id -> row of access
        self._nearby: dict[int, list[int]] = {}
        # Hotspot -> the others' (seconds, by ferry), out from it and back to it.
        self._out: dict[int, dict[int, tuple[float, bool]]] = {}
        self._in: dict[int, dict[int, tuple[float, bool]]] = {}
        # (hotspot, back to it?) -> the same for every other one searched for,
        # None if it's too far. Entries are replaced, never changed.
        self._found: dict[tuple[int, bool], dict[int, tuple[float, bool] | None]] = {}

    def again(self) -> "DriveBetweenHotspots":
        other = copy.copy(self)
        other._nearby, other._out, other._in = {}, {}, {}
        return other

    def set_nearby(self, nearby: dict[int, list[int]]) -> None:
        self._nearby = nearby

    def _times(self, lid: int, reverse: bool) -> dict[int, tuple[float, bool]]:
        cache = self._in if reverse else self._out
        if lid not in cache:
            others = [i for i in self._nearby.get(lid, self.index) if i in self.index and i != lid]
            found = self._found.get((lid, reverse), {})
            if lid in self.index and not all(i in found for i in others):
                rows = np.array([self.index[lid]] + [self.index[i] for i in others])
                reach = self.graph.hotspot_times(self.access.subset(rows), 0,
                                                 PAIR_SEARCH_SECONDS, reverse)
                found = dict.fromkeys(others) if reach is None else {
                    i: (float(s), bool(f)) if np.isfinite(s) else None
                    for i, s, f in zip(others, reach.seconds[1:], reach.by_ferry[1:],
                                       strict=True)}
                self._found[lid, reverse] = {**self._found.get((lid, reverse), {}), **found}
            cache[lid] = {i: t for i in others if (t := found.get(i)) is not None}
        return cache[lid]

    def prepare(self, lid: int) -> None:
        """Search out from and back to a hotspot that will be asked about often."""
        self._times(lid, False)
        self._times(lid, True)

    def __call__(self, a: int, b: int) -> tuple[float, bool] | None:
        if a == b:
            return 0.0, False
        if a in self._out or b not in self._in:
            return self._times(a, False).get(b)
        return self._times(b, True).get(a)


class RouteMemory:
    """The last few routes' hotspots, so that leaving one out and planning
    again doesn't repeat the road search.

    This holds exactly where people are driving from and to, so it stays in
    this process's memory: never on disk, in the database or in the logs (the
    search log has the ends rounded). Each
    route is deleted ``seconds`` after its search, whether or not another
    request comes in. The oldest go sooner if there are more than
    ``max_hotspots`` in all (roughly 0.3 KB each).
    """

    def __init__(self, seconds: float = 300, max_hotspots: int = 300_000):
        self.seconds, self.max_hotspots = seconds, max_hotspots
        self._lock = threading.Lock()
        self._routes: dict[tuple, tuple[RouteDetours, threading.Timer]] = {}

    def get(self, key: tuple) -> RouteDetours | None:
        with self._lock:
            kept = self._routes.get(key)
        if kept is None:
            return None
        found = kept[0]
        return replace(found, drive_between=found.drive_between and found.drive_between.again())

    def put(self, key: tuple, found: RouteDetours) -> None:
        if len(found.hotspots) > self.max_hotspots:
            return
        timer = threading.Timer(self.seconds, self._expire, (key, found))
        timer.daemon = True
        with self._lock:
            self._drop(key)
            self._routes[key] = (found, timer)
            while sum(len(f.hotspots) for f, _ in self._routes.values()) > self.max_hotspots:
                self._drop(next(iter(self._routes)))
        timer.start()

    def _expire(self, key: tuple, found: RouteDetours) -> None:
        with self._lock:
            if key in self._routes and self._routes[key][0] is found:
                self._drop(key)

    def _drop(self, key: tuple) -> None:
        if key in self._routes:
            self._routes.pop(key)[1].cancel()


_route_memory = RouteMemory()


def route_detour_hotspots(
    origin: tuple[float, float], destination: tuple[float, float], extra_minutes: float,
) -> RouteDetours | None:
    """Hotspots a stop at which adds at most ``extra_minutes`` of driving.

    None if either end isn't near a routable road or there's no drive between
    them. Raises DriveTimeUnavailable if the region's graph isn't installed or
    has no reversed graph.
    """
    region = driving_region(*origin)
    if region is None:
        return None
    graph, ids, access = _get_hotspot_positions(region)
    if not graph.has_reverse:
        raise DriveTimeUnavailable(region.name)
    key = (origin, destination, extra_minutes)
    if (known := _route_memory.get(key)) is not None:
        return known
    reach = graph.route_detours(*origin, *destination, extra_minutes * 60, access)
    if reach is None:
        return None
    near = np.flatnonzero(np.isfinite(reach.detour_seconds))
    reach = reach.subset(near)

    def values(row: int) -> tuple[RouteCandidate, DriveInfo]:
        info = _drive_info(reach.from_origin_seconds, reach, row)
        # A stop's own ferry flag is for a ferry the direct drive doesn't
        # already cross (that one gets the trip's ferry note).
        return RouteCandidate(float(reach.from_origin_seconds[row]),
                              float(reach.to_destination_seconds[row]),
                              info.by_ferry and not reach.direct_by_ferry), info

    index = {i: row for row, i in enumerate(ids[near].tolist())}
    found = RouteDetours(reach.direct_seconds, ByHotspot(index, values), reach.direct_by_ferry,
                         DriveBetweenHotspots(graph, index, access.subset(near)),
                         (ids[near], reach.from_origin_seconds, reach.to_destination_seconds))
    _route_memory.put(key, found)
    return found


class _Candidates(Mapping[int, RouteCandidate]):
    """A route's hotspots for the planner, without the ones left out."""

    def __init__(self, found: RouteDetours, excluded: set[int]):
        self.hotspots, self.excluded = found.hotspots, excluded
        self._times = found.drive_times

    def drive_times(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if self._times is None:
            drives = list(self.values())
            return (np.array(list(self), np.int64),
                    np.array([d.from_origin_seconds for d in drives]),
                    np.array([d.to_destination_seconds for d in drives]))
        keep = ~np.isin(self._times[0], np.array(sorted(self.excluded), np.int64))
        ids, out_s, back_s = (values[keep] for values in self._times)
        return ids, out_s, back_s

    def __getitem__(self, locality_id: int) -> RouteCandidate:
        if locality_id in self.excluded:
            raise KeyError(locality_id)
        return self.hotspots[locality_id][0]

    def __iter__(self) -> Iterator[int]:
        return (i for i in self.hotspots if i not in self.excluded)

    def __len__(self) -> int:
        return len(self.hotspots) - sum(i in self.hotspots for i in self.excluded)


def _species_fields(species) -> list[dict]:
    return [{"common_name": sp.common_name, "probability": round(sp.probability, 4)}
            for sp in species]


def _route_stop_fields(s: RouteStop, info: DriveInfo) -> dict:
    return {
        "locality": s.locality,
        "locality_id": s.locality_id,
        "latitude": s.latitude,
        "longitude": s.longitude,
        "county": s.county,
        "state": s.state,
        "synthetic": s.synthetic,
        "stay_minutes": s.stay_minutes,
        "stay_fixed": s.stay_fixed,
        # What the stop takes from the budget (drive, parking and stay), and
        # the drive part of it.
        "added_minutes": round(s.added_seconds / 60),
        "detour_minutes": round(s.drive_seconds / 60),
        "minutes_from_start": round(s.from_origin_seconds / 60),
        "added_expected": round(s.added_expected, 2),
        "pinned": s.pinned,
        "target_species": _species_fields(s.target_species),
        "off_road_km": info.off_road_km,
        "by_ferry": s.by_ferry,
        "from_landing": info.from_landing,
    }


@app.post("/api/route-plan")
@search_log.logged("stops", lambda req: f"{req.extra_minutes} min extra")
def run_route_plan(req: RoutePlanRequest):
    """Suggest birding stops, and how long to stay at each, for a drive.

    Stops come back in driving order, within a total extra time for driving,
    parking and birding. To swap stops or change a stay, send the stops to
    keep as pinned_stops (with the stay, if the user set one) and the ones to
    drop as exclude_locality_ids; the rest of the plan is fitted around them.
    The exact route and the hotspots near it are only kept in memory, for five
    minutes, so that changing the plan is quick. search_log records the search
    with both ends rounded, and never the life list.
    """
    origin = (req.origin_lat, req.origin_lon)
    destination = (req.destination_lat, req.destination_lon)
    region = driving_region(*origin)
    if region is None or driving_region(*destination) != region:
        raise HTTPException(
            status_code=422,
            detail="Route planning needs both ends in one supported area "
                   f"(currently {_SUPPORTED_REGIONS_TEXT}).",
        )
    try:
        # Every stop takes time to park and bird, so that much can't go on driving.
        stop_minutes = 0.0 if req.pinned_stops else (
            route_planner.STOP_OVERHEAD_SECONDS / 60
            + route_planner.shortest_stay(req.extra_minutes))
        found = route_detour_hotspots(origin, destination,
                                      max(req.extra_minutes - stop_minutes, 1))
    except DriveTimeUnavailable:
        raise HTTPException(
            status_code=503, detail="Route planning is temporarily unavailable.",
        ) from None
    if found is None:
        raise HTTPException(status_code=422, detail="Couldn't find a drive between those places.")

    pinned = {p.locality_id: p.stay_minutes for p in req.pinned_stops}
    excluded = set(req.exclude_locality_ids) - set(pinned)
    candidates = _Candidates(found, excluded)
    result = None
    if candidates:
        con = get_cursor()
        try:
            result = plan_route(
                con, req.life_list, req.start_date, req.end_date, candidates,
                found.direct_seconds, req.extra_minutes * 60, req.max_stops,
                pinned=pinned, drive_between=found.drive_between,
                target_species=req.target_species, confidence=req.confidence,
                direct_by_ferry=found.direct_by_ferry, recent_years=req.recent_years,
                exclude_synthetic=req.exclude_synthetic,
            )
        except RecentDataUnavailable as e:
            raise HTTPException(
                status_code=422, detail="Recent-years data isn't available yet.") from e
        except Exception as e:
            logger.exception("Route planning failed")
            raise HTTPException(
                status_code=500, detail="Route planning failed. Try a shorter extra time.",
            ) from e
        finally:
            con.close()

    def fields(s: RouteStop) -> dict:
        return _route_stop_fields(s, found.hotspots[s.locality_id][1])

    stops = [fields(s) for s in result.stops] if result else []
    if req.include_recent and stops:
        stops = add_recent_observations(stops)
    return {
        "direct_minutes": round(found.direct_seconds / 60),
        "extra_minutes": req.extra_minutes,
        "extra_minutes_used": round(result.used_seconds / 60) if result else 0,
        "drive_minutes_added": round(result.drive_seconds / 60) if result else 0,
        "stop_overhead_minutes": round(route_planner.STOP_OVERHEAD_SECONDS / 60),
        # A ferry anywhere: the direct drive, or the way to or from a stop.
        "ferry_on_route": result.ferry_on_route if result else found.direct_by_ferry,
        "total_expected_lifers": round(result.total_expected, 2) if result else 0,
        "num_candidate_hotspots": result.num_candidate_hotspots if result else 0,
        "num_potential_lifers": result.num_potential_lifers if result else 0,
        "date_range": [req.start_date.isoformat(), req.end_date.isoformat()],
        "stops": stops,
        "alternatives": [
            {**fields(s), "fits": s.fits} for s in result.alternatives
        ] if result else [],
        "species_combined_probs": _species_fields(result.species_combined_probs)
        if result else [],
    }


@app.get("/api/search-hotspots")
def search_hotspots(
    q: str,
    country: str | None = None,
    countries: Annotated[list[str] | None, Query()] = None,
    states: str | None = None,
    state_counties: str | None = None,
    exclude_synthetic: bool = False,
    major_region: str | None = None,
):
    """Search hotspots by name for autocomplete.

    Repeat countries to search several (some country names contain commas). It
    takes precedence over country. states is comma-separated. exclude_synthetic
    leaves out synthetic hotspots, and major_region is used when no other region
    is given, both as in /api/optimize.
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
        if major_region and geo_filter.startswith("1=1"):
            region_filter, region_params = major_region_filter(
                find_major_region(con, major_region)["members"], "hotspots")
            geo_filter += f" AND {region_filter}"
            params.extend(region_params)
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

