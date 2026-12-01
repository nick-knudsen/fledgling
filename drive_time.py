"""Driving-time search over a precomputed road graph.

The graph is built offline by ``scripts/build_drive_graph.py`` (see
``docs/drive-time-graph.md``) and stored as plain numpy arrays, memory-mapped
at runtime so only the region a query actually explores is paged in.

A query snaps the origin to the nearest road intersection, runs a single
Dijkstra search bounded by the time limit, and reads drive times at each
hotspot's precomputed road position. Cost scales with the road network area
reachable within the limit, not with the number of hotspots.
"""

import json
import logging
import math
import threading
from pathlib import Path

import numpy as np
from numba import njit

logger = logging.getLogger(__name__)

EARTH_RADIUS_M = 6_371_000.0
# Origins further than this from any routable road are treated as unroutable.
MAX_ORIGIN_SNAP_M = 10_000.0
# Hotspots with no precomputed road position (added after the last graph
# build) are snapped to the nearest intersection, up to this distance.
MAX_HOTSPOT_SNAP_M = 5_000.0


# ---------------------------------------------------------------------------
# numba kernels
# ---------------------------------------------------------------------------


@njit(cache=True, nogil=True)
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


@njit(cache=True, nogil=True)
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


@njit(cache=True, nogil=True)
def bounded_dijkstra(indptr, indices, weights, source, limit, dist, touched):
    """Single-source shortest times from ``source``, explored only up to ``limit``.

    ``dist`` must be all-inf on entry; reached nodes get their time written in
    place and are listed in ``touched`` so the caller can reset them cheaply.
    Returns ``(touched, n_touched)`` - ``touched`` may be a grown copy.
    """
    keys = np.empty(1024, np.float32)
    vals = np.empty(1024, np.int32)
    size = 0
    dist[source] = 0.0
    touched[0] = source
    n_touched = 1
    keys, vals, size = _heap_push(keys, vals, size, np.float32(0.0), np.int32(source))
    while size > 0:
        d, u, size = _heap_pop(keys, vals, size)
        if d > dist[u]:
            continue  # stale heap entry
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
                keys, vals, size = _heap_push(keys, vals, size, nd, v)
    return touched, n_touched


@njit(cache=True, nogil=True)
def _haversine_m(lat1, lon1, lat2, lon2):
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(math.sqrt(min(1.0, a)))


@njit(cache=True, nogil=True)
def _snap_points(lats, lons, node_lat, node_lon, snap_nodes, cell_start,
                 lat0, lon0, cell_deg, n_rows, n_cols, max_m, max_rings):
    """Nearest snap-eligible node for each point via the uniform grid index.

    Returns (node index or -1, distance in m) per point.
    """
    n = lats.shape[0]
    out_node = np.full(n, -1, np.int32)
    out_dist = np.full(n, np.inf, np.float64)
    for p in range(n):
        lat, lon = lats[p], lons[p]
        r0 = int(math.floor((lat - lat0) / cell_deg))
        c0 = int(math.floor((lon - lon0) / cell_deg))
        best, best_d = -1, np.inf
        for ring in range(max_rings + 1):
            for r in range(r0 - ring, r0 + ring + 1):
                if r < 0 or r >= n_rows:
                    continue
                for c in range(c0 - ring, c0 + ring + 1):
                    if c < 0 or c >= n_cols:
                        continue
                    if max(abs(r - r0), abs(c - c0)) != ring:
                        continue  # only the new ring's border cells
                    cell = r * n_cols + c
                    for k in range(cell_start[cell], cell_start[cell + 1]):
                        node = snap_nodes[k]
                        d = _haversine_m(lat, lon, node_lat[node], node_lon[node])
                        if d < best_d:
                            best_d, best = d, node
            # A node found within `ring` cells is at most (ring+1) cells away;
            # anything in later rings is at least `ring` cells away. Stop once
            # the best is closer than the next ring could possibly be.
            if best >= 0 and best_d <= ring * cell_deg * 111_000.0 * math.cos(
                math.radians(min(abs(lat) + cell_deg * (ring + 1), 89.0))
            ):
                break
        if best >= 0 and best_d <= max_m:
            out_node[p] = best
            out_dist[p] = best_d
    return out_node, out_dist


# ---------------------------------------------------------------------------
# Graph wrapper
# ---------------------------------------------------------------------------


