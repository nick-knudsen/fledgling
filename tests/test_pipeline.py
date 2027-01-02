"""End-to-end tests for the data pipeline on a small synthetic EBD file.

The pipeline's SQL is checked against a brute-force Python reference of the
same rules: filters, group-checklist collapsing, vagrant removal, and the
rolling 7-day window that wraps across the year boundary.
"""

import logging
import random
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest

import ebird_pipeline as ep
import frequency_data_pipeline as fdp
import synthetic_hotspots as syn
from hotspot_optimizer import load_probability_matrix

# detection_counts in the long shape the reference counts use: one row per
# hotspot, window, day and species where that window has a detection.
LONG_DETECTION_COUNTS = "\nUNION ALL\n".join(
    f"""SELECT h.locality_id, {w} AS window_years, d.day_of_year, t.common_name,
            d.{k_col} AS k, d.{n_col} AS n
        FROM detection_counts d JOIN hotspots h USING (hotspot_idx)
        JOIN taxa t USING (species_idx)
        WHERE d.{k_col} > 0"""
    for w, k_col, n_col in ((0, "k", "n"), (10, "k_10y", "n_10y"), (5, "k_5y", "n_5y")))

# Real EBD files have ~50 columns and a trailing tab; include a few unused ones
# so the reader has to project.
EBD_COLUMNS = [
    "GLOBAL UNIQUE IDENTIFIER", "CATEGORY", "COMMON NAME", "SCIENTIFIC NAME", "EXOTIC CODE",
    "OBSERVATION COUNT", "COUNTRY", "COUNTRY CODE", "STATE", "STATE CODE", "COUNTY",
    "COUNTY CODE", "LOCALITY", "LOCALITY ID", "LOCALITY TYPE", "LATITUDE", "LONGITUDE",
    "OBSERVATION DATE", "TIME OBSERVATIONS STARTED", "OBSERVER ID", "SAMPLING EVENT IDENTIFIER",
    "PROTOCOL NAME", "DURATION MINUTES", "EFFORT DISTANCE KM", "NUMBER OBSERVERS",
    "ALL SPECIES REPORTED", "GROUP IDENTIFIER", "SPECIES COMMENTS",
]

HOTSPOTS = {
    # locality_id: (country, country_code, state, state_code, county, county_code, lat, lon)
    101: ("United States", "US", "Vermont", "US-VT", "Chittenden", "US-VT-007", 44.5, -73.2),
    102: ("United States", "US", "Vermont", "US-VT", "Addison", "US-VT-001", 44.0, -73.1),
    103: ("United States", "US", "New Hampshire", "US-NH", "Grafton", "US-NH-009", 43.9, -71.8),
    201: ("Canada", "CA", "Ontario", "CA-ON", "Toronto", "CA-ON-TO", 43.7, -79.4),
}
SPECIES = ["American Robin", "Blue Jay", "Cedar Waxwing", "Snowy Owl", "Mute Swan",
           "House Sparrow", "Upland Sandpiper"]
LATEST_YEAR = 2026  # relOct-2026
WINDOW_FIRST_YEAR = {0: 0, 10: LATEST_YEAR - 9, 5: LATEST_YEAR - 4}

# Personal locations: (locality_id, name, lat, lon, observer, region from HOTSPOTS)
GORE_ROAD = [  # 6 observers, most agreeing on a name: a synthetic hotspot
    (5001, "Gore Rd, Highgate", 44.0500, -73.1000, 101, 102),
    (5002, "Gore Road, Highgate", 44.0503, -73.1004, 102, 102),
    (5003, "gore rd highgate", 44.0498, -73.0996, 103, 102),
    (5004, "Gore Rd., Highgate", 44.0505, -73.1002, 104, 102),
    (5005, "My yard", 44.0497, -73.1006, 105, 102),
    (5006, "Spot", 44.0502, -73.0994, 106, 102),
    (5007, "Gore Rd, Highgate (44.05, -73.10)", 44.0501, -73.0999, 101, 102),
]
FEW_OBSERVERS = [  # only 3 observers: dropped
    (5101, "Spot A", 44.2000, -73.0000, 201, 102),
    (5102, "Spot B", 44.2003, -73.0004, 202, 102),
    (5103, "Spot C", 44.1998, -72.9996, 203, 102),
    (5104, "Spot D", 44.2002, -73.0002, 201, 102),
]
NEAR_HOTSPOT_101 = [  # 5 observers ~200 m from hotspot 101, same birds: discarded or kept
    (5201, "Lake path", 44.5018, -73.2000, 301, 101),
    (5202, "Lake path", 44.5021, -73.2004, 302, 101),
    (5203, "Lake path", 44.5016, -73.1996, 303, 101),
    (5204, "Lakeshore", 44.5020, -73.2002, 304, 101),
    (5205, "Lake", 44.5019, -73.1998, 305, 101),
]


