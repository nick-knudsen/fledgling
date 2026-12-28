"""Birding along a route: the aimed search kernel, route detours, stop fitting and the API."""

import json
import math
from datetime import date
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import api
import drive_time
from hotspot_optimizer import greedy_optimize
from route_planner import fit_stops, plan_route

# --- a synthetic graph, written straight to disk (no OSM build needed) -------


def _haversine(a, b):
    return drive_time._haversine_m(a[0], a[1], b[0], b[1])


def write_graph(d, coords, edges, hotspots):
    """A graph directory DriveTimeGraph can load.

    coords: [(lat, lon)] per node; edges: [(u, v, seconds)];
    hotspots: [(locality_id, u, v, tu, tv, two_way)].
    """
    d.mkdir(parents=True, exist_ok=True)
    n = len(coords)
    lat = np.array([c[0] for c in coords], np.float64)
    lon = np.array([c[1] for c in coords], np.float64)
    e = sorted(edges)
    eu = np.array([x[0] for x in e], np.int64)
    ev = np.array([x[1] for x in e], np.int64)
    ew = np.array([x[2] for x in e], np.float32)
    indptr = np.concatenate([[0], np.cumsum(np.bincount(eu, minlength=n))])
    ro = np.argsort(ev, kind="stable")
    rev_indptr = np.concatenate([[0], np.cumsum(np.bincount(ev, minlength=n))])
    cell_deg = 0.05
    lat0, lon0 = math.floor(lat.min()) - 1, math.floor(lon.min()) - 1
    n_rows = int(math.ceil((lat.max() + 1 - lat0) / cell_deg))
    n_cols = int(math.ceil((lon.max() + 1 - lon0) / cell_deg))
    cell = (np.floor((lat - lat0) / cell_deg).astype(np.int64) * n_cols
            + np.floor((lon - lon0) / cell_deg).astype(np.int64))
    snap_nodes = np.argsort(cell, kind="stable").astype(np.int32)
    cell_start = np.searchsorted(cell[snap_nodes], np.arange(n_rows * n_cols + 1))
    arrays = {
        "indptr": indptr, "indices": ev.astype(np.int32), "weights": ew,
        "edge_ferry": np.zeros(len(e), np.uint8), "landmass": np.zeros(n, np.int32),
        "rev_indptr": rev_indptr, "rev_indices": eu[ro].astype(np.int32),
        "rev_weights": ew[ro], "node_lat": lat, "node_lon": lon,
        "snap_nodes": snap_nodes, "snap_cell_start": cell_start.astype(np.int64),
    }
    for name, arr in arrays.items():
        np.save(d / f"{name}.npy", arr)
    (d / "meta.json").write_text(json.dumps({"snap_grid": {
        "lat0": lat0, "lon0": lon0, "cell_deg": cell_deg, "n_rows": n_rows, "n_cols": n_cols}}))
    k = len(hotspots)
    np.savez(
        d / "hotspots.npz",
        locality_id=np.array([h[0] for h in hotspots], np.int64),
        u=np.array([h[1] for h in hotspots], np.int32),
        v=np.array([h[2] for h in hotspots], np.int32),
        tu=np.array([h[3] for h in hotspots], np.float32),
        tv=np.array([h[4] for h in hotspots], np.float32),
        bwd=np.array([h[5] for h in hotspots], bool),
        snap_m=np.zeros(k, np.float32), land=np.full(k, -1, np.int32),
        land_sink=np.full(k, -1, np.int32), land_other_landmass=np.zeros(k, bool),
        road_landmass=np.zeros(k, np.int32), land_m=np.full(k, np.inf, np.float32),
    )
    return drive_time.DriveTimeGraph(d)


# A highway west to east (nodes 0-4, two-way, 100 km/h), a two-way spur north
# from node 2 to node 5, and a one-way spur from node 3 to a dead end at node 6.
#
#            5               (spur, two-way)
#            |
#   0 --- 1 --- 2 --- 3 --- 4
#                     |
#                     v
#                     6      (one-way: you can get there but not back)
HWY = [(44.0, -73.0 + 0.1 * i) for i in range(5)]
COORDS = [*HWY, (44.05, -72.8), (43.95, -72.7)]


def _secs(a, b, kmh):
    return _haversine(COORDS[a], COORDS[b]) / (kmh / 3.6)


EDGES = []
for i in range(4):
    t = _secs(i, i + 1, 100)
    EDGES += [(i, i + 1, t), (i + 1, i, t)]
