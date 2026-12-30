"""End-to-end tests for the data pipeline on a small synthetic EBD file.

The pipeline's SQL is checked against a brute-force Python reference of the
same rules: filters, group-checklist collapsing, vagrant removal, and the
rolling 7-day window that wraps across the year boundary; and, for the region
tables, eBird's 48 bar chart weeks over every complete checklist.
"""

import random
from collections import defaultdict
from datetime import date, timedelta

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
NEAR_HOTSPOT_101 = [  # 5 observers ~200 m from hotspot 101, same birds: merged or kept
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


SAMPLING_COLUMNS = [
    "LAST EDITED DATE", "COUNTRY", "COUNTRY CODE", "STATE", "STATE CODE", "COUNTY",
    "COUNTY CODE", "LOCALITY", "LOCALITY ID", "LOCALITY TYPE", "LATITUDE", "LONGITUDE",
    "OBSERVATION DATE", "TIME OBSERVATIONS STARTED", "OBSERVER ID", "SAMPLING EVENT IDENTIFIER",
    "PROTOCOL NAME", "DURATION MINUTES", "EFFORT DISTANCE KM", "NUMBER OBSERVERS",
    "ALL SPECIES REPORTED", "GROUP IDENTIFIER",
]


def _write_sampling(path, rows):
    """eBird's sampling event file for `rows`: one row per checklist, whatever
    its observations were."""
    seen: dict[str, dict[str, str]] = {}
    for r in rows:
        seen.setdefault(r["SAMPLING EVENT IDENTIFIER"], {**r, "LAST EDITED DATE": ""})
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(SAMPLING_COLUMNS) + "\t\n")
        for r in seen.values():
            f.write("\t".join(r[c] for c in SAMPLING_COLUMNS) + "\t\n")


def _expected_effort(rows, mapping=None):
    """{locality_id: {checklist_id: complete}} for hotspot_checklists: every
    checklist of a kept protocol, complete or not, at a hotspot or a personal
    location `mapping` folds into one."""
    mapping = mapping or {}
    expected: defaultdict[int, dict[int, bool]] = defaultdict(dict)
    for r in rows:
        if r["PROTOCOL NAME"] not in fdp.KEPT_PROTOCOLS:
            continue
        loc = int(r["LOCALITY ID"][1:])
        if r["LOCALITY TYPE"] != "H":
            if loc not in mapping:
                continue
            loc = mapping[loc]
        expected[loc].setdefault(_checklist_id(r), r["ALL SPECIES REPORTED"] == "1")
    return expected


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


def _reference_region_counts(rows, exclude_exotic=("X",)):
    """Brute-force ({(region_code, window, week): n}, {(region_code, window, week,
    common_name): k}) over complete checklists at any locality type, with no
    vagrant filter."""
    checklists = defaultdict(set)
    detections = defaultdict(set)
    for r, checklist, _ in _kept_observations(rows, False, exclude_exotic=exclude_exotic):
        day = date.fromisoformat(r["OBSERVATION DATE"])
        week = fdp.ebird_week(day)
        for window in WINDOW_FIRST_YEAR:
            if not _in_window(day, window):
                continue
            for code in (r["COUNTRY CODE"], r["STATE CODE"], r["COUNTY CODE"]):
                checklists[(code, window, week)].add(checklist)
                detections[(code, window, week, r["COMMON NAME"])].add(checklist)
    return ({key: len(v) for key, v in checklists.items()},
            {key: len(v) for key, v in detections.items()})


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
    _write_sampling(raw / "ebd_relOct-2026_sampling.txt", rows)
    return paths, world, rows


def _run(paths, world, max_rows, synthetic_rule=None, exclude_exotic=("X",)):
    """Run the world pipeline. Returns the synthetic mapping {member: target}."""
    regions = ep.split_world_file(world, "1GB")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    options = {"latest_year": LATEST_YEAR, "exclude_exotic": exclude_exotic}
    mapping = {}
    if synthetic_rule:
        ep.build_synthetic_stage(syn.SyntheticConfig(overlap_rule=synthetic_rule, workers=1),
                                 None, "1GB")
        members = paths["SYNTHETIC_DIR"] / "members.parquet"
        options["synthetic_members_path"] = str(members)
        mapping = dict(duckdb.connect().execute(
            f"SELECT member_locality_id, target_locality_id FROM read_parquet('{members}')"
        ).fetchall())
    _, failed = ep.process_regions(regions, "1GB", max_rows, options=options)
    assert failed == []
    fdp.build_effort_stage(paths["COMBINED_STAGING"],
                           paths["RAW_DIR"] / "ebd_relOct-2026_sampling.txt",
                           options.get("synthetic_members_path"), "1GB", str(paths["TEMP_DIR"]))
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
        # Split by state, then county: every leaf is a county.
        assert regions == {"US-VT-007", "US-VT-001", "US-NH-009", "CA-ON-TO"}
    else:
        assert regions == {"US", "CA"}

    assert dict(con.execute("SELECT key, value FROM dataset_info").fetchall())["release"] == (
        "relOct-2026"
    )
    con.close()


