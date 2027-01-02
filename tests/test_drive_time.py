"""Drive-time graph: builder end-to-end on a tiny synthetic OSM file, plus the search kernel."""

import json
import math
import sys
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pytest

import drive_time

osmium = pytest.importorskip("osmium")  # graph-build dependency group
scipy_csgraph = pytest.importorskip("scipy.sparse.csgraph")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_drive_graph  # noqa: E402

# Tiny network at ~44N:
#
#   A ----- B ----- C        A-B-C: one residential way (default speed), B is a
#   |               |               shape point, not an intersection
#   |  (private)    v (oneway primary, maxspeed 50 x primary factor)
#   +-------------- D
#
# D-A is access=private and must be excluded, so D is a dead end you can
# reach from C but not leave.
A = (44.00, -73.00)
B = (44.00, -72.99)
C = (44.00, -72.98)
RESIDENTIAL_KMH = build_drive_graph.SPEEDS["residential"]
PRIMARY_50_KMH = 50 * build_drive_graph.MAXSPEED_FACTOR["primary"]
D = (44.01, -72.98)

OSM_XML = f"""<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6">
  <node id="1" lat="{A[0]}" lon="{A[1]}" version="1"/>
  <node id="2" lat="{B[0]}" lon="{B[1]}" version="1"/>
  <node id="3" lat="{C[0]}" lon="{C[1]}" version="1"/>
  <node id="4" lat="{D[0]}" lon="{D[1]}" version="1"/>
  <way id="10" version="1">
    <nd ref="1"/><nd ref="2"/><nd ref="3"/>
    <tag k="highway" v="residential"/>
  </way>
  <way id="11" version="1">
    <nd ref="3"/><nd ref="4"/>
    <tag k="highway" v="primary"/><tag k="oneway" v="yes"/><tag k="maxspeed" v="50"/>
  </way>
  <way id="12" version="1">
    <nd ref="4"/><nd ref="1"/>
    <tag k="highway" v="residential"/><tag k="access" v="private"/>
  </way>
</osm>
"""

HOTSPOTS = [
    (101, B[0] + 0.0005, B[1]),  # next to the shape point mid-way along A-C
    (102, D[0], D[1] + 0.0005),  # at the dead end
    (103, 45.0, -73.0),          # ~110 km from any road: no position
]


def _km(p, q):
    return drive_time._haversine_m(p[0], p[1], q[0], q[1]) / 1000


@pytest.fixture(scope="module")
def graph(tmp_path_factory):
    d = tmp_path_factory.mktemp("drivegraph")
    osm = d / "net.osm"
    osm.write_text(OSM_XML)
    db = d / "hotspots.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, ?)", HOTSPOTS)
    con.close()
    build_drive_graph.build(str(osm), str(db), str(d / "graph"), with_locations=True,
                            min_component_nodes=1)
    return drive_time.DriveTimeGraph(d / "graph")


def _positions(g):
    ids = np.array([h[0] for h in HOTSPOTS])
    lats = np.array([h[1] for h in HOTSPOTS])
    lons = np.array([h[2] for h in HOTSPOTS])
    return g.hotspot_positions(ids, lats, lons)


def _secs(reach):
    """Drive seconds per hotspot from ``reachable``, or None."""
    return None if reach is None else reach.seconds


def test_private_road_is_excluded_and_shape_points_are_not_nodes(graph):
    # Nodes: A, C, D (B is interior to way 10). Edges: A<->C, C->D.
    assert graph.n_nodes == 3
    assert graph.meta["n_edges"] == 3


def test_build_artifacts_map_graph_nodes_to_osm_ids(graph):
    d = graph.graph_dir
    osm_ids = np.load(d.with_name(d.name + "-build-artifacts") / "node_osm_ids.npy")
    coords = {1: A, 3: C, 4: D}
    assert sorted(osm_ids.tolist()) == [1, 3, 4]
    for i, osm_id in enumerate(osm_ids):
        assert graph.node_lat[i] == pytest.approx(coords[osm_id][0], abs=1e-5)
        assert graph.node_lon[i] == pytest.approx(coords[osm_id][1], abs=1e-5)


def test_reversed_graph_is_the_transpose(graph):
    d = graph.graph_dir
    fwd = set()
    for u in range(graph.n_nodes):
        for e in range(graph.indptr[u], graph.indptr[u + 1]):
            fwd.add((u, int(graph.indices[e]), float(graph.weights[e])))
    rev_indptr = np.load(d / "rev_indptr.npy")
    rev_indices = np.load(d / "rev_indices.npy")
    rev_weights = np.load(d / "rev_weights.npy")
    rev = set()
    for v in range(graph.n_nodes):
        for e in range(rev_indptr[v], rev_indptr[v + 1]):
            rev.add((int(rev_indices[e]), v, float(rev_weights[e])))
    assert rev == fwd


def test_drive_times_from_a(graph):
    pos = _positions(graph)
    t = _secs(graph.reachable(A[0], A[1], 3600, pos))
    a_c = _km(A, C) / RESIDENTIAL_KMH * 3600
    c_d = _km(C, D) / PRIMARY_50_KMH * 3600
    assert t[0] == pytest.approx(_km(A, B) / RESIDENTIAL_KMH * 3600, rel=0.02)  # half-way along A-C
    assert t[1] == pytest.approx(a_c + c_d, rel=0.02)
    assert math.isinf(t[2])  # too far from any road to have a position