def _make_observations(seed=7):
    """Synthetic observations: list of dicts keyed like the EBD columns."""
    rng = random.Random(seed)
    rows = []
    sid = 1000
    gid = 1

    def add_checklist(loc, day, species, group=None, complete="1", loc_type="H",
                      place=None, observer=None, protocol=None):
        """species: [(name, count)] or [(name, count, exotic_code)]."""
        nonlocal sid
        sid += 1
        if place:
            lid, locality, lat, lon, observer, region_loc = place
            country, cc, state, sc, county, cnty, _, _ = HOTSPOTS[region_loc]
            loc_type = "P"
        else:
            country, cc, state, sc, county, cnty, lat, lon = HOTSPOTS[loc]
            lid, locality = loc, f"Hotspot {loc}"
        traveling = rng.random() < 0.5
        start = f"{rng.randint(5, 18):02d}:{rng.choice([0, 15, 30]):02d}:00"
        effort = {
            "TIME OBSERVATIONS STARTED": start,
            "PROTOCOL NAME": protocol or ("Traveling" if traveling else "Stationary"),
            "DURATION MINUTES": str(rng.randint(10, 240)),
            "EFFORT DISTANCE KM": f"{rng.uniform(0.2, 5):.3f}" if traveling else "",
            "NUMBER OBSERVERS": str(rng.randint(1, 3)),
        }
        observer = observer or rng.randint(1, 30)
        for sp, count, *exotic in species:
            rows.append({
                "GLOBAL UNIQUE IDENTIFIER": f"URN:{sid}:{sp}",
                "CATEGORY": "spuh" if sp.endswith("sp.") else "species",
                "COMMON NAME": sp, "SCIENTIFIC NAME": "x",
                "EXOTIC CODE": exotic[0] if exotic else "",
                "OBSERVATION COUNT": count, "COUNTRY": country, "COUNTRY CODE": cc,
                "STATE": state, "STATE CODE": sc, "COUNTY": county, "COUNTY CODE": cnty,
                "LOCALITY": locality, "LOCALITY ID": f"L{lid}",
                "LOCALITY TYPE": loc_type, "LATITUDE": str(lat), "LONGITUDE": str(lon),
                "OBSERVATION DATE": day.isoformat(), "OBSERVER ID": f"obsr{observer}",
                "SAMPLING EVENT IDENTIFIER": f"S{sid}",
                "ALL SPECIES REPORTED": complete,
                "GROUP IDENTIFIER": f"G{group}" if group else "",
                "SPECIES COMMENTS": "seen near the \"big\" oak",
                **effort,
            })

    for loc in HOTSPOTS:
        for year in range(2018, 2025):
            # Cluster visits around the year boundary and mid-year so the
            # rolling window has to wrap and to aggregate neighbours.
            anchors = [date(year, 12, 29), date(year, 1, 2), date(year, 6, 1)]
            for anchor in anchors:
                for _ in range(rng.randint(1, 4)):
                    day = anchor + timedelta(days=rng.randint(-3, 3))
                    seen = [(sp, str(rng.randint(1, 5))) for sp in SPECIES[:3]
                            if rng.random() < 0.6]
                    add_checklist(loc, day, seen or [("American Robin", "X")])
            # An escapee and a naturalized species, every year.
            add_checklist(loc, date(year, 6, 1), [("Mute Swan", "1", "X"),
                                                  ("House Sparrow", "4", "N")])
        # Vagrant: Snowy Owl in only two distinct years at this hotspot.
        add_checklist(loc, date(2019, 1, 1), [("Snowy Owl", "1")])
        add_checklist(loc, date(2021, 1, 1), [("Snowy Owl", "1")])
        # Group checklist: three observers' copies of one outing.
        gid += 1
        for members in ([("Blue Jay", "2")], [("Blue Jay", "2"), ("Cedar Waxwing", "1")],
                        [("Blue Jay", "3")]):
            add_checklist(loc, date(2022, 6, 2), members, group=gid)
        # A group whose copies carry different years on the same day of year, as
        # eBird group 10815074 does (June 24, 2018 and 2023): one outing, counted
        # once on that day in every window that holds either copy.
        gid += 1
        for day in (date(2018, 6, 24), date(2023, 6, 24)):
            add_checklist(loc, day, [("Blue Jay", "1"), ("Cedar Waxwing", "1")], group=gid)
        # Rows the filters must drop.
        add_checklist(loc, date(2022, 6, 1), [("Blue Jay", "1")], complete="0")
        add_checklist(loc, date(2022, 6, 1), [("Blue Jay", "1")], loc_type="P")
        add_checklist(loc, date(2022, 6, 1), [("Blue Jay", "0"), ("jay sp.", "1")])

    for place in GORE_ROAD + FEW_OBSERVERS:
        for year in range(2019, 2025):
            add_checklist(None, date(year, 6, 10),
                          [("Upland Sandpiper", "1"), ("American Robin", "2")], place=place)
    for place in NEAR_HOTSPOT_101:
        for year in range(2019, 2025):
            add_checklist(None, date(year, 6, 1),
                          [("American Robin", "1"), ("Blue Jay", "2"), ("Cedar Waxwing", "3")],
                          place=place)
    # Protocols: complete incidental and historical lists are dropped; pelagic
    # and nocturnal flight call counts are kept (added last, so the random
    # draws above stay the same).
    for protocol in ("Incidental", "Historical", "eBird Pelagic Protocol",
                     "Nocturnal Flight Call Count"):
        for year in range(2020, 2024):
            add_checklist(101, date(year, 6, 1), [("Cedar Waxwing", "2")], protocol=protocol)
    return rows


def _write_ebd(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(EBD_COLUMNS) + "\t\n")
        for r in rows:
            f.write("\t".join(r[c] for c in EBD_COLUMNS) + "\t\n")


def _checklist_id(r):
    gid = r["GROUP IDENTIFIER"]
    return -int(gid[1:]) if gid else int(r["SAMPLING EVENT IDENTIFIER"][1:])


def _kept_observations(rows, hotspots_only, mapping=None, exclude_exotic=("X",)):
    """[(row, checklist_id, locality_id)] passing the observation filters. With
    hotspots_only, personal locations count only where `mapping`
    ({member_locality_id: target_locality_id}) folds them into a hotspot."""
    mapping = mapping or {}
    kept = []
    for r in rows:
        if (r["ALL SPECIES REPORTED"] != "1" or r["OBSERVATION COUNT"] == "0"
                or r["PROTOCOL NAME"] not in fdp.KEPT_PROTOCOLS
                or " sp." in r["COMMON NAME"] or r["EXOTIC CODE"] in exclude_exotic
                or r["CATEGORY"] not in ("species", "issf", "form", "domestic")):
            continue
        loc = int(r["LOCALITY ID"][1:])
        if r["LOCALITY TYPE"] != "H":
            if hotspots_only and loc not in mapping:
                continue
            loc = mapping.get(loc, loc)
        kept.append((r, _checklist_id(r), loc))
    return kept


def _in_window(day, window):
    return day.year >= WINDOW_FIRST_YEAR[window]


def _reference_counts(rows, mapping=None, exclude_exotic=("X",)):
    """Brute-force {(locality_id, window, day_of_year, common_name): (k, n)}."""
    obs = []
    for r, checklist, loc in _kept_observations(rows, True, mapping, exclude_exotic):
        obs.append((loc, date.fromisoformat(r["OBSERVATION DATE"]), r["COMMON NAME"], checklist))

    years = defaultdict(set)
    for loc, day, sp, _ in obs:
        years[(loc, sp)].add(day.year)
    obs = [o for o in obs if len(years[(o[0], o[2])]) > 2]

    def window(doy):
        return [((doy - 1 + off) % 366) + 1 for off in range(-3, 4)]

    expected = {}
    for w in WINDOW_FIRST_YEAR:
        day_checklists = defaultdict(set)
        day_detections = defaultdict(set)
        for loc, day, sp, checklist in obs:
            if not _in_window(day, w):
                continue
            doy = day.timetuple().tm_yday
            day_checklists[(loc, doy)].add(checklist)
            day_detections[(loc, doy, sp)].add(checklist)
        for loc, t in day_checklists:
            n = sum(len(day_checklists.get((loc, s), ())) for s in window(t))
            for sp in SPECIES:
                k = sum(len(day_detections.get((loc, s, sp), ())) for s in window(t))
                if k:
                    expected[(loc, w, t, sp)] = (k, n)
    return expected


