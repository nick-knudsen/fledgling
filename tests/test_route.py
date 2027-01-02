"""Birding along a route: the aimed search kernel, route detours, stop fitting and the API."""

import json
import math
import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import api
import drive_time
import route_planner
from route_planner import (
    REFERENCE_MINUTES,
    STOP_OVERHEAD_SECONDS,
    RouteCandidate,
    StopFitter,
    plan_route,
)

# --- a synthetic graph, written straight to disk (no OSM build needed) -------


def _haversine(a, b):
    return drive_time._haversine_m(a[0], a[1], b[0], b[1])


def write_graph(d, coords, edges, hotspots, ferries=(), landings=None):
    """A graph directory DriveTimeGraph can load.

    coords: [(lat, lon)] per node; edges: [(u, v, seconds)]; ferries: (u, v)
    edges that are ferries; hotspots: [(locality_id, u, v, tu, tv, two_way)];
    landings: {hotspot index: (terminal, landing node, metres)} for hotspots
    reached by passenger ferry.
    """
    d.mkdir(parents=True, exist_ok=True)
    n = len(coords)
    lat = np.array([c[0] for c in coords], np.float64)
    lon = np.array([c[1] for c in coords], np.float64)
    e = sorted(edges)
    eu = np.array([x[0] for x in e], np.int64)
    ev = np.array([x[1] for x in e], np.int64)
    ew = np.array([x[2] for x in e], np.float32)
    ef = np.array([(x[0], x[1]) in set(ferries) for x in e], np.uint8)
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
        "edge_ferry": ef, "landmass": np.zeros(n, np.int32),
        "rev_indptr": rev_indptr, "rev_indices": eu[ro].astype(np.int32),
        "rev_weights": ew[ro], "rev_edge_ferry": ef[ro], "node_lat": lat, "node_lon": lon,
        "snap_nodes": snap_nodes, "snap_cell_start": cell_start.astype(np.int64),
    }
    for name, arr in arrays.items():
        np.save(d / f"{name}.npy", arr)
    (d / "meta.json").write_text(json.dumps({"snap_grid": {
        "lat0": lat0, "lon0": lon0, "cell_deg": cell_deg, "n_rows": n_rows, "n_cols": n_cols}}))
    k = len(hotspots)
    land, sink = np.full(k, -1, np.int32), np.full(k, -1, np.int32)
    land_m, other = np.full(k, np.inf, np.float32), np.zeros(k, bool)
    for i, (t, x, m) in (landings or {}).items():
        land[i], sink[i], land_m[i], other[i] = t, x, m, True
    np.savez(
        d / "hotspots.npz",
        locality_id=np.array([h[0] for h in hotspots], np.int64),
        u=np.array([h[1] for h in hotspots], np.int32),
        v=np.array([h[2] for h in hotspots], np.int32),
        tu=np.array([h[3] for h in hotspots], np.float32),
        tv=np.array([h[4] for h in hotspots], np.float32),
        bwd=np.array([h[5] for h in hotspots], bool),
        snap_m=np.where(land >= 0, np.inf, 0).astype(np.float32), land=land,
        land_sink=sink, land_other_landmass=other,
        road_landmass=np.zeros(k, np.int32), land_m=land_m,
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


def test_route_detours_cover_drives_of_several_days(tmp_path):
    edges = [(a, b, 15 * 3600.0) for i in range(4) for a, b in ((i, i + 1), (i + 1, i))]
    g = write_graph(tmp_path / "g", COORDS, edges, HOTSPOTS[:1])
    access = g.hotspot_positions(np.array([201]), np.zeros(1), np.zeros(1))
    reach = g.route_detours(*COORDS[0], *COORDS[4], 3600, access)
    assert reach is not None
    assert reach.direct_seconds == pytest.approx(60 * 3600, rel=1e-5)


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


def test_route_detours_report_the_drive_on_to_the_destination(route_graph):
    reach = route_graph.route_detours(*COORDS[0], *COORDS[4], 3600, _access(route_graph))
    assert reach is not None
    spur = 1
    assert reach.from_origin_seconds[spur] + reach.to_destination_seconds[spur] == \
        pytest.approx(reach.direct_seconds + 2 * SPUR, rel=1e-4)
    assert not reach.direct_by_ferry


def test_route_detours_report_ferries_on_the_way_back_and_on_the_direct_drive(tmp_path):
    # The spur's way back is a ferry (5 -> 2), and so is the highway's 3 -> 4.
    g = write_graph(tmp_path / "g", COORDS, EDGES, HOTSPOTS, ferries=[(5, 2), (3, 4)])
    reach = g.route_detours(*COORDS[0], *COORDS[4], 3600, _access(g))
    assert reach is not None
    assert reach.direct_by_ferry
    assert reach.by_ferry[1]  # only the way back from the spur crosses one


# A passenger ferry from highway node 3 to an island landing (node 7): it
# carries no car, so the graph ends at the landing.
CROSSING = 900.0
ISLAND = (43.9, -72.7)


def _island_graph(tmp_path):
    coords = [*COORDS, ISLAND]
    hotspots = [*HOTSPOTS, (204, -1, -1, 0.0, 0.0, False)]
    g = write_graph(tmp_path / "island", coords, [*EDGES, (3, 7, CROSSING)], hotspots,
                    ferries=[(3, 7)], landings={3: (7, 7, 200.0)})
    access = g.hotspot_positions(np.array([h[0] for h in hotspots]), np.zeros(4), np.zeros(4))
    return g, access


def test_passenger_ferry_stop_is_a_round_trip_back_to_the_car(tmp_path):
    g, access = _island_graph(tmp_path)
    reach = g.route_detours(*COORDS[0], *COORDS[4], 3600, access)
    assert reach is not None
    island = 3
    # Both crossings (each with its boarding wait), back to the car at node 3.
    assert reach.detour_seconds[island] == pytest.approx(2 * CROSSING, rel=1e-4)
    assert reach.by_ferry[island]
    assert reach.via_landing[island]


def test_hotspot_times_between_two_hotspots(route_graph):
    access = _access(route_graph)
    there = route_graph.hotspot_times(access, 1, 3600)  # from the end of the spur
    back = route_graph.hotspot_times(access, 1, 3600, reverse=True)  # to it
    assert there is not None and back is not None
    half = _secs(1, 2, 100) / 2
    assert there.seconds[0] == pytest.approx(SPUR + half, rel=1e-4)
    assert back.seconds[0] == pytest.approx(half + SPUR, rel=1e-4)
    assert math.isinf(back.seconds[2])  # no way back from the one-way dead end
    assert there.seconds[1] == 0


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
                                       lat[goal], lon[goal], sec_per_m, -1, 0.0)
    h = np.array([drive_time._haversine_m(a, b, lat[goal], lon[goal]) for a, b in zip(lat, lon,
                                                                                       strict=True)])
    inside = (plain > 0) & (plain - 1 + h * sec_per_m <= limit - 0.01)
    assert inside.sum() > 50
    np.testing.assert_allclose(aimed[inside], plain[inside], rtol=1e-5)
    assert n_aimed < (plain > 0).sum()  # and it explores less