def test_oneway_and_private_road_make_d_a_dead_end(graph):
    pos = _positions(graph)
    t = _secs(graph.reachable(D[0], D[1], 3600, pos))
    assert t[1] == pytest.approx(0, abs=1)
    assert math.isinf(t[0])  # can't leave D: C->D is one-way and D-A is private


def test_time_limit_is_respected(graph):
    pos = _positions(graph)
    t = _secs(graph.reachable(A[0], A[1], 150, pos))  # B is ~115s away, D ~5.5 min
    assert np.isfinite(t[0]) and math.isinf(t[1])


def test_origin_far_from_roads_returns_none(graph):
    assert _secs(graph.reachable(46.0, -73.0, 3600, _positions(graph))) is None


def test_repeated_queries_are_independent(graph):
    pos = _positions(graph)
    first = _secs(graph.reachable(A[0], A[1], 3600, pos))
    _secs(graph.reachable(D[0], D[1], 3600, pos))
    np.testing.assert_allclose(_secs(graph.reachable(A[0], A[1], 3600, pos)), first)


def test_bounded_dijkstra_matches_scipy_on_random_graph():
    rng = np.random.default_rng(7)
    n, m = 2000, 12000
    u = rng.integers(0, n, m)
    v = rng.integers(0, n, m)
    w = rng.uniform(1, 100, m).astype(np.float32)
    keep = u != v
    u, v, w = u[keep], v[keep], w[keep]
    # dedupe keeping min weight (scipy sums duplicate entries)
    order = np.lexsort((w, v, u))
    u, v, w = u[order], v[order], w[order]
    first = np.ones(len(u), bool)
    first[1:] = (u[1:] != u[:-1]) | (v[1:] != v[:-1])
    u, v, w = u[first], v[first], w[first]
    indptr = np.zeros(n + 1, np.int64)
    np.add.at(indptr, u + 1, 1)
    indptr = np.cumsum(indptr)
    indices = v.astype(np.int32)

    from scipy.sparse import csr_matrix

    expected = scipy_csgraph.dijkstra(
        csr_matrix((w.astype(np.float64), indices, indptr), shape=(n, n)), indices=0, limit=400
    )
    dist = np.zeros(n, np.float32)
    ferry = np.zeros(n, np.uint8)
    edge_ferry = (rng.random(len(w)) < 0.1).astype(np.uint8)
    n_reached = drive_time.bounded_dijkstra(indptr, indices, w, edge_ferry, 0, np.float32(400),
                                            dist, ferry)
    # dist holds time + 1 for reached nodes, 0 for unreached
    got = np.where(dist > 0, dist.astype(np.float64) - 1, np.inf)
    np.testing.assert_allclose(got, expected, rtol=1e-4)
    assert n_reached == np.isfinite(expected).sum()
    assert ferry[0] & 1 == 0 and ferry[dist == 0].sum() == 0  # unreached nodes stay 0


def test_hotspot_in_dense_cluster_still_gets_a_road_position(tmp_path):
    # Ten hotspots hugging every road point, plus one 400m off the road (like a
    # park centroid). Every road point has closer hotspots than the centroid,
    # but the centroid must still snap to its own nearest road.
    crowd = [(1000 + 10 * i + k, p[0] + 0.0001 * (k + 1), p[1])
             for i, p in enumerate((A, B, C, D)) for k in range(10)]
    centroid = (999, B[0] - 0.0036, B[1])
    osm = tmp_path / "net.osm"
    osm.write_text(OSM_XML)
    db = tmp_path / "hotspots.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, ?)", [*crowd, centroid])
    con.close()
    build_drive_graph.build(str(osm), str(db), str(tmp_path / "graph"), with_locations=True,
                            min_component_nodes=1)
    hs = np.load(tmp_path / "graph" / "hotspots.npz")
    assert 999 in hs["locality_id"].tolist()
    assert len(hs["locality_id"]) == len(crowd) + 1
    snap_m = hs["snap_m"][hs["locality_id"].tolist().index(999)]
    assert snap_m == pytest.approx(400, abs=10)


def test_hotspot_beside_an_isolated_fragment_snaps_to_the_main_network(tmp_path):
    # A one-way stub E->F (its own two 1-node components, so never
    # snap-eligible) sits 50m from the hotspot; the A-C road is ~600m away.
    # The hotspot must land on A-C rather than being dropped.
    e, f = (B[0] - 0.0050, B[1] - 0.002), (B[0] - 0.0050, B[1] + 0.002)
    xml = OSM_XML.replace("</osm>", f"""
  <node id="5" lat="{e[0]}" lon="{e[1]}" version="1"/>
  <node id="6" lat="{f[0]}" lon="{f[1]}" version="1"/>
  <way id="13" version="1">
    <nd ref="5"/><nd ref="6"/>
    <tag k="highway" v="service"/><tag k="oneway" v="yes"/>
  </way>
</osm>""")
    osm = tmp_path / "net.osm"
    osm.write_text(xml)
    db = tmp_path / "hotspots.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.execute("INSERT INTO hotspots VALUES (201, ?, ?)", [B[0] - 0.0055, B[1]])
    con.close()
    # A<->C is a 2-node strongly connected component; the stub's are 1-node.
    build_drive_graph.build(str(osm), str(db), str(tmp_path / "graph"), with_locations=True,
                            min_component_nodes=2)
    hs = np.load(tmp_path / "graph" / "hotspots.npz")
    assert hs["locality_id"].tolist() == [201]
    assert hs["snap_m"][0] == pytest.approx(611, abs=10)


