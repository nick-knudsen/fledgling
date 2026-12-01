"""Build the drive-time road graph from an OSM extract.

Input is a roads-only ``.osm.pbf`` with node locations embedded in the ways,
produced by osmium-tool (see ``docs/drive-time-graph.md``)::

    osmium tags-filter -o roads.osm.pbf region.osm.pbf w/highway w/route=ferry
    osmium add-locations-to-ways -i sparse_file_array,nodes.idx \\
        -o roads-loc.osm.pbf roads.osm.pbf

Then::

    uv run --group graph-build python scripts/build_drive_graph.py \\
        roads-loc.osm.pbf data/combined.duckdb data/drivegraph

Two streaming passes over the ways keep memory bounded for continent-sized
extracts: pass 1 marks which OSM nodes are intersections (bitmaps indexed by
node id), pass 2 cuts each way into intersection-to-intersection edges and
snaps hotspots onto the nearest road position along the way.
"""

import argparse
import json
import math
import re
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import numpy as np
import osmium
from numba import njit
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

# --- Routing model ----------------------------------------------------------
# Speed model, calibrated against Google Maps traffic-free driving times on 200
# sampled North American routes (scripts/calibrate_drive_speeds.py).
# Default speeds (km/h) by highway class, used when a way has no maxspeed tag.
SPEEDS = {
    "motorway": 90, "motorway_link": 65, "trunk": 85, "trunk_link": 58,
    "primary": 86, "primary_link": 44, "secondary": 73, "secondary_link": 36,
    "tertiary": 53, "tertiary_link": 29, "unclassified": 36, "residential": 36,
    "living_street": 14, "service": 22,
}
# Tagged posted limits are scaled down to typical average speeds, per class.
_MINOR_FACTOR = 0.73
MAXSPEED_FACTOR: dict[str, float] = {
    "motorway": 0.97, "trunk": 0.93, "primary": 0.87, "secondary": 0.87, "tertiary": 0.87,
    "default": _MINOR_FACTOR,  # links, local streets, service roads
}
# Speed caps (km/h) by surface, roughly OSRM car.lua's surface_speeds.
SURFACE_CAPS = {
    "gravel": 40, "fine_gravel": 40, "compacted": 40, "pebblestone": 40,
    "unpaved": 30, "dirt": 30, "earth": 30, "ground": 30,
    "grass": 10, "mud": 10, "sand": 15,
}
BAD_ACCESS = {"no", "private", "agricultural", "forestry", "delivery"}
# Per-piece road class ids recorded in the build artifacts (index into this
# list). "service_slow" = parking aisles/driveways (half the service speed).
CLASSES = [*SPEEDS, "service_slow", "ferry"]
CLASS_ID = {c: i for i, c in enumerate(CLASSES)}
FERRY_DEFAULT_KMH = 5.0
# Ferries have schedules we don't model; add a fixed boarding/wait time per
# crossing so a ferry doesn't look like a bridge.
FERRY_WAIT_S = 20 * 60
# Strongly connected road components smaller than this are excluded from
# snapping (private estates, mis-tagged fragments, unconnected islands).
MIN_COMPONENT_NODES = 200
# Hotspots further than this from any road keep no precomputed position.
MAX_HOTSPOT_SNAP_M = 5_000.0
SNAP_CELL_DEG = 0.05
EARTH_RADIUS_M = 6_371_000.0
BATCH_WAYS = 200_000


def parse_maxspeed(v: str | None) -> float | None:
    if not v:
        return None
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(mph)?", v)
    if not m:
        return None
    s = float(m.group(1))
    return s * 1.609344 if m.group(2) else s


def parse_duration_s(v: str | None) -> float | None:
    if not v:
        return None
    parts = v.strip().split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 1:
        return nums[0] * 60
    if len(nums) == 2:
        return nums[0] * 3600 + nums[1] * 60
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def default_model() -> dict:
    return {"speeds_kmh": dict(SPEEDS), "maxspeed_factor": dict(MAXSPEED_FACTOR),
            "surface_caps_kmh": dict(SURFACE_CAPS)}


