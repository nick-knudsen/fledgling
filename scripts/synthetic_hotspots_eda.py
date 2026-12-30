"""EDA for the Dec 28 pipeline changes, on one state's eBird Basic Dataset file.

Run it on a state download (Vermont, Massachusetts) before the world build to
choose the synthetic hotspot overlap rule, check the hotspot name flags, and
measure how much bigger the recent-years windows make the tables:

    uv run --group pipeline python scripts/synthetic_hotspots_eda.py \\
        data/raw/ebd_US-VT_relNov-2026.txt.gz --out data/eda/US-VT \\
        --check 44.94,-73.05 --check-name gore

The first run converts the file to Parquet with only the columns the pipeline
reads (data/eda/US-VT/observations.parquet), so later runs with other settings
skip the slow read. Outputs, in --out:

- report.md: the numbers below, ready to read
- clusters.csv: every cluster found, with the numbers behind its outcome
- clusters.geojson: the same as map points (open it in QGIS, or any GeoJSON
  viewer you're happy to load the data into)

Nothing here is uploaded anywhere, and no geocoder is called.
"""

import argparse
import gzip
import json
import logging
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import frequency_data_pipeline as fdp  # noqa: E402
import synthetic_hotspots as syn  # noqa: E402
from hotspot_optimizer import window_count_columns  # noqa: E402

DISTANCE_BINS_KM = [0, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, np.inf]
JACCARD_BINS = [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0001]


def to_parquet(ebd_path: Path, out: Path) -> Path:
    """Convert the EBD file to Parquet once, with the pipeline's filters and columns."""
    parquet = out / "observations.parquet"
    if parquet.exists() and parquet.stat().st_mtime >= ebd_path.stat().st_mtime:
        return parquet
    logging.info(f"Converting {ebd_path.name} to Parquet (once)...")
    con = duckdb.connect()
    con.execute(f"COPY ({fdp.ebd_source_sql(ebd_path)}) TO '{parquet}' "
                "(FORMAT parquet, COMPRESSION zstd)")
    con.close()
    return parquet


# EBD columns the pipeline reads. Anything else in the file's header is listed
# in the report, to spot new fields (an access or locality-feature column).
USED_COLUMNS = {
    "CATEGORY", "COMMON NAME", "EXOTIC CODE", "OBSERVATION COUNT", "COUNTRY", "COUNTRY CODE",
    "STATE", "STATE CODE", "COUNTY", "COUNTY CODE", "LOCALITY", "LOCALITY ID", "LOCALITY TYPE",
    "LATITUDE", "LONGITUDE", "OBSERVATION DATE", "TIME OBSERVATIONS STARTED", "OBSERVER ID",
    "SAMPLING EVENT IDENTIFIER", "PROTOCOL NAME", "DURATION MINUTES", "EFFORT DISTANCE KM",
    "NUMBER OBSERVERS", "ALL SPECIES REPORTED", "GROUP IDENTIFIER",
}


def header_columns(ebd_path: Path) -> list[str]:
    opener = gzip.open if ebd_path.suffix == ".gz" else open
    with opener(ebd_path, "rt", encoding="utf-8") as f:
        return [c for c in f.readline().rstrip("\r\n").split("\t") if c]


def histogram(values: pd.Series, bins: list[float], fmt) -> str:
    counts = pd.cut(values.dropna(), bins, right=False).value_counts(sort=False)
    total = max(1, int(counts.sum()))
    lines = ["| range | clusters | share |", "|---|---|---|"]
    for interval, count in counts.items():
        assert isinstance(interval, pd.Interval)
        lines.append(f"| {fmt(interval.left)} to {fmt(interval.right)} | {count} | "
                     f"{100 * count / total:.0f}% |")
    return "\n".join(lines)


def km(x: float) -> str:
    return "∞" if np.isinf(x) else (f"{x * 1000:.0f} m" if x < 1 else f"{x:g} km")