@pytest.fixture
def pipeline_env(tmp_path, monkeypatch):
    """Point ebird_pipeline's paths at a temp dir and write a synthetic world file."""
    data = tmp_path / "data"
    raw = data / "raw"
    raw.mkdir(parents=True)
    paths = {
        "DATA_DIR": data, "RAW_DIR": raw, "SPLIT_DIR": raw / "split",
        "SPLIT_DONE_MARKER": raw / "split" / "_SUCCESS", "TEMP_DIR": data / "tmp",
        "COMBINED_STAGING": data / "combined_staging.duckdb",
        "COMBINED_NEW": data / "combined_new.duckdb",
        "COMBINED_LIVE": data / "combined.duckdb",
        "COMBINED_OLD": data / "combined_old.duckdb",
        "FAILED_LOG": data / "failed_regions.txt",
        "SYNTHETIC_DIR": data / "synthetic",
        "SYNTHETIC_DONE_MARKER": data / "synthetic" / "_SUCCESS",
    }
    for name, value in paths.items():
        monkeypatch.setattr(ep, name, value)
    paths["TEMP_DIR"].mkdir()

    rows = _make_observations()
    world = raw / "ebd_relOct-2026.txt"
    _write_ebd(world, rows)
    return paths, world, rows


def _run(paths, world, max_rows, synthetic_rule=None, exclude_exotic=("X",)):
    """Run the world pipeline. Returns the synthetic mapping {member: target}."""
    regions = ep.split_world_file(world, "1GB")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    options = {"latest_year": LATEST_YEAR, "exclude_exotic": exclude_exotic}
    mapping = {}
    if synthetic_rule:
        # Thresholds small enough for the generated rows, and clusters left whole
        # so the overlap rules decide.
        config = syn.SyntheticConfig(overlap_rule=synthetic_rule, workers=1, min_cluster_size=3,
                                     min_observers=5, hotspot_km=0.0, cleanup_km=0.0)
        ep.build_synthetic_stage(config, None, "1GB")
        members = paths["SYNTHETIC_DIR"] / "members.parquet"
        options["synthetic_members_path"] = str(members)
        mapping = dict(duckdb.connect().execute(
            f"SELECT member_locality_id, target_locality_id FROM read_parquet('{members}')"
        ).fetchall())
    _, failed = ep.process_regions(regions, "1GB", max_rows, options=options)
    assert failed == []
    fdp.finalize_database(
        paths["COMBINED_STAGING"], paths["COMBINED_NEW"], "1GB", str(paths["TEMP_DIR"]),
        dataset_info={"release": "relOct-2026"},
    )
    return mapping


@pytest.mark.parametrize("max_rows", [10_000_000, 1], ids=["whole-country", "subdivided"])
def test_pipeline_matches_reference(pipeline_env, max_rows):
    paths, world, rows = pipeline_env
    _run(paths, world, max_rows)
    expected = _reference_counts(rows)

    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    actual = {
        (loc, w, doy, sp): (k, n)
        for loc, w, doy, sp, k, n in con.execute(LONG_DETECTION_COUNTS).fetchall()
    }
    assert actual == expected

    regions = {r[0] for r in con.execute("SELECT region_code FROM processed_regions").fetchall()}
    if max_rows == 1:
        # By state, then in batches of counties: here one county each.
        assert regions == {"US-VT-007", "US-VT-001", "US-NH-009", "CA-ON-TO"}
    else:
        assert regions == {"US", "CA"}

    assert dict(con.execute("SELECT key, value FROM dataset_info").fetchall())["release"] == (
        "relOct-2026"
    )
    con.close()


def test_small_regions_side_by_side(pipeline_env, monkeypatch):
    paths, world, rows = pipeline_env
    regions = ep.split_world_file(world, "1GB")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    calls, process_region = [], ep.process_region

    def fail_ca_on_a_share(code, path, memory_limit, options=None):
        calls.append((code, memory_limit, "threads" in options))
        if code == "CA" and "threads" in options:
            return None
        return process_region(code, path, memory_limit, options)

    monkeypatch.setattr(ep, "process_region", fail_ca_on_a_share)
    totals, failed = ep.process_regions(regions, "1GB", 10_000_000,
                                        options={"latest_year": LATEST_YEAR,
                                                 "exclude_exotic": ("X",)}, parallel=2)
    assert failed == []
    # Each got half the memory; the one that failed was tried again with all of it.
    assert sorted(calls[:2]) == [("CA", "0.5GB", True), ("US", "0.5GB", True)]
    assert calls[2:] == [("CA", "1GB", False)]
    assert ep.get_processed_regions(paths["COMBINED_STAGING"]) == {"US", "CA"}
    assert not any(path.exists() for _, path, _ in regions)
    assert not list(paths["TEMP_DIR"].glob("spill_*"))

    fdp.finalize_database(paths["COMBINED_STAGING"], paths["COMBINED_NEW"], "1GB",
                          str(paths["TEMP_DIR"]))
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    actual = {(loc, w, doy, sp): (k, n)
              for loc, w, doy, sp, k, n in con.execute(LONG_DETECTION_COUNTS).fetchall()}
    stored = con.execute("SELECT COUNT(*) FROM hotspots").fetchone()
    con.close()
    assert actual == _reference_counts(rows)
    assert stored == (totals["hotspots"],)


def test_log_lines_name_a_region_running_beside_others():
    record = logging.LogRecord("x", logging.INFO, "", 0, "  Filtering vagrants...", None, None)
    formatter = ep.RegionFormatter("%(levelname)s %(message)s")
    assert formatter.format(record) == "INFO   Filtering vagrants..."
    record.threadName = "region US-VT-007"
    assert formatter.format(record) == "INFO   [US-VT-007]  Filtering vagrants..."


@pytest.mark.parametrize("max_rows", [10_000_000, 1], ids=["whole-country", "subdivided"])
def test_regions_and_major_regions(pipeline_env, max_rows):
    # Subdividing by state then county stages each country and state several
    # times, which finalize must collapse to one row each.
    paths, world, _ = pipeline_env
    _run(paths, world, max_rows)

    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    members = con.execute(
        "SELECT major_code, member_code, member_level FROM major_region_members ORDER BY 1, 2"
    ).fetchall()
    regions = con.execute(
        "SELECT region_code, level, name, parent_code FROM regions ORDER BY 1").fetchall()
    con.close()

    # Lower 48 is the US minus Alaska and Hawaii (here VT and NH), the ABA
    # Area the US, Canada, St. Pierre et Miquelon and Midway.
    by_major = defaultdict(list)
    for major, code, _level in members:
        by_major[major].append(code)
    assert by_major["L48"] == ["US-NH", "US-VT"]
    assert by_major["ABA"] == ["CA", "PM", "UM-71", "US"]
    assert by_major["ABAC"] == ["CA", "PM", "US-NH", "US-VT"]  # no Hawaii
    assert ("US", "country") in [(c, lv) for m, c, lv in members if m == "AOU"]
    assert regions == [
        ("CA", "country", "Canada", None),
        ("CA-ON", "subnational1", "Ontario", "CA"),
        ("CA-ON-TO", "subnational2", "Toronto", "CA-ON"),
        ("US", "country", "United States", None),
        ("US-NH", "subnational1", "New Hampshire", "US"),
        ("US-NH-009", "subnational2", "Grafton", "US-NH"),
        ("US-VT", "subnational1", "Vermont", "US"),
        ("US-VT-001", "subnational2", "Addison", "US-VT"),
        ("US-VT-007", "subnational2", "Chittenden", "US-VT"),
    ]


