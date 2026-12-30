"""Unit tests for the synthetic hotspot stage's clustering, naming and rules."""

import math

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
