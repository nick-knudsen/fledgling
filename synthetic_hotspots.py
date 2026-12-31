"""Synthetic hotspots: clusters of personal locations that behave like hotspots.

The hotspot tables only use checklists from eBird hotspots, so birds seen
mostly at personal locations disappear (Vermont's Upland Sandpipers along Gore
Road in Highgate, for one). This stage finds places where many birders log
their own personal locations close together and turns each into a synthetic
hotspot with its own frequency numbers.

1. Collapse personal-location checklists to one row per personal location,
   with its coordinates, the name its owner typed and its observers.
2. Cluster those locations with HDBSCAN (haversine distance), one county at a
   time and in parallel. Clusters never cross a county line: the pipeline
   processes regions in county-sized pieces at the finest, and a hotspot has
   to live in one piece. So tiles need no overlap or stitching; a spot right on
   a county line is split, and each side stands or falls on its own.
3. Keep a cluster only if at least `min_observers` different observers logged
   it and no one of them logged most of it (privacy, and signal), and only if
   it is compact (`max_radius_km`).
4. Name it from the names birders typed when enough of them agree, else from
   OpenStreetMap reverse geocoding when a geocoder is configured, else from its
   coordinates. Every synthetic hotspot is flagged `synthetic` so the app can
   tag it as unofficial.
5. Compare each cluster with the nearest real hotspot in its county (distance,
   and Jaccard overlap of their species lists) and apply `overlap_rule`:
   keep it separate, merge it into that hotspot, or discard it.

Output, in out_dir:
- members.parquet: (member_locality_id, target_locality_id, target_locality,
  target_latitude, target_longitude, synthetic) - which personal locations
  frequency_data_pipeline folds into which hotspot
- clusters.parquet: one row per cluster found, with the numbers behind every
  decision (for EDA and for checking a build)

A synthetic hotspot's locality_id is minus the smallest personal locality_id
in it, so it is negative (never an eBird id) and mostly stable between builds.
"""

import logging
import math
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

log = logging.getLogger("ebird_pipeline")

EARTH_RADIUS_KM = 6371.0088
DENSITY_KM = 2.5  # how far around a hotspot the density of locations is measured
MIN_REACH_KM = 0.2
OVERLAP_RULES = ("keep", "merge", "discard")


@dataclass(frozen=True)
class SyntheticConfig:
    # A cluster needs this many distinct observers to become a hotspot.
    min_observers: int = 10
    # A cluster is dropped if one observer logged more than this share of its
    # checklists: mostly someone's home, which a few others visited. 1 turns
    # this off.
    max_observer_share: float = 0.5
    # Only an observer's checklists without company count towards that share, so
    # a guide who shares every checklist with guests doesn't get a lodge dropped.
    # False counts shared (group) checklists too.
    solo_observer_share: bool = True
    # A personal location is left out altogether, of real hotspots too, if it
    # looks like a busy home: at least home_checklists checklists, more than
    # home_observer_share of them by one observer, who was stationary for at
    # least home_stationary_share of theirs (regular walks and patches are
    # mostly travelling). home_checklists = 0 turns this off.
    home_checklists: int = 200
    home_observer_share: float = 0.9
    home_stationary_share: float = 0.8
    # HDBSCAN settings, in distinct (rounded) coordinates.
    min_cluster_size: int = 10
    min_samples: int | None = None
    # Clusters closer than this are merged rather than split further, so a
    # tight group of pins isn't broken into small pieces.
    cluster_selection_epsilon_km: float = 0.25
    # Locations farther than this from a cluster's median position are trimmed
    # from it, then clusters whose 90th-percentile distance from their centre
    # is still larger are dropped: a town's worth of backyards is not a
    # birding spot.
    max_radius_km: float = 1.5
    # Coordinates are rounded to this many decimals before clustering, so
    # several pins on one spot count once (4 decimals is ~10 m).
    coord_decimals: int = 4
    # Real hotspots count as clusters already: before clustering, each personal
    # location within hotspot_km of the nearest real hotspot in its county joins
    # it, and only the rest are clustered. No minimum number of pins or observers
    # applies. 0 turns this off.
    hotspot_km: float = 1.0
    # If set, that distance shrinks where locations are dense (towns), to about
    # what would hold this many of them; hotspot_km is then the most it can be.
    hotspot_density_pins: int = 25
    # If set, a location also joins a hotspot this far away when their names
    # share a word that is rare in the county and used around one place.
    hotspot_name_km: float = 0.0
    rare_word_share: float = 0.01
    # If set, a cleanup pass after clustering (see clean_up): no pin joins a
    # hotspot farther away than this in it.
    cleanup_km: float = 1.0
    # What to do with a cluster whose nearest real hotspot is within
    # overlap_km: keep it as its own synthetic hotspot, merge it into that
    # hotspot (only if their species lists' Jaccard similarity is at least
    # merge_min_jaccard; otherwise keep), or discard it. Open until the EDA.
    overlap_rule: str = "keep"
    overlap_km: float = 1.0
    merge_min_jaccard: float = 0.5
    # Jaccard similarity is computed for clusters with a hotspot this close,
    # for the rule and for the EDA report.
    jaccard_km: float = 2.0
    # A typed name is used when this many observers, and this share of the
    # cluster's observers, used it (after normalizing).
    name_min_observers: int = 3
    name_min_share: float = 0.4
    # Process pool size for clustering; 1 runs in this process.
    workers: int = max(1, (os.cpu_count() or 2) - 1)
    # Locations read into Python per batch (bounds memory for the world build).
    # A batch holds whole tiles, and the biggest have about 50,000.
    batch_locations: int = 100_000

    def __post_init__(self):
        if self.overlap_rule not in OVERLAP_RULES:
            raise ValueError(f"overlap_rule must be one of {OVERLAP_RULES}, "
                             f"got {self.overlap_rule!r}")


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

# The tile a location is clustered in: its county, else its state, else its
# country. It matches how ebird_pipeline subdivides regions, so a cluster and
# any hotspot it merges into always land in the same piece.
_TILE = ("COALESCE(NULLIF(ANY_VALUE(county_code), ''), NULLIF(ANY_VALUE(state_code), ''), "
         "ANY_VALUE(country_code))")


_PLACE_COLUMNS = ("latitude", "longitude", "locality", "country", "country_code", "state",
                  "state_code", "county", "county_code")