@pytest.mark.parametrize("seed", range(4))
def test_route_searches_find_every_place_within_the_budget(seed):
    coords, indptr, indices, weights, ferry = _grid(30, seed)
    lat, lon = (np.array(c) for c in zip(*coords, strict=True))
    start = np.repeat(np.arange(len(coords)), np.diff(indptr))
    order = np.lexsort((start, indices))  # the same edges, reversed
    rev = (np.concatenate([[0], np.cumsum(np.bincount(indices, minlength=len(coords)))]),
           start[order].astype(np.int32), weights[order], ferry[order])
    source, target, budget = 8 * 30 + 6, 20 * 30 + 22, 300.0

    def empty():
        return np.zeros(len(coords), np.float32), np.zeros(len(coords), np.uint8)

    (there, f1), (back, f2), (out, f3), (ret, f4) = empty(), empty(), empty(), empty()
    far = np.float32(1e6)
    drive_time.bounded_dijkstra(indptr, indices, weights, ferry, source, far, there, f1)
    drive_time.bounded_dijkstra(*rev, target, far, back, f2)
    direct = there[target] - 1
    n_out = drive_time.goal_dijkstra(
        indptr, indices, weights, ferry, source, far, out, f3, lat, lon, lat[target], lon[target],
        3.6 / drive_time.GOAL_SPEED_KMH, target, budget)
    n_ret = drive_time.return_dijkstra(*rev, target, np.float32(direct + budget), ret, f4, out)
    within = there + back - 2 - direct <= budget - 0.01
    assert 50 < within.sum() < len(coords) / 2
    np.testing.assert_allclose(out[within], there[within], rtol=1e-5)
    np.testing.assert_allclose(ret[within], back[within], rtol=1e-5)
    both = (out > 0) & (ret > 0)  # nowhere else looks close enough
    assert (out + ret - 2 - direct)[both & ~within].min(initial=np.inf) > budget - 0.02
    assert within.sum() <= n_ret <= n_out < len(coords)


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
                                 3.6 / drive_time.GOAL_SPEED_KMH, goal, 0.0)
    assert aimed[goal] == pytest.approx(plain[goal], rel=1e-5)
    assert n < len(coords) / 2




