"""Searches through prepared shortcuts against searches over every road."""

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_route import write_graph

import drive_time
import road_shortcuts

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import prepare_shortcuts  # noqa: E402

SIDE = 45  # places along each side of the made-up town


@pytest.fixture(scope="module")
def town(tmp_path_factory):
    """Streets with gaps, one-way roads, faster roads, car ferries, and
    hotspots along roads, at ferry landings and newer than the graph."""
    rng = np.random.default_rng(3)
    n = SIDE * SIDE
    row, col = np.arange(n) // SIDE, np.arange(n) % SIDE
    lat = 44 + 0.01 * row + rng.normal(0, 0.001, n)
    lon = -73 + 0.014 * col + rng.normal(0, 0.001, n)
    edges, ferries = [], []
    for a, b, line in [(i, i + 1, row[i]) for i in range(n) if col[i] < SIDE - 1] + [
            (i, i + SIDE, col[i]) for i in range(n - SIDE)]:
        kind = rng.random()
        if line % 9 and kind < 0.3:
            continue
        seconds = 1150 * rng.uniform(1, 1.2) / ((100 if line % 9 == 0 else 40) / 3.6)
        ferry = kind > 0.995
        edges.append((a, b, seconds + 900 * ferry))
        if kind < 0.9 or ferry:  # the rest are one-way
            edges.append((b, a, seconds + 900 * ferry))
        if ferry:
            ferries += [(a, b), (b, a)]
    roads = [e for e in edges if (e[0], e[1]) not in set(ferries)]
    two_way = {(a, b) for a, b, _ in roads}
    coords = list(zip(lat, lon, strict=True))
    hotspots, landings = [], {}
    for k in range(600):
        a, b, seconds = roads[rng.integers(len(roads))]
        part = rng.random()
        hotspots.append((k, a, b, seconds * part, seconds * (1 - part), (b, a) in two_way))
    for k in range(60):  # passenger ferries to landings off the road network
        pier = int(rng.integers(n))
        coords.append((lat[pier] + 0.01, lon[pier] + 0.01))
        edges.append((pier, n + k, 1500.0))
        ferries.append((pier, n + k))
        landings[k] = (pier, n + k, 200.0)
    folder = tmp_path_factory.mktemp("town") / "graph"
    graph = write_graph(folder, coords, edges, hotspots, ferries, landings)
    prepare_shortcuts.prepare(folder, core_share=0.05, log=lambda *_: None)
    ids = np.arange(640)  # the last 40 aren't in the graph
    where = rng.integers(0, n, len(ids))
    return graph, ids, lat[where], lon[where]


def _both(town):
    graph, *hotspots = town
    plain, quick = graph.hotspot_positions(*hotspots), graph.hotspot_positions(*hotspots)
    graph.prepare(quick)
    assert quick.by_shortcuts is not None
    return graph, plain, quick


def _same(a, b, limit):
    """Equal to within rounding, but for what's right at the limit."""
    a, b = np.nan_to_num(a, posinf=limit), np.nan_to_num(b, posinf=limit)
    np.testing.assert_allclose(a, b, atol=0.05)


@pytest.mark.parametrize("few", [0.0, 1.0])  # always everything, always only what's needed
@pytest.mark.parametrize("minutes", [8, 25, 200])
def test_drive_times_match_a_search_over_every_road(town, monkeypatch, few, minutes):
    monkeypatch.setattr(drive_time, "FEW_HOTSPOTS", few)
    graph, plain, quick = _both(town)
    for lat, lon in ((44.05, -72.9), (44.22, -72.7), (44.4, -72.45)):
        a = graph.reachable(lat, lon, minutes * 60, plain)
        b = graph.reachable(lat, lon, minutes * 60, quick)
        assert np.isfinite(a.seconds).any()
        _same(a.seconds, b.seconds, minutes * 60)
        reached = np.isfinite(a.seconds) & np.isfinite(b.seconds)
        for field in ("by_ferry", "via_landing", "off_road_m"):
            np.testing.assert_array_equal(getattr(a, field)[reached], getattr(b, field)[reached])


