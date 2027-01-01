"""Unit tests for the synthetic hotspot stage's clustering, naming and rules."""

import math

import duckdb
import numpy as np
import pandas as pd
import pytest

import synthetic_hotspots as syn


def _config(**settings) -> syn.SyntheticConfig:
    """Thresholds small enough for these tests' handful of pins, hotspots-first off."""
    return syn.SyntheticConfig(**{"min_cluster_size": 3, "min_observers": 5, "hotspot_km": 0.0,
                                  "hotspot_density_pins": 0, "cleanup_km": 0.0, **settings})


CONFIG = _config(workers=1)


def test_defaults_are_the_ones_picked_on_vermont():
    config = syn.SyntheticConfig()
    assert (config.min_cluster_size, config.min_observers) == (10, 10)
    assert (config.max_observer_share, config.solo_observer_share) == (0.5, True)
    assert (config.home_checklists, config.home_observer_share,
            config.home_stationary_share) == (200, 0.9, 0.8)
    assert (config.hotspot_km, config.hotspot_density_pins, config.cleanup_km) == (1.0, 25, 1.0)
    assert (config.hotspot_name_km, config.overlap_rule) == (0.0, "keep")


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


def test_place_name_hides_addresses_and_people():
    assert syn.place_name("483 Gore Rd, Highgate Center US-VT") == "Gore Rd, Highgate Center"
    assert (syn.place_name("2–232 Gore Rd, Highgate US-VT 44.29497, -73.20183")
            == "Gore Rd, Highgate")
    assert syn.place_name("Hill Farm 12 Gore Rd Highgate, Vt 05459") == "Gore Rd Highgate"
    assert syn.place_name("Route 17 east of Addison") == "Route 17 east of Addison"
    for private in ("Pat Doe's farm", "My yard", "Miller Farm", "44.7036x-73.1812", None):
        assert syn.place_name(private) is None


def test_place_name_keeps_names_in_any_script():
    for name in ("Étang du Nord", "東京", "Озеро Белое", "공원"):
        assert syn.place_name(name) == name
    assert syn.place_name("VT") is None
    assert syn.place_name("12 Main St, Burlington") == "Main St, Burlington"


def test_name_needs_enough_observers():
    names = ["Gore Rd", "Gore Road", "gore rd", "My yard", "Spot"]
    observers = [[1], [2], [3], [4], [5]]
    assert syn.name_votes(names, observers) == ("Gore Rd", 3)
    assert syn.name_is_agreed(3, CONFIG)
    assert not syn.name_is_agreed(2, CONFIG)
    # House numbers and region codes don't keep addresses on one road apart.
    names = ["483 Gore Rd, Highgate US-VT", "12 Gore Road, Highgate US-VT", "Gore Rd, Highgate"]
    assert syn.name_votes(names, [[1], [2], [2, 3]]) == ("Gore Rd, Highgate", 3)


def test_tiles_come_back_from_the_workers_in_order():
    def tile(first_id, n):
        lat, lon = _points((44.05, -73.10), n, seed=first_id)
        ids = np.arange(first_id, first_id + n)
        observers = [np.arange(i % 4, dtype=np.int64) for i in range(n)]  # some have none
        return pd.DataFrame({
            "locality_id": ids, "latitude": lat, "longitude": lon, "locality": "Gore Rd",
            "tile": str(first_id), "country": "c", "state": "s", "county": "c",
            "observers": observers, "observer_checklists": [o + 1 for o in observers],
            "observer_solo_checklists": observers, "checklists": 5, "stationary_share": 0.0})

    none = pd.DataFrame({"locality_id": [], "latitude": [], "longitude": [], "locality": []})
    config = syn.SyntheticConfig(min_cluster_size=3, workers=2)
    jobs = [(tile(first_id, n), none, config) for first_id, n in ((1, 5), (100, 40), (900, 12))]
    with syn.worker_pool(config) as pool:
        apart = syn._process_tiles(jobs, pool)
    here = syn._process_tiles(jobs, None)
    assert [[(s, ids.tolist()) for s, ids in clusters] for _, clusters in apart] == [
        [(s, ids.tolist()) for s, ids in clusters] for _, clusters in here]
    assert [clusters[0][0]["tile"] for _, clusters in here] == ["1", "100", "900"]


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
    row = {"n_observers": 6, "n_checklists": 20, "top_observer_checklists": 10,
           "radius_km": 0.1, "nearest_km": 0.3}
    row.update(overrides)
    return pd.Series(row)