def _model_tables(model: dict) -> tuple[np.ndarray, np.ndarray]:
    """Per-class-id (default speed, maxspeed factor). ``maxspeed_factor`` is a
    number or a {class: factor} dict with an optional "default" entry."""
    speeds = model["speeds_kmh"]
    f = model["maxspeed_factor"]
    default = np.ones(len(CLASSES))
    factor = np.ones(len(CLASSES))
    for i, c in enumerate(CLASSES):
        base = "service" if c == "service_slow" else c
        default[i] = speeds.get(base, 1.0)
        factor[i] = f.get(base, f.get("default", 1.0)) if isinstance(f, dict) else f
    return default, factor


def _speed(cls: int, maxspeed: float, cap: float, tables) -> float:
    default, factor = tables
    v = maxspeed * factor[cls] if maxspeed > 0 else default[cls]
    if cls == CLASS_ID["service_slow"]:
        v *= 0.5
    if cap > 0:
        v = min(v, cap)
    return max(float(v), 1.0)


def piece_speeds(cls: np.ndarray, maxspeed: np.ndarray, cap: np.ndarray, model: dict) -> np.ndarray:
    """Vectorised ``_speed``: km/h for each road piece from its class id, tagged
    maxspeed (0 if none) and surface cap (0 if none). Used to reweight a built
    graph under a different speed model."""
    default, factor = _model_tables(model)
    v = np.where(maxspeed > 0, maxspeed * factor[cls], default[cls])
    v = np.where(cls == CLASS_ID["service_slow"], v * 0.5, v)
    v = np.where(cap > 0, np.minimum(v, cap), v)
    return np.maximum(v, 1.0)


def classify(tags) -> tuple[float, int, float, int, float, float] | None:
    """(speed km/h, oneway -1/0/1, ferry duration s or -1 if not a ferry/no tag,
    class id, tagged maxspeed km/h or 0, surface cap km/h or 0) or None."""
    access = tags.get("motor_vehicle") or tags.get("motorcar") or tags.get("access")
    if access in BAD_ACCESS:
        return None
    if tags.get("route") == "ferry":
        if tags.get("motor_vehicle") == "no" or tags.get("motorcar") == "no":
            return None
        dur = parse_duration_s(tags.get("duration"))
        return (FERRY_DEFAULT_KMH, 0, dur if dur is not None else 0.0, CLASS_ID["ferry"], 0.0, 0.0)
    hw = tags.get("highway")
    if hw not in SPEEDS or tags.get("area") == "yes":
        return None
    if hw == "service" and tags.get("service") == "emergency_access":
        return None
    cls = CLASS_ID[hw]
    if hw == "service" and tags.get("service") in {"parking_aisle", "driveway"}:
        cls = CLASS_ID["service_slow"]
    ms = parse_maxspeed(tags.get("maxspeed")) or 0.0
    cap = float(SURFACE_CAPS.get(tags.get("surface", ""), 0))
    speed = _speed(cls, ms, cap, _TABLES)
    ow = tags.get("oneway")
    if ow in {"yes", "1", "true"}:
        oneway = 1
    elif ow == "-1":
        oneway = -1
    elif ow == "no":
        oneway = 0
    elif hw == "motorway" or tags.get("junction") in {"roundabout", "circular"}:
        oneway = 1
    else:
        oneway = 0
    return (speed, oneway, -1.0, cls, ms, cap)


_TABLES = _model_tables(default_model())


