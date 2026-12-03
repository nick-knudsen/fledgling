"""Coarse country lookup for road pieces, from Natural Earth admin-0 polygons.

The drive-time speed model can vary by country (``country_groups`` in the
model JSON). The builder needs the country of every way; a raster of country
indices at ``CELL_DEG`` resolution is plenty for that (a road a few km from a
border may get its neighbour's speeds) and is a constant-time lookup.

Input is Natural Earth's public-domain 1:10m admin-0 countries as GeoJSON::

    curl -LO https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson/ne_10m_admin_0_countries.geojson

Index 0 means no country (sea, or a territory without an ISO code); its roads
use the model's default speeds.
"""

import json
from pathlib import Path

import numpy as np
from numba import njit

CELL_DEG = 0.05
N_ROWS = int(round(180 / CELL_DEG))
N_COLS = int(round(360 / CELL_DEG))
COAST_DILATE_CELLS = 3  # ~15km at the equator


def _iso2(props: dict) -> str | None:
    for key in ("ISO_A2_EH", "ISO_A2"):
        code = props.get(key)
        if code and code != "-99":
            return str(code)
    return None


@njit(cache=True)
def _fill_polygon(grid, value, xs, ys, ring_start):
    """Even-odd scanline fill of one polygon (outer ring + holes) at cell centres.

    ``xs``/``ys`` are all rings' vertices in grid units, rings delimited by
    ``ring_start`` (closed rings: last vertex == first).
    """
    n_rows, n_cols = grid.shape
    y_min, y_max = ys.min(), ys.max()
    r0 = max(int(np.floor(y_min - 0.5)) + 1, 0)
    r1 = min(int(np.floor(y_max - 0.5)), n_rows - 1)
    if r1 < r0:
        return
    crossings = np.empty(64, np.float64)
    for r in range(r0, r1 + 1):
        yc = r + 0.5
        k = 0
        for ring in range(ring_start.shape[0] - 1):
            for i in range(ring_start[ring], ring_start[ring + 1] - 1):
                y1, y2 = ys[i], ys[i + 1]
                if (y1 <= yc) != (y2 <= yc):
                    x = xs[i] + (yc - y1) / (y2 - y1) * (xs[i + 1] - xs[i])
                    if k == crossings.shape[0]:
                        grown = np.empty(k * 2, np.float64)
                        grown[:k] = crossings
                        crossings = grown
                    crossings[k] = x
                    k += 1
        c = np.sort(crossings[:k])
        for j in range(0, k - 1, 2):
            c0 = max(int(np.ceil(c[j] - 0.5)), 0)
            c1 = min(int(np.floor(c[j + 1] - 0.5)), n_cols - 1)
            for col in range(c0, c1 + 1):
                grid[r, col] = value


def build_country_grid(geojson: str | Path) -> tuple[list[str], np.ndarray]:
    """(codes, grid): ``grid[row, col]`` is an index into ``codes`` ("" = none)."""
    features = json.loads(Path(geojson).read_text())["features"]
    codes = [""]
    index: dict[str, int] = {}
    grid = np.zeros((N_ROWS, N_COLS), np.uint16)
    for f in features:
        code = _iso2(f["properties"])
        geom = f["geometry"]
        if code is None or geom is None:
            continue
        if code not in index:
            index[code] = len(codes)
            codes.append(code)
        polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        for poly in polys:
            rings = [np.asarray(r, np.float64) for r in poly]
            xs = np.concatenate([(r[:, 0] + 180) / CELL_DEG for r in rings])
            ys = np.concatenate([(r[:, 1] + 90) / CELL_DEG for r in rings])
            ring_start = np.cumsum([0] + [len(r) for r in rings]).astype(np.int64)
            _fill_polygon(grid, index[code], xs, ys, ring_start)
            # Cells crossed by the coastline/border but with their centre outside
            # (small islands, narrow coasts) still get the country.
            r = np.clip(ys.astype(np.int64), 0, N_ROWS - 1)
            c = np.clip(xs.astype(np.int64), 0, N_COLS - 1)
            unset = grid[r, c] == 0
            grid[r[unset], c[unset]] = index[code]
    # Grow land a few cells into the sea so coastal roads, piers and causeways
    # whose cell centre is offshore still get a country. np.roll wraps
    # longitude, which is right at the antimeridian.
    for _ in range(COAST_DILATE_CELLS):
        for axis, shift in ((0, 1), (0, -1), (1, 1), (1, -1)):
            nb = np.roll(grid, shift, axis=axis)
            fill = (grid == 0) & (nb != 0)
            grid[fill] = nb[fill]
    return codes, grid


def load_country_grid(geojson: str | Path) -> tuple[list[str], np.ndarray]:
    """``build_country_grid``, cached as ``<geojson>.grid.npz`` beside the input."""
    src = Path(geojson)
    cache = src.with_name(src.name + f".grid{CELL_DEG}.npz")
    if cache.exists() and cache.stat().st_mtime >= src.stat().st_mtime:
        z = np.load(cache)
        return [str(c) for c in z["codes"]], z["grid"]
    codes, grid = build_country_grid(src)
    np.savez_compressed(cache, codes=np.array(codes), grid=grid)
    return codes, grid


def country_at(grid: np.ndarray, lat, lon) -> np.ndarray:
    """Country index for each (lat, lon) - arrays or scalars."""
    r = np.clip(((np.asarray(lat) + 90) / CELL_DEG).astype(np.int64), 0, N_ROWS - 1)
    c = np.clip(((np.asarray(lon) + 180) / CELL_DEG).astype(np.int64), 0, N_COLS - 1)
    return grid[r, c]