@pytest.mark.parametrize("rule,row,action", [
    ("keep", _cluster(), "keep"),
    ("discard", _cluster(), "discard"),
    ("discard", _cluster(nearest_km=3.0), "keep"),
    ("discard", _cluster(nearest_km=math.nan), "keep"),
    ("keep", _cluster(n_observers=4), "too_few_observers"),
    ("keep", _cluster(top_observer_checklists=11), "mostly_one_observer"),
    ("keep", _cluster(radius_km=2.0), "too_spread_out"),
])
def test_overlap_rules(rule, row, action):
    assert syn.decide(row, _config(overlap_rule=rule, workers=1)) == action


def test_unknown_rule_is_refused():
    with pytest.raises(ValueError, match="overlap_rule"):
        _config(overlap_rule="maybe")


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
        "locality_id": [-1, -2, -3, -4], "county": ["A"] * 4, "action": ["keep"] * 3 + ["discard"],
        "n_observers": [6, 10, 5, 8], "n_checklists": [40, 30, 20, 10],
        "top_name": ["Gore Rd", "Pond", None, "Elsewhere"],
        "top_name_observers": [4, 2, 0, 8],
    })
    out = syn.naming_summary(clusters, _config())
    split = dict(zip(out["split"]["named by"], out["split"]["clusters"], strict=True))
    # Gore Rd: 4 agree. Pond: only 2 do. -3 has no typed name. -4 is discarded.
    assert split == {"typed names agree": 1, "needs Nominatim: no typed name": 1,
                     "needs Nominatim: typed names disagree": 1}
    grid = out["rule_grid"].set_index("min observers")
    assert grid.loc[2, "share 0.0"] == 2  # a lower minimum names Pond too
    assert grid.loc[2, "share 0.4"] == 1  # unless 40% have to agree
    assert list(out["nominatim_examples"]["locality_id"]) == [-2, -3]


def test_naming_summary_with_nothing_kept():
    clusters = pd.DataFrame({
        "locality_id": [-1], "county": ["A"], "action": ["too_few_observers"], "n_observers": [2],
        "n_checklists": [4], "top_name": ["Gore Rd"], "top_name_observers": [2]})
    out = syn.naming_summary(clusters, _config())
    assert out["split"]["clusters"].tolist() == [0, 0, 0] and out["agreed_examples"].empty


def test_close_groups_merge_without_hdbscan_epsilon():
    # Six tight groups about 130 m apart, all within the 250 m epsilon: one
    # cluster. HDBSCAN's own cluster_selection_epsilon crashed on this with
    # NumPy 2.4+ ("only 0-dimensional arrays can be converted to Python scalars").
    rng = np.random.default_rng(0)
    lat = np.concatenate([rng.normal(44.0 + i * 0.0012, 0.0001, 8) for i in range(6)])
    lon = rng.normal(-73.0, 0.0001, len(lat))
    labels = syn.cluster_points(lat, lon, _config())
    assert set(labels) == {0}


def test_far_groups_stay_separate():
    rng = np.random.default_rng(1)
    lat = np.concatenate([rng.normal(44.0, 0.0001, 10), rng.normal(44.02, 0.0001, 10)])  # 2.2 km
    lon = rng.normal(-73.0, 0.0001, 20)
    labels = syn.cluster_points(lat, lon, _config())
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
    assert set(syn.cluster_points(lat, lon, _config())) == {0}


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
            "observer_checklists": [[1, 1]] * 8, "observer_solo_checklists": [[1, 1]] * 8,
            "stationary_share": 0.0,
            "checklists": np.arange(1, 9)}))
    personal = pd.concat(frames, ignore_index=True)  # noqa: F841  (read by DuckDB)
    con.execute("CREATE TABLE personal AS SELECT * FROM personal")


HOTSPOTS = pd.DataFrame({
    "locality_id": [901, 902], "latitude": [44.80, 43.60], "longitude": [-73.00, -72.91],
    "locality": ["Far Meadow", "Mill Pond - Rutland (12 acres)"],
    "tile": ["US-VT-011", "US-VT-021"]})