def test_reweight_with_the_build_model_reproduces_the_graph(graph, tmp_path):
    import reweight_drive_graph

    out = tmp_path / "same"
    reweight_drive_graph.reweight(graph.graph_dir, build_drive_graph.default_model(), out)
    np.testing.assert_allclose(np.load(out / "weights.npy"), graph.weights, rtol=1e-5)
    np.testing.assert_allclose(np.load(out / "rev_weights.npy"),
                               np.load(graph.graph_dir / "rev_weights.npy"), rtol=1e-5)
    a, b = np.load(out / "hotspots.npz"), np.load(graph.graph_dir / "hotspots.npz")
    for k in ("tu", "tv"):
        np.testing.assert_allclose(a[k], b[k], rtol=1e-4, atol=1e-3)


def test_reweight_applies_a_new_speed_model(graph, tmp_path):
    import reweight_drive_graph

    model = build_drive_graph.default_model()
    model["speeds_kmh"]["residential"] = 2 * RESIDENTIAL_KMH
    out = tmp_path / "faster"
    reweight_drive_graph.reweight(graph.graph_dir, model, out)
    g2 = drive_time.DriveTimeGraph(out)
    t1 = _secs(graph.reachable(A[0], A[1], 3600, _positions(graph)))
    t2 = _secs(g2.reachable(A[0], A[1], 3600, _positions(g2)))
    assert t1 is not None and t2 is not None
    assert t2[0] == pytest.approx(t1[0] / 2, rel=1e-3)  # all on residential A-C
    c_d = _km(C, D) / PRIMARY_50_KMH * 3600  # primary with maxspeed: unchanged
    assert t2[1] - c_d == pytest.approx((t1[1] - c_d) / 2, rel=1e-3)


def test_build_with_a_custom_model_matches_reweighting(graph, tmp_path):
    import reweight_drive_graph

    model = build_drive_graph.default_model()
    model["speeds_kmh"]["residential"] = 2 * RESIDENTIAL_KMH
    model["maxspeed_factor"] = {"default": 0.6}
    reweight_drive_graph.reweight(graph.graph_dir, model, tmp_path / "reweighted")
    src = graph.graph_dir.parent
    build_drive_graph.build(str(src / "net.osm"), str(src / "hotspots.duckdb"),
                            str(tmp_path / "built"), with_locations=True,
                            min_component_nodes=1, model=model)
    for name in ("weights", "rev_weights"):
        np.testing.assert_allclose(np.load(tmp_path / "built" / f"{name}.npy"),
                                   np.load(tmp_path / "reweighted" / f"{name}.npy"), rtol=1e-5)
    meta = (tmp_path / "built" / "meta.json").read_text()
    assert '"default": 0.6' in meta


def _countries_geojson(path, code, lon0, lat0, lon1, lat1):
    box = [[lon0, lat0], [lon1, lat0], [lon1, lat1], [lon0, lat1], [lon0, lat0]]
    path.write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"ISO_A2_EH": code},
         "geometry": {"type": "Polygon", "coordinates": [box]}}]}))
    return path


def test_country_groups_change_speeds_only_in_their_countries(graph, tmp_path):
    import reweight_drive_graph

    src = graph.graph_dir.parent
    geo = _countries_geojson(tmp_path / "c.geojson", "AA", -74, 43, -72, 45)  # whole network
    model = build_drive_graph.default_model()
    model["groups"] = {"fast": {"speeds_kmh": {"residential": 2 * RESIDENTIAL_KMH}}}

    def build(name, country_groups):
        m = {**model, "country_groups": country_groups}
        build_drive_graph.build(str(src / "net.osm"), str(src / "hotspots.duckdb"),
                                str(tmp_path / name), with_locations=True,
                                min_component_nodes=1, model=m, countries_geojson=str(geo))
        return drive_time.DriveTimeGraph(tmp_path / name), m

    in_group, m_in = build("in", {"AA": "fast"})
    other, _ = build("other", {"BB": "fast"})  # group for a country the roads aren't in
    t_base = _secs(graph.reachable(A[0], A[1], 3600, _positions(graph)))
    t_in = _secs(in_group.reachable(A[0], A[1], 3600, _positions(in_group)))
    t_other = _secs(other.reachable(A[0], A[1], 3600, _positions(other)))
    assert t_base is not None and t_in is not None and t_other is not None
    np.testing.assert_allclose(t_other, t_base, rtol=1e-5)
    assert t_in[0] == pytest.approx(t_base[0] / 2, rel=1e-3)  # residential A-C

    # Reweighting the out-of-group build with the in-group model reproduces it.
    reweight_drive_graph.reweight(tmp_path / "other", m_in, tmp_path / "rw")
    np.testing.assert_allclose(np.load(tmp_path / "rw" / "weights.npy"),
                               np.load(tmp_path / "in" / "weights.npy"), rtol=1e-5)