class DriveTimeGraph:
    """Memory-mapped road graph plus hotspot road positions."""

    def __init__(self, graph_dir: str | Path):
        d = Path(graph_dir)
        self.graph_dir = d
        self.meta = json.loads((d / "meta.json").read_text())

        def load(name: str) -> np.ndarray:
            return np.asarray(np.load(d / f"{name}.npy", mmap_mode="r"))

        self.indptr = load("indptr")
        self.indices = load("indices")
        self.weights = load("weights")
        self.node_lat = load("node_lat")
        self.node_lon = load("node_lon")
        self.snap_nodes = load("snap_nodes")
        self.cell_start = load("snap_cell_start")
        self.n_nodes = len(self.indptr) - 1
        g = self.meta["snap_grid"]
        self._grid = (g["lat0"], g["lon0"], g["cell_deg"], g["n_rows"], g["n_cols"])

        hs = np.load(d / "hotspots.npz")
        self._hs_ids = hs["locality_id"]
        order = np.argsort(self._hs_ids)
        self._hs_ids = self._hs_ids[order]
        self._hs_u = hs["u"][order]
        self._hs_v = hs["v"][order]
        self._hs_tu = hs["tu"][order]
        self._hs_tv = hs["tv"][order]
        self._hs_bwd = hs["bwd"][order]

        # Per-query scratch: dist is all-inf between queries (touched entries
        # are reset after each search), so only one search may run at a time.
        self._dist: np.ndarray | None = None
        self._touched = np.empty(1 << 16, np.int32)
        self._lock = threading.Lock()

    def snap(
        self, lats: np.ndarray, lons: np.ndarray, max_m: float
    ) -> tuple[np.ndarray, np.ndarray]:
        """Nearest routable intersection for each point: (node or -1, metres)."""
        lat0, lon0, cell_deg, n_rows, n_cols = self._grid
        max_rings = int(math.ceil(max_m / (cell_deg * 111_000.0 * 0.2))) + 1
        return _snap_points(
            np.ascontiguousarray(lats, np.float64), np.ascontiguousarray(lons, np.float64),
            self.node_lat, self.node_lon, self.snap_nodes, self.cell_start,
            lat0, lon0, cell_deg, n_rows, n_cols, max_m, max_rings,
        )

    def hotspot_positions(self, locality_ids: np.ndarray, lats: np.ndarray, lons: np.ndarray):
        """Road position (u, v, tu, tv, bwd, ok) for each hotspot.

        Hotspots present at graph-build time use their precomputed position on
        the nearest road; newer ones fall back to the nearest intersection.
        """
        locality_ids = np.asarray(locality_ids, np.int64)
        pos = np.searchsorted(self._hs_ids, locality_ids)
        pos_c = np.minimum(pos, len(self._hs_ids) - 1)
        known = (len(self._hs_ids) > 0) & (self._hs_ids[pos_c] == locality_ids)

        n = len(locality_ids)
        u = np.full(n, -1, np.int32)
        v = np.full(n, -1, np.int32)
        tu = np.zeros(n, np.float32)
        tv = np.zeros(n, np.float32)
        bwd = np.zeros(n, bool)
        k = pos_c[known]
        u[known], v[known] = self._hs_u[k], self._hs_v[k]
        tu[known], tv[known], bwd[known] = self._hs_tu[k], self._hs_tv[k], self._hs_bwd[k]

        unknown = ~known
        if unknown.any():
            node, _ = self.snap(lats[unknown], lons[unknown], MAX_HOTSPOT_SNAP_M)
            u[unknown] = node
            v[unknown] = node
        ok = u >= 0
        return u, v, tu, tv, bwd, ok

    def reachable(self, origin_lat: float, origin_lon: float, max_seconds: float,
                  u: np.ndarray, v: np.ndarray, tu: np.ndarray, tv: np.ndarray,
                  bwd: np.ndarray, ok: np.ndarray) -> np.ndarray | None:
        """Drive seconds to each hotspot position (inf if beyond the limit).

        Returns None if the origin isn't near any routable road.
        """
        node, _ = self.snap(np.array([origin_lat]), np.array([origin_lon]), MAX_ORIGIN_SNAP_M)
        source = int(node[0])
        if source < 0:
            return None
        with self._lock:
            if self._dist is None:
                self._dist = np.full(self.n_nodes, np.inf, np.float32)
            dist = self._dist
            touched, n_touched = bounded_dijkstra(
                self.indptr, self.indices, self.weights, source,
                np.float32(max_seconds), dist, self._touched,
            )
            self._touched = touched
            try:
                uu = np.where(ok, u, 0)
                vv = np.where(ok, v, 0)
                # Hotspot pieces always permit travel u -> v (reaching the
                # hotspot from u); from v only if the road is two-way, or the
                # hotspot sits right at v.
                via_u = dist[uu] + tu
                via_v = np.where(bwd | (tv < 1.0), dist[vv] + tv, np.inf)
                t = np.minimum(via_u, via_v).astype(np.float64)
            finally:
                dist[touched[:n_touched]] = np.inf
        t[~ok] = np.inf
        t[t > max_seconds] = np.inf
        return t


_graphs: dict[Path, DriveTimeGraph] = {}
_graph_lock = threading.Lock()


def get_graph(graph_dir: str | Path) -> DriveTimeGraph | None:
    """Lazily load a graph once per process; None if it isn't present."""
    d = Path(graph_dir)
    graph = _graphs.get(d)
    if graph is None:
        with _graph_lock:
            graph = _graphs.get(d)
            if graph is None:
                if not (d / "meta.json").exists():
                    logger.warning("Drive-time graph not found at %s", d)
                    return None
                graph = _graphs[d] = DriveTimeGraph(d)
    return graph
