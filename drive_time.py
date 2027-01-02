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
network area reachable within the limit, not with the number of hotspots. Once
``scripts/prepare_shortcuts.py`` has run on a graph, searches go through its
shortcuts instead (``road_shortcuts``), and cost about the same however far.
"""

import json
import logging
import math
import threading
from dataclasses import dataclass, field, fields
from pathlib import Path

import numpy as np
from numba import njit

from road_shortcuts import FOLDER as SHORTCUTS
from road_shortcuts import RoadShortcuts, graph_stamp, side_by_side
from road_shortcuts import compile_kernels as compile_shortcut_kernels
from road_shortcuts import usable as shortcuts_usable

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
# Along-route search aims its searches with straight-line distance at this
# speed, a lower bound on the time left to the other end. It must be at least
# the fastest edge in the graph (motorways at a posted 130 km/h come out at
# ~126), or a few routes through faster edges could be missed.
GOAL_SPEED_KMH = 150.0
# A search through shortcuts works out the time at every hotspot, in one pass,
# unless at most this share of them can be in range.
FEW_HOTSPOTS = 0.2
# Longest origin -> destination drive along-route search looks for. Seattle to
# Miami is 49 hours; this leaves room for Alaska and Central America.
MAX_ROUTE_SECONDS = 120 * 3600.0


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
    # Where a passenger-ferry hotspot's car stays: filled in on first use by
    # ``DriveTimeGraph._boarding``.
    boarding: "_Boarding | None" = field(default=None, repr=False)
    # Where each hotspot's access nodes are: filled in on first use by
    # ``DriveTimeGraph._within``.
    places: "_Places | None" = field(default=None, repr=False)
    # For searching through shortcuts: filled in by ``DriveTimeGraph.prepare``.
    by_shortcuts: "_ByShortcuts | None" = field(default=None, repr=False)

    @property
    def ok(self) -> np.ndarray:
        return (self.u >= 0) | (self.land >= 0)

    def ends(self) -> "_Ends":
        return _Ends(self.u, self.v, self.land, self.land_sink)

    def subset(self, rows: np.ndarray) -> "HotspotAccess":
        """Just these hotspots, so a search only reads off their times."""
        return HotspotAccess(**{f.name: getattr(self, f.name)[rows] for f in fields(self)
                                if f.name not in ("boarding", "places", "by_shortcuts")})


@dataclass
class Reach:
    """Result of a search, per hotspot."""

    seconds: np.ndarray  # travel time to the hotspot's access point; inf if beyond the limit
    off_road_m: np.ndarray  # straight-line metres from that access point to the hotspot
    by_ferry: np.ndarray  # the route crosses a ferry
    via_landing: np.ndarray  # the access point is a ferry terminal, not a road


@dataclass
class RouteReach:
    """Result of an along-route search, per hotspot."""

    direct_seconds: float  # origin -> destination with no stops
    detour_seconds: np.ndarray  # extra time for a stop there; inf if over the budget
    from_origin_seconds: np.ndarray  # origin -> hotspot, for ordering stops; inf if over
    off_road_m: np.ndarray  # straight-line metres from the access point to the hotspot
    by_ferry: np.ndarray  # the way there or back crosses a ferry
    via_landing: np.ndarray  # the access point is a ferry terminal, not a road
    # hotspot -> destination, for pricing a stop against the stops around it
    to_destination_seconds: np.ndarray = field(default_factory=lambda: np.zeros(0))
    direct_by_ferry: bool = False  # the direct drive itself crosses a ferry

    def subset(self, rows: np.ndarray) -> "RouteReach":
        values = {f.name: getattr(self, f.name) for f in fields(self)}
        return RouteReach(**{k: v[rows] if isinstance(v, np.ndarray) else v
                             for k, v in values.items()})


@dataclass
class _Boarding:
    """Road terminals where a passenger ferry to each landing hotspot is boarded.

    One row per (hotspot, terminal): the car is parked at ``node`` and the
    boat (plus any walk to the pier and the boarding wait) takes ``boat_s``
    each way.
    """

    hotspot: np.ndarray
    node: np.ndarray
    boat_s: np.ndarray


def _xyz(lat, lon) -> np.ndarray:
    """Points in metres from the Earth's centre, for straight-line distances."""
    lat, lon = np.radians(lat), np.radians(lon)
    return 6_371_000.0 * np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon),
                                   np.sin(lat)])


@dataclass
class _Places:
    """One point per hotspot, and how far its other access nodes are from it."""

    xyz: np.ndarray  # metres from the Earth's centre, (3, n); nan if there's no way there
    spread_m: np.ndarray


@dataclass
class _Ends:
    """Where each hotspot's access nodes are in a search's arrays, -1 if none."""

    u: np.ndarray
    v: np.ndarray
    land: np.ndarray
    land_sink: np.ndarray

    def subset(self, rows: np.ndarray) -> "_Ends":
        return _Ends(self.u[rows], self.v[rows], self.land[rows], self.land_sink[rows])


