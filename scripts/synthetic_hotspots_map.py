"""Draw a sweep's synthetic hotspots on one interactive map.

Reads the clusters scripts/synthetic_hotspots_sweep.py saved for a setting, decides
each one's outcome the way the pipeline would, and writes a single HTML file to pan
and zoom: real hotspots, synthetic ones coloured by outcome (kept, merged, dropped),
an arrow from each merged one to its real hotspot, and a shape around each one's
member locations. Real hotspots get a shape around themselves and the personal
locations that joined them before clustering. Open the file in a
browser; Leaflet and the OpenStreetMap
background load from the web.

    uv run --group pipeline python scripts/synthetic_hotspots_map.py \\
        ~/fledgling-runs/US-VT/eda/observations.parquet --out ~/fledgling-runs/US-VT/sweep \\
        --setting 10,0.25,1.5 --min-observers 10 --html map.html

To map what the pipeline built rather than a sweep, give the folder its synthetic
hotspots stage wrote and leave out the settings. The clusters are then found again
from the observations, into --out, as the stage doesn't save dropped clusters'
locations; the script stops if they differ from what the pipeline saved:

        ... observations.parquet --out MAP_FOLDER --pipeline BUILD/synthetic --html map.html

Popups name a place only when several observers used the name and it doesn't look
like a person's or a street address. The file does hold the coordinates of personal
locations, so don't publish it. Changes no pipeline default.
"""

import argparse
import json
import logging
import re
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from synthetic_hotspots_checks import joined_locations, species_years, surviving  # noqa: E402
from synthetic_hotspots_sweep import parse_setting, save_clusters  # noqa: E402

import frequency_data_pipeline as fdp  # noqa: E402
import synthetic_hotspots as syn  # noqa: E402

TEMPLATE = Path(__file__).with_name("synthetic_hotspots_map.html")
NAME_MIN_OBSERVERS = 3

_REGION = re.compile(r",?\s*\b(US-[A-Z]{2}\b(?!-)|[A-Z]{2},\s*US\b|(\w+ )?\w+,\s*US$).*$")
_ZIP = re.compile(r",?\s*(\b[A-Z][A-Za-z]\b\.?)?\s*\b\d{5}\b\s*$")
_STREET = (r"(road|rd|street|st|avenue|ave|drive|dr|lane|ln|highway|hwy|route|rte|rt|boulevard|"
           r"blvd|court|ct|circle|cir|place|pl|way|terrace|ter|trail|trl|pike|loop)\b")
_HOUSE_NUMBER = re.compile(rf"^.*?\b\d+[a-z]?(\s*[–-]\s*\d+[a-z]?)?\s+(?=[A-Za-z].*\b{_STREET})",
                           re.IGNORECASE)
# A range is always an address; so is a leading postcode.
_LEADING_NUMBER = re.compile(r"^\s*(\d+\s*[–-]\s*\d+\s+|\d{5},\s*)")
_UNUSABLE = re.compile(r"\d\.\d{3,}|\bprivate\b", re.IGNORECASE)  # coordinates, private land
_PERSONAL = re.compile(r"[’']s?\s+(farm|feeders?|camp|place|land|fields?|woods|pond|barn|garden)\b"
                       rf"|\b(farm|camp)\b(?!.*\b{_STREET})|\b(garden|feeders?|inn|b&b)\b",
                       re.IGNORECASE)


def place_name(name: str | None) -> str | None:
    """A typed location name fit to show, without any house number, or None."""
    text = _ZIP.sub("", _REGION.sub("", syn.clean_name(name)))
    if _PERSONAL.search(text) or _UNUSABLE.search(text):
        return None
    text = _HOUSE_NUMBER.sub("", _LEADING_NUMBER.sub("", text)).strip(" ,.-")
    return text if syn.normalize_name(text) and re.search(r"[A-Za-z]{3}", text) else None


def cluster_names(members: pd.DataFrame) -> dict[int, str]:
    """Each cluster's most used showable name, if enough observers used it."""
    names = {n: place_name(n) for n in members["locality"].unique()}
    votes = members.assign(shown=members["locality"].map(names)).dropna(subset=["shown"])
    votes["key"] = votes["shown"].map(syn.normalize_name)
    votes = votes.explode("observers").groupby(["cluster_id", "key"]).agg(
        n=("observers", "nunique"), shown=("shown", lambda s: s.value_counts().index[0]))
    votes = votes[votes["n"] >= NAME_MIN_OBSERVERS].sort_values("n", ascending=False)
    best = votes.reset_index().drop_duplicates("cluster_id")
    return dict(zip(best["cluster_id"].astype(int), best["shown"], strict=True))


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