def test_group_model_overrides():
    model = build_drive_graph.default_model()
    model["groups"] = {"g": {"maxspeed_factor": {"motorway": 0.5}, "speeds_kmh": {"service": 9}},
                       "h": {"maxspeed_factor": 0.6}}
    g = build_drive_graph.group_model(model, "g")
    assert g["maxspeed_factor"]["motorway"] == 0.5
    assert g["maxspeed_factor"]["trunk"] == model["maxspeed_factor"]["trunk"]
    assert g["speeds_kmh"]["service"] == 9
    assert g["speeds_kmh"]["motorway"] == model["speeds_kmh"]["motorway"]
    assert build_drive_graph.group_model(model, "h")["maxspeed_factor"] == 0.6


def test_country_groups_need_a_countries_file(tmp_path):
    model = {**build_drive_graph.default_model(), "country_groups": {"AA": "g"},
             "groups": {"g": {}}}
    with pytest.raises(ValueError, match="countries"):
        build_drive_graph.build("unused.osm", "unused.duckdb", str(tmp_path / "x"), model=model)


# Mainland road M1-M2, a passenger ferry (no cars) M2 -> I1, and an island road
# I1-I2. Reaching the island means leaving the car at M2.
M1, M2 = (44.0, -73.0), (44.0, -72.98)
PIER = (44.0, -72.9763)  # ~300 m past the road's end, not on the road network
I1, I2 = (44.0, -72.95), (44.0, -72.92)
FERRY_OSM = f"""<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6">
  <node id="1" lat="{M1[0]}" lon="{M1[1]}" version="1"/>
  <node id="2" lat="{M2[0]}" lon="{M2[1]}" version="1"/>
  <node id="3" lat="{I1[0]}" lon="{I1[1]}" version="1"/>
  <node id="4" lat="{I2[0]}" lon="{I2[1]}" version="1"/>
  <node id="5" lat="{PIER[0]}" lon="{PIER[1]}" version="1"/>
  <way id="20" version="1"><nd ref="1"/><nd ref="2"/><tag k="highway" v="residential"/></way>
  <way id="21" version="1"><nd ref="5"/><nd ref="3"/>
    <tag k="route" v="ferry"/><tag k="motor_vehicle" v="no"/><tag k="duration" v="00:30"/></way>
  <way id="22" version="1"><nd ref="3"/><nd ref="4"/><tag k="highway" v="residential"/></way>
</osm>
"""
FERRY_HOTSPOTS = [
    (201, I2[0] + 0.0005, I2[1]),   # far end of the island road
    (202, M1[0] + 0.09, M1[1]),     # ~10 km off the mainland road
    (203, M1[0] + 0.3, M1[1]),      # ~33 km from any road: never reachable
    (204, PIER[0] + 0.0004, PIER[1]),  # beside the mainland pier, nearer it than the road
]


@pytest.fixture(scope="module")
def ferry_graph(tmp_path_factory):
    d = tmp_path_factory.mktemp("ferrygraph")
    (d / "net.osm").write_text(FERRY_OSM)
    con = duckdb.connect(str(d / "hotspots.duckdb"))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, ?)", FERRY_HOTSPOTS)
    con.close()
    # min 2: the two-node road pieces count as networks, the lone pier doesn't.
    build_drive_graph.build(str(d / "net.osm"), str(d / "hotspots.duckdb"), str(d / "graph"),
                            with_locations=True, min_component_nodes=2)
    return drive_time.DriveTimeGraph(d / "graph")


def _ferry_access(g):
    return g.hotspot_positions(np.array([h[0] for h in FERRY_HOTSPOTS]),
                               np.array([h[1] for h in FERRY_HOTSPOTS]),
                               np.array([h[2] for h in FERRY_HOTSPOTS]))


def test_passenger_ferry_ends_the_drive_at_the_landing(ferry_graph):
    reach = ferry_graph.reachable(M1[0], M1[1], 4 * 3600, _ferry_access(ferry_graph))
    assert reach is not None
    drive = _km(M1, M2) / RESIDENTIAL_KMH * 3600
    walk = _km(M2, PIER) / build_drive_graph.WALK_KMH * 3600  # road end -> pier
    ferry = 30 * 60 + build_drive_graph.FERRY_WAIT_S
    # The island hotspot counts at the landing (no driving on the island)...
    assert reach.by_ferry[0] and reach.via_landing[0]
    assert reach.seconds[0] == pytest.approx(drive + walk + ferry, rel=0.02)
    # ...with the straight-line distance from the landing to the hotspot.
    assert reach.off_road_m[0] == pytest.approx(_km(I1, I2) * 1000, rel=0.05)


def test_hotspot_off_the_road_counts_with_its_distance(ferry_graph):
    reach = ferry_graph.reachable(M1[0], M1[1], 3600, _ferry_access(ferry_graph))
    assert reach is not None
    assert np.isfinite(reach.seconds[1])
    assert not reach.by_ferry[1] and not reach.via_landing[1]
    assert reach.off_road_m[1] == pytest.approx(10_000, rel=0.02)
    assert np.isinf(reach.seconds[2])  # beyond the 20 km access limit


