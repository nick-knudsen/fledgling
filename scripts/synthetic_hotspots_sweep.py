"""Sweep the synthetic hotspot settings and count what each would give.

Reads an eBird sampling event file (one row per checklist), which is far smaller
than the observations file and has every hotspot and personal location:

    uv run --group pipeline python scripts/synthetic_hotspots_sweep.py \\
        ebd_US-VT_smp_relNov-2026_sampling.txt --out ~/fledgling-runs/US-VT/sweep

The file is reduced once to locations.parquet in --out, then each county is
clustered with the pipeline's own functions, in parallel, for every combination
of settings. Workers read and count one batch of counties at a time, so memory
doesn't grow with the file. Writes sweep.csv, one row per setting.

--clusters SIZE,EPSILON_KM,RADIUS_KM[,HOTSPOT_KM,HOTSPOT_NAME_KM[,DENSITY_PINS[,CLEANUP_KM]]]
(repeatable) also saves that setting's clusters and their member locations, for
scripts/synthetic_hotspots_checks.py: the steps that need species,
from the observations file.

A sampling file has no species, so two things are approximate:

- The pipeline drops a hotspot where no species was seen in more than two
  different years. Here a hotspot needs checklists in more than two years, which
  that rule implies, so counts of real and synthetic hotspots run a little high.
- The merge rule compares species lists. Here every cluster near a real hotspot
  counts as folded into it ("near_km"), which gives the fewest synthetic
  hotspots merging could leave; near_km empty (none folded) gives the most.

Changes no pipeline default.
"""

import argparse
import itertools
import logging
import math
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import frequency_data_pipeline as fdp  # noqa: E402
import synthetic_hotspots as syn  # noqa: E402

MIN_CLUSTER_SIZES = (3, 5, 10, 20)
EPSILONS_KM = (0.25, 0.5)
MAX_RADII_KM = (0.5, 1.0, 1.5)
MIN_OBSERVERS = (5, 8, 10, 12, 15, 20, 25, 30)
NEAR_KM = (0.0, 0.25, 0.5, 1.0)  # 0: clusters near a real hotspot stay separate
MIN_YEARS = 3
JOB_LOCATIONS = 20_000  # small counties are batched up to this many locations


def sampling_sql(path: str) -> str:
    """The checklists the pipeline counts, with the columns its queries use."""
    def number(column: str) -> str:
        return f"""TRY_CAST(REGEXP_EXTRACT("{column}", '(\\d+)$') AS BIGINT)"""

    return f"""
    SELECT {number("LOCALITY ID")} AS locality_id, "LOCALITY" AS locality,
        "LOCALITY TYPE" AS locality_type, "COUNTRY" AS country, "COUNTRY CODE" AS country_code,
        "STATE" AS state, "STATE CODE" AS state_code, "COUNTY" AS county,
        "COUNTY CODE" AS county_code, TRY_CAST("LATITUDE" AS FLOAT) AS latitude,
        TRY_CAST("LONGITUDE" AS FLOAT) AS longitude,
        YEAR(TRY_CAST("OBSERVATION DATE" AS DATE)) AS year,
        {number("SAMPLING EVENT IDENTIFIER")} AS sampling_id,
        {number("GROUP IDENTIFIER")} AS group_id, {number("OBSERVER ID")} AS observer_id,
        "PROTOCOL NAME" AS protocol
    FROM read_csv('{path}', delim='\\t', quote='', escape='', header=true, all_varchar=true,
        ignore_errors=true)
    WHERE TRY_CAST("ALL SPECIES REPORTED" AS BOOLEAN) IS TRUE
        AND "LOCALITY TYPE" IN ('H', 'P') {fdp.protocol_filter('"PROTOCOL NAME"')}"""


def reduce_file(sampling: str, out: Path, memory_limit: str) -> None:
    """Write locations.parquet (personal locations) and hotspots.parquet, sorted by tile."""
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '{memory_limit}'; SET temp_directory = '{out / 'tmp'}'; "
                "SET preserve_insertion_order = false")
    checklists = out / "checklists.parquet"
    logging.info("Reading the sampling file...")
    con.execute(f"COPY ({sampling_sql(sampling)}) TO '{checklists}' (COMPRESSION zstd)")
    source = f"SELECT * FROM read_parquet('{checklists}')"
    for name, query, kind in (("locations", syn.personal_locations_sql(source), "P"),
                              ("hotspots", syn.hotspot_locations_sql(source), "H")):
        con.execute(f"""COPY (
            SELECT l.*, y.years FROM ({query}) l JOIN (
                SELECT locality_id, LIST(DISTINCT year) AS years FROM ({source})
                WHERE locality_type = '{kind}' GROUP BY 1) y USING (locality_id)
            ORDER BY tile, locality_id
        ) TO '{out / name}.parquet' (COMPRESSION zstd, ROW_GROUP_SIZE 20000)""")
    con.close()


