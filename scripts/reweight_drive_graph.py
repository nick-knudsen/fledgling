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
from build_drive_graph import (
    CLASS_ID,
    FERRY_WAIT_S,
    default_model,
    directed_edges,
    piece_delays,
    piece_speeds,
)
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

    country, countries = None, None
    if (artifacts / "piece_country.npy").exists():
        country = load("piece_country")
        countries = json.loads((artifacts / "meta.json").read_text()).get("countries")
    if model.get("country_groups") and not countries:
        raise RuntimeError("model has country groups but the graph was built without "
                           "countries (build_drive_graph.py --countries)")
    speed = piece_speeds(load("piece_class"), load("piece_maxspeed"), load("piece_cap"), model,
                         country, countries)
    t = np.maximum(load("piece_len_m") / (speed / 3.6), 0.01)
    if model.get("delays"):
        if not (artifacts / "piece_controls.npy").exists():
            raise RuntimeError("the model has delays, but this graph was built before the "
                               "builder recorded traffic lights, signs and bends")
        t = t + piece_delays(speed, load("piece_len_m"), load("piece_controls"),
                             load("piece_curves"), model)
    ferry = load("piece_ferry")
    if not (artifacts / "piece_ferry_s.npy").exists():
        return np.where(ferry, load("piece_t"), t).astype(np.float32)  # older builds
    # Ferries: the tagged crossing time if any, else length at the model's
    # ferry speed (``piece_speeds`` gives it for ferry classes). The wait is
    # added per edge, on boarding (``directed_edges``).
    tagged = load("piece_ferry_s")
    crossing = np.where(tagged >= 0, tagged, t)
    return np.where(ferry, crossing, t).astype(np.float32)


def reweight(graph_dir: str | Path, model: dict, out_dir: str | Path,
             artifacts_dir: str | Path | None = None) -> dict:
    src = Path(graph_dir)
    art = Path(artifacts_dir) if artifacts_dir else src.with_name(src.name + "-build-artifacts")
    meta = json.loads((src / "meta.json").read_text())

    t = t_pieces = piece_times(art, model)
    indptr = np.load(src / "indptr.npy", mmap_mode="r")
    indices = np.load(src / "indices.npy", mmap_mode="r")
    w = np.full(len(indices), np.inf, np.float32)
    pu, pv = np.load(art / "piece_u.npy"), np.load(art / "piece_v.npy")
    oneway = np.load(art / "piece_oneway.npy")
    if (art / "node_landing.npy").exists():
        # Current builds: same edge layout as the build (landings, waits on boarding).
        foot = np.load(art / "piece_class.npy") == CLASS_ID["foot_ferry"]
        ferry = np.load(art / "piece_ferry.npy").astype(bool)
        pu, pv, t, _ = directed_edges(pu, pv, t, oneway, ferry, foot,
                                      np.load(art / "node_landing.npy"))
        oneway = np.ones(len(pu), oneway.dtype)
    if (art / "walk_links.npz").exists():
        # Walking links to ferry terminals aren't road pieces: their times stay.
        links = np.load(art / "walk_links.npz")
        pu = np.concatenate([pu, links["u"]])
        pv = np.concatenate([pv, links["v"]])
        t = np.concatenate([t, links["t"]])
        oneway = np.concatenate([oneway, np.ones(len(links["u"]), oneway.dtype)])
    _edge_weights(indptr, indices, pu, pv, oneway, t, w)
    if not np.isfinite(w).all():
        raise RuntimeError(f"{(~np.isfinite(w)).sum()} edges have no matching piece - "
                           "artifacts don't belong to this graph?")

    hs = dict(np.load(src / "hotspots.npz"))
    hp = np.load(art / "hotspot_pieces.npz")
    if not np.array_equal(hs["locality_id"], hp["locality_id"]):
        raise RuntimeError("hotspot artifacts don't match this graph's hotspots.npz")
    road = hp["piece"] >= 0  # older graphs: always
    piece_t = np.where(road, t_pieces[np.where(road, hp["piece"], 0)], 0)
    hs["tu"] = (hp["frac"] * piece_t).astype(np.float32)
    hs["tv"] = (piece_t - hs["tu"]).clip(min=0).astype(np.float32)

    out = Path(out_dir)
    tmp = out.with_name(out.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    for name in UNCHANGED + ["edge_ferry", "rev_edge_ferry", "landmass"]:
        if (src / f"{name}.npy").exists():  # edge_ferry, rev_edge_ferry, landmass: newer graphs
            shutil.copy2(src / f"{name}.npy", tmp / f"{name}.npy")
    np.save(tmp / "weights.npy", w)
    np.save(tmp / "rev_weights.npy", w[np.argsort(indices, kind="stable")])
    np.savez(tmp / "hotspots.npz", **hs)
    meta["model"] = {**model, "ferry_wait_s": FERRY_WAIT_S,
                     # applied at build time, to the recorded crossing times
                     "ferry_min_kmh": meta["model"].get("ferry_min_kmh"),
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
    # A model file may give only some keys (e.g. just country groups).
    model = {**default_model(), **json.loads(Path(a.model_json).read_text())}
    reweight(a.graph_dir, model, a.out_dir, a.artifacts)
    print(f"wrote {a.out_dir}")
    import prepare_shortcuts  # the old ones are for the old weights

    prepare_shortcuts.prepare(a.out_dir)


if __name__ == "__main__":
    main()
