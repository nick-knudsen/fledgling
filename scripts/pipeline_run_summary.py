"""Summaries of pipeline test runs on single states, for
notebooks/pipeline_test_runs.py.

A test run is a pipeline run with its own data directory, one per state:

    data/test-runs/US-VT/
        raw/ebd_relNov-2026.txt     the state's EBD file (or a link to it)
        combined_new.duckdb         what the run built
        pipeline.log                the run's log
        synthetic/                  the synthetic hotspot stage's output
        eda/report.md               scripts/synthetic_hotspots_eda.py --out .../eda

Everything here reads those files only.
"""

import re
import sys
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from frequency_data_pipeline import ALL_YEARS, RECENT_WINDOWS  # noqa: E402
from hotspot_optimizer import window_count_columns  # noqa: E402

DEFAULT_ROOT = Path("data/test-runs")
LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ (\w+) ?(.*)$")
RUN_END = "New database ready at"
# What a run logs first: it finds a split, or makes one.
RUN_START = re.compile(r"INFO (Found completed split|Splitting .+ by country into Parquet)")


def find_runs(root: Path = DEFAULT_ROOT) -> dict[str, Path]:
    """{state code: run dir} for every run dir under `root` with a database, or
    just `root` when it is itself a run dir."""
    if not root.exists():
        return {}
    if database(root).exists():
        return {root.resolve().name: root}
    return {d.name: d for d in sorted(root.iterdir())
            if (d / "combined_new.duckdb").exists() or (d / "combined.duckdb").exists()}


def database(run: Path) -> Path:
    new = run / "combined_new.duckdb"
    return new if new.exists() else run / "combined.duckdb"


def parse_log(path: Path) -> dict[str, object]:
    """Timing and problems from the last complete run in a pipeline log (a log
    that several runs appended to is cut at each "New database ready", and at
    the last run start after it, so a run that failed in between isn't counted)."""
    if not path.exists():
        return {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    ends = [i for i, line in enumerate(lines) if RUN_END in line]
    if ends:
        start = ends[-2] + 1 if len(ends) > 1 else 0
        lines = lines[start:ends[-1] + 1]
        starts = [i for i, line in enumerate(lines) if RUN_START.search(line)]
        lines = lines[starts[-1]:] if starts else lines
    parsed = [m.groups() for m in map(LOG_LINE.match, lines) if m]
    if not parsed:
        return {}
    times = [datetime.strptime(t, "%Y-%m-%d %H:%M:%S") for t, _, _ in parsed]
    messages = [msg for _, _, msg in parsed]

    def find(pattern: str) -> str | None:
        hits = [m for m in messages if re.search(pattern, m)]
        return hits[-1].strip() if hits else None

    finalize = find(r"^Finalize took")
    return {
        "started": times[0],
        "finished": times[-1],
        "wall_minutes": round((times[-1] - times[0]).total_seconds() / 60, 1),
        "finalize_minutes": int(re.findall(r"\d+", finalize)[0]) if finalize else None,
        # Logged after a blank line, so it has no timestamp of its own.
        "processing": next((line.strip() for line in reversed(lines)
                            if "Processing complete in" in line), None),
        "complete": bool(ends),
        "warnings": [m for (_, level, m) in parsed if level == "WARNING"],
        "errors": [m for (_, level, m) in parsed if level == "ERROR"],
    }


def _columns(con: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
        [table]).fetchall()}


