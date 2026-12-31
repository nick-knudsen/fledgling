"""Run the species checks on the clusters a sampling-file sweep saved.

The second half of the synthetic hotspot EDA. scripts/synthetic_hotspots_sweep.py
clusters locations from the sampling event file alone; the two steps here need
species, so they read the observations file:

- Merge: a cluster near a real hotspot is folded into it when their species lists
  are similar enough (Jaccard).
- Vagrant filter: a hotspot where no species was seen in more than two different
  years never reaches the database.

    uv run --group pipeline python scripts/synthetic_hotspots_checks.py \\
        ebd_US-VT_smp_relNov-2026.txt --out ~/fledgling-runs/US-VT/sweep

Reads every clusters_*.parquet in --out and writes checks.csv there: how many
clusters each check keeps, merges or drops. Changes no pipeline default.
"""

import argparse
import itertools
import logging
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from synthetic_hotspots_eda import to_parquet  # noqa: E402

import frequency_data_pipeline as fdp  # noqa: E402
import synthetic_hotspots as syn  # noqa: E402

MIN_OBSERVERS = (5, 8, 10, 15, 20)
# km, min Jaccard; 0 km merges nothing
MERGE_RULES = ((0.0, 0.5), (0.5, 0.5), (1.0, 0.3), (1.0, 0.5), (1.0, 0.7))


def species_years(observations: Path, out: Path) -> duckdb.DuckDBPyConnection:
    """A connection with the species_years table (which species, where, which years)."""
    parquet = observations if observations.suffix == ".parquet" else to_parquet(observations, out)
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '4GB'; SET temp_directory = '{out / 'tmp'}'")
    con.execute(f"""CREATE TABLE species_years AS SELECT DISTINCT locality_type, locality_id,
        common_name, exotic_code, YEAR(observation_date) AS year
        FROM read_parquet('{parquet}') WHERE true {fdp.protocol_filter()}""")
    return con


def surviving(con: duckdb.DuckDBPyConnection, folded: pd.DataFrame) -> set[int]:
    """Hotspots left by the vagrant filter, real ones and clusters, after folding
    member locations (member_locality_id) into their hotspot (target)."""
    con.register("_folded", folded)
    rows = con.execute(f"""
        WITH species AS (
            SELECT locality_id AS target, common_name, year FROM species_years
            WHERE locality_type = 'H' {fdp.exotic_filter(("X",))}
            UNION ALL
            SELECT f.target, s.common_name, s.year
            FROM species_years s JOIN _folded f ON s.locality_id = f.member_locality_id
            WHERE s.locality_type = 'P' {fdp.exotic_filter(("X",))}
        )
        SELECT DISTINCT target FROM (SELECT target FROM species GROUP BY target, common_name
                                     HAVING COUNT(DISTINCT year) > 2)""").fetchall()
    con.unregister("_folded")
    return {int(r[0]) for r in rows}


def joined_locations(con: duckdb.DuckDBPyConnection, out: Path, setting: str) -> pd.DataFrame:
    """The locations real hotspots took before clustering (none for a sweep from
    before that existed), as (member_locality_id, target, km, by_name)."""
    path = out / f"joined_{setting}.parquet"
    if not path.exists():
        return pd.DataFrame({"member_locality_id": [], "target": []}, dtype="int64")
    return con.execute("SELECT member_locality_id, hotspot_id AS target, km, by_name "
                       f"FROM read_parquet('{path}')").fetchdf()


def check_clusters(con: duckdb.DuckDBPyConnection, clusters: pd.DataFrame,
                   members: pd.DataFrame, joined: pd.DataFrame, max_radius_km: float
                   ) -> list[dict]:
    close = clusters[clusters["nearest_km"] <= max(km for km, _ in MERGE_RULES)]
    clusters = clusters.assign(jaccard=clusters["locality_id"].map(syn.species_jaccard(
        con, "SELECT * FROM species_years",
        close[["locality_id", "nearest_hotspot_id"]].astype("int64"), members)).astype(np.float64))
    rows = []
    for min_obs, (km, jaccard) in itertools.product(MIN_OBSERVERS, MERGE_RULES):
        config = syn.SyntheticConfig(min_observers=min_obs, max_radius_km=max_radius_km,
                                     overlap_rule="merge", overlap_km=km,
                                     merge_min_jaccard=jaccard)
        action = pd.Series([syn.decide(c, config) for c in clusters.to_dict("records")],
                           index=clusters.index)
        kept, merged = clusters[action == "keep"], clusters[action == "merge"]
        targets = pd.concat([
            pd.DataFrame({"cluster_id": kept["locality_id"], "target": kept["locality_id"]}),
            pd.DataFrame({"cluster_id": merged["locality_id"],
                          "target": merged["nearest_hotspot_id"].astype("int64")})])
        left = surviving(con, pd.concat([
            members.merge(targets, on="cluster_id")[["member_locality_id", "target"]],
            joined[["member_locality_id", "target"]]]))
        synthetic = int(kept["locality_id"].isin(left).sum())
        real = len(left) - synthetic
        rows.append({
            "min_observers": min_obs, "merge_km": km, "min_jaccard": jaccard,
            "joined_locations": len(joined), "clusters": len(clusters),
            "too_few_observers": int((action == "too_few_observers").sum()),
            "mostly_one_observer": int((action == "mostly_one_observer").sum()),
            "too_spread_out": int((action == "too_spread_out").sum()),
            "near_a_hotspot": int(((action.isin(["keep", "merge"]))
                                   & (clusters["nearest_km"] <= km)).sum()),
            "merged": len(merged), "dropped_by_vagrant_filter": len(kept) - synthetic,
            "synthetic": synthetic, "real": real,
            "synthetic_per_real": round(synthetic / max(1, real), 2)})
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("observations", type=Path,
                        help="A state's EBD file, or the observations.parquet the state EDA made")
    parser.add_argument("--out", type=Path, required=True, help="The sweep's --out")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)

    saved = sorted(args.out.glob("clusters_*.parquet"))
    if not saved:
        parser.error(f"no clusters_*.parquet in {args.out}: run the sweep with --clusters")
    con = species_years(args.observations, args.out)

    results = []
    for path in saved:
        setting = path.stem.removeprefix("clusters_")
        size, eps, radius, *reach = setting.split("_")
        hotspot_km, hotspot_name_km, density_pins, cleanup_km = (*reach, *"0000")[:4]
        clusters = con.execute(f"SELECT * FROM read_parquet('{path}')").fetchdf()
        members = con.execute("SELECT * FROM read_parquet("
                              f"'{path.with_name('members' + path.name[8:])}')").fetchdf()
        results += [{"min_cluster_size": int(size), "epsilon_km": float(eps),
                     "max_radius_km": float(radius), "hotspot_km": float(hotspot_km),
                     "hotspot_name_km": float(hotspot_name_km),
                     "hotspot_density_pins": float(density_pins),
                     "cleanup_km": float(cleanup_km), **row}
                    for row in check_clusters(con, clusters, members,
                                              joined_locations(con, args.out, setting),
                                              float(radius))]
        logging.info(f"Checked {path.name}")
    pd.DataFrame(results).to_csv(args.out / "checks.csv", index=False)
    logging.info(f"Wrote {args.out / 'checks.csv'} ({len(results)} settings)")


if __name__ == "__main__":
    main()
