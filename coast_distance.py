"""How far points are out at sea, in km, from GSHHG's full-resolution coastline
(about 180,000 islands), for finding pelagic hotspots by where they are.

The coastline comes in the basemap-data-hires package (91 MB, LGPL), in the
`pipeline` dependency group. Only its data files are read.
"""

from importlib.util import find_spec
from pathlib import Path

import numpy as np
from numba import njit, prange

EARTH_KM = 6371.0
# GSHHG levels that are land against the sea: coasts and the Antarctic ice edge.
# Lakes are left out, so a point on one counts as on land.
SEA_LEVELS = (1, 5)
# Latitude bands that group the coastline's edges, so each point is compared only
# with the edges that cross its latitude.
BANDS_PER_DEGREE = 50
# Coastline edges longer than this get points added, so the nearest point is never
# much further than the nearest edge.
MAX_EDGE_KM = 0.5


def coastline_dir() -> Path | None:
    """Where basemap-data-hires keeps its files, or None if it isn't installed."""
    spec = find_spec("mpl_toolkits")
    for root in (spec.submodule_search_locations or [] if spec else []):
        if (Path(root) / "basemap_data" / "gshhs_f.dat").exists():
            return Path(root) / "basemap_data"
    return None


def load_edges() -> np.ndarray | None:
    """Every sea coastline edge as rows of lon1, lat1, lon2, lat2, or None if the
    coastline isn't installed."""
    folder = coastline_dir()
    if folder is None:
        return None
    points = np.fromfile(folder / "gshhs_f.dat", dtype="<f4").reshape(-1, 2).astype(np.float64)
    parts = []
    for line in (folder / "gshhsmeta_f.dat").read_text().splitlines():
        level, _, _, _, _, start, size, *_ = line.split()
        if int(level) in SEA_LEVELS:
            ring = points[int(start) // 8:(int(start) + int(size)) // 8]
            parts.append(np.hstack([ring, np.roll(ring, -1, axis=0)]))
    return np.concatenate(parts)


def unit_vectors(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    lon, lat = np.radians(lon), np.radians(lat)
    return np.column_stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)])


def _bands(edges: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The edges that cross each latitude band: where each band starts in the
    second array, and the edge numbers."""
    low = np.floor((np.minimum(edges[:, 1], edges[:, 3]) + 90) * BANDS_PER_DEGREE).astype(int)
    high = np.floor((np.maximum(edges[:, 1], edges[:, 3]) + 90) * BANDS_PER_DEGREE).astype(int)
    spans = high - low + 1
    numbers = np.repeat(np.arange(len(edges)), spans)
    first = np.repeat(np.cumsum(spans) - spans, spans)
    bands = low[numbers] + np.arange(len(numbers)) - first
    order = np.argsort(bands, kind="stable")
    starts = np.searchsorted(bands[order], np.arange(180 * BANDS_PER_DEGREE + 2))
    return starts, numbers[order]


@njit(parallel=True)
def _on_land(lon, lat, edges, starts, numbers, bands_per_degree):
    """Whether each point is inside the coastline, by counting the edges due east."""
    out = np.zeros(len(lon), dtype=np.bool_)
    for i in prange(len(lon)):
        band = int(np.floor((lat[i] + 90) * bands_per_degree))
        # Rings near the date line run past 180 degrees, so try each turn.
        for turn in (-360.0, 0.0, 360.0):
            x, inside = lon[i] + turn, False
            for j in range(starts[band], starts[band + 1]):
                x1, y1, x2, y2 = edges[numbers[j]]
                if (y1 > lat[i]) != (y2 > lat[i]) and \
                        x < (x2 - x1) * (lat[i] - y1) / (y2 - y1) + x1:
                    inside = not inside
            if inside:
                out[i] = True
    return out


def km_offshore(lon: np.ndarray, lat: np.ndarray, edges: np.ndarray) -> np.ndarray:
    """Each point's distance to the nearest coast if it is at sea, and 0 on land."""
    from scipy.spatial import cKDTree  # in the pipeline group, like the coastline

    lon, lat = np.asarray(lon, dtype=np.float64), np.asarray(lat, dtype=np.float64)
    starts, numbers = _bands(edges)
    sea = ~_on_land(lon, lat, edges, starts, numbers, BANDS_PER_DEGREE)

    a, b = unit_vectors(edges[:, 0], edges[:, 1]), unit_vectors(edges[:, 2], edges[:, 3])
    pieces = np.ceil(np.linalg.norm(a - b, axis=1) * EARTH_KM / MAX_EDGE_KM).astype(int).clip(1)
    edge = np.repeat(np.arange(len(edges)), pieces)
    step = np.arange(len(edge)) - np.repeat(np.cumsum(pieces) - pieces, pieces)
    part = (step / pieces[edge])[:, None]
    coast = a[edge] * (1 - part) + b[edge] * part
    coast /= np.linalg.norm(coast, axis=1)[:, None]

    out = np.zeros(len(lon))
    chord, _ = cKDTree(coast, balanced_tree=False, compact_nodes=False).query(
        unit_vectors(lon[sea], lat[sea]), workers=-1)
    out[sea] = 2 * EARTH_KM * np.arcsin(chord / 2)
    return out
