import io
import re
import shutil
import threading
from pathlib import Path
from typing import get_args

import duckdb
import pytest
from conftest import expected_prob
from fastapi.testclient import TestClient

import api
import route_planner
from hotspot_optimizer import CONFIDENCE_LEVELS


@pytest.fixture(autouse=True)
def no_world_graph(monkeypatch, tmp_path):
    """Region tests assume the regional graphs, even where a world graph is installed."""
    monkeypatch.setattr(api, "WORLD_REGION", api.DriveRegion(
        "World", tmp_path / "no-world-graph", api.WORLD_REGION.boxes))


@pytest.fixture
def client(monkeypatch, sample_db_path):
    monkeypatch.setattr(api, "DB_PATH", sample_db_path)
    monkeypatch.setattr(api, "_db", None)
    monkeypatch.setattr(api, "_taxonomy_cache", None)
    monkeypatch.setattr(api, "_search_areas_cache", None)
    monkeypatch.setattr(api, "_dataset_info_cache", None)
    # Never make real calls to the eBird API from tests.
    monkeypatch.setattr(api, "fetch_recent_species", lambda locality_id: set())
    return TestClient(api.app)


# --- /api/changelog -------------------------------------------------------


def test_parse_changelog_skips_unreleased_and_joins_wrapped_items():
    entries = api.parse_changelog(
        "# Changelog\n\nIntro.\n\n"
        "## Unreleased\n\n### Added\n- Hidden.\n\n"
        "## 1.10.0 - 2026-01-02\n\n### Added\n- Wrapped\n  item.\n- Second.\n\n"
        "### Removed\n- Gone.\n\n"
        "## 1.9.0 - 2026-01-02\n\n### Added\n- Same day.\n\n"
        "## 2026-01-01\n\n### Fixed\n- Old.\n"
    )
    assert [e.model_dump() for e in entries] == [
        {"version": "1.10.0", "date": "2026-01-02", "sections": [
            {"title": "Added", "items": ["Wrapped item.", "Second."]},
            {"title": "Removed", "items": ["Gone."]},
        ]},
        {"version": "1.9.0", "date": "2026-01-02", "sections": [
            {"title": "Added", "items": ["Same day."]},
        ]},
        {"version": None, "date": "2026-01-01", "sections": [
            {"title": "Fixed", "items": ["Old."]},
        ]},
    ]


def test_parse_changelog_skips_internal_sections_and_internal_only_releases():
    entries = api.parse_changelog(
        "## 1.0.1 - 2026-01-02\n\n### Internal\n- Hidden.\n\n"
        "## 1.0.0 - 2026-01-01\n\n### Added\n- Shown.\n\n### Internal\n- Hidden\n  wrapped.\n"
    )
    assert [e.model_dump() for e in entries] == [
        {"version": "1.0.0", "date": "2026-01-01", "sections": [
            {"title": "Added", "items": ["Shown."]},
        ]},
    ]


def test_parse_changelog_keeps_stray_bullets_out_of_the_previous_release():
    entries = api.parse_changelog(
        "## 1.1.0 - 2026-01-02\n\n### Added\n- Shown.\n\n"
        "## 1.0.0 - 2026-01-01\n- No section.\n\n"
        "## Not a release\n\n### Added\n- Hidden.\n"
    )
    assert [e.model_dump() for e in entries] == [
        {"version": "1.1.0", "date": "2026-01-02", "sections": [
            {"title": "Added", "items": ["Shown."]},
        ]},
    ]