def read_tiles(path: Path, tiles: list[str]) -> pd.DataFrame:
    con = duckdb.connect()
    try:
        return con.execute(f"SELECT * FROM read_parquet('{path}') WHERE tile IN "
                           "(SELECT UNNEST(?::VARCHAR[])) ORDER BY tile, locality_id",
                           [tiles]).fetchdf()
    finally:
        con.close()


def tile_clusters(df: pd.DataFrame, min_cluster_size: int) -> pd.DataFrame:
    """One tile's clusters for every epsilon and radius. HDBSCAN runs once: only
    the joining of close clusters and the trimming depend on the other two."""
    ids = df["locality_id"].to_numpy()
    lat = df["latitude"].to_numpy(np.float64)
    lon = df["longitude"].to_numpy(np.float64)
    by_id = df.set_index("locality_id", drop=False)
    raw: list[np.ndarray] = []
    cluster_points = syn.cluster_points

    def cached(plat: np.ndarray, plon: np.ndarray, config: syn.SyntheticConfig) -> np.ndarray:
        if not raw:
            raw.append(cluster_points(plat, plon,
                                      replace(config, cluster_selection_epsilon_km=0)))
        return syn.merge_close_clusters(
            np.radians(np.column_stack([plat, plon])), raw[0],
            config.cluster_selection_epsilon_km / syn.EARTH_RADIUS_KM)

    rows = []
    syn.cluster_points = cached  # type: ignore[assignment]
    try:
        for eps, radius in itertools.product(EPSILONS_KM, MAX_RADII_KM):
            config = syn.SyntheticConfig(min_cluster_size=min_cluster_size, workers=1,
                                         cluster_selection_epsilon_km=eps, max_radius_km=radius)
            for ids_in in syn._cluster_tile((ids, lat, lon, config)):
                members = by_id.loc[ids_in]
                years = set(itertools.chain.from_iterable(members["years"]))
                rows.append({"epsilon_km": eps, "max_radius_km": radius,
                             "in_db": len(years) >= MIN_YEARS,
                             **syn.summarize_cluster(members, config)})
    finally:
        syn.cluster_points = cluster_points
    return pd.DataFrame(rows)


def count_tiles(args: tuple[Path, list[str], int, tuple[float, float] | None]
                ) -> dict[str, Counter]:
    """Counts per setting for a batch of tiles and one min_cluster_size, to be added up."""
    out, tiles, size, check = args
    syn.name_votes = lambda names, observers: (None, 0)  # names don't matter here, and are slow
    personal = read_tiles(out / "locations.parquet", tiles)
    hotspots = read_tiles(out / "hotspots.parquet", tiles)
    counts: dict[str, Counter] = {k: Counter() for k in (
        "synthetic", "folded_into_real", "too_spread_out", "checklists", "near_check")}
    for _, df in personal.groupby("tile", sort=False):
        clusters = tile_clusters(df, size)
        if clusters.empty:
            continue
        clusters = syn.nearest_hotspots(clusters, hotspots)
        for (eps, radius), group in clusters.groupby(["epsilon_km", "max_radius_km"]):
            compact = group["radius_km"] <= radius
            for min_obs, near_km in itertools.product(MIN_OBSERVERS, NEAR_KM):
                key = (size, eps, radius, min_obs, near_km)
                enough = group["n_observers"] >= min_obs
                near = (group["nearest_km"] <= near_km) & (near_km > 0)
                kept = group[enough & compact & ~near & group["in_db"]]
                counts["synthetic"][key] += len(kept)
                counts["folded_into_real"][key] += int((enough & compact & near).sum())
                counts["too_spread_out"][key] += int((enough & ~compact).sum())
                counts["checklists"][key] += int(kept["n_checklists"].sum())
                if check:
                    counts["near_check"][key] += int((syn.haversine_km(
                        *check, kept["latitude"], kept["longitude"]) <= 2).sum())
    return counts


def batch_tiles(sizes: list[tuple[str, int]]) -> list[list[str]]:
    """Tiles grouped into jobs, the largest first so none is left to run alone at the end."""
    return syn._tile_batches(sorted(sizes, key=lambda t: -t[1]), JOB_LOCATIONS)


def parse_setting(setting: str) -> tuple[str, dict]:
    """"10,0.25,1.5", "10,0.25,1.5,0.5,1.5" or "10,0.25,1.5,1,0,25" as its part of a
    file name and as SyntheticConfig arguments. The last ones are how far real
    hotspots reach: hotspot_km, hotspot_name_km, hotspot_density_pins, cleanup_km."""
    size, *km = setting.split(",")
    names = ("cluster_selection_epsilon_km", "max_radius_km", "hotspot_km", "hotspot_name_km",
             "hotspot_density_pins", "cleanup_km")
    if len(km) not in (2, 4, 5, 6):
        raise ValueError(f"expected 3 or 5 to 7 numbers, got {setting!r}")
    return "_".join([str(int(size)), *(f"{float(k):g}" for k in km)]), {
        "min_cluster_size": int(size),
        **dict.fromkeys(names, 0.0), **{n: float(k) for n, k in zip(names, km, strict=False)}}