def personal_locations_sql(source_sql: str) -> str:
    """One row per personal location. observer_checklists[i] is how many
    checklists observers[i] has there; a group checklist counts for each of its
    observers, but once in `checklists`; observer_solo_checklists leaves group
    checklists out. stationary_share is the share of its
    busiest observer's checklists that were stationary counts."""
    return f"""
    SELECT
        locality_id,
        ANY_VALUE(latitude) AS latitude,
        ANY_VALUE(longitude) AS longitude,
        ANY_VALUE(locality) AS locality,
        ANY_VALUE(tile) AS tile,
        ANY_VALUE(country) AS country,
        ANY_VALUE(state) AS state,
        ANY_VALUE(county) AS county,
        COALESCE(LIST(observer_id ORDER BY observer_id)
            FILTER (WHERE observer_id IS NOT NULL), []) AS observers,
        COALESCE(LIST(alone + LEN(outings) ORDER BY observer_id)
            FILTER (WHERE observer_id IS NOT NULL), []) AS observer_checklists,
        COALESCE(LIST(alone ORDER BY observer_id)
            FILTER (WHERE observer_id IS NOT NULL), []) AS observer_solo_checklists,
        (SUM(alone) + LEN(LIST_DISTINCT(FLATTEN(LIST(outings)))))::BIGINT AS checklists,
        COALESCE(ARG_MAX(stationary / copies, (alone + LEN(outings), -observer_id))
            FILTER (WHERE observer_id IS NOT NULL), 0) AS stationary_share
    FROM (
        SELECT
            locality_id, observer_id,
            ANY_VALUE(latitude) AS latitude,
            ANY_VALUE(longitude) AS longitude,
            ANY_VALUE(locality) AS locality,
            {_TILE} AS tile,
            ANY_VALUE(country) AS country,
            ANY_VALUE(state) AS state,
            ANY_VALUE(county) AS county,
            COUNT(DISTINCT sampling_id) FILTER (WHERE group_id IS NULL) AS alone,
            COALESCE(LIST(DISTINCT group_id) FILTER (WHERE group_id IS NOT NULL), []) AS outings,
            COUNT(DISTINCT sampling_id) AS copies,
            COUNT(DISTINCT sampling_id) FILTER (WHERE protocol = 'Stationary') AS stationary
        FROM ({source_sql})
        WHERE locality_type = 'P' AND locality_id IS NOT NULL
            AND latitude IS NOT NULL AND longitude IS NOT NULL
        GROUP BY locality_id, observer_id
    )
    GROUP BY locality_id
    """


# Personal locations summarized at once (see collect_personal).
COLLECT_LOCATIONS = 250_000


def collect_personal(con, source_sql: str, chunk_locations: int = COLLECT_LOCATIONS) -> None:
    """Create the `personal` table: personal_locations_sql over source_sql, in
    memory that doesn't grow with it.

    The lists that query builds can't spill to disk, so over every sighting at
    once it goes far past the memory limit. Here the sightings are first cut
    down to one narrow row per checklist, which can spill, and the lists are
    then built for some of the locations at a time."""
    con.execute(f"""CREATE OR REPLACE TABLE personal_visits AS
        SELECT DISTINCT locality_id, observer_id, sampling_id, group_id,
            protocol IS NOT DISTINCT FROM 'Stationary' AS stationary
        FROM ({source_sql})
        WHERE locality_type = 'P' AND locality_id IS NOT NULL
            AND latitude IS NOT NULL AND longitude IS NOT NULL""")
    # DISTINCT, not ANY_VALUE per location: grouped text can spill, aggregated
    # text can't. A location with two spellings gets two rows, which is
    # harmless: personal_locations_sql counts distinct checklists.
    con.execute(f"""CREATE OR REPLACE TABLE personal_places AS
        SELECT DISTINCT locality_id, {", ".join(_PLACE_COLUMNS)}
        FROM ({source_sql})
        WHERE locality_type = 'P' AND locality_id IS NOT NULL
            AND latitude IS NOT NULL AND longitude IS NOT NULL""")
    (places,) = con.execute("SELECT COUNT(*) FROM personal_places").fetchone()
    log.info(f"  Read their checklists; listing observers for {places:,} rows")
    chunks = max(1, math.ceil(places / chunk_locations))
    for i in range(chunks):
        part = f"""SELECT v.*, p.* EXCLUDE (locality_id), 'P' AS locality_type,
                CASE WHEN stationary THEN 'Stationary' END AS protocol
            FROM personal_visits v JOIN personal_places p USING (locality_id)
            WHERE v.locality_id % {chunks} = {i} AND p.locality_id % {chunks} = {i}"""
        con.execute(("CREATE OR REPLACE TABLE personal AS " if i == 0 else "INSERT INTO personal ")
                    + personal_locations_sql(part))
    con.execute("DROP TABLE personal_visits; DROP TABLE personal_places")


def busy_home_sql(config: SyntheticConfig) -> str:
    """A condition on personal_locations_sql's rows: this looks like a busy home."""
    if not config.home_checklists:
        return "false"
    return (f"(checklists >= {config.home_checklists} AND stationary_share >= "
            f"{config.home_stationary_share} AND COALESCE(LIST_MAX(observer_checklists), 0) > "
            f"{config.home_observer_share} * checklists)")


def hotspot_locations_sql(source_sql: str) -> str:
    return f"""
    SELECT
        locality_id,
        AVG(latitude)::DOUBLE AS latitude,
        AVG(longitude)::DOUBLE AS longitude,
        ANY_VALUE(locality) AS locality,
        {_TILE} AS tile
    FROM ({source_sql})
    WHERE locality_type = 'H' AND locality_id IS NOT NULL
        AND latitude IS NOT NULL AND longitude IS NOT NULL
    GROUP BY locality_id
    """


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------

def haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle distance in km (numpy-friendly)."""
    lat1, lon1, lat2, lon2 = (np.radians(np.asarray(x, dtype=np.float64))
                              for x in (lat1, lon1, lat2, lon2))
    a = (np.sin((lat2 - lat1) / 2) ** 2
         + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


def cluster_points(lat: np.ndarray, lon: np.ndarray, config: SyntheticConfig) -> np.ndarray:
    """HDBSCAN labels for points (-1 = noise), with clusters closer than
    cluster_selection_epsilon_km merged.

    The merge is done here rather than with HDBSCAN's own
    cluster_selection_epsilon, which crashes on NumPy 2.4 and later
    (scikit-learn 1.10's epsilon search converts a one-element array to a
    scalar, which those NumPy versions refuse)."""
    if len(lat) < max(config.min_cluster_size, 2):
        return np.full(len(lat), -1)
    from sklearn.cluster import HDBSCAN  # pipeline-only dependency

    points = np.radians(np.column_stack([lat, lon]))
    model = HDBSCAN(
        min_cluster_size=config.min_cluster_size,
        min_samples=config.min_samples,
        metric="euclidean",
        allow_single_cluster=True,
    )
    # HDBSCAN compares nearly every pair of points, so it gets them as points on
    # a unit sphere: the straight line between two is the great-circle distance
    # to well under a millimetre at these scales, without its trigonometry.
    lat_r, lon_r = points.T
    labels = model.fit_predict(np.column_stack([
        np.cos(lat_r) * np.cos(lon_r), np.cos(lat_r) * np.sin(lon_r), np.sin(lat_r)]))
    return merge_close_clusters(points, labels,
                                config.cluster_selection_epsilon_km / EARTH_RADIUS_KM)


def merge_close_clusters(points: np.ndarray, labels: np.ndarray, eps: float) -> np.ndarray:
    """Join everything HDBSCAN's cluster_selection_epsilon would treat as one
    cluster: each cluster stays whole, points within eps of each other are
    linked (single linkage), and every linked group that holds a clustered
    point becomes one cluster, its noise points included. Groups of noise
    alone stay noise. points are (lat, lon) in radians, eps in radians;
    labels are renumbered from 0."""
    if eps <= 0 or not (labels >= 0).any():
        return labels
    from sklearn.neighbors import BallTree  # pipeline-only dependency

    parent = np.arange(len(points))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = int(parent[i])
        return i

    # Each HDBSCAN cluster stays whole (the straggler trim deals with far members).
    first_of: dict[int, int] = {}
    for i, label in enumerate(labels.tolist()):
        if label >= 0:
            root, other = find(first_of.setdefault(label, i)), find(i)
            if other != root:
                parent[other] = root
    neighbours = BallTree(points, metric="haversine").query_radius(points, r=eps)
    for i, near in enumerate(neighbours):
        root = find(i)
        for j in near:
            other = find(int(j))
            if other != root:
                parent[other] = root
    roots = np.array([find(i) for i in range(len(points))])
    clustered_roots = sorted(set(roots[labels >= 0].tolist()))
    order = {root: n for n, root in enumerate(clustered_roots)}
    return np.array([order.get(int(r), -1) for r in roots])


def _cluster_tile(args: tuple[np.ndarray, np.ndarray, np.ndarray, SyntheticConfig]
                  ) -> list[np.ndarray]:
    """Cluster one tile's locations. Returns arrays of member locality_ids."""
    ids, lat, lon, config = args
    scale = 10 ** config.coord_decimals
    keys = np.round(lat * scale).astype(np.int64) * 10_000_000 + np.round(lon * scale).astype(
        np.int64)
    uniq, inverse = np.unique(keys, return_inverse=True)
    # One point per rounded coordinate, at the first location's position.
    first = np.zeros(len(uniq), dtype=np.int64)
    first[inverse[::-1]] = np.arange(len(keys))[::-1]
    labels = cluster_points(lat[first], lon[first], config)
    point_label = labels[inverse]
    clusters = []
    for label in np.unique(labels):
        if label < 0:
            continue
        mask = point_label == label
        # Trim stragglers HDBSCAN attached from far away.
        dist = haversine_km(np.median(lat[mask]), np.median(lon[mask]), lat[mask], lon[mask])
        members = ids[mask][dist <= config.max_radius_km]
        if len(members):
            clusters.append(members)
    return clusters


_PRIVATE_NAME = re.compile(
    r"\b(home|house|yard|backyard|my|our|apartment|apt|condo|porch|deck|window|"
    r"residence|property|parents?|mom|dad|grandma|grandpa)\b", re.IGNORECASE)
_ADDRESS = re.compile(r"^\s*\d+[a-z]?\s+\w")  # "12 Main St": a street address
_COORDS = re.compile(r"\(?\s*-?\d{1,3}\.\d+\s*,\s*-?\d{1,3}\.\d+\s*\)?")
_ABBREVIATIONS = {
    "road": "rd", "street": "st", "avenue": "ave", "drive": "dr", "lane": "ln",
    "highway": "hwy", "route": "rt", "rte": "rt", "boulevard": "blvd", "court": "ct",
    "north": "n", "south": "s", "east": "e", "west": "w", "mount": "mt", "saint": "st",
    "and": "&",
}


def clean_name(name: str | None) -> str:
    """A typed name without coordinates eBird or apps append."""
    return re.sub(r"\s+", " ", _COORDS.sub("", name or "")).strip(" ,-")


def normalize_name(name: str | None) -> str | None:
    """A key under which spellings of one place name match, or None for a name
    that shouldn't be shown (empty, an address, or about someone's home)."""
    cleaned = clean_name(name)
    if not cleaned or _PRIVATE_NAME.search(cleaned) or _ADDRESS.match(cleaned):
        return None
    words = re.sub(r"[^\w&]+", " ", cleaned.lower().replace("&", " & ")).split()
    key = " ".join(_ABBREVIATIONS.get(w, w) for w in words)
    return key or None


def name_votes(names: Iterable[str | None], observers: Iterable[Iterable[int]]
               ) -> tuple[str | None, int]:
    """The typed name the most observers used (after normalizing), in its
    commonest spelling, and how many observers used it. (None, 0) when no
    member location has a usable typed name."""
    by_key: dict[str, set[int]] = {}
    spellings: dict[str, Counter] = {}
    for name, obs in zip(names, observers, strict=True):
        key = normalize_name(name)
        if key is None:
            continue
        obs_set = set(obs)
        by_key.setdefault(key, set()).update(obs_set)
        spellings.setdefault(key, Counter())[clean_name(name)] += max(1, len(obs_set))
    if not by_key:
        return None, 0
    key, obs = max(by_key.items(), key=lambda kv: (len(kv[1]), kv[0]))
    return spellings[key].most_common(1)[0][0], len(obs)