SPUR = _secs(2, 5, 50)
EDGES += [(2, 5, SPUR), (5, 2, SPUR), (3, 6, _secs(3, 6, 50))]
HOTSPOTS = [
    (201, 1, 2, _secs(1, 2, 100) / 2, _secs(1, 2, 100) / 2, True),  # on the highway
    (202, 2, 5, SPUR, 0.0, True),  # end of the spur
    (203, 3, 6, _secs(3, 6, 50), 0.0, False),  # one-way dead end
]


@pytest.fixture
def route_graph(tmp_path):
    return write_graph(tmp_path / "graph", COORDS, EDGES, HOTSPOTS)


def _access(g):
    return g.hotspot_positions(np.array([h[0] for h in HOTSPOTS]), np.zeros(3), np.zeros(3))


def test_route_detours_cost_the_side_trip_and_respect_one_ways(route_graph):
    reach = route_graph.route_detours(*COORDS[0], *COORDS[4], 3600, _access(route_graph))
    assert reach is not None
    direct = sum(_secs(i, i + 1, 100) for i in range(4))
    assert reach.direct_seconds == pytest.approx(direct, rel=1e-4)
    on_road, spur, dead_end = reach.detour_seconds
    assert on_road == pytest.approx(0.0, abs=0.5)
    assert spur == pytest.approx(2 * SPUR, rel=1e-4)
    assert math.isinf(dead_end)  # reachable, but there's no way back
    assert reach.from_origin_seconds[1] == pytest.approx(
        _secs(0, 1, 100) + _secs(1, 2, 100) + SPUR, rel=1e-4)


def test_route_detours_leave_out_stops_over_the_budget(route_graph):
    reach = route_graph.route_detours(*COORDS[0], *COORDS[4], SPUR, _access(route_graph))
    assert reach is not None
    assert np.isfinite(reach.detour_seconds[0])
    assert math.isinf(reach.detour_seconds[1])  # costs 2 * SPUR


def test_route_detours_reversed_direction(route_graph):
    # East to west: the spur costs the same; the dead end is still out.
    reach = route_graph.route_detours(*COORDS[4], *COORDS[0], 3600, _access(route_graph))
    assert reach is not None
    assert reach.detour_seconds[1] == pytest.approx(2 * SPUR, rel=1e-4)
    assert math.isinf(reach.detour_seconds[2])


def test_route_detours_need_the_reversed_graph(route_graph):
    route_graph.has_reverse = False
    with pytest.raises(ValueError):
        route_graph.route_detours(*COORDS[0], *COORDS[4], 3600, _access(route_graph))


# --- the aimed search kernel ---------------------------------------------------


def _grid(n, seed=0):
    """A random two-way grid: n x n nodes ~1 km apart, 20-120 km/h edges."""
    rng = np.random.default_rng(seed)
    coords = [(44.0 + 0.009 * r, -73.0 + 0.0125 * c) for r in range(n) for c in range(n)]
    edges = []
    for r in range(n):
        for c in range(n):
            a = r * n + c
            for b in ([a + 1] if c + 1 < n else []) + ([a + n] if r + 1 < n else []):
                m = _haversine(coords[a], coords[b])
                edges += [(a, b, m / (rng.uniform(20, 120) / 3.6)),
                          (b, a, m / (rng.uniform(20, 120) / 3.6))]
    e = sorted(edges)
    n_nodes = n * n
    indptr = np.concatenate([[0], np.cumsum(np.bincount([x[0] for x in e], minlength=n_nodes))])
    return (coords, indptr, np.array([x[1] for x in e], np.int32),
            np.array([x[2] for x in e], np.float32), np.zeros(len(e), np.uint8))


def test_aimed_search_keeps_exact_times_inside_the_ellipse():
    coords, indptr, indices, weights, ferry = _grid(30)
    lat = np.array([c[0] for c in coords])
    lon = np.array([c[1] for c in coords])
    source, goal = 0, len(coords) - 1
    limit = np.float32(1800)
    plain = np.zeros(len(coords), np.float32)
    drive_time.bounded_dijkstra(indptr, indices, weights, ferry, source, limit, plain,
                                np.zeros(len(coords), np.uint8))
    aimed = np.zeros(len(coords), np.float32)
    sec_per_m = 3.6 / drive_time.GOAL_SPEED_KMH
    n_aimed = drive_time.goal_dijkstra(indptr, indices, weights, ferry, source, limit, aimed,
                                       np.zeros(len(coords), np.uint8), lat, lon,
                                       lat[goal], lon[goal], sec_per_m, -1)
    h = np.array([drive_time._haversine_m(a, b, lat[goal], lon[goal]) for a, b in zip(lat, lon,
                                                                                       strict=True)])
    inside = (plain > 0) & (plain - 1 + h * sec_per_m <= limit - 0.01)
    assert inside.sum() > 50
    np.testing.assert_allclose(aimed[inside], plain[inside], rtol=1e-5)
    assert n_aimed < (plain > 0).sum()  # and it explores less