def test_project_version_matches_newest_changelog_release():
    text = (api.BASE_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
    newest = re.search(r"^## (\d+\.\d+\.\d+) - ", text, re.MULTILINE)
    assert newest is not None
    assert newest[1] == api.VERSION == api.app.version


def test_changelog_endpoint_serves_repo_changelog(client):
    resp = client.get("/api/changelog")
    assert resp.status_code == 200
    entries = resp.json()
    assert entries
    assert all(s["items"] for e in entries for s in e["sections"])


# --- /api/optimize --------------------------------------------------------
# Same fixture data as test_hotspot_optimizer.py: hotspots 1-3, day_of_year=100,
# greedy order [1, 2, 3].


def test_optimize_happy_path(client):
    resp = client.post(
        "/api/optimize",
        json={"life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 3},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [h["locality_id"] for h in body["hotspots"]] == [1, 2, 3]
    expected_gain = expected_prob(1, "American Robin") + expected_prob(1, "Blue Jay")
    assert body["hotspots"][0]["marginal_gain"] == pytest.approx(expected_gain, abs=0.01)
    assert body["num_candidate_hotspots"] == 3
    assert body["geographic_filter"] == "All areas"


def test_optimize_missing_required_field_is_422(client):
    resp = client.post("/api/optimize", json={"life_list": [], "start_date": "2023-04-10"})
    assert resp.status_code == 422


def test_optimize_invalid_date_is_422(client):
    resp = client.post(
        "/api/optimize",
        json={"life_list": [], "start_date": "not-a-date", "end_date": "2023-04-10"},
    )
    assert resp.status_code == 422


def test_optimize_negative_k_returns_empty_selection_not_error(client):
    # No explicit validation on k today - document current behavior rather
    # than assume it: negative k degrades to an empty selection, not a crash.
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": -1,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["hotspots"] == []


def test_optimize_no_matching_data_returns_empty_result(client):
    resp = client.post(
        "/api/optimize",
        json={"life_list": [], "start_date": "2023-01-01", "end_date": "2023-01-01", "k": 5},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["hotspots"] == []
    assert body["total_expected_lifers"] == 0


def test_optimize_state_counties_filter(client):
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 5,
            "state_counties": [{"state": "NH", "county": "County2"}],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [h["locality_id"] for h in body["hotspots"]] == [3]
    assert body["geographic_filter"] == "County2"


def test_optimize_driving_filter_restricts_to_returned_ids(client, monkeypatch):
    monkeypatch.setattr(api, "drive_time_filter_hotspots", lambda lat, lon, mins: {
        2: api.DriveInfo(minutes=25, off_road_km=None, by_ferry=False),
        3: api.DriveInfo(minutes=28, off_road_km=6.2, by_ferry=True, from_landing=True),
    })
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 5,
            "center_lat": 41.0, "center_lon": -71.0, "max_driving_minutes": 30,
        },
    )
    assert resp.status_code == 200
    hotspots = {h["locality_id"]: h for h in resp.json()["hotspots"]}
    assert sorted(hotspots) == [2, 3]
    assert (hotspots[2]["drive_minutes"], hotspots[2]["off_road_km"],
            hotspots[2]["by_ferry"]) == (25, None, False)
    assert (hotspots[3]["drive_minutes"], hotspots[3]["off_road_km"],
            hotspots[3]["by_ferry"], hotspots[3]["from_landing"]) == (28, 6.2, True, True)


def test_optimize_without_driving_filter_has_no_drive_fields(client):
    resp = client.post(
        "/api/optimize",
        json={"life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 3},
    )
    assert all("drive_minutes" not in h for h in resp.json()["hotspots"])


def test_optimize_driving_filter_no_candidates_short_circuits(client, monkeypatch):
    monkeypatch.setattr(api, "drive_time_filter_hotspots", lambda lat, lon, mins: {})
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 5,
            "center_lat": 41.0, "center_lon": -71.0, "max_driving_minutes": 30,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["hotspots"] == []
    assert body["geographic_filter"] == "Within 30 min drive"


def test_optimize_partial_driving_filter_fields_are_ignored(client, monkeypatch):
    # All three of center_lat/center_lon/max_driving_minutes are required to
    # activate the driving filter - partial input should just be ignored,
    # not raise or silently misbehave.
    called = False

    def fail_if_called(*a, **kw):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(api, "drive_time_filter_hotspots", fail_if_called)
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 5,
            "center_lat": 41.0,
        },
    )
    assert resp.status_code == 200
    assert not called
    assert [h["locality_id"] for h in resp.json()["hotspots"]] == [1, 2, 3]


def test_optimize_out_of_region_center_is_422(client, monkeypatch):
    called = False

    def fail_if_called(*a, **kw):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(api, "drive_time_filter_hotspots", fail_if_called)
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 5,
            "center_lat": 51.5, "center_lon": -0.1, "max_driving_minutes": 30,  # London
        },
    )
    assert resp.status_code == 422
    assert not called


def test_optimize_driving_filter_graph_missing_is_503(client, monkeypatch):
    monkeypatch.setattr(api, "_hotspot_positions", {})
    monkeypatch.setattr(api, "get_graph", lambda d: None)
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 5,
            "center_lat": 41.0, "center_lon": -71.0, "max_driving_minutes": 30,
        },
    )
    assert resp.status_code == 503


def test_driving_filter_uses_the_graph_of_the_centers_region(monkeypatch):
    requested = []

    def no_graph(graph_dir):
        requested.append(graph_dir)
        return None

    monkeypatch.setattr(api, "_hotspot_positions", {})
    monkeypatch.setattr(api, "get_graph", no_graph)
    for lat, lon in [(41.0, -71.0), (-43.5, 172.6)]:  # Rhode Island, Christchurch
        with pytest.raises(api.DriveTimeUnavailable):
            api.drive_time_filter_hotspots(lat, lon, 30)
    assert [d.name for d in requested] == ["drivegraph", "drivegraph-nz"]


