import duckdb
import numpy as np
import pytest

import coast_distance
import frequency_data_pipeline as fdp

real_load_edges = coast_distance.load_edges  # before conftest turns it off


def _ring(lon, lat, size):
    """The edges of a square `size` degrees across, centred on lon, lat."""
    corners = np.array([(-0.5, -0.5), (0.5, -0.5), (0.5, 0.5), (-0.5, 0.5)])
    ring = corners * size + (lon, lat)
    return np.hstack([ring, np.roll(ring, -1, axis=0)])


# A square island on the equator, and one across the date line, drawn past 180.
EDGES = np.concatenate([_ring(10, 0, 2), _ring(180, 0, 2)])


@pytest.mark.parametrize("lon, lat, km", [
    (10, 0, 0),
    (11.1, 0, 11.1),  # a tenth of a degree east of the coast
    (10, 1.5, 55.6),
    (179.5, 0, 0),
    (-179.5, 0, 0),
    (-178.9, 0, 11.1),
])
def test_km_offshore(lon, lat, km):
    got = coast_distance.km_offshore(np.array([lon]), np.array([lat]), EDGES)
    assert got[0] == pytest.approx(km, abs=0.1)


def _flags(rows, monkeypatch, edges):
    monkeypatch.setattr(coast_distance, "load_edges", lambda: edges)
    con = duckdb.connect()
    con.execute("CREATE TABLE hotspots (locality VARCHAR, longitude FLOAT, latitude FLOAT)")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, ?)", rows)
    fdp.apply_hotspot_flags(con)
    return {name for (name,) in con.execute(
        "SELECT locality FROM hotspots WHERE pelagic").fetchall()}


ROWS = [
    ("Monterey pelagic", 10, 0),  # by name, wherever it is
    ("Veatch Canyon", 11.05, 0),  # about 5.6 km out
    ("Tarifa", 11.05, 0),  # too near to go by distance alone
    ("The Corner", 11.5, 0),  # about 56 km out
    ("Monhegan Island", 11.5, 0),  # an island the coastline lacks
    ("Monhegan Island ferry", 11.5, 0),
    ("Canyon Rd.", 10, 0),
]


def test_flags_hotspots_at_sea(monkeypatch):
    assert _flags(ROWS, monkeypatch, EDGES) == {
        "Monterey pelagic", "Veatch Canyon", "The Corner", "Monhegan Island ferry"}


def test_goes_by_name_without_the_coastline(monkeypatch):
    assert _flags(ROWS, monkeypatch, None) == {"Monterey pelagic"}


@pytest.mark.skipif(coast_distance.coastline_dir() is None, reason="coastline not installed")
def test_real_coastline():
    edges = real_load_edges()
    assert edges is not None
    places = {"Denver": (-105, 39.7), "South Pole": (0, -89.5), "Lake Erie": (-81.5, 42.2),
              "Taveuni": (-179.97, -16.85), "Veatch Canyon": (-69.6, 39.95),
              "Gulf of Guinea": (0, 0)}
    lon, lat = np.array(list(places.values()), dtype=float).T
    km = dict(zip(places, coast_distance.km_offshore(lon, lat, edges), strict=True))
    assert [name for name, d in km.items() if d > 0] == ["Veatch Canyon", "Gulf of Guinea"]
    assert km["Veatch Canyon"] == pytest.approx(147.5, abs=2)