# --- fitting stops and stays ---------------------------------------------------------


def _fitter(p, out_min, back_min, direct_min, lats=None, between=None, budget_min=60,
            max_stops=5):
    """A StopFitter over hotspots along 73 W; drive times in minutes."""
    p = np.asarray(p, float)
    lats = np.asarray(lats if lats is not None else 44.0 + np.arange(len(p)), float)
    rates = -np.log1p(-np.clip(p, 0, 0.999))
    hop = (lambda a, b: between.get((a, b))) if between else None
    return StopFitter(rates, np.asarray(out_min, float) * 60, np.asarray(back_min, float) * 60,
                      direct_min * 60.0, lats, np.full(len(p), -73.0), hop, budget_min * 60.0,
                      max_stops)


def _expected(f, plan):
    return float((1 - f.miss(plan)).sum())


def test_detection_odds_grow_with_time_spent():
    # 60% in an hour is about 45% in half an hour: the first minutes find the most.
    f = _fitter([[0.6]], [10], [50], 60)
    assert REFERENCE_MINUTES == 60
    plan = route_planner._Plan([0], {0: 30})
    assert 1 - f.miss(plan)[0] == pytest.approx(1 - 0.4 ** (0.5 ** 0.525))


def test_two_equal_stops_beat_one_long_stay():
    # The same birds at two hotspots on the route: splitting the time finds more.
    p = np.full((2, 12), 0.4)
    f = _fitter(p, [10, 40], [50, 20], 60, budget_min=90)
    plan = f.fit([])
    assert plan.stops == [0, 1]
    assert _expected(f, plan) > _expected(f, route_planner._Plan([0], {0: 80}))


def test_stays_are_handed_out_in_chunks_within_the_budget():
    # One hotspot right on the route: everything but the parking time goes to staying.
    f = _fitter([[0.6, 0.6, 0.6]], [10], [50], 60, budget_min=60)
    plan = f.fit([])
    assert plan.stops == [0]
    assert plan.stay[0] == 50  # 60 - 5 to park, in 10-minute chunks
    assert f.used(plan) <= 3600


def test_stay_time_goes_where_it_gains_most():
    # Two hotspots on the route: the richer one gets the longer stay.
    p = np.zeros((2, 12))
    p[0, :10] = 0.5
    p[1, 10:] = 0.5
    f = _fitter(p, [10, 20], [50, 40], 60, budget_min=90)
    plan = f.fit([])
    assert plan.stay[0] > plan.stay.get(1, 0)


