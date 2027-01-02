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
from array import array
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import numpy as np
import osmium
from country_grid import country_at, load_country_grid
from numba import njit, prange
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
# "foot_ferry" = passenger ferries (no cars): the drive ends at the landing.
CLASSES = [*SPEEDS, "service_slow", "ferry", "foot_ferry"]
CLASS_ID = {c: i for i, c in enumerate(CLASSES)}
# Ferries without a duration tag (mostly short crossings; median 1-2 km). Tagged
# North American and Oceanian ferries average 14-18 km/h door to door.
FERRY_DEFAULT_KMH = 15.0
# Slowest believable tagged crossing. ~2% of tagged ferries imply less (e.g.
# 1800 min for 20km - a day trip's whole schedule, or a typo); their duration
# is capped at their length at this speed.
FERRY_MIN_KMH = 3.0
# Ferries have schedules we don't model; add a fixed boarding/wait time per
# crossing so a ferry doesn't look like a bridge.
FERRY_WAIT_S = 20 * 60
# Strongly connected road components smaller than this are excluded from
# snapping (private estates, mis-tagged fragments, unconnected islands).
MIN_COMPONENT_NODES = 200
# Hotspots up to this far (straight line) from a road or passenger-ferry landing
# get an access point there; the app reports the remaining distance.
MAX_HOTSPOT_SNAP_M = 20_000.0
SNAP_CELL_DEG = 0.05
EARTH_RADIUS_M = 6_371_000.0
BATCH_WAYS = 200_000
# A posted limit above this (100 mph is 161) is a typo in the map, and the
# road gets its class's default speed. Texas had a few links near 3,000 km/h.
MAX_POSTED_KMH = 165.0

# --- What slows drivers down ------------------------------------------------
# Recorded for every road piece in the build artifacts, so delays for them can be
# added or changed with reweight_drive_graph.py, without reading the map again.
# Controls are counted in halves: a junction's control counts half on each piece
# that meets there, so driving through it costs the whole delay once.
CONTROLS = ["signal", "stop", "yield", "crossing"]
# Set on a control that faces one direction of traffic.
ONE_WAY_CONTROL = 8
# Crossings drivers needn't slow for.
QUIET_CROSSINGS = {"unmarked", "no", "informal"}
# Bends: the share of a piece (in 1/255) that can only be driven at up to each of
# these speeds (km/h), at CURVE_ACCEL sideways. Straighter parts aren't counted.
CURVE_MAX_KMH = [25.0, 40.0, 55.0, 75.0]
# What a part in each band is driven at.
CURVE_KMH = [18.0, 32.0, 47.0, 65.0]
CURVE_ACCEL = 2.5  # m/s2
# A bend is measured between the points this far along the road on either side,
# so that small wobbles in the drawing don't count; further, up to the second
# distance, where the road is drawn with points further apart.
CURVE_REACH_M = 15.0
CURVE_MAX_REACH_M = 40.0
# Plain forms of the above for the compiled functions.
_N_CONTROLS = len(CONTROLS)
_CURVE_LIMITS = np.array(CURVE_MAX_KMH)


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
            "surface_caps_kmh": dict(SURFACE_CAPS),
            # Ferry crossing speed when the way has no duration tag, by ferry
            # class. (Every crossing also costs the fixed FERRY_WAIT_S.)
            "ferry_kmh": {"ferry": FERRY_DEFAULT_KMH, "foot_ferry": FERRY_DEFAULT_KMH}}


# A model may also vary by country: "groups" maps a group name to overrides of
# "speeds_kmh" / "maxspeed_factor" / "ferry_kmh", and
# "country_groups" maps ISO 3166-1 alpha-2 codes to a group. Countries not
# listed use the base model.
def group_model(model: dict, group: str) -> dict:
    """The base model with ``group``'s overrides applied."""
    over = model.get("groups", {}).get(group, {})
    f = model["maxspeed_factor"]
    gf = over.get("maxspeed_factor")
    if isinstance(gf, int | float):
        factor: float | dict = gf
    else:
        base = dict(f) if isinstance(f, dict) else {"default": f}
        factor = {**base, **(gf or {})}
    return {"speeds_kmh": {**model["speeds_kmh"], **over.get("speeds_kmh", {})},
            "maxspeed_factor": factor,
            "surface_caps_kmh": dict(model.get("surface_caps_kmh", SURFACE_CAPS)),
            "ferry_kmh": {**model.get("ferry_kmh", {}), **over.get("ferry_kmh", {})}}


def _class_tables(model: dict) -> tuple[np.ndarray, np.ndarray]:
    speeds = model["speeds_kmh"]
    f = model["maxspeed_factor"]
    ferry_kmh = model.get("ferry_kmh", {})
    default = np.ones(len(CLASSES))
    factor = np.ones(len(CLASSES))
    for i, c in enumerate(CLASSES):
        base = "service" if c == "service_slow" else c
        if c in ("ferry", "foot_ferry"):
            default[i] = ferry_kmh.get(c, FERRY_DEFAULT_KMH)
        else:
            default[i] = speeds.get(base, 1.0)
        factor[i] = f.get(base, f.get("default", 1.0)) if isinstance(f, dict) else f
    return default, factor


