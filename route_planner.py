"""Birding along a route: the best set of stops for a drive within an extra-time budget.

The drive-time side (each hotspot's detour off the direct route) is
``DriveTimeGraph.route_detours``; this module picks the stops. It reuses the
hotspot optimizer's candidates (``load_probability_matrix``) and its greedy
marginal-gain step (``greedy_optimize``), with each hotspot's detour as its cost.

How stops are picked, within a total extra-time budget B:

1. Greedy: repeatedly add the stop with the most expected new targets per added
   minute that still fits.
2. Big stops: greedy per minute undervalues a single far detour that's worth
   it. So the ~20 hotspots with the most expected targets among those costing
   over B/3 are also tried as seeds - each alone, and each pair that fits (no
   more than two can) - with the leftover time filled greedily.
3. The plan with the most expected targets wins.

Stops the user pinned are kept, and their detours come out of the budget
first; stops they removed are left out of the candidates. Detours are added up
stop by stop, as if each were its own trip off the route. Two stops near each
other, off the route in the same direction, really cost less than that.
"""

from dataclasses import dataclass
from datetime import date
from itertools import combinations

import duckdb
import numpy as np

from hotspot_optimizer import (
    DEFAULT_CONFIDENCE,
    SpeciesProb,
    date_range_to_days_of_year,
    greedy_optimize,
    load_probability_matrix,
)

# How many of the expensive hotspots (detour over a third of the budget) are
# tried as seeds, by their own expected targets.
MAX_BIG_SEEDS = 20
# A detour under this many seconds counts as this much when ranking stops by
# targets per minute, so stops right on the route are ranked by targets.
MIN_STOP_SECONDS = 60.0
# Alternatives returned for swapping in.
NUM_ALTERNATIVES = 20


@dataclass
class RouteStop:
    locality: str
    locality_id: int
    latitude: float
    longitude: float
    county: str
    state: str
    detour_seconds: float  # extra drive time for this stop alone
    from_origin_seconds: float  # drive from the origin to here, for ordering stops
    # For a stop in the plan: expected targets lost by dropping it. For an
    # alternative: expected targets added by adding it to the plan.
    added_expected: float
    target_species: list[SpeciesProb]
    pinned: bool = False
    fits: bool = True  # alternative: fits in the time left over


@dataclass
class RoutePlan:
    stops: list[RouteStop]  # in driving order
    total_expected: float
    detour_seconds: float  # sum of the stops' detours
    budget_seconds: float
    num_candidate_hotspots: int
    num_potential_lifers: int
    species_combined_probs: list[SpeciesProb]
    alternatives: list[RouteStop]  # best hotspots not in the plan, by added_expected


def _expected(miss_prob: np.ndarray) -> float:
    return float((1.0 - miss_prob).sum())


def fit_stops(
    prob_matrix: np.ndarray,
    costs: np.ndarray,
    budget: float,
    max_stops: int,
    pinned: list[int] | None = None,
) -> tuple[list[int], np.ndarray]:
    """Pick stops (row indices) within ``budget``: see the module docstring.

    ``pinned`` rows are always included, first in the result. Returns the
    picks and each species' miss probability over the whole plan.
    """
    H, S = prob_matrix.shape
    pinned = list(dict.fromkeys(pinned or []))
    miss0 = np.prod(1.0 - prob_matrix[pinned], axis=0) if pinned else np.ones(S)
    left = budget - float(costs[pinned].sum())
    slots = max_stops - len(pinned)
    available = np.ones(H, dtype=bool)
    available[pinned] = False
    available &= costs <= max(left, 0.0)
    if slots <= 0 or not available.any():
        return pinned, miss0

    def fill(seed: tuple[int, ...]) -> tuple[list[int], np.ndarray]:
        seed_list = list(seed)
        miss = miss0 * np.prod(1.0 - prob_matrix[seed_list], axis=0) if seed else miss0
        avail = available.copy()
        avail[seed_list] = False
        picks, _, miss = greedy_optimize(
            prob_matrix, slots - len(seed), costs=costs,
            budget=left - float(costs[seed_list].sum()), miss_prob=miss,
            available=avail, min_cost=MIN_STOP_SECONDS,
        )
        return seed_list + picks, miss

    best, best_miss = fill(())
    solo = prob_matrix @ miss0
    big = np.flatnonzero(available & (costs > budget / 3))
    big = big[np.argsort(-solo[big], kind="stable")[:MAX_BIG_SEEDS]]
    seeds: list[tuple[int, ...]] = [(int(i),) for i in big]
    if slots >= 2:
        seeds += [(int(i), int(j)) for i, j in combinations(big, 2)
                  if costs[i] + costs[j] <= left]
    for seed in seeds:
        picks, miss = fill(seed)
        if _expected(miss) > _expected(best_miss) + 1e-9:
            best, best_miss = picks, miss
    return pinned + best, best_miss