def test_a_stop_near_another_costs_only_the_hop_between_them():
    # Two hotspots 1 km apart, 20 minutes off the route each, 3 minutes apart.
    p = np.zeros((2, 10))
    p[0, :5] = 0.9
    p[1, 5:] = 0.9
    args = (p, [40, 41], [40, 39], 60, [44.0, 44.01])
    alone = _fitter(*args, budget_min=65)
    plan = alone.fit([])
    assert len(plan.stops) == 1  # as separate trips, 20 + 20 minutes of driving won't fit
    together = _fitter(*args, between={(0, 1): 180.0, (1, 0): 180.0}, budget_min=65)
    plan = together.fit([])
    assert plan.stops == [0, 1]
    assert together.drive(plan.stops) == pytest.approx((40 + 3 + 39 - 60) * 60)
    assert together.used(plan) <= 65 * 60


def test_nearby_pair_is_tried_as_one_step(monkeypatch):
    # A stop on the route beats either of two nearby hotspots off the route,
    # but the two together beat it. The other ways of finding them are off.
    monkeypatch.setattr(route_planner, "MAX_BIG_SEEDS", 0)
    monkeypatch.setattr(route_planner, "MAX_IMPROVE_ROUNDS", 0)
    p = np.zeros((3, 14))
    p[0, :6] = 0.25
    p[1, 4:9] = 0.6
    p[2, 9:14] = 0.6
    args = (p, [30, 50, 50], [30, 50, 50], 60, [45.0, 44.0, 44.005])
    kwargs = {"between": {(1, 2): 60.0, (2, 1): 60.0}, "budget_min": 100, "max_stops": 2}
    monkeypatch.setattr(route_planner, "MAX_PAIR_HOTSPOTS", 0)
    single = _fitter(*args, **kwargs)
    without_pairs = single.fit([])
    monkeypatch.setattr(route_planner, "MAX_PAIR_HOTSPOTS", 30)
    paired = _fitter(*args, **kwargs)
    with_pairs = paired.fit([])
    assert 0 in without_pairs.stops
    assert with_pairs.stops == [1, 2]
    assert _expected(paired, with_pairs) > _expected(single, without_pairs)


def test_one_big_stop_alone_is_tried():
    # A cheap stop on the route vs one far stop worth the whole budget.
    p = np.zeros((2, 51))
    p[0, :1] = 0.9
    p[1, 1:51] = 0.9
    f = _fitter(p, [10, 60], [50, 60], 60, budget_min=120)
    plan = f.fit([])
    assert 1 in plan.stops


def test_pinned_stops_keep_the_stay_the_user_set():
    p = np.eye(3) * 0.8
    f = _fitter(p, [10, 20, 30], [50, 40, 30], 60, budget_min=120)
    plan = f.fit([(2, 20), (1, None)])
    assert plan.stay[2] == 20  # set by the user: not extended
    assert 2 in plan.fixed and 1 not in plan.fixed
    assert set(plan.stops) >= {1, 2}
    assert plan.stops == sorted(plan.stops, key=lambda r: f.progress[r])  # driving order


def test_stop_cap_is_a_backup():
    f = _fitter(np.eye(6) * 0.8, np.arange(6) * 10.0, 60 - np.arange(6) * 10.0, 60,
                budget_min=300, max_stops=2)
    assert len(f.fit([]).stops) == 2


# --- plan_route on the fixture database ------------------------------------------
# Fixture hotspots 1-3 (see conftest.py), day_of_year=100 (April 10).

DIRECT = 3600.0


def _cand(out_s, detour_s, ferry=False):
    return RouteCandidate(out_s, DIRECT - out_s + detour_s, ferry)


def test_plan_route_orders_stops_and_reports_each_ones_worth(sample_con):
    cands = {1: _cand(3000.0, 600.0), 2: _cand(1000.0, 600.0), 3: _cand(2000.0, 3000.0)}
    # Both kept, stays left to the optimizer.
    plan = plan_route(sample_con, [], date(2023, 4, 10), date(2023, 4, 10), cands,
                      DIRECT, budget_seconds=3600, max_stops=5, pinned={1: None, 2: None})
    assert [s.locality_id for s in plan.stops] == [2, 1]  # driving order
    assert plan.drive_seconds == pytest.approx(1200)
    assert plan.used_seconds <= 3600
    for s in plan.stops:
        assert s.stay_minutes % 10 == 0
        # What dropping it would lose, and what it would give back.
        assert 0 < s.added_expected <= plan.total_expected
        assert s.added_seconds == pytest.approx(600 + STOP_OVERHEAD_SECONDS
                                                + 60 * s.stay_minutes)
    assert [a.locality_id for a in plan.alternatives] == [3]
    assert plan.alternatives[0].fits is False
    assert not plan.ferry_on_route