@pytest.mark.parametrize("max_rows", [10_000_000, 1], ids=["whole-country", "subdivided"])
def test_region_tables_match_reference(pipeline_env, max_rows):
    # Subdividing by state then county stages partial country and state rows,
    # which finalize must sum back to the same totals.
    paths, world, rows = pipeline_env
    _run(paths, world, max_rows)
    expected_n, expected_k = _reference_region_counts(rows)

    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    actual_n = {(code, w, week): n for code, w, week, n in con.execute(
        "SELECT region_code, window_years, week, n FROM region_checklists").fetchall()}
    actual_k = {(code, w, week, sp): k for code, w, week, sp, k in con.execute(
        "SELECT region_code, window_years, week, common_name, k FROM region_detections"
    ).fetchall()}
    members = con.execute(
        "SELECT major_code, member_code, member_level FROM major_region_members ORDER BY 1, 2"
    ).fetchall()
    regions = con.execute(
        "SELECT region_code, level, name, parent_code FROM regions ORDER BY 1").fetchall()
    years = con.execute(
        "SELECT first_year, last_year FROM regions WHERE region_code = 'US-VT'").fetchone()
    con.close()

    # Major regions are the sums of their members: Lower 48 is the US minus
    # Alaska and Hawaii (here VT and NH), the ABA Area the US, Canada, St.
    # Pierre et Miquelon and Midway.
    by_major = defaultdict(list)
    for major, code, _level in members:
        by_major[major].append(code)
    assert by_major["L48"] == ["US-NH", "US-VT"]
    assert by_major["ABA"] == ["CA", "PM", "UM-71", "US"]
    assert by_major["ABAC"] == ["CA", "PM", "US-NH", "US-VT"]  # no Hawaii
    assert ("US", "country") in [(c, lv) for m, c, lv in members if m == "AOU"]
    for major, parts in by_major.items():
        for key in {(w, week) for code, w, week in expected_n if code in parts}:
            expected_n[(major, *key)] = sum(expected_n.get((p, *key), 0) for p in parts)
        for kkey in {(w, week, sp) for code, w, week, sp in expected_k if code in parts}:
            expected_k[(major, *kkey)] = sum(expected_k.get((p, *kkey), 0) for p in parts)
    assert actual_n == expected_n
    assert actual_k == expected_k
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
    assert years == (2017, 2025)  # visits around New Year spill into 2017 and 2025


@pytest.mark.parametrize("max_rows", [10_000_000, 1], ids=["whole-country", "subdivided"])
def test_region_years_present_match_reference(pipeline_env, max_rows):
    # Partial rows from subdivided countries must OR back to the same years.
    paths, world, rows = pipeline_env
    _run(paths, world, max_rows)
    major_parts: dict[str, set[str]] = defaultdict(set)
    with duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True) as con:
        for major, code in con.execute(
                "SELECT major_code, member_code FROM major_region_members").fetchall():
            major_parts[major].add(code)
    region_years = defaultdict(set)
    species_years = defaultdict(set)
    for r, _, _ in _kept_observations(rows, False):
        day = date.fromisoformat(r["OBSERVATION DATE"])
        codes = [r["COUNTRY CODE"], r["STATE CODE"], r["COUNTY CODE"]]
        majors = [m for m, parts in major_parts.items() if parts & set(codes)]
        for w in WINDOW_FIRST_YEAR:
            if not _in_window(day, w):
                continue
            for code in codes + majors:
                if code:
                    region_years[(code, w)].add(day.year)
                    species_years[(code, w, r["COMMON NAME"])].add(day.year)

    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    actual_regions = {(c, w): (m, n) for c, w, m, n in con.execute(
        "SELECT region_code, window_years, year_mask, years_with_data FROM region_years"
    ).fetchall()}
    actual_species = {(c, w, sp): (m, n) for c, w, sp, m, n in con.execute(
        "SELECT region_code, window_years, common_name, year_mask, years_present "
        "FROM region_species_years").fetchall()}
    con.close()

    def mask(years):
        return sum(1 << (LATEST_YEAR - y) for y in years)

    assert actual_regions == {k: (mask(v), len(v)) for k, v in region_years.items()}
    assert actual_species == {k: (mask(v), len(v)) for k, v in species_years.items()}
    # Snowy Owl turned up in Chittenden County in two years: under a 3-year cutoff.
    assert actual_species[("US-VT-007", 0, "Snowy Owl")][1] == 2