def test_real_hotspots_take_their_locations_before_clustering():
    con = duckdb.connect()
    _personal_table(con)
    config = _config(workers=2, hotspot_km=0.2, hotspot_name_km=1.5,
                                 rare_word_share=1)
    clusters, _, joined = syn.find_clusters(con, config, HOTSPOTS)
    # Far Meadow's come by distance, Mill Pond's (0.8 km off) by name.
    assert clusters["locality_id"].tolist() == [-1]
    assert joined.groupby("hotspot_id")["by_name"].agg(["size", "all"]).to_numpy().tolist() == [
        [8, False], [8, True]]
    con.register("_clusters", clusters.assign(action="too_few_observers", name="x",
                                              nearest_hotspot_id=-1))
    con.register("hotspot_locs", HOTSPOTS)
    mapping = con.execute(syn.MEMBER_MAPPING_SQL).fetchdf()
    assert mapping.groupby("target_locality_id").size().to_dict() == {901: 8, 902: 8}
    assert not mapping["synthetic"].any()


def test_name_words_drop_addresses_and_regions():
    assert syn._name_words("12 Colchester Pond Road, Colchester, US-VT") == {
        "colchester", "pond", "rd", "colchesterpond", "pondrd"}
    assert "swanton" not in syn._name_words("US-VT-Swanton-Missisquoi NWR - 44.9664x-73.1752")
    assert "sandbar" in syn._name_words("Sand Bar State Park (Milton)")
    assert syn._name_words(None) == set()


def test_telling_words_are_rare_and_tight():
    # "delta" is used around one spot, "burlington" all over, "park" too often.
    names = [{"delta", "park"}] * 4 + [{"burlington"}] * 4 + [{"park"}] * 92
    lat = np.concatenate([np.full(4, 44.5), 44.0 + np.arange(4) / 5, np.full(92, 44.5)])
    config = _config(hotspot_name_km=1.5, rare_word_share=0.05)
    weights = syn.telling_words(names, lat, np.full(100, -73.0), {"delta", "burlington", "park"},
                                config)
    assert weights == {"delta": pytest.approx(math.log(25))}


def test_reach_shrinks_where_locations_are_dense():
    # 400 locations by one hotspot, 4 by the other.
    pins = pd.DataFrame({"locality_id": range(404), "locality": None, "longitude": -73.0,
                         "latitude": [44.505] * 400 + [44.805] * 4})  # 0.56 km north
    hotspots = pd.DataFrame({"locality_id": [1, 2], "latitude": [44.5, 44.8],
                             "longitude": -73.0, "locality": ["Town", "Country"]})
    joined = syn.assign_to_hotspots(
        pins, hotspots, _config(hotspot_km=1.0, hotspot_density_pins=10))
    assert joined["hotspot_id"].tolist() == [2] * 4
    assert len(syn.assign_to_hotspots(pins, hotspots, _config(hotspot_km=1.0))) == 404


def test_a_name_match_beats_a_nearer_hotspot():
    hotspots = pd.DataFrame({
        "locality_id": [1, 2], "latitude": [44.5, 44.505], "longitude": [-73.0, -73.0],
        "locality": ["Causeway", "Sand Bar State Park"], "tile": "t"})
    pins = pd.DataFrame({"locality_id": [10, 11, 12], "latitude": [44.5001, 44.5001, 44.52],
                         "longitude": -73.0, "locality": ["Sandbar State Park", "Spot", "Spot"]})
    joined = syn.assign_to_hotspots(
        pins, hotspots, _config(hotspot_km=0.5, hotspot_name_km=1.5))
    assert joined[["member_locality_id", "hotspot_id"]].to_numpy().tolist() == [[10, 2], [11, 1]]


