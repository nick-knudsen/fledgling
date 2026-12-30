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


def find_runs(root: Path = DEFAULT_ROOT) -> dict[str, Path]:
    """{state code: run dir} for every run dir under `root` with a database."""
    if not root.exists():
        return {}
    return {d.name: d for d in sorted(root.iterdir())
            if (d / "combined_new.duckdb").exists() or (d / "combined.duckdb").exists()}


def database(run: Path) -> Path:
    new = run / "combined_new.duckdb"
    return new if new.exists() else run / "combined.duckdb"


def parse_log(path: Path) -> dict[str, object]:
    """Timing and problems from the last complete run in a pipeline log (a log
    that several runs appended to is cut at each "New database ready")."""
    if not path.exists():
        return {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    ends = [i for i, line in enumerate(lines) if RUN_END in line]
    if ends:
        start = ends[-2] + 1 if len(ends) > 1 else 0
        lines = lines[start:ends[-1] + 1]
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
        "processing": find(r"Processing complete in"),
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

        flags = [c for c in ("synthetic", "restricted_access", "stakeout", "general_area",
                             "county_inferred") if c in _columns(con, "hotspots")]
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
            SELECT locality_id, locality, county, latitude, longitude, total_checklists,
                first_year, last_year
            FROM hotspots WHERE synthetic ORDER BY total_checklists DESC""").fetchdf() \
            if "synthetic" in flags else pd.DataFrame()
        out["top_hotspots"] = con.execute("""
            SELECT locality, county, total_checklists FROM hotspots
            ORDER BY total_checklists DESC LIMIT 25""").fetchdf()

        out["windows"] = windows_table(con)

        if "regions" in tables:
            out["regions"] = con.execute("""
                SELECT level, count(*) AS regions, min(first_year) AS first_year,
                    max(last_year) AS last_year
                FROM regions GROUP BY 1 ORDER BY 1""").fetchdf()
            out["region_checklists"] = con.execute("""
                SELECT r.region_code, r.level, r.name, c.window_years, sum(c.n) AS checklists,
                    (SELECT count(DISTINCT common_name) FROM region_detections d
                     WHERE d.region_code = r.region_code AND d.window_years = c.window_years)
                        AS species
                FROM region_checklists c JOIN regions r USING (region_code)
                GROUP BY ALL ORDER BY r.level, checklists DESC""").fetchdf()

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


# Minimum years present to count as regular, as looked at for the vagrant
# cutoff (Notion: "EDA: vagrant cutoff by years present"). 1 keeps everything.
CUTOFFS = (1, 2, 3, 4, 5)


def latest_year(db: Path) -> int | None:
    """The release year the year masks count back from, e.g. 2026 for relNov-2026."""
    con = duckdb.connect(str(db), read_only=True)
    try:
        row = con.execute("SELECT value FROM dataset_info WHERE key = 'release'").fetchone()
    except duckdb.Error:
        row = None
    finally:
        con.close()
    match = re.search(r"(\d{4})$", row[0]) if row else None
    return int(match.group(1)) if match else None


def mask_years(mask: int, latest: int) -> list[int]:
    """The years set in a year mask, newest first."""
    return [latest - i for i in range(64) if (int(mask) >> i) & 1]


def has_year_masks(db: Path) -> bool:
    con = duckdb.connect(str(db), read_only=True)
    try:
        return bool(_columns(con, "region_species_years"))
    finally:
        con.close()


def vagrant_cutoffs(db: Path, window_years: int = 10,
                    cutoffs: tuple[int, ...] = CUTOFFS) -> pd.DataFrame:
    """For every region: how many species, and what share of all detections,
    each cutoff would drop (a species is dropped when it was reported in fewer
    than `cutoff` distinct years of the window)."""
    drops = ", ".join(
        f'count(*) FILTER (WHERE years_present < {c}) AS "drop under {c} yrs", '
        f'round(100 * COALESCE(sum(k) FILTER (WHERE years_present < {c}), 0) '
        f'/ NULLIF(sum(k), 0), 2) '
        f'AS "pct detections under {c} yrs"'
        for c in cutoffs if c > 1)
    con = duckdb.connect(str(db), read_only=True)
    try:
        return con.execute(f"""
            WITH k AS (
                SELECT region_code, common_name, sum(k) AS k FROM region_detections
                WHERE window_years = $w GROUP BY ALL
            ), n AS (
                SELECT region_code, sum(n)::BIGINT AS checklists FROM region_checklists
                WHERE window_years = $w GROUP BY ALL
            ), sp AS (
                SELECT s.region_code, s.common_name, s.years_present, COALESCE(k.k, 0) AS k
                FROM region_species_years s LEFT JOIN k USING (region_code, common_name)
                WHERE s.window_years = $w
            ), names AS (
                SELECT region_code, level, name FROM regions
                UNION ALL SELECT major_code, 'major', name FROM major_regions
            )
            SELECT * FROM (
                SELECT sp.region_code, names.level, names.name, y.years_with_data,
                    n.checklists, count(*) AS species, {drops}
                FROM sp
                LEFT JOIN names USING (region_code)
                LEFT JOIN region_years y
                    ON y.region_code = sp.region_code AND y.window_years = $w
                LEFT JOIN n ON n.region_code = sp.region_code
                GROUP BY ALL
            )
            ORDER BY CASE level WHEN 'major' THEN 0 WHEN 'country' THEN 1
                WHEN 'subnational1' THEN 2 ELSE 3 END, checklists DESC""",
            {"w": window_years}).fetchdf()
    finally:
        con.close()


def boundary_species(db: Path, region_code: str, window_years: int = 10,
                     max_years: int = 5) -> pd.DataFrame:
    """Species reported in `max_years` or fewer distinct years of the window in
    one region, rarest first, with the years themselves: the ones to eyeball
    for known vagrants against rare regulars and irruptive species."""
    latest = latest_year(db)
    con = duckdb.connect(str(db), read_only=True)
    try:
        df = con.execute("""
            SELECT s.common_name, s.years_present, s.year_mask,
                COALESCE(sum(d.k), 0)::BIGINT AS detections,
                (SELECT sum(n)::BIGINT FROM region_checklists c WHERE c.region_code = $r
                 AND c.window_years = $w) AS checklists
            FROM region_species_years s
            LEFT JOIN region_detections d ON d.region_code = s.region_code
                AND d.window_years = s.window_years AND d.common_name = s.common_name
            WHERE s.region_code = $r AND s.window_years = $w AND s.years_present <= $m
            GROUP BY ALL
            ORDER BY s.years_present, detections, s.common_name""",
            {"r": region_code, "w": window_years, "m": max_years}).fetchdf()
    finally:
        con.close()
    if latest is not None:
        df["years"] = [", ".join(map(str, mask_years(m, latest))) for m in df["year_mask"]]
    df["frequency_pct"] = (100 * df["detections"] / df["checklists"]).round(3)
    return df.drop(columns=["year_mask"])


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


def species_in(db: Path, region_code: str) -> list[str]:
    con = duckdb.connect(str(db), read_only=True)
    try:
        return [r[0] for r in con.execute("""
            SELECT common_name FROM region_detections WHERE region_code = ?
            GROUP BY 1 ORDER BY sum(k) DESC""", [region_code]).fetchall()]
    finally:
        con.close()


def bar_chart(db: Path, region_code: str, species: str, window_years: int = 0) -> pd.DataFrame:
    """eBird-style frequency by week (1..48) for one species in one region."""
    con = duckdb.connect(str(db), read_only=True)
    try:
        return con.execute("""
            SELECT w.week, c.n AS checklists, COALESCE(d.k, 0) AS detections,
                round(COALESCE(d.k, 0) / NULLIF(c.n, 0), 4) AS frequency
            FROM range(1, 49) w(week)
            LEFT JOIN region_checklists c ON c.week = w.week AND c.region_code = $1
                AND c.window_years = $3
            LEFT JOIN region_detections d ON d.week = w.week AND d.region_code = $1
                AND d.window_years = $3 AND d.common_name = $2
            ORDER BY w.week""", [region_code, species, window_years]).fetchdf()
    finally:
        con.close()


def compare(runs: dict[str, Path]) -> pd.DataFrame:
    """One column per run with the headline numbers."""
    columns = {}
    for state, run in runs.items():
        s = summarize(database(run))
        log = parse_log(run / "pipeline.log")
        h = s["hotspots"].iloc[0].to_dict()
        rows = dict(zip(s["tables"]["table"], s["tables"]["rows"], strict=True))
        state_rows = s.get("region_checklists", pd.DataFrame())
        state_all = state_rows[(state_rows.get("region_code") == state)
                               & (state_rows.get("window_years") == 0)] \
            if not state_rows.empty else state_rows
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
            "region checklists (all years)": int(state_all["checklists"].sum())
            if not state_all.empty else None,
            "region species (all years)": int(state_all["species"].max())
            if not state_all.empty else None,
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
