"""db_regression.py on the pipeline's fixture build: the invariants pass, and
the known answers match tests/golden/pipeline_fixture.json.

When a change is meant to move the known answers, regenerate the golden file
and review its diff in the PR:

    UPDATE_GOLDEN=1 uv run pytest tests/test_db_regression.py
"""

import json
import os
from pathlib import Path

import duckdb
import pytest
from test_pipeline import _run, pipeline_env  # noqa: F401 (fixture)

import api
import db_regression as dr

GOLDEN = Path(__file__).parent / "golden" / "pipeline_fixture.json"


@pytest.fixture
def fixture_db(pipeline_env):  # noqa: F811
    paths, world, _rows = pipeline_env
    _run(paths, world, 10_000_000)
    return paths["COMBINED_NEW"]


def test_invariants_pass_on_the_fixture_build(fixture_db):
    results = dr.run_checks(fixture_db)
    report = dr.checks_report(fixture_db, results)
    assert not [r for r in results if r.status == "fail"], report
    by_number = {r.check.number: r.status for r in results}
    # The fixture has no taxonomy table and no region tables.
    assert by_number[6] == "skip"
    assert all(by_number[n] != "skip" for n in (1, 2, 3, 4, 5, 7))


def test_known_answers_match_golden(fixture_db, monkeypatch):
    monkeypatch.setattr(api, "fetch_recent_species", lambda locality_id: set())
    snap = dr.snapshot(fixture_db, api)
    snap["12. Row counts"]["tables"].pop("dataset_info", None)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(snap, indent=1, ensure_ascii=False) + "\n")
    golden = json.loads(GOLDEN.read_text())
    report = dr.diff_report(golden, snap)
    assert "CHANGED" not in report, report + "\n\nRegenerate with UPDATE_GOLDEN=1 if meant."


def _broken_db(tmp_path):
    db = tmp_path / "broken.duckdb"
    con = duckdb.connect(str(db))
    con.execute("""
        CREATE TABLE hotspots AS SELECT * FROM (VALUES
            (1::UINTEGER, 10::BIGINT, 'A', 44.0, -73.0, 'United States', 'Addison', 'Vermont',
             'US-VT', 5::BIGINT),
            (3::UINTEGER, 10::BIGINT, 'B', 95.0, -73.0, 'United States', '', 'Vermont',
             'US-VT', 0::BIGINT)
        ) t(hotspot_idx, locality_id, locality, latitude, longitude, country, county, state,
            state_code, total_checklists);
        CREATE TABLE taxa AS SELECT 1::USMALLINT AS species_idx, 'Blue Jay' AS common_name;
        CREATE TABLE detection_counts AS SELECT * FROM (VALUES
            (100::USMALLINT, 1::UINTEGER, 1::USMALLINT, 6::UINTEGER, 5::UINTEGER),
            (100, 1, 2, 1, 4),
            (100, 9, 1, 1, 5)
        ) t(day_of_year, hotspot_idx, species_idx, k, n);
    """)
    con.close()
    return db


def test_invariants_catch_broken_builds(tmp_path):
    results = {r.check.number: r for r in dr.run_checks(_broken_db(tmp_path))}
    assert results[1].status == "fail"   # duplicate locality_id, idx gap
    assert results[2].status == "fail"   # hotspot 9 and species 2 don't exist
    assert results[3].status == "fail"   # k > n
    assert results[4].status == "fail"   # n 5 and 4 on one day at hotspot 1
    assert results[5].status == "fail"   # latitude 95; missing county warns too
    assert results[7].status == "fail"   # 0 checklists
    assert results[8].status == "skip"


def test_diff_report_flags_changed_answers():
    base = {"params": {}, "13. Top hotspots": {"Vermont": [[1, "A", 10], [2, "B", 5]]},
            "12. Row counts": {"tables": {"hotspots": 2}}}
    new = {"params": {}, "13. Top hotspots": {"Vermont": [[1, "A", 10], [3, "C", 4]]},
           "12. Row counts": {"tables": {"hotspots": 2}}}
    report = dr.diff_report(base, new)
    assert "SAME  12. Row counts" in report
    assert "CHANGED  13. Top hotspots (1 differences)" in report
    assert '#2: [2, "B", 5] -> [3, "C", 4]' in report