@pytest.mark.parametrize("minutes", [0, -5, 481])
def test_optimize_driving_minutes_out_of_range_is_422(client, monkeypatch, minutes):
    monkeypatch.setattr(api, "drive_time_filter_hotspots", lambda lat, lon, mins: {
        2: api.DriveInfo(minutes=25, off_road_km=None, by_ferry=False)})
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10", "k": 5,
            "center_lat": 41.0, "center_lon": -71.0, "max_driving_minutes": minutes,
        },
    )
    assert resp.status_code == 422


# --- is_in_supported_driving_region -----------------------------------------


def test_region_check_accepts_conus():
    assert api.is_in_supported_driving_region(41.0, -71.0)  # Rhode Island


def test_region_check_accepts_alaska():
    assert api.is_in_supported_driving_region(61.2, -149.9)  # Anchorage


def test_region_check_accepts_hawaii():
    assert api.is_in_supported_driving_region(21.3, -157.9)  # Honolulu


def test_region_check_accepts_puerto_rico():
    assert api.is_in_supported_driving_region(18.4, -66.1)  # San Juan


def test_region_check_accepts_canada():
    assert api.is_in_supported_driving_region(43.7, -79.4)  # Toronto


def test_region_check_accepts_mexico():
    assert api.is_in_supported_driving_region(19.4, -99.1)  # Mexico City


def test_region_check_rejects_unsupported_regions():
    assert not api.is_in_supported_driving_region(40.4, -3.7)  # Madrid
    assert not api.is_in_supported_driving_region(-33.9, 151.2)  # Sydney


@pytest.mark.parametrize("lat,lon", [
    (-36.85, 174.76),   # Auckland
    (-41.29, 174.78),   # Wellington
    (-45.87, 170.50),   # Dunedin
    (-46.90, 168.13),   # Stewart Island
    (-43.95, -176.56),  # Chatham Islands (east of the antimeridian)
])
def test_region_check_accepts_new_zealand(lat, lon):
    region = api.driving_region(lat, lon)
    assert region is not None and region.name == "New Zealand"


def test_drive_regions_do_not_overlap():
    # Check each region's box corners and centers against the other regions.
    for r in api.DRIVE_REGIONS:
        for min_lat, max_lat, min_lon, max_lon in r.boxes:
            for lat in (min_lat, (min_lat + max_lat) / 2, max_lat):
                for lon in (min_lon, (min_lon + max_lon) / 2, max_lon):
                    assert [o.name for o in api.DRIVE_REGIONS if o.contains(lat, lon)] == [r.name]


def test_region_check_rejects_western_aleutians():
    # Known limitation: a plain (min_lon, max_lon) box can't represent the
    # western Aleutians without antimeridian-wraparound logic (they sit at
    # positive longitude past 180deg). If this ever starts passing, update
    # the comment on _NORTH_AMERICA_BOXES - it means the gap got fixed.
    assert not api.is_in_supported_driving_region(52.9, 173.2)  # Attu Island


# --- /api/search-hotspots --------------------------------------------------


def _optimize(client, **params):
    resp = client.post(
        "/api/optimize",
        json={"start_date": "2023-04-10", "end_date": "2023-04-10", **params},
    )
    assert resp.status_code == 200
    return resp.json()


def _add_foreign_hotspots(db_path):
    """Copies of hotspot 1's data in Canada (4) and Mexico (5)."""
    con = duckdb.connect(db_path)
    try:
        for idx, lid, state, country in [(4, 4, "CA-QC", "CA"), (5, 5, "MX-OAX", "MX")]:
            con.execute(
                "INSERT INTO hotspots VALUES (?, ?, ?, 50.0, -70.0, 'X', ?, ?, 10)",
                [idx, lid, f"Hotspot {country}", state, country],
            )
            con.execute(
                "INSERT INTO detection_counts SELECT day_of_year, ?, species_idx, k, n "
                "FROM detection_counts WHERE hotspot_idx = "
                "(SELECT hotspot_idx FROM hotspots WHERE locality_id = 1)",
                [idx],
            )
    finally:
        con.close()


def test_optimize_multiple_countries(client, sample_db_path):
    _add_foreign_hotspots(sample_db_path)

    def ids(**params):
        return sorted(h["locality_id"] for h in _optimize(client, k=10, **params)["hotspots"])

    assert ids() == [1, 2, 3, 4, 5]
    assert ids(countries=["CA", "MX"]) == [4, 5]
    assert ids(country="CA") == [4]
    assert ids(states=["VT", "CA-QC"], countries=["US", "CA"]) == [1, 2, 4]
    assert _optimize(client, countries=["CA", "MX"])["geographic_filter"] == "CA, MX"