def name_is_agreed(top_observers: int, total_observers: int, config: SyntheticConfig) -> bool:
    """The naming rule: at least name_min_observers observers, and at least
    name_min_share of the cluster's observers, typed the same name."""
    return (top_observers >= config.name_min_observers
            and top_observers >= config.name_min_share * total_observers)


def agreed_name(names: Iterable[str | None], observers: Iterable[Iterable[int]],
                total_observers: int, config: SyntheticConfig) -> str | None:
    """The typed name enough of a cluster's observers agree on, or None.

    names[i] is the name of a member location and observers[i] its observers.
    """
    name, top = name_votes(names, observers)
    return name if name is not None and name_is_agreed(top, total_observers, config) else None


def naming_summary(clusters: pd.DataFrame, config: SyntheticConfig) -> dict[str, pd.DataFrame]:
    """How the clusters that become synthetic hotspots get their names: from
    the typed names of their personal locations, or from the geocoder
    (Nominatim) because those don't agree. Also how a looser or stricter rule
    would change the split, and examples of each. Needs the top_name and
    top_name_observers columns; calls no geocoder."""
    kept = clusters[clusters["action"] == "keep"] if "action" in clusters else clusters
    top = kept["top_name_observers"].fillna(0).astype(int)
    total = kept["n_observers"].astype(int)
    agreed = np.array([name_is_agreed(t, n, config) for t, n in zip(top, total, strict=True)],
                      dtype=bool)  # also when nothing was kept
    kept = kept.assign(agreed=agreed, top_share=(top / total).round(2))
    split = pd.DataFrame([
        {"named by": "typed names agree", "clusters": int(kept["agreed"].sum())},
        {"named by": "needs Nominatim: no typed name", "clusters":
            int((~kept["agreed"] & kept["top_name"].isna()).sum())},
        {"named by": "needs Nominatim: typed names disagree", "clusters":
            int((~kept["agreed"] & kept["top_name"].notna()).sum())},
    ])
    grid = []
    for min_obs in (2, 3, 4, 5):
        row: dict[str, object] = {"min observers": min_obs}
        for share in (0.3, 0.4, 0.5, 0.6):
            rule = SyntheticConfig(name_min_observers=min_obs, name_min_share=share)
            row[f"share {share}"] = sum(name_is_agreed(t, n, rule)
                                        for t, n in zip(top, total, strict=True))
        grid.append(row)
    show = ["locality_id", "county", "n_observers", "n_checklists", "top_name",
            "top_name_observers", "top_share"]
    busiest = kept.sort_values("n_checklists", ascending=False)
    return {
        "split": split,
        "rule_grid": pd.DataFrame(grid),
        "agreed_examples": busiest[busiest["agreed"]][show].head(10),
        "nominatim_examples": busiest[~busiest["agreed"]][show].head(10),
    }


def summarize_cluster(members: pd.DataFrame, config: SyntheticConfig) -> dict:
    """Numbers and name for one cluster's member locations."""
    weights = members["checklists"].to_numpy(dtype=np.float64)
    lat = float(np.average(members["latitude"], weights=weights))
    lon = float(np.average(members["longitude"], weights=weights))
    dist = haversine_km(lat, lon, members["latitude"], members["longitude"])
    observers, who = np.unique(
        np.concatenate([np.asarray(o, dtype=np.int64) for o in members["observers"]]),
        return_inverse=True)
    counted = "observer_solo_checklists" if config.solo_observer_share else "observer_checklists"
    each = np.concatenate([np.asarray(n, dtype=np.int64) for n in members[counted]])
    first = members.iloc[0]
    return {
        "locality_id": -int(members["locality_id"].min()),
        "latitude": lat,
        "longitude": lon,
        "tile": first["tile"],
        "country": first["country"],
        "state": first["state"],
        "county": first["county"],
        "n_locations": len(members),
        "n_observers": len(observers),
        "n_checklists": int(weights.sum()),
        # The most by one observer that count towards max_observer_share.
        "top_observer_checklists": int(np.bincount(who, weights=each).max(initial=0)),
        "radius_km": float(np.quantile(dist, 0.9)),
        "typed_name": agreed_name(members["locality"], members["observers"], len(observers),
                                  config),
        # The best candidate even when it falls short of the rule, so the EDA
        # can show how many clusters a looser rule would name.
        **dict(zip(("top_name", "top_name_observers"),
                   name_votes(members["locality"], members["observers"]), strict=True)),
    }


# ---------------------------------------------------------------------------
# Joining real hotspots
# ---------------------------------------------------------------------------

# "US-VT-Swanton-Missisquoi NWR - 44.96x-73.17": an eBird app's default name.
_REGION_PREFIX = re.compile(r"^[A-Z]{2}-[A-Z0-9]{1,3}-[^-]+-(?=.)")


def _name_words(name: str | None) -> set[str]:
    """The words of a place's own name, for matching: up to the first comma,
    bracket or dash, which is where eBird's names go on to the town, region or
    coordinates, without numbers. Neighbours are added run together, so "Sand
    Bar" matches "Sandbar"."""
    text = _REGION_PREFIX.sub("", clean_name(name)).split("--")[-1].strip(" -")
    head = re.sub(r"['’]", "", re.split(r",|\(|\s[-–]\s", text)[0].lower())
    words = [_ABBREVIATIONS.get(w, w) for w in re.sub(r"[^\w&]+", " ", head).split()
             if not any(c.isdigit() for c in w)]
    return set(words) | {a + b for a, b in zip(words, words[1:], strict=False)}


def telling_words(names: list[set[str]], lat: np.ndarray, lon: np.ndarray,
                  words: set[str], config: SyntheticConfig) -> dict[str, float]:
    """The given words that point to one place in this tile, with their weights.

    names are the words of each location's name. A telling word is rare (in at
    most rare_word_share of the names) and tight (at least half of the locations
    using it are within hotspot_name_km of their median position), so "delta"
    tells and "park", "rd" or a town's name don't, in any language and without a
    list of places. The weight is its inverse document frequency."""
    used: dict[str, list[int]] = {}
    for i, name in enumerate(names):
        for w in name & words:
            used.setdefault(w, []).append(i)
    weights = {}
    for w, idx in used.items():
        if len(idx) > max(3, config.rare_word_share * len(names)):
            continue
        a, b = lat[idx], lon[idx]
        if np.median(haversine_km(np.median(a), np.median(b), a, b)) <= config.hotspot_name_km:
            weights[w] = math.log(len(names) / len(idx))
    return weights


