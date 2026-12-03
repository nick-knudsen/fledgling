"""Country raster used for per-country speed models."""

import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import country_grid  # noqa: E402


def _feature(code, polygons):
    return {"type": "Feature", "properties": {"ISO_A2_EH": code, "ISO_A2": code},
            "geometry": {"type": "MultiPolygon", "coordinates": polygons}}


def _box(lon0, lat0, lon1, lat1):
    return [[lon0, lat0], [lon1, lat0], [lon1, lat1], [lon0, lat1], [lon0, lat0]]


def _grid(tmp_path, features):
    path = tmp_path / "countries.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    return country_grid.load_country_grid(path)


def test_lookup_with_holes_coasts_and_the_antimeridian(tmp_path):
    codes, grid = _grid(tmp_path, [
        # A country with a lake (hole) in the middle, next to a neighbour.
        _feature("AA", [[_box(0, 0, 10, 10), _box(4, 4, 6, 6)]]),
        _feature("BB", [[_box(10, 0, 20, 10)]]),
        # An island nation straddling 180 degrees, as two polygons.
        _feature("CC", [[_box(179, -18, 180, -16)], [_box(-180, -18, -179, -16)]]),
        # A territory without an ISO code is ignored.
        _feature("-99", [[_box(30, 30, 31, 31)]]),
    ])

    def at(lat, lon):
        return codes[int(country_grid.country_at(grid, lat, lon))]

    assert at(2, 2) == "AA"
    assert at(5, 5) == ""  # middle of the lake (hole)
    assert at(4.1, 5) == "AA"  # lake shore: within the coastal fill
    assert at(5, 15) == "BB"
    assert at(5, 9.99) == "AA" and at(5, 10.05) == "BB"
    assert at(-17, 179.5) == "CC" and at(-17, -179.5) == "CC"
    assert at(5, 30.1) == ""  # open sea
    assert at(5, 20.1) == "BB"  # just offshore: coastal fill
    assert at(30.5, 30.5) == ""


def test_lookup_is_cached(tmp_path):
    codes, grid = _grid(tmp_path, [_feature("AA", [[_box(0, 0, 1, 1)]])])
    assert list(tmp_path.glob("*.npz"))
    codes2, grid2 = country_grid.load_country_grid(tmp_path / "countries.geojson")
    assert codes2 == codes and np.array_equal(grid2, grid)