def test_resume_refuses_a_split_without_locality_type(pipeline_env):
    paths, world, _ = pipeline_env
    regions = ep.split_world_file(world, "1GB")
    con = duckdb.connect()
    ep.check_split_columns(con, regions)  # a current split passes
    _, part, _ = regions[0]
    old = part / "old.parquet"
    con.execute(f"COPY (SELECT * EXCLUDE (locality_type) FROM read_parquet('{part}/**/*.parquet', "
                f"hive_partitioning = false)) TO '{old}' (FORMAT parquet)")
    for f in part.rglob("*.parquet"):
        if f != old:
            f.unlink()
    with pytest.raises(SystemExit):
        ep.check_split_columns(con, regions)


def test_pipeline_output_layout(pipeline_env):
    paths, world, _ = pipeline_env
    _run(paths, world, 10_000_000)
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)

    # Snowy Owl only appeared in two years at each hotspot: filtered as a vagrant.
    assert con.execute("SELECT COUNT(*) FROM taxa WHERE common_name = 'Snowy Owl'").fetchone() == (
        0,
    )
    # Filtered rows never reach the output: escapee Mute Swans are dropped,
    # naturalized House Sparrows kept, personal locations left out.
    names = {r[0] for r in con.execute("SELECT common_name FROM taxa").fetchall()}
    assert names == {"American Robin", "Blue Jay", "Cedar Waxwing", "House Sparrow"}

    # hotspot_idx follows geographic order (country, state, county, ...).
    ordered = [r[0] for r in con.execute(
        "SELECT locality_id FROM hotspots ORDER BY hotspot_idx").fetchall()]
    assert ordered == [201, 103, 102, 101]  # Canada; then US: NH, VT-Addison, VT-Chittenden

    # Physically sorted by (day_of_year, hotspot_idx) for zone-map pruning, with
    # one (k, n) pair of columns per window and one row per hotspot, day and
    # species.
    keys = con.execute(
        "SELECT day_of_year, hotspot_idx, species_idx FROM detection_counts").fetchall()
    assert keys == sorted(keys)
    assert len(keys) == len(set(keys))
    columns = [r[0] for r in con.execute("DESCRIBE detection_counts").fetchall()]
    assert columns == ["day_of_year", "hotspot_idx", "species_idx",
                       "k", "n", "k_10y", "n_10y", "k_5y", "n_5y"]
    assert con.execute("SELECT COUNT(*) FROM detection_counts "
                       "WHERE k_10y > k OR k_5y > k_10y OR n_10y > n OR n_5y > n_10y"
                       ).fetchone() == (0,)

    # The serving DB answers optimizer queries.
    hotspot_info, prob_matrix, species_list = load_probability_matrix(
        con, days_of_year=[153], life_list_names=["Cedar Waxwing"], states=["Vermont"]
    )
    assert set(hotspot_info["locality_id"]) <= {101, 102}
    assert "Cedar Waxwing" not in species_list
    assert prob_matrix.shape[0] > 0 and (prob_matrix > 0).any()
    _, recent_matrix, _ = load_probability_matrix(
        con, days_of_year=[153], life_list_names=["Cedar Waxwing"], states=["Vermont"],
        recent_years=5,
    )
    assert recent_matrix.shape[0] > 0
    con.close()


def test_exotic_filter_is_a_setting(pipeline_env):
    paths, world, rows = pipeline_env
    _run(paths, world, 10_000_000, exclude_exotic=())
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    names = {r[0] for r in con.execute("SELECT common_name FROM taxa").fetchall()}
    con.close()
    assert "Mute Swan" in names
    with pytest.raises(ValueError, match="Q"):
        fdp.exotic_filter(("Q",))