def test_plan_route_with_pinned_stops(sample_con):
    cands = {1: _cand(3000.0, 600.0), 2: _cand(1000.0, 600.0), 3: _cand(2000.0, 900.0)}
    plan = plan_route(sample_con, [], date(2023, 4, 10), date(2023, 4, 10), cands,
                      DIRECT, budget_seconds=3600, max_stops=5, pinned={3: 30})
    three = next(s for s in plan.stops if s.locality_id == 3)
    assert three.pinned and three.stay_fixed and three.stay_minutes == 30


def test_plan_route_warns_of_a_ferry_anywhere(sample_con):
    cands = {1: _cand(3000.0, 600.0, ferry=True), 2: _cand(1000.0, 600.0)}
    plan = plan_route(sample_con, [], date(2023, 4, 10), date(2023, 4, 10), cands,
                      DIRECT, budget_seconds=3600, max_stops=5, pinned={1: None, 2: None})
    assert plan.ferry_on_route
    assert [s.by_ferry for s in plan.stops] == [False, True]
    cands[1] = _cand(3000.0, 600.0)
    plan = plan_route(sample_con, [], date(2023, 4, 10), date(2023, 4, 10), cands,
                      DIRECT, budget_seconds=3600, max_stops=5, direct_by_ferry=True)
    assert plan.ferry_on_route  # the direct drive itself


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
         "extra_minutes": 60, "include_recent": False}


def _found(**hotspots):
    return api.RouteDetours(DIRECT, {
        int(k[1:]): (_cand(out, detour), _info(round(out / 60)))
        for k, (out, detour) in hotspots.items()
    })


def test_route_plan_endpoint(client, monkeypatch):
    seen = {}

    def fake(origin, destination, minutes):
        seen["args"] = (origin, destination, minutes)
        return _found(h1=(3000.0, 600.0), h2=(1000.0, 600.0), h3=(2000.0, 3000.0))

    monkeypatch.setattr(api, "route_detour_hotspots", fake)
    resp = client.post("/api/route-plan", json={
        **ROUTE, "pinned_stops": [{"locality_id": 1}, {"locality_id": 2}]})
    assert resp.status_code == 200
    body = resp.json()
    assert seen["args"] == ((44.5, -73.2), (42.4, -71.1), 60)
    assert body["direct_minutes"] == 60
    assert body["drive_minutes_added"] == 20
    assert body["extra_minutes_used"] <= 60
    assert body["stop_overhead_minutes"] == 5
    assert body["ferry_on_route"] is False
    stops = body["stops"]
    assert [s["locality_id"] for s in stops] == [2, 1]
    assert [s["detour_minutes"] for s in stops] == [10, 10]
    assert [s["minutes_from_start"] for s in stops] == [17, 50]
    assert all(s["stay_minutes"] % 10 == 0 and s["stay_minutes"] > 0 for s in stops)
    assert all(s["added_minutes"] == 15 + s["stay_minutes"] for s in stops)
    assert [a["locality_id"] for a in body["alternatives"]] == [3]
    assert body["alternatives"][0]["fits"] is False


