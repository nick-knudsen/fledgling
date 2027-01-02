"""Smoke test: the map script agrees with a pipeline run on the same observations."""

import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
from test_pipeline import _make_observations, _run, _write_ebd, pipeline_env  # noqa: F401

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "synthetic_hotspots_map.py"


def _map(ebd, out, *args):
    return subprocess.run([sys.executable, str(SCRIPT), str(ebd), "--out", str(out),
                           "--set", "workers=1", *args], capture_output=True, text=True)


def _shown(out):
    line = next(x for x in (out / "map.html").read_text(encoding="utf-8").splitlines()
                if x.startswith("const DATA = "))
    return json.loads(line.removeprefix("const DATA = ").removesuffix(";"))


def test_map_matches_the_pipeline(pipeline_env, tmp_path):  # noqa: F811
    paths, world, _ = pipeline_env
    _run(paths, world, 10**6, synthetic_rule="keep")
    con = duckdb.connect(str(paths["COMBINED_NEW"]), read_only=True)
    built = {n for (n,) in con.execute(
        "SELECT locality FROM hotspots WHERE synthetic").fetchall()}
    real = con.execute("SELECT COUNT(*) FROM hotspots WHERE NOT synthetic").fetchall()[0][0]
    con.close()

    # The settings _run builds with.
    settings = [a for s in ("min_cluster_size=3", "min_observers=5", "hotspot_km=0",
                            "cleanup_km=0") for a in ("--set", s)]
    build = ("--build", str(paths["SYNTHETIC_DIR"]))
    done = _map(world, tmp_path / "map", *settings, *build)
    assert done.returncode == 0, done.stderr
    data = _shown(tmp_path / "map")
    kept = [s for s in data["synthetic"] if s["outcome"] == "keep"]
    assert len(kept) == len(built) and {s["name"] for s in kept if s["name"]} <= built
    assert any("Gore" in (s["name"] or "") for s in kept)
    assert sum(h["in_db"] for h in data["real"]) == real
    assert {s["outcome"] for s in data["synthetic"]} > {"keep"}  # dropped ones are drawn too

    # Other settings than the build's: refused.
    done = _map(tmp_path / "map" / "observations.parquet", tmp_path / "other", *settings,
                "--set", "min_observers=50", *build)
    assert done.returncode and "map differently" in done.stderr


@pytest.mark.parametrize("bad", ["no_such=1", "min_observers=many"])
def test_bad_setting_is_refused(tmp_path, bad):
    done = _map(tmp_path / "x.parquet", tmp_path, "--set", bad)
    assert done.returncode == 2 and bad.split("=")[0] in done.stderr
