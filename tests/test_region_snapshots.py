"""Tests for the per-region SQLite snapshots Birdbrain reads."""

import hashlib
import json
import math
import sqlite3

import duckdb
import pytest

import region_snapshots as rs

REGIONS = [
    ("US", "country", "United States", None),
    ("US-VT", "subnational1", "Vermont", "US"),
    ("US-VT-007", "subnational2", "Chittenden", "US-VT"),
    ("US-VT-001", "subnational2", "Addison", "US-VT"),
    ("US-NH", "subnational1", "New Hampshire", "US"),
]
# (region_code, week, n)
CHECKLISTS = [
    ("US", 1, 1000), ("US", 21, 4000),
    ("US-VT", 1, 100), ("US-VT", 21, 400),
    ("US-VT-007", 21, 200), ("US-VT-001", 21, 50),
    ("US-NH", 21, 300),
]
# (region_code, common_name, week, k)
DETECTIONS = [
    ("US", "American Robin", 21, 3000), ("US", "Snowy Owl", 1, 1),
    ("US-VT", "American Robin", 21, 360), ("US-VT", "Snowy Owl", 1, 1),
    ("US-VT", "Blackpoll Warbler", 21, 4),
    ("US-VT-007", "American Robin", 21, 190), ("US-VT-007", "Blackpoll Warbler", 21, 4),
    ("US-VT-001", "American Robin", 21, 50),
    ("US-NH", "American Robin", 21, 250),
    # Not a species-level taxon, so left out of the snapshots.
    ("US-VT", "Mallard (Domestic type)", 21, 2),
]
SPECIES = [
    ("amerob", "American Robin", "species"),
    ("snoowl1", "Snowy Owl", "species"),
    ("bkpwar", "Blackpoll Warbler", "species"),
    ("mallar3", "Mallard", "species"),
    ("x00004", "Mallard (Domestic type)", "domestic"),
]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "combined.duckdb"
    con = duckdb.connect(str(path))
    con.execute("""
        CREATE TABLE regions (region_code VARCHAR, level VARCHAR, name VARCHAR,
            parent_code VARCHAR);
        CREATE TABLE region_checklists (region_code VARCHAR, week UTINYINT, n UINTEGER,
            window_years UTINYINT DEFAULT 0);
        CREATE TABLE region_detections (region_code VARCHAR, common_name VARCHAR,
            week UTINYINT, k UINTEGER, window_years UTINYINT DEFAULT 0);
        CREATE TABLE species (species_code VARCHAR, common_name VARCHAR, category VARCHAR);
        CREATE TABLE dataset_info (key VARCHAR, value VARCHAR);
        INSERT INTO dataset_info VALUES ('release', 'relOct-2026');
    """)
    con.executemany("INSERT INTO regions VALUES (?, ?, ?, ?)", REGIONS)
    con.executemany("INSERT INTO region_checklists VALUES (?, ?, ?, 0)", CHECKLISTS)
    con.executemany("INSERT INTO region_detections VALUES (?, ?, ?, ?, 0)", DETECTIONS)
    # The last 5 years: Vermont's robins only.
    con.execute("INSERT INTO region_checklists VALUES ('US-VT', 21, 200, 5)")
    con.execute("INSERT INTO region_detections VALUES ('US-VT', 'American Robin', 21, 150, 5)")
    con.executemany("INSERT INTO species VALUES (?, ?, ?)", SPECIES)
    con.close()
    return path


def _read(path, sql):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_encoding_is_monotonic_and_keeps_rare_species_nonzero():
    assert rs.encode_frequency(0, 100) == 0
    assert rs.encode_frequency(1, 10_000_000) == 1  # far below one step: still "seen"
    assert rs.encode_frequency(100, 100) == 255
    codes = [rs.encode_frequency(k, 10_000) for k in range(0, 10_001, 7)]
    assert codes == sorted(codes)
    for k, n in [(1, 100), (1, 1000), (25, 100), (77, 300)]:
        f = k / n
        # sqrt spacing: the decoded value is within half a step of sqrt(f).
        assert abs(math.sqrt(rs.decode_frequency(rs.encode_frequency(k, n))) - math.sqrt(f)) \
            <= 0.5 / 255 + 1e-12