def test_hotspot_name_flags():
    con = duckdb.connect()

    def flags(name):
        return con.execute(
            f"SELECT {fdp.name_matches_sql('x', fdp.RESTRICTED_ACCESS_PATTERNS)}, "
            f"{fdp.name_matches_sql('x', fdp.PRIVATE_PATTERNS)}, "
            f"{fdp.name_matches_sql('x', fdp.STAKEOUT_PATTERNS)}, "
            f"{fdp.name_matches_sql('x', fdp.GENERAL_AREA_PATTERNS)}, "
            f"{fdp.name_matches_sql('x', fdp.PELAGIC_PATTERNS)}, "
            f"{fdp.name_matches_sql('x', fdp.HISTORICAL_PATTERNS)} FROM (SELECT ?::VARCHAR AS x)",
            [name]).fetchone()

    restricted, private, stakeout, general, pelagic, historical = (
        tuple(i == n for i in range(6)) for n in range(6))
    both = (True, True, False, False, False, False)
    old_general = (False, False, False, True, False, True)
    neither = (False,) * 6
    for name, expected in [
        ("Smith Farm (restricted access)", restricted),
        ("Marsh--LIMITED ACCESS", restricted),
        ("Howden Farm (owner permission required)", restricted),
        ("Sebago Beach Recreation Area (No Public Access)", restricted),
        ("Oak Top (private)", private),
        ("Gramercy Park (private park)", private),
        ("EECO Farm [Private], East Hampton", private),
        ("Lake Tibet (private property)", private),
        ("Gravel pit, private land off Route 7", private),
        ("New Berlin Wetland Trust - Private", private),
        ("Pond (private property, by permission only)", both),
        ("Migratory Haven (Private/Restricted Access)", both),
        ("Earl Reservoir Park (Private: Residents Only)", both),
        ("Lanner Gorge (ltd access)", restricted),
        ("Fort Liberty South (Restricted Military Access)", restricted),
        ("USA RV Park (ask permission)", restricted),
        ("Dorman's Pool (RSPB members only)", restricted),
        ("Shady Lakes (currently closed)", restricted),
        ("Rochester WTP (CLOSED ON WEEKENDS)", neither),
        ("Oak Marsh (currently closed to birders)", restricted),
        ("Mill Pond (no longer accessible)", restricted),
        ("Mt Sequoyah bird feeders (feeders only, use general hotspot for other areas)", neither),
        ("Děčín (celkový/general hotspot)", general),
        ("Torre ZF-2 (acesso apenas com autorização)", restricted),
        ("Lago Preola (accesso regolamentato)", restricted),
        ("Stawy Bachury [wstęp ograniczony]", restricted),
        ("철원--민간인출입통제구역(Cheorwon--CCZ)", restricted),
        ("המישר - מערב (שטח אש)", restricted),
        ("CR 711--Private Wetlands", private),
        ("Porirua Harbour--General", general),
        ("Denman WMA (general, use specific if applicable)", general),
        ("Arthur--Attorney General Building", neither),
        ("Plaza General Flores", neither),
        ("Prado--listas históricas (considere usar uma localidade precisa)", old_general),
        ("Terkos Gölü Genel Alan", general),
        ("PN Khnifiss--domaine général", general),
        ("Ness Ziona נס ציונה - כללי", general),
        ("台北--坪林全區(Taipei--Pinglin)", general),
        ("Carnon (en mer)", pelagic),
        ("Al Rams Rubbish Tip (historical)", historical),
        ("Barn Elms Reservoir (Historical to 1999 - DO NOT USE)", historical),
        ("Brumadinho--Apenas Listas Históricas", historical),
        ("Burgos--Ciudad y TM (Sólo históricas)", historical),
        ("PN Cueva del Guácharo (NO USAR)", historical),
        ("Hambacher Forst (no longer exists)", historical),
        ("Areas L and M (retired, will be merged)", historical),
        ("Armon Hanatziv (Historical ארמון הנציב (היסטורי", historical),
        ("Fort Mose Historic SP", neither),
        ("Cuenca ciudad--Casco histórico", neither),
        ("Crosswicks Creek Park (including Historic Walnford)", neither),
        ("Bitter Lake NWR--Visitor Center (do not use for whole refuge)", neither),
        ("Canal Isabela (Reminder: do not use hotspots with eBird pelagic protocol)", pelagic),
        ("stakeout Snowy Owl, Burlington", stakeout),
        ("Mount Mansfield--general area", general),
        ("Hinesburg (please use more specific hotspots)", general),
        ("Nauset Heights--general area (private)", (False, True, False, True, False, False)),
        ("Monterey Bay pelagic (MTY Co., 2+ mi offshore)", pelagic),
        ("Westport pelagic--Offshore waters", pelagic),
        ("Offshore--Eden", pelagic),
        ("Ocean waters (3-10 nautical miles out)", pelagic),
        ("Davidson Seamount", pelagic),
        ("Atlantic Ocean (at sea)", pelagic),
        ("Offshore Rocks Overlook", neither),
        ("Lookout at Sea Ranch", neither),
        ("Nogales WTP (restricted)", restricted),
        ("Lomeda (Acceso restringido)", restricted),
        ("RPPN Curucaca (acesso restrito)", restricted),
        ("Ile Haute (accès restreint)", restricted),
        ("Yakoo Lodge (propiedad privada)", private),
        ("Laguna Grande (privado)", private),
        ("Pointe Fraser (privé, accès restreint)", both),
        ("Jaén--Área general", general),
        ("Ivinhema--área geral (use uma localidade mais precisa)", general),
        ("RN Kenauk (utilisez un site plus précis)", general),
        ("Ładza (obszar ogólny)", general),
        ("Apia (general)", general),
        ("PN Conguillío [usar localidades específicas]", general),
        ("Valparaíso--Pelágico", pelagic),
        ("Banco Condor (saídas pelágicas)", pelagic),
        ("Bermeo--Pelagikoa", pelagic),
        ("Sortie pélagique Mor Braz", pelagic),
        ("Moffen generell pelagiske--3 km til havs", pelagic),
        ("Tarifa--Offshore", pelagic),
        ("Cabo de Hornos--Mar (Cape Horn at sea)", pelagic),
        ("Lake Lea (roadside access only)", neither),
        ("Reserva Privada Los Olingos", neither),
        ("Pumba Private Game Reserve", neither),
        ("Smithtown Area General Hospital", neither),
        ("Isole Pelagie--Lampedusa", neither),
        ("Rodeo Lagoon (including beach and offshore)", neither),
        ("Booterstown Marsh (do not include birds on the strand/offshore)", neither),
        ("Peel Castle rocks (rocks north & out at sea)", neither),
        ("Veatch Canyon", neither),  # at sea, but the name doesn't say so
        ("Little Private Beach, Marblehead", neither),
        ("Luangwa Lodge and Private Reserve", neither),
        ("Privateer Park (north lot)", neither),
        ("General Stark Area Park", neither),
        ("Public Access Point", neither),
        ("Limited Brook Park", neither),
        (None, neither),
    ]:
        assert flags(name) == expected, name


def test_apply_hotspot_flags_adds_columns_to_an_existing_database():
    con = duckdb.connect()
    con.execute("CREATE TABLE hotspots AS SELECT * FROM (VALUES "
                "('Oak Top (private)'), ('Bergen Swamp (restricted access)')) t(locality)")
    fdp.apply_hotspot_flags(con)
    fdp.apply_hotspot_flags(con)  # safe to rerun
    assert con.execute("SELECT restricted_access, private, stakeout, general_area, pelagic, "
                       "historical "
                       "FROM hotspots ORDER BY locality").fetchall() == [
        (True, *[False] * 5), (False, True, *[False] * 4)]


@pytest.mark.parametrize("rule", ["keep", "discard"])
def test_synthetic_hotspots_join_the_hotspot_tables(pipeline_env, rule):
    paths, world, rows = pipeline_env
    mapping = _run(paths, world, 1, synthetic_rule=rule)  # subdivided down to counties
    gore_ids = {p[0] for p in GORE_ROAD}
    near_ids = {p[0] for p in NEAR_HOTSPOT_101}
    gore = {mapping.get(i) for i in gore_ids}
    assert len(gore) == 1 and next(iter(gore)) == -min(gore_ids)
    assert not {p[0] for p in FEW_OBSERVERS} & set(mapping)
    near = {mapping.get(i) for i in near_ids}
    # Hotspot 101's own stray personal-location checklist (LOCALITY ID L101,
    # type P) sits inside this cluster too, so it gives the cluster its id.
    near_id = -min(near_ids | {101})
    assert near == ({None} if rule == "discard" else {near_id})

    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    actual = {
        (loc, w, doy, sp): (k, n)
        for loc, w, doy, sp, k, n in con.execute(LONG_DETECTION_COUNTS).fetchall()
    }
    synthetic = con.execute(
        "SELECT locality_id, locality, synthetic FROM hotspots WHERE locality_id < 0 "
        "ORDER BY 1").fetchall()
    real_101 = con.execute(
        "SELECT locality, synthetic FROM hotspots WHERE locality_id = 101").fetchone()
    con.close()
    assert actual == _reference_counts(rows, mapping)
    expected_synthetic = [(-min(gore_ids), "Gore Rd, Highgate", True)]
    if rule == "keep":
        expected_synthetic.insert(0, (near_id, "Lake path", True))
    assert synthetic == sorted(expected_synthetic)
    assert real_101 == ("Hotspot 101", False)