def hotspot_reach_km(hotspots: np.ndarray, tree, config: SyntheticConfig) -> np.ndarray:
    """How far each hotspot (lat, lon in radians) takes in locations. With
    hotspot_density_pins it shrinks where locations are dense: the radius of a
    circle that would hold that many at the average density within
    DENSITY_KM, between MIN_REACH_KM and hotspot_km."""
    if not config.hotspot_density_pins:
        return np.full(len(hotspots), config.hotspot_km)
    around = tree.query_radius(hotspots, r=DENSITY_KM / EARTH_RADIUS_KM, count_only=True)
    reach = DENSITY_KM * np.sqrt(config.hotspot_density_pins / np.maximum(around, 1))
    return np.clip(reach, min(MIN_REACH_KM, config.hotspot_km), config.hotspot_km)


def assign_to_hotspots(locations: pd.DataFrame, hotspots: pd.DataFrame,
                       config: SyntheticConfig) -> pd.DataFrame:
    """The personal locations of one tile that join one of its real hotspots:
    (member_locality_id, hotspot_id, km, by_name). A location joins the nearest
    hotspot if it is within that one's reach, so without names each hotspot's
    locations stay in its own area. With hotspot_name_km, a hotspot whose name
    shares telling words with the location's comes first: the one with the most
    weight, then the nearest."""
    columns = ["member_locality_id", "hotspot_id", "km", "by_name"]
    if max(config.hotspot_km, config.hotspot_name_km) <= 0 or hotspots.empty or locations.empty:
        return pd.DataFrame(columns=columns)
    from sklearn.neighbors import BallTree

    at = np.radians(locations[["latitude", "longitude"]].to_numpy(np.float64))
    hotspots_at = np.radians(hotspots[["latitude", "longitude"]].to_numpy(np.float64))
    tree = BallTree(hotspots_at, metric="haversine")
    dist, idx = tree.query(at, k=1)
    chosen, km = idx[:, 0], dist[:, 0] * EARTH_RADIUS_KM
    reach = hotspot_reach_km(
        hotspots_at, BallTree(at, metric="haversine") if config.hotspot_density_pins else None,
        config)
    joins = km <= reach[chosen]
    by_name = np.zeros(len(at), dtype=bool)

    if config.hotspot_name_km > 0:
        names = [_name_words(n) for n in locations["locality"]]
        hotspot_names = [_name_words(n) for n in hotspots["locality"]]
        weights = telling_words(names, np.degrees(at[:, 0]), np.degrees(at[:, 1]),
                                set().union(*hotspot_names), config)
        told = [name & weights.keys() for name in hotspot_names]
        candidates = np.flatnonzero([not name.isdisjoint(weights) for name in names])
        if len(candidates):
            near, near_dist = tree.query_radius(
                at[candidates], r=config.hotspot_name_km / EARTH_RADIUS_KM, return_distance=True)
            for i, hs, ds in zip(candidates.tolist(), near, near_dist, strict=True):
                best = None
                for h, d in zip(hs.tolist(), ds.tolist(), strict=True):
                    shared = names[i] & told[h]
                    if shared:
                        rank = (-sum(weights[w] for w in sorted(shared)), d)
                        if best is None or rank < best[0]:
                            best = (rank, h, d)
                if best is not None:
                    chosen[i], km[i] = best[1], best[2] * EARTH_RADIUS_KM
                    joins[i] = by_name[i] = True

    return pd.DataFrame({
        "member_locality_id": locations["locality_id"].to_numpy()[joins],
        "hotspot_id": hotspots["locality_id"].to_numpy()[chosen[joins]],
        "km": km[joins], "by_name": by_name[joins]})


def clean_up(by_id: pd.DataFrame, clusters: list[tuple[dict, np.ndarray]],
             hotspots: pd.DataFrame, config: SyntheticConfig
             ) -> tuple[pd.DataFrame, list[tuple[dict, np.ndarray]]]:
    """Give a tile's real hotspots the locations clustering left closer to them.

    A clustered location leaves its cluster if a hotspot is closer than the
    cluster's centre. That moves the centre, so it is repeated until none
    leaves. Then every location outside a cluster that is still good enough to
    keep (it left, its cluster was dropped, or it was never in one) joins its
    nearest hotspot if that is within cleanup_km, and otherwise goes unused.
    Except from a cluster that is mostly one observer's: those go unused, or a
    busy home would swamp the hotspot next to it.
    Clusters are judged again on what they have left, and go if that is under
    min_cluster_size locations.
    by_id is the tile's locations no hotspot has yet, indexed by locality_id.
    Returns (assign_to_hotspots' rows for the new joins, clusters)."""
    from sklearn.neighbors import BallTree

    tree = BallTree(np.radians(hotspots[["latitude", "longitude"]].to_numpy(np.float64)),
                    metric="haversine")
    dist, idx = tree.query(np.radians(by_id[["latitude", "longitude"]].to_numpy(np.float64)), k=1)
    km = pd.Series(dist[:, 0] * EARTH_RADIUS_KM, index=by_id.index)
    within = km <= config.cleanup_km
    joins = within.copy()  # everything in reach, except what a kept cluster holds on to
    left = []
    for summary, ids in clusters:
        members = by_id.loc[ids]
        lat, lon, weights = (members[c].to_numpy(np.float64)
                             for c in ("latitude", "longitude", "checklists"))
        real_km, near = km.loc[ids].to_numpy(), within.loc[ids].to_numpy()

        def settle(stay: np.ndarray, lat=lat, lon=lon, weights=weights,
                   real_km=real_km) -> np.ndarray:
            """Which of these locations are left once no hotspot is closer to
            any of them than their centre (summarize_cluster's)."""
            while stay.any():
                own = haversine_km(np.average(lat[stay], weights=weights[stay]),
                                   np.average(lon[stay], weights=weights[stay]), lat, lon)
                closer = stay & (real_km < own)
                if not closer.any():
                    break
                stay = stay & ~closer
            return stay

        for remaining in (ids[settle(np.ones(len(ids), dtype=bool))], ids[settle(~near)]):
            if len(remaining) < config.min_cluster_size:
                continue
            if len(remaining) < len(ids):
                summary = summarize_cluster(by_id.loc[remaining], config)
            if drop_reason(summary, config) in (None, "mostly_one_observer"):
                joins.loc[remaining] = False
                left.append((summary, remaining))
                break
        else:
            if len(remaining) >= config.min_cluster_size:
                left.append((summary, remaining))  # dropped later, by decide
    taken = joins.to_numpy()
    return pd.DataFrame({
        "member_locality_id": by_id.index.to_numpy()[taken],
        "hotspot_id": hotspots["locality_id"].to_numpy()[idx[taken, 0]],
        "km": km.to_numpy()[taken], "by_name": False}), left