def windows_table(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Detection rows, hotspots and species per window. A window's rows are the
    rows where its k column is above 0 (see hotspot_optimizer.window_count_columns);
    older builds kept one row per window in a window_years column."""
    columns = _columns(con, "detection_counts")
    if "window_years" in columns:
        return con.execute("""
            SELECT window_years, count(*) AS detection_rows, count(DISTINCT hotspot_idx)
                AS hotspots, count(DISTINCT species_idx) AS species
            FROM detection_counts GROUP BY 1 ORDER BY 1""").fetchdf()
    parts = []
    for w in (ALL_YEARS, *RECENT_WINDOWS):
        k_col, _ = window_count_columns(w)
        if k_col in columns:
            parts.append(f"""
                SELECT {w} AS window_years, count(*) AS detection_rows,
                    count(DISTINCT hotspot_idx) AS hotspots,
                    count(DISTINCT species_idx) AS species
                FROM detection_counts WHERE {k_col} > 0""")
    if len(parts) < 2:
        return pd.DataFrame()
    return con.execute(" UNION ALL ".join(parts) + " ORDER BY 1").fetchdf()


def summarize(db: Path) -> dict[str, pd.DataFrame]:
    """The tables the notebook shows for one run's database."""
    con = duckdb.connect(str(db), read_only=True)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall()]
        out: dict[str, pd.DataFrame] = {}
        out["tables"] = pd.DataFrame(
            [{"table": t, "rows": (con.execute(f'SELECT count(*) FROM "{t}"').fetchone()
                                   or (0,))[0]} for t in tables])
        info = con.execute("SELECT key, value FROM dataset_info").fetchdf() \
            if "dataset_info" in tables else pd.DataFrame(columns=["key", "value"])
        out["dataset_info"] = info

        flags = [c for c in ("synthetic", "county_inferred") if c in _columns(con, "hotspots")]
        counts = ", ".join(f"count(*) FILTER (WHERE {c}) AS {c}" for c in flags)
        out["hotspots"] = con.execute(f"""
            SELECT count(*) AS hotspots, sum(total_checklists) AS checklists,
                count(*) FILTER (WHERE NULLIF(county, '') IS NULL) AS no_county
                {', ' + counts if counts else ''}
            FROM hotspots""").fetchdf()
        listed = " OR ".join(c for c in flags if c != "synthetic") or "false"
        out["flagged_hotspots"] = con.execute(f"""
            SELECT locality, county, total_checklists, {', '.join(flags) or 'NULL AS flags'}
            FROM hotspots WHERE {listed} ORDER BY total_checklists DESC""").fetchdf()
        out["synthetic_hotspots"] = con.execute("""
            SELECT locality_id, locality, county, latitude, longitude, total_checklists
            FROM hotspots WHERE synthetic ORDER BY total_checklists DESC""").fetchdf() \
            if "synthetic" in flags else pd.DataFrame()
        out["top_hotspots"] = con.execute("""
            SELECT locality, county, total_checklists FROM hotspots
            ORDER BY total_checklists DESC LIMIT 25""").fetchdf()

        out["windows"] = windows_table(con)

        if "regions" in tables:
            out["regions"] = con.execute("""
                SELECT level, count(*) AS regions
                FROM regions GROUP BY 1 ORDER BY 1""").fetchdf()

        if "hotspot_checklists" in tables:
            out["effort"] = con.execute("""
                SELECT protocol, count(*) AS checklists,
                    round(100 * count(*) / sum(count(*)) OVER (), 1) AS pct,
                    median(duration_minutes) AS median_minutes,
                    round(median(distance_km), 2) AS median_km,
                    round(avg(number_observers), 1) AS mean_observers
                FROM hotspot_checklists GROUP BY 1 ORDER BY 2 DESC""").fetchdf()
            out["start_hours"] = con.execute("""
                SELECT start_minute // 60 AS hour, count(*) AS checklists
                FROM hotspot_checklists WHERE start_minute IS NOT NULL
                GROUP BY 1 ORDER BY 1""").fetchdf()
        return out
    finally:
        con.close()


def synthetic_naming(run: Path) -> dict[str, pd.DataFrame] | None:
    """How the run's synthetic hotspots were (or would be) named: typed names
    that agree, or Nominatim. None when the run kept no synthetic stage output,
    or it was built before the naming columns."""
    import synthetic_hotspots as syn  # the repo root, added to sys.path above

    path = run / "synthetic" / "clusters.parquet"
    if not path.exists():
        return None
    con = duckdb.connect()
    try:
        clusters = con.execute(f"SELECT * FROM read_parquet('{path}')").fetchdf()
    finally:
        con.close()
    if "top_name_observers" not in clusters:
        return None
    return syn.naming_summary(clusters, syn.SyntheticConfig())


def compare(runs: dict[str, Path]) -> pd.DataFrame:
    """One column per run with the headline numbers."""
    columns = {}
    for state, run in runs.items():
        s = summarize(database(run))
        log = parse_log(run / "pipeline.log")
        h = s["hotspots"].iloc[0].to_dict()
        rows = dict(zip(s["tables"]["table"], s["tables"]["rows"], strict=True))
        columns[state] = {
            "run minutes": log.get("wall_minutes"),
            "finalize minutes": log.get("finalize_minutes"),
            "log warnings": len(log.get("warnings", [])),  # type: ignore[arg-type]
            "log errors": len(log.get("errors", [])),  # type: ignore[arg-type]
            "database MB": round(database(run).stat().st_size / 2**20, 1),
            **{k: int(v) for k, v in h.items() if pd.notna(v)},
            "species": rows.get("taxa"),
            "detection_counts rows": rows.get("detection_counts"),
            "hotspot_checklists rows": rows.get("hotspot_checklists"),
        }
    return pd.DataFrame({state: pd.Series(values, dtype=object)
                         for state, values in columns.items()})


def markdown_table(df: pd.DataFrame) -> str:
    """A Markdown table, for the summary file."""
    if df is None or df.empty:
        return "_none_"

    def cell(v: object) -> str:
        return "" if v is None or (isinstance(v, float) and pd.isna(v)) \
            else str(v).replace("|", "\\|")

    lines = ["| " + " | ".join(map(str, df.columns)) + " |", "|" + "---|" * len(df.columns)]
    lines += ["| " + " | ".join(cell(v) for v in r) + " |" for r in df.itertuples(index=False)]
    return "\n".join(lines)