def save_clusters(out: Path, setting: str, workers: int, min_observers: int) -> None:
    """Write clusters_, members_ and joined_<setting>.parquet; joined_ has the
    locations real hotspots took before clustering."""
    name, kwargs = parse_setting(setting)
    config = syn.SyntheticConfig(workers=workers, min_observers=min_observers, **kwargs)
    con = duckdb.connect()
    con.execute(f"CREATE VIEW personal AS SELECT * FROM read_parquet('{out}/locations.parquet')")
    hotspots = con.execute(f"SELECT * FROM read_parquet('{out}/hotspots.parquet') "
                           "ORDER BY locality_id").fetchdf()
    clusters, members, joined = syn.find_clusters(con, config, hotspots)
    clusters = syn.nearest_hotspots(clusters, hotspots)
    joined = joined.astype({"member_locality_id": "int64", "hotspot_id": "int64",
                            "km": "float64", "by_name": bool})
    for kind, frame in (("clusters", clusters), ("members", members), ("joined", joined)):
        con.register("_frame", frame)
        con.execute(f"COPY _frame TO '{out}/{kind}_{name}.parquet'")
        con.unregister("_frame")
    con.close()
    logging.info(f"Saved {len(clusters):,} clusters to clusters_{name}.parquet; "
                 f"{len(joined):,} locations joined real hotspots first")


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("sampling_file", help="eBird sampling event file: .txt or .txt.gz")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--reuse", action="store_true",
                        help="Use the locations.parquet an earlier run left in --out")
    parser.add_argument("--check", metavar="LAT,LON",
                        help="Also count synthetic hotspots within 2 km of this point")
    parser.add_argument("--clusters", action="append", default=[],
                        metavar="SIZE,EPS,RADIUS[,KM,NAME_KM[,PINS[,CLEANUP_KM]]]",
                        help="Also save the clusters of this setting (repeatable)")
    parser.add_argument("--min-observers", type=int, default=syn.SyntheticConfig.min_observers,
                        help="For --clusters with CLEANUP_KM, which needs to know what is kept")
    parser.add_argument("--memory", default="4GB", help="DuckDB memory limit for the file read")
    parser.add_argument("--workers", type=int, default=syn.SyntheticConfig.workers)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)

    args.out.mkdir(parents=True, exist_ok=True)
    if not (args.reuse and (args.out / "hotspots.parquet").exists()):
        reduce_file(args.sampling_file, args.out, args.memory)
    con = duckdb.connect()
    sizes = con.execute(f"SELECT tile, COUNT(*) FROM read_parquet('{args.out}/locations.parquet') "
                        "GROUP BY 1").fetchall()
    personal, checklists = con.execute(
        "SELECT COUNT(*), SUM(checklists) FROM "
        f"read_parquet('{args.out}/locations.parquet')").fetchone() or (0, 0)
    real = (con.execute(f"SELECT COUNT(*) FROM read_parquet('{args.out}/hotspots.parquet') "
                        f"WHERE LEN(years) >= {MIN_YEARS}").fetchone() or (0,))[0]
    con.close()
    logging.info(f"{real:,} real hotspots, {personal:,} personal locations, {len(sizes):,} tiles")

    check = None
    if args.check:
        lat, lon = args.check.split(",")
        check = (float(lat), float(lon))
    jobs = [(args.out, tiles, size, check) for tiles in batch_tiles(sizes)
            for size in MIN_CLUSTER_SIZES]
    totals: dict[str, Counter] = {}
    with ProcessPoolExecutor(args.workers) as pool:
        for i, counts in enumerate(pool.map(count_tiles, jobs), 1):
            for name, counter in counts.items():
                totals.setdefault(name, Counter()).update(counter)
            if i % max(1, len(jobs) // 10) == 0:
                logging.info(f"  {i}/{len(jobs)} batches")

    rows = []
    for key in itertools.product(MIN_CLUSTER_SIZES, EPSILONS_KM, MAX_RADII_KM, MIN_OBSERVERS,
                                 NEAR_KM):
        n = {name: counter[key] for name, counter in totals.items()}
        rows.append({
            "min_cluster_size": key[0], "epsilon_km": key[1], "max_radius_km": key[2],
            "min_observers": key[3], "near_km": key[4] or math.nan,
            "synthetic": n["synthetic"], "real": real,
            "synthetic_per_real": round(n["synthetic"] / max(1, real), 2),
            "folded_into_real": n["folded_into_real"], "too_spread_out": n["too_spread_out"],
            "share_of_personal_checklists": round(n["checklists"] / max(1, checklists), 3),
            **({"near_check": n["near_check"]} if check else {}),
        })
    pd.DataFrame(rows).to_csv(args.out / "sweep.csv", index=False)
    logging.info(f"Wrote {args.out / 'sweep.csv'} ({len(rows)} settings)")
    for setting in args.clusters:
        save_clusters(args.out, setting, args.workers, args.min_observers)


if __name__ == "__main__":
    main()