@dataclass
class _ByShortcuts:
    """A graph's shortcuts, and where to read off the hotspots' times both ways."""

    roads: RoadShortcuts
    out: _Ends
    back: _Ends
    boarding_out: np.ndarray
    boarding_back: np.ndarray

    @staticmethod
    def wanted(ends: _Ends, near: np.ndarray, *more: np.ndarray) -> np.ndarray | None:
        """What to work out for the hotspots ``near``; None (everything) if they're many."""
        if len(near) > FEW_HOTSPOTS * len(ends.u):
            return None
        some = ends.subset(near)
        rows = np.concatenate([some.u, some.v, some.land, some.land_sink, *more])
        return rows[rows >= 0]


@dataclass
class _AtNodes:
    """A search's dist / ferry values at each hotspot's access nodes."""

    du: np.ndarray
    fu: np.ndarray
    dv: np.ndarray
    fv: np.ndarray
    dl: np.ndarray
    fl: np.ndarray
    ds: np.ndarray
    extra: np.ndarray | None = None  # dist at extra nodes asked for


# ---------------------------------------------------------------------------
# numba kernels
# ---------------------------------------------------------------------------


@njit(cache=True, nogil=True)
def _haversine_m(lat1, lon1, lat2, lon2):
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(math.sqrt(min(1.0, a)))


@njit(cache=True, nogil=True)
def _chord_m(lat, lon, goal_lat, goal_lon, goal_cos):
    """Straight line through the Earth to a goal: a little under the distance
    over its surface, and quicker to work out. ``goal_cos``: cos(goal_lat)."""
    s = math.sin((goal_lat - lat) * (math.pi / 360))
    t = math.sin((goal_lon - lon) * (math.pi / 360))
    return 12_742_000.0 * math.sqrt(s * s + math.cos(lat * (math.pi / 180)) * goal_cos * t * t)


# Width of the time slots the searches sort places into. Smaller slots expand
# fewer places twice; larger ones leave fewer empty.
SLOT_SECONDS = 16.0
_NO_NODES = np.empty(0, np.int32)
_NO_FLOATS = np.empty(0, np.float32)
_NO_PLACES = np.empty(0, np.float32)
_NO_PLACES.flags.writeable = False  # as node_lat and node_lon are, so numba compiles once


@njit(cache=True, nogil=True)
def _road_search(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                 node_lat, node_lon, goal_lat, goal_lon, sec_per_m, target, extra,
                 there, wanted, wanted_s):
    """Shortest times from ``source``, explored only up to ``limit``.

    The shared kernel; call it through the functions below, which say what
    each option is for.

    ``dist`` must be all-zero on entry. Reached nodes get ``time + 1`` written
    in place (0 = not reached), so a freshly allocated ``np.zeros`` array works:
    the OS only backs the pages a search writes to, and memory use follows the
    area explored rather than the size of the graph. ``edge_ferry`` is 1 for
    ferry edges; bit 1 of ``ferry`` (all-zero on entry, one per node) gets set
    for nodes whose best route crosses a ferry. Bit 2 is working space.
    Returns the number of nodes reached.

    This is Dijkstra with time slots in place of a heap: nodes wait in the
    slot for their time and a slot's nodes are expanded in any order, again if
    their time improves. Times come out exact, and it's much quicker than
    keeping a large heap in order.
    """
    limit = np.float32(limit)
    aimed = sec_per_m > 0.0
    on_return = there.shape[0] > 0
    waiting = wanted.shape[0] > 0
    n_slots = int(limit / SLOT_SECONDS) + 2
    first = np.full(n_slots, -1, np.int32)  # each slot's entries, as a linked list
    nodes = np.empty(1024, np.int32)
    after = np.empty(1024, np.int32)
    size = 1
    free = -1  # used entries, for reuse
    goal_cos = math.cos(math.radians(goal_lat))
    h0 = _chord_m(node_lat[source], node_lon[source], goal_lat, goal_lon, goal_cos) * sec_per_m \
        if aimed else 0.0
    if h0 > limit:
        return 0
    dist[source] = 1.0
    n_reached = 1
    slot = int(h0 / SLOT_SECONDS)
    nodes[0], after[0], first[slot] = source, -1, 0
    while slot < n_slots and slot * SLOT_SECONDS <= limit:
        while first[slot] >= 0:
            at = first[slot]
            u = nodes[at]
            first[slot] = after[at]
            after[at] = free
            free = at
            if ferry[u] & 2:
                continue  # expanded since its last change
            ferry[u] |= 2
            d = dist[u] - np.float32(1.0)
            for e in range(indptr[u], indptr[u + 1]):
                v = indices[e]
                nd = d + weights[e]
                if nd > limit:
                    continue
                cur = dist[v]
                if cur != 0.0 and nd + np.float32(1.0) >= cur:
                    continue
                key = nd
                if aimed:
                    key = np.float32(nd + _chord_m(node_lat[v], node_lon[v], goal_lat, goal_lon,
                                                   goal_cos) * sec_per_m)
                    if key > limit:
                        continue
                elif on_return and (there[v] == 0.0 or there[v] + nd > limit + np.float32(2.0)):
                    continue  # a second of slack (``there`` holds time + 1)
                if cur == 0.0:
                    n_reached += 1
                dist[v] = nd + np.float32(1.0)
                ferry[v] = (ferry[u] & 1) | edge_ferry[e]
                if free >= 0:
                    at = free
                    free = after[at]
                else:
                    if size == nodes.shape[0]:
                        more_nodes = np.empty(size * 2, np.int32)
                        more_after = np.empty(size * 2, np.int32)
                        more_nodes[:size] = nodes
                        more_after[:size] = after
                        nodes, after = more_nodes, more_after
                    at = size
                    size += 1
                k = max(slot, int(key / SLOT_SECONDS))
                nodes[at], after[at], first[k] = v, first[k], at
        slot += 1
        done = np.float32(slot * SLOT_SECONDS)  # times below this are final
        if target >= 0 and dist[target] > 0.0 and dist[target] - np.float32(1.0) < done:
            limit = min(limit, np.float32(dist[target] - np.float32(1.0) + extra))
            target = -1
        if waiting:
            waiting = False
            best_known = np.float32(0.0)
            for i in range(wanted.shape[0]):
                t = dist[wanted[i]] - np.float32(1.0)
                if t < 0.0 or t >= done:
                    waiting = True
                    break
                best_known = max(best_known, t + wanted_s[i])
            if not waiting:
                limit = min(limit, best_known)
    return n_reached


