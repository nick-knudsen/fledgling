import csv
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Literal, cast
from urllib.request import Request, urlopen

import duckdb
import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from drive_time import DriveTimeGraph, get_graph
from hotspot_optimizer import (
    DEFAULT_CONFIDENCE,
    date_range_to_days_of_year,
    load_probability_matrix,
    optimize_hotspots,
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = str(BASE_DIR / "data" / "combined.duckdb")

EBIRD_API_KEY = os.environ["EBIRD_API_KEY"]
# Precomputed road graph for driving-time search (scripts/build_drive_graph.py).
DRIVE_GRAPH_DIR = Path(os.environ.get("DRIVE_GRAPH_DIR", str(BASE_DIR / "data" / "drivegraph")))

app = FastAPI(title="Fledgling")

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


class StateCounty(BaseModel):
    state: str
    county: str


class OptimizeRequest(BaseModel):
    life_list: list[str] = []
    start_date: date
    end_date: date
    k: int = 5
    state_counties: list[StateCounty] | None = None
    states: list[str] | None = None
    country: str | None = None
    center_lat: float | None = None
    center_lon: float | None = None
    # Same range the UI allows (static/index.html #max-driving-minutes).
    max_driving_minutes: int | None = Field(default=None, ge=1, le=480)
    target_species: list[str] | None = None
    exclude_locality_ids: list[int] | None = None
    confidence: Confidence = DEFAULT_CONFIDENCE


def fetch_recent_species(locality_id: int) -> set[str]:
    """Fetch species recently observed at a hotspot from the eBird API.

    Returns a set of common names.
    """
    url = f"https://api.ebird.org/v2/data/obs/L{locality_id}/recent?back=30"
    req = Request(url, headers={"X-eBirdApiToken": EBIRD_API_KEY})
    try:
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
            return {obs["comName"] for obs in data}
    except Exception:
        return set()


def add_recent_observations(hotspots: list[dict]) -> list[dict]:
    """For each hotspot, check which target species were recently observed."""
    locality_ids = [h["locality_id"] for h in hotspots]

    with ThreadPoolExecutor(max_workers=5) as pool:
        recent_by_hotspot = dict(
            zip(locality_ids, pool.map(fetch_recent_species, locality_ids), strict=True)
        )

    for h in hotspots:
        recent = recent_by_hotspot.get(h["locality_id"], set())
        for sp in h["target_species"]:
            sp["recently_observed"] = sp["common_name"] in recent

    return hotspots


@app.get("/api/region-names")
def get_region_names():
    """Return a mapping of eBird region codes to display names."""
    lookup = {}
    with open(BASE_DIR / "data" / "subnational1.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            code = row["country_code"]
            lookup[code] = row["country_name"]
            sub_code = row["subnational1_code"]
            if sub_code and sub_code != f"{code}-":
                lookup[sub_code] = row["subnational1_name"]
    return lookup


@app.get("/api/search-areas")
def get_search_areas():
    """Return nested country/state/county hierarchy from the hotspots table."""
    con = get_cursor()
    try:
        rows = con.execute(
            "SELECT DISTINCT country, state, county FROM hotspots ORDER BY country, state, county"
        ).fetchall()
        result: dict[str, dict[str | None, list[str | None]]] = {}
        for country, state, county in rows:
            result.setdefault(country, {}).setdefault(state, []).append(county)
        return result
    finally:
        con.close()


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


# North America bounding boxes for the drive-time graph's coverage,
# derived from the Geofabrik north-america-latest .poly extent (fetched
# 2026-09-02). Covers CONUS, Alaska (mainland), Hawaii, Puerto Rico, Canada,
# and Mexico. Known gaps, not solved here: the western Aleutian islands cross
# the antimeridian (positive longitude past 180°) and aren't representable by
# a plain (min_lon, max_lon) box; Greenland is present in the underlying OSM
# extract but isn't worth a dedicated box given near-zero relevance - both
# will 422 as out-of-region even though the graph could theoretically answer
# them.
_NORTH_AMERICA_BOXES = [
    (24.5, 49.5, -125.0, -66.9),    # CONUS
    (51.0, 71.5, -180.0, -129.0),   # Alaska (mainland)
    (18.5, 22.5, -161.0, -154.5),   # Hawaii
    (17.8, 18.6, -67.5, -65.2),     # Puerto Rico
    (41.6, 83.5, -141.0, -52.6),    # Canada
    (14.5, 32.7, -118.4, -86.7),    # Mexico
]


def is_in_supported_driving_region(lat: float, lon: float) -> bool:
    """Whether (lat, lon) falls within the drive-time graph's coverage."""
    return any(
        min_lat <= lat <= max_lat and min_lon <= lon <= max_lon
        for min_lat, max_lat, min_lon, max_lon in _NORTH_AMERICA_BOXES
    )


class DriveTimeUnavailable(Exception):
    """The drive-time graph isn't installed on this server."""


# Hotspot road positions, computed once per process: (graph, ids, positions).
_hotspot_positions: tuple[DriveTimeGraph, np.ndarray, tuple] | None = None
_hotspot_positions_lock = threading.Lock()


def _get_hotspot_positions() -> tuple[DriveTimeGraph, np.ndarray, tuple]:
    global _hotspot_positions
    if _hotspot_positions is None:
        with _hotspot_positions_lock:
            if _hotspot_positions is None:
                graph = get_graph(DRIVE_GRAPH_DIR)
                if graph is None:
                    raise DriveTimeUnavailable
                con = get_cursor()
                try:
                    rows = con.execute(
                        "SELECT locality_id, latitude, longitude FROM hotspots"
                    ).fetchall()
                finally:
                    con.close()
                ids = np.array([r[0] for r in rows], np.int64)
                lats = np.array([r[1] for r in rows], np.float64)
                lons = np.array([r[2] for r in rows], np.float64)
                _hotspot_positions = (graph, ids, graph.hotspot_positions(ids, lats, lons))
    return _hotspot_positions


def drive_time_filter_hotspots(
    center_lat: float,
    center_lon: float,
    max_minutes: int,
) -> list[int]:
    """locality_ids of hotspots within ``max_minutes`` drive of the center.

    One time-bounded Dijkstra search over the precomputed road graph (see
    drive_time.py); returns [] if the center isn't near a routable road.
    """
    graph, ids, positions = _get_hotspot_positions()
    times = graph.reachable(center_lat, center_lon, max_minutes * 60, *positions)
    if times is None:
        return []
    return ids[np.isfinite(times)].tolist()


@app.post("/api/optimize")
def run_optimization(req: OptimizeRequest):
    """Run the hotspot optimization.

    The client sends the user's life list (species names) along with
    the search parameters. No user data is stored on the server.
    """
    locality_ids = None
    if (
        req.center_lat is not None
        and req.center_lon is not None
        and req.max_driving_minutes is not None
    ):
        if not is_in_supported_driving_region(req.center_lat, req.center_lon):
            raise HTTPException(
                status_code=422,
                detail="Driving-time filtering isn't supported for this location yet "
                       "(currently limited to North America).",
            )
        try:
            locality_ids = drive_time_filter_hotspots(
                req.center_lat, req.center_lon, req.max_driving_minutes
            )
        except DriveTimeUnavailable:
            raise HTTPException(
                status_code=503,
                detail="Driving-time search is temporarily unavailable.",
            ) from None
        if not locality_ids:
            return {
                "total_expected_lifers": 0,
                "num_candidate_hotspots": 0,
                "num_potential_lifers": 0,
                "date_range": [req.start_date.isoformat(), req.end_date.isoformat()],
                "geographic_filter": f"Within {req.max_driving_minutes} min drive",
                "hotspots": [],
                "species_combined_probs": [],
            }

    con = get_cursor()
    try:
        result = optimize_hotspots(
            con,
            life_list_names=req.life_list,
            start_date=req.start_date,
            end_date=req.end_date,
            k=req.k,
            state_counties=(
                [(sc.state, sc.county) for sc in req.state_counties] if req.state_counties else None
            ),
            states=req.states,
            country=req.country,
            locality_ids=locality_ids,
            target_species=req.target_species,
            exclude_locality_ids=req.exclude_locality_ids,
            confidence=req.confidence,
        )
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
            "marginal_gain": round(h.marginal_gain, 2),
            "cumulative_expected": round(h.cumulative_expected, 2),
            "target_species": [
                {"common_name": sp.common_name, "probability": round(sp.probability, 4)}
                for sp in h.target_species
            ],
        }
        for h in result.selected_hotspots
    ]

    hotspots = [h for h in hotspots if h["target_species"]]
    for i, h in enumerate(hotspots):
        h["rank"] = i + 1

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
    }


