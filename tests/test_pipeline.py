"""End-to-end tests for the data pipeline on a small synthetic EBD file.

The pipeline's SQL is checked against a brute-force Python reference of the
same rules: filters, group-checklist collapsing, vagrant removal, and the
rolling 7-day window that wraps across the year boundary; and, for the region
tables, eBird's 48 bar chart weeks over every complete checklist.
"""

import random
import sqlite3
from collections import defaultdict
from datetime import date, timedelta

import duckdb
import pytest

import ebird_pipeline as ep
import frequency_data_pipeline as fdp
import region_snapshots as rs
from hotspot_optimizer import load_probability_matrix

# Real EBD files have ~50 columns and a trailing tab; include a few unused ones
# so the reader has to project.
EBD_COLUMNS = [
    "GLOBAL UNIQUE IDENTIFIER", "CATEGORY", "COMMON NAME", "SCIENTIFIC NAME",
    "OBSERVATION COUNT", "COUNTRY", "COUNTRY CODE", "STATE", "STATE CODE", "COUNTY",
    "COUNTY CODE", "LOCALITY", "LOCALITY ID", "LOCALITY TYPE", "LATITUDE", "LONGITUDE",
    "OBSERVATION DATE", "SAMPLING EVENT IDENTIFIER", "ALL SPECIES REPORTED",
    "GROUP IDENTIFIER", "SPECIES COMMENTS",
]

HOTSPOTS = {
    # locality_id: (country, country_code, state, state_code, county, county_code, lat, lon)
    101: ("United States", "US", "Vermont", "US-VT", "Chittenden", "US-VT-007", 44.5, -73.2),
    102: ("United States", "US", "Vermont", "US-VT", "Addison", "US-VT-001", 44.0, -73.1),
    103: ("United States", "US", "New Hampshire", "US-NH", "Grafton", "US-NH-009", 43.9, -71.8),
    201: ("Canada", "CA", "Ontario", "CA-ON", "Toronto", "CA-ON-TO", 43.7, -79.4),
}
SPECIES = ["American Robin", "Blue Jay", "Cedar Waxwing", "Snowy Owl"]


