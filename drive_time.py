"""Driving-time search over a precomputed road graph.

The graph is built offline by ``scripts/build_drive_graph.py`` (see
``docs/drive-time-graph.md``) and stored as plain numpy arrays, memory-mapped
at runtime so only the region a query actually explores is paged in.

A query snaps the origin to the nearest road intersection, runs a single
Dijkstra search bounded by the time limit, and reads drive times at each
hotspot's access points: its nearest position on a public road and, for
islands, the nearest ferry landing (for a passenger ferry, where the drive
ends - it carries no car). Hotspots off the road network
(trails, car-free parks and islands) count by the drive to their access point,
with the remaining straight-line distance reported. Cost scales with the road
network area reachable within the limit, not with the number of hotspots.
"""

import json
import logging
import math
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numba import njit

logger = logging.getLogger(__name__)

EARTH_RADIUS_M = 6_371_000.0
# Origins further than this from any routable road are treated as unroutable.
MAX_ORIGIN_SNAP_M = 10_000.0
# Hotspots up to this far (straight line) from a road or ferry landing still
# count, by the drive to that access point. Hotspots with no precomputed
# position (added after the last graph build) snap to the nearest
# intersection, up to the same distance.
MAX_HOTSPOT_SNAP_M = 20_000.0
# A passenger-ferry landing stands in for a hotspot's unreachable road (a
# car-free island's roads) only if it's at most this much further away.
LANDING_FALLBACK_M = 5_000.0


@dataclass
class HotspotAccess:
    """How each hotspot is reached: a road position and/or a ferry landing."""

    u: np.ndarray  # road piece ends (graph nodes), -1 if no road position
    v: np.ndarray
    tu: np.ndarray  # seconds from u / v along the piece to the hotspot's road point
    tv: np.ndarray
    bwd: np.ndarray  # piece can be driven v -> u
    road_m: np.ndarray  # straight-line metres from the hotspot to its road point
    land: np.ndarray  # nearest ferry terminal (a road-network node), -1 if none
    land_sink: np.ndarray  # its passenger-ferry landing node (reached off the boat), or -1
    land_m: np.ndarray  # straight-line metres from the hotspot to the terminal
    land_other: np.ndarray  # the terminal is on another landmass than the road
    road_landmass: np.ndarray  # landmass of the road position, -1 if unknown

    @property
    def ok(self) -> np.ndarray:
        return (self.u >= 0) | (self.land >= 0)