def piece_delays(speed_kmh: np.ndarray, length_m: np.ndarray, controls: np.ndarray,
                 curves: np.ndarray, model: dict) -> np.ndarray:
    """Seconds each road piece takes beyond driving its length at ``speed_kmh``.

    ``model["delays"]`` holds seconds per control (see ``CONTROLS``) and
    ``"curves"``: how much of the time lost in bends counts (0 to 1). A model
    without it has no delays.
    """
    d = model.get("delays") or {}
    out = np.zeros(len(speed_kmh))
    for i, name in enumerate(CONTROLS):
        if d.get(name):
            out += controls[:, i] * (d[name] / 2)
    if d.get("curves"):
        for i, kmh in enumerate(CURVE_KMH):
            slower = np.maximum(3.6 / kmh - 3.6 / speed_kmh, 0.0)
            out += d["curves"] * length_m * (curves[:, i] / 255.0) * slower
    return out


def _model_tables(model: dict, countries: list[str] | None = None
                  ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(default speed, maxspeed factor), each [group, class id], and the group
    of each country index in ``countries`` (group 0 = the base model)."""
    names = list(model.get("groups", {}))
    tables = [_class_tables(model)] + [_class_tables(group_model(model, g)) for g in names]
    default = np.stack([t[0] for t in tables])
    factor = np.stack([t[1] for t in tables])
    country_group = np.zeros(max(len(countries or []), 1), np.int64)
    for code, g in model.get("country_groups", {}).items():
        if countries and code in countries:
            country_group[countries.index(code)] = names.index(g) + 1
    return default, factor, country_group


def _speed(cls: int, maxspeed: float, cap: float, tables, group: int = 0) -> float:
    default, factor = tables[0], tables[1]
    v = maxspeed * factor[group, cls] if 0 < maxspeed <= MAX_POSTED_KMH else default[group, cls]
    if cls == CLASS_ID["service_slow"]:
        v *= 0.5
    if cap > 0:
        v = min(v, cap)
    return max(float(v), 1.0)


def _speeds(cls, maxspeed, cap, tables, group) -> np.ndarray:
    default, factor = tables[0], tables[1]
    v = np.where((maxspeed > 0) & (maxspeed <= MAX_POSTED_KMH), maxspeed * factor[group, cls],
                 default[group, cls])
    v = np.where(cls == CLASS_ID["service_slow"], v * 0.5, v)
    v = np.where(cap > 0, np.minimum(v, cap), v)
    return np.maximum(v, 1.0)


def piece_speeds(cls: np.ndarray, maxspeed: np.ndarray, cap: np.ndarray, model: dict,
                 country: np.ndarray | None = None,
                 countries: list[str] | None = None) -> np.ndarray:
    """Vectorised ``_speed``: km/h for each road piece from its class id, tagged
    maxspeed (0 if none), surface cap (0 if none) and country index into
    ``countries`` (the build's country list; omit for a single-model graph).
    Used to reweight a built graph under a different speed model."""
    tables = _model_tables(model, countries)
    group = tables[2][country] if country is not None and countries else 0
    return _speeds(cls, maxspeed, cap, tables, group)


def classify(tags) -> tuple[float, int, float, int, float, float] | None:
    """(speed km/h, oneway -1/0/1, ferry duration s or -1 if not a ferry/no tag,
    class id, tagged maxspeed km/h or 0, surface cap km/h or 0) or None."""
    access = tags.get("motor_vehicle") or tags.get("motorcar") or tags.get("access")
    if tags.get("route") == "ferry":
        if tags.get("access") in BAD_ACCESS:
            return None  # private ferry
        dur = parse_duration_s(tags.get("duration"))
        # No cars aboard: still usable, but the drive ends at the far landing.
        # Untagged ferries count as car ferries (as in OSRM); foot=yes without
        # any vehicle allowed is a passenger ferry.
        vehicles = {tags.get(k) for k in ("motor_vehicle", "motorcar", "motorcycle", "hgv")}
        foot = access in BAD_ACCESS or (tags.get("foot") == "yes" and "yes" not in vehicles)
        cls = CLASS_ID["foot_ferry" if foot else "ferry"]
        return (FERRY_DEFAULT_KMH, 0, dur if dur is not None else 0.0, cls, 0.0, 0.0)
    if access in BAD_ACCESS:
        return None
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
# (codes, grid) from country_grid.load_country_grid when the build has a
# country boundary file; otherwise every road gets country index 0.
_COUNTRIES: tuple[list[str], np.ndarray] | None = None


def iter_way_batches(pbf: str, with_locations: bool):
    """Yield batches of classified ways as flat arrays.

    Each batch: (ids int64, lat f64, lon f64, offsets int64, speed f64,
    oneway int8, ferry_dur f64, class u8, maxspeed f32, cap f32, country u16)
    where way i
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
    ids_a, lat_a, lon_a = (np.array(ids, np.int64), np.array(lats, np.float64),
                           np.array(lons, np.float64))
    off_a, speed_a = np.array(offsets, np.int64), np.array(speed, np.float64)
    cls_a, ms_a, cap_a = (np.array(cls, np.uint8), np.array(maxsp, np.float32),
                          np.array(cap, np.float32))
    if _COUNTRIES is None:
        country = np.zeros(len(speed_a), np.uint16)
    else:
        # A way's country is that of its first node.
        country = country_at(_COUNTRIES[1], lat_a[off_a[:-1]], lon_a[off_a[:-1]])
    group = _TABLES[2][country] if _COUNTRIES is not None else np.zeros(len(speed_a), np.int64)
    is_ferry = (cls_a == CLASS_ID["ferry"]) | (cls_a == CLASS_ID["foot_ferry"])
    redo = (group > 0) | is_ferry  # group 0 roads already have classify's speed
    speed_a[redo] = _speeds(cls_a[redo], ms_a[redo], cap_a[redo], _TABLES, group[redo])
    return (ids_a, lat_a, lon_a, off_a, speed_a, np.array(oneway, np.int8),
            np.array(ferry, np.float64), cls_a, ms_a, cap_a, country)


def control_code(tags) -> int:
    """1 + the index in ``CONTROLS`` of what a node makes drivers do, plus
    ``ONE_WAY_CONTROL`` if it faces one direction; 0 for nothing."""
    hw = tags.get("highway")
    if hw == "traffic_signals":
        facing = tags.get("traffic_signals:direction") or tags.get("direction")
        return 1 | (ONE_WAY_CONTROL if facing in {"forward", "backward"} else 0)
    if hw == "stop":
        # Nearly always drawn on the approach it applies to, often untagged.
        return 2 | (0 if tags.get("stop") == "all" else ONE_WAY_CONTROL)
    if hw == "give_way":
        return 3 | ONE_WAY_CONTROL
    if hw == "mini_roundabout":
        return 3
    if hw == "crossing" and tags.get("crossing") not in QUIET_CROSSINGS:
        return 4
    return 0


def read_controls(pbf: str) -> tuple[np.ndarray, np.ndarray]:
    """(sorted OSM node ids, control codes) of every control in the file."""
    fp = osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(osmium.filter.TagFilter(
        *(("highway", v) for v in ("traffic_signals", "stop", "give_way", "mini_roundabout",
                                   "crossing"))))
    ids, codes = array("q"), array("B")
    for node in fp:
        code = control_code(node.tags)
        if code:
            ids.append(node.id)
            codes.append(code)
    ids_a, codes_a = np.array(ids, np.int64), np.array(codes, np.uint8)
    order = np.argsort(ids_a, kind="stable")
    return ids_a[order], codes_a[order]


@njit(cache=True, parallel=True)
def _codes_at(ids, control_ids, control_codes):
    """Each node's control code, 0 if it has none."""
    out = np.zeros(ids.shape[0], np.uint8)
    for i in prange(ids.shape[0]):
        k = np.searchsorted(control_ids, ids[i])
        if k < control_ids.shape[0] and control_ids[k] == ids[i]:
            out[i] = control_codes[k]
    return out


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
def _point_along(cum_m, x, y, at, j):
    """The point ``at`` metres along a way, looking outwards from vertex ``j``."""
    k = j
    if at <= cum_m[j]:
        while k > 1 and cum_m[k - 1] > at:
            k -= 1
        a, b = max(k - 1, 0), k
    else:
        while k < cum_m.shape[0] - 2 and cum_m[k + 1] < at:
            k += 1
        a, b = k, k + 1
    span = cum_m[b] - cum_m[a]
    f = (at - cum_m[a]) / span if span > 0 else 0.0
    return x[a] + f * (x[b] - x[a]), y[a] + f * (y[b] - y[a])


@njit(cache=True)
def _bend_kmh(cum_m, wlat, wlon):
    """Speed each vertex of a way can be driven at, inf where it's near straight."""
    k = cum_m.shape[0]
    out = np.full(k, np.inf)
    if k < 3:
        return out
    east = 111_195.0 * math.cos(math.radians(wlat[0]))
    x, y = (wlon - wlon[0]) * east, (wlat - wlat[0]) * 111_195.0
    for j in range(1, k - 1):
        drawn = min(cum_m[j] - cum_m[j - 1], cum_m[j + 1] - cum_m[j], CURVE_MAX_REACH_M)
        reach = min(max(CURVE_REACH_M, drawn), cum_m[j], cum_m[k - 1] - cum_m[j])
        if reach < CURVE_REACH_M / 3:
            continue
        x0, y0 = _point_along(cum_m, x, y, cum_m[j] - reach, j)
        x1, y1 = _point_along(cum_m, x, y, cum_m[j] + reach, j)
        ax, ay, bx, by = x[j] - x0, y[j] - y0, x1 - x[j], y1 - y[j]
        turn = abs(math.atan2(ax * by - ay * bx, ax * bx + ay * by))
        if turn > 0.01:
            out[j] = 3.6 * math.sqrt(CURVE_ACCEL * reach / turn)
    return out


@njit(cache=True)
def _cut_ways(ids, lat, lon, offsets, speed, oneway, ferry_dur, multi, codes):
    """Split ways at intersections.

    Returns per-piece arrays (u_osm, v_osm, seconds, oneway, is_ferry,
    u_lat, u_lon, v_lat, v_lon), per-point arrays (piece index, seconds from
    piece start, lat, lon) for every shape point on non-ferry pieces, each
    piece's way index within the batch, each piece's length in metres, and its
    controls and bends (see ``CONTROLS`` and ``CURVE_MAX_KMH``). Times leave out
    any delays. ``codes`` holds each node's ``control_code``. Ways tagged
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
    p_len = np.empty(n_pts, np.float64)
    p_controls = np.zeros((n_pts, _N_CONTROLS), np.uint8)
    p_curves = np.zeros((n_pts, _CURVE_LIMITS.shape[0]), np.uint8)
    curve_m = np.zeros(_CURVE_LIMITS.shape[0], np.float64)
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
        cum_m = np.zeros(k, np.float64)
        mps = speed[w] / 3.6
        for j in range(1, k):
            cum_m[j] = cum_m[j - 1] + _haversine_m(wlat[j - 1], wlon[j - 1], wlat[j], wlon[j])
            cum[j] = cum_m[j] / mps
        if is_ferry and ferry_dur[w] > 0 and cum[k - 1] > 0:
            dur = min(ferry_dur[w], cum_m[k - 1] / (FERRY_MIN_KMH / 3.6))
            scale = dur / cum[k - 1]
            for j in range(k):
                cum[j] *= scale
        bend_kmh = np.full(k, np.inf) if is_ferry else _bend_kmh(cum_m, wlat, wlon)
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
            p_len[n_pieces] = cum_m[j] - cum_m[start]
            p_coords[n_pieces, 0] = wlat[start]
            p_coords[n_pieces, 1] = wlon[start]
            p_coords[n_pieces, 2] = wlat[j]
            p_coords[n_pieces, 3] = wlon[j]
            if not is_ferry:
                curve_m[:] = 0.0
                for q in range(start, j + 1):
                    code = codes[b - 1 - q if rev else a + q]
                    if code:
                        at_end = q in (start, j)
                        facing = (code & ONE_WAY_CONTROL) and oneway[w] == 0
                        c = (code & 7) - 1
                        # Halves. One that faces one way on a two-way road
                        # averages out to half for each direction.
                        halves = 1 if at_end or facing else 2
                        p_controls[n_pieces, c] = min(p_controls[n_pieces, c] + halves, 255)
                    for band in range(curve_m.shape[0]):
                        if bend_kmh[q] <= _CURVE_LIMITS[band]:
                            if q > start:
                                curve_m[band] += min((cum_m[q] - cum_m[q - 1]) / 2,
                                                     CURVE_MAX_REACH_M)
                            if q < j:
                                curve_m[band] += min((cum_m[q + 1] - cum_m[q]) / 2,
                                                     CURVE_MAX_REACH_M)
                            break
                if p_len[n_pieces] > 0:
                    for band in range(curve_m.shape[0]):
                        p_curves[n_pieces, band] = int(
                            255 * min(curve_m[band] / p_len[n_pieces], 1.0) + 0.5)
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
            p_way[:n_pieces], p_len[:n_pieces], p_controls[:n_pieces], p_curves[:n_pieces])


def _cut_with_delays(ids, lat, lon, offsets, speed, oneway, ferry, multi, controls, model):
    """``_cut_ways`` with the model's delays in its times, the shape points' too
    (spread evenly over their piece, as ``reweight_drive_graph.py`` does)."""
    cut = list(_cut_ways(ids, lat, lon, offsets, speed, oneway, ferry, multi,
                         _codes_at(ids, *controls)))
    if model.get("delays"):
        driving = cut[2]
        delay = np.where(cut[4], 0.0,
                         piece_delays(speed[cut[10]], cut[11], cut[12], cut[13], model))
        cut[2] = driving + delay
        cut[7] = cut[7] * (cut[2] / driving)[cut[6]]
    return cut


def _xyz(lat, lon):
    la, lo = np.radians(lat), np.radians(lon)
    return np.column_stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)])


# --- Assembly ---------------------------------------------------------------


@njit(cache=True)
def _junction_density(qy, qx, lat):
    """Road junctions per km2 in each node's ~1km grid cell. Nodes must be in
    Morton order on that grid, which puts a cell's nodes together."""
    n = qy.shape[0]
    out = np.empty(n, np.uint16)
    i = 0
    while i < n:
        j = i
        while j < n and qy[j] == qy[i] and qx[j] == qx[i]:
            j += 1
        km2 = 1.112 * 1.112 * max(math.cos(math.radians(lat[i])), 0.01)
        out[i:j] = min((j - i) / km2, 65535.0)
        i = j
    return out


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


def _csr_edges(eu, ev, ew, ef, n):
    """Sort directed edges by (source, target), keep the fastest of any
    duplicates, drop self-loops; returns them plus the CSR row offsets."""
    keep = eu != ev
    eu, ev, ew, ef = eu[keep], ev[keep], ew[keep], ef[keep]
    o = np.lexsort((ew, ev, eu))
    eu, ev, ew, ef = eu[o], ev[o], ew[o], ef[o]
    first = np.ones(len(eu), bool)
    first[1:] = (eu[1:] != eu[:-1]) | (ev[1:] != ev[:-1])
    eu, ev, ew, ef = eu[first], ev[first], ew[first], ef[first]
    indptr = np.zeros(n + 1, np.int64)
    np.add.at(indptr, eu.astype(np.int64) + 1, 1)
    return eu, ev, ew, ef, np.cumsum(indptr)


def directed_edges(pu, pv, t, oneway, ferry, foot, landing_of):
    """Every piece as directed edges: (u, v, seconds, is_ferry).

    ``t`` is the travel time without any ferry wait. Passenger ferries (``foot``)
    lead to the far end's landing node rather than its road node, and also run
    landing -> landing, so someone who arrived on foot can take the next
    passenger ferry on (multi-stop routes, or one route split into segments at
    a junction in the water). FERRY_WAIT_S is charged on boarding from the
    road network - ferry edges leaving a node that has roads - so a chain of
    segments pays it once. (Walking links to piers off the network carry it.)
    """
    n_road = len(landing_of)
    on_road = np.zeros(n_road, bool)
    on_road[pu[~ferry]] = True
    on_road[pv[~ferry]] = True
    two = oneway == 0
    road = ~foot
    us, vs, ts, fs = [], [], [], []

    def add(u, v, board, tt, f):
        us.append(u)
        vs.append(v)
        ts.append((tt + np.where(f & on_road[board], FERRY_WAIT_S, 0.0)).astype(np.float32))
        fs.append(f.astype(np.uint8))

    add(pu[road], pv[road], pu[road], t[road], ferry[road])
    add(pv[road & two], pu[road & two], pv[road & two], t[road & two], ferry[road & two])
    fu, fv, ft, f2 = pu[foot], pv[foot], t[foot], two[foot]
    for a, b, tt in ((fu, fv, ft), (fv[f2], fu[f2], ft[f2])):
        ones = np.ones(len(a), bool)
        add(a, landing_of[b], a, tt, ones)
        add(landing_of[a], landing_of[b], a, tt, ones)
    return (np.concatenate(us), np.concatenate(vs), np.concatenate(ts), np.concatenate(fs))


def _rss_gb() -> str:
    """Current and peak resident memory of this process, for the build log."""
    fields = {}
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith(("VmRSS", "VmHWM")):
                k, v = line.split(":")
                fields[k] = int(v.split()[0]) / 1e6
    return f"{fields.get('VmRSS', 0):.1f}GB, peak {fields.get('VmHWM', 0):.1f}GB"


def _gather(chunks: list[list], i: int) -> np.ndarray:
    """Concatenate field i across batches, freeing each batch's copy as we go."""
    out = np.concatenate([c[i] for c in chunks])
    for c in chunks:
        c[i] = None
    return out


@njit(cache=True)
def _landmasses(n, eu, ev, ef):
    """Weakly connected components over non-ferry edges (union-find); each
    node's label is its component's root node."""
    parent = np.arange(n, dtype=np.int32)
    for i in range(eu.shape[0]):
        if ef[i]:
            continue
        a, b = eu[i], ev[i]
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        while parent[b] != b:
            parent[b] = parent[parent[b]]
            b = parent[b]
        if a != b:
            parent[max(a, b)] = min(a, b)
    for v in range(n):
        r = v
        while parent[r] != r:
            r = parent[r]
        parent[v] = r
    return parent


WALK_LINK_MAX_M = 2_000.0
WALK_KMH = 5.0


def _walk_links(targets, node_lat, node_lon, snap_nodes, cell_start, lat0, lon0, n_rows, n_cols):
    """(road node, target, walking seconds) linking each target node from the
    nearest snap-eligible node within ``WALK_LINK_MAX_M``."""
    us, vs, ts = [], [], []
    for x in targets:
        lat, lon = float(node_lat[x]), float(node_lon[x])
        r0 = int((lat - lat0) / SNAP_CELL_DEG)
        c0 = int((lon - lon0) / SNAP_CELL_DEG)
        cand = [snap_nodes[cell_start[r * n_cols + c]:cell_start[r * n_cols + c + 1]]
                for r in range(max(r0 - 1, 0), min(r0 + 2, n_rows))
                for c in range(max(c0 - 1, 0), min(c0 + 2, n_cols))]
        nodes = np.concatenate(cand) if cand else np.zeros(0, np.int32)
        if not len(nodes):
            continue
        d = _haversine_np(lat, lon, node_lat[nodes].astype(np.float64),
                          node_lon[nodes].astype(np.float64))
        k = int(np.argmin(d))
        if d[k] <= WALK_LINK_MAX_M:
            us.append(nodes[k])
            vs.append(x)
            ts.append(d[k] / (WALK_KMH / 3.6))
    return (np.array(us, np.int32), np.array(vs, np.int32), np.array(ts, np.float32))


def _haversine_np(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    a = (np.sin((p2 - p1) / 2) ** 2
         + np.cos(p1) * np.cos(p2) * np.sin(np.radians(lon2 - lon1) / 2) ** 2)
    return 2 * EARTH_RADIUS_M * np.arcsin(np.sqrt(np.minimum(a, 1.0)))


def build(pbf: str, db_path: str, out_dir: str, with_locations: bool = False,
          min_component_nodes: int = MIN_COMPONENT_NODES, model: dict | None = None,
          countries_geojson: str | None = None) -> dict:
    """``model`` overrides the default speed model (same shape as ``default_model()``,
    optionally with per-country ``groups``). ``countries_geojson`` (Natural Earth
    admin-0) gives each road a country, needed for a model with country groups."""
    global _TABLES, _COUNTRIES
    model = model or default_model()
    if model.get("country_groups") and not countries_geojson:
        raise ValueError("a model with country_groups needs countries_geojson")
    _COUNTRIES = load_country_grid(countries_geojson) if countries_geojson else None
    codes = _COUNTRIES[0] if _COUNTRIES else None
    _TABLES = _model_tables(model, codes)
    t0 = time.time()

    def log(msg: str) -> None:
        print(f"[{time.time() - t0:7.1f}s] {msg}  ({_rss_gb()})", flush=True)

    # Write to a temp dir, then swap in, so a running app never sees a half-written graph.
    out = Path(out_dir)
    tmp = out.with_name(out.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)

    controls = read_controls(pbf)
    log(f"{len(controls[0]):,} traffic lights, stop and give way signs, and crossings")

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
    chunks: list[list] = []
    piece_base = 0
    for (ids, lat, lon, offsets, speed, oneway, ferry,
         w_cls, *_) in iter_way_batches(pbf, with_locations):
        multi = _ensure_size(multi, int(ids.max()))
        cut = _cut_with_delays(ids, lat, lon, offsets, speed, oneway, ferry, multi, controls,
                               model)
        p_u, p_v, p_t, p_ow, p_ferry, p_coords = cut[:6]
        p_way = cut[10]
        p_foot = w_cls[p_way] == CLASS_ID["foot_ferry"]
        # Copies, not views: _cut_ways' outputs are slices of per-node scratch
        # arrays several times longer than the piece count, and a view keeps
        # the whole scratch array alive (GBs over a continent).
        chunks.append([p_u.copy(), p_v.copy(), p_t.astype(np.float32), p_ow.copy(),
                       p_ferry.copy(), p_coords.astype(np.float32), p_foot])
        del cut
        piece_base += len(p_u)
    # Pass 3 cuts the ways again and needs the bitmap; park it on disk meanwhile
    # rather than holding it through assembly (the build's memory peak).
    np.save(tmp / "_multi.npy", multi)
    del multi
    log(f"pass 2: {piece_base:,} road pieces")

    p_u, p_v, p_t, p_ow, p_ferry, p_coords, p_foot = (_gather(chunks, i) for i in range(7))
    del chunks

    # OSM ids -> dense node ids, with coordinates
    # (Sorted in place and looked up by binary search, rather than
    # np.unique(return_inverse=True), whose temporaries add ~5GB at continent
    # scale - this is the build's memory peak.)
    node_osm = np.concatenate([p_u, p_v])
    node_osm.sort()
    first = np.ones(len(node_osm), bool)
    first[1:] = node_osm[1:] != node_osm[:-1]
    node_osm = node_osm[first]
    del first
    n = len(node_osm)
    pu = np.searchsorted(node_osm, p_u).astype(np.int32)
    del p_u
    pv = np.searchsorted(node_osm, p_v).astype(np.int32)
    del p_v
    log("dense node ids")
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
    np.save(tmp / "_density.npy", _junction_density(qy[order], qx[order], node_lat))
    del order, rank, qy, qx

    # Passenger-ferry landings: each end of a passenger ferry gets an extra
    # node at the same place whose only edges out are onward passenger
    # ferries. The ferry leads to the landing, not the road network there, so
    # a search can reach the landing (and the island hotspots attached to it)
    # but can't drive on - there's no car on the far side.
    n_road = n
    land_at = np.unique(np.concatenate([pu[p_foot], pv[p_foot]]))
    landing_of = np.full(n_road, -1, np.int32)
    landing_of[land_at] = n_road + np.arange(len(land_at), dtype=np.int32)
    n = n_road + len(land_at)
    node_lat = np.concatenate([node_lat, node_lat[land_at]])
    node_lon = np.concatenate([node_lon, node_lon[land_at]])
    node_osm = np.concatenate([node_osm, -node_osm[land_at]])  # negative = landing

    # Directed edges, deduplicated (keep fastest), no self-loops
    eu, ev, ew, ef = directed_edges(pu, pv, p_t, p_ow, p_ferry, p_foot, landing_of)
    eu, ev, ew, ef, indptr = _csr_edges(eu, ev, ew, ef, n)
    log(f"graph: {n:,} nodes, {len(eu):,} directed edges")

    # Snap eligibility: nodes in reasonably large strongly connected components
    g = csr_matrix((np.ones(len(eu), np.float32), ev, indptr), shape=(n, n))
    _, labels = connected_components(g, directed=True, connection="strong")
    del g
    sizes = np.bincount(labels)
    eligible = sizes[labels] >= min_component_nodes
    eligible[n_road:] = False  # landings: no car there, never snap an origin to one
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
    # int32 halves the planet grid (~26M cells); offsets index snap_nodes (< 2^31).
    cell_start = np.searchsorted(cell, np.arange(n_rows * n_cols + 1)).astype(np.int32)

    # Ferries often start at a pier or footpath rather than on a drivable road,
    # which would leave them unreachable. Link each ferry terminal that isn't on
    # the main road network from the nearest road node within walking distance.
    terminals = np.unique(np.concatenate([pu[p_ferry], pv[p_ferry]])).astype(np.int32)
    loose = terminals[~eligible[terminals]]
    conn_u, conn_v, conn_t = _walk_links(loose, node_lat, node_lon, snap_nodes, cell_start,
                                         lat0, lon0, n_rows, n_cols)
    conn_t = conn_t + np.float32(FERRY_WAIT_S)  # boarding at the end of the walk
    if len(conn_u):
        # A few hundred new edges: insert them in place (rows stay sorted by
        # target) rather than re-sorting every edge, which would add GBs to
        # the build's memory peak.
        new_road = ~np.isin(conn_v, ev[np.isin(eu, conn_u)])  # skip existing pairs
        conn_u, conn_v, conn_t = conn_u[new_road], conn_v[new_road], conn_t[new_road]
        at = np.array([indptr[r] + np.searchsorted(ev[indptr[r]:indptr[r + 1]], x)
                       for r, x in zip(conn_u, conn_v, strict=True)], np.int64)
        o = np.lexsort((conn_v, conn_u, at))  # same insertion point: by row, then target
        at, conn_u, conn_v, conn_t = at[o], conn_u[o], conn_v[o], conn_t[o]
        eu, ev = np.insert(eu, at, conn_u), np.insert(ev, at, conn_v)
        ew, ef = np.insert(ew, at, conn_t), np.insert(ef, at, 0)
        row_len = np.diff(indptr)
        np.add.at(row_len, conn_u.astype(np.int64), 1)
        indptr = np.concatenate([[0], np.cumsum(row_len)])
    log(f"ferries: {len(terminals):,} terminals, {len(land_at):,} passenger-only landings, "
        f"{len(conn_u):,} walking links to terminals off the road network")
    # Landmasses: nodes connected by road (or a walk to a pier), not by ferry.
    # A hotspot only counts as on an island - reached through its ferry
    # terminal - if that terminal is on a different landmass from its road.
    landmass = _landmasses(n, eu, ev, ef)

    n_edges = len(eu)
    np.save(tmp / "indptr.npy", indptr)
    np.save(tmp / "indices.npy", ev.astype(np.int32))
    np.save(tmp / "weights.npy", ew.astype(np.float32))
    np.save(tmp / "edge_ferry.npy", ef)
    np.save(tmp / "landmass.npy", landmass.astype(np.int32))
    # Reversed graph (every edge flipped): a search from a destination over it
    # gives each node's drive time *to* that destination, respecting one-ways.
    # Needed for along-route search (detour = t(o->h) + t(h->d) - t(o->d)).
    ro = np.argsort(ev, kind="stable")
    rev_indptr = np.zeros(n + 1, np.int64)
    np.add.at(rev_indptr, ev.astype(np.int64) + 1, 1)
    np.save(tmp / "rev_indptr.npy", np.cumsum(rev_indptr))
    np.save(tmp / "rev_indices.npy", eu[ro].astype(np.int32))
    np.save(tmp / "rev_weights.npy", ew[ro].astype(np.float32))
    # Ferry flags in the reversed order, so the way back from a stop reports
    # its ferries too.
    np.save(tmp / "rev_edge_ferry.npy", ef[ro])
    del ro, rev_indptr, indptr, eu, ev, ew, ef
    np.save(tmp / "node_lat.npy", node_lat)
    np.save(tmp / "node_lon.npy", node_lon)
    np.save(tmp / "snap_nodes.npy", snap_nodes)
    np.save(tmp / "snap_cell_start.npy", cell_start)
    np.save(tmp / "_node_osm.npy", node_osm)
    # Pass 3 re-reads every way (GBs per batch at its peak); what it still
    # needs per node is now on disk, so map it back from there instead of
    # holding ~2GB more in memory at continent scale.
    del snap_nodes, cell_start
    node_lat = np.load(tmp / "node_lat.npy", mmap_mode="r")
    node_lon = np.load(tmp / "node_lon.npy", mmap_mode="r")
    node_osm = np.load(tmp / "_node_osm.npy", mmap_mode="r")
    landmass = np.load(tmp / "landmass.npy", mmap_mode="r")

    # Pass 3: hotspot road positions - the nearest point on a usable piece
    # (both ends in a snap-eligible component, not a ferry). Done after the
    # component analysis so a hotspot whose very nearest road is an isolated
    # fragment (e.g. a park's internal drives) lands on the next road instead.
    piece_ok = eligible[pu] & eligible[pv] & ~p_ferry
    del eligible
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
    a_country = np.zeros(n_pieces, np.uint16)
    a_ferry_s = np.full(n_pieces, -1.0, np.float32)
    a_controls = np.zeros((n_pieces, len(CONTROLS)), np.uint8)
    a_curves = np.zeros((n_pieces, len(CURVE_MAX_KMH)), np.uint8)
    for (ids, lat, lon, offsets, speed, oneway, ferry,
         w_cls, w_maxspeed, w_cap, w_country) in iter_way_batches(pbf, with_locations):
        cut = _cut_with_delays(ids, lat, lon, offsets, speed, oneway, ferry, multi, controls,
                               model)
        n_batch_pieces = len(cut[0])
        pt_piece, pt_t, pt_lat, pt_lon, p_way, p_len, p_controls, p_curves = cut[6:]
        sl = slice(piece_base, piece_base + n_batch_pieces)
        a_cls[sl] = w_cls[p_way]
        a_maxspeed[sl] = w_maxspeed[p_way]
        a_cap[sl] = w_cap[p_way]
        a_country[sl] = w_country[p_way]
        a_len[sl] = p_len
        a_controls[sl], a_curves[sl] = p_controls, p_curves
        # Crossing time from the ferry's duration tag (-1: none, use ferry_kmh).
        a_ferry_s[sl] = np.where(cut[4] & (ferry[p_way] > 0), cut[2], -1.0)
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

    # Nearest ferry terminal, the other kind of access point, for island
    # hotspots. Without it, a hotspot on an island with no roads would attach
    # to a road across the water.
    land_node = np.full(len(hs_id), -1, np.int32)
    land_d = np.full(len(hs_id), np.inf)
    if len(terminals):
        chord, near = cKDTree(_xyz(node_lat[terminals].astype(np.float64),
                                   node_lon[terminals].astype(np.float64))).query(
            hs_xyz, k=1, distance_upper_bound=max_chord, workers=-1)
        found = np.isfinite(chord)
        land_node[found] = terminals[near[found]]
        land_d[found] = chord[found]

    has_road = best_piece >= 0
    has = has_road | (land_node >= 0)
    bp = np.where(has_road, best_piece, 0)[has]
    road = has_road[has]
    hs_out = {
        "locality_id": hs_id[has],
        "u": np.where(road, pu[bp], -1).astype(np.int32),
        "v": np.where(road, pv[bp], -1).astype(np.int32),
        "tu": np.where(road, best_t[has], 0).astype(np.float32),
        "tv": np.where(road, (p_t[bp] - best_t[has]).clip(min=0), 0).astype(np.float32),
        "bwd": road & (p_ow[bp] == 0),
        "snap_m": (best_d[has] * EARTH_RADIUS_M).astype(np.float32),  # inf if no road
        "land": land_node[has],  # nearest ferry terminal, -1 if none
        "land_sink": np.where(land_node[has] >= 0,
                              landing_of[np.maximum(land_node[has], 0)], -1).astype(np.int32),
        "land_m": (land_d[has] * EARTH_RADIUS_M).astype(np.float32),  # inf if none
        # The terminal is on another landmass than the road (or there's no road).
        "land_other_landmass": ~road | (landmass[np.maximum(land_node[has], 0)]
                                        != landmass[pu[bp]]),
        "road_landmass": np.where(road, landmass[pu[bp]], -1).astype(np.int32),
    }
    log(f"pass 3: {has.sum():,} of {len(hs_id):,} hotspots within "
        f"{MAX_HOTSPOT_SNAP_M / 1000:.0f} km of a road ({has_road.sum():,}) or "
        f"ferry terminal ({(land_node >= 0).sum():,})")
    np.savez(tmp / "hotspots.npz", **hs_out)

    meta = {
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source_pbf": Path(pbf).name,
        "n_nodes": int(n),
        "n_edges": int(n_edges),
        "n_hotspots": int(has.sum()),
        "snap_grid": {"lat0": lat0, "lon0": lon0, "cell_deg": SNAP_CELL_DEG,
                      "n_rows": n_rows, "n_cols": n_cols},
        "model": {**model, "ferry_wait_s": FERRY_WAIT_S, "ferry_min_kmh": FERRY_MIN_KMH,
                  "min_component_nodes": min_component_nodes},
        "countries_source": Path(countries_geojson).name if countries_geojson else None,
    }
    (tmp / "meta.json").write_text(json.dumps(meta, indent=2))
    # Not part of the graph. (node_osm stays readable: the mapping outlives the name.)
    (tmp / "_node_osm.npy").unlink()
    density = np.load(tmp / "_density.npy")
    (tmp / "_density.npy").unlink()
    if out.exists():
        shutil.rmtree(out)
    tmp.rename(out)

    # Build-machine-only artifacts (not needed or shipped at runtime): graph node
    # index -> OSM node id, so new hotspots can later be snapped along roads and
    # matched to this graph without rebuilding it.
    artifacts = out.with_name(out.name + "-build-artifacts")
    artifacts.mkdir(parents=True, exist_ok=True)
    np.save(artifacts / "node_osm_ids.npy", node_osm)
    del node_osm
    for name, arr in {"piece_u": pu, "piece_v": pv, "piece_oneway": p_ow, "piece_ferry": p_ferry,
                      "piece_t": p_t, "piece_len_m": a_len, "piece_class": a_cls,
                      "piece_maxspeed": a_maxspeed, "piece_cap": a_cap,
                      "piece_country": a_country, "piece_ferry_s": a_ferry_s,
                      "piece_controls": a_controls, "piece_curves": a_curves,
                      # The denser end's: how built-up the area is.
                      "piece_density": np.maximum(density[pu], density[pv])}.items():
        np.save(artifacts / f"{name}.npy", arr)
    np.save(artifacts / "node_landing.npy", landing_of)  # road node -> its landing, or -1
    # Walking links to ferry terminals (not road pieces; reweighting keeps them).
    np.savez(artifacts / "walk_links.npz", u=conn_u, v=conn_v, t=conn_t)
    # Rows align with hotspots.npz; piece -1 = no road position (landing only).
    np.savez(artifacts / "hotspot_pieces.npz", locality_id=hs_id[has],
             piece=np.where(road, bp, -1),
             frac=np.where(road, best_t[has] / np.maximum(p_t[bp], 1e-6), 0).astype(np.float32))
    (artifacts / "meta.json").write_text(json.dumps(
        {"graph_built_at": meta["built_at"], "source_pbf": meta["source_pbf"],
         "classes": CLASSES, "countries": codes or [""], "controls": CONTROLS,
         "curve_max_kmh": CURVE_MAX_KMH}, indent=2))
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
    ap.add_argument("--countries", help="Natural Earth admin-0 countries GeoJSON (needed for a "
                                        "model with country groups; see country_grid.py)")
    ap.add_argument("--no-shortcuts", action="store_true",
                    help="leave out the last step, prepare_shortcuts.py")
    args = ap.parse_args(argv)
    model = None
    if args.model:
        # A model file may give only some keys (e.g. just country groups).
        model = {**default_model(), **json.loads(Path(args.model).read_text())}
    build(args.pbf, args.db, args.out, with_locations=args.with_locations, model=model,
          countries_geojson=args.countries)
    if not args.no_shortcuts:
        import prepare_shortcuts  # needs the app's requirements too

        prepare_shortcuts.prepare(args.out)


if __name__ == "__main__":
    main()