def test_region_tables_count_personal_locations_and_vagrants(pipeline_env):
    paths, world, rows = pipeline_env
    _run(paths, world, 10_000_000)
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    # Snowy Owl is a vagrant at every hotspot, but the region tables keep it.
    assert con.execute(
        "SELECT SUM(k) FROM region_detections WHERE region_code = 'US-VT-007' "
        "AND common_name = 'Snowy Owl' AND window_years = 0").fetchone() == (2,)
    # Each hotspot has one personal-location checklist on Jun 1 2022 (week 21),
    # which the hotspot tables drop and the region tables count.
    region_n = con.execute(
        "SELECT n FROM region_checklists WHERE region_code = 'US-VT-007' AND week = 21 "
        "AND window_years = 0"
    ).fetchone()
    con.close()
    in_week = [(r, checklist) for r, checklist, _ in _kept_observations(rows, False)
               if r["COUNTY CODE"] == "US-VT-007"
               and fdp.ebird_week(date.fromisoformat(r["OBSERVATION DATE"])) == 21]
    hotspot_only = {c for r, c in in_week if r["LOCALITY TYPE"] == "H"}
    personal = {c for r, c in in_week if r["LOCALITY TYPE"] == "P"}
    assert personal
    assert region_n == (len(hotspot_only) + len(personal),)


@pytest.mark.parametrize("day,week", [
    (date(2024, 1, 1), 1), (date(2024, 1, 7), 1), (date(2024, 1, 8), 2),
    (date(2024, 1, 21), 3), (date(2024, 1, 22), 4), (date(2024, 1, 31), 4),
    (date(2024, 2, 29), 8), (date(2024, 12, 31), 48),
])
def test_ebird_week(day, week):
    assert fdp.ebird_week(day) == week
    con = duckdb.connect()
    sql = f"SELECT {fdp.ebird_week_sql('d')} FROM (SELECT ?::DATE AS d)"
    assert con.execute(sql, [day]).fetchone() == (week,)


def test_resume_refuses_a_split_without_locality_type(pipeline_env):
    paths, world, _ = pipeline_env
    regions = ep.split_world_file(world, "1GB")
    con = duckdb.connect()
    ep.check_split_columns(con, regions)  # a current split passes
    _, part, _ = regions[0]
    old = part / "old.parquet"
    con.execute(f"COPY (SELECT * EXCLUDE (locality_type) FROM read_parquet('{part}/*.parquet', "
                f"hive_partitioning = false)) TO '{old}' (FORMAT parquet)")
    for f in part.glob("*.parquet"):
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
    region_names = {r[0] for r in con.execute(
        "SELECT DISTINCT common_name FROM region_detections").fetchall()}
    con.close()
    assert "Mute Swan" in names and "Mute Swan" in region_names
    with pytest.raises(ValueError, match="Q"):
        fdp.exotic_filter(("Q",))