def iter_way_batches(pbf: str, with_locations: bool):
    """Yield batches of classified ways as flat arrays.

    Each batch: (ids int64, lat f64, lon f64, offsets int64, speed f64,
    oneway int8, ferry_dur f64, class u8, maxspeed f32, cap f32) where way i
    spans ids[offsets[i]:offsets[i+1]].
    Nodes with no location are dropped; ways left with < 2 nodes are skipped.
    """
    if with_locations:
        fp = osmium.FileProcessor(pbf).with_locations()
    else:
        fp = osmium.FileProcessor(pbf, osmium.osm.WAY)
    fp = fp.with_filter(osmium.filter.KeyFilter("highway", "route"))
    ids: list[int] = []
    lats: list[float] = []
    lons: list[float] = []
    offsets = [0]
    speed: list[float] = []
    oneway: list[int] = []
    ferry: list[float] = []
    cls: list[int] = []
    maxsp: list[float] = []
    cap: list[float] = []
    for w in fp:
        if not isinstance(w, osmium.osm.Way):
            continue
        c = classify(w.tags)
        if c is None:
            continue
        start = len(ids)
        for n in w.nodes:
            loc = n.location
            if loc.valid():
                ids.append(n.ref)
                lats.append(loc.lat)
                lons.append(loc.lon)
        if len(ids) - start < 2:
            del ids[start:], lats[start:], lons[start:]
            continue
        offsets.append(len(ids))
        speed.append(c[0])
        oneway.append(c[1])
        ferry.append(c[2])
        cls.append(c[3])
        maxsp.append(c[4])
        cap.append(c[5])
        if len(speed) >= BATCH_WAYS:
            yield _batch(ids, lats, lons, offsets, speed, oneway, ferry, cls, maxsp, cap)
            ids, lats, lons, offsets = [], [], [], [0]
            speed, oneway, ferry, cls, maxsp, cap = [], [], [], [], [], []
    if speed:
        yield _batch(ids, lats, lons, offsets, speed, oneway, ferry, cls, maxsp, cap)


def _batch(ids, lats, lons, offsets, speed, oneway, ferry, cls, maxsp, cap):
    return (
        np.array(ids, np.int64), np.array(lats, np.float64), np.array(lons, np.float64),
        np.array(offsets, np.int64), np.array(speed, np.float64),
        np.array(oneway, np.int8), np.array(ferry, np.float64),
        np.array(cls, np.uint8), np.array(maxsp, np.float32), np.array(cap, np.float32),
    )


# --- Pass 1: intersection bitmaps -------------------------------------------


@njit(cache=True)
def _mark_usage(ids, offsets, seen, multi):
    """Set `multi` for nodes used twice or more, or at a way's end."""
    n_ways = offsets.shape[0] - 1
    for w in range(n_ways):
        a, b = offsets[w], offsets[w + 1]
        for i in range(a, b):
            nid = ids[i]
            byte, bit = nid >> 3, np.uint8(1 << (nid & 7))
            if i == a or i == b - 1 or (seen[byte] & bit):
                multi[byte] |= bit
            seen[byte] |= bit


def _ensure_size(arr: np.ndarray, max_id: int) -> np.ndarray:
    need = (max_id >> 3) + 1
    if need <= arr.shape[0]:
        return arr
    grown = np.zeros(max(need, int(arr.shape[0] * 1.5)), np.uint8)
    grown[: arr.shape[0]] = arr
    return grown


# --- Pass 2: cut ways into edges --------------------------------------------


@njit(cache=True)
def _haversine_m(lat1, lon1, lat2, lon2):
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(math.sqrt(min(1.0, a)))