def outcomes(con: duckdb.DuckDBPyConnection, clusters: pd.DataFrame, members: pd.DataFrame,
             joined: pd.DataFrame, config: syn.SyntheticConfig) -> tuple[pd.DataFrame, set[int]]:
    """Clusters with jaccard and outcome columns, and the hotspots, real ones and
    clusters, that reach the database."""
    close = clusters[clusters["nearest_km"] <= max(config.overlap_km, config.jaccard_km)]
    jaccard = syn.species_jaccard(con, "SELECT * FROM species_years",
                                  close[["locality_id", "nearest_hotspot_id"]].astype("int64"),
                                  members)
    clusters = clusters.assign(jaccard=clusters["locality_id"].map(jaccard).astype(np.float64))
    clusters["outcome"] = [syn.decide(c, config) for c in clusters.to_dict("records")]
    used = clusters[clusters["outcome"].isin(["keep", "merge"])]
    target = used["locality_id"].where(used["outcome"] == "keep", used["nearest_hotspot_id"])
    folded = members.merge(pd.DataFrame(
        {"cluster_id": used["locality_id"], "target": target.astype("int64")}), on="cluster_id")
    left = surviving(con, pd.concat([folded[["member_locality_id", "target"]],
                                     joined[["member_locality_id", "target"]]]))
    filtered = (clusters["outcome"] == "keep") & ~clusters["locality_id"].isin(left)
    clusters.loc[filtered, "outcome"] = "vagrant_filter"
    return clusters, left


def pin_shape(pins: np.ndarray, lat: float, lon: float) -> dict:
    """A shape around pins, and each one's offset from (lat, lon) in 1e-4 degrees,
    which keeps the file small."""
    return {"hull": convex_hull(np.vstack([pins, [lat, lon]])) if len(pins) else [],
            "pins": np.rint((pins - [lat, lon]) * 1e4).astype(int).tolist()}


def map_data(con: duckdb.DuckDBPyConnection, out: Path, setting: str,
             config: syn.SyntheticConfig) -> dict:
    clusters = con.execute(f"SELECT * FROM read_parquet('{out}/clusters_{setting}.parquet')").df()
    members = con.execute(f"""SELECT m.*, l.latitude, l.longitude, l.locality, l.observers
        FROM read_parquet('{out}/members_{setting}.parquet') m
        JOIN read_parquet('{out}/locations.parquet') l
        ON l.locality_id = m.member_locality_id""").df()
    hotspots = con.execute(f"SELECT * FROM read_parquet('{out}/hotspots.parquet')").df()
    joined = joined_locations(con, out, setting)
    clusters, left = outcomes(con, clusters, members[["cluster_id", "member_locality_id"]],
                              joined, config)
    names = cluster_names(members)
    con.register("_m", members[["cluster_id", "member_locality_id"]])
    species = dict(con.execute("""SELECT cluster_id, COUNT(DISTINCT common_name)
        FROM species_years JOIN _m ON locality_id = member_locality_id
        WHERE locality_type = 'P' GROUP BY 1""").fetchall())
    real_species = dict(con.execute("""SELECT locality_id, COUNT(DISTINCT common_name)
        FROM species_years WHERE locality_type = 'H' GROUP BY 1""").fetchall())

    con.register("_joined", joined)
    at = con.execute(f"""SELECT j.target, l.latitude, l.longitude, l.checklists
        FROM _joined j JOIN read_parquet('{out}/locations.parquet') l
        ON l.locality_id = j.member_locality_id""").df()
    joined_pins = {t: (np.unique(g[["latitude", "longitude"]].to_numpy(np.float64).round(4),
                                 axis=0), len(g), int(g["checklists"].sum()))
                   for t, g in at.groupby("target")}
    real = []
    for h in hotspots.to_dict("records"):
        pts, n, checklists = joined_pins.get(h["locality_id"], (np.empty((0, 2)), 0, 0))
        lat, lon = round(h["latitude"], 5), round(h["longitude"], 5)
        real.append({"name": h["locality"], "at": [lat, lon],
                     "species": real_species.get(h["locality_id"], 0),
                     "in_db": h["locality_id"] in left, "joined": n,
                     "joined_checklists": checklists, **pin_shape(pts, lat, lon)})
    index = {int(i): n for n, i in enumerate(hotspots["locality_id"])}
    pins = {cid: np.unique(g[["latitude", "longitude"]].to_numpy(np.float64).round(4), axis=0)
            for cid, g in members.groupby("cluster_id")}
    synthetic = []
    for c in clusters.to_dict("records"):
        near = None if pd.isna(c["nearest_hotspot_id"]) else index.get(int(c["nearest_hotspot_id"]))
        synthetic.append({
            "name": names.get(int(c["locality_id"])), "at": [round(c["latitude"], 5),
                                                         round(c["longitude"], 5)],
            "outcome": c["outcome"], "near": near,
            "km": None if pd.isna(c["nearest_km"]) else round(c["nearest_km"], 2),
            "jaccard": None if pd.isna(c["jaccard"]) else round(c["jaccard"], 2),
            "observers": int(c["n_observers"]), "checklists": int(c["n_checklists"]),
            "species": species.get(c["locality_id"], 0), "radius": round(c["radius_km"], 2),
            **pin_shape(pins[c["locality_id"]], round(c["latitude"], 5),
                        round(c["longitude"], 5))})
    return {"real": real, "synthetic": synthetic, "config": {
        "min_cluster_size": config.min_cluster_size,
        "epsilon_km": config.cluster_selection_epsilon_km, "max_radius_km": config.max_radius_km,
        "min_observers": config.min_observers, "overlap_rule": config.overlap_rule,
        "overlap_km": config.overlap_km, "min_jaccard": config.merge_min_jaccard,
        "hotspot_km": config.hotspot_km, "hotspot_name_km": config.hotspot_name_km,
        "hotspot_density_pins": config.hotspot_density_pins, "cleanup_km": config.cleanup_km,
        "max_observer_share": config.max_observer_share,
        "solo_observer_share": config.solo_observer_share,
        "home_checklists": config.home_checklists,
        "home_observer_share": config.home_observer_share,
        "home_stationary_share": config.home_stationary_share}}