def test_optimize_offset_continues_the_same_ranking(client):
    full = _optimize(client, k=3)
    first = _optimize(client, k=2)
    rest = _optimize(client, k=2, offset=2)
    assert first["hotspots"] + rest["hotspots"] == full["hotspots"]
    assert rest["total_expected_lifers"] == full["total_expected_lifers"]
    assert [first["has_more"], rest["has_more"], full["has_more"]] == [True, False, False]
    assert _optimize(client, k=2, offset=10)["hotspots"] == []


def test_optimize_negative_offset_is_422(client):
    resp = client.post(
        "/api/optimize",
        json={"start_date": "2023-04-10", "end_date": "2023-04-10", "offset": -1},
    )
    assert resp.status_code == 422


def test_optimize_reports_whether_hotspots_were_recently_birded(client, monkeypatch):
    recent = {1: {"Blue Jay"}, 2: set(), 3: None}  # None: the eBird lookup failed
    monkeypatch.setattr(api, "fetch_recent_species", recent.get)
    hotspots = {h["locality_id"]: h for h in _optimize(client, k=3)["hotspots"]}
    assert {i: h["recently_birded"] for i, h in hotspots.items()} == {1: True, 2: False, 3: None}
    observed = {
        i: {sp["common_name"] for sp in h["target_species"] if sp["recently_observed"]}
        for i, h in hotspots.items()
    }
    assert observed == {1: {"Blue Jay"}, 2: set(), 3: set()}