@app.get("/api/search-hotspots")
def search_hotspots(
    q: str,
    country: str | None = None,
    states: str | None = None,
    state_counties: str | None = None,
):
    """Search hotspots by name for autocomplete."""
    if len(q) < 2:
        return []

    params = [f"%{q}%"]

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
        if country:
            geo_filter += " AND country = ?"
            params.append(country)
    elif country:
        geo_filter = "country = ?"
        params.append(country)

    con = get_cursor()
    try:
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


@app.post("/api/hotspot-details")
def get_hotspot_details(req: HotspotDetailRequest):
    """Fetch full species probability data for a single hotspot."""
    days_of_year = date_range_to_days_of_year(req.start_date, req.end_date)

    con = get_cursor()
    try:
        hotspot_info, prob_matrix, species_list = load_probability_matrix(
            con, days_of_year, req.life_list,
            locality_ids=[req.locality_id],
            target_species=req.target_species,
            confidence=req.confidence,
        )
        basic_row = None
        if prob_matrix.size == 0:
            basic_row = con.execute(
                "SELECT locality_id, locality, latitude, longitude, county, state "
                "FROM hotspots WHERE locality_id = ?",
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
        "target_species": target_species,
    }

    result = add_recent_observations([result])[0]
    return result


# Serve the frontend
app.mount("/", StaticFiles(directory=str(BASE_DIR / "static"), html=True), name="static")