def bounded_dijkstra(indptr, indices, weights, edge_ferry, source, limit, dist, ferry) -> int:
    """Times from ``source`` to everywhere within ``limit`` (see ``_road_search``)."""
    return _road_search(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                        _NO_PLACES, _NO_PLACES, 0.0, 0.0, 0.0, -1, 0.0,
                        _NO_FLOATS, _NO_NODES, _NO_FLOATS)


def goal_dijkstra(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                  node_lat, node_lon, goal_lat, goal_lon, sec_per_m, target, extra) -> int:
    """Times from ``source`` to everywhere that can be on a route to a goal within ``limit``.

    The straight line from a node to (goal_lat, goal_lon) times ``sec_per_m``
    is a lower bound on the time still needed to get there (``sec_per_m`` must
    be no more than 1 / the fastest edge speed in m/s). Nodes whose time plus
    that bound is over ``limit`` are skipped; every other node gets its exact
    time. With ``target >= 0`` the limit drops to ``target``'s time plus
    ``extra`` once that's known. Nodes written before then that turn out to be
    over the new limit keep times that may be too long, but those times plus
    the bound are over it too.
    """
    return _road_search(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                        node_lat, node_lon, goal_lat, goal_lon, sec_per_m, target, float(extra),
                        _NO_FLOATS, _NO_NODES, _NO_FLOATS)


def return_dijkstra(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                    there) -> int:
    """Times back from a route's end, over the reversed graph.

    ``there`` is ``dist`` from the finished search out from its start. Only
    nodes that can be on a drive from start to end within ``limit`` are kept:
    those where the time there plus the time back is within it.
    """
    return _road_search(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                        _NO_PLACES, _NO_PLACES, 0.0, 0.0, 0.0, -1, 0.0,
                        there, _NO_NODES, _NO_FLOATS)


def nearby_dijkstra(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                    wanted, wanted_s) -> int:
    """Times from ``source`` until every place in ``wanted`` has its best time.

    A place is ``wanted_s`` seconds on from its node (the other end of its road
    piece may be quicker). Once all those nodes are reached the search only
    goes on for as long as any of these times can still be beaten, so ``dist``
    only holds exact times as far as it got.
    """
    return _road_search(indptr, indices, weights, edge_ferry, source, limit, dist, ferry,
                        _NO_PLACES, _NO_PLACES, 0.0, 0.0, 0.0, -1, 0.0,
                        _NO_FLOATS, wanted.astype(np.int32), wanted_s.astype(np.float32))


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
                # Only the new ring's border: whole rows at the top and bottom,
                # the two end cells of those between.
                step = 1 if abs(r - r0) == ring else 2 * ring
                for c in range(c0 - ring, c0 + ring + 1, step):
                    if c < 0 or c >= n_cols:
                        continue
                    cell = r * n_cols + c
                    for k in range(cell_start[cell], cell_start[cell + 1]):
                        node = snap_nodes[k]
                        d = _haversine_m(lat, lon, node_lat[node], node_lon[node])
                        if d < best_d:
                            best_d, best = d, node
            # A node found within `ring` cells is at most (ring+1) cells away;
            # anything in later rings is at least `ring` cells away. Stop once
            # the best, or the limit, is closer than the next ring could be.
            next_m = ring * cell_deg * 111_000.0 * math.cos(
                math.radians(min(abs(lat) + cell_deg * (ring + 1), 89.0)))
            if best_d <= next_m or max_m < next_m:
                break
        if best >= 0 and best_d <= max_m:
            out_node[p] = best
            out_dist[p] = best_d
    return out_node, out_dist