def test_aimed_search_with_target_stops_with_the_exact_time():
    coords, indptr, indices, weights, ferry = _grid(30, seed=1)
    lat = np.array([c[0] for c in coords])
    lon = np.array([c[1] for c in coords])
    source, goal = 15 * 30 + 10, 15 * 30 + 18  # 8 km east, mid-grid
    plain = np.zeros(len(coords), np.float32)
    drive_time.bounded_dijkstra(indptr, indices, weights, ferry, source, np.float32(1e9), plain,
                                np.zeros(len(coords), np.uint8))
    aimed = np.zeros(len(coords), np.float32)
    n = drive_time.goal_dijkstra(indptr, indices, weights, ferry, source, np.float32(1e9), aimed,
                                 np.zeros(len(coords), np.uint8), lat, lon, lat[goal], lon[goal],
                                 3.6 / drive_time.GOAL_SPEED_KMH, goal)
    assert aimed[goal] == pytest.approx(plain[goal], rel=1e-5)
    assert n < len(coords) / 2


# --- greedy with costs and fitting stops -----------------------------------------


def test_greedy_with_costs_ranks_by_gain_per_cost_within_the_budget():
    p = np.array([[0.9, 0.0, 0.0], [0.0, 0.5, 0.0], [0.0, 0.0, 0.4]])
    costs = np.array([100.0, 10.0, 10.0])
    picks, gains, _ = greedy_optimize(p, 3, costs=costs, budget=30)
    assert picks == [1, 2]  # 0.05 and 0.04 per second beat 0.009; then 0 doesn't fit
    assert gains == pytest.approx([0.5, 0.4])


def test_greedy_without_costs_is_unchanged():
    p = np.array([[0.9, 0.5, 0.0], [0.3, 0.0, 0.8], [0.0, 0.6, 0.2]])
    assert greedy_optimize(p, 3)[0] == [0, 1, 2]


def test_fit_stops_tries_a_pair_of_big_stops():
    # A cheap stop beats the big ones per minute, but taking it leaves room for
    # only one of them: greedy gets 22 expected species, the big pair 40.
    p = np.zeros((3, 42))
    p[0, :2] = 1.0  # cost 4, gain 2
    p[1, 2:22] = 1.0  # cost 49, gain 20
    p[2, 22:42] = 1.0  # cost 49, gain 20
    costs = np.array([4.0, 49.0, 49.0]) * 60
    picks, miss = fit_stops(p, costs, 100 * 60, max_stops=5)
    assert sorted(picks) == [1, 2]
    assert (1 - miss).sum() == pytest.approx(40)


def test_fit_stops_tries_one_big_stop_alone():
    p = np.zeros((2, 51))
    p[0, :1] = 1.0  # cost 1 min, gain 1
    p[1, 1:51] = 1.0  # cost the whole budget, gain 50
    picks, _ = fit_stops(p, np.array([60.0, 6000.0]), 6000, max_stops=5)
    assert picks == [1]


def test_fit_stops_keeps_pinned_stops_and_charges_their_time_first():
    p = np.eye(4)
    costs = np.array([50.0, 10.0, 10.0, 10.0])
    picks, _ = fit_stops(p, costs, 70, max_stops=5, pinned=[0])
    assert picks[0] == 0
    assert len(picks) == 3  # 20 left: two 10s


def test_fit_stops_respects_max_stops():
    picks, _ = fit_stops(np.eye(6), np.full(6, 60.0), 3600, max_stops=2)
    assert len(picks) == 2


# --- plan_route on the fixture database ------------------------------------------
# Fixture hotspots 1-3 (see conftest.py), day_of_year=100 (April 10).


def test_plan_route_orders_stops_and_reports_alternatives(sample_con):
    detours = {1: (600.0, 3000.0), 2: (600.0, 1000.0), 3: (3000.0, 2000.0)}
    plan = plan_route(sample_con, [], date(2023, 4, 10), date(2023, 4, 10), detours,
                      budget_seconds=1200, max_stops=5)
    assert [s.locality_id for s in plan.stops] == [2, 1]  # driving order
    assert plan.detour_seconds == 1200
    assert [a.locality_id for a in plan.alternatives] == [3]
    assert plan.alternatives[0].fits is False
    # Each stop's worth is what dropping it would lose.
    for s in plan.stops:
        assert 0 < s.added_expected <= plan.total_expected


