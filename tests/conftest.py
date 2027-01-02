import math
import os
from collections.abc import Iterator
from statistics import NormalDist

import duckdb
import numpy as np
import pytest

import coast_distance

# api.py reads this at import time (module-level `os.environ["EBIRD_API_KEY"]`),
# so it must be set before anything imports api - setdefault so a real key in
# the environment (if any) isn't clobbered.
os.environ.setdefault("EBIRD_API_KEY", "test-key")


@pytest.fixture(autouse=True)
def no_coastline(monkeypatch):
    """The real coastline takes seconds to load, so only the tests of it do."""
    monkeypatch.setattr(coast_distance, "load_edges", lambda: None)


# Hotspots span two states (VT, NH) and one country (US), with distinct
# checklist totals so ORDER BY total_checklists DESC is deterministic.
HOTSPOTS = [
    # locality_id, locality, latitude, longitude, county, state, country, total_checklists
    (1, "Hotspot A", 40.0, -70.0, "County1", "VT", "US", 100),
    (2, "Hotspot B", 41.0, -71.0, "County1", "VT", "US", 80),
    (3, "Hotspot C", 42.0, -72.0, "County2", "NH", "US", 50),
]

# All observations fall on day_of_year=100 so a date range covering that day
# picks them all up without needing to model the rolling window. Every
# hotspot has n=10 checklists in the window; k is the detection count.
DAY_OF_YEAR = 100
N_CHECKLISTS = 10
DETECTION_COUNTS = [
    # locality_id, common_name, k
    (1, "American Robin", 9),
    (1, "Blue Jay", 5),
    (2, "American Robin", 3),
    (2, "Cedar Waxwing", 8),
    (3, "Blue Jay", 6),
    (3, "Cedar Waxwing", 2),
]
TAXA = ["American Robin", "Blue Jay", "Cedar Waxwing"]


def wilson_lower_bound(k: int, n: int, confidence: int = 90) -> float:
    """Reference Wilson lower bound, written independently of the SQL version."""
    z = NormalDist().inv_cdf(0.5 + confidence / 200)
    p = k / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - margin) / (1 + z * z / n)


def expected_prob(locality_id: int, common_name: str, confidence: int = 90) -> float:
    """Detection probability the fixture data should produce (0 if undetected)."""
    for lid, name, k in DETECTION_COUNTS:
        if lid == locality_id and name == common_name:
            return wilson_lower_bound(k, N_CHECKLISTS, confidence)
    return 0.0


def expected_matrix(
    locality_ids: list[int], species: list[str], confidence: int = 90
) -> np.ndarray:
    return np.array(
        [[expected_prob(lid, sp, confidence) for sp in species] for lid in locality_ids]
    )


# One non-species category row to verify /api/species filters it out.
SPECIES: list[tuple[str, str, str, str, float, list[str], list[str], list[str]]] = [
    # species_code, common_name, scientific_name, category, taxon_order,
    # banding_codes, com_name_codes, sci_name_codes
    ("amerob", "American Robin", "Turdus migratorius", "species", 1.0, [], [], []),
    ("blujay", "Blue Jay", "Cyanocitta cristata", "species", 2.0, [], [], []),
    ("cedwax", "Cedar Waxwing", "Bombycilla cedrorum", "species", 3.0, [], [], []),
    ("robin/x", "Robin sp.", "Turdus sp.", "spuh", 4.0, [], [], []),
]


def _populate(con: duckdb.DuckDBPyConnection) -> None:
    # Mirrors the serving layout written by frequency_data_pipeline.finalize_database.
    # hotspot_idx order deliberately differs from locality_id order so tests
    # catch any confusion between the two keys.
    con.execute("""
        CREATE TABLE hotspots (
            hotspot_idx UINTEGER,
            locality_id BIGINT,
            locality VARCHAR,
            latitude DOUBLE,
            longitude DOUBLE,
            county VARCHAR,
            state VARCHAR,
            country VARCHAR,
            total_checklists BIGINT
        )
    """)
    con.executemany(
        "INSERT INTO hotspots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(len(HOTSPOTS) - i, *row) for i, row in enumerate(HOTSPOTS)],
    )

    con.execute("CREATE TABLE taxa (species_idx USMALLINT, common_name VARCHAR)")
    con.executemany(
        "INSERT INTO taxa VALUES (?, ?)", [(i + 10, name) for i, name in enumerate(TAXA)]
    )

    con.execute("""
        CREATE TABLE detection_counts (
            day_of_year USMALLINT,
            hotspot_idx UINTEGER,
            species_idx USMALLINT,
            k UINTEGER,
            n UINTEGER
        )
    """)
    con.execute(
        """
        INSERT INTO detection_counts
        SELECT ?, h.hotspot_idx, t.species_idx, d.k, ?
        FROM (SELECT UNNEST(?) AS locality_id, UNNEST(?) AS common_name, UNNEST(?) AS k) d
        JOIN hotspots h USING (locality_id)
        JOIN taxa t USING (common_name)
        """,
        [
            DAY_OF_YEAR,
            N_CHECKLISTS,
            [lid for lid, _, _ in DETECTION_COUNTS],
            [name for _, name, _ in DETECTION_COUNTS],
            [k for _, _, k in DETECTION_COUNTS],
        ],
    )

    con.execute("""
        CREATE TABLE species (
            species_code VARCHAR,
            common_name VARCHAR,
            scientific_name VARCHAR,
            category VARCHAR,
            taxon_order DOUBLE,
            banding_codes VARCHAR[],
            com_name_codes VARCHAR[],
            sci_name_codes VARCHAR[]
        )
    """)
    con.executemany("INSERT INTO species VALUES (?, ?, ?, ?, ?, ?, ?, ?)", SPECIES)


@pytest.fixture
def sample_db_path(tmp_path) -> Iterator[str]:
    """Path to a small on-disk DuckDB file with known hotspots/detection-count data.

    File-based (not :memory:) because optimize_hotspots opens its own read-only
    connection to db_path, which needs to see data committed by a separate
    writer connection.
    """
    db_path = str(tmp_path / "test.duckdb")
    con = duckdb.connect(db_path)
    try:
        _populate(con)
    finally:
        con.close()
    yield db_path


@pytest.fixture
def sample_con() -> Iterator[duckdb.DuckDBPyConnection]:
    """In-memory DuckDB connection with the same fixture data, for tests that
    call load_probability_matrix directly with a connection they already hold.
    """
    con = duckdb.connect(":memory:")
    try:
        _populate(con)
        yield con
    finally:
        con.close()
