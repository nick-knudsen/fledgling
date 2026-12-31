"""Unit tests for the synthetic hotspot stage's clustering, naming and rules."""

import math

import duckdb
import numpy as np
import pandas as pd
import pytest

import synthetic_hotspots as syn

CONFIG = syn.SyntheticConfig(workers=1)


@pytest.mark.parametrize("name,key", [
    ("Gore Rd, Highgate", "gore rd highgate"),
    ("Gore Road, Highgate", "gore rd highgate"),
    ("GORE RD. -- Highgate", "gore rd highgate"),
    ("Gore Rd, Highgate (44.937, -73.051)", "gore rd highgate"),
    ("Mount Philo & State Park", "mt philo & state park"),
    ("My backyard", None),
    ("Mom's house", None),
    ("12 Main St, Burlington", None),
    ("", None),
    (None, None),
])
def test_normalize_name(name, key):
    assert syn.normalize_name(name) == key


def test_agreed_name_needs_enough_observers():
    names = ["Gore Rd", "Gore Road", "gore rd", "My yard", "Spot"]
    observers = [[1], [2], [3], [4], [5]]
    assert syn.agreed_name(names, observers, 5, CONFIG) == "Gore Rd"
    assert syn.agreed_name(names[:2] + names[3:], observers[:4], 4, CONFIG) is None  # 2 agree
    # 3 agree, but not 40% of 10 observers.
    assert syn.agreed_name(names, observers, 10, CONFIG) is None


def _points(center, n, spread_deg=0.0004, seed=0):
    rng = np.random.default_rng(seed)
    lat = center[0] + rng.uniform(-spread_deg, spread_deg, n)
    lon = center[1] + rng.uniform(-spread_deg, spread_deg, n)
    return lat, lon


def test_cluster_tile_finds_tight_groups_and_trims_stragglers():
    lat1, lon1 = _points((44.05, -73.10), 8)
    lat2, lon2 = _points((44.20, -73.00), 6, seed=1)
    lat = np.concatenate([lat1, lat2, [44.10]])  # plus a lone point
    lon = np.concatenate([lon1, lon2, [-73.30]])
    ids = np.arange(1, len(lat) + 1)
    clusters = sorted(syn._cluster_tile((ids, lat, lon, CONFIG)), key=min)
    assert [sorted(c.tolist()) for c in clusters] == [list(range(1, 9)), list(range(9, 15))]


def test_duplicate_coordinates_count_once():
    lat = np.array([44.05] * 10)
    lon = np.array([-73.10] * 10)
    # Ten pins on one spot are one point: too few to cluster on their own.
    assert syn._cluster_tile((np.arange(10), lat, lon, CONFIG)) == []


def _cluster(**overrides):
    row = {"n_observers": 6, "radius_km": 0.1, "nearest_km": 0.3, "jaccard": 0.8}
    row.update(overrides)
    return pd.Series(row)


@pytest.mark.parametrize("rule,row,action", [
    ("keep", _cluster(), "keep"),
    ("merge", _cluster(), "merge"),
    ("merge", _cluster(jaccard=0.2), "keep"),
    ("merge", _cluster(jaccard=math.nan), "keep"),
    ("discard", _cluster(), "discard"),
    ("discard", _cluster(nearest_km=3.0), "keep"),
    ("merge", _cluster(nearest_km=math.nan), "keep"),
    ("keep", _cluster(n_observers=4), "too_few_observers"),
    ("keep", _cluster(radius_km=2.0), "too_spread_out"),
])
def test_overlap_rules(rule, row, action):
    assert syn.decide(row, syn.SyntheticConfig(overlap_rule=rule, workers=1)) == action


def test_unknown_rule_is_refused():
    with pytest.raises(ValueError, match="overlap_rule"):
        syn.SyntheticConfig(overlap_rule="maybe")


def test_nearest_hotspot_stays_in_the_tile():
    clusters = pd.DataFrame({"locality_id": [-1, -2], "latitude": [44.0, 44.0],
                             "longitude": [-73.0, -73.0], "tile": ["A", "B"]})
    hotspots = pd.DataFrame({"locality_id": [10, 20], "latitude": [44.001, 44.5],
                             "longitude": [-73.0, -73.0], "locality": ["Near", "Far"],
                             "tile": ["A", "B"]})
    out = syn.nearest_hotspots(clusters, hotspots)
    assert out["nearest_hotspot"].tolist() == ["Near", "Far"]
    assert out["nearest_km"].round(2).tolist() == [0.11, 55.6]