def test_route_plan_pinned_stay_and_excluded_stops(client, monkeypatch):
    monkeypatch.setattr(api, "route_detour_hotspots", lambda o, d, m: _found(
        h1=(3000.0, 600.0), h2=(1000.0, 600.0)))
    resp = client.post("/api/route-plan", json={
        **ROUTE, "exclude_locality_ids": [2],
        "pinned_stops": [{"locality_id": 1, "stay_minutes": 20}]})
    stops = resp.json()["stops"]
    assert [(s["locality_id"], s["stay_minutes"], s["stay_fixed"]) for s in stops] == \
        [(1, 20, True)]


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
    cand = found.hotspots[202][0]
    assert cand.from_origin_seconds + cand.to_destination_seconds - found.direct_seconds == \
        pytest.approx(2 * SPUR, rel=1e-4)
    # Drives between hotspots, from a search out of one and back to the other.
    between = found.drive_between
    assert between is not None
    assert set(between.index) == {201, 202}  # only looks up hotspots on the way
    half = _secs(1, 2, 100) / 2
    there = between(202, 201)
    assert there is not None and there[0] == pytest.approx(SPUR + half, rel=1e-4)
    between.prepare(201)
    back = between(202, 201)
    assert back is not None and back[0] == pytest.approx(SPUR + half, rel=1e-4)


def test_planning_a_route_again_reuses_its_hotspots(monkeypatch, route_graph):
    region = api.DriveRegion("Test", route_graph.graph_dir, ((43.0, 45.0, -74.0, -72.0),))
    monkeypatch.setattr(api, "driving_region", lambda lat, lon: region)
    monkeypatch.setattr(api, "_route_memory", api.RouteMemory())
    monkeypatch.setattr(api, "_hotspot_positions", {"Test": (
        route_graph, np.array([h[0] for h in HOTSPOTS]), _access(route_graph))})
    first = api.route_detour_hotspots(COORDS[0], COORDS[4], 60)
    assert first is not None and first.drive_between is not None
    first.drive_between.set_nearby({201: [], 202: []})  # a plan that needed no drives between
    first.drive_between.prepare(201)
    assert first.drive_between(201, 202) is None

    with monkeypatch.context() as m:
        m.setattr(route_graph, "route_detours", lambda *a: pytest.fail("searched the roads"))
        again = api.route_detour_hotspots(COORDS[0], COORDS[4], 60)
    assert again is not None and again.hotspots == first.hotspots
    # Another plan can ask about drives the first one didn't.
    assert again.drive_between is not None
    again.drive_between.set_nearby({201: [202], 202: [201]})
    found = again.drive_between(201, 202)
    assert found is not None
    with monkeypatch.context() as m:
        m.setattr(route_graph, "hotspot_times", lambda *a: pytest.fail("searched the roads"))
        third = api.route_detour_hotspots(COORDS[0], COORDS[4], 60)
        assert third is not None and third.drive_between is not None
        third.drive_between.set_nearby({201: [202], 202: [201]})
        assert third.drive_between(201, 202) == found

    searched = []
    monkeypatch.setattr(route_graph, "route_detours", lambda *a: searched.append(a))
    api.route_detour_hotspots(COORDS[0], COORDS[4], 90)
    assert len(searched) == 1  # a different extra time is a different search


def test_remembered_routes_are_deleted():
    memory = api.RouteMemory(seconds=0.05)
    memory.put(("a",), _found(h1=(0.0, 0.0)))
    deadline = time.monotonic() + 5
    while memory._routes and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not memory._routes  # gone without anyone asking for it

    memory = api.RouteMemory(max_hotspots=3)
    two = _found(h1=(0.0, 0.0), h2=(0.0, 0.0))
    memory.put(("a",), two)
    memory.put(("b",), two)
    assert set(memory._routes) == {("b",)}
    memory.put(("c",), _found(h1=(0.0, 0.0), h2=(0.0, 0.0), h3=(0.0, 0.0), h4=(0.0, 0.0)))
    assert set(memory._routes) == {("b",)}  # too big to keep