def test_island_origin_drives_island_roads(ferry_graph):
    reach = ferry_graph.reachable(I1[0], I1[1], 3600, _ferry_access(ferry_graph))
    assert reach is not None
    assert not reach.by_ferry[0]
    assert reach.seconds[0] == pytest.approx(_km(I1, I2) / RESIDENTIAL_KMH * 3600, rel=0.02)
    assert reach.off_road_m[0] < 100
    # The car can't cross back, but the passenger ferry can: the mainland
    # hotspot counts from the mainland landing, on foot.
    assert reach.by_ferry[1]
    assert reach.seconds[1] == pytest.approx(30 * 60 + build_drive_graph.FERRY_WAIT_S, rel=0.01)
    assert reach.off_road_m[1] == pytest.approx(_km(FERRY_HOTSPOTS[1][1:], PIER) * 1000,
                                                rel=0.02)


def test_reweight_keeps_passenger_ferries_ending_at_landings(ferry_graph, tmp_path):
    import reweight_drive_graph

    out = tmp_path / "rw"
    reweight_drive_graph.reweight(ferry_graph.graph_dir, build_drive_graph.default_model(), out)
    for name in ("weights", "rev_weights"):
        np.testing.assert_allclose(np.load(out / f"{name}.npy"),
                                   np.load(ferry_graph.graph_dir / f"{name}.npy"), rtol=1e-5)
    hs_a, hs_b = np.load(out / "hotspots.npz"), np.load(ferry_graph.graph_dir / "hotspots.npz")
    np.testing.assert_allclose(hs_a["tu"], hs_b["tu"], rtol=1e-4, atol=1e-3)


def test_pier_on_the_same_landmass_is_not_an_island_landing(ferry_graph):
    reach = ferry_graph.reachable(M1[0], M1[1], 3600, _ferry_access(ferry_graph))
    assert reach is not None
    # The pier is closer than the road, but it's walkable from that road, so
    # the hotspot is reached by road - no ferry.
    assert np.isfinite(reach.seconds[3])
    assert not reach.via_landing[3] and not reach.by_ferry[3]


def test_ferry_speed_without_a_duration_tag_is_part_of_the_model(tmp_path):
    import reweight_drive_graph

    # Two roads joined by a ~1.6 km car ferry with no duration tag.
    a, b, c, d = (44.0, -73.0), (44.0, -72.99), (44.0, -72.97), (44.0, -72.96)
    osm = tmp_path / "net.osm"
    osm.write_text(f"""<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6">
  <node id="1" lat="{a[0]}" lon="{a[1]}" version="1"/>
  <node id="2" lat="{b[0]}" lon="{b[1]}" version="1"/>
  <node id="3" lat="{c[0]}" lon="{c[1]}" version="1"/>
  <node id="4" lat="{d[0]}" lon="{d[1]}" version="1"/>
  <way id="1" version="1"><nd ref="1"/><nd ref="2"/><tag k="highway" v="residential"/></way>
  <way id="2" version="1"><nd ref="2"/><nd ref="3"/><tag k="route" v="ferry"/></way>
  <way id="3" version="1"><nd ref="3"/><nd ref="4"/><tag k="highway" v="residential"/></way>
</osm>
""")
    con = duckdb.connect(str(tmp_path / "h.duckdb"))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.execute("INSERT INTO hotspots VALUES (1, ?, ?)", [d[0], d[1]])
    con.close()
    build_drive_graph.build(str(osm), str(tmp_path / "h.duckdb"), str(tmp_path / "g"),
                            with_locations=True, min_component_nodes=1)
    model = build_drive_graph.default_model()
    model["ferry_kmh"] = {"ferry": 2 * build_drive_graph.FERRY_DEFAULT_KMH, "foot_ferry": 1}
    reweight_drive_graph.reweight(tmp_path / "g", model, tmp_path / "fast")

    def secs(graph_dir):
        g = drive_time.DriveTimeGraph(graph_dir)
        reach = g.reachable(a[0], a[1], 7200, g.hotspot_positions(
            np.array([1]), np.array([d[0]]), np.array([d[1]])))
        assert reach is not None
        return float(reach.seconds[0])

    crossing = _km(b, c) / build_drive_graph.FERRY_DEFAULT_KMH * 3600
    assert secs(tmp_path / "fast") == pytest.approx(secs(tmp_path / "g") - crossing / 2, rel=0.01)


