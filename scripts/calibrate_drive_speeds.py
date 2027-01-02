"""Calibrate the drive-time speed model against Google Maps traffic-free times.

Two steps, both against a graph built with its ``-build-artifacts`` directory:

    # 1. Sample origin -> hotspot routes and fetch Google's traffic-free time
    #    (Routes API computeRoutes; needs GOOGLE_MAPS_API_KEY). Only hotspot and
    #    road coordinates are sent. Keep the output local - it holds Google data.
    python scripts/calibrate_drive_speeds.py sample <graph_dir> <pairs.json> --n 200 \
        [--country NZ ...]

    # 2. Fit the speed model to those routes and print a model.json to stdout
    #    (apply it with reweight_drive_graph.py, or copy it into the
    #    SPEEDS / MAXSPEED_FACTOR defaults in build_drive_graph.py).
    python scripts/calibrate_drive_speeds.py fit <graph_dir> <pairs.json> > model.json

    # Or fit one country group of a per-country model (see build_drive_graph.py)
    # and print just that group's overrides, to merge into the model's "groups".
    python scripts/calibrate_drive_speeds.py fit <graph_dir> <pairs.json> --group nz

The fit is linear in inverse speed: each route's time is a sum over its road
pieces of length / (posted limit x factor) or length / default speed. Road
classes are tied into four groups because minor roads make up little of the
sampled driving time and fit unstably on their own. A quarter of the routes
are held out to check the fit generalises; routes off by more than 2x
(usually Google placing the hotspot on a different road) are ignored.
"""

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

import numpy as np
from numba import njit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_drive_graph as B  # noqa: E402
import reweight_drive_graph as R  # noqa: E402

import drive_time  # noqa: E402

LIMITS_MIN = [20, 45, 90, 150, 240]
# Tagged-maxspeed factor groups and untagged default-speed groups.
MINOR = ["motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link",
         "unclassified", "residential", "living_street", "service"]
FACTOR_GROUPS = {"motorway": ["motorway"], "trunk": ["trunk"],
                 "major": ["primary", "secondary", "tertiary"], "minor": MINOR}
SPEED_GROUPS = {"motorway_trunk": ["motorway", "trunk"],
                "major": ["primary", "secondary", "tertiary"], "minor": MINOR}


# --- sampling ---------------------------------------------------------------

def google_route_s(key: str, o, d) -> float | None:
    body = {"origin": {"location": {"latLng": {"latitude": o[0], "longitude": o[1]}}},
            "destination": {"location": {"latLng": {"latitude": d[0], "longitude": d[1]}}},
            "travelMode": "DRIVE", "routingPreference": "TRAFFIC_UNAWARE"}
    req = urllib.request.Request(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Goog-Api-Key": key,
                 "X-Goog-FieldMask": "routes.duration"})
    routes = json.load(urllib.request.urlopen(req, timeout=30)).get("routes")
    return float(routes[0]["duration"].rstrip("s")) if routes else None


