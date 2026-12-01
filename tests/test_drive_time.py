"""Drive-time graph: builder end-to-end on a tiny synthetic OSM file, plus the search kernel."""

import math
import sys
from pathlib import Path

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
    t = graph.reachable(A[0], A[1], 3600, *pos)
    a_c = _km(A, C) / RESIDENTIAL_KMH * 3600
    c_d = _km(C, D) / PRIMARY_50_KMH * 3600
    assert t[0] == pytest.approx(_km(A, B) / RESIDENTIAL_KMH * 3600, rel=0.02)  # half-way along A-C
    assert t[1] == pytest.approx(a_c + c_d, rel=0.02)
    assert math.isinf(t[2])  # too far from any road to have a position


def test_oneway_and_private_road_make_d_a_dead_end(graph):
    pos = _positions(graph)
    t = graph.reachable(D[0], D[1], 3600, *pos)
    assert t[1] == pytest.approx(0, abs=1)
    assert math.isinf(t[0])  # can't leave D: C->D is one-way and D-A is private


def test_time_limit_is_respected(graph):
    pos = _positions(graph)
    t = graph.reachable(A[0], A[1], 150, *pos)  # B is ~115s away, D ~5.5 min
    assert np.isfinite(t[0]) and math.isinf(t[1])


def test_origin_far_from_roads_returns_none(graph):
    assert graph.reachable(46.0, -73.0, 3600, *_positions(graph)) is None


def test_repeated_queries_reset_scratch_state(graph):
    pos = _positions(graph)
    first = graph.reachable(A[0], A[1], 3600, *pos)
    graph.reachable(D[0], D[1], 3600, *pos)
    np.testing.assert_allclose(graph.reachable(A[0], A[1], 3600, *pos), first)
    assert np.isinf(graph._dist).all()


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
    dist = np.full(n, np.inf, np.float32)
    touched, n_touched = drive_time.bounded_dijkstra(
        indptr, indices, w, 0, np.float32(400), dist, np.empty(4, np.int32)
    )
    np.testing.assert_allclose(dist, expected, rtol=1e-4)
    assert n_touched == np.isfinite(expected).sum()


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
    t1 = graph.reachable(A[0], A[1], 3600, *_positions(graph))
    t2 = g2.reachable(A[0], A[1], 3600, *_positions(g2))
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