def test_passenger_ferry_chains_pay_one_wait_per_boarding(tmp_path):
    import reweight_drive_graph

    # Mainland road 1-2; a passenger ferry 2 -> 10 -> 3 split at a junction in
    # the water (10); island road 3-4; then another passenger ferry 3 -> 5 on
    # to a second island's road 5-6.
    pts = {1: (44.0, -73.0), 2: (44.0, -72.99), 10: (44.01, -72.97), 3: (44.0, -72.95),
           4: (44.0, -72.94), 5: (44.0, -72.92), 6: (44.0, -72.91)}
    nodes = "".join(f'<node id="{k}" lat="{v[0]}" lon="{v[1]}" version="1"/>'
                    for k, v in pts.items())
    foot = '<tag k="route" v="ferry"/><tag k="motor_vehicle" v="no"/>'
    osm = tmp_path / "net.osm"
    osm.write_text(f"""<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6">{nodes}
  <way id="1" version="1"><nd ref="1"/><nd ref="2"/><tag k="highway" v="residential"/></way>
  <way id="2" version="1"><nd ref="2"/><nd ref="10"/>{foot}<tag k="duration" v="00:10"/></way>
  <way id="3" version="1"><nd ref="10"/><nd ref="3"/>{foot}<tag k="duration" v="00:15"/></way>
  <way id="4" version="1"><nd ref="3"/><nd ref="4"/><tag k="highway" v="residential"/></way>
  <way id="5" version="1"><nd ref="3"/><nd ref="5"/>{foot}<tag k="duration" v="00:12"/></way>
  <way id="6" version="1"><nd ref="5"/><nd ref="6"/><tag k="highway" v="residential"/></way>
</osm>
""")
    con = duckdb.connect(str(tmp_path / "h.duckdb"))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, ?)",
                    [(1, pts[3][0] + 0.002, pts[3][1]), (2, pts[5][0] + 0.002, pts[5][1])])
    con.close()
    build_drive_graph.build(str(osm), str(tmp_path / "h.duckdb"), str(tmp_path / "g"),
                            with_locations=True, min_component_nodes=1)
    reweight_drive_graph.reweight(tmp_path / "g", build_drive_graph.default_model(),
                                  tmp_path / "rw")
    drive = _km(pts[1], pts[2]) / RESIDENTIAL_KMH * 3600
    wait = build_drive_graph.FERRY_WAIT_S
    for graph_dir in (tmp_path / "g", tmp_path / "rw"):
        g = drive_time.DriveTimeGraph(graph_dir)
        reach = g.reachable(*pts[1], 4 * 3600, g.hotspot_positions(
            np.array([1, 2]), np.array([pts[3][0] + 0.002, pts[5][0] + 0.002]),
            np.array([pts[3][1], pts[5][1]])))
        assert reach is not None
        assert reach.via_landing.all() and reach.by_ferry.all()
        # Both segments of the first route, one wait (the junction has no roads)...
        assert reach.seconds[0] == pytest.approx(drive + 25 * 60 + wait, rel=0.01)
        # ...and on foot onto the next ferry from the island pier, a new wait.
        assert reach.seconds[1] == pytest.approx(drive + 37 * 60 + 2 * wait, rel=0.01)


def test_implausibly_slow_ferry_durations_are_capped(tmp_path):
    # A ~1.6 km car ferry tagged 10 hours (a typo, or a whole day's schedule).
    a, b, c = (44.0, -73.0), (44.0, -72.99), (44.0, -72.97)
    osm = tmp_path / "net.osm"
    osm.write_text(f"""<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6">
  <node id="1" lat="{a[0]}" lon="{a[1]}" version="1"/>
  <node id="2" lat="{b[0]}" lon="{b[1]}" version="1"/>
  <node id="3" lat="{c[0]}" lon="{c[1]}" version="1"/>
  <way id="1" version="1"><nd ref="1"/><nd ref="2"/><tag k="highway" v="residential"/></way>
  <way id="2" version="1"><nd ref="2"/><nd ref="3"/>
    <tag k="route" v="ferry"/><tag k="duration" v="10:00"/></way>
</osm>
""")
    con = duckdb.connect(str(tmp_path / "h.duckdb"))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.execute("INSERT INTO hotspots VALUES (1, ?, ?)", [c[0], c[1]])
    con.close()
    build_drive_graph.build(str(osm), str(tmp_path / "h.duckdb"), str(tmp_path / "g"),
                            with_locations=True, min_component_nodes=1)
    g = drive_time.DriveTimeGraph(tmp_path / "g")
    reach = g.reachable(a[0], a[1], 12 * 3600, g.hotspot_positions(
        np.array([1]), np.array([c[0]]), np.array([c[1]])))
    assert reach is not None
    crossing = _km(b, c) / build_drive_graph.FERRY_MIN_KMH * 3600
    drive = _km(a, b) / RESIDENTIAL_KMH * 3600
    assert reach.seconds[0] == pytest.approx(drive + crossing + build_drive_graph.FERRY_WAIT_S,
                                             rel=0.01)


def test_implausibly_slow_ferry_duration_is_capped(tmp_path):
    # A ~1.6 km car ferry tagged 10 hours (a whole day's schedule, or a typo).
    a, b, c, d = (44.0, -73.0), (44.0, -72.99), (44.0, -72.97), (44.0, -72.96)
    osm = tmp_path / "net.osm"
    osm.write_text(f"""<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6">
  <node id="1" lat="{a[0]}" lon="{a[1]}" version="1"/>
  <node id="2" lat="{b[0]}" lon="{b[1]}" version="1"/>
  <node id="3" lat="{c[0]}" lon="{c[1]}" version="1"/>
  <node id="4" lat="{d[0]}" lon="{d[1]}" version="1"/>
  <way id="1" version="1"><nd ref="1"/><nd ref="2"/><tag k="highway" v="residential"/></way>
  <way id="2" version="1"><nd ref="2"/><nd ref="3"/><tag k="route" v="ferry"/>
    <tag k="duration" v="10:00"/></way>
  <way id="3" version="1"><nd ref="3"/><nd ref="4"/><tag k="highway" v="residential"/></way>
</osm>
""")
    con = duckdb.connect(str(tmp_path / "h.duckdb"))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.execute("INSERT INTO hotspots VALUES (1, ?, ?)", [d[0], d[1]])
    con.close()
    build_drive_graph.build(str(osm), str(tmp_path / "h.duckdb"), str(tmp_path / "g"),
                            with_locations=True, min_component_nodes=1)
    g = drive_time.DriveTimeGraph(tmp_path / "g")
    reach = g.reachable(a[0], a[1], 24 * 3600, g.hotspot_positions(
        np.array([1]), np.array([d[0]]), np.array([d[1]])))
    assert reach is not None
    drive = (_km(a, b) + _km(c, d)) / RESIDENTIAL_KMH * 3600
    crossing = _km(b, c) / build_drive_graph.FERRY_MIN_KMH * 3600
    assert reach.seconds[0] == pytest.approx(drive + crossing + build_drive_graph.FERRY_WAIT_S,
                                             rel=0.01)