@njit(cache=True)
def _cut_ways(ids, lat, lon, offsets, speed, oneway, ferry_dur, multi):
    """Split ways at intersections.

    Returns per-piece arrays (u_osm, v_osm, seconds, oneway, is_ferry,
    u_lat, u_lon, v_lat, v_lon), per-point arrays (piece index, seconds from
    piece start, lat, lon) for every shape point on non-ferry pieces, and each
    piece's way index within the batch. Ways tagged
    oneway=-1 are reversed so every piece permits travel u -> v.
    """
    n_ways = offsets.shape[0] - 1
    n_pts = ids.shape[0]
    p_u = np.empty(n_pts, np.int64)
    p_v = np.empty(n_pts, np.int64)
    p_t = np.empty(n_pts, np.float64)
    p_ow = np.empty(n_pts, np.int8)
    p_ferry = np.empty(n_pts, np.bool_)
    p_coords = np.empty((n_pts, 4), np.float64)
    p_way = np.empty(n_pts, np.int32)
    # Intersection points are emitted once per adjacent piece, so output
    # points <= n_pts + n_pieces <= 2 * n_pts.
    pt_piece = np.full(2 * n_pts, -1, np.int64)
    pt_t = np.zeros(2 * n_pts, np.float64)
    pt_lat = np.empty(2 * n_pts, np.float64)
    pt_lon = np.empty(2 * n_pts, np.float64)
    n_pieces = 0
    n_out_pts = 0
    for w in range(n_ways):
        a, b = offsets[w], offsets[w + 1]
        rev = oneway[w] == -1
        is_ferry = ferry_dur[w] >= 0
        k = b - a
        # local copies in travel order
        wid = np.empty(k, np.int64)
        wlat = np.empty(k, np.float64)
        wlon = np.empty(k, np.float64)
        for j in range(k):
            src = b - 1 - j if rev else a + j
            wid[j] = ids[src]
            wlat[j] = lat[src]
            wlon[j] = lon[src]
        cum = np.zeros(k, np.float64)
        mps = speed[w] / 3.6
        for j in range(1, k):
            cum[j] = cum[j - 1] + _haversine_m(wlat[j - 1], wlon[j - 1], wlat[j], wlon[j]) / mps
        if is_ferry and ferry_dur[w] > 0 and cum[k - 1] > 0:
            scale = ferry_dur[w] / cum[k - 1]
            for j in range(k):
                cum[j] *= scale
        start = 0
        for j in range(1, k):
            nid = wid[j]
            is_int = j == k - 1 or (multi[nid >> 3] & np.uint8(1 << (nid & 7))) != 0
            if not is_int:
                continue
            p_u[n_pieces] = wid[start]
            p_v[n_pieces] = wid[j]
            p_t[n_pieces] = max(cum[j] - cum[start], 0.01)
            p_ow[n_pieces] = 1 if oneway[w] != 0 else 0
            p_ferry[n_pieces] = is_ferry
            p_way[n_pieces] = w
            p_coords[n_pieces, 0] = wlat[start]
            p_coords[n_pieces, 1] = wlon[start]
            p_coords[n_pieces, 2] = wlat[j]
            p_coords[n_pieces, 3] = wlon[j]
            if not is_ferry:
                for q in range(start, j + 1):
                    pt_piece[n_out_pts] = n_pieces
                    pt_t[n_out_pts] = cum[q] - cum[start]
                    pt_lat[n_out_pts] = wlat[q]
                    pt_lon[n_out_pts] = wlon[q]
                    n_out_pts += 1
            n_pieces += 1
            start = j
    return (p_u[:n_pieces], p_v[:n_pieces], p_t[:n_pieces], p_ow[:n_pieces],
            p_ferry[:n_pieces], p_coords[:n_pieces],
            pt_piece[:n_out_pts], pt_t[:n_out_pts], pt_lat[:n_out_pts], pt_lon[:n_out_pts],
            p_way[:n_pieces])


def _xyz(lat, lon):
    la, lo = np.radians(lat), np.radians(lon)
    return np.column_stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)])


# --- Assembly ---------------------------------------------------------------


@njit(cache=True)
def _morton(qy, qx):
    out = np.empty(qy.shape[0], np.uint64)
    for i in range(qy.shape[0]):
        y, x, z = np.uint64(qy[i]), np.uint64(qx[i]), np.uint64(0)
        for b in range(32):
            z |= ((x >> np.uint64(b)) & np.uint64(1)) << np.uint64(2 * b)
            z |= ((y >> np.uint64(b)) & np.uint64(1)) << np.uint64(2 * b + 1)
        out[i] = z
    return out


