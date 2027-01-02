"""Draw a state's synthetic hotspots on one interactive map.

Finds the clusters with the pipeline's own functions and settings, decides each
one's outcome the way the pipeline would, and writes a single HTML file to pan and
zoom: real hotspots, synthetic ones coloured by outcome (kept, dropped), and a shape
around each one's member locations. Real hotspots get a shape around themselves and
the personal locations that joined them. It also logs how many clusters have each
outcome, and how many of the kept ones have a name.

    uv run --group pipeline python scripts/synthetic_hotspots_map.py \\
        ebd_US-VT_relNov-2026.txt --out data/eda/US-VT

- --set min_observers=15 (repeatable) tries another value of any setting in
  synthetic_hotspots.SyntheticConfig, without changing the pipeline's.
- --build DIR/synthetic checks that a pipeline run put every location where the
  map does, and stops if not.

The first run saves the columns it needs as observations.parquet in --out, and later
ones read that instead. Open map.html in a browser; Leaflet and the OpenStreetMap
background load from the web. The file holds the coordinates of personal locations,
so don't publish it.
"""

import argparse
import json
import logging
import sys
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import frequency_data_pipeline as fdp  # noqa: E402
import synthetic_hotspots as syn  # noqa: E402

TEMPLATE = Path(__file__).with_name("synthetic_hotspots_map.html")


def to_parquet(ebd_path: Path, out: Path) -> Path:
    """Convert the EBD file to Parquet once, with the pipeline's filters and columns."""
    parquet = out / "observations.parquet"
    if not parquet.exists() or parquet.stat().st_mtime < ebd_path.stat().st_mtime:
        logging.info(f"Converting {ebd_path.name} to Parquet (once)...")
        duckdb.connect().execute(f"COPY ({fdp.ebd_source_sql(ebd_path)}) TO '{parquet}' "
                                 "(FORMAT parquet, COMPRESSION zstd)")
    return parquet


def parse_setting(text: str) -> tuple[str, object]:
    """"min_observers=15" as the name and value of a SyntheticConfig field."""
    name, _, value = text.partition("=")
    default = asdict(syn.SyntheticConfig()).get(name)
    if default is None:
        raise argparse.ArgumentTypeError(f"no such setting: {name!r}")
    try:
        if isinstance(default, bool):
            return name, {"true": True, "false": False}[value.lower()]
        return name, type(default)(value)
    except (KeyError, ValueError):
        raise argparse.ArgumentTypeError(f"can't read {text!r}") from None


def surviving(con: duckdb.DuckDBPyConnection) -> set[int]:
    """The hotspots, real ones and clusters, that the vagrant filter leaves: those
    with a species seen in more than two different years."""
    return {r[0] for r in con.execute("""
        SELECT DISTINCT target FROM (
            SELECT target, common_name FROM (
                SELECT locality_id AS target, common_name, year FROM species_years
                WHERE locality_type = 'H'
                UNION ALL
                SELECT w.target, s.common_name, s.year
                FROM species_years s JOIN went_to w ON s.locality_id = w.member_locality_id
                WHERE s.locality_type = 'P')
            GROUP BY target, common_name HAVING COUNT(DISTINCT year) > 2)""").fetchall()}


def check_build(con: duckdb.DuckDBPyConnection, build: Path) -> None:
    """Raise ValueError unless a pipeline run's members.parquet agrees with went_to."""
    saved = ("(SELECT member_locality_id, target_locality_id FROM "
             f"read_parquet('{build}/members.parquet'))")
    differ = con.execute(f"""
        SELECT (SELECT COUNT(*) FROM (FROM went_to EXCEPT ALL FROM {saved}))
             + (SELECT COUNT(*) FROM (FROM {saved} EXCEPT ALL FROM went_to))""").fetchall()[0][0]
    if differ:
        raise ValueError(f"{differ} locations map differently from {build}: was it built from "
                         "these observations with the current code and these settings?")