def test_plan_route_with_a_pinned_stop(sample_con):
    detours = {1: (600.0, 3000.0), 2: (600.0, 1000.0), 3: (900.0, 2000.0)}
    plan = plan_route(sample_con, [], date(2023, 4, 10), date(2023, 4, 10), detours,
                      budget_seconds=1200, max_stops=5, pinned_locality_ids=[3])
    assert 3 in [s.locality_id for s in plan.stops]
    assert next(s for s in plan.stops if s.locality_id == 3).pinned


# --- /api/route-plan ---------------------------------------------------------------


@pytest.fixture
def client(monkeypatch, sample_db_path):
    monkeypatch.setattr(api, "DB_PATH", sample_db_path)
    monkeypatch.setattr(api, "_db", None)
    monkeypatch.setattr(api, "fetch_recent_species", lambda locality_id: set())
    monkeypatch.setattr(api, "WORLD_REGION", api.DriveRegion(
        "World", Path(sample_db_path + "-no-world-graph"), api.WORLD_REGION.boxes))
    return TestClient(api.app)


def _info(minutes):
    return api.DriveInfo(minutes=minutes, off_road_km=None, by_ferry=False)


ROUTE = {"start_date": "2023-04-10", "end_date": "2023-04-10", "origin_lat": 44.5,
         "origin_lon": -73.2, "destination_lat": 42.4, "destination_lon": -71.1,
         "extra_minutes": 20, "include_recent": False}


def test_route_plan_endpoint(client, monkeypatch):
    seen = {}

    def fake(origin, destination, minutes):
        seen["args"] = (origin, destination, minutes)
        return api.RouteDetours(10800.0, {
            1: (600.0, 3000.0, _info(50)), 2: (600.0, 1000.0, _info(17)),
            3: (3000.0, 2000.0, _info(33)),
        })

    monkeypatch.setattr(api, "route_detour_hotspots", fake)
    resp = client.post("/api/route-plan", json=ROUTE)
    assert resp.status_code == 200
    body = resp.json()
    assert seen["args"] == ((44.5, -73.2), (42.4, -71.1), 20)
    assert body["direct_minutes"] == 180
    assert body["extra_minutes_used"] == 20
    assert [s["locality_id"] for s in body["stops"]] == [2, 1]
    assert [s["detour_minutes"] for s in body["stops"]] == [10, 10]
    assert [s["minutes_from_start"] for s in body["stops"]] == [17, 50]
    assert [a["locality_id"] for a in body["alternatives"]] == [3]
    assert body["alternatives"][0]["fits"] is False


def test_route_plan_excluded_stops_are_left_out(client, monkeypatch):
    monkeypatch.setattr(api, "route_detour_hotspots", lambda o, d, m: api.RouteDetours(
        10800.0, {1: (600.0, 3000.0, _info(50)), 2: (600.0, 1000.0, _info(17))}))
    resp = client.post("/api/route-plan", json={**ROUTE, "exclude_locality_ids": [2]})
    assert [s["locality_id"] for s in resp.json()["stops"]] == [1]


def test_route_plan_ends_in_different_regions_is_422(client, monkeypatch):
    monkeypatch.setattr(api, "route_detour_hotspots", lambda *a: pytest.fail("searched"))
    resp = client.post("/api/route-plan", json={**ROUTE, "destination_lat": -41.3,
                                                 "destination_lon": 174.8})
    assert resp.status_code == 422


def test_route_plan_no_drive_is_422(client, monkeypatch):
    monkeypatch.setattr(api, "route_detour_hotspots", lambda *a: None)
    assert client.post("/api/route-plan", json=ROUTE).status_code == 422


def test_route_plan_graph_missing_is_503(client, monkeypatch):
    monkeypatch.setattr(api, "_hotspot_positions", {})
    monkeypatch.setattr(api, "get_graph", lambda d: None)
    assert client.post("/api/route-plan", json=ROUTE).status_code == 503


def test_route_detour_hotspots_end_to_end(monkeypatch, tmp_path, route_graph):
    region = api.DriveRegion("Test", route_graph.graph_dir, ((43.0, 45.0, -74.0, -72.0),))
    monkeypatch.setattr(api, "driving_region", lambda lat, lon: region)
    monkeypatch.setattr(api, "_hotspot_positions", {"Test": (
        route_graph, np.array([h[0] for h in HOTSPOTS]), _access(route_graph))})
    found = api.route_detour_hotspots(COORDS[0], COORDS[4], 60)
    assert found is not None
    assert set(found.hotspots) == {201, 202}
    assert found.hotspots[202][0] == pytest.approx(2 * SPUR, rel=1e-4)