def _process_tile(args: tuple[pd.DataFrame, pd.DataFrame, SyntheticConfig]
                  ) -> tuple[pd.DataFrame, list[tuple[dict, np.ndarray]]]:
    """One worker's job: give a tile's `personal` rows to its real hotspots,
    then cluster the rest and summarize each cluster. Returns the locations
    that joined a hotspot, and (summary, member locality_ids) per cluster."""
    locations, hotspots, config = args
    joined = assign_to_hotspots(locations, hotspots, config)
    if len(joined):
        locations = locations[~locations["locality_id"].isin(joined["member_locality_id"])]
    tile_clusters = _cluster_tile((
        locations["locality_id"].to_numpy(), locations["latitude"].to_numpy(np.float64),
        locations["longitude"].to_numpy(np.float64), config))
    by_id = locations.set_index("locality_id", drop=False)
    clusters = [(summarize_cluster(by_id.loc[ids], config), ids) for ids in tile_clusters]
    if config.cleanup_km > 0 and len(hotspots) and len(locations):
        more, clusters = clean_up(by_id, clusters, hotspots, config)
        joined = more if joined.empty else pd.concat([joined, more], ignore_index=True)
    return joined, clusters


# ---------------------------------------------------------------------------
# Naming fallback
# ---------------------------------------------------------------------------

def nominatim_geocoder(url: str, min_interval_s: float = 1.0
                       ) -> Callable[[float, float], str | None]:
    """A reverse geocoder against a Nominatim-compatible /reverse endpoint.

    The public nominatim.openstreetmap.org allows at most one request a second
    and no bulk jobs, so a world build needs a self-hosted server or a paid
    provider; pass its URL. Returns "<road or park>, <town>" or None.
    """
    import httpx

    client = httpx.Client(headers={"User-Agent": "fledgling-pipeline"}, timeout=30)
    last = [0.0]

    def geocode(lat: float, lon: float) -> str | None:
        wait = min_interval_s - (time.monotonic() - last[0])
        if wait > 0:
            time.sleep(wait)
        last[0] = time.monotonic()
        try:
            resp = client.get(url, params={"lat": lat, "lon": lon, "format": "jsonv2",
                                           "zoom": 17, "addressdetails": 1})
            resp.raise_for_status()
            address = resp.json().get("address", {})
        except Exception as e:  # a failed lookup falls back to coordinates
            log.warning(f"  Reverse geocoding {lat:.4f},{lon:.4f} failed: {e}")
            return None
        feature = next((address[k] for k in ("leisure", "park", "nature_reserve", "road")
                        if address.get(k)), None)
        town = next((address[k] for k in ("village", "town", "hamlet", "city", "municipality")
                     if address.get(k)), None)
        return ", ".join(p for p in (feature, town) if p) or None

    return geocode


def coordinate_name(lat: float, lon: float) -> str:
    return f"Unnamed spot ({lat:.4f}, {lon:.4f})"


# ---------------------------------------------------------------------------
# Overlap with real hotspots
# ---------------------------------------------------------------------------

def nearest_hotspots(clusters: pd.DataFrame, hotspots: pd.DataFrame) -> pd.DataFrame:
    """Add nearest_hotspot_id, nearest_hotspot and nearest_km: the closest real
    hotspot in the same tile (county), if any."""
    from sklearn.neighbors import BallTree

    out = clusters.copy()
    out["nearest_hotspot_id"] = pd.array([pd.NA] * len(out), dtype="Int64")
    out["nearest_hotspot"] = pd.Series([None] * len(out), dtype=object)
    out["nearest_km"] = np.nan
    for tile, group in out.groupby("tile", sort=False):
        candidates = hotspots[hotspots["tile"] == tile]
        if candidates.empty:
            continue
        tree = BallTree(np.radians(candidates[["latitude", "longitude"]].to_numpy()),
                        metric="haversine")
        dist, idx = tree.query(np.radians(group[["latitude", "longitude"]].to_numpy()), k=1)
        nearest = candidates.iloc[idx[:, 0]]
        out.loc[group.index, "nearest_hotspot_id"] = nearest["locality_id"].to_numpy()
        out.loc[group.index, "nearest_hotspot"] = nearest["locality"].to_numpy()
        out.loc[group.index, "nearest_km"] = dist[:, 0] * EARTH_RADIUS_KM
    return out


def species_jaccard(con, source_sql: str, pairs: pd.DataFrame,
                    members: pd.DataFrame) -> pd.Series:
    """Jaccard similarity of each cluster's species list (from its member
    locations) and its nearest hotspot's. pairs: (locality_id, nearest_hotspot_id)
    of clusters; members: (cluster_id, member_locality_id). Indexed by cluster id."""
    if pairs.empty:
        return pd.Series(dtype=np.float64)
    con.register("_pairs", pairs)
    con.register("_members", members[members["cluster_id"].isin(pairs["locality_id"])])
    try:
        rows = con.execute(f"""
            WITH obs AS (
                SELECT DISTINCT locality_type, locality_id, common_name FROM ({source_sql})
                WHERE locality_id IN (SELECT member_locality_id FROM _members)
                   OR locality_id IN (SELECT nearest_hotspot_id FROM _pairs)
            ),
            cluster_species AS (
                SELECT DISTINCT m.cluster_id, o.common_name
                FROM obs o JOIN _members m ON o.locality_id = m.member_locality_id
                WHERE o.locality_type = 'P'
            ),
            hotspot_species AS (
                SELECT DISTINCT p.locality_id AS cluster_id, o.common_name
                FROM obs o JOIN _pairs p ON o.locality_id = p.nearest_hotspot_id
                WHERE o.locality_type = 'H'
            ),
            both_lists AS (
                SELECT cluster_id, common_name, COUNT(*) AS lists
                FROM (SELECT * FROM cluster_species UNION ALL SELECT * FROM hotspot_species)
                GROUP BY ALL
            )
            SELECT cluster_id, COUNT(*) FILTER (WHERE lists = 2) / COUNT(*) AS jaccard
            FROM both_lists GROUP BY cluster_id
        """).fetchall()
    finally:
        con.unregister("_pairs")
        con.unregister("_members")
    return pd.Series({cid: j for cid, j in rows}, dtype=np.float64)