def convex_hull(points: np.ndarray) -> list[list[float]]:
    """The convex hull of (lat, lon) points, in order; fewer than 3 points come back as is."""
    pts = sorted({(float(a), float(b)) for a, b in points})
    if len(pts) < 3:
        return [list(p) for p in pts]

    def half(seq: list[tuple[float, float]]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for p in seq:
            while len(out) >= 2 and ((out[-1][0] - out[-2][0]) * (p[1] - out[-2][1])
                                     - (out[-1][1] - out[-2][1]) * (p[0] - out[-2][0])) <= 0:
                out.pop()
            out.append(p)
        return out[:-1]

    return [list(p) for p in half(pts) + half(pts[::-1])]


def pin_shape(pins: np.ndarray, lat: float, lon: float) -> dict:
    """A shape around pins, and each one's offset from (lat, lon) in 1e-4 degrees,
    which keeps the file small."""
    return {"hull": convex_hull(np.vstack([pins, [lat, lon]])) if len(pins) else [],
            "pins": np.rint((pins - [lat, lon]) * 1e4).astype(int).tolist()}


def map_data(observations: Path, config: syn.SyntheticConfig, build: Path | None = None) -> dict:
    """What the map draws: every real hotspot and every cluster, with its outcome."""
    con = duckdb.connect()
    con.execute("SET memory_limit = '4GB'")
    source = f"SELECT * FROM read_parquet('{observations}') WHERE true {fdp.protocol_filter()}"
    syn.collect_personal(con, source)
    hotspots = con.execute(f"SELECT * FROM ({syn.hotspot_locations_sql(source)}) "
                           "ORDER BY locality_id").df()
    clusters, _, _ = syn.find_clusters(con, config, hotspots)
    clusters = syn.nearest_hotspots(clusters, hotspots)
    clusters["outcome"] = [syn.decide(c, config) for c in clusters.to_dict("records")]

    # Where each personal location went: a kept cluster or a real hotspot.
    con.register("_clusters", clusters[["locality_id", "outcome"]])
    con.execute("""CREATE TABLE went_to AS
        SELECT member_locality_id, cluster_id AS target FROM cluster_members
        JOIN _clusters ON locality_id = cluster_id WHERE outcome = 'keep'
        UNION ALL SELECT member_locality_id, hotspot_id FROM joined_locations""")
    if build:
        check_build(con, build)
    con.execute(f"""CREATE TABLE species_years AS SELECT DISTINCT locality_type, locality_id,
        common_name, YEAR(observation_date) AS year FROM ({source})
        WHERE true {fdp.exotic_filter(("X",))}""")
    in_db = surviving(con)
    clusters.loc[(clusters["outcome"] == "keep") & ~clusters["locality_id"].isin(in_db),
                 "outcome"] = "vagrant_filter"

    def pins_of(table: str, target: str) -> dict:
        pins = con.execute(f"""SELECT {target} AS target, latitude, longitude, checklists
            FROM {table} JOIN personal ON locality_id = member_locality_id""").df()
        return {target: group for target, group in pins.groupby("target")}

    def spots(pins: pd.DataFrame) -> np.ndarray:
        return np.unique(pins[["latitude", "longitude"]].to_numpy(np.float64).round(4), axis=0)

    joined = pins_of("joined_locations", "hotspot_id")
    members = pins_of("cluster_members", "cluster_id")
    none = pd.DataFrame({"latitude": [], "longitude": [], "checklists": []})
    species = dict(con.execute("""
        SELECT locality_id, COUNT(DISTINCT common_name) FROM species_years
        WHERE locality_type = 'H' GROUP BY 1 UNION ALL
        SELECT cluster_id, COUNT(DISTINCT common_name) FROM species_years
        JOIN cluster_members ON locality_id = member_locality_id
        WHERE locality_type = 'P' GROUP BY 1""").fetchall())
    con.close()

    real = []
    for h in hotspots.to_dict("records"):
        pins = joined.get(h["locality_id"], none)
        lat, lon = round(h["latitude"], 5), round(h["longitude"], 5)
        real.append({"name": h["locality"], "at": [lat, lon],
                     "species": species.get(h["locality_id"], 0),
                     "in_db": h["locality_id"] in in_db, "joined": len(pins),
                     "joined_checklists": int(pins["checklists"].sum()),
                     **pin_shape(spots(pins), lat, lon)})
    index = {int(i): n for n, i in enumerate(hotspots["locality_id"])}
    synthetic = []
    for c in clusters.to_dict("records"):
        lat, lon = round(c["latitude"], 5), round(c["longitude"], 5)
        alone = pd.isna(c["nearest_hotspot_id"])
        synthetic.append({
            "name": None if pd.isna(c["typed_name"]) else c["typed_name"],
            "at": [lat, lon], "outcome": c["outcome"],
            "near": None if alone else index[int(c["nearest_hotspot_id"])],
            "km": None if alone else round(c["nearest_km"], 2),
            "observers": int(c["n_observers"]), "checklists": int(c["n_checklists"]),
            "species": species.get(c["locality_id"], 0), "radius": round(c["radius_km"], 2),
            **pin_shape(spots(members[c["locality_id"]]), lat, lon)})
    return {"real": real, "synthetic": synthetic, "config": asdict(config)}


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("observations", type=Path,
                        help="A state's EBD file (.txt or .txt.gz), or the observations.parquet "
                             "an earlier run made from it")
    parser.add_argument("--out", type=Path, required=True, help="Folder for map.html")
    parser.add_argument("--set", type=parse_setting, action="append", default=[],
                        metavar="NAME=VALUE", help="Change a SyntheticConfig setting (repeatable)")
    parser.add_argument("--build", type=Path, metavar="DIR",
                        help="Check against the synthetic/ folder of a pipeline run")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)

    args.out.mkdir(parents=True, exist_ok=True)
    observations = (args.observations if args.observations.suffix == ".parquet"
                    else to_parquet(args.observations, args.out))
    data = map_data(observations, replace(syn.SyntheticConfig(), **dict(args.set)), args.build)
    html = args.out / "map.html"
    payload = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    html.write_text(TEMPLATE.read_text(encoding="utf-8").replace("/*DATA*/null", payload),
                    encoding="utf-8")
    outcomes = Counter(s["outcome"] for s in data["synthetic"])
    named = sum(s["outcome"] == "keep" and s["name"] is not None for s in data["synthetic"])
    logging.info(f"Clusters by outcome: {dict(outcomes)}; {named} of the kept ones have a name")
    logging.info(f"Wrote {html}, with {len(data['real'])} real hotspots")


if __name__ == "__main__":
    main()