def _make_observations(seed=7):
    """Synthetic observations: list of dicts keyed like the EBD columns."""
    rng = random.Random(seed)
    rows = []
    sid = 1000
    gid = 1

    def add_checklist(loc, day, species, group=None, complete="1", loc_type="H"):
        nonlocal sid
        sid += 1
        country, cc, state, sc, county, cnty, lat, lon = HOTSPOTS[loc]
        for sp, count in species:
            rows.append({
                "GLOBAL UNIQUE IDENTIFIER": f"URN:{sid}:{sp}",
                "CATEGORY": "spuh" if sp.endswith("sp.") else "species",
                "COMMON NAME": sp, "SCIENTIFIC NAME": "x",
                "OBSERVATION COUNT": count, "COUNTRY": country, "COUNTRY CODE": cc,
                "STATE": state, "STATE CODE": sc, "COUNTY": county, "COUNTY CODE": cnty,
                "LOCALITY": f"Hotspot {loc}", "LOCALITY ID": f"L{loc}",
                "LOCALITY TYPE": loc_type, "LATITUDE": str(lat), "LONGITUDE": str(lon),
                "OBSERVATION DATE": day.isoformat(),
                "SAMPLING EVENT IDENTIFIER": f"S{sid}",
                "ALL SPECIES REPORTED": complete,
                "GROUP IDENTIFIER": f"G{group}" if group else "",
                "SPECIES COMMENTS": "seen near the \"big\" oak",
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
    return rows


def _write_ebd(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(EBD_COLUMNS) + "\t\n")
        for r in rows:
            f.write("\t".join(r[c] for c in EBD_COLUMNS) + "\t\n")


def _kept_observations(rows, hotspots_only):
    """[(row, checklist_id)] passing the observation filters."""
    kept = []
    for r in rows:
        if ((hotspots_only and r["LOCALITY TYPE"] != "H") or r["ALL SPECIES REPORTED"] != "1"
                or r["OBSERVATION COUNT"] == "0" or " sp." in r["COMMON NAME"]
                or r["CATEGORY"] not in ("species", "issf", "form", "domestic")):
            continue
        gid = r["GROUP IDENTIFIER"]
        checklist = -int(gid[1:]) if gid else int(r["SAMPLING EVENT IDENTIFIER"][1:])
        kept.append((r, checklist))
    return kept


def _reference_region_counts(rows):
    """Brute-force ({(region_code, week): n}, {(region_code, week, common_name): k})
    over complete checklists at any locality type, with no vagrant filter."""
    checklists = defaultdict(set)
    detections = defaultdict(set)
    for r, checklist in _kept_observations(rows, hotspots_only=False):
        week = fdp.ebird_week(date.fromisoformat(r["OBSERVATION DATE"]))
        for code in (r["COUNTRY CODE"], r["STATE CODE"], r["COUNTY CODE"]):
            checklists[(code, week)].add(checklist)
            detections[(code, week, r["COMMON NAME"])].add(checklist)
    return ({key: len(v) for key, v in checklists.items()},
            {key: len(v) for key, v in detections.items()})


def _reference_counts(rows):
    """Brute-force {(locality_id, day_of_year, common_name): (k, n)}."""
    obs = []
    for r, checklist in _kept_observations(rows, hotspots_only=True):
        loc = int(r["LOCALITY ID"][1:])
        day = date.fromisoformat(r["OBSERVATION DATE"])
        obs.append((loc, day, r["COMMON NAME"], checklist))

    years = defaultdict(set)
    for loc, day, sp, _ in obs:
        years[(loc, sp)].add(day.year)
    obs = [o for o in obs if len(years[(o[0], o[2])]) > 2]

    day_checklists = defaultdict(set)
    day_detections = defaultdict(set)
    for loc, day, sp, checklist in obs:
        doy = day.timetuple().tm_yday
        day_checklists[(loc, doy)].add(checklist)
        day_detections[(loc, doy, sp)].add(checklist)

    def window(doy):
        return [((doy - 1 + off) % 366) + 1 for off in range(-3, 4)]

    expected = {}
    for loc, t in day_checklists:
        n = sum(len(day_checklists.get((loc, s), ())) for s in window(t))
        for sp in SPECIES:
            k = sum(len(day_detections.get((loc, s, sp), ())) for s in window(t))
            if k:
                expected[(loc, t, sp)] = (k, n)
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
    }
    for name, value in paths.items():
        monkeypatch.setattr(ep, name, value)
    paths["TEMP_DIR"].mkdir()

    rows = _make_observations()
    world = raw / "ebd_relOct-2026.txt"
    _write_ebd(world, rows)
    return paths, world, rows


def _run(paths, world, max_rows):
    regions = ep.split_world_file(world, "1GB")
    ep.init_staging_db(paths["COMBINED_STAGING"], "relOct-2026")
    _, failed = ep.process_regions(regions, "1GB", max_rows)
    assert failed == []
    fdp.finalize_database(
        paths["COMBINED_STAGING"], paths["COMBINED_NEW"], "1GB", str(paths["TEMP_DIR"]),
        dataset_info={"release": "relOct-2026"},
    )


@pytest.mark.parametrize("max_rows", [10_000_000, 1], ids=["whole-country", "subdivided"])
def test_pipeline_matches_reference(pipeline_env, max_rows):
    paths, world, rows = pipeline_env
    _run(paths, world, max_rows)
    expected = _reference_counts(rows)

    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    actual = {
        (loc, doy, sp): (k, n)
        for loc, doy, sp, k, n in con.execute("""
            SELECT h.locality_id, d.day_of_year, t.common_name, d.k, d.n
            FROM detection_counts d
            JOIN hotspots h USING (hotspot_idx)
            JOIN taxa t USING (species_idx)
        """).fetchall()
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
    actual_n = {(code, week): n for code, week, n in con.execute(
        "SELECT region_code, week, n FROM region_checklists").fetchall()}
    actual_k = {(code, week, sp): k for code, week, sp, k in con.execute(
        "SELECT region_code, week, common_name, k FROM region_detections").fetchall()}
    regions = con.execute(
        "SELECT region_code, level, name, parent_code FROM regions ORDER BY 1").fetchall()
    con.close()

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


def test_region_tables_count_personal_locations_and_vagrants(pipeline_env):
    paths, world, rows = pipeline_env
    _run(paths, world, 10_000_000)
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    # Snowy Owl is a vagrant at every hotspot, but the region tables keep it.
    assert con.execute(
        "SELECT SUM(k) FROM region_detections WHERE region_code = 'US-VT-007' "
        "AND common_name = 'Snowy Owl'").fetchone() == (2,)
    # Each hotspot has one personal-location checklist on Jun 1 2022 (week 21),
    # which the hotspot tables drop and the region tables count.
    region_n = con.execute(
        "SELECT n FROM region_checklists WHERE region_code = 'US-VT-007' AND week = 21"
    ).fetchone()
    con.close()
    hotspot_only = {checklist for r, checklist in _kept_observations(rows, hotspots_only=True)
                    if r["COUNTY CODE"] == "US-VT-007"
                    and fdp.ebird_week(date.fromisoformat(r["OBSERVATION DATE"])) == 21}
    assert region_n == (len(hotspot_only) + 1,)


def test_snapshot_from_pipeline_output_matches_reference(pipeline_env, tmp_path):
    paths, world, rows = pipeline_env
    _run(paths, world, 10_000_000)
    con = duckdb.connect(str(paths["COMBINED_NEW"]))
    con.execute("CREATE TABLE species (species_code VARCHAR, common_name VARCHAR, "
                "category VARCHAR)")
    codes = {sp: f"sp{i}" for i, sp in enumerate(SPECIES)}
    con.executemany("INSERT INTO species VALUES (?, ?, 'species')",
                    [(code, sp) for sp, code in codes.items()])
    con.close()

    manifest = rs.export_all(paths["COMBINED_NEW"], tmp_path / "snapshots")
    expected_n, expected_k = _reference_region_counts(rows)
    lite = sqlite3.connect(manifest.parent / "US-VT.sqlite")
    actual = {(code, sp): list(blob) for code, sp, blob in
              lite.execute("SELECT region_code, species_code, weekly FROM frequency")}
    lite.close()

    expected: dict[tuple[str, str], list[int]] = {}
    for (code, week, sp), k in expected_k.items():
        if code.startswith("US-VT"):
            weekly = expected.setdefault((code, codes[sp]), [0] * 48)
            weekly[week - 1] = rs.encode_frequency(k, expected_n[(code, week)])
    assert actual == expected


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
    # Filtered rows never reach the output.
    names = {r[0] for r in con.execute("SELECT common_name FROM taxa").fetchall()}
    assert names == {"American Robin", "Blue Jay", "Cedar Waxwing"}

    # hotspot_idx follows geographic order (country, state, county, ...).
    ordered = [r[0] for r in con.execute(
        "SELECT locality_id FROM hotspots ORDER BY hotspot_idx").fetchall()]
    assert ordered == [201, 103, 102, 101]  # Canada; then US: NH, VT-Addison, VT-Chittenden

    # Physically sorted by (day_of_year, hotspot_idx) for zone-map pruning.
    keys = con.execute("SELECT day_of_year, hotspot_idx FROM detection_counts").fetchall()
    assert keys == sorted(keys)

    # The serving DB answers optimizer queries.
    hotspot_info, prob_matrix, species_list = load_probability_matrix(
        con, days_of_year=[153], life_list_names=["Cedar Waxwing"], states=["Vermont"]
    )
    assert set(hotspot_info["locality_id"]) <= {101, 102}
    assert "Cedar Waxwing" not in species_list
    assert prob_matrix.shape[0] > 0 and (prob_matrix > 0).any()
    con.close()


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