def test_synthetic_stage_must_run_before_regions(pipeline_env):
    paths, world, _ = pipeline_env
    regions = ep.split_world_file(world, "1GB")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    ep.process_regions(regions[:1], "1GB", 10_000_000, options={"latest_year": LATEST_YEAR})
    with pytest.raises(SystemExit, match="no-synthetic"):
        ep.build_synthetic_stage(syn.SyntheticConfig(workers=1), None, "1GB")


def test_init_staging_refuses_other_release(pipeline_env):
    paths, _, _ = pipeline_env
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")  # resume is fine
    with pytest.raises(SystemExit):
        ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2027")


def test_split_writes_country_partitions_and_marker(pipeline_env):
    paths, world, _ = pipeline_env
    ep.split_world_file(world, "1GB")
    assert paths["SPLIT_DONE_MARKER"].exists()
    countries = sorted(p.name for p in paths["SPLIT_DIR"].glob("country_code=*"))
    assert countries == ["country_code=CA", "country_code=US"]


@pytest.mark.parametrize("separate_live_dir", [False, True], ids=["data-dir", "live-dir"])
def test_swap_keeps_old_db(pipeline_env, tmp_path, separate_live_dir):
    paths, _, _ = pipeline_env
    live_dir = tmp_path / "app_data" if separate_live_dir else paths["DATA_DIR"]
    live_dir.mkdir(exist_ok=True)
    (live_dir / "combined.duckdb").write_text("old")
    paths["COMBINED_NEW"].write_text("new")
    paths["COMBINED_STAGING"].write_text("staging")
    counts_dir = fdp.staged_counts_dir(paths["COMBINED_STAGING"])
    counts_dir.mkdir()

    ep.swap_databases(live_dir if separate_live_dir else None)

    assert (live_dir / "combined.duckdb").read_text() == "new"
    assert (live_dir / "combined_old.duckdb").read_text() == "old"
    assert not paths["COMBINED_NEW"].exists()
    assert not paths["COMBINED_STAGING"].exists()
    assert not counts_dir.exists()