def _species(probs: np.ndarray, species_list: list[str]) -> list[SpeciesProb]:
    out = [SpeciesProb(name, float(p)) for name, p in zip(species_list, probs, strict=True)
           if p >= 0.001]
    out.sort(key=lambda x: x.probability, reverse=True)
    return out


def plan_route(
    db: duckdb.DuckDBPyConnection,
    life_list_names: list[str],
    start_date: date,
    end_date: date,
    detours: dict[int, tuple[float, float]],
    budget_seconds: float,
    max_stops: int,
    pinned_locality_ids: list[int] | None = None,
    target_species: list[str] | None = None,
    confidence: int = DEFAULT_CONFIDENCE,
) -> RoutePlan:
    """Plan stops for a drive.

    ``detours`` maps each candidate hotspot's locality_id to (detour seconds,
    seconds from the origin), from ``DriveTimeGraph.route_detours``; leave out
    hotspots the user removed. Pinned hotspots that aren't candidates, or have
    no expected targets, are left out.
    """
    days_of_year = date_range_to_days_of_year(start_date, end_date)
    hotspot_info, prob_matrix, species_list = load_probability_matrix(
        db, days_of_year, life_list_names, locality_ids=list(detours),
        target_species=target_species, confidence=confidence,
    )
    if prob_matrix.size == 0:
        return RoutePlan([], 0.0, 0.0, budget_seconds, 0, 0, [], [])

    ids = hotspot_info["locality_id"].to_numpy(dtype=np.int64)
    costs = np.array([detours[int(i)][0] for i in ids])
    row_of = {int(i): r for r, i in enumerate(ids)}
    pinned_ids = set(pinned_locality_ids or [])
    pinned_rows = [row_of[i] for i in pinned_locality_ids or [] if i in row_of]

    picks, miss = fit_stops(prob_matrix, costs, budget_seconds, max_stops, pinned_rows)

    def stop(r: int, added: float, fits: bool = True) -> RouteStop:
        row = hotspot_info.iloc[r]
        lid = int(row["locality_id"])
        return RouteStop(
            locality=row["locality"], locality_id=lid,
            latitude=float(row["latitude"]), longitude=float(row["longitude"]),
            county=row["county"], state=row["state"],
            detour_seconds=float(costs[r]), from_origin_seconds=detours[lid][1],
            added_expected=added, target_species=_species(prob_matrix[r], species_list),
            pinned=lid in pinned_ids, fits=fits,
        )

    # Each stop's worth is what dropping it would lose: the species it alone
    # would still find, given every other stop.
    stops = []
    for r in picks:
        others = [x for x in picks if x != r]
        miss_without = (np.prod(1.0 - prob_matrix[others], axis=0) if others
                        else np.ones(len(species_list)))
        stops.append(stop(r, _expected(miss) - _expected(miss_without)))
    stops.sort(key=lambda s: s.from_origin_seconds)

    used = float(costs[picks].sum()) if picks else 0.0
    gains = prob_matrix @ miss
    gains[picks] = -1.0
    best = [int(r) for r in np.argsort(-gains, kind="stable")[:NUM_ALTERNATIVES]
            if gains[r] > 0]
    alternatives = [stop(r, float(gains[r]), fits=bool(used + costs[r] <= budget_seconds))
                    for r in best]

    combined = _species(1.0 - miss, species_list)
    return RoutePlan(
        stops=stops,
        total_expected=_expected(miss),
        detour_seconds=used,
        budget_seconds=budget_seconds,
        num_candidate_hotspots=len(hotspot_info),
        num_potential_lifers=len(combined),
        species_combined_probs=combined,
        alternatives=alternatives,
    )