def test_naming_summary_splits_typed_and_nominatim():
    clusters = pd.DataFrame({
        "locality_id": [-1, -2, -3, -4], "county": ["A"] * 4, "action": ["keep"] * 3 + ["merge"],
        "n_observers": [6, 10, 5, 8], "n_checklists": [40, 30, 20, 10],
        "top_name": ["Gore Rd", "Pond", None, "Elsewhere"],
        "top_name_observers": [4, 3, 0, 8],
    })
    out = syn.naming_summary(clusters, syn.SyntheticConfig())
    split = dict(zip(out["split"]["named by"], out["split"]["clusters"], strict=True))
    # Gore Rd: 4 of 6 agree. Pond: 3 of 10 is under 40%. -3 has no typed name. -4 is merged.
    assert split == {"typed names agree": 1, "needs Nominatim: no typed name": 1,
                     "needs Nominatim: typed names disagree": 1}
    grid = out["rule_grid"].set_index("min observers")
    assert grid.loc[3, "share 0.3"] == 2  # a looser share names Pond too
    assert list(out["nominatim_examples"]["locality_id"]) == [-2, -3]


def test_close_groups_merge_without_hdbscan_epsilon():
    # Six tight groups about 130 m apart, all within the 250 m epsilon: one
    # cluster. HDBSCAN's own cluster_selection_epsilon crashed on this with
    # NumPy 2.4+ ("only 0-dimensional arrays can be converted to Python scalars").
    rng = np.random.default_rng(0)
    lat = np.concatenate([rng.normal(44.0 + i * 0.0012, 0.0001, 8) for i in range(6)])
    lon = rng.normal(-73.0, 0.0001, len(lat))
    labels = syn.cluster_points(lat, lon, syn.SyntheticConfig())
    assert set(labels) == {0}


def test_far_groups_stay_separate():
    rng = np.random.default_rng(1)
    lat = np.concatenate([rng.normal(44.0, 0.0001, 10), rng.normal(44.02, 0.0001, 10)])  # 2.2 km
    lon = rng.normal(-73.0, 0.0001, 20)
    labels = syn.cluster_points(lat, lon, syn.SyntheticConfig())
    assert len(set(labels[:10])) == 1 and len(set(labels[10:])) == 1
    assert labels[0] != labels[10] and -1 not in labels


def test_merge_close_clusters_joins_near_noise_and_keeps_far_noise():
    points = np.radians(np.array([[44.0, -73.0], [44.001, -73.0], [44.0015, -73.0],
                                  [44.1, -73.0], [44.1005, -73.0]]))
    labels = np.array([0, 1, -1, -1, -1])
    merged = syn.merge_close_clusters(points, labels, 0.25 / syn.EARTH_RADIUS_KM)
    # 111 m apart: one cluster, with the noise point 56 m on; the far pair of
    # noise points links only to itself, so it stays noise.
    assert list(merged) == [0, 0, 0, -1, -1]


def test_tight_group_keeps_its_outer_points():
    # Five points within about 50 m: plain HDBSCAN calls two of them noise,
    # HDBSCAN with epsilon (and this merge) keeps all five together.
    lat = np.array([44.5018, 44.5021, 44.5016, 44.5020, 44.5019])
    lon = np.array([-73.2000, -73.2004, -73.1996, -73.2002, -73.1998])
    assert set(syn.cluster_points(lat, lon, syn.SyntheticConfig())) == {0}


def _personal_table(con):
    """A `personal` table with two tiles: two groups of pins in one, one in the other."""
    spots = [("US-VT-011", (44.95, -73.05), "Gore Rd"), ("US-VT-011", (44.80, -73.00), None),
             ("US-VT-021", (43.60, -72.90), "Mill Pond")]
    frames = []
    for n, (tile, center, name) in enumerate(spots):
        lat, lon = _points(center, 8, seed=n)
        frames.append(pd.DataFrame({
            "locality_id": np.arange(8) + 1 + 100 * n, "latitude": lat, "longitude": lon,
            "locality": name, "tile": tile, "country": "United States", "state": "Vermont",
            "county": tile[-3:], "observers": [[i, i + 1] for i in range(8)],
            "checklists": np.arange(1, 9)}))
    personal = pd.concat(frames, ignore_index=True)  # noqa: F841  (read by DuckDB)
    con.execute("CREATE TABLE personal AS SELECT * FROM personal")


def test_workers_give_the_same_clusters_as_one_process():
    con = duckdb.connect()
    _personal_table(con)
    clusters, members = syn.find_clusters(con, CONFIG)
    assert clusters["locality_id"].tolist() == [-101, -1, -201]
    assert clusters["tile"].tolist() == ["US-VT-011", "US-VT-011", "US-VT-021"]
    assert clusters["n_observers"].tolist() == [9, 9, 9]
    assert clusters["typed_name"].fillna("").tolist() == ["", "Gore Rd", "Mill Pond"]
    assert len(members) == 24
    # Several batches, in worker processes: same rows in the same order.
    pooled = syn.find_clusters(con, syn.SyntheticConfig(workers=2, batch_locations=10))
    pd.testing.assert_frame_equal(pooled[0], clusters, check_exact=True)
    pd.testing.assert_frame_equal(pooled[1], members, check_exact=True)
