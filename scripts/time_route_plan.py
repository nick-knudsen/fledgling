"""Time birding along a route on a real graph and database, stage by stage.

    uv run python scripts/time_route_plan.py data/drivegraph data/combined.duckdb \\
        --from 44.476,-73.212 --to 38.907,-77.037 --minutes 60 --date 2026-05-15

Runs the route search twice (the first run includes numba compilation and
cold page cache) and prints each stage's time: the direct drive, the two
aimed searches, the database load and the stop fitting.
"""

import argparse
import time
from datetime import date

import duckdb
import numpy as np

from drive_time import DriveTimeGraph
from route_planner import plan_route


def _point(s: str) -> tuple[float, float]:
    lat, lon = s.split(",")
    return float(lat), float(lon)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("graph_dir")
    ap.add_argument("db")
    ap.add_argument("--from", dest="origin", type=_point, required=True)
    ap.add_argument("--to", dest="dest", type=_point, required=True)
    ap.add_argument("--minutes", type=int, default=60, help="extra drive time budget")
    ap.add_argument("--max-stops", type=int, default=5)
    ap.add_argument("--date", type=date.fromisoformat, default=date(2026, 5, 15))
    args = ap.parse_args()

    graph = DriveTimeGraph(args.graph_dir)
    con = duckdb.connect(args.db, read_only=True)
    rows = con.execute("SELECT locality_id, latitude, longitude FROM hotspots").fetchall()
    ids = np.array([r[0] for r in rows], np.int64)
    t = time.perf_counter()
    access = graph.hotspot_positions(ids, np.array([r[1] for r in rows]),
                                     np.array([r[2] for r in rows]))
    print(f"hotspot positions ({len(ids):,}, once per process): {time.perf_counter() - t:.2f}s")

    for run in (1, 2):
        t0 = time.perf_counter()
        (o_lat, o_lon), (d_lat, d_lon) = args.origin, args.dest
        reach = graph.route_detours(o_lat, o_lon, d_lat, d_lon, args.minutes * 60, access)
        t1 = time.perf_counter()
        if reach is None:
            raise SystemExit("no drive between those points")
        ok = np.isfinite(reach.detour_seconds)
        detours = {int(i): (float(d), float(o)) for i, d, o in
                   zip(ids[ok], reach.detour_seconds[ok], reach.from_origin_seconds[ok],
                       strict=True)}
        t2 = time.perf_counter()
        plan = plan_route(con, [], args.date, args.date, detours, args.minutes * 60,
                          args.max_stops)
        t3 = time.perf_counter()
        print(f"run {run}: direct drive {reach.direct_seconds / 3600:.2f}h, "
              f"{len(detours):,} hotspots within {args.minutes} min of the route, "
              f"{plan.num_candidate_hotspots:,} with targets")
        print(f"  route search  {t1 - t0:6.2f}s")
        print(f"  plan (db load + fitting) {t3 - t2:6.2f}s")
        print(f"  total         {t3 - t0:6.2f}s")
    for s in plan.stops:
        print(f"  {s.locality[:50]:50} +{s.detour_seconds / 60:4.0f} min  "
              f"{s.added_expected:5.2f} targets")
    print(f"expected targets {plan.total_expected:.2f}, "
          f"extra time used {plan.detour_seconds / 60:.0f} of {args.minutes} min")


if __name__ == "__main__":
    main()