def test_split_resumes_after_crash_in_second_pass(pipeline_env, monkeypatch):
    paths, world, _ = pipeline_env
    monkeypatch.setattr(ep, "LARGE_COUNTRIES", ())  # so pass 2 has a partitioned write to crash
    con = duckdb.connect()
    expected = con.execute(
        f"SELECT country_code, count(*) FROM ({fdp.ebd_source_sql(world)}) GROUP BY 1 ORDER BY 1"
    ).fetchall()

    real_copy = ep._copy_partitioned
    calls = []

    def crash_after_first_bucket_write(*args, **kwargs):
        real_copy(*args, **kwargs)
        calls.append(args)
        if len(calls) == 2:  # call 1 is the first pass; crash once a bucket is written
            raise RuntimeError("simulated crash")

    monkeypatch.setattr(ep, "_copy_partitioned", crash_after_first_bucket_write)
    with pytest.raises(RuntimeError, match="simulated crash"):
        ep.split_world_file(world, "1GB")
    assert not paths["SPLIT_DONE_MARKER"].exists()

    # Resuming must not re-read the world file.
    world.rename(world.with_suffix(".moved"))
    monkeypatch.setattr(ep, "_copy_partitioned", real_copy)
    ep.split_world_file(world, "1GB")

    assert paths["SPLIT_DONE_MARKER"].exists()
    assert not (paths["RAW_DIR"] / "split_buckets").exists()
    got = con.execute(
        f"SELECT country_code, count(*) FROM read_parquet('{paths['SPLIT_DIR']}/*/*.parquet', "
        "hive_partitioning=false) GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert got == expected


def test_split_writes_large_partitions_separately(pipeline_env, monkeypatch):
    paths, world, _ = pipeline_env
    monkeypatch.setattr(ep, "LARGE_PARTITION_ROWS", 0)  # every country takes the large path
    monkeypatch.setattr(ep, "LARGE_COUNTRIES", ())  # none written by state
    con = duckdb.connect()
    expected = con.execute(
        f"SELECT country_code, count(*) FROM ({fdp.ebd_source_sql(world)}) GROUP BY 1 ORDER BY 1"
    ).fetchall()

    regions = ep.split_world_file(world, "1GB")

    assert [(code, rows) for code, _, rows in regions] == expected
    for _, part, _ in regions:
        assert [f.name for f in part.iterdir()] == ["data_0.parquet"]


def test_split_writes_large_countries_by_state(pipeline_env, monkeypatch):
    paths, world, _ = pipeline_env
    monkeypatch.setattr(ep, "LARGE_COUNTRIES", ("US",))  # CA goes through a hash bucket
    con = duckdb.connect()
    expected = con.execute(
        f"SELECT country_code, count(*) FROM ({fdp.ebd_source_sql(world)}) GROUP BY 1 ORDER BY 1"
    ).fetchall()
    states = con.execute(
        f"SELECT state_code, count(*) FROM ({fdp.ebd_source_sql(world)}) "
        "WHERE country_code = 'US' GROUP BY 1 ORDER BY 1").fetchall()
    written = []
    real_copy = ep._copy_partitioned

    def recording_copy(*args, **kwargs):
        written.append(args[2])
        real_copy(*args, **kwargs)

    monkeypatch.setattr(ep, "_copy_partitioned", recording_copy)

    regions = ep.split_world_file(world, "1GB")

    assert [(code, rows) for code, _, rows in regions] == expected
    assert written.count("country_code") == 1  # CA's bucket
    us = paths["SPLIT_DIR"] / "country_code=US"
    assert sorted(p.name for p in us.iterdir()) == [f"state_code={s}" for s, _ in states]
    assert [(code, rows) for code, _, rows in ep.list_partitions(con, us, "state_code")] == states
    cols = con.execute(
        f"SELECT * FROM read_parquet('{us}/**/*.parquet', hive_partitioning = false) LIMIT 0"
    ).description
    assert "_bucket" not in [c[0] for c in cols] and "country_code" in [c[0] for c in cols]


def _counts_in(paths):
    """Finalize, then {(locality, window, day, species): (k, n)}."""
    fdp.finalize_database(paths["COMBINED_STAGING"], paths["COMBINED_NEW"], "1GB",
                          str(paths["TEMP_DIR"]))
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    try:
        return {(loc, w, doy, sp): (k, n)
                for loc, w, doy, sp, k, n in con.execute(LONG_DETECTION_COUNTS).fetchall()}
    finally:
        con.close()


def test_large_regions_are_not_rewritten(pipeline_env, monkeypatch):
    paths, world, _ = pipeline_env
    regions = ep.split_world_file(world, "1GB")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    monkeypatch.setattr(ep, "_copy_partitioned", None)  # any rewrite would fail
    _, failed = ep.process_regions(regions, "1GB", 1, options={"latest_year": LATEST_YEAR})
    assert failed == []
    assert not list(paths["SPLIT_DIR"].glob("country_code=*"))  # each processed, then deleted


def _county_rows(tmp_path, rows):
    """A region's Parquet file with n rows for each (state, county, n)."""
    path = tmp_path / "country_code=XA"
    path.mkdir()
    selects = [f"SELECT {s} AS state_code, {c} AS county_code FROM range({n})" for s, c, n in rows]
    duckdb.execute(f"COPY ({' UNION ALL '.join(selects)}) TO '{path / 'a.parquet'}' "
                   "(FORMAT parquet)")
    return path


def test_county_batches(tmp_path):
    path = _county_rows(tmp_path, [
        ("'XA-A'", "'XA-A-1'", 5), ("'XA-A'", "'XA-A-2'", 4), ("'XA-A'", "'XA-A-3'", 3),
        ("'XA-B'", "'XA-B-1'", 20),  # too big on its own
        ("'XA-A'", "NULL", 2), ("'XA-C'", "''", 1), ("NULL", "NULL", 1)])
    con = duckdb.connect()
    batches = ep.county_batches(con, path, "XA", 8)
    assert {b.codes for b in batches} == {
        ("XA-B-1",), ("XA-A-1",), ("XA-A-2", "XA-A-3"),
        ("XA-A-unknown", "XA-C-unknown", "XA-unknown")}
    # Together the batches hold every row once, and each the rows it says.
    for b in [*batches, *batches[-1].halves()]:
        assert con.execute(f"SELECT COUNT(*) FROM read_parquet('{path}/*.parquet') "
                           f"WHERE {b.where()}").fetchone() == (sum(b.rows),)
    assert sum(sum(b.rows) for b in batches) == 36
    # A resumed run leaves out what it has, whole states too.
    left = ep.county_batches(con, path, "XA", 100, {"XA-A", "XA-B-1", "XA-unknown"})
    assert [b.codes for b in left] == [("XA-C-unknown",)]


def test_resume_partway_through_a_large_region(pipeline_env, monkeypatch):
    """Counties done before a crash aren't done again, even with a higher
    --max-region-rows, and a count file the crash left unlisted is ignored."""
    paths, world, rows = pipeline_env
    regions = ep.split_world_file(world, "1GB")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    options = {"latest_year": LATEST_YEAR, "exclude_exotic": ("X",)}
    process_region = ep.process_region
    done: list[str] = []

    def crash_on_third(code, *args):
        if len(done) == 2:
            raise KeyboardInterrupt
        done.append(code)
        return process_region(code, *args)

    monkeypatch.setattr(ep, "process_region", crash_on_third)
    with pytest.raises(KeyboardInterrupt):
        ep.process_regions(regions, "1GB", 1, options=options, parallel=1)
    monkeypatch.setattr(ep, "process_region", process_region)
    counts_dir = fdp.staged_counts_dir(paths["COMBINED_STAGING"])
    shutil.copy(next(counts_dir.glob("*.parquet")), counts_dir / "cut-off.parquet")

    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    assert not (counts_dir / "cut-off.parquet").exists()
    con = duckdb.connect()
    left = ep.list_partitions(con, paths["SPLIT_DIR"], "country_code")
    _, failed = ep.process_regions(left, "1GB", 10_000_000, options=options)
    assert failed == []
    assert ep.get_processed_regions(paths["COMBINED_STAGING"]) >= set(done)
    assert _counts_in(paths) == _reference_counts(rows)


def test_failed_batch_is_tried_in_halves(pipeline_env, monkeypatch):
    paths, world, rows = pipeline_env
    monkeypatch.setattr(ep, "LARGE_COUNTRIES", ())  # one file for the US, its counties together
    regions = [r for r in ep.split_world_file(world, "1GB") if r[0] == "US"]
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    process_region, sizes = ep.process_region, []

    def fail_when_several(code, path, memory_limit, options):
        sizes.append(options["where"].count("US-"))
        return None if sizes[-1] > 1 else process_region(code, path, memory_limit, options)

    monkeypatch.setattr(ep, "process_region", fail_when_several)
    _, failed = ep.process_in_batches(
        "US", regions[0][1], "1GB", 10_000_000,
        {"latest_year": LATEST_YEAR, "exclude_exotic": ("X",)}, set())
    assert failed == []
    assert sizes == [3, 1, 2, 1, 1]
    assert _counts_in(paths) == _reference_counts([r for r in rows if r["COUNTRY CODE"] == "US"])


def test_hotspot_in_two_regions_is_listed_once(pipeline_env):
    """eBird gives a few locations two counties or countries, so two regions stage
    them. The one with the most counts is kept."""
    paths, world, rows = pipeline_env
    stray = [dict(r) for r in rows if r["COUNTRY CODE"] == "US" and r["LOCALITY TYPE"] == "H"]
    place = stray[0]["LOCALITY ID"]
    canada = next(r for r in rows if r["COUNTRY CODE"] == "CA")
    days = sorted({r["OBSERVATION DATE"][5:] for r in stray if r["LOCALITY ID"] == place})[:1]
    extra = []
    for year in (2023, 2024, 2025):  # three years, or the vagrant rule drops it
        extra.append({**canada, "LOCALITY ID": place, "LOCALITY TYPE": "H",
                      "OBSERVATION DATE": f"{year}-{days[0]}", "GROUP IDENTIFIER": "",
                      "COMMON NAME": stray[0]["COMMON NAME"], "CATEGORY": "species",
                      "OBSERVATION COUNT": "1", "ALL SPECIES REPORTED": "1", "EXOTIC CODE": "",
                      "PROTOCOL NAME": "Traveling", "SAMPLING EVENT IDENTIFIER": f"S9{year}"})
    _write_ebd(world, rows + extra)
    _run(paths, world, 10_000_000)

    con = duckdb.connect(str(paths["COMBINED_STAGING"]), read_only=True)
    assert con.execute("SELECT COUNT(*) - COUNT(DISTINCT locality_id) FROM hotspots"
                       ).fetchone() == (1,)
    con.close()
    assert _counts_in(paths) == _reference_counts(rows)
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    assert con.execute("SELECT country FROM hotspots WHERE locality_id = ?",
                       [int(place[1:])]).fetchall() == [("United States",)]
    con.close()


def test_finalize_reads_counts_staged_in_the_database(pipeline_env):
    """A staging DB from before regions' counts went to files of their own."""
    paths, world, rows = pipeline_env
    _run(paths, world, 10_000_000)
    staging = paths["COMBINED_STAGING"]
    counts_dir = fdp.staged_counts_dir(staging)
    con = duckdb.connect(str(staging))
    con.execute("CREATE TABLE region_counts AS "
                f"SELECT * FROM read_parquet('{counts_dir}/*.parquet')")
    con.execute("DROP TABLE count_files")
    con.close()
    shutil.rmtree(counts_dir)
    assert _counts_in(paths) == _reference_counts(rows)


def test_hotspots_without_a_county_get_the_nearest_ones():
    con = duckdb.connect()
    con.execute("""CREATE TABLE hotspots (hotspot_idx INTEGER, latitude FLOAT, longitude FLOAT,
                   state_code VARCHAR, county VARCHAR)""")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, ?, ?, ?)", [
        (1, 44.50, -73.20, "US-VT", "Chittenden"),
        (2, 44.51, -73.21, "US-VT", "Chittenden"),
        (3, 44.52, -73.19, "US-VT", "Chittenden"),
        (4, 44.60, -73.20, "US-VT", "Franklin"),
        (5, 44.505, -73.20, "US-VT", None),   # straddles: most neighbours are Chittenden
        (6, 44.505, -73.20, "US-NY", None),   # no NY hotspots nearby: stays empty
        (7, 40.00, -60.00, "US-VT", ""),      # far offshore: stays empty
    ])
    stats = fdp.assign_missing_counties(con)
    rows = con.execute("SELECT hotspot_idx, county, county_inferred FROM hotspots "
                       "ORDER BY 1").fetchall()
    assert rows[4] == (5, "Chittenden", True)
    assert rows[5] == (6, None, False)
    assert rows[6][1:] == (None, False) or rows[6][1:] == ("", False)
    assert stats == {"assigned": 1, "still_missing": 2}
    # A rerun starts over from what eBird gave, and lands in the same place.
    assert fdp.assign_missing_counties(con) == stats


