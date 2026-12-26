"""The committed synthetic database must stay usable by the current code."""

import sys
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

import api

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from make_sample_data import DB_NAME, SAMPLE_DIR, build  # noqa: E402

SAMPLE_DB = str(SAMPLE_DIR / DB_NAME)
JUNE_WEEK = {"start_date": "2024-06-10", "end_date": "2024-06-17"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api, "DB_PATH", SAMPLE_DB)
    monkeypatch.setattr(api, "_db", None)
    monkeypatch.setattr(api, "_taxonomy_cache", None)
    monkeypatch.setattr(api, "_dataset_info_cache", None)
    monkeypatch.setattr(api, "fetch_recent_species", lambda locality_id: set())
    return TestClient(api.app)


def _contents(path):
    con = duckdb.connect(path, read_only=True)
    try:
        tables = ["hotspots", "taxa", "detection_counts", "species"]
        columns = {t: con.execute(f"DESCRIBE {t}").fetchall() for t in tables}
        rows = {
            t: con.execute(f"SELECT COUNT(*), BIT_XOR(HASH(t)) FROM {t} t").fetchone()
            for t in tables
        }
        return columns, rows
    finally:
        con.close()


def test_committed_database_matches_the_generator(tmp_path):
    # Fails when the pipeline's schema or the generator changes without
    # re-running scripts/make_sample_data.py.
    assert _contents(SAMPLE_DB) == _contents(str(build(tmp_path)))


def test_every_page_of_results_loads(client):
    found = []
    for offset in range(0, 40, 10):
        resp = client.post("/api/optimize", json={**JUNE_WEEK, "k": 10, "offset": offset})
        assert resp.status_code == 200
        found += resp.json()["hotspots"]
        assert resp.json()["has_more"] == (offset < 20)
    assert len({h["locality_id"] for h in found}) == len(found) == 30


def test_a_hotspot_has_at_least_40_species_all_year(client):
    for month in range(1, 13):
        resp = client.post(
            "/api/hotspot-details",
            json={
                "locality_id": 900_000_001,
                "start_date": f"2024-{month:02d}-10", "end_date": f"2024-{month:02d}-17",
            },
        )
        assert len(resp.json()["target_species"]) >= 40, month


def test_page_load_endpoints(client):
    assert set(client.get("/api/search-areas").json()) == {
        "United States", "Canada", "Mexico", "New Zealand"
    }
    assert client.get("/api/region-names").json()["US-VT"] == "Vermont"
    assert len(client.get("/api/species").json()) > 40