def drop_reason(row, config: SyntheticConfig) -> str | None:
    """Why a cluster isn't good enough to be a hotspot, or None if it is."""
    if row["n_observers"] < config.min_observers:
        return "too_few_observers"
    if row["top_observer_checklists"] > config.max_observer_share * row["n_checklists"]:
        return "mostly_one_observer"
    if row["radius_km"] > config.max_radius_km:
        return "too_spread_out"
    return None


def decide(row, config: SyntheticConfig) -> str:
    """keep | merge | discard, or drop_reason's answer, for one cluster."""
    if reason := drop_reason(row, config):
        return reason
    near = not math.isnan(row["nearest_km"]) and row["nearest_km"] <= config.overlap_km
    if not near or config.overlap_rule == "keep":
        return "keep"
    if config.overlap_rule == "discard":
        return "discard"
    jaccard = row["jaccard"]
    return "merge" if not math.isnan(jaccard) and jaccard >= config.merge_min_jaccard else "keep"


# ---------------------------------------------------------------------------
# Stage
# ---------------------------------------------------------------------------

def _tile_batches(tile_counts: list[tuple[str, int]], limit: int) -> list[list[str]]:
    batches: list[list[str]] = [[]]
    size = 0
    for tile, count in tile_counts:
        if batches[-1] and size + count > limit:
            batches.append([])
            size = 0
        batches[-1].append(tile)
        size += count
    return [b for b in batches if b]


@contextmanager
def worker_pool(config: SyntheticConfig) -> Iterator[ProcessPoolExecutor | None]:
    """The clustering processes, already running, or None for one worker.

    Forked workers (Linux) keep the memory this process had when they started,
    so start them while it is small. Forked after the locations were collected,
    they held on to 0.7 GB between them."""
    # Imported here so the workers inherit scikit-learn instead of each loading
    # it, which can take over 10 s on a slow disk.
    import sklearn.cluster  # noqa: F401
    import sklearn.neighbors  # noqa: F401

    if config.workers <= 1:
        yield None
        return
    with ProcessPoolExecutor(config.workers) as pool:
        pool.submit(int).result()  # they start with the first job, not before
        yield pool


def cluster_tiles(con, config: SyntheticConfig, hotspots: pd.DataFrame,
                  pool: ProcessPoolExecutor | None) -> pd.DataFrame:
    """Give the `personal` locations in con to the real hotspots they belong to
    (see SyntheticConfig.hotspot_km) and cluster the rest, leaving out busy
    homes. Returns the clusters. The world has millions of locations, so which
    ended up where goes to tables in con: cluster_members (cluster_id,
    member_locality_id) and joined_locations, assign_to_hotspots' rows for
    every tile."""
    con.execute("""
        CREATE OR REPLACE TABLE cluster_members (cluster_id BIGINT, member_locality_id BIGINT);
        CREATE OR REPLACE TABLE joined_locations (
            member_locality_id BIGINT, hotspot_id BIGINT, km DOUBLE, by_name BOOLEAN);""")
    tile_counts = con.execute(
        f"SELECT tile, COUNT(*) FROM personal WHERE NOT {busy_home_sql(config)} "
        "GROUP BY tile ORDER BY tile").fetchall()
    batches = _tile_batches(tile_counts, config.batch_locations)
    summaries = []
    tile_hotspots = dict(list(hotspots.groupby("tile")))
    for b, tiles in enumerate(batches, 1):
        df = con.execute(
            "SELECT * FROM personal WHERE tile IN (SELECT UNNEST(?::VARCHAR[])) "
            f"AND NOT {busy_home_sql(config)} ORDER BY tile, locality_id", [tiles]).fetchdf()
        jobs = [(g, tile_hotspots.get(tile, hotspots.iloc[:0]), config)
                for tile, g in df.groupby("tile", sort=False)]
        member_ids, joined = [], []
        results = pool.map(_process_tile, jobs) if pool else map(_process_tile, jobs)
        for tile_joined, tile_clusters in results:
            if len(tile_joined):
                joined.append(tile_joined)
            for summary, ids in tile_clusters:
                summaries.append(summary)
                member_ids.append(ids)
        if member_ids:
            clustered = summaries[-len(member_ids):]
            _append(con, "cluster_members", pd.DataFrame({
                "cluster_id": np.repeat(
                    np.array([s["locality_id"] for s in clustered], dtype=np.int64),
                    [len(ids) for ids in member_ids]),
                "member_locality_id": np.concatenate(member_ids)}))
        if joined:
            _append(con, "joined_locations", pd.concat(joined, ignore_index=True))
        log.info(f"  Clustered batch {b}/{len(batches)} ({len(tiles)} tiles, "
                 f"{len(df):,} locations): {len(summaries):,} clusters so far")
    return pd.DataFrame(summaries, columns=[
        "locality_id", "latitude", "longitude", "tile", "country", "state", "county",
        "n_locations", "n_observers", "n_checklists", "top_observer_checklists", "radius_km",
        "typed_name", "top_name", "top_name_observers"])


def _append(con, table: str, rows: pd.DataFrame) -> None:
    con.register("_rows", rows)
    con.execute(f"INSERT INTO {table} BY NAME SELECT * FROM _rows")
    con.unregister("_rows")


def find_clusters(con, config: SyntheticConfig, hotspots: pd.DataFrame
                  ) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """cluster_tiles, for a region small enough to hold: (clusters, members,
    joined), the last two being its tables."""
    with worker_pool(config) as pool:
        clusters = cluster_tiles(con, config, hotspots, pool)
    return (clusters, *(con.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchdf()
                        for t in ("cluster_members", "joined_locations")))


def _share_of(memory_limit: str, share: float) -> str:
    """A share of a DuckDB memory limit such as "2GB"."""
    match = re.fullmatch(r"\s*([\d.]+)\s*([a-zA-Z]+)\s*", memory_limit)
    if not match:
        raise ValueError(f"Can't read the memory limit {memory_limit!r}")
    return f"{float(match[1]) * share:g}{match[2]}"