def test_impossible_posted_limits_are_ignored():
    posted = np.array([0.0, 100.0, 3540.0], np.float32)  # none, fine, a typo
    cls = np.full(3, build_drive_graph.CLASS_ID["motorway"])
    none, fine, typo = build_drive_graph.piece_speeds(
        cls, posted, np.zeros(3, np.float32), build_drive_graph.default_model())
    assert typo == none
    assert 60 < fine <= 100


@pytest.mark.parametrize("older", [False, True])
def test_kernels_compiled_ahead_fit_a_built_graph(tmp_path, older):
    drive_time.compile_kernels()
    a, b = (44.0, -73.0), (44.0, -72.99)
    osm = tmp_path / "t.osm"
    osm.write_text(f"""<osm version="0.6">
<node id="1" lat="{a[0]}" lon="{a[1]}" version="1"/>
<node id="2" lat="{b[0]}" lon="{b[1]}" version="1"/>
<way id="1" version="1"><nd ref="1"/><nd ref="2"/><tag k="highway" v="residential"/></way>
</osm>""")
    con = duckdb.connect(str(tmp_path / "h.duckdb"))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, latitude FLOAT, longitude FLOAT)")
    con.execute("INSERT INTO hotspots VALUES (1, ?, ?)", [b[0], b[1]])
    con.close()
    build_drive_graph.build(str(osm), str(tmp_path / "h.duckdb"), str(tmp_path / "g"),
                            with_locations=True, min_component_nodes=1)
    if older:  # no ferry flags, and wider cell offsets
        for name in ("edge_ferry", "rev_edge_ferry"):
            (tmp_path / "g" / f"{name}.npy").unlink()
        cells = np.load(tmp_path / "g" / "snap_cell_start.npy")
        np.save(tmp_path / "g" / "snap_cell_start.npy", cells.astype(np.int64))
    g = drive_time.DriveTimeGraph(tmp_path / "g")
    kernels: list[Any] = [drive_time._road_search, drive_time._snap_points]
    before = [set(k.signatures) for k in kernels]
    access = g.hotspot_positions(np.array([1, 2]), np.array([b[0]] * 2), np.array([b[1]] * 2))
    assert g.reachable(*a, 3600, access) is not None
    assert g.route_detours(*a, *b, 600, access) is not None
    for reverse in (False, True):
        g.hotspot_times(access, 0, 600, reverse=reverse)
    # Anything compiled now would hold up the first search after a deploy.
    assert [set(k.signatures) - known for k, known in zip(kernels, before, strict=True)] == [
        set(), set()]


# --- Delays: traffic lights, signs, crossings and bends ---------------------

# A 2.2 km road east along 44N in four parts, with a side road at each junction
# (nodes 3 and 5), and a hairpin road off its west end.
DELAY_XML = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6">
  <node id="1" lat="44.0" lon="-73.0000" version="1"/>
  <node id="2" lat="44.0" lon="-72.9950" version="1"><tag k="highway" v="crossing"/></node>
  <node id="3" lat="44.0" lon="-72.9900" version="1"><tag k="highway" v="traffic_signals"/></node>
  <node id="4" lat="44.0" lon="-72.9850" version="1"><tag k="highway" v="stop"/></node>
  <node id="5" lat="44.0" lon="-72.9800" version="1"/>
  <node id="6" lat="44.0" lon="-72.9750" version="1">
    <tag k="highway" v="crossing"/><tag k="crossing" v="unmarked"/></node>
  <node id="7" lat="44.0" lon="-72.9700" version="1"/>
  <node id="8" lat="44.01" lon="-72.9900" version="1"/>
  <node id="9" lat="44.01" lon="-72.9800" version="1"/>
  <node id="21" lat="43.9950" lon="-73.0000" version="1"/>
  <node id="22" lat="43.9950" lon="-72.9999" version="1"/>
  <node id="23" lat="43.9990" lon="-72.9999" version="1"/>
  <way id="10" version="1">
    <nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="5"/><nd ref="6"/><nd ref="7"/>
    <tag k="highway" v="secondary"/>
  </way>
  <way id="11" version="1"><nd ref="3"/><nd ref="8"/><tag k="highway" v="residential"/></way>
  <way id="12" version="1"><nd ref="5"/><nd ref="9"/><tag k="highway" v="residential"/></way>
  <way id="13" version="1"><nd ref="1"/><nd ref="21"/><nd ref="22"/><nd ref="23"/>
    <tag k="highway" v="secondary"/></way>