def sample(graph_dir: Path, db: Path, out: Path, n: int, seed: int,
           countries: list[str]) -> None:
    """``countries``: ISO 3166-1 alpha-2 codes or eBird country names."""
    import duckdb

    key = os.environ["GOOGLE_MAPS_API_KEY"]
    g = drive_time.DriveTimeGraph(graph_dir)
    con = duckdb.connect(str(db), read_only=True)
    rows = con.execute(
        "select locality_id, latitude, longitude, coalesce(total_checklists, 0) from hotspots "
        f"where country in ({', '.join('?' * len(countries))}) "
        f"or split_part(state_code, '-', 1) in ({', '.join('?' * len(countries))})",
        countries + countries).fetchall()
    ids, lats, lons, cnt = (np.array(c) for c in zip(*rows, strict=True))
    lats, lons = lats.astype(float), lons.astype(float)
    access = g.hotspot_positions(ids, lats, lons)
    # Only roadside hotspots: off-road and ferry access would muddy the speed fit.
    roadside = (access.u >= 0) & (access.road_m < 1000)
    cand = np.flatnonzero(roadside)
    w = cnt[cand].astype(float) + 1
    rng = np.random.default_rng(seed)
    pairs: list[dict] = []
    while len(pairs) < n:
        # Alternate checklist-weighted origins (where people search) and uniform ones.
        i = rng.choice(cand, p=w / w.sum()) if len(pairs) % 2 == 0 else rng.choice(cand)
        node, _ = g.snap(lats[i:i + 1], lons[i:i + 1], 10_000)
        if node[0] < 0:
            continue
        o = (float(g.node_lat[node[0]]), float(g.node_lon[node[0]]))
        limit = LIMITS_MIN[len(pairs) // 2 % len(LIMITS_MIN)]
        reach = g.reachable(o[0], o[1], limit * 60, access)
        if reach is None:
            continue
        t = reach.seconds
        sel = np.flatnonzero((t >= 0.6 * limit * 60) & (t <= limit * 60) & roadside
                            & ~reach.by_ferry)
        if len(sel) == 0:
            continue
        j = int(rng.choice(sel))
        pairs.append({"origin": o, "dest": (float(lats[j]), float(lons[j])),
                      "dest_id": int(ids[j]), "limit": limit, "ours_s": float(t[j])})
    for p in pairs:
        for attempt in range(3):
            try:
                p["google_s"] = google_route_s(key, p["origin"], p["dest"])
                break
            except OSError as e:
                print("retry:", e, file=sys.stderr)
                time.sleep(2 * (attempt + 1))
    out.write_text(json.dumps(pairs, indent=1))
    got = sum(p.get("google_s") is not None for p in pairs)
    print(f"wrote {out}: {got}/{len(pairs)} routes with a Google time", file=sys.stderr)


# --- fitting ----------------------------------------------------------------

@njit(cache=True)
def _heap_push(keys, vals, size, key, val):
    if size == keys.shape[0]:
        new_keys = np.empty(size * 2, keys.dtype)
        new_vals = np.empty(size * 2, vals.dtype)
        new_keys[:size] = keys
        new_vals[:size] = vals
        keys, vals = new_keys, new_vals
    i = size
    keys[i] = key
    vals[i] = val
    while i > 0:
        parent = (i - 1) >> 1
        if keys[parent] <= keys[i]:
            break
        keys[parent], keys[i] = keys[i], keys[parent]
        vals[parent], vals[i] = vals[i], vals[parent]
        i = parent
    return keys, vals, size + 1


@njit(cache=True)
def _heap_pop(keys, vals, size):
    key, val = keys[0], vals[0]
    size -= 1
    keys[0] = keys[size]
    vals[0] = vals[size]
    i = 0
    while True:
        left = 2 * i + 1
        if left >= size:
            break
        child = left
        if left + 1 < size and keys[left + 1] < keys[left]:
            child = left + 1
        if keys[i] <= keys[child]:
            break
        keys[child], keys[i] = keys[i], keys[child]
        vals[child], vals[i] = vals[i], vals[child]
        i = child
    return key, val, size


@njit(cache=True)
def _dijkstra_pred(indptr, indices, weights, source, limit, dist, pred, touched):
    keys = np.empty(1024, np.float32)
    vals = np.empty(1024, np.int32)
    size = 0
    dist[source] = 0.0
    pred[source] = -1
    touched[0] = source
    n_touched = 1
    keys, vals, size = _heap_push(keys, vals, size, np.float32(0.0), np.int32(source))
    while size > 0:
        d, u, size = _heap_pop(keys, vals, size)
        if d > dist[u]:
            continue
        for e in range(indptr[u], indptr[u + 1]):
            v = indices[e]
            nd = d + weights[e]
            if nd <= limit and nd < dist[v]:
                if dist[v] == np.inf:
                    if n_touched == touched.shape[0]:
                        grown = np.empty(n_touched * 2, touched.dtype)
                        grown[:n_touched] = touched
                        touched = grown
                    touched[n_touched] = v
                    n_touched += 1
                dist[v] = nd
                pred[v] = u
                keys, vals, size = _heap_push(keys, vals, size, nd, v)
    return touched, n_touched


def _group_index(groups: dict[str, list[str]]) -> np.ndarray:
    gi = np.full(len(B.CLASSES), -1)
    for i, cs in enumerate(groups.values()):
        for c in cs:
            gi[B.CLASS_ID[c]] = i
    gi[B.CLASS_ID["service_slow"]] = gi[B.CLASS_ID["service"]]
    return gi


def route_features(graph_dir: Path, art: Path, pairs: list[dict], model: dict,
                   fit_model: dict | None = None):
    """Our time for each route under ``model``, and its design row: seconds
    contributed per unit of each factor-group 1/factor, per unit of each
    speed-group multiplier on 1/default-speed, and a fixed part (surface-capped
    pieces and ferries). Rows are computed under ``fit_model`` (default
    ``model``) - for a country group, the group's model, assuming the sampled
    routes stay within the group's countries."""
    fit_model = fit_model or model
    g = drive_time.DriveTimeGraph(graph_dir)
    n = g.n_nodes
    t = R.piece_times(art, model)
    pu = np.load(art / "piece_u.npy").astype(np.int64)
    pv = np.load(art / "piece_v.npy").astype(np.int64)
    two = np.load(art / "piece_oneway.npy") == 0
    pid = np.arange(len(pu))
    edge_key = np.concatenate([pu * n + pv, pv[two] * n + pu[two]])
    edge_piece = np.concatenate([pid, pid[two]])
    order = np.lexsort((t[edge_piece], edge_key))  # fastest piece first per edge
    edge_key, edge_piece = edge_key[order], edge_piece[order]
    del pu, pv, two, pid, order

    def load(name):
        return np.load(art / f"{name}.npy", mmap_mode="r")

    names = ("piece_class", "piece_maxspeed", "piece_cap", "piece_len_m", "piece_ferry")
    cls, ms, cap, length, ferry = (load(x) for x in names)
    fg, sg = _group_index(FACTOR_GROUPS), _group_index(SPEED_GROUPS)
    default_speed = np.array([fit_model["speeds_kmh"].get("service" if c == "service_slow"
                                                          else c, 1.0) for c in B.CLASSES])
    hp = np.load(art / "hotspot_pieces.npz")
    hs = np.load(graph_dir / "hotspots.npz")
    hp_index = {int(x): i for i, x in enumerate(hp["locality_id"])}
    dist = np.full(n, np.inf, np.float32)
    pred = np.full(n, -1, np.int32)
    touched = np.empty(1 << 20, np.int32)
    rows, ours = [], []
    for p in pairs:
        node, _ = g.snap(np.array([p["origin"][0]]), np.array([p["origin"][1]]), 10_000)
        k = hp_index[p["dest_id"]]
        u, v = int(hs["u"][k]), int(hs["v"][k])
        limit = np.float32(3 * max(p["google_s"], p["ours_s"]))
        touched, nt = _dijkstra_pred(g.indptr, g.indices, g.weights, int(node[0]), limit,
                                     dist, pred, touched)
        via_u = dist[u] + hs["tu"][k]
        via_v = dist[v] + hs["tv"][k] if (hs["bwd"][k] or hs["tv"][k] < 1.0) else np.inf
        frac = float(hp["frac"][k])
        end, end_frac = (u, frac) if via_u <= via_v else (v, 1 - frac)
        ours.append(float(min(via_u, via_v)))
        chain = [end]
        while pred[chain[-1]] >= 0:
            chain.append(int(pred[chain[-1]]))
        chain_a = np.array(chain[::-1], np.int64)
        dist[touched[:nt]] = np.inf
        keys = chain_a[:-1] * n + chain_a[1:]
        path = np.concatenate([edge_piece[np.searchsorted(edge_key, keys)], [hp["piece"][k]]])
        share = np.concatenate([np.ones(len(path) - 1), [end_frac]])

        row = np.zeros(len(FACTOR_GROUPS) + len(SPEED_GROUPS) + 1)
        speeds = B.piece_speeds(cls[path], ms[path], cap[path], fit_model)
        if fit_model.get("delays"):
            delays = B.piece_delays(speeds, length[path], load("piece_controls")[path],
                                    load("piece_curves")[path], fit_model)
        for q, piece in enumerate(path):
            c = int(cls[piece])
            if ferry[piece]:
                row[-1] += t[piece] * share[q]
                continue
            sec_at_1kmh = float(length[piece]) * share[q] * 3.6
            if fit_model.get("delays"):
                row[-1] += float(delays[q]) * share[q]
            if c == B.CLASS_ID["service_slow"]:
                sec_at_1kmh *= 2
            if cap[piece] > 0 and speeds[q] >= cap[piece] - 1e-6:
                row[-1] += sec_at_1kmh / float(cap[piece])
            elif ms[piece] > 0:
                row[fg[c]] += sec_at_1kmh / float(ms[piece])
            else:
                row[len(FACTOR_GROUPS) + sg[c]] += sec_at_1kmh / default_speed[c]
        rows.append(row)
    return np.array(rows), np.array(ours)


def fit_params(X: np.ndarray, google: np.ndarray, mask: np.ndarray,
               ridge: float = 2.0) -> np.ndarray:
    """Bounded least squares on relative error, ridged toward the current model."""
    from scipy.optimize import lsq_linear

    nf = len(FACTOR_GROUPS)
    theta0 = np.concatenate([np.full(nf, 1 / 0.8), np.ones(len(SPEED_GROUPS))])
    lo = np.concatenate([np.full(nf, 1 / 1.15), np.full(len(SPEED_GROUPS), 1 / 1.8)])
    hi = np.concatenate([np.full(nf, 1 / 0.7), np.full(len(SPEED_GROUPS), 1 / 0.5)])
    A = X[:, :-1] / google[:, None]
    b = (google - X[:, -1]) / google
    reg = np.sqrt(ridge) * np.diag(1 / theta0)
    res = lsq_linear(np.vstack([A[mask], reg]), np.concatenate([b[mask], reg @ theta0]),
                     bounds=(lo, hi))
    return res.x


def model_from(theta: np.ndarray, base: dict) -> dict:
    """Factor groups get 1/theta; speed groups scale ``base`` default speeds."""
    m = json.loads(json.dumps(base))
    nf = len(FACTOR_GROUPS)
    factors = {"default": round(1 / theta[list(FACTOR_GROUPS).index("minor")], 2)}
    for i, (name, cs) in enumerate(FACTOR_GROUPS.items()):
        if name != "minor":
            factors.update({c: round(1 / theta[i], 2) for c in cs})
    m["maxspeed_factor"] = factors
    for i, cs in enumerate(SPEED_GROUPS.values()):
        for c in cs:
            m["speeds_kmh"][c] = round(base["speeds_kmh"][c] / theta[nf + i])
    return m


def _report(label: str, ours: np.ndarray, google: np.ndarray) -> None:
    r = ours / google
    print(f"{label:24s} n={len(r):3d}  ours/google median {np.median(r):.3f}  "
          f"mean |err| {np.mean(np.abs(r - 1)) * 100:4.1f}%", file=sys.stderr)


def fit(graph_dir: Path, pairs_path: Path, seed: int, group: str | None = None) -> dict:
    art = graph_dir.with_name(graph_dir.name + "-build-artifacts")
    meta = json.loads((graph_dir / "meta.json").read_text())
    model = meta["model"]
    if group is not None and group not in model.get("groups", {}):
        raise SystemExit(f"group {group!r} isn't in the graph's model")
    base = B.group_model(model, group) if group else {
        k: model[k] for k in ("speeds_kmh", "maxspeed_factor", "surface_caps_kmh", "delays")
        if k in model}
    pairs = [p for p in json.loads(pairs_path.read_text()) if p.get("google_s")]
    google = np.array([p["google_s"] for p in pairs])
    X, ours = route_features(graph_dir, art, pairs, model, base)
    hold = np.zeros(len(pairs), bool)
    hold[np.random.default_rng(seed).choice(len(pairs), len(pairs) // 4, replace=False)] = True
    inlier = np.abs(np.log(ours / google)) < np.log(2)
    theta = fit_params(X, google, ~hold & inlier)
    # Predicted times on the current paths (paths shift a little under the new
    # model; reweight and re-run to check exactly).
    pred = X[:, :-1] @ theta + X[:, -1]
    limit = np.array([p["limit"] for p in pairs])
    print(f"{(~inlier).sum()} routes off by >2x ignored", file=sys.stderr)
    for label, m in [("fit set", ~hold & inlier), ("holdout", hold & inlier)]:
        _report(f"{label}, before", ours[m], google[m])
        _report(f"{label}, after", pred[m], google[m])
    for lim in sorted(set(limit)):
        m = (limit == lim) & inlier
        _report(f"after, {lim} min trips", pred[m], google[m])
    fitted = model_from(theta, base)
    if group:
        return {"groups": {group: {k: fitted[k] for k in ("speeds_kmh", "maxspeed_factor")}}}
    return fitted


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample")
    s.add_argument("graph_dir", type=Path)
    s.add_argument("pairs_json", type=Path)
    s.add_argument("--db", type=Path, default=Path("data/combined.duckdb"))
    s.add_argument("--n", type=int, default=200)
    s.add_argument("--seed", type=int, default=2026)
    s.add_argument("--country", action="append", dest="countries",
                   help="ISO code or eBird name of a country to sample (repeatable; "
                        "default: US, CA, MX)")
    f = sub.add_parser("fit")
    f.add_argument("graph_dir", type=Path)
    f.add_argument("pairs_json", type=Path)
    f.add_argument("--seed", type=int, default=1)
    f.add_argument("--group", help="fit only this country group of the graph's model")
    a = ap.parse_args(argv)
    if a.cmd == "sample":
        sample(a.graph_dir, a.db, a.pairs_json, a.n, a.seed,
               a.countries or ["US", "CA", "MX"])
    else:
        print(json.dumps(fit(a.graph_dir, a.pairs_json, a.seed, a.group), indent=1))


if __name__ == "__main__":
    main()