def test_fetch_recent_species_is_none_when_ebird_fails(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("unreachable")

    monkeypatch.setattr(api, "urlopen", fail)
    assert api.fetch_recent_species(1) is None


def _fail_if_called(*args):
    raise AssertionError("looked up recent sightings")


def test_optimize_can_skip_recent_sightings(client, monkeypatch):
    monkeypatch.setattr(api, "fetch_recent_species", _fail_if_called)
    hotspots = _optimize(client, k=3, include_recent=False)["hotspots"]
    assert hotspots
    for h in hotspots:
        assert "recently_birded" not in h
        assert all("recently_observed" not in sp for sp in h["target_species"])


def test_hotspot_details_can_skip_recent_sightings(client, monkeypatch):
    monkeypatch.setattr(api, "fetch_recent_species", _fail_if_called)
    resp = client.post("/api/hotspot-details", json={
        "locality_id": 1, "start_date": "2023-04-10", "end_date": "2023-04-10",
        "include_recent": False,
    })
    assert resp.status_code == 200
    assert resp.json()["target_species"]
    assert "recently_birded" not in resp.json()


@pytest.mark.parametrize(
    ("found", "expected"),
    [({"Wood Thrush", "Blue Jay"}, ["Blue Jay", "Wood Thrush"]), (set(), []), (None, None)],
)
def test_recent_species(client, monkeypatch, found, expected):
    monkeypatch.setattr(api, "fetch_recent_species", {1: found}.get)
    resp = client.get("/api/hotspots/1/recent-species")
    assert resp.status_code == 200
    assert resp.json() == {"species": expected}


def test_recent_species_gives_up_on_a_slow_ebird(client, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(api, "EBIRD_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(api, "fetch_recent_species", lambda locality_id: release.wait(10))
    try:
        assert client.get("/api/hotspots/1/recent-species").json() == {"species": None}
    finally:
        release.set()


def test_search_hotspots_filters_by_multiple_countries(client, sample_db_path):
    _add_foreign_hotspots(sample_db_path)
    resp = client.get("/api/search-hotspots", params={"q": "Hotspot", "countries": ["CA", "MX"]})
    assert resp.status_code == 200
    assert [r["locality_id"] for r in resp.json()] == [4, 5]


def test_search_hotspots_query_too_short_returns_empty(client):
    resp = client.get("/api/search-hotspots", params={"q": "H"})
    assert resp.status_code == 200
    assert resp.json() == []


def test_search_hotspots_matches_by_substring(client):
    resp = client.get("/api/search-hotspots", params={"q": "Hotspot"})
    assert resp.status_code == 200
    names = [r["locality"] for r in resp.json()]
    assert names == ["Hotspot A", "Hotspot B", "Hotspot C"]


def test_search_hotspots_filters_by_state(client):
    resp = client.get("/api/search-hotspots", params={"q": "Hotspot", "states": "NH"})
    assert resp.status_code == 200
    assert [r["locality_id"] for r in resp.json()] == [3]


def test_search_hotspots_filters_by_state_counties(client):
    resp = client.get(
        "/api/search-hotspots", params={"q": "Hotspot", "state_counties": "VT|County1"}
    )
    assert resp.status_code == 200
    assert sorted(r["locality_id"] for r in resp.json()) == [1, 2]


def test_search_hotspots_malformed_state_counties_pair_is_skipped(client):
    # Missing the "|" delimiter: the pair is dropped, `pairs` ends up empty,
    # and the code falls back to its "1=1" default - i.e. a garbled filter
    # silently behaves as *no* geo filter, not as "no results". Documenting
    # this as current behavior rather than assuming it's "obviously" one or
    # the other.
    resp = client.get(
        "/api/search-hotspots", params={"q": "Hotspot", "state_counties": "VT-County1"}
    )
    assert resp.status_code == 200
    assert sorted(r["locality_id"] for r in resp.json()) == [1, 2, 3]


# --- /api/hotspot-details --------------------------------------------------


def test_hotspot_details_happy_path(client):
    resp = client.post(
        "/api/hotspot-details",
        json={"locality_id": 1, "start_date": "2023-04-10", "end_date": "2023-04-10"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["locality_id"] == 1
    # Sorted descending by probability: American Robin (9/10) before Blue Jay (5/10).
    assert [s["common_name"] for s in body["target_species"]] == ["American Robin", "Blue Jay"]


def test_hotspot_details_unknown_locality_id_is_404(client):
    resp = client.post(
        "/api/hotspot-details",
        json={"locality_id": 999, "start_date": "2023-04-10", "end_date": "2023-04-10"},
    )
    assert resp.status_code == 404


def test_hotspot_details_non_integer_locality_id_is_422(client):
    resp = client.post(
        "/api/hotspot-details",
        json={"locality_id": "not-an-id", "start_date": "2023-04-10", "end_date": "2023-04-10"},
    )
    assert resp.status_code == 422


def test_hotspot_details_no_matching_data_returns_basic_info(client):
    resp = client.post(
        "/api/hotspot-details",
        json={"locality_id": 1, "start_date": "2023-01-01", "end_date": "2023-01-01"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["locality_id"] == 1
    assert body["target_species"] == []


# --- /api/region-names -----------------------------------------------------
# subnational1.csv is read from the database's folder, which for the test
# database is tmp_path.


def test_region_names_maps_country_and_subnational_codes(client, tmp_path):
    (tmp_path / "subnational1.csv").write_text(
        "country_code,country_name,subnational1_code,subnational1_name\n"
        "US,United States,US-VT,Vermont\n"
        "US,United States,US-NH,New Hampshire\n"
    )

    resp = client.get("/api/region-names")
    assert resp.status_code == 200
    body = resp.json()
    assert body["US"] == "United States"
    assert body["US-VT"] == "Vermont"
    assert body["US-NH"] == "New Hampshire"


# --- /api/search-areas, /api/species ---------------------------------------


def test_search_areas_shape(client):
    resp = client.get("/api/search-areas")
    assert resp.status_code == 200
    body = resp.json()
    # DISTINCT collapses hotspots 1 and 2, which share (US, VT, County1).
    assert body["US"]["VT"] == ["County1"]
    assert body["US"]["NH"] == ["County2"]


def test_search_areas_is_cached_across_calls(client, monkeypatch):
    first = client.get("/api/search-areas").json()
    assert api._search_areas_cache is not None
    monkeypatch.setattr(api, "get_cursor", lambda: pytest.fail("queried the database again"))
    assert client.get("/api/search-areas").json() == first


def test_species_excludes_non_species_categories(client):
    resp = client.get("/api/species")
    assert resp.status_code == 200
    body = resp.json()
    assert [row["comName"] for row in body] == ["American Robin", "Blue Jay", "Cedar Waxwing"]


def test_species_is_cached_across_calls(client):
    first = client.get("/api/species").json()
    second = client.get("/api/species").json()
    assert first == second
    assert api._taxonomy_cache is not None


# --- confidence levels -----------------------------------------------------


def test_confidence_literal_matches_optimizer_levels():
    assert set(get_args(api.Confidence)) == set(CONFIDENCE_LEVELS)


def test_optimize_lower_confidence_raises_expected_lifers(client):
    totals = []
    for confidence in sorted(CONFIDENCE_LEVELS, reverse=True):
        resp = client.post(
            "/api/optimize",
            json={
                "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10",
                "k": 3, "confidence": confidence,
            },
        )
        assert resp.status_code == 200
        totals.append(resp.json()["total_expected_lifers"])
    assert totals == sorted(totals)
    assert totals[0] < totals[-1]


def test_optimize_rejects_unsupported_confidence(client):
    resp = client.post(
        "/api/optimize",
        json={
            "life_list": [], "start_date": "2023-04-10", "end_date": "2023-04-10",
            "confidence": 80,
        },
    )
    assert resp.status_code == 422


def test_hotspot_details_applies_confidence(client):
    probs = {}
    for confidence in (90, 60):
        resp = client.post(
            "/api/hotspot-details",
            json={
                "locality_id": 1, "start_date": "2023-04-10", "end_date": "2023-04-10",
                "confidence": confidence,
            },
        )
        robin = next(s for s in resp.json()["target_species"]
                     if s["common_name"] == "American Robin")
        probs[confidence] = robin["probability"]
    assert probs[90] == pytest.approx(expected_prob(1, "American Robin", 90), abs=1e-4)
    assert probs[60] == pytest.approx(expected_prob(1, "American Robin", 60), abs=1e-4)


# --- frontend --------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/index.html"])
def test_page_links_change_when_assets_change(client, monkeypatch, tmp_path, path):
    static = tmp_path / "static"
    shutil.copytree(api.STATIC_DIR, static)
    monkeypatch.setattr(api, "STATIC_DIR", static)

    def asset_urls():
        resp = client.get(path)
        assert resp.headers["cache-control"] == "no-cache"
        return re.findall(r'"(/(?:app\.js|styles\.css)[^"]*)"', resp.text)

    before = asset_urls()
    assert len(before) == 2
    assert all("?v=" in url and client.get(url).status_code == 200 for url in before)

    with open(static / "app.js", "a") as f:
        f.write("// changed")
    after = asset_urls()
    assert after[0] == before[0]  # styles.css
    assert after[1] != before[1]  # app.js


# --- /api/dataset-info -----------------------------------------------------


def test_dataset_info_missing_table_returns_empty(client):
    assert client.get("/api/dataset-info").json() == {}


def test_installed_world_graph_serves_every_search(monkeypatch, tmp_path):
    world = api.DriveRegion("World", tmp_path / "drivegraph-world", api.WORLD_REGION.boxes)
    monkeypatch.setattr(api, "WORLD_REGION", world)
    assert api.driving_region(51.5, -0.1) is None  # London: no regional graph
    (world.graph_dir).mkdir()
    (world.graph_dir / "meta.json").write_text("{}")
    for lat, lon in [(51.5, -0.1), (41.0, -71.0), (-43.5, 172.6), (-17.7, 178.1)]:
        assert api.driving_region(lat, lon) is world
    assert api.is_in_supported_driving_region(51.5, -0.1)


def _add_recent_windows_and_synthetic(db_path):
    """Give the fixture DB the newer layout: a (k, n) pair per recent window on
    detection_counts (0 everywhere, except the last 5 years where only Hotspot A
    has Blue Jay) and a synthetic flag on hotspots, with hotspot 3 synthetic."""
    con = duckdb.connect(db_path)
    try:
        for column in ("k_10y", "n_10y", "k_5y", "n_5y"):
            con.execute(f"ALTER TABLE detection_counts ADD COLUMN {column} UINTEGER DEFAULT 0")
        con.execute("""
            UPDATE detection_counts d SET k_5y = d.k, n_5y = d.n
            FROM hotspots h, taxa t
            WHERE h.hotspot_idx = d.hotspot_idx AND t.species_idx = d.species_idx
                AND h.locality_id = 1 AND t.common_name = 'Blue Jay'
        """)
        con.execute("ALTER TABLE hotspots ADD COLUMN synthetic BOOLEAN DEFAULT false")
        con.execute("UPDATE hotspots SET synthetic = (locality_id = 3)")
    finally:
        con.close()


def test_optimize_recent_years_uses_that_window(client, sample_db_path):
    _add_recent_windows_and_synthetic(sample_db_path)
    every_year = _optimize(client, k=10)["hotspots"]
    assert {h["locality_id"] for h in every_year} == {1, 2, 3}

    recent = _optimize(client, k=10, recent_years=5)["hotspots"]
    assert [(h["locality_id"], [sp["common_name"] for sp in h["target_species"]])
            for h in recent] == [(1, ["Blue Jay"])]


def test_optimize_marks_synthetic_hotspots(client, sample_db_path):
    _add_recent_windows_and_synthetic(sample_db_path)
    flags = {h["locality_id"]: h["synthetic"] for h in _optimize(client, k=10)["hotspots"]}
    assert flags == {1: False, 2: False, 3: True}


def test_exclude_synthetic_leaves_out_synthetic_hotspots(client, sample_db_path):
    _add_recent_windows_and_synthetic(sample_db_path)
    hotspots = _optimize(client, k=10, exclude_synthetic=True)["hotspots"]
    assert {h["locality_id"] for h in hotspots} == {1, 2}

    def search(**params):
        found = client.get("/api/search-hotspots", params={"q": "Hotspot", **params}).json()
        return {h["locality_id"] for h in found}

    assert search() == {1, 2, 3}
    assert search(exclude_synthetic=True) == {1, 2}


def test_exclude_synthetic_changes_nothing_on_an_old_database(client):
    hotspots = _optimize(client, k=10, exclude_synthetic=True)["hotspots"]
    assert {h["locality_id"] for h in hotspots} == {1, 2, 3}
    resp = client.get("/api/search-hotspots", params={"q": "Hotspot", "exclude_synthetic": True})
    assert len(resp.json()) == 3


def test_old_database_has_no_synthetic_hotspots_or_recent_years(client):
    assert all(not h["synthetic"] for h in _optimize(client, k=10)["hotspots"])
    resp = client.post("/api/optimize", json={
        "start_date": "2023-04-10", "end_date": "2023-04-10", "recent_years": 5})
    assert resp.status_code == 422
    resp = client.post("/api/hotspot-details", json={
        "locality_id": 1, "start_date": "2023-04-10", "end_date": "2023-04-10",
        "recent_years": 10})
    assert resp.status_code == 422


def test_recent_years_must_be_5_or_10(client):
    resp = client.post("/api/optimize", json={
        "start_date": "2023-04-10", "end_date": "2023-04-10", "recent_years": 7})
    assert resp.status_code == 422


def test_hotspot_details_recent_years_and_synthetic(client, sample_db_path):
    _add_recent_windows_and_synthetic(sample_db_path)
    resp = client.post("/api/hotspot-details", json={
        "locality_id": 1, "start_date": "2023-04-10", "end_date": "2023-04-10",
        "recent_years": 5})
    assert resp.status_code == 200
    body = resp.json()
    assert [sp["common_name"] for sp in body["target_species"]] == ["Blue Jay"]
    assert body["synthetic"] is False
    resp = client.post("/api/hotspot-details", json={
        "locality_id": 3, "start_date": "2023-04-10", "end_date": "2023-04-10"})
    assert resp.json()["synthetic"] is True


def _record_ebird_calls(monkeypatch, db_path):
    """Add synthetic hotspot -5001 and answer eBird requests with one Blue Jay.
    Returns the list of URLs requested."""
    with duckdb.connect(str(db_path)) as con:
        con.execute("UPDATE hotspots SET locality_id = -5001, latitude = 44.123456, "
                    "longitude = -72.654321 WHERE locality_id = 3")
    monkeypatch.setattr(api, "DB_PATH", db_path)
    monkeypatch.setattr(api, "_db", None)
    urls = []

    def fake_urlopen(req, timeout):
        urls.append(req.full_url)
        return io.BytesIO(b'[{"comName": "Blue Jay"}]')

    monkeypatch.setattr(api, "urlopen", fake_urlopen)
    return urls


def test_synthetic_hotspots_look_up_sightings_nearby(monkeypatch, sample_db_path):
    urls = _record_ebird_calls(monkeypatch, sample_db_path)
    assert api.fetch_recent_species(-5001) == {"Blue Jay"}
    assert urls == ["https://api.ebird.org/v2/data/obs/geo/recent"
                    "?lat=44.123456&lng=-72.654321&dist=1&back=30"]


def test_real_hotspots_look_up_their_own_sightings(monkeypatch, sample_db_path):
    urls = _record_ebird_calls(monkeypatch, sample_db_path)
    assert api.fetch_recent_species(1) == {"Blue Jay"}
    assert urls == ["https://api.ebird.org/v2/data/obs/L1/recent?back=30"]


def test_unknown_synthetic_hotspot_has_no_sightings(monkeypatch, sample_db_path):
    urls = _record_ebird_calls(monkeypatch, sample_db_path)
    assert api.fetch_recent_species(-1) is None
    assert urls == []


def test_route_plan_uses_recent_years_and_marks_or_excludes_synthetic(
        client, sample_db_path, monkeypatch):
    drive = route_planner.RouteCandidate(1000.0, 2600.0)
    info = api.DriveInfo(minutes=17, off_road_km=None, by_ferry=False)
    monkeypatch.setattr(api, "route_detour_hotspots", lambda o, d, m: api.RouteDetours(
        3600.0, {i: (drive, info) for i in (1, 2, 3)}))

    def plan(**settings):
        resp = client.post("/api/route-plan", json={
            "start_date": "2023-04-10", "end_date": "2023-04-10", "origin_lat": 44.5,
            "origin_lon": -73.2, "destination_lat": 42.4, "destination_lon": -71.1,
            "extra_minutes": 120, "include_recent": False, **settings})
        if resp.status_code != 200:
            return resp.status_code
        body = resp.json()
        return {s["locality_id"]: s["synthetic"] for s in body["stops"] + body["alternatives"]}

    assert plan(recent_years=5) == 422  # a database from before recent years
    assert api._db is not None
    api._db.close()
    _add_recent_windows_and_synthetic(sample_db_path)
    monkeypatch.setattr(api, "_db", None)
    assert plan() == {1: False, 2: False, 3: True}
    assert plan(exclude_synthetic=True) == {1: False, 2: False}
    assert plan(recent_years=5) == {1: False}


# --- Major regions -----------------------------------------------------------


def _add_major_regions(db_path):
    """Two major regions over the fixture's and _add_foreign_hotspots' hotspots:
    one made of countries, and one with a country split into states."""
    _add_foreign_hotspots(db_path)
    con = duckdb.connect(db_path)
    try:
        # Names and codes differ in real data: filtering must go by the codes
        con.execute("ALTER TABLE hotspots ADD COLUMN state_code VARCHAR")
        con.execute("UPDATE hotspots SET state_code = CASE WHEN country = 'US' "
                    "THEN 'US-' || state ELSE state END")
        con.execute("UPDATE hotspots SET state = 'Somewhere', country = 'Name of ' || country")
        con.execute("CREATE TABLE major_regions (major_code VARCHAR, name VARCHAR)")
        con.execute("INSERT INTO major_regions VALUES ('NORTH', 'The North'), ('MIX', 'A Mix')")
        con.execute("CREATE TABLE major_region_members "
                    "(major_code VARCHAR, member_code VARCHAR, member_level VARCHAR)")
        con.execute("INSERT INTO major_region_members VALUES "
                    "('NORTH', 'US', 'country'), ('NORTH', 'CA', 'country'), "
                    "('MIX', 'US-NH', 'subnational1'), ('MIX', 'MX', 'country')")
    finally:
        con.close()


def test_major_regions_lists_members(client, sample_db_path):
    _add_major_regions(sample_db_path)
    assert client.get("/api/major-regions").json() == [
        {"code": "MIX", "name": "A Mix", "members": ["MX", "US-NH"]},
        {"code": "NORTH", "name": "The North", "members": ["CA", "US"]},
    ]


def test_major_regions_is_empty_on_an_older_database(client):
    assert client.get("/api/major-regions").json() == []


def test_optimize_major_region(client, sample_db_path):
    _add_major_regions(sample_db_path)

    def ids(**params):
        return sorted(h["locality_id"] for h in _optimize(client, k=10, **params)["hotspots"])

    assert ids(major_region="NORTH") == [1, 2, 3, 4]
    assert ids(major_region="MIX") == [3, 5]
    assert ids(major_region="MIX", exclude_locality_ids=[5]) == [3]
    # Any other region takes precedence
    assert ids(major_region="MIX", countries=["Name of CA"]) == [4]
    assert _optimize(client, major_region="NORTH")["geographic_filter"] == "The North"


@pytest.mark.parametrize("has_regions", [True, False])
def test_unknown_major_region_is_422(client, sample_db_path, has_regions):
    if has_regions:
        _add_major_regions(sample_db_path)
    resp = client.post("/api/optimize", json={
        "start_date": "2023-04-10", "end_date": "2023-04-10", "major_region": "NOPE"})
    assert resp.status_code == 422
    resp = client.get("/api/search-hotspots", params={"q": "Hotspot", "major_region": "NOPE"})
    assert resp.status_code == 422


def test_search_hotspots_filters_by_major_region(client, sample_db_path):
    _add_major_regions(sample_db_path)

    def ids(**params):
        resp = client.get("/api/search-hotspots", params={"q": "Hotspot", **params})
        return sorted(h["locality_id"] for h in resp.json())

    assert ids(major_region="MIX") == [3, 5]
    assert ids(major_region="MIX", countries=["Name of CA"]) == [4]


def test_docker_image_has_every_module_the_app_imports():
    root = Path(api.__file__).parent
    copied = set(re.findall(r"\w+\.py", (root / "Dockerfile").read_text()))
    needed, todo = set(), ["api.py"]
    while todo:
        name = todo.pop()
        needed.add(name)
        imports = re.findall(r"^(?:import|from) (\w+)", (root / name).read_text("utf-8"), re.M)
        todo += [f"{m}.py" for m in imports
                 if (root / f"{m}.py").exists() and f"{m}.py" not in needed]
    assert needed <= copied