def test_hotspot_checklists_keep_effort(pipeline_env):
    paths, world, rows = pipeline_env
    _run(paths, world, 10_000_000)
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    counts = dict(con.execute("""
        SELECT h.locality_id, COUNT(*) FROM hotspot_checklists c
        JOIN hotspots h USING (hotspot_idx) GROUP BY 1
    """).fetchall())
    row = con.execute("""
        SELECT start_minute, duration_minutes, distance_km, protocol, number_observers
        FROM hotspot_checklists WHERE protocol = 'Traveling' LIMIT 1
    """).fetchone()
    stationary_distance = con.execute(
        "SELECT COUNT(*), COUNT(*) FILTER (WHERE distance_km = 0) FROM hotspot_checklists "
        "WHERE protocol = 'Stationary'").fetchone()
    protocols = {p for (p,) in con.execute(
        "SELECT DISTINCT protocol FROM hotspot_checklists").fetchall()}
    incomplete_row = con.execute(
        "SELECT COUNT(*) FROM hotspot_checklists WHERE NOT complete").fetchone()
    assert incomplete_row is not None
    incomplete = incomplete_row[0]
    con.close()

    # Incidental and Historical lists are dropped; pelagic and nocturnal
    # flight call counts are kept beside Traveling and Stationary.
    assert protocols == set(fdp.KEPT_PROTOCOLS)

    # Built from the sampling file, so incomplete checklists count, and so do
    # checklists whose only birds the observation filters drop (a spuh, a 0).
    expected = _expected_effort(rows)
    assert counts == {loc: len(c) for loc, c in expected.items()}
    assert incomplete == sum(not done for c in expected.values() for done in c.values()) > 0
    assert row is not None
    start, duration, distance, _, observers = row
    assert 5 * 60 <= start <= 18 * 60 + 30 and 10 <= duration <= 240
    assert 0.2 <= distance <= 5 and 1 <= observers <= 3
    # Stationary checklists have no distance in eBird; they count as 0 km.
    assert stationary_distance is not None and stationary_distance[0] > 0
    assert stationary_distance[0] == stationary_distance[1]


def test_hotspot_name_flags():
    con = duckdb.connect()

    def flags(name):
        return con.execute(
            f"SELECT {fdp.name_matches_sql('x', fdp.RESTRICTED_ACCESS_PATTERNS)}, "
            f"{fdp.name_matches_sql('x', fdp.STAKEOUT_PATTERNS)}, "
            f"{fdp.name_matches_sql('x', fdp.GENERAL_AREA_PATTERNS)} FROM (SELECT ?::VARCHAR AS x)",
            [name]).fetchone()

    assert flags("Smith Farm (restricted access)") == (True, False, False)
    assert flags("Marsh--LIMITED ACCESS") == (True, False, False)
    assert flags("Pond (private property, by permission only)") == (True, False, False)
    assert flags("stakeout Snowy Owl, Burlington") == (False, True, False)
    assert flags("Mount Mansfield--general area") == (False, False, True)
    assert flags("Hinesburg (please use more specific hotspots)") == (False, False, True)
    assert flags("General Stark Area Park") == (False, False, False)
    assert flags("Public Access Point") == (False, False, False)
    assert flags("Limited Brook Park") == (False, False, False)
    assert flags(None) == (False, False, False)


@pytest.mark.parametrize("rule", ["keep", "merge"])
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
    assert near == ({101} if rule == "merge" else {near_id})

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
    assert real_101 == ("Hotspot 101", False)  # a merge keeps the hotspot's own name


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

    ep.swap_databases(live_dir if separate_live_dir else None)

    assert (live_dir / "combined.duckdb").read_text() == "new"
    assert (live_dir / "combined_old.duckdb").read_text() == "old"
    assert not paths["COMBINED_NEW"].exists()
    assert not paths["COMBINED_STAGING"].exists()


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
    con = duckdb.connect()
    expected = con.execute(
        f"SELECT country_code, count(*) FROM ({fdp.ebd_source_sql(world)}) GROUP BY 1 ORDER BY 1"
    ).fetchall()

    regions = ep.split_world_file(world, "1GB")

    assert [(code, rows) for code, _, rows in regions] == expected
    for _, part, _ in regions:
        assert [f.name for f in part.iterdir()] == ["data_0.parquet"]


def test_split_moves_own_partitions_without_rewriting(pipeline_env, monkeypatch):
    paths, world, _ = pipeline_env
    monkeypatch.setattr(ep, "LARGE_COUNTRIES", ("US",))  # CA goes through a hash bucket
    con = duckdb.connect()
    expected = con.execute(
        f"SELECT country_code, count(*) FROM ({fdp.ebd_source_sql(world)}) GROUP BY 1 ORDER BY 1"
    ).fetchall()
    written = []
    real_copy = ep._copy_partitioned

    def recording_copy(*args, **kwargs):
        written.append(args[2])
        real_copy(*args, **kwargs)

    monkeypatch.setattr(ep, "_copy_partitioned", recording_copy)

    regions = ep.split_world_file(world, "1GB")

    assert [(code, rows) for code, _, rows in regions] == expected
    assert written.count("country_code") == 1  # only CA's bucket is rewritten
    cols = con.execute(
        f"SELECT * FROM read_parquet('{paths['SPLIT_DIR']}/country_code=US/*.parquet', "
        "hive_partitioning = false) LIMIT 0"
    ).description
    assert "_bucket" not in [c[0] for c in cols] and "country_code" in [c[0] for c in cols]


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


