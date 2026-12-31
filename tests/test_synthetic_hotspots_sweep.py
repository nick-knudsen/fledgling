"""Smoke test: the sampling-file sweep and the species checks on its clusters."""

import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pandas as pd
from test_pipeline import EBD_COLUMNS, _make_observations

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from synthetic_hotspots_map import place_name  # noqa: E402

SPECIES_COLUMNS = {"COMMON NAME", "CATEGORY", "EXOTIC CODE", "OBSERVATION COUNT"}


def _write(path, rows, columns):
    lines = ["\t".join(columns)] + ["\t".join(r[c] for c in columns) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run(script, *args):
    subprocess.run([sys.executable, str(SCRIPTS / script), *map(str, args)], check=True)


def test_sweep_then_checks(tmp_path):
    rows = _make_observations()
    ebd, sampling, out = tmp_path / "ebd.txt", tmp_path / "sampling.txt", tmp_path / "sweep"
    _write(ebd, rows, EBD_COLUMNS)
    checklists = {r["SAMPLING EVENT IDENTIFIER"]: r for r in rows}
    _write(sampling, checklists.values(), [c for c in EBD_COLUMNS if c not in SPECIES_COLUMNS])

    _run("synthetic_hotspots_sweep.py", sampling, "--out", out, "--workers", 1,
         "--min-observers", 5, "--clusters", "3,0.25,1.5", "--clusters", "3,0.25,1.5,2,0,50")
    key = ["min_cluster_size", "epsilon_km", "max_radius_km", "min_observers"]
    sweep = pd.read_csv(out / "sweep.csv").fillna({"near_km": 0}).set_index([*key, "near_km"])
    clusters = duckdb.sql(
        f"SELECT * FROM read_parquet('{out}/clusters_3_0.25_1.5.parquet')").fetchdf()
    separate = sweep.loc[(3, 0.25, 1.5, 5, 0)]  # type: ignore[index]
    assert separate["synthetic"] >= 1
    assert separate["synthetic"] <= (clusters["n_observers"] >= 5).sum()

    _run("synthetic_hotspots_checks.py", ebd, "--out", out)
    every = pd.read_csv(out / "checks.csv")
    joining, checks = every[every["hotspot_km"] == 2], every[every["hotspot_km"] == 0]
    joined = duckdb.sql(
        f"SELECT * FROM read_parquet('{out}/joined_3_0.25_1.5_2_0_50.parquet')").df()
    assert (joining["joined_locations"] == len(joined)).all()
    assert (checks["joined_locations"] == 0).all()
    assert (checks["clusters"] == len(clusters)).all()
    # Every cluster has exactly one outcome.
    assert (checks[["too_few_observers", "mostly_one_observer", "too_spread_out", "merged",
                    "dropped_by_vagrant_filter", "synthetic"]].sum(axis=1)
            == checks["clusters"]).all()
    assert (checks["synthetic"] <= separate["synthetic"]).all()

    html = tmp_path / "map.html"
    _run("synthetic_hotspots_map.py", ebd, "--out", out, "--setting", "3,0.25,1.5",
         "--min-observers", 5, "--html", html)
    line = next(x for x in html.read_text(encoding="utf-8").splitlines()
                if x.startswith("const DATA = "))
    shown = json.loads(line.removeprefix("const DATA = ").removesuffix(";"))["synthetic"]
    # The map shows every cluster, with the outcomes the checks counted.
    same = checks[(checks["min_observers"] == 5) & (checks["merge_km"] == 1)
                  & (checks["min_jaccard"] == 0.5)].iloc[0]
    assert len(shown) == same["clusters"]
    assert sum(s["outcome"] == "keep" for s in shown) == same["synthetic"]
    assert sum(s["outcome"] == "merge" for s in shown) == same["merged"]


def test_place_name_hides_addresses_and_people():
    assert place_name("483 Gore Rd, Highgate Center US-VT") == "Gore Rd, Highgate Center"
    assert place_name("2–232 Gore Rd, Highgate US-VT 44.29497, -73.20183") == "Gore Rd, Highgate"
    assert place_name("Hill Farm 12 Gore Rd Highgate, Vt 05459") == "Gore Rd Highgate"
    assert place_name("Route 17 east of Addison") == "Route 17 east of Addison"
    for private in ("Pat Doe's farm", "My yard", "Miller Farm", "44.7036x-73.1812", None):
        assert place_name(private) is None