def test_a_landing_stands_in_for_a_road_past_the_limit(town, monkeypatch):
    graph, plain, quick = _both(town)
    monkeypatch.setattr(graph, "landmass", None)  # every road may be on another shore
    used = 0
    for access in (plain, quick):
        access.road_m[:60] = 0  # a road at the hotspot, a landing 200 m away
    for minutes in range(10, 100, 10):
        a = graph.reachable(44.22, -72.7, minutes * 60, plain)
        b = graph.reachable(44.22, -72.7, minutes * 60, quick)
        np.testing.assert_array_equal(a.via_landing, b.via_landing)
        _same(a.seconds, b.seconds, minutes * 60)
        used += a.via_landing.sum()
    assert used


@pytest.mark.parametrize("few", [0.0, 1.0])
@pytest.mark.parametrize("extra", [5, 40, 300])
def test_route_detours_match_a_search_over_every_road(town, monkeypatch, few, extra):
    monkeypatch.setattr(drive_time, "FEW_HOTSPOTS", few)
    graph, plain, quick = _both(town)
    for ends in ((44.05, -72.9, 44.4, -72.5), (44.3, -72.6, 44.31, -72.58),
                 (44.2, -72.7, 44.2, -72.7)):
        a = graph.route_detours(*ends, extra * 60, plain)
        b = graph.route_detours(*ends, extra * 60, quick)
        assert a.direct_seconds == pytest.approx(b.direct_seconds, abs=0.05)
        assert a.direct_by_ferry == b.direct_by_ferry
        _same(a.detour_seconds, b.detour_seconds, extra * 60)
        reached = np.isfinite(a.detour_seconds) & np.isfinite(b.detour_seconds)
        assert reached.any()
        for field in ("from_origin_seconds", "to_destination_seconds"):
            _same(getattr(a, field)[reached], getattr(b, field)[reached], 0)
        for field in ("by_ferry", "via_landing", "off_road_m"):
            np.testing.assert_array_equal(getattr(a, field)[reached], getattr(b, field)[reached])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("minutes", [4, 25, 200])
def test_drives_between_hotspots_match_a_search_over_every_road(town, monkeypatch, minutes,
                                                                reverse):
    graph, plain, quick = _both(town)
    rng = np.random.default_rng(minutes)
    compared = 0
    for _ in range(30):
        rows = rng.choice(640, 25, replace=False)  # some aren't in the graph
        b = graph.hotspot_times(quick.subset(rows), 0, minutes * 60, reverse)
        with monkeypatch.context() as m:
            m.setattr(graph, "_roads", None)
            a = graph.hotspot_times(plain.subset(rows), 0, minutes * 60, reverse)
        if a is None:
            assert b is None
            continue
        _same(a.seconds, b.seconds, minutes * 60)
        reached = np.isfinite(a.seconds) & np.isfinite(b.seconds)
        np.testing.assert_array_equal(a.by_ferry[reached], b.by_ferry[reached])
        compared += reached.sum() - 1
    assert compared


def test_shortcuts_from_another_build_are_ignored(town):
    graph, *hotspots = town
    done = graph.graph_dir / road_shortcuts.FOLDER / "done.json"
    before = done.read_text()
    try:
        done.write_text(json.dumps({"graph": {"n_nodes": 1}}))
        access = graph.hotspot_positions(*hotspots)
        graph.prepare(access)
        assert access.by_shortcuts is None
        assert graph.reachable(44.2, -72.7, 600, access) is not None
    finally:
        done.write_text(before)


def test_nothing_left_to_compile_for_a_prepared_graph(town):
    drive_time.compile_kernels()
    kernels: list[Any] = [
        road_shortcuts._climb, road_shortcuts._search_core, road_shortcuts._work_out,
        road_shortcuts._rows_above, road_shortcuts.places_above, road_shortcuts._nearby]
    before = [len(k.signatures) for k in kernels]
    graph, _, quick = _both(town)
    for minutes in (3, 200):
        graph.reachable(44.2, -72.7, minutes * 60, quick)
        graph.route_detours(44.05, -72.9, 44.4, -72.5, minutes * 60, quick)
        graph.hotspot_times(quick.subset(np.arange(30)), 0, minutes * 60)
    assert [len(k.signatures) for k in kernels] == before