</osm>
"""
DELAYS = {"signal": 10.0, "stop": 6.0, "yield": 2.0, "crossing": 1.0, "curves": 1.0}


@pytest.fixture(scope="module")
def delay_build(tmp_path_factory):
    d = tmp_path_factory.mktemp("delays")
    (d / "net.osm").write_text(DELAY_XML)
    con = duckdb.connect(str(d / "hotspots.duckdb"))
    con.execute("CREATE TABLE hotspots AS SELECT 1::BIGINT AS locality_id, "
                "44.0005 AS latitude, -72.9870 AS longitude")
    con.close()

    def build(name, model=None):
        build_drive_graph.build(str(d / "net.osm"), str(d / "hotspots.duckdb"), str(d / name),
                                with_locations=True, min_component_nodes=1, model=model)
        return d / name

    build("plain")
    build("delayed", {**build_drive_graph.default_model(), "delays": DELAYS})
    return d


def _pieces(folder):
    """{(from, to) OSM node ids: row} of a build's road pieces, and its files."""
    art = folder.with_name(folder.name + "-build-artifacts")
    files = {p.stem: np.load(p) for p in art.glob("*.npy")}
    ids = files["node_osm_ids"]
    return {(int(ids[u]), int(ids[v])): i for i, (u, v) in
            enumerate(zip(files["piece_u"], files["piece_v"], strict=True))}, files


def test_builder_records_controls_bends_and_density(delay_build):
    row, files = _pieces(delay_build / "plain")
    # Halves: [signals, stops, yields, crossings].
    controls = {k: files["piece_controls"][i].tolist() for k, i in row.items()}
    assert controls[(1, 3)] == [1, 0, 0, 2]  # half the light, the whole crossing
    assert controls[(3, 5)] == [1, 1, 0, 0]  # a stop sign faces one way
    assert controls[(5, 7)] == [0, 0, 0, 0]  # an unmarked crossing doesn't count
    assert controls[(3, 8)] == [1, 0, 0, 0]
    curves = files["piece_curves"]
    assert curves[row[(1, 3)]].sum() == 0  # straight
    assert curves[row[(1, 23)]][0] > 0  # the hairpin's corners are in the slowest band
    assert (files["piece_density"] > 0).all()


def test_delays_change_times_by_what_was_recorded(delay_build):
    row, plain = _pieces(delay_build / "plain")
    row2, delayed = _pieces(delay_build / "delayed")
    extra = {k: delayed["piece_t"][row2[k]] - plain["piece_t"][i] for k, i in row.items()}
    assert extra[(1, 3)] == pytest.approx(5 + 1, abs=1e-3)
    assert extra[(3, 5)] == pytest.approx(5 + 3, abs=1e-3)
    assert extra[(5, 7)] == pytest.approx(0, abs=1e-3)
    assert 2 < extra[(1, 23)] < 30


def test_reweighting_with_delays_matches_building_with_them(delay_build, tmp_path):
    import reweight_drive_graph

    model = {**build_drive_graph.default_model(), "delays": DELAYS}
    out = tmp_path / "reweighted"
    reweight_drive_graph.reweight(delay_build / "plain", model, out)
    for name in ("weights", "rev_weights"):
        np.testing.assert_allclose(np.load(out / f"{name}.npy"),
                                   np.load(delay_build / "delayed" / f"{name}.npy"), rtol=1e-5)
    a, b = np.load(out / "hotspots.npz"), np.load(delay_build / "delayed" / "hotspots.npz")
    for k in ("tu", "tv"):
        np.testing.assert_allclose(a[k], b[k], rtol=1e-4, atol=1e-3)


def test_delays_need_a_graph_that_recorded_them(delay_build, tmp_path):
    import shutil

    import reweight_drive_graph

    shutil.copytree(delay_build / "plain", tmp_path / "old")
    art = tmp_path / "old-build-artifacts"
    shutil.copytree(delay_build / "plain-build-artifacts", art)
    (art / "piece_controls.npy").unlink()
    with pytest.raises(RuntimeError, match="before the builder recorded"):
        reweight_drive_graph.reweight(
            tmp_path / "old", {**build_drive_graph.default_model(), "delays": DELAYS},
            tmp_path / "out")


@pytest.mark.parametrize("step_m", [3.0, 12.0, 40.0])
def test_bend_speed_follows_the_radius_however_it_is_drawn(step_m):
    radius = 60.0
    a = np.arange(0, 2.5, step_m / radius)
    lat = 44.0 + radius * np.sin(a) / 111_195.0
    lon = -73.0 + radius * np.cos(a) / (111_195.0 * np.cos(np.radians(44.0)))
    cum = np.arange(len(a)) * 2 * radius * np.sin(step_m / radius / 2)
    kmh = build_drive_graph._bend_kmh(cum, lat, lon)
    middle = kmh[len(a) // 2]
    assert middle == pytest.approx(3.6 * np.sqrt(build_drive_graph.CURVE_ACCEL * radius), rel=0.12)