def test_personal_locations_count_checklists_per_observer():
    # Observer 1: two outings alone and one with observer 2. Rows are species.
    rows = pd.DataFrame([(1, None, 11), (1, None, 11), (1, None, 12), (1, 7, 13), (2, 7, 14)],
                        columns=["observer_id", "group_id", "sampling_id"])
    rows = rows.astype({"group_id": "Int64"}).assign(
        protocol=["Stationary", "Stationary", "Traveling", "Stationary", "Traveling"],
        locality_type="P", locality_id=5, latitude=44.5, longitude=-73.0, locality="Pond",
        country="", country_code="US", state="", state_code="US-VT", county="",
        county_code="US-VT-007")
    con = duckdb.connect()
    con.register("rows", rows)
    location = con.execute(syn.personal_locations_sql("SELECT * FROM rows")).fetchdf().iloc[0]
    assert list(location["observers"]) == [1, 2]
    assert list(location["observer_checklists"]) == [3, 1]
    assert list(location["observer_solo_checklists"]) == [2, 0]
    assert (location["checklists"], location["tile"]) == (3, "US-VT-007")
    assert location["stationary_share"] == pytest.approx(2 / 3)
    for solo, top in ((True, 4), (False, 6)):
        summary = syn.summarize_cluster(pd.DataFrame([location, location]),
                                        _config(solo_observer_share=solo))
        assert (summary["n_observers"], summary["top_observer_checklists"]) == (2, top)


def test_collecting_in_pieces_gives_the_same_locations():
    # 20 locations: several species rows per checklist, some shared, some
    # without an observer, and location 3 with two spellings of its name.
    rows = pd.DataFrame([
        {"locality_id": place, "observer_id": None if visit == 4 else visit % 3 + 1,
         "sampling_id": place * 100 + visit, "group_id": place * 10 if visit < 2 else None,
         "protocol": "Stationary" if visit % 2 else "Traveling",
         "locality": "Pond " if place == 3 and visit == 2 else "Pond",
         "latitude": 44.0 + place / 100}
        for place in range(20) for visit in range(5) for _species in range(3)])
    rows = rows.astype({"observer_id": "Int64", "group_id": "Int64"}).assign(
        locality_type="P", longitude=-73.0, country="", country_code="US", state="",
        state_code="US-VT", county="", county_code="US-VT-007")
    con = duckdb.connect()
    con.register("rows", rows)
    columns = "* EXCLUDE (locality), TRIM(locality) AS locality"
    whole = con.execute(f"SELECT {columns} FROM ({syn.personal_locations_sql('FROM rows')}) "
                        "ORDER BY locality_id").fetchdf()
    for chunk in (100, 6):
        syn.collect_personal(con, "SELECT * FROM rows", chunk)
        pieces = con.execute(f"SELECT {columns} FROM personal ORDER BY locality_id").fetchdf()
        pd.testing.assert_frame_equal(pieces, whole)
    assert con.execute("SHOW TABLES").fetchall() == [("personal",), ("rows",)]


def test_share_of_a_memory_limit():
    assert syn.share_of("2GB", 0.5) == "1GB"
    assert syn.share_of("1.5 GiB", 0.2) == "0.3GiB"
    with pytest.raises(ValueError, match="80%"):
        syn.share_of("80%", 0.5)


def test_a_guide_on_every_shared_checklist_does_not_drop_a_lodge():
    # Observer 1 guided guests 2-11, one shared checklist each, and went out alone twice.
    lodge = pd.DataFrame({
        "locality_id": [5], "latitude": 10.4, "longitude": -84.0, "locality": "Lodge",
        "tile": "t", "country": "", "state": "", "county": "", "checklists": 12,
        "observers": [list(range(1, 12))], "observer_checklists": [[12] + [1] * 10],
        "observer_solo_checklists": [[2] + [0] * 10]})

    def reason(**settings):
        config = _config(min_observers=10, max_observer_share=0.5, **settings)
        return syn.drop_reason(syn.summarize_cluster(lodge, config), config)

    assert reason() is None
    assert reason(solo_observer_share=False) == "mostly_one_observer"


def test_busy_homes_are_left_out():
    # (checklists, the busiest observer's, their stationary share)
    rows = {"home": (200, 190, 0.8), "quiet": (199, 199, 1.0), "patch": (500, 500, 0.7),
            "shared": (200, 180, 1.0)}
    con = duckdb.connect()
    con.execute("CREATE TABLE personal (name VARCHAR, checklists BIGINT, "
                "observer_checklists BIGINT[], stationary_share DOUBLE)")
    con.executemany("INSERT INTO personal VALUES (?, ?, [?], ?)",
                    [(name, *row) for name, row in rows.items()])

    def homes(**settings):
        return con.execute("SELECT name FROM personal WHERE "
                           f"{syn.busy_home_sql(_config(**settings))}").fetchall()

    assert homes() == [("home",)]
    assert homes(home_checklists=0) == []