def rebuild(observations: Path, out: Path, built: Path, setting: str,
            config: syn.SyntheticConfig) -> None:
    """Write to out the files a sweep would, but from the pipeline's source.
    Raises ValueError unless they agree with the members.parquet in built."""
    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    source = f"SELECT * FROM read_parquet('{observations}') WHERE true {fdp.protocol_filter()}"
    for name, query in (("locations", syn.personal_locations_sql(source)),
                        ("hotspots", syn.hotspot_locations_sql(source))):
        con.execute(f"COPY ({query}) TO '{out}/{name}.parquet'")
    save_clusters(out, setting, config.workers, config.min_observers)
    name, _ = parse_setting(setting)
    clusters = con.execute(f"SELECT * FROM read_parquet('{out}/clusters_{name}.parquet')").df()
    kept = pd.DataFrame({"cluster_id": [c["locality_id"] for c in clusters.to_dict("records")
                                        if syn.drop_reason(c, config) is None]}, dtype="int64")
    con.register("_kept", kept)
    differ = con.execute(f"""
        WITH mapped AS (
            SELECT member_locality_id, cluster_id AS target
            FROM read_parquet('{out}/members_{name}.parquet') SEMI JOIN _kept USING (cluster_id)
            UNION ALL
            SELECT member_locality_id, hotspot_id FROM read_parquet('{out}/joined_{name}.parquet')
        ), saved AS (
            SELECT member_locality_id, target_locality_id AS target
            FROM read_parquet('{built}/members.parquet'))
        SELECT (SELECT COUNT(*) FROM (FROM mapped EXCEPT ALL FROM saved))
             + (SELECT COUNT(*) FROM (FROM saved EXCEPT ALL FROM mapped))""").fetchall()[0][0]
    con.close()
    if differ:
        raise ValueError(f"{differ} locations map differently from {built}: was it built from "
                         "these observations with the current code and defaults?")


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("observations", type=Path,
                        help="A state's EBD file, or the observations.parquet the state EDA made")
    parser.add_argument("--out", type=Path, required=True, help="The sweep's --out")
    parser.add_argument("--setting", default="10,0.25,1.5",
                        metavar="SIZE,EPS,RADIUS[,KM,NAME_KM[,PINS[,CLEANUP_KM]]]",
                        help="A setting the sweep saved with --clusters (default %(default)s)")
    parser.add_argument("--pipeline", type=Path, metavar="DIR",
                        help="Map the synthetic hotspots the pipeline saved here, with its "
                             "default settings, instead of a sweep's")
    parser.add_argument("--min-observers", type=int, default=10)
    parser.add_argument("--overlap-rule", choices=syn.OVERLAP_RULES, default="merge")
    parser.add_argument("--overlap-km", type=float, default=1.0)
    parser.add_argument("--min-jaccard", type=float, default=0.5)
    parser.add_argument("--html", type=Path, help="Where to write the map (default: in --out)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)

    if args.pipeline:
        d = syn.SyntheticConfig()
        args.setting = ",".join(f"{v:g}" for v in (
            d.min_cluster_size, d.cluster_selection_epsilon_km, d.max_radius_km, d.hotspot_km,
            d.hotspot_name_km, d.hotspot_density_pins, d.cleanup_km))
        args.min_observers, args.overlap_rule = d.min_observers, d.overlap_rule
    setting, kwargs = parse_setting(args.setting)
    config = syn.SyntheticConfig(
        **kwargs, min_observers=args.min_observers,
        overlap_rule=args.overlap_rule, overlap_km=args.overlap_km,
        merge_min_jaccard=args.min_jaccard)
    if args.pipeline:
        rebuild(args.observations, args.out, args.pipeline, args.setting, config)
    if not (args.out / f"clusters_{setting}.parquet").exists():
        parser.error(f"no clusters_{setting}.parquet in {args.out}: run "
                     f"synthetic_hotspots_sweep.py with --reuse --clusters {args.setting}")
    data = map_data(species_years(args.observations, args.out), args.out, setting, config)
    html = args.html or args.out / f"map_{setting}_{args.min_observers}_{args.overlap_rule}.html"
    payload = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    html.write_text(TEMPLATE.read_text(encoding="utf-8").replace("/*DATA*/null", payload),
                    encoding="utf-8")
    counts = pd.Series([s["outcome"] for s in data["synthetic"]]).value_counts().to_dict()
    logging.info(f"Wrote {html}: {len(data['real'])} real hotspots, synthetic {counts}")


if __name__ == "__main__":
    main()