def test_sightings_join_is_a_hash_join():
    # A second condition in the LEFT JOIN's ON clause (locality_type <> 'H')
    # made DuckDB plan a nested loop join over every observation and synthetic
    # member, most of each county's time in the Vermont test run.
    con = duckdb.connect()
    con.execute("""
        CREATE TABLE observations AS SELECT
            'Sp' AS common_name, 'US' AS country, 'VT' AS state, 'US-VT' AS state_code,
            'C' AS county, 'L' AS locality, i::BIGINT AS locality_id,
            CASE WHEN i % 2 = 0 THEN 'H' ELSE 'P' END AS locality_type,
            44.0 AS latitude, -73.0 AS longitude, DATE '2025-05-01' AS observation_date,
            i AS checklist_id, i AS sampling_id, 'Traveling' AS protocol,
            NULL::TIME AS start_time, 10 AS duration_minutes, 1.0 AS distance_km,
            1 AS number_observers
        FROM range(100) t(i)
    """)
    con.execute("""
        CREATE TABLE members AS SELECT
            i::BIGINT AS member_locality_id, 1000::BIGINT AS target_locality_id,
            'Synthetic' AS target_locality, 44.0::FLOAT AS target_latitude,
            -73.0::FLOAT AS target_longitude, true AS synthetic
        FROM range(0, 100, 3) t(i)
    """)
    sql = fdp.sightings_sql("SELECT * FROM members")
    plan = con.execute(f"EXPLAIN {sql}").fetchall()[0][1]
    assert "HASH_JOIN" in plan
    assert "NL_JOIN" not in plan and "NESTED_LOOP" not in plan
    rows = con.execute(f"SELECT locality_id, synthetic FROM ({sql})").fetchall()
    # Hotspots keep their own id even when a member id matches; personal
    # locations appear only when folded into a hotspot.
    assert sorted(rows) == sorted(
        [(i, False) for i in range(0, 100, 2)]
        + [(1000, True) for i in range(1, 100, 2) if i % 3 == 0])


def test_hotspot_checklists_fold_personal_locations(pipeline_env):
    paths, world, rows = pipeline_env
    mapping = _run(paths, world, 10_000_000, synthetic_rule="keep")
    assert mapping
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    counts = dict(con.execute("""
        SELECT h.locality_id, COUNT(*) FROM hotspot_checklists c
        JOIN hotspots h USING (hotspot_idx) GROUP BY 1
    """).fetchall())
    con.close()
    expected = _expected_effort(rows, mapping)
    assert counts == {loc: len(c) for loc, c in expected.items()}
    assert any(loc < 0 for loc in counts)  # synthetic hotspots have checklists


def test_effort_stage_runs_once_per_sampling_file(pipeline_env):
    paths, world, rows = pipeline_env
    staging = paths["COMBINED_STAGING"]
    sampling = paths["RAW_DIR"] / "ebd_relOct-2026_sampling.txt"
    ep.init_staging_db(staging, "relOct-2026")
    assert not fdp.effort_stage_done(staging, sampling)
    fdp.build_effort_stage(staging, sampling, None, "1GB", str(paths["TEMP_DIR"]))
    assert fdp.effort_stage_done(staging, sampling)
    assert not fdp.effort_stage_done(staging, paths["RAW_DIR"] / "other_sampling.txt")


def test_find_sampling_file(pipeline_env, caplog):
    paths, _, _ = pipeline_env
    test_run_name = paths["RAW_DIR"] / "ebd_relOct-2026_sampling.txt"
    assert ep.find_sampling_file("relOct-2026") == test_run_name
    test_run_name.unlink()
    assert ep.find_sampling_file("relOct-2026") is None
    world_name = paths["RAW_DIR"] / "ebd_sampling_relOct-2026.txt.gz"
    world_name.write_bytes(b"")
    assert ep.find_sampling_file("relOct-2026") == world_name
    world_name.unlink()
    ep.log_sampling_instructions("relOct-2026")
    assert "ebd_relOct-2026_sampling.txt" in caplog.text and "--no-effort" in caplog.text