def build(pbf: str, db_path: str, out_dir: str, with_locations: bool = False,
          min_component_nodes: int = MIN_COMPONENT_NODES, model: dict | None = None) -> dict:
    """``model`` overrides the default speed model (same shape as ``default_model()``)."""
    global _TABLES
    model = model or default_model()
    _TABLES = _model_tables(model)
    t0 = time.time()

    def log(msg: str) -> None:
        print(f"[{time.time() - t0:7.1f}s] {msg}", flush=True)

    # Write to a temp dir, then swap in, so a running app never sees a half-written graph.
    out = Path(out_dir)
    tmp = out.with_name(out.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)

    # Pass 1
    seen = np.zeros(1 << 20, np.uint8)
    multi = np.zeros(1 << 20, np.uint8)
    n_ways = 0
    for ids, _lat, _lon, offsets, *_ in iter_way_batches(pbf, with_locations):
        mx = int(ids.max())
        seen = _ensure_size(seen, mx)
        multi = _ensure_size(multi, mx)
        _mark_usage(ids, offsets, seen, multi)
        n_ways += len(offsets) - 1
    del seen
    log(f"pass 1: {n_ways:,} drivable ways")

    # Pass 2
    chunks: list[tuple] = []
    piece_base = 0
    for ids, lat, lon, offsets, speed, oneway, ferry, *_ in iter_way_batches(pbf, with_locations):
        multi = _ensure_size(multi, int(ids.max()))
        p_u, p_v, p_t, p_ow, p_ferry, p_coords, *_ = _cut_ways(
            ids, lat, lon, offsets, speed, oneway, ferry, multi)
        chunks.append((p_u, p_v, p_t.astype(np.float32), p_ow, p_ferry,
                       p_coords.astype(np.float32)))
        piece_base += len(p_u)
    # Pass 3 cuts the ways again and needs the bitmap; park it on disk meanwhile
    # rather than holding it through assembly (the build's memory peak).
    np.save(tmp / "_multi.npy", multi)
    del multi
    log(f"pass 2: {piece_base:,} road pieces")

    p_u = np.concatenate([c[0] for c in chunks])
    p_v = np.concatenate([c[1] for c in chunks])
    p_t = np.concatenate([c[2] for c in chunks])
    p_ow = np.concatenate([c[3] for c in chunks])
    p_ferry = np.concatenate([c[4] for c in chunks])
    p_coords = np.concatenate([c[5] for c in chunks])
    del chunks
    p_t[p_ferry] += FERRY_WAIT_S

    # OSM ids -> dense node ids, with coordinates
    node_osm, inv = np.unique(np.concatenate([p_u, p_v]), return_inverse=True)
    n = len(node_osm)
    pu = inv[: len(p_u)].astype(np.int32)
    pv = inv[len(p_u):].astype(np.int32)
    del inv, p_u, p_v
    node_lat = np.empty(n, np.float32)
    node_lon = np.empty(n, np.float32)
    node_lat[pu], node_lon[pu] = p_coords[:, 0], p_coords[:, 1]
    node_lat[pv], node_lon[pv] = p_coords[:, 2], p_coords[:, 3]
    del p_coords

    # Spatial reorder (Morton order on a ~1km grid) so a query's search
    # region is mostly contiguous on disk.
    qy = ((node_lat.astype(np.float64) + 90) * 100).astype(np.uint32)
    qx = ((node_lon.astype(np.float64) + 180) * 100).astype(np.uint32)
    order = np.argsort(_morton(qy, qx), kind="stable")
    rank = np.empty(n, np.int32)
    rank[order] = np.arange(n, dtype=np.int32)
    node_lat, node_lon = node_lat[order], node_lon[order]
    node_osm = node_osm[order]
    pu, pv = rank[pu], rank[pv]
    del order, rank, qy, qx

    # Directed edges, deduplicated (keep fastest), no self-loops
    two_way = p_ow == 0
    eu = np.concatenate([pu, pv[two_way]])
    ev = np.concatenate([pv, pu[two_way]])
    ew = np.concatenate([p_t, p_t[two_way]])
    keep = eu != ev
    eu, ev, ew = eu[keep], ev[keep], ew[keep]
    o = np.lexsort((ew, ev, eu))
    eu, ev, ew = eu[o], ev[o], ew[o]
    first = np.ones(len(eu), bool)
    first[1:] = (eu[1:] != eu[:-1]) | (ev[1:] != ev[:-1])
    eu, ev, ew = eu[first], ev[first], ew[first]
    del o, first, keep
    indptr = np.zeros(n + 1, np.int64)
    np.add.at(indptr, eu.astype(np.int64) + 1, 1)
    indptr = np.cumsum(indptr)
    log(f"graph: {n:,} nodes, {len(eu):,} directed edges")

    # Snap eligibility: nodes in reasonably large strongly connected components
    g = csr_matrix((np.ones(len(eu), np.float32), ev, indptr), shape=(n, n))
    _, labels = connected_components(g, directed=True, connection="strong")
    del g
    sizes = np.bincount(labels)
    eligible = sizes[labels] >= min_component_nodes
    log(f"components: {len(sizes):,}; {eligible.sum():,} nodes eligible for snapping")

    lat0 = math.floor(float(node_lat.min())) - 1
    lon0 = math.floor(float(node_lon.min())) - 1
    n_rows = int(math.ceil((float(node_lat.max()) + 1 - lat0) / SNAP_CELL_DEG))
    n_cols = int(math.ceil((float(node_lon.max()) + 1 - lon0) / SNAP_CELL_DEG))
    snap_nodes = np.flatnonzero(eligible).astype(np.int32)
    rows = np.floor((node_lat[snap_nodes] - lat0) / SNAP_CELL_DEG).astype(np.int64)
    cols = np.floor((node_lon[snap_nodes] - lon0) / SNAP_CELL_DEG).astype(np.int64)
    cell = rows * n_cols + cols
    o = np.argsort(cell, kind="stable")
    snap_nodes, cell = snap_nodes[o], cell[o]
    cell_start = np.searchsorted(cell, np.arange(n_rows * n_cols + 1)).astype(np.int64)

    n_edges = len(eu)
    np.save(tmp / "indptr.npy", indptr)
    np.save(tmp / "indices.npy", ev.astype(np.int32))
    np.save(tmp / "weights.npy", ew.astype(np.float32))
    # Reversed graph (every edge flipped): a search from a destination over it
    # gives each node's drive time *to* that destination, respecting one-ways.
    # Needed for along-route search (detour = t(o->h) + t(h->d) - t(o->d)).
    ro = np.argsort(ev, kind="stable")
    rev_indptr = np.zeros(n + 1, np.int64)
    np.add.at(rev_indptr, ev.astype(np.int64) + 1, 1)
    np.save(tmp / "rev_indptr.npy", np.cumsum(rev_indptr))
    np.save(tmp / "rev_indices.npy", eu[ro].astype(np.int32))
    np.save(tmp / "rev_weights.npy", ew[ro].astype(np.float32))
    del ro, rev_indptr, indptr, eu, ev, ew
    np.save(tmp / "node_lat.npy", node_lat)
    np.save(tmp / "node_lon.npy", node_lon)
    np.save(tmp / "snap_nodes.npy", snap_nodes)
    np.save(tmp / "snap_cell_start.npy", cell_start)

    # Pass 3: hotspot road positions - the nearest point on a usable piece
    # (both ends in a snap-eligible component, not a ferry). Done after the
    # component analysis so a hotspot whose very nearest road is an isolated
    # fragment (e.g. a park's internal drives) lands on the next road instead.
    piece_ok = eligible[pu] & eligible[pv] & ~p_ferry
    con = duckdb.connect(db_path, read_only=True)
    try:
        hs = con.execute("SELECT locality_id, latitude, longitude FROM hotspots").fetchall()
    finally:
        con.close()
    hs_id = np.array([h[0] for h in hs], np.int64)
    hs_xyz = _xyz(np.array([h[1] for h in hs], np.float64),
                  np.array([h[2] for h in hs], np.float64))
    max_chord = MAX_HOTSPOT_SNAP_M / EARTH_RADIUS_M
    best_d = np.full(len(hs_id), np.inf)
    best_piece = np.full(len(hs_id), -1, np.int64)
    best_t = np.zeros(len(hs_id))
    # Per-piece attributes for the build artifacts (lets a different speed
    # model be applied later without re-reading the OSM file).
    n_pieces = len(pu)
    a_cls = np.zeros(n_pieces, np.uint8)
    a_maxspeed = np.zeros(n_pieces, np.float32)
    a_cap = np.zeros(n_pieces, np.float32)
    a_len = np.zeros(n_pieces, np.float32)
    multi = np.load(tmp / "_multi.npy")
    piece_base = 0
    for (ids, lat, lon, offsets, speed, oneway, ferry,
         w_cls, w_maxspeed, w_cap) in iter_way_batches(pbf, with_locations):
        cut = _cut_ways(ids, lat, lon, offsets, speed, oneway, ferry, multi)
        n_batch_pieces = len(cut[0])
        pt_piece, pt_t, pt_lat, pt_lon, p_way = cut[6:]
        sl = slice(piece_base, piece_base + n_batch_pieces)
        a_cls[sl] = w_cls[p_way]
        a_maxspeed[sl] = w_maxspeed[p_way]
        a_cap[sl] = w_cap[p_way]
        a_len[sl] = np.where(cut[4], 0.0, cut[2] * speed[p_way] / 3.6)
        del cut
        keep = piece_ok[pt_piece + piece_base]
        if keep.any():
            # Nearest usable shape point in this batch for every hotspot.
            chord, nearest = cKDTree(_xyz(pt_lat[keep], pt_lon[keep])).query(
                hs_xyz, k=1, distance_upper_bound=max_chord, workers=-1)
            better = chord < best_d
            near = nearest[better]
            best_d[better] = chord[better]
            best_piece[better] = pt_piece[keep][near] + piece_base
            best_t[better] = pt_t[keep][near]
        piece_base += n_batch_pieces
    del multi
    (tmp / "_multi.npy").unlink()
    if piece_base != len(pu):
        raise RuntimeError(f"pass 3 cut {piece_base} pieces, pass 2 cut {len(pu)}")

    has = best_piece >= 0
    bp = best_piece[has]
    hs_out = {
        "locality_id": hs_id[has],
        "u": pu[bp].astype(np.int32),
        "v": pv[bp].astype(np.int32),
        "tu": best_t[has].astype(np.float32),
        "tv": (p_t[bp] - best_t[has]).clip(min=0).astype(np.float32),
        "bwd": (p_ow[bp] == 0),
        "snap_m": (best_d[has] * EARTH_RADIUS_M).astype(np.float32),
    }
    log(f"pass 3: {has.sum():,} of {len(hs_id):,} hotspots snapped to a road within "
        f"{MAX_HOTSPOT_SNAP_M / 1000:.0f} km")
    np.savez(tmp / "hotspots.npz", **hs_out)

    meta = {
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source_pbf": Path(pbf).name,
        "n_nodes": int(n),
        "n_edges": int(n_edges),
        "n_hotspots": int(has.sum()),
        "snap_grid": {"lat0": lat0, "lon0": lon0, "cell_deg": SNAP_CELL_DEG,
                      "n_rows": n_rows, "n_cols": n_cols},
        "model": {**model, "ferry_wait_s": FERRY_WAIT_S,
                  "min_component_nodes": min_component_nodes},
    }
    (tmp / "meta.json").write_text(json.dumps(meta, indent=2))
    if out.exists():
        shutil.rmtree(out)
    tmp.rename(out)

    # Build-machine-only artifacts (not needed or shipped at runtime): graph node
    # index -> OSM node id, so new hotspots can later be snapped along roads and
    # matched to this graph without rebuilding it.
    artifacts = out.with_name(out.name + "-build-artifacts")
    artifacts.mkdir(parents=True, exist_ok=True)
    np.save(artifacts / "node_osm_ids.npy", node_osm)
    for name, arr in {"piece_u": pu, "piece_v": pv, "piece_oneway": p_ow, "piece_ferry": p_ferry,
                      "piece_t": p_t, "piece_len_m": a_len, "piece_class": a_cls,
                      "piece_maxspeed": a_maxspeed, "piece_cap": a_cap}.items():
        np.save(artifacts / f"{name}.npy", arr)
    np.savez(artifacts / "hotspot_pieces.npz", locality_id=hs_id[has], piece=bp,
             frac=(best_t[has] / np.maximum(p_t[bp], 1e-6)).astype(np.float32))
    (artifacts / "meta.json").write_text(json.dumps(
        {"graph_built_at": meta["built_at"], "source_pbf": meta["source_pbf"],
         "classes": CLASSES}, indent=2))
    log(f"wrote {out}")
    return meta


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("pbf", help="roads-only .osm.pbf with locations on ways")
    ap.add_argument("db", help="DuckDB file with the hotspots table")
    ap.add_argument("out", help="output directory (replaced atomically)")
    ap.add_argument("--with-locations", action="store_true",
                    help="resolve node locations in-process (small extracts/tests only)")
    ap.add_argument("--model", help="speed model JSON for this region (default: the built-in "
                                    "North America calibration), e.g. scripts/drive_models/*.json")
    args = ap.parse_args(argv)
    model = json.loads(Path(args.model).read_text()) if args.model else None
    build(args.pbf, args.db, args.out, with_locations=args.with_locations, model=model)


if __name__ == "__main__":
    main()