def test_route_candidates_are_picked_by_their_detour_too(monkeypatch, sample_con):
    monkeypatch.setattr(route_planner, "MAX_CANDIDATES", 3)
    ids = np.arange(100, 140)
    detour = np.where(ids % 2, 7200.0, 0.0)  # every other one is far off the route
    solo = np.linspace(1, 2, 40)
    pick = route_planner._pick_candidates(ids, detour, {101})
    everything = set(ids[pick(ids, solo)])
    assert everything == {134, 136, 138, 139, 101}  # by the minute, by targets, pinned
    kept = np.empty(0, int)  # a few at a time comes to the same
    for start in range(0, 40, 7):
        rows = np.concatenate([kept, np.arange(start, min(start + 7, 40))])
        kept = rows[pick(ids[rows], solo[rows])]
    assert set(ids[kept]) == everything


@pytest.mark.parametrize("start, lookups", [
    (date(2023, 4, 10), [(4, 3), (30, 2)]),  # its first date is the one with data
    (date(2023, 4, 1), [(4, 3), (30, 3)]),  # the few dates find nothing, so all are looked up
])
def test_many_dates_are_ranked_on_a_few_first(monkeypatch, sample_con, start, lookups):
    asked = []
    load = route_planner.load_candidates

    def spy(db, days, *args, **kwargs):
        asked.append((len(days), len(kwargs["locality_ids"])))
        return load(db, days, *args, **kwargs)

    monkeypatch.setattr(route_planner, "load_candidates", spy)
    monkeypatch.setattr(route_planner, "MAX_CANDIDATES", 1)
    monkeypatch.setattr(route_planner, "RANKING_DAYS", 4)
    plan = plan_route(sample_con, [], start, start + timedelta(days=29),
                      {i: _cand(1000.0 * i, 60.0) for i in (1, 2, 3)}, DIRECT, 3 * 3600.0, 3)
    assert plan.stops and plan.num_candidate_hotspots == 3
    assert asked == lookups


def test_a_stop_is_swapped_when_another_finds_more(monkeypatch):
    # Stops 1 and 2 have the same birds and no detour, so each looks good value
    # at first, but 0 finds much more beside either of them.
    p = np.array([[0.3, 0.9, 0.3, 0.0], [0.0, 0.0, 0.9, 0.3], [0.0, 0.0, 0.9, 0.3]])
    args = (p, [20, 20, 40], [60, 40, 20], 60)
    fitter = _fitter(*args, budget_min=120, max_stops=2)
    better = fitter.fit([])
    kept = fitter.fit([(1, 30), (2, 20)])
    assert 0 in better.stops and len(better.stops) == 2
    assert kept.stops == [1, 2] and kept.stay == {1: 30, 2: 20}  # the user's stops stay
    monkeypatch.setattr(route_planner, "MAX_IMPROVE_ROUNDS", 0)
    greedy = fitter.fit([])
    assert _expected(fitter, better) > 1.2 * _expected(fitter, greedy)


def test_time_limits_the_stops_unless_the_request_does(client, monkeypatch):
    monkeypatch.setattr(api, "route_detour_hotspots", lambda o, d, m: _found(
        h1=(3000.0, 600.0), h2=(1000.0, 600.0), h3=(2000.0, 600.0)))

    def stays(**settings):
        resp = client.post("/api/route-plan", json={**ROUTE, **settings})
        return [s["stay_minutes"] for s in resp.json()["stops"]]

    assert len(stays(extra_minutes=720)) == 3
    assert len(stays(extra_minutes=720, max_stops=2)) == 2
    assert client.post("/api/route-plan",
                       json={**ROUTE, "extra_minutes": 721}).status_code == 422


@pytest.mark.parametrize("extra, shortest", [(119, 10), (120, 20)])
def test_no_quick_looks_on_a_long_trip(extra, shortest):
    assert route_planner.shortest_stay(extra) == shortest
    # Many places with a few sure birds each: the quickest stops find the most.
    n = 12
    out, back = np.arange(n) * 100.0, 3000.0 - np.arange(n) * 100.0
    fitter = StopFitter(-np.log1p(-np.eye(n) * 0.99), out, back, 3000.0, 40.0 + np.arange(n),
                        np.full(n, -75.0), None, extra * 60.0, n, shortest=shortest)
    plan = fitter.fit([])
    assert min(plan.stay.values()) == shortest and len(plan.stops) > 3