def table(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for _, row in df.iterrows():
        cells = []
        for c in cols:
            v = row[c]
            cells.append(f"{v:.3f}" if isinstance(v, float) and not pd.isna(v) else
                         ("" if pd.isna(v) else str(v)))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def sampling_file_for(ebd_path: Path) -> Path | None:
    """The sampling event file eBird ships beside a state's observations file
    (ebd_US-VT_smp_relNov-2026.txt -> ebd_US-VT_smp_relNov-2026_sampling.txt)."""
    stem = ebd_path.name.split(".txt")[0]
    for suffix in (".txt", ".txt.gz"):
        path = ebd_path.with_name(f"{stem}_sampling{suffix}")
        if path.exists():
            return path
    return None


def measure_windows(source_sql: str, latest_year: int | None,
                    sampling_path: Path | None = None) -> pd.DataFrame:
    """Build this state's tables like the pipeline does and count rows per window.
    hotspot_checklists comes from the sampling event file, as in the pipeline
    (hotspots only here: the EDA doesn't fold personal locations in)."""
    con = duckdb.connect()
    fdp.build_region_tables(con, source_sql, latest_year)
    rows = []
    for table_name in ("region_detections", "region_checklists"):
        for w, n in con.execute(f"SELECT window_years, COUNT(*) FROM {table_name} "
                                "GROUP BY 1 ORDER BY 1").fetchall():
            rows.append({"table": table_name, "window_years": w, "rows": n})
    # region_counts keeps one row per hotspot, day and species, with a (k, n)
    # pair per window: a window's rows are where its k is above 0.
    for w in (fdp.ALL_YEARS, *fdp.RECENT_WINDOWS):
        k_col, _ = window_count_columns(w)
        n = con.execute(f"SELECT COUNT(*) FROM region_counts WHERE {k_col} > 0").fetchone()
        rows.append({"table": "region_counts", "window_years": w, "rows": n[0] if n else 0})
    effort = (con.execute(f"SELECT COUNT(*) FROM ({fdp.hotspot_checklists_sql(
        fdp.sampling_source_sql(sampling_path))})").fetchone() if sampling_path else None)
    con.close()
    df = pd.DataFrame(rows)
    base = df[df["window_years"] == 0].set_index("table")["rows"]
    total = df.groupby("table")["rows"].sum()
    out = pd.DataFrame({"all years only": base, "with 10y and 5y": total,
                        "growth": (total / base).round(2)}).reset_index()
    if effort is None:
        return out
    extra = pd.DataFrame([{"table": "hotspot_checklists (incomplete lists too)",
                           "all years only": effort[0]}])
    return pd.concat([out, extra.astype({"all years only": out["all years only"].dtype})],
                     ignore_index=True)