def test_exports_states_with_counties_and_countries_alone(db, tmp_path):
    manifest_path = rs.export_all(db, tmp_path / "out")
    version_dir = tmp_path / "out" / f"v{rs.SCHEMA_VERSION}"
    assert manifest_path == version_dir / "manifest.json"
    assert sorted(p.name for p in version_dir.glob("*.sqlite")) == [
        "US-NH.sqlite", "US-VT.sqlite", "US.sqlite"
    ]

    vt = version_dir / "US-VT.sqlite"
    assert _read(vt, "SELECT region_code FROM regions ORDER BY 1") == [
        ("US-VT",), ("US-VT-001",), ("US-VT-007",)
    ]
    assert _read(version_dir / "US.sqlite", "SELECT region_code FROM regions") == [("US",)]
    assert _read(vt, "PRAGMA user_version") == [(rs.SCHEMA_VERSION,)]
    info = dict(_read(vt, "SELECT key, value FROM snapshot_info"))
    assert info["ebd_release"] == "relOct-2026"
    assert info["region_code"] == "US-VT"
    assert info["schema_version"] == str(rs.SCHEMA_VERSION)
    assert info["frequency_encoding"] == rs.FREQUENCY_ENCODING


def test_frequency_rows_are_sparse_48_byte_blobs(db, tmp_path):
    rs.export_all(db, tmp_path / "out")
    vt = tmp_path / "out" / f"v{rs.SCHEMA_VERSION}" / "US-VT.sqlite"
    rows = {(code, sp): blob for code, sp, blob in _read(
        vt, "SELECT region_code, species_code, weekly FROM frequency WHERE window_years = 0")}

    # Only species seen in each region, and no non-species taxa.
    assert set(rows) == {
        ("US-VT", "amerob"), ("US-VT", "snoowl1"), ("US-VT", "bkpwar"),
        ("US-VT-007", "amerob"), ("US-VT-007", "bkpwar"), ("US-VT-001", "amerob"),
    }
    robin = rows[("US-VT", "amerob")]
    assert len(robin) == 48
    assert robin[20] == rs.encode_frequency(360, 400)  # week 21 is byte 20
    assert sum(robin) == robin[20]  # every other week is 0
    assert rows[("US-VT", "snoowl1")][0] == rs.encode_frequency(1, 100)

    assert _read(vt, "SELECT region_code, window_years, week, n FROM checklists "
                     "ORDER BY 1, 2, 3") == [
        ("US-VT", 0, 1, 100), ("US-VT", 0, 21, 400), ("US-VT", 5, 21, 200),
        ("US-VT-001", 0, 21, 50), ("US-VT-007", 0, 21, 200),
    ]
    recent = _read(vt, "SELECT species_code, weekly FROM frequency WHERE window_years = 5")
    assert [(sp, blob[20]) for sp, blob in recent] == [
        ("amerob", rs.encode_frequency(150, 200))]


def test_manifest_lists_each_file_with_its_hash(db, tmp_path):
    manifest_path = rs.export_all(db, tmp_path / "out")
    manifest = json.loads(manifest_path.read_text())
    assert manifest["schema_version"] == rs.SCHEMA_VERSION
    assert manifest["ebd_release"] == "relOct-2026"
    by_code = {e["region_code"]: e for e in manifest["snapshots"]}
    assert set(by_code) == {"US", "US-VT", "US-NH"}
    for entry in manifest["snapshots"]:
        data = (manifest_path.parent / entry["file"]).read_bytes()
        assert entry["bytes"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
    assert by_code["US-VT"]["species"] == 3
    assert by_code["US-VT"]["regions"] == 3
    assert by_code["US-VT"]["level"] == "subnational1"


def test_partial_export_keeps_other_manifest_entries(db, tmp_path):
    rs.export_all(db, tmp_path / "out")
    manifest_path = rs.export_all(db, tmp_path / "out", ["US-VT"])
    codes = [e["region_code"] for e in json.loads(manifest_path.read_text())["snapshots"]]
    assert codes == ["US", "US-NH", "US-VT"]


def test_unknown_region_is_an_error(db, tmp_path):
    with pytest.raises(ValueError, match="US-ZZ"):
        rs.export_all(db, tmp_path / "out", ["US-ZZ"])


def test_database_without_region_tables_is_refused(tmp_path):
    path = tmp_path / "old.duckdb"
    duckdb.connect(str(path)).close()
    with pytest.raises(SystemExit, match="region_checklists"):
        rs.export_all(path, tmp_path / "out")