def test_region_without_hotspots_has_no_counts(tmp_path):
    """Rows without a county can all be at personal locations."""
    source = """SELECT 'Sp' AS common_name, 'Canada' AS country, 'CA' AS country_code,
        'Ontario' AS state, 'CA-ON' AS state_code, '' AS county, '' AS county_code,
        'Yard' AS locality, 'P' AS locality_type, 1::BIGINT AS locality_id,
        44.0::FLOAT AS latitude, -73.0::FLOAT AS longitude, DATE '2025-05-01' AS observation_date,
        1::BIGINT AS sampling_id, NULL::BIGINT AS group_id, '' AS exotic_code,
        'Stationary' AS protocol"""
    con = duckdb.connect()
    fdp.build_region_tables(con, source)
    assert fdp.count_rows(con, "hotspots") == fdp.count_rows(con, "region_counts") == 0
    assert con.execute("SELECT region_code FROM region_names ORDER BY 1").fetchall() == [
        ("CA",), ("CA-ON",)]


def test_rerun_after_clearing_staging_splits_again(tmp_path):
    """A finished run deletes each country's partition, so a rerun with staging
    and synthetic/ cleared must split the observations file again."""
    run = tmp_path / "US-VT"
    (run / "raw").mkdir(parents=True)
    _write_ebd(run / "raw" / "ebd_relOct-2026.txt", _make_observations())
    cmd = [sys.executable, str(Path(ep.__file__)), "--release", "relOct-2026",
           "--data-dir", str(run), "--workers", "1"]
    first = subprocess.run(cmd, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    assert not list((run / "raw" / "split").glob("country_code=*"))  # used up
    (run / "combined_staging.duckdb").unlink()
    shutil.rmtree(run / "synthetic")
    second = subprocess.run(cmd, capture_output=True, text=True)
    assert second.returncode == 0, second.stderr
    assert "split again" in second.stderr
    assert (run / "combined_new.duckdb").exists()


PATH_NAMES = ["DATA_DIR", "RAW_DIR", "SPLIT_DIR", "SPLIT_DONE_MARKER", "TEMP_DIR",
              "COMBINED_STAGING", "COMBINED_NEW", "COMBINED_LIVE", "COMBINED_OLD", "FAILED_LOG",
              "SUBNATIONAL1_CSV", "SYNTHETIC_DIR", "SYNTHETIC_DONE_MARKER", "PIPELINE_LOG"]


def test_set_data_dir_moves_every_path(monkeypatch, tmp_path):
    for name in PATH_NAMES:
        monkeypatch.setattr(ep, name, getattr(ep, name))
    ep.set_data_dir(tmp_path / "US-VT")
    for name in PATH_NAMES:
        if name != "SUBNATIONAL1_CSV":
            assert str(getattr(ep, name)).startswith(str(tmp_path / "US-VT")), name
    assert Path("data") / "subnational1.csv" == ep.SUBNATIONAL1_CSV  # kept: none in the run dir


def test_missing_state_file_messages(monkeypatch, tmp_path, caplog):
    for name in PATH_NAMES:
        monkeypatch.setattr(ep, name, getattr(ep, name))
    ep.set_data_dir(tmp_path / "US-VT")
    ep.RAW_DIR.mkdir(parents=True)
    link = ep.RAW_DIR / "ebd_relNov-2026.txt"
    link.symlink_to(tmp_path / "no-such-dir" / "ebd_US-VT_relNov-2026.txt")
    assert ep.find_world_file("relNov-2026") is None
    assert ep.broken_links("relNov-2026") == {
        link: str(tmp_path / "no-such-dir" / "ebd_US-VT_relNov-2026.txt")}
    with caplog.at_level("ERROR"):
        ep.log_download_instructions("relNov-2026", ep.RAW_DIR / "ebd_relNov-2026.tar")
    assert "which doesn't exist" in caplog.text
    assert "world tar" not in caplog.text  # a test run, not the world build


def test_sampling_file_is_refused(tmp_path):
    sampling = tmp_path / "ebd_US-VT_smp_relNov-2026_sampling.txt"
    sampling.write_text("GLOBAL UNIQUE IDENTIFIER\tSAMPLING EVENT IDENTIFIER\tLOCALITY\n")
    assert "sampling event file" in (ep.observation_file_problem(sampling) or "")
    observations = tmp_path / "ebd_US-VT_smp_relNov-2026.txt"  # a download with sampling
    observations.write_text("GLOBAL UNIQUE IDENTIFIER\tCOMMON NAME\tOBSERVATION COUNT\n")
    assert ep.observation_file_problem(observations) is None