def name_flags(source_sql: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    con = duckdb.connect()
    con.execute(f"""CREATE TABLE names AS SELECT DISTINCT locality FROM ({source_sql})
                    WHERE locality_type = 'H'""")
    restricted = con.execute(f"""SELECT locality FROM names WHERE
        {fdp.name_matches_sql('locality', fdp.RESTRICTED_ACCESS_PATTERNS)} ORDER BY 1""").fetchdf()
    stakeout = con.execute(f"""SELECT locality FROM names WHERE
        {fdp.name_matches_sql('locality', fdp.STAKEOUT_PATTERNS)} ORDER BY 1""").fetchdf()
    # Names with access-like words the patterns don't catch: possible misses.
    near_miss = con.execute(f"""SELECT locality FROM names
        WHERE REGEXP_MATCHES(locality, 'access|private|permission|permit|restrict|limited|'
                                       'closed|members|residents|stake', 'i')
          AND NOT {fdp.name_matches_sql('locality', fdp.RESTRICTED_ACCESS_PATTERNS)}
          AND NOT {fdp.name_matches_sql('locality', fdp.STAKEOUT_PATTERNS)}
        ORDER BY 1""").fetchdf()
    con.close()
    return restricted, stakeout, near_miss


def missing_counties(source_sql: str) -> tuple[dict[str, int], pd.DataFrame]:
    """Hotspots eBird gives no county, and what assign_missing_counties makes of them."""
    con = duckdb.connect()
    con.execute(f"""CREATE TABLE hotspots AS
        SELECT ROW_NUMBER() OVER (ORDER BY locality_id) AS hotspot_idx, locality_id,
            ANY_VALUE(locality) AS locality, AVG(latitude) AS latitude,
            AVG(longitude) AS longitude, ANY_VALUE(state_code) AS state_code,
            NULLIF(ANY_VALUE(county), '') AS county
        FROM ({source_sql}) WHERE locality_type = 'H' GROUP BY locality_id""")
    before = con.execute("SELECT COUNT(*) FROM hotspots WHERE county IS NULL").fetchone()
    stats = fdp.assign_missing_counties(con)
    assigned = con.execute("""SELECT locality, county, ROUND(latitude, 4) AS latitude,
        ROUND(longitude, 4) AS longitude FROM hotspots WHERE county_inferred
        ORDER BY locality""").fetchdf()
    con.close()
    return {"without_county": before[0] if before else 0, **stats}, assigned


def write_geojson(clusters: pd.DataFrame, path: Path) -> None:
    features = []
    for _, c in clusters.iterrows():
        props = {k: (None if pd.isna(v) else (v.item() if hasattr(v, "item") else v))
                 for k, v in c.items() if k not in ("latitude", "longitude")}
        features.append({"type": "Feature", "properties": props, "geometry": {
            "type": "Point", "coordinates": [float(c["longitude"]), float(c["latitude"])]}})
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ebd_file", type=Path,
                        help="A state's EBD file: .txt, .txt.gz, or a Parquet made by this script")
    parser.add_argument("--out", type=Path, help="Output directory (default: data/eda/<name>)")
    parser.add_argument("--latest-year", type=int,
                        help="Anchor for the recent windows (default: latest year in the file)")
    parser.add_argument("--check", action="append", default=[], metavar="LAT,LON",
                        help="List clusters within 2 km of this point (repeatable)")
    parser.add_argument("--check-name", action="append", default=[], metavar="TEXT",
                        help="List clusters whose name or typed names contain this")
    parser.add_argument("--min-observers", type=int, default=syn.SyntheticConfig.min_observers)
    parser.add_argument("--max-radius-km", type=float,
                        default=syn.SyntheticConfig.max_radius_km)
    parser.add_argument("--workers", type=int, default=syn.SyntheticConfig.workers)
    parser.add_argument("--sampling", type=Path,
                        help="Sampling event file, for the hotspot_checklists count (default: "
                             "the ..._sampling.txt beside ebd_file, if there is one)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)

    out = args.out or Path("data/eda") / args.ebd_file.name.split(".")[0]
    out.mkdir(parents=True, exist_ok=True)
    parquet = (args.ebd_file if args.ebd_file.suffix == ".parquet"
               else to_parquet(args.ebd_file, out))
    source = f"SELECT * FROM read_parquet('{parquet}') WHERE true {fdp.protocol_filter()}"

    # Rule "keep" with a wide Jaccard radius, so every cluster's numbers are
    # reported and the rules can be compared below.
    config = syn.SyntheticConfig(overlap_rule="keep", jaccard_km=2.0,
                                 min_observers=args.min_observers,
                                 max_radius_km=args.max_radius_km, workers=args.workers)
    clusters, _ = syn.build_synthetic_hotspots(source, out / "stage", config,
                                               temp_dir=str(out / "tmp"))
    clusters.to_csv(out / "clusters.csv", index=False)
    write_geojson(clusters, out / "clusters.geojson")
    eligible = clusters[clusters["action"] == "keep"]

    con = duckdb.connect()
    n_personal, n_checklists = con.execute(f"""
        SELECT COUNT(DISTINCT locality_id) FILTER (WHERE locality_type = 'P'),
            COUNT(DISTINCT COALESCE(-group_id, sampling_id)) FILTER (WHERE locality_type = 'P')
        FROM ({source})""").fetchone() or (0, 0)
    con.close()

    lines = [f"# EDA: {args.ebd_file.name}", ""]
    lines += ["## Synthetic hotspots", "",
              f"- Personal locations: {n_personal:,}, with {n_checklists:,} complete checklists",
              f"- Clusters found: {len(clusters):,}"]
    for action, count in clusters["action"].value_counts().items():
        lines.append(f"  - {action}: {count:,}")
    lines += [f"- Would become synthetic hotspots (≥{config.min_observers} observers, "
              f"radius ≤{config.max_radius_km} km), before the overlap rule: {len(eligible):,}",
              ""]
    lines += ["### Distance to the nearest real hotspot (same county)", "",
              histogram(eligible["nearest_km"], DISTANCE_BINS_KM, km), ""]
    close = eligible[eligible["nearest_km"] <= config.jaccard_km].copy()
    lines += [f"### Species overlap (Jaccard) for clusters within {config.jaccard_km} km", ""]
    for lo, hi in [(0, 0.25), (0.25, 1.0), (1.0, 2.0)]:
        band = close[(close["nearest_km"] >= lo) & (close["nearest_km"] < hi)]
        lines += [f"**{km(lo)} to {km(hi)}** ({len(band)} clusters)", "",
                  histogram(band["jaccard"], JACCARD_BINS, lambda x: f"{min(x, 1):.1f}"), ""]
    lines += ["### What each rule would do", "",
              "| rule | overlap within | min Jaccard | merged | discarded | kept separate |",
              "|---|---|---|---|---|---|"]
    for overlap_km in (0.25, 0.5, 1.0):
        near = eligible["nearest_km"] <= overlap_km
        lines.append(f"| discard | {km(overlap_km)} | | 0 | {int(near.sum())} | "
                     f"{int((~near).sum())} |")
        for j in (0.3, 0.5, 0.7):
            merge = near & (eligible["jaccard"] >= j)
            lines.append(f"| merge | {km(overlap_km)} | {j} | {int(merge.sum())} | 0 | "
                         f"{int((~merge).sum())} |")
    naming = syn.naming_summary(clusters, config)
    lines += ["", "### How synthetic hotspots get their names", "",
              f"Rule: at least {config.name_min_observers} observers, and at least "
              f"{config.name_min_share:.0%} of the cluster's observers, typed the same name "
              "(after normalizing case, punctuation and common abbreviations). Otherwise the "
              "name comes from Nominatim. No geocoder was called for this report.", "",
              table(naming["split"]), "",
              "Clusters named from typed names under other rules (min observers by share of "
              "observers):", "", table(naming["rule_grid"]), "",
              "Busiest clusters named from typed names:", "", table(naming["agreed_examples"]), "",
              "Busiest clusters that would need Nominatim, with their best typed name:", "",
              table(naming["nominatim_examples"]), ""]
    lines += ["", "### Observers per cluster", "",
              histogram(eligible["n_observers"].astype(float), [5, 6, 8, 10, 15, 25, 50, np.inf],
                        lambda x: "∞" if np.isinf(x) else f"{x:g}"), ""]

    show = ["locality_id", "typed_name", "latitude", "longitude", "n_observers", "n_checklists",
            "radius_km", "nearest_hotspot", "nearest_km", "jaccard", "action"]
    lines += ["### Most-birded clusters", "",
              table(eligible.sort_values("n_checklists", ascending=False)[show].head(25)), ""]
    for point in args.check:
        lat, lon = (float(x) for x in point.split(","))
        d = syn.haversine_km(lat, lon, clusters["latitude"], clusters["longitude"])
        near_point = clusters.assign(km_from_point=d)[d <= 2].sort_values("km_from_point")
        lines += [f"### Clusters within 2 km of {lat}, {lon}", "",
                  table(near_point[show + ["km_from_point"]]) if len(near_point)
                  else "None found.", ""]
    for text in args.check_name:
        hit = clusters[clusters["typed_name"].fillna("").str.contains(text, case=False)
                       | clusters["name"].fillna("").str.contains(text, case=False)]
        lines += [f"### Clusters named like \"{text}\"", "",
                  table(hit[show]) if len(hit) else "None found.", ""]

    restricted, stakeout, near_miss = name_flags(source)
    lines += ["## Hotspot name flags", "",
              f"### Restricted access ({len(restricted)})", "",
              *[f"- {n}" for n in restricted["locality"]], "",
              f"### Stakeouts ({len(stakeout)})", "",
              *[f"- {n}" for n in stakeout["locality"]], "",
              f"### Not flagged, but with access-like words ({len(near_miss)}): check for misses",
              "", *[f"- {n}" for n in near_miss["locality"]], ""]

    county_stats, assigned = missing_counties(source)
    lines += ["## Hotspots without a county", "",
              f"- eBird gives no county for {county_stats['without_county']:,} hotspots",
              f"- Assigned from the nearest hotspots in the state: {county_stats['assigned']:,}",
              f"- Still without one (nothing within 50 km): {county_stats['still_missing']:,}",
              "", table(assigned) if len(assigned) else "", ""]

    lines += ["## Size of the recent-years windows", "",
              "Rows this state's data makes, built the way the pipeline builds them:", "",
              table(measure_windows(source, args.latest_year,
                                   args.sampling or sampling_file_for(args.ebd_file))), ""]

    if args.ebd_file.suffix != ".parquet":
        columns = header_columns(args.ebd_file)
        unused = [c for c in columns if c not in USED_COLUMNS]
        missing = sorted(USED_COLUMNS - set(columns))
        lines += ["## Columns in this file", "",
                  f"{len(columns)} columns. Not used by the pipeline: "
                  + (", ".join(unused) or "none") + ".", ""]
        if missing:
            lines += [f"Missing columns the pipeline expects: {', '.join(missing)}.", ""]
        access_like = [c for c in columns if any(w in c.upper() for w in
                                                 ("ACCESS", "RESTRICT", "PRIVATE", "FEATURE"))]
        lines += ["Access or locality-feature columns: "
                  + (", ".join(access_like) if access_like else "none found") + ".", ""]

    (out / "report.md").write_text("\n".join(lines))
    logging.info(f"Wrote {out / 'report.md'}")


if __name__ == "__main__":
    main()
