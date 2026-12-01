"""Apply a different speed model to an already-built drive-time graph.

Uses the per-piece build artifacts written by ``build_drive_graph.py`` (road
class, tagged maxspeed, surface cap and length of every road piece), so it
takes minutes instead of re-reading the OSM file. The graph's structure is
unchanged; only edge weights, reversed-graph weights and hotspot offsets are
recomputed.

    python scripts/reweight_drive_graph.py <graph_dir> <model.json> <out_dir>

``model.json`` has the same shape as ``meta.json``'s "model" entry:
{"speeds_kmh": {...}, "maxspeed_factor": 0.8 | {class: factor, "default": f},
"surface_caps_kmh": {...}} - see ``build_drive_graph.default_model()``.
"""

import argparse
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from build_drive_graph import FERRY_WAIT_S, piece_speeds
from numba import njit

# Files copied unchanged from the source graph.
UNCHANGED = ["indptr", "indices", "rev_indptr", "rev_indices", "node_lat", "node_lon",
             "snap_nodes", "snap_cell_start"]


@njit(cache=True)
def _find(indptr, indices, u, v):
    lo, hi = indptr[u], indptr[u + 1]
    while lo < hi:  # rows are sorted by target
        mid = (lo + hi) >> 1
        if indices[mid] < v:
            lo = mid + 1
        else:
            hi = mid
    return lo if lo < indptr[u + 1] and indices[lo] == v else -1


@njit(cache=True)
def _edge_weights(indptr, indices, pu, pv, oneway, t, w):
    """Fastest piece per directed edge, written into ``w`` (all-inf on entry)."""
    for p in range(pu.shape[0]):
        u, v = pu[p], pv[p]
        if u == v:
            continue
        e = _find(indptr, indices, u, v)
        if e >= 0 and t[p] < w[e]:
            w[e] = t[p]
        if oneway[p] == 0:
            e = _find(indptr, indices, v, u)
            if e >= 0 and t[p] < w[e]:
                w[e] = t[p]


def piece_times(artifacts: Path, model: dict) -> np.ndarray:
    """Travel seconds for every road piece under ``model`` (ferries unchanged)."""
    def load(name):
        return np.load(artifacts / f"{name}.npy", mmap_mode="r")

    speed = piece_speeds(load("piece_class"), load("piece_maxspeed"), load("piece_cap"), model)
    t = np.maximum(load("piece_len_m") / (speed / 3.6), 0.01)
    return np.where(load("piece_ferry"), load("piece_t"), t).astype(np.float32)


def reweight(graph_dir: str | Path, model: dict, out_dir: str | Path,
             artifacts_dir: str | Path | None = None) -> dict:
    src = Path(graph_dir)
    art = Path(artifacts_dir) if artifacts_dir else src.with_name(src.name + "-build-artifacts")
    meta = json.loads((src / "meta.json").read_text())

    t = piece_times(art, model)
    indptr = np.load(src / "indptr.npy", mmap_mode="r")
    indices = np.load(src / "indices.npy", mmap_mode="r")
    w = np.full(len(indices), np.inf, np.float32)
    _edge_weights(indptr, indices, np.load(art / "piece_u.npy"), np.load(art / "piece_v.npy"),
                  np.load(art / "piece_oneway.npy"), t, w)
    if not np.isfinite(w).all():
        raise RuntimeError(f"{(~np.isfinite(w)).sum()} edges have no matching piece - "
                           "artifacts don't belong to this graph?")

    hs = dict(np.load(src / "hotspots.npz"))
    hp = np.load(art / "hotspot_pieces.npz")
    if not np.array_equal(hs["locality_id"], hp["locality_id"]):
        raise RuntimeError("hotspot artifacts don't match this graph's hotspots.npz")
    piece_t = t[hp["piece"]]
    hs["tu"] = (hp["frac"] * piece_t).astype(np.float32)
    hs["tv"] = (piece_t - hs["tu"]).clip(min=0).astype(np.float32)

    out = Path(out_dir)
    tmp = out.with_name(out.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    for name in UNCHANGED:
        shutil.copy2(src / f"{name}.npy", tmp / f"{name}.npy")
    np.save(tmp / "weights.npy", w)
    np.save(tmp / "rev_weights.npy", w[np.argsort(indices, kind="stable")])
    np.savez(tmp / "hotspots.npz", **hs)
    meta["model"] = {**model, "ferry_wait_s": FERRY_WAIT_S,
                     "min_component_nodes": meta["model"].get("min_component_nodes")}
    meta["reweighted_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    (tmp / "meta.json").write_text(json.dumps(meta, indent=2))
    if out.exists():
        shutil.rmtree(out)
    tmp.rename(out)
    return meta


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("graph_dir")
    ap.add_argument("model_json")
    ap.add_argument("out_dir")
    ap.add_argument("--artifacts", help="default: <graph_dir>-build-artifacts")
    a = ap.parse_args(argv)
    reweight(a.graph_dir, json.loads(Path(a.model_json).read_text()), a.out_dir, a.artifacts)
    print(f"wrote {a.out_dir}")


if __name__ == "__main__":
    main()
