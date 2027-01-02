"""How much a speed model's delays (traffic lights, signs, crossings, bends) add to
drive times on a real map.

    uv run --group graph-build python scripts/measure_delays.py <graph_dir> [delays.json]

Needs a graph built with its ``-build-artifacts``. Prints what the delays add to each
road class, then to drives between random places by length. Writes a reweighted copy of
the graph to ``<graph_dir>-delayed``.
"""

import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_drive_graph as B  # noqa: E402
import reweight_drive_graph as R  # noqa: E402

import drive_time  # noqa: E402

DELAYS = {"signal": 8.0, "stop": 6.0, "yield": 2.0, "crossing": 1.0, "curves": 1.0}
STARTS, ENDS, MAX_S = 40, 3000, 4 * 3600.0
MINUTES = [2, 5, 10, 20, 45, 90, 150, 220]


def times(g: drive_time.DriveTimeGraph, source: int) -> np.ndarray:
    dist, ferry = np.zeros(g.n_nodes, np.float32), np.zeros(g.n_nodes, np.uint8)
    drive_time.bounded_dijkstra(g.indptr, g.indices, g.weights, g.edge_ferry, source, MAX_S,
                                dist, ferry)
    return np.where(dist > 0, dist - 1, np.nan)


def main(graph_dir: str, delays: dict) -> None:
    src = Path(graph_dir)
    art = src.with_name(src.name + "-build-artifacts")
    model = json.loads((src / "meta.json").read_text())["model"]
    model.pop("delays", None)
    cls, length = np.load(art / "piece_class.npy"), np.load(art / "piece_len_m.npy")
    found = np.load(art / "piece_controls.npy").sum(0) / 2
    print(f"{len(cls):,} pieces, {length.sum() / 1e3:,.0f} km;",
          ", ".join(f"{n:,.0f} {c}" for c, n in zip(B.CONTROLS, found, strict=True)))
    plain = R.piece_times(art, model)
    parts = {"controls": {k: v for k, v in delays.items() if k != "curves"},
             "bends": {"curves": delays.get("curves", 0)}}
    with_part = {name: R.piece_times(art, {**model, "delays": d}) for name, d in parts.items()}
    for c in B.SPEEDS:
        rows = cls == B.CLASS_ID[c]
        if rows.any():
            print(f"{c:15s} {length[rows].sum() / 1e3:9,.0f} km", *(
                f"{name} +{100 * (t[rows].sum() / plain[rows].sum() - 1):.1f}%"
                for name, t in with_part.items()))

    out = src.with_name(src.name + "-delayed")
    R.reweight(src, {**model, "delays": delays}, out)
    before, after = drive_time.DriveTimeGraph(src), drive_time.DriveTimeGraph(out)
    rng = np.random.default_rng(1)
    drives = []
    for source in rng.choice(before.snap_nodes, STARTS):
        ends = rng.choice(before.snap_nodes, ENDS)
        drives.append(np.c_[times(before, int(source))[ends], times(after, int(source))[ends]])
    t = np.concatenate(drives)
    t = t[~np.isnan(t).any(1)]
    for lo, hi in zip(MINUTES, MINUTES[1:], strict=False):
        rows = (t[:, 0] >= lo * 60) & (t[:, 0] < hi * 60)
        if rows.sum() >= 30:
            added = 100 * (t[rows, 1] / t[rows, 0] - 1)
            low, middle, high = np.percentile(added, [10, 50, 90])
            print(f"{lo:3d}-{hi:<3d} min  {rows.sum():6,} drives  median +{middle:.1f}%"
                  f"  (10th +{low:.1f}%, 90th +{high:.1f}%)")


if __name__ == "__main__":
    main(sys.argv[1], json.loads(Path(sys.argv[2]).read_text()) if len(sys.argv) > 2 else DELAYS)
