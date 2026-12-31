"""Smoke test: the EDA script runs end to end on a small state-like file."""

import gzip
import subprocess
import sys
from pathlib import Path

from test_pipeline import EBD_COLUMNS, _make_observations

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "synthetic_hotspots_eda.py"


def test_eda_report(tmp_path):
    ebd = tmp_path / "ebd_US-VT_test.txt.gz"
    with gzip.open(ebd, "wt", encoding="utf-8") as f:
        f.write("\t".join(EBD_COLUMNS) + "\t\n")
        for r in _make_observations():
            f.write("\t".join(r[c] for c in EBD_COLUMNS) + "\t\n")
    out = tmp_path / "eda"
    subprocess.run([sys.executable, str(SCRIPT), str(ebd), "--out", str(out), "--workers", "1",
                    "--min-cluster-size", "3", "--min-observers", "5",
                    "--check", "44.05,-73.10", "--check-name", "gore"], check=True)
    report = (out / "report.md").read_text()
    assert "Gore Rd, Highgate" in report
    assert "## Size of the recent-years windows" in report
    assert "| all years | " in report and "| latest 5 years | " in report
    assert "Access or locality-feature columns: none found." in report
    assert (out / "clusters.csv").exists() and (out / "clusters.geojson").exists()
    assert (out / "observations.parquet").exists()  # converted once, reused next time
