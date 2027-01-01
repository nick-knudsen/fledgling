import shutil
import sys
from pathlib import Path

from test_pipeline import _run, pipeline_env  # noqa: F401

import ebird_pipeline as ep

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import pipeline_run_summary as prs  # noqa: E402

PATH_NAMES = ["DATA_DIR", "RAW_DIR", "SPLIT_DIR", "SPLIT_DONE_MARKER", "TEMP_DIR",
              "COMBINED_STAGING", "COMBINED_NEW", "COMBINED_LIVE", "COMBINED_OLD", "FAILED_LOG",
              "SUBNATIONAL1_CSV", "SYNTHETIC_DIR", "SYNTHETIC_DONE_MARKER", "PIPELINE_LOG"]

LOG = """2026-12-29 10:00:00,001 INFO Already processed: 0
2026-12-29 10:00:01,002 WARNING   data/subnational1.csv not found
2026-12-29 10:41:30,000 INFO Finalize took 3 minutes
2026-12-29 10:45:00,000 INFO
New database ready at data/combined_new.duckdb
2026-12-29 11:00:00,000 INFO Already processed: 0
2026-12-29 11:12:30,000 INFO Finalize took 1 minutes
2026-12-29 11:15:00,000 INFO
New database ready at data/combined_new.duckdb
"""


def test_set_data_dir_moves_every_path(monkeypatch, tmp_path):
    for name in PATH_NAMES:
        monkeypatch.setattr(ep, name, getattr(ep, name))
    ep.set_data_dir(tmp_path / "US-VT")
    for name in PATH_NAMES:
        if name != "SUBNATIONAL1_CSV":
            assert str(getattr(ep, name)).startswith(str(tmp_path / "US-VT")), name
    assert Path("data") / "subnational1.csv" == ep.SUBNATIONAL1_CSV  # kept: none in the run dir


def test_summaries_of_a_run(pipeline_env, tmp_path):  # noqa: F811
    paths, world, rows = pipeline_env
    _run(paths, world, 1, synthetic_rule="keep")
    run = tmp_path / "test-runs" / "US-VT"
    run.mkdir(parents=True)
    shutil.copy(paths["COMBINED_NEW"], run / "combined_new.duckdb")
    (run / "pipeline.log").write_text(LOG, encoding="utf-8")
    shutil.copytree(paths["SYNTHETIC_DIR"], run / "synthetic")

    runs = prs.find_runs(tmp_path / "test-runs")
    assert list(runs) == ["US-VT"]
    log = prs.parse_log(run / "pipeline.log")
    assert log["wall_minutes"] == 15.0 and log["finalize_minutes"] == 1  # the last run only
    assert log["warnings"] == []

    s = prs.summarize(prs.database(run))
    assert int(s["hotspots"].iloc[0]["synthetic"]) >= 1
    assert set(s["windows"]["window_years"]) == {0, 5, 10}
    state = s["region_checklists"]["region_code"].iloc[0]
    species = prs.species_in(prs.database(run), state)
    chart = prs.bar_chart(prs.database(run), state, species[0])
    assert list(chart["week"]) == list(range(1, 49))
    assert chart["frequency"].max() > 0

    db = prs.database(run)
    assert prs.has_year_masks(db) and prs.latest_year(db) == 2026
    cuts = prs.vagrant_cutoffs(db, 10).set_index("region_code")
    vt = cuts.loc["US-VT"]
    assert vt["drop under 2 yrs"] <= vt["drop under 3 yrs"] <= vt["drop under 5 yrs"]
    assert {"L48", "ABA"} <= set(cuts.index)
    near = prs.boundary_species(db, "US-VT-007", 0)
    owl = near.set_index("common_name").loc["Snowy Owl"]
    assert owl["years_present"] == 2 and len(owl["years"].split(", ")) == 2
    assert prs.mask_years(0b101, 2026) == [2026, 2024]

    naming = prs.synthetic_naming(run)
    assert naming is not None
    split = dict(zip(naming["split"]["named by"], naming["split"]["clusters"], strict=True))
    # Gore Road's observers mostly typed the same name; Lake path is named too.
    assert split["typed names agree"] >= 1
    assert sum(split.values()) == int(s["hotspots"].iloc[0]["synthetic"])
    assert "Gore" in " ".join(naming["agreed_examples"]["top_name"].dropna())
    assert list(naming["rule_grid"]["min observers"]) == [2, 3, 4, 5]

    table = prs.compare(runs)
    assert table.loc["run minutes", "US-VT"] == 15.0
    assert table.loc["hotspots", "US-VT"] == int(s["hotspots"].iloc[0]["hotspots"])


def test_log_of_a_run_after_a_failed_one(tmp_path):
    path = tmp_path / "pipeline.log"
    path.write_text("""2026-12-29 10:45:00,000 INFO
New database ready at data/combined_new.duckdb
2026-12-29 12:00:00,000 INFO Found completed split with 0 remaining countries in data/raw/split
2026-12-29 12:00:01,000 ERROR No observations
2026-12-29 15:00:00,000 INFO Splitting ebd_relNov-2026.txt by country into Parquet...
2026-12-29 15:05:00,000 INFO
Processing complete in 2m 12s: 4 hotspots, 9 count rows
2026-12-29 15:06:00,000 INFO
New database ready at data/combined_new.duckdb
""", encoding="utf-8")
    log = prs.parse_log(path)
    assert log["wall_minutes"] == 6.0 and log["errors"] == []
    assert log["processing"] == "Processing complete in 2m 12s: 4 hotspots, 9 count rows"


def test_find_runs_takes_one_run_dir(tmp_path):
    run = tmp_path / "US-VT"
    run.mkdir()
    assert prs.find_runs(run) == {}
    (run / "combined_new.duckdb").touch()
    assert prs.find_runs(run) == {"US-VT": run}
    assert prs.find_runs(tmp_path) == {"US-VT": run}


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