# ---------------------------------------------------------------------------
# Graph wrapper
# ---------------------------------------------------------------------------


def _metres(lat, lon, lat2, lon2) -> np.ndarray:
    """Straight-line metres between points (arrays or single points)."""
    lat, lon, lat2, lon2 = (np.radians(np.asarray(x, np.float64)) for x in (lat, lon, lat2, lon2))
    h = (np.sin((lat2 - lat) / 2) ** 2
         + np.cos(lat) * np.cos(lat2) * np.sin((lon2 - lon) / 2) ** 2)
    return 12_742_000.0 * np.arcsin(np.sqrt(np.minimum(h, 1.0)))


def _spread_out(values: np.ndarray, rows: np.ndarray, n: int, fill) -> np.ndarray:
    """``values`` at ``rows`` of an array of ``n``, with ``fill`` elsewhere."""
    full = np.full(n, fill, values.dtype)
    full[rows] = values
    return full


class DriveTimeGraph:
    """Memory-mapped road graph plus hotspot road positions."""

    def __init__(self, graph_dir: str | Path):
        d = Path(graph_dir)
        self.graph_dir = d
        self.meta = json.loads((d / "meta.json").read_text())
        self._roads: RoadShortcuts | None = None  # see prepare

        def load(name: str) -> np.ndarray:
            return np.asarray(np.load(d / f"{name}.npy", mmap_mode="r"))

        def no_ferries(n: int) -> np.ndarray:
            flags = np.zeros(n, np.uint8)
            flags.flags.writeable = False  # like a loaded file, see compile_kernels
            return flags

        self.indptr = load("indptr")
        self.indices = load("indices")
        self.weights = load("weights")
        # 1 per ferry edge; older graphs have no flags (zeros cost nothing until read).
        self.edge_ferry = (load("edge_ferry") if (d / "edge_ferry.npy").exists()
                           else no_ferries(len(self.indices)))
        # Landmass of each node: connected by road, not by ferry (newer graphs).
        self.landmass = load("landmass") if (d / "landmass.npy").exists() else None
        # Reversed graph (every edge flipped), for times *to* a point: along-route
        # search. Older graphs don't have it, and graphs built before Dec 2026
        # have no ferry flags for it (zeros: a reversed search reports no ferry).
        self.has_reverse = (d / "rev_indptr.npy").exists()
        if self.has_reverse:
            self.rev_indptr = load("rev_indptr")
            self.rev_indices = load("rev_indices")
            self.rev_weights = load("rev_weights")
            self.rev_edge_ferry = (load("rev_edge_ferry") if (d / "rev_edge_ferry.npy").exists()
                                   else no_ferries(len(self.rev_indices)))
        self.node_lat = load("node_lat")
        self.node_lon = load("node_lon")
        self.snap_nodes = load("snap_nodes")
        self.cell_start = load("snap_cell_start")
        self.n_nodes = len(self.indptr) - 1
        g = self.meta["snap_grid"]
        self._grid = (float(g["lat0"]), float(g["lon0"]), float(g["cell_deg"]),
                      g["n_rows"], g["n_cols"])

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
        source = self._snap_one(origin_lat, origin_lon)
        if source < 0:
            return None
        near = self._within(access, max_seconds, source)
        by = access.by_shortcuts
        n_all, access = len(access.u), access.subset(near)
        if by is not None:
            search = by.roads.out.search(source, max_seconds)
            by.roads.out.work_out(search, max_seconds, by.wanted(by.out, near))
            at_nodes = self._read_off(by.out.subset(near), search.dist, search.ferry)
        else:
            at_nodes = self._search(source, max_seconds, access)
        found = self._access_times(at_nodes, access, source, max_seconds, reverse=False)[0]
        return Reach(
            seconds=_spread_out(found.seconds, near, n_all, np.inf),
            off_road_m=_spread_out(found.off_road_m, near, n_all, np.inf),
            by_ferry=_spread_out(found.by_ferry, near, n_all, False),
            via_landing=_spread_out(found.via_landing, near, n_all, False),
        )

    def route_detours(self, origin_lat: float, origin_lon: float, dest_lat: float,
                      dest_lon: float, budget_seconds: float,
                      access: HotspotAccess) -> RouteReach | None:
        """Extra drive time for a stop at each hotspot on the way from origin to destination.

        A stop's detour is t(origin -> hotspot) + t(hotspot -> destination) -
        t(origin -> destination), from one search out from the origin and one
        back from the destination over the reversed graph. The first is aimed
        at the destination and carries on past it for the budget, so it only
        explores an ellipse-like area around the route; the second only keeps
        to places the first shows can be on the way within the budget. With
        shortcuts, both run at once. Hotspots whose detour is over
        ``budget_seconds`` get inf. Returns None if either end isn't near a
        routable road or the destination can't be reached.

        A hotspot reached only by passenger ferry is a round trip on foot: the
        drive to the terminal, both crossings and both boarding waits, and
        back to the car parked at that terminal. Ferry schedules aren't known.
        """
        if not self.has_reverse:
            raise ValueError("this graph has no reversed graph; rebuild it for route search")
        source = self._snap_one(origin_lat, origin_lon)
        target = self._snap_one(dest_lat, dest_lon)
        if source < 0 or target < 0:
            return None
        boarding = self._boarding(access)
        n_all = len(access.u)
        search = self._both_ways_by_shortcuts if access.by_shortcuts else self._both_ways
        got = search(source, target, budget_seconds, access, boarding)
        if got is None:
            return None  # not reachable (or further than MAX_ROUTE_SECONDS)
        direct, direct_by_ferry, near, out_nodes, back_nodes = got
        limit = direct + budget_seconds
        access = access.subset(near)
        board_h = np.searchsorted(near, boarding.hotspot)
        # A stop is reached and left the same way: by its ferry landing if the
        # way there uses it.
        out, landing = self._access_times(out_nodes, access, source, limit, reverse=False)
        back, _ = self._access_times(back_nodes, access, target, limit, True, landing)
        out_s, back_s = out.seconds.copy(), back.seconds.copy()
        by_ferry = out.by_ferry | back.by_ferry
        # Passenger ferries are a dead end in the graph (they carry no car), so
        # the way back from such a hotspot is the boat back to the parked car.
        if len(boarding.hotspot):
            assert out_nodes.extra is not None and back_nodes.extra is not None
            fd = out_nodes.extra.astype(np.float64)
            bd = back_nodes.extra.astype(np.float64)
            ok = (fd > 0) & (bd > 0)
            trip_out = np.where(ok, fd - 1 + boarding.boat_s, np.inf)
            trip_back = np.where(ok, bd - 1 + boarding.boat_s, np.inf)
            total = trip_out + trip_back
            best = np.full(len(out_s), np.inf)
            np.minimum.at(best, board_h, total)
            pick = np.flatnonzero(np.isfinite(total) & (total <= best[board_h]))
            for k in pick:  # one row per hotspot wins (the first of any ties)
                h = board_h[k]
                if landing[h] and total[k] < out_s[h] + back_s[h] and total[k] == best[h]:
                    out_s[h], back_s[h] = trip_out[k], trip_back[k]
                    by_ferry[h] = True
                    best[h] = -np.inf  # done
        detour = np.maximum(out_s + back_s - direct, 0.0)
        detour[~(detour <= budget_seconds)] = np.inf  # also clears nan (inf - inf)
        reached = np.isfinite(detour)

        def everywhere(values, fill):
            return _spread_out(values, near, n_all, fill)

        return RouteReach(
            direct_seconds=direct, detour_seconds=everywhere(detour, np.inf),
            from_origin_seconds=everywhere(np.where(reached, out_s, np.inf), np.inf),
            off_road_m=everywhere(out.off_road_m, np.inf),
            by_ferry=everywhere(by_ferry & reached, False),
            via_landing=everywhere(out.via_landing & reached, False),
            to_destination_seconds=everywhere(np.where(reached, back_s, np.inf), np.inf),
            direct_by_ferry=direct_by_ferry,
        )

    def _both_ways(self, source: int, target: int, budget_seconds: float, access: HotspotAccess,
                   boarding: _Boarding
                   ) -> tuple[float, bool, np.ndarray, _AtNodes, _AtNodes] | None:
        """The direct drive's time and whether it takes a ferry, the hotspots
        that can be on the way, and the searches' values there, out and back."""
        sec_per_m = 3.6 / GOAL_SPEED_KMH
        lat_t, lon_t = float(self.node_lat[target]), float(self.node_lon[target])
        with self._lock:
            dist, ferry = self._working_arrays()
            goal_dijkstra(self.indptr, self.indices, self.weights, self.edge_ferry, source,
                          np.float32(MAX_ROUTE_SECONDS), dist, ferry, self.node_lat,
                          self.node_lon, lat_t, lon_t, sec_per_m, target, budget_seconds)
            direct = float(dist[target]) - 1.0
            if direct < 0:
                return None
            direct_by_ferry = bool(ferry[target] & 1)
            limit = direct + budget_seconds
            # Only hotspots that can be on the way, from here on.
            near = np.union1d(self._within(access, limit, source, target), boarding.hotspot)
            ends = access.ends().subset(near)
            out_nodes = self._read_off(ends, dist, ferry, boarding.node)
            back_dist, back_ferry = self._working_arrays()
            return_dijkstra(self.rev_indptr, self.rev_indices, self.rev_weights,
                            self.rev_edge_ferry, target, np.float32(limit), back_dist,
                            back_ferry, dist)
            back_nodes = self._read_off(ends, back_dist, back_ferry, boarding.node)
        return direct, direct_by_ferry, near, out_nodes, back_nodes

    def _both_ways_by_shortcuts(
        self, source: int, target: int, budget_seconds: float, access: HotspotAccess,
        boarding: _Boarding
    ) -> tuple[float, bool, np.ndarray, _AtNodes, _AtNodes] | None:
        """``_both_ways``, with the two searches side by side."""
        by = access.by_shortcuts
        assert by is not None
        out, back = side_by_side(
            lambda: by.roads.out.search(source, MAX_ROUTE_SECONDS, target, budget_seconds),
            lambda: by.roads.back.search(target, MAX_ROUTE_SECONDS, source, budget_seconds))
        direct = out.direct_seconds
        if not np.isfinite(direct):
            return None
        limit = direct + budget_seconds
        near = np.union1d(self._within(access, limit, source, target), boarding.hotspot)
        side_by_side(
            lambda: by.roads.out.work_out(out, limit, by.wanted(by.out, near, by.boarding_out)),
            lambda: by.roads.back.work_out(back, limit, by.wanted(by.back, near, by.boarding_back)))
        return (direct, out.direct_by_ferry, near,
                self._read_off(by.out.subset(near), out.dist, out.ferry, by.boarding_out),
                self._read_off(by.back.subset(near), back.dist, back.ferry, by.boarding_back))

    def prepare(self, access: HotspotAccess) -> None:
        """Get ready to search for these hotspots through the graph's shortcuts.
        Without any, or with ones made from another build, searches use every road."""
        if access.by_shortcuts is not None or not self.has_reverse:
            return
        if not shortcuts_usable(self.graph_dir, graph_stamp(self.meta, self.n_nodes,
                                                            len(self.indices))):
            logger.warning("No up-to-date shortcuts for %s: long searches will be slow "
                           "(scripts/prepare_shortcuts.py)", self.graph_dir)
            return
        ends, boarding = access.ends(), self._boarding(access).node
        targets = np.unique(np.concatenate([ends.u, ends.v, ends.land, ends.land_sink, boarding]))
        roads = RoadShortcuts(self.graph_dir / SHORTCUTS, targets[targets >= 0])
        self._roads = roads
        out, back = (_Ends(side.at(ends.u), side.at(ends.v), side.at(ends.land),
                           side.at(ends.land_sink)) for side in (roads.out, roads.back))
        access.by_shortcuts = _ByShortcuts(roads, out, back, roads.out.at(boarding),
                                           roads.back.at(boarding))

    def _boarding(self, access: HotspotAccess) -> _Boarding:
        """Road terminals for each passenger-ferry hotspot (cached on ``access``).

        Walks back from the hotspot's landing over the edges that lead to it -
        crossings, other landings on a multi-stop ferry, a walk to a pier off
        the road network - to the first nodes with a road out of them: where
        the car is left. ``boat_s`` is the time from there to the landing,
        boarding wait included.
        """
        if access.boarding is not None:
            return access.boarding
        hs, nodes, boats = [], [], []
        if self.has_reverse:
            for h in np.flatnonzero(access.land_sink >= 0):
                found: dict[int, float] = {}
                frontier = [(int(access.land_sink[h]), 0.0)]
                for _ in range(4):  # landings and piers between the road and the boat
                    nxt = []
                    for x, acc in frontier:
                        for e in range(int(self.rev_indptr[x]), int(self.rev_indptr[x + 1])):
                            y = int(self.rev_indices[e])
                            t = acc + float(self.rev_weights[e])
                            if self._has_road_out(y):
                                if t < found.get(y, np.inf):
                                    found[y] = t
                            else:
                                nxt.append((y, t))
                    frontier = nxt
                    if not frontier:
                        break
                for y, t in found.items():
                    hs.append(h)
                    nodes.append(y)
                    boats.append(t)
        access.boarding = _Boarding(np.array(hs, np.int64), np.array(nodes, np.int32),
                                    np.array(boats, np.float64))
        return access.boarding

    def _has_road_out(self, node: int) -> bool:
        lo, hi = int(self.indptr[node]), int(self.indptr[node + 1])
        return bool((np.asarray(self.edge_ferry[lo:hi]) == 0).any())

    def hotspot_times(self, access: HotspotAccess, hotspot: int, max_seconds: float,
                      reverse: bool = False) -> Reach | None:
        """Drive times from one hotspot to every other (to it, with ``reverse``).

        For pricing two stops near each other: the drive between them, not two
        separate trips off the route. None if the hotspot has no road position.
        The search stops once it has every hotspot in ``access``, so it's
        quick when they're all nearby.
        The search starts at the nearer end of the hotspot's road piece that
        can be driven in that direction: pieces always permit u -> v, so
        leaving goes on to ``v`` and arriving comes from ``u`` unless the road
        is two-way.
        """
        if access.u[hotspot] < 0:
            return None
        u, v = int(access.u[hotspot]), int(access.v[hotspot])
        tu, tv = float(access.tu[hotspot]), float(access.tv[hotspot])
        two_way = bool(access.bwd[hotspot])
        if reverse:
            start, offset = (v, tv) if two_way and tv < tu else (u, tu)
        else:
            start, offset = (u, tu) if two_way and tu < tv else (v, tv)
        # Every road piece can be driven u -> v, so a hotspot can always be
        # reached by u and left by v.
        ends, rest = (access.v, access.tv) if reverse else (access.u, access.tu)
        on_road = ends >= 0
        if self._roads is not None:
            n = len(access.u)
            side = self._roads.back if reverse else self._roads.out
            seconds, ferry = side.nearby(start, np.concatenate([access.u, access.v]), max_seconds)
            none, no = np.zeros(n, np.float32), np.zeros(n, np.uint8)
            at = _AtNodes(du=seconds[:n], fu=ferry[:n] & 1, dv=seconds[n:], fv=ferry[n:] & 1,
                          dl=none, fl=no, ds=none)
        else:
            at = self._search(start, max_seconds, access, reverse=reverse,
                              wanted=(ends[on_road], rest[on_road]))
        reach, _ = self._access_times(at, access, start, max_seconds, reverse,
                                      landing=np.zeros(len(access.u), bool))
        reach.seconds = reach.seconds + offset
        reach.seconds[hotspot] = 0.0
        return reach

    def _snap_one(self, lat: float, lon: float) -> int:
        node, _ = self.snap(np.array([lat]), np.array([lon]), MAX_ORIGIN_SNAP_M)
        return int(node[0])

    def _within(self, access: HotspotAccess, limit: float, source: int,
                target: int | None = None) -> np.ndarray:
        """Hotspots that could be within ``limit`` seconds of a node, or on a
        drive of that length between two, going by straight lines. Saves
        reading a search's times at every hotspot in the region."""
        p = access.places
        if p is None:
            nodes = np.stack([access.u, access.v, access.land, access.land_sink])
            main = np.where(access.u >= 0, access.u, np.maximum(access.land, access.land_sink))
            at = np.maximum(main, 0)
            lat, lon = self.node_lat[at].astype(np.float64), self.node_lon[at].astype(np.float64)
            spread = np.zeros(len(at))
            for row in nodes:
                has = np.flatnonzero(row >= 0)
                spread[has] = np.maximum(spread[has], _metres(
                    self.node_lat[row[has]], self.node_lon[row[has]], lat[has], lon[has]))
            xyz = _xyz(lat, lon)
            xyz[:, main < 0] = np.nan
            p = access.places = _Places(xyz, spread)

        def squared(node: int) -> np.ndarray:
            x, y, z = _xyz(float(self.node_lat[node]), float(self.node_lon[node]))
            return (p.xyz[0] - x) ** 2 + (p.xyz[1] - y) ** 2 + (p.xyz[2] - z) ** 2

        # A metre of slack for rounding.
        most = limit * GOAL_SPEED_KMH / 3.6 + 1.0
        if target is None:
            return np.flatnonzero(squared(source) <= (most + p.spread_m) ** 2)
        far = np.sqrt(squared(source)) + np.sqrt(squared(target))
        return np.flatnonzero(far <= most + 2 * p.spread_m)

    def _working_arrays(self) -> tuple[np.ndarray, np.ndarray]:
        """Zeroed dist and ferry arrays for one search (hold ``_lock``).

        Allocated per search: np.zeros maps fresh zero pages that only become
        resident when written, and are returned to the OS when the arrays are
        freed, instead of whole-graph arrays held for good.
        """
        return np.zeros(self.n_nodes, np.float32), np.zeros(self.n_nodes, np.uint8)

    def _search(self, source: int, limit: float, access: HotspotAccess,
                reverse: bool = False,
                wanted: tuple[np.ndarray, np.ndarray] | None = None) -> _AtNodes:
        """One bounded search, read off at each hotspot's access nodes.

        ``reverse`` searches the reversed graph: times *to* ``source``.
        ``wanted`` stops it early (see ``nearby_dijkstra``).
        """
        if reverse:
            graph = (self.rev_indptr, self.rev_indices, self.rev_weights, self.rev_edge_ferry)
        else:
            graph = (self.indptr, self.indices, self.weights, self.edge_ferry)
        with self._lock:
            dist, ferry = self._working_arrays()
            if wanted is None:
                bounded_dijkstra(*graph, source, np.float32(limit), dist, ferry)
            else:
                nearby_dijkstra(*graph, source, np.float32(limit), dist, ferry, *wanted)
            out = self._read_off(access.ends(), dist, ferry)
            del dist, ferry
        return out

    @staticmethod
    def _read_off(ends: _Ends, dist: np.ndarray, ferry: np.ndarray,
                  extra_nodes: np.ndarray | None = None) -> _AtNodes:
        """A finished search's values at each hotspot's access nodes, and its
        times at ``extra_nodes`` (time + 1, 0 = not reached)."""
        def at(nodes, arr):
            out = np.zeros(len(nodes), arr.dtype)
            rows = np.flatnonzero(nodes >= 0)
            out[rows] = arr[nodes[rows]]
            return out

        return _AtNodes(
            du=at(ends.u, dist), fu=at(ends.u, ferry) & 1,
            dv=at(ends.v, dist), fv=at(ends.v, ferry) & 1,
            dl=at(ends.land, dist), fl=at(ends.land, ferry) & 1,
            ds=at(ends.land_sink, dist),
            extra=None if extra_nodes is None else np.asarray(dist[extra_nodes]),
        )

    def _access_times(self, n: _AtNodes, access: HotspotAccess, source: int,
                      max_seconds: float, reverse: bool,
                      landing: np.ndarray | None = None) -> tuple[Reach, np.ndarray]:
        """Per-hotspot times from a search's times at their access nodes.

        Forward (``reverse=False``): time from the search's source to each
        hotspot. Reversed: time from each hotspot to the source. Also returns
        which hotspots are reached by their ferry landing rather than a road,
        chosen as below unless ``landing`` is given.
        """
        has_land = access.land >= 0
        has_sink = access.land_sink >= 0
        # dist holds time + 1 (0 = not reached). Hotspot pieces always permit
        # travel u -> v. Going there, the hotspot is reached from u, and from v
        # only if the road is two-way or the hotspot sits right at v. Leaving
        # (reversed), it's the other way round: on to v always, back to u only
        # if two-way or the hotspot sits right at u.
        du, dv, dl, ds = (x.astype(np.float64) for x in (n.du, n.dv, n.dl, n.ds))
        if reverse:
            via_u = np.where((du > 0) & (access.bwd | (access.tu < 1.0)), du - 1 + access.tu,
                             np.inf)
            via_v = np.where(dv > 0, dv - 1 + access.tv, np.inf)
        else:
            via_u = np.where(du > 0, du - 1 + access.tu, np.inf)
            via_v = np.where((dv > 0) & (access.bwd | (access.tv < 1.0)), dv - 1 + access.tv,
                             np.inf)
        by_road = np.minimum(via_u, via_v)
        road_ferry = np.where(via_u <= via_v, n.fu, n.fv).astype(bool)
        # A ferry terminal is reached either on the road network (the near
        # side, or a car ferry's far side) or off a passenger ferry (its landing).
        at_term = np.where(dl > 0, dl - 1, np.inf)
        at_sink = np.where(ds > 0, ds - 1, np.inf)
        by_land = np.minimum(at_term, at_sink)
        land_ferry = (at_sink < at_term) | n.fl.astype(bool)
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
        via_landing = island | fallback if landing is None else landing
        t = np.where(via_landing, by_land, by_road)
        t[t > max_seconds] = np.inf
        reached = np.isfinite(t)
        off_road = np.where(via_landing, access.land_m, access.road_m).astype(np.float32)
        by_ferry = np.where(via_landing, land_ferry, road_ferry) & reached
        return Reach(seconds=t, off_road_m=off_road, by_ferry=by_ferry,
                     via_landing=via_landing & reached), via_landing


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


def compile_kernels() -> None:
    """Run each compiled search once, on a three-place graph.

    Compiling takes several seconds, which the first search after a deploy
    would otherwise wait for. numba keeps the result in its cache, so the
    image build runs this. Types and read-only arrays must match a real
    graph's, as each combination is compiled apart.
    """
    def file(values, dtype):
        arr = np.array(values, dtype)
        arr.flags.writeable = False  # like a graph's memory-mapped files
        return arr

    graph = (file([0, 1, 3, 4], np.int64), file([1, 0, 2, 1], np.int32),
             file([1, 1, 1, 1], np.float32), file([0, 0, 0, 0], np.uint8))
    bounded_dijkstra(*graph, 0, np.float32(9), np.zeros(3, np.float32), np.zeros(3, np.uint8))
    at = file([0, 0, 0], np.float32)
    for cells in (np.int32, np.int64):  # which one depends on the graph
        _snap_points(np.zeros(1), np.zeros(1), at, at, file([0, 1, 2], np.int32),
                     file([0, 3], cells), 0.0, 0.0, 0.01, 1, 1, 100.0, 1)
    compile_shortcut_kernels()