@dataclass
class Reach:
    """Result of a search, per hotspot."""

    seconds: np.ndarray  # travel time to the hotspot's access point; inf if beyond the limit
    off_road_m: np.ndarray  # straight-line metres from that access point to the hotspot
    by_ferry: np.ndarray  # the route crosses a ferry
    via_landing: np.ndarray  # the access point is a ferry terminal, not a road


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
def bounded_dijkstra(indptr, indices, weights, edge_ferry, source, limit, dist, ferry):
    """Single-source shortest times from ``source``, explored only up to ``limit``.

    ``dist`` must be all-zero on entry. Reached nodes get ``time + 1`` written
    in place (0 = not reached), so a freshly allocated ``np.zeros`` array works:
    the OS only backs the pages a search writes to, and memory use follows the
    area explored rather than the size of the graph. ``edge_ferry`` is 1 for
    ferry edges; ``ferry`` (all-zero on entry, one per node) gets 1 for nodes
    whose best route crosses a ferry. Returns the number of nodes reached.
    """
    keys = np.empty(1024, np.float32)
    vals = np.empty(1024, np.int32)
    size = 0
    dist[source] = 1.0
    n_reached = 1
    keys, vals, size = _heap_push(keys, vals, size, np.float32(0.0), np.int32(source))
    while size > 0:
        d, u, size = _heap_pop(keys, vals, size)
        if d + np.float32(1.0) > dist[u]:
            continue  # stale heap entry
        for e in range(indptr[u], indptr[u + 1]):
            v = indices[e]
            nd = d + weights[e]
            if nd > limit:
                continue
            cur = dist[v]
            if cur == 0.0:
                n_reached += 1
            elif nd + np.float32(1.0) >= cur:
                continue
            dist[v] = nd + np.float32(1.0)
            ferry[v] = ferry[u] | edge_ferry[e]
            keys, vals, size = _heap_push(keys, vals, size, nd, v)
    return n_reached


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
        # 1 per ferry edge; older graphs have no flags (zeros cost nothing until read).
        self.edge_ferry = (load("edge_ferry") if (d / "edge_ferry.npy").exists()
                           else np.zeros(len(self.indices), np.uint8))
        # Landmass of each node: connected by road, not by ferry (newer graphs).
        self.landmass = load("landmass") if (d / "landmass.npy").exists() else None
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
        n_hs = len(order)
        self._hs_u = hs["u"][order]
        self._hs_v = hs["v"][order]
        self._hs_tu = hs["tu"][order]
        self._hs_tv = hs["tv"][order]
        self._hs_bwd = hs["bwd"][order]
        # Older graphs have no ferry landings (and snap_m only for road positions).
        files = set(hs.files)
        self._hs_road_m = (hs["snap_m"][order] if "snap_m" in files
                           else np.zeros(n_hs, np.float32))
        self._hs_land = hs["land"][order] if "land" in files else np.full(n_hs, -1, np.int32)
        self._hs_land_sink = (hs["land_sink"][order] if "land_sink" in files
                              else np.full(n_hs, -1, np.int32))
        self._hs_land_other = (hs["land_other_landmass"][order]
                               if "land_other_landmass" in files else np.ones(n_hs, bool))
        self._hs_road_landmass = (hs["road_landmass"][order] if "road_landmass" in files
                                  else np.full(n_hs, -1, np.int32))
        self._hs_land_m = (hs["land_m"][order] if "land_m" in files
                           else np.full(n_hs, np.inf, np.float32))

        # One search at a time per graph, so concurrent requests can't each
        # hold a search's working memory at once.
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

    def hotspot_positions(self, locality_ids: np.ndarray, lats: np.ndarray,
                          lons: np.ndarray) -> HotspotAccess:
        """Access points for each hotspot.

        Hotspots present at graph-build time use their precomputed road
        position (nearest point along a road) and ferry landing; newer ones
        fall back to the nearest intersection.
        """
        locality_ids = np.asarray(locality_ids, np.int64)
        lats = np.asarray(lats, np.float64)
        lons = np.asarray(lons, np.float64)
        pos = np.searchsorted(self._hs_ids, locality_ids)
        pos_c = np.minimum(pos, max(len(self._hs_ids) - 1, 0))
        known = (len(self._hs_ids) > 0) & (self._hs_ids[pos_c] == locality_ids)

        n = len(locality_ids)
        acc = HotspotAccess(
            u=np.full(n, -1, np.int32), v=np.full(n, -1, np.int32),
            tu=np.zeros(n, np.float32), tv=np.zeros(n, np.float32), bwd=np.zeros(n, bool),
            road_m=np.full(n, np.inf, np.float32),
            land=np.full(n, -1, np.int32), land_sink=np.full(n, -1, np.int32),
            land_m=np.full(n, np.inf, np.float32), land_other=np.ones(n, bool),
            road_landmass=np.full(n, -1, np.int32),
        )
        k = pos_c[known]
        acc.u[known], acc.v[known] = self._hs_u[k], self._hs_v[k]
        acc.tu[known], acc.tv[known] = self._hs_tu[k], self._hs_tv[k]
        acc.bwd[known], acc.road_m[known] = self._hs_bwd[k], self._hs_road_m[k]
        acc.land[known], acc.land_m[known] = self._hs_land[k], self._hs_land_m[k]
        acc.land_sink[known] = self._hs_land_sink[k]
        acc.land_other[known] = self._hs_land_other[k]
        acc.road_landmass[known] = self._hs_road_landmass[k]

        unknown = ~known
        if unknown.any():
            node, metres = self.snap(lats[unknown], lons[unknown], MAX_HOTSPOT_SNAP_M)
            acc.u[unknown] = node
            acc.v[unknown] = node
            acc.road_m[unknown] = np.where(node >= 0, metres, np.inf)
        return acc

    def reachable(self, origin_lat: float, origin_lon: float, max_seconds: float,
                  access: HotspotAccess) -> Reach | None:
        """Travel time to each hotspot's access point (see ``HotspotAccess``).

        Returns None if the origin isn't near any routable road.
        """
        node, _ = self.snap(np.array([origin_lat]), np.array([origin_lon]), MAX_ORIGIN_SNAP_M)
        source = int(node[0])
        if source < 0:
            return None
        has_road = access.u >= 0
        has_land = access.land >= 0
        has_sink = access.land_sink >= 0

        def at(nodes, valid, arr):
            return np.where(valid, arr[np.where(valid, nodes, 0)], 0)

        with self._lock:
            # Allocated per search: np.zeros maps fresh zero pages that only
            # become resident when written, and are returned to the OS when the
            # arrays are freed, instead of whole-graph arrays held for good.
            dist = np.zeros(self.n_nodes, np.float32)
            ferry = np.zeros(self.n_nodes, np.uint8)
            bounded_dijkstra(self.indptr, self.indices, self.weights, self.edge_ferry, source,
                             np.float32(max_seconds), dist, ferry)
            du, fu = at(access.u, has_road, dist), at(access.u, has_road, ferry)
            dv, fv = at(access.v, has_road, dist), at(access.v, has_road, ferry)
            dl, fl = at(access.land, has_land, dist), at(access.land, has_land, ferry)
            ds = at(access.land_sink, has_sink, dist)
            del dist, ferry
        # dist holds time + 1 (0 = not reached). Hotspot pieces always permit
        # travel u -> v (reaching the hotspot from u); from v only if the road
        # is two-way, or the hotspot sits right at v.
        du, dv, dl, ds = (x.astype(np.float64) for x in (du, dv, dl, ds))
        via_u = np.where(du > 0, du - 1 + access.tu, np.inf)
        via_v = np.where((dv > 0) & (access.bwd | (access.tv < 1.0)), dv - 1 + access.tv, np.inf)
        by_road = np.minimum(via_u, via_v)
        road_ferry = np.where(via_u <= via_v, fu, fv).astype(bool)
        # A ferry terminal is reached either on the road network (the near
        # side, or a car ferry's far side) or off a passenger ferry (its landing).
        at_term = np.where(dl > 0, dl - 1, np.inf)
        at_sink = np.where(ds > 0, ds - 1, np.inf)
        by_land = np.minimum(at_term, at_sink)
        land_ferry = (at_sink < at_term) | fl.astype(bool)
        # Choose the access point by distance, not by time: a road a few km
        # across the water from an island hotspot may be quicker to reach than
        # the ferry, but you can't walk there from it. If a ferry terminal on
        # another landmass is nearer than any road it's the only access point
        # (a pier on the hotspot's own landmass is just part of its road
        # network); otherwise the road is used. A nearby passenger-ferry
        # landing is the fallback when the road isn't reached and is on
        # another landmass than the search's start - a car-free island's own
        # roads, seen from the mainland - not for a road that's merely beyond
        # the time limit.
        island = has_land & access.land_other & (access.land_m < access.road_m)
        by_road = np.where(island, np.inf, by_road)
        elsewhere = (access.road_landmass != self.landmass[source] if self.landmass is not None
                     else np.ones(len(by_road), bool))
        fallback = (has_sink & ~np.isfinite(by_road) & elsewhere
                    & (access.land_m <= access.road_m + LANDING_FALLBACK_M))
        via_landing = island | fallback
        t = np.where(via_landing, by_land, by_road)
        t[t > max_seconds] = np.inf
        reached = np.isfinite(t)
        off_road = np.where(via_landing, access.land_m, access.road_m).astype(np.float32)
        by_ferry = np.where(via_landing, land_ferry, road_ferry) & reached
        return Reach(seconds=t, off_road_m=off_road, by_ferry=by_ferry,
                     via_landing=via_landing & reached)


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