def build_synthetic_hotspots(
    source_sql: str, out_dir: str | Path, config: SyntheticConfig | None = None,
    geocoder: Callable[[float, float], str | None] | None = None,
    memory_limit: str = "2GB", temp_dir: str = "data/tmp",
) -> pd.DataFrame:
    """Run the stage over an observation source and write members.parquet and
    clusters.parquet to out_dir. Returns the clusters.

    memory_limit is for the whole stage. DuckDB gets half of it, since it also
    uses memory it doesn't count, and less while Python and its workers are
    clustering."""
    config = config or SyntheticConfig()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    os.makedirs(temp_dir, exist_ok=True)
    scratch = Path(temp_dir) / "synthetic_scratch.duckdb"
    scratch.unlink(missing_ok=True)
    workers = ExitStack()
    pool = workers.enter_context(worker_pool(config))  # before anything uses memory
    con = duckdb.connect(str(scratch))
    try:
        con.execute(f"SET temp_directory = '{temp_dir}'; "
                    f"SET memory_limit = '{_share_of(memory_limit, 0.5)}'; "
                    "SET preserve_insertion_order = false;")
        log.info("Synthetic hotspots: collecting personal locations...")
        collect_personal(con, source_sql)
        con.execute(f"CREATE TABLE hotspot_locs AS {hotspot_locations_sql(source_sql)}")
        n_personal, n_homes = con.execute(
            f"SELECT COUNT(*), COUNT(*) FILTER (WHERE {busy_home_sql(config)}) FROM personal"
        ).fetchone() or (0, 0)
        log.info(f"  {n_personal:,} personal locations, {n_homes:,} left out as busy homes")

        hotspots = con.execute("SELECT * FROM hotspot_locs ORDER BY locality_id").fetchdf()
        con.execute(f"SET memory_limit = '{_share_of(memory_limit, 0.2)}'")
        clusters = cluster_tiles(con, config, hotspots, pool)
        workers.close()
        con.execute(f"DROP TABLE personal; SET memory_limit = '{_share_of(memory_limit, 0.5)}'")
        clusters = nearest_hotspots(clusters, hotspots)
        close = clusters[clusters["nearest_km"] <= config.jaccard_km]
        pairs = close[["locality_id", "nearest_hotspot_id"]].astype("int64")
        members = con.execute("SELECT * FROM cluster_members").fetchdf()
        jaccard = species_jaccard(con, source_sql, pairs, members)
        del members
        clusters["jaccard"] = clusters["locality_id"].map(jaccard).astype(np.float64)
        clusters["action"] = [decide(row, config) for _, row in clusters.iterrows()]

        # Names, only for clusters that become synthetic hotspots.
        clusters["name"] = clusters["typed_name"]
        clusters["name_source"] = ["typed" if pd.notna(n) else None
                                   for n in clusters["typed_name"]]
        for i in clusters.index[(clusters["action"] == "keep") & clusters["name"].isna()]:
            lat = float(clusters.at[i, "latitude"])  # type: ignore[arg-type]
            lon = float(clusters.at[i, "longitude"])  # type: ignore[arg-type]
            name = geocoder(lat, lon) if geocoder else None
            clusters.at[i, "name"] = name or coordinate_name(lat, lon)
            clusters.at[i, "name_source"] = "geocoded" if name else "coordinates"

        con.register("_clusters", clusters.drop(columns=["typed_name"]))
        con.execute(f"COPY _clusters TO '{out_dir / 'clusters.parquet'}' (FORMAT parquet)")
        con.execute(f"COPY ({MEMBER_MAPPING_SQL}) TO '{out_dir / 'members.parquet'}' "
                    "(FORMAT parquet)")
        n_joined, n_joined_to, n_by_name = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT hotspot_id), COUNT(*) FILTER (WHERE by_name) "
            "FROM joined_locations").fetchone() or (0, 0, 0)
        (out_dir / "config.txt").write_text(
            "\n".join(f"{k} = {v}" for k, v in asdict(config).items()) + "\n")
    finally:
        workers.close()
        con.close()
        scratch.unlink(missing_ok=True)
    counts = clusters["action"].value_counts().to_dict()
    log.info(f"  Synthetic hotspots: {counts.get('keep', 0):,} kept, "
             f"{counts.get('merge', 0):,} merged into hotspots, "
             f"{counts.get('discard', 0):,} discarded near hotspots, "
             f"{counts.get('too_few_observers', 0):,} with too few observers, "
             f"{counts.get('mostly_one_observer', 0):,} mostly one observer, "
             f"{counts.get('too_spread_out', 0):,} too spread out")
    if config.hotspot_km or config.hotspot_name_km:
        log.info(f"  {n_joined:,} personal locations joined {n_joined_to:,} "
                 f"real hotspots before clustering, {n_by_name:,} by name")
    return clusters


# Where each personal location went: from the clusters (_clusters), cluster_tiles'
# two tables and the real hotspots (hotspot_locs).
MEMBER_MAPPING_SQL = """
    SELECT member_locality_id::BIGINT AS member_locality_id,
        target_locality_id::BIGINT AS target_locality_id,
        target_locality::VARCHAR AS target_locality,
        target_latitude::FLOAT AS target_latitude,
        target_longitude::FLOAT AS target_longitude,
        synthetic
    FROM (
        SELECT m.member_locality_id, c.locality_id AS target_locality_id,
            c.name AS target_locality, c.latitude AS target_latitude,
            c.longitude AS target_longitude, true AS synthetic
        FROM cluster_members m JOIN _clusters c ON c.locality_id = m.cluster_id
        WHERE c.action = 'keep'
        UNION ALL
        SELECT m.member_locality_id, h.locality_id, h.locality, h.latitude, h.longitude, false
        FROM cluster_members m JOIN _clusters c ON c.locality_id = m.cluster_id
            JOIN hotspot_locs h ON h.locality_id = c.nearest_hotspot_id
        WHERE c.action = 'merge'
        UNION ALL
        SELECT j.member_locality_id, h.locality_id, h.locality, h.latitude, h.longitude, false
        FROM joined_locations j JOIN hotspot_locs h ON h.locality_id = j.hotspot_id
    )
"""