def test_a_busy_home_joins_no_hotspot():
    con = duckdb.connect()
    _personal_table(con)
    con.execute("UPDATE personal SET checklists = 300, observer_checklists = [300, 1], "
                "stationary_share = 1 WHERE locality_id = 101")  # by the hotspot Far Meadow
    clusters, members, joined = syn.find_clusters(
        con, _config(workers=1, hotspot_km=0.2), HOTSPOTS)
    assert sorted(joined["member_locality_id"]) == list(range(102, 109))
    assert 101 not in set(members["member_locality_id"])


def test_clean_up_moves_locations_to_closer_hotspots():
    # 20 pins in a line north, one every 0.1 km, with a hotspot at the south end,
    # and one pin beyond the end in no cluster.
    deg = 0.1 / 111.195
    pins = pd.DataFrame({
        "locality_id": range(1, 22), "latitude": [44.5 + i * deg for i in range(20)] + [44.5 - deg],
        "longitude": -73.0, "locality": None, "tile": "t", "country": "", "state": "",
        "county": "", "observers": [[i] for i in range(21)],
        "observer_checklists": [[1]] * 21, "observer_solo_checklists": [[1]] * 21,
        "checklists": 1}
    ).set_index("locality_id", drop=False)
    hotspots = pd.DataFrame({"locality_id": [90], "latitude": [44.5], "longitude": [-73.0],
                             "locality": ["Pier"]})
    ids = np.arange(1, 21)

    def run(**settings):
        config = _config(**{"min_cluster_size": 5, "min_observers": 5, **settings})
        joined, left = syn.clean_up(pins, [(syn.summarize_cluster(pins.loc[ids], config), ids)],
                                    hotspots, config)
        return sorted(joined["member_locality_id"]), [members.tolist() for _, members in left]

    # The centre is 0.95 km up: pins 1-5 are closer to the hotspot. Without them
    # it is 1.2 km up, and then 6 and 7 are closer to the hotspot too.
    assert run(cleanup_km=2.0) == ([*range(1, 8), 21], [list(range(8, 21))])
    # The hotspot is out of reach of 4-7: they are in neither.
    assert run(cleanup_km=0.25) == ([1, 2, 3, 21], [list(range(8, 21))])
    # Too few observers left: the hotspot takes all it can reach, the rest stay dropped.
    assert run(cleanup_km=1.05, min_observers=18) == ([*range(1, 12), 21], [list(range(12, 21))])
    assert run(cleanup_km=2.0, min_observers=18) == (list(range(1, 22)), [])
    # Mostly one observer: dropped later by decide, and its pins don't join.
    pins["observers"], pins["checklists"] = [[i, 99] for i in range(21)], 2
    pins["observer_checklists"] = pins["observer_solo_checklists"] = [[1, 2]] * 21
    assert run(cleanup_km=2.0) == ([*range(1, 8), 21], [list(range(8, 21))])
    assert run(cleanup_km=1.05, max_radius_km=0.1) == ([*range(1, 8), 21], [list(range(8, 21))])


def test_workers_give_the_same_clusters_as_one_process():
    con = duckdb.connect()
    _personal_table(con)
    clusters, members, joined = syn.find_clusters(con, CONFIG, HOTSPOTS)
    assert clusters["locality_id"].tolist() == [-101, -1, -201]
    assert clusters["tile"].tolist() == ["US-VT-011", "US-VT-011", "US-VT-021"]
    assert clusters["n_observers"].tolist() == [9, 9, 9]
    assert clusters["typed_name"].fillna("").tolist() == ["", "Gore Rd", "Mill Pond"]
    assert len(members) == 24
    assert joined.empty  # hotspots take nothing unless asked to
    # Several batches, in worker processes: same rows in the same order.
    pooled = syn.find_clusters(con, _config(workers=2, batch_locations=10), HOTSPOTS)
    pd.testing.assert_frame_equal(pooled[0], clusters, check_exact=True)
    pd.testing.assert_frame_equal(pooled[1], members, check_exact=True)
