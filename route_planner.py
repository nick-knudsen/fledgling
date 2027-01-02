"""Birding along a route: the best stops, and how long to stay at each, within an extra-time budget.

The drive-time side (each hotspot's drive from the origin and on to the
destination) is ``DriveTimeGraph.route_detours``; this module picks the stops.
It reuses the hotspot optimizer's candidates (``load_candidates``) and
its marginal-gain scoring: a species already missed with probability m adds
p * m.

What a plan costs, out of a total extra-time budget B (decisions of Dec 31):

- Driving: the real extra drive of the stops in driving order. A stop is
  priced by its insertion cost against the plan as it stands - the drive in
  and out of it, minus the leg it replaces - so a second stop near the first
  costs only the hop between them. Drive times between hotspots are only
  looked up for hotspots within ``PAIR_RADIUS_M`` of each other; stops further
  apart count as separate trips off the route.
- A flat ``STOP_OVERHEAD_SECONDS`` per stop for parking and gear.
- The time spent birding. Stays aren't fixed: detection odds grow with time,
  fastest at first, so a hotspot whose checklists find a species with
  probability p finds it in t minutes with 1 - (1 - p) ** effort(t), where
  effort(t) = (t / 60) ** 0.525 (``REFERENCE_MINUTES``, ``EFFORT_EXPONENT``).
  The optimizer hands out stay time in ``STAY_CHUNK_MINUTES`` chunks to
  whichever stop gains most.

How stops are picked:

1. Greedy, by expected new targets per minute of the budget, over three kinds
   of step: a new stop (with whichever first stay is best per minute), a pair
   of hotspots near each other as one step (neither may be worth it alone),
   and another chunk of time at a stop already in the plan.
2. Big stops: per-minute greedy undervalues one far detour that's worth it,
   so the hotspots with the most expected targets among those costing over
   B/3 are also tried as seeds, alone and in pairs, with the rest filled
   greedily.
3. The plan with the most expected targets is then improved: leave a stop out
   or swap it for another, hand the time out again, and keep what finds more.

The time limits the number of stops, unless the request sets ``max_stops``. On
trips with time for it, no stay is shorter than 20 minutes (``shortest_stay``),
or plans would mostly be quick looks at many places. Stops the user pinned are
kept, at the stay they set if they set one; stops they removed are left out.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from itertools import combinations
from typing import Protocol, runtime_checkable

import duckdb
import numpy as np

from hotspot_optimizer import (
    DEFAULT_CONFIDENCE,
    Candidates,
    SpeciesProb,
    date_range_to_days_of_year,
    load_candidates,
)

# Parking, getting gear out and back in: added to every stop.
STOP_OVERHEAD_SECONDS = 5 * 60.0
# Stay time is handed out in chunks of this many minutes.
STAY_CHUNK_MINUTES = 10
# The shortest stay suggested. The first minutes at a new place find the most,
# so without one, plans with a lot of time are mostly quick looks.
SHORTEST_STAY_MINUTES = 10
# With this much extra time it's the second one. On real routes that finds about
# as much as 10 minutes does; with less time, it would cost whole stops.
LONG_TRIP_EXTRA_MINUTES = 120
SHORTEST_STAY_LONG_TRIP_MINUTES = 20
# First stays tried for a new stop (multiples of the chunk).
NEW_STOP_STAYS = (10, 20, 30, 40, 60, 90, 120)
MAX_STAY_MINUTES = 180
# A hotspot's probabilities come from its checklists; they're taken as what an
# hour there finds, until the database keeps checklist durations.
REFERENCE_MINUTES = 60.0
# How finding birds slows during a visit: 1 would make every minute as good as
# the first. 0.525 fits species against checklist length best on complete
# checklists from 5,431 hotspots around the world (2015 on). Curves per region,
# family or species fit a little better but hardly change the recommended stops.
EFFORT_EXPONENT = 0.525
# Hotspots this close (straight line) are priced by the drive between them.
PAIR_RADIUS_M = 12_000.0
# The best hotspots by expected targets that may be paired up as one step.
MAX_PAIR_HOTSPOTS = 20
# Candidates kept, by expected targets per minute (and a third as many by
# expected targets alone).
MAX_CANDIDATES = 300
# Over more dates than MANY_DAYS, candidates are first picked from RANKING_DAYS
# of them, twice as many as are kept, and only those get looked up for every
# date. Chances change little from one day to the next.
MANY_DAYS = 14
RANKING_DAYS = 10
# How many of the expensive hotspots (over a third of the budget) are tried as
# seeds alone, and how many of those in pairs.
MAX_BIG_SEEDS = 20
MAX_BIG_PAIR_SEEDS = 8
# After that, stops are swapped for these many others at a time, in this many
# rounds at most.
SWAPS_TRIED = 3
MAX_IMPROVE_ROUNDS = 5
# Alternatives returned for swapping in.
NUM_ALTERNATIVES = 20

class DriveBetween(Protocol):
    """Drive times between nearby hotspots, by locality_id."""

    def __call__(self, a: int, b: int) -> tuple[float, bool] | None:
        """(seconds, crosses a ferry) from a to b; None if unknown (beyond the
        search, or no road)."""

    def prepare(self, lid: int) -> None:
        """A hotspot about to be asked about often, from and to (optional)."""

    def set_nearby(self, nearby: dict[int, list[int]]) -> None:
        """Each hotspot's others it can be asked about with (optional)."""


@runtime_checkable
class CandidateArrays(Protocol):
    """Candidates that have their drive times as arrays at hand: a long route
    has over 100,000."""

    def drive_times(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """locality_ids, seconds from the origin and to the destination."""


@dataclass(frozen=True)
class RouteCandidate:
    """A hotspot near the route, from ``DriveTimeGraph.route_detours``."""

    from_origin_seconds: float
    to_destination_seconds: float
    by_ferry: bool = False  # the drive in or out crosses a ferry (one the direct drive doesn't)


@dataclass
class RouteStop:
    locality: str
    locality_id: int
    latitude: float
    longitude: float
    county: str
    state: str
    stay_minutes: int  # suggested (or the user's) time birding there
    # Time this stop takes from the budget: extra drive against the stops
    # around it, the stop overhead and the stay. For a stop in the plan, what
    # dropping it would give back; for an alternative, what adding it costs.
    added_seconds: float
    drive_seconds: float  # the drive part of added_seconds
    from_origin_seconds: float  # drive from the origin to here, for ordering stops
    # For a stop in the plan: expected targets lost by dropping it. For an
    # alternative: expected targets added by adding it to the plan.
    added_expected: float
    target_species: list[SpeciesProb]  # chances at this stay
    by_ferry: bool = False
    pinned: bool = False
    stay_fixed: bool = False  # the user set the stay
    fits: bool = True  # alternative: fits in the time left over
    synthetic: bool = False  # built from personal locations, not an eBird hotspot


@dataclass
class RoutePlan:
    stops: list[RouteStop]  # in driving order
    total_expected: float
    used_seconds: float  # drive + overheads + stays
    drive_seconds: float  # extra drive for every stop together
    budget_seconds: float
    num_candidate_hotspots: int
    num_potential_lifers: int
    species_combined_probs: list[SpeciesProb]
    alternatives: list[RouteStop]  # best hotspots not in the plan, by added_expected
    ferry_on_route: bool = False  # the direct drive or any stop crosses a ferry


def _expected(miss_prob: np.ndarray) -> float:
    return float((1.0 - miss_prob).sum())


@dataclass
class _Plan:
    stops: list[int] = field(default_factory=list)  # rows, in driving order
    stay: dict[int, int] = field(default_factory=dict)  # row -> minutes
    fixed: set[int] = field(default_factory=set)  # stays the user set

    def copy(self) -> "_Plan":
        return _Plan(list(self.stops), dict(self.stay), set(self.fixed))


def _haversine_vec(lat: float, lon: float, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    p1, p2 = np.radians(lat), np.radians(lats)
    a = (np.sin((p2 - p1) / 2) ** 2
         + np.cos(p1) * np.cos(p2) * np.sin(np.radians(lons - lon) / 2) ** 2)
    return 2 * 6_371_000.0 * np.arcsin(np.sqrt(np.minimum(a, 1.0)))


def shortest_stay(extra_minutes: float) -> int:
    """The shortest stay suggested, in minutes, for a trip's extra time."""
    return (SHORTEST_STAY_LONG_TRIP_MINUTES if extra_minutes >= LONG_TRIP_EXTRA_MINUTES
            else SHORTEST_STAY_MINUTES)


def effort(minutes):
    """Birding time (a number or array of minutes) as a share of what
    ``REFERENCE_MINUTES`` is worth."""
    return (np.asarray(minutes, np.float64) / REFERENCE_MINUTES) ** EFFORT_EXPONENT


class StopFitter:
    """Stops and stays for one route; see the module docstring.

    Rows index the candidates' arrays. ``rates`` is -ln(1 - p) per
    ``REFERENCE_MINUTES``, so missing a species for t minutes is
    exp(-rate * effort(t)). ``between(a, b)`` is the drive from
    row a to row b, or None; it's only asked about nearby rows. ``prepare(r)``
    is called for rows about to be asked about often (stops, paired hotspots).
    """

    def __init__(self, rates: np.ndarray, out_s: np.ndarray, back_s: np.ndarray,
                 direct: float, lat: np.ndarray, lon: np.ndarray,
                 between: Callable[[int, int], float | None] | None,
                 budget: float, max_stops: int,
                 prepare: Callable[[int], None] | None = None,
                 shortest: int = SHORTEST_STAY_MINUTES):
        self.rates, self.out, self.back, self.direct = rates, out_s, back_s, direct
        self.between = between or (lambda a, b: None)
        self.prepare = prepare or (lambda r: None)
        self.budget, self.max_stops = budget, max_stops
        self.progress = out_s - back_s  # along the route: stops are kept in this order
        self.detour = np.maximum(out_s + back_s - direct, 0.0)
        self.shortest = shortest
        self.levels = np.array([m for m in NEW_STOP_STAYS if m >= shortest], np.float64)
        # Miss factor per (first stay, hotspot, species).
        self.miss_at = np.exp(-rates[None, :, :] * effort(self.levels)[:, None, None])
        self.near = [
            {int(j) for j in np.flatnonzero(_haversine_vec(lat[i], lon[i], lat, lon)
                                            <= PAIR_RADIUS_M) if j != i}
            for i in range(len(out_s))
        ]
        self._links: dict[int, tuple[np.ndarray, np.ndarray]] = {}  # see _links_of
        # Plans already filled up: fill() of a plan on the way to one ends the same.
        self._filled: dict[tuple, _Plan] = {}

    # --- drive cost -------------------------------------------------------------

    def _link(self, a: int | None, b: int | None) -> float:
        """The drive from stop a to stop b (None: the origin / destination), as
        counted in the plan's total: out(first) + links + back(last) - direct."""
        if a is None:
            return self.direct if b is None else float(self.out[b])
        if b is None:
            return float(self.back[a])
        apart = float(self.back[a] + self.out[b] - self.direct)  # separate trips off the route
        t = self.between(a, b) if b in self.near[a] else None
        return max(0.0, apart if t is None else min(t, apart))

    def _links_of(self, s: int) -> tuple[np.ndarray, np.ndarray]:
        """``_link`` from stop ``s`` to every hotspot, and from every hotspot to it."""
        if s not in self._links:
            if self.near[s]:
                self.prepare(s)
            to = np.maximum(self.back[s] + self.out - self.direct, 0.0)
            back = np.maximum(self.back + self.out[s] - self.direct, 0.0)
            for h in self.near[s]:
                to[h], back[h] = self._link(s, h), self._link(h, s)
            self._links[s] = to, back
        return self._links[s]

    def drive(self, stops: list[int]) -> float:
        """Extra drive for stops in driving order."""
        total, prev = 0.0, None
        for x in stops:
            total += self._link(prev, x)
            prev = x
        return max(0.0, total + self._link(prev, None) - self.direct)

    def insert(self, stops: list[int], new: list[int]) -> list[int]:
        return sorted(stops + new, key=lambda r: self.progress[r])

    def insertion_costs(self, stops: list[int]) -> np.ndarray:
        """Extra drive for adding each hotspot to ``stops`` (inf for stops)."""
        if not stops:
            return self.detour.copy()
        links = [self._links_of(s) for s in stops]
        # Row i: the drive to each hotspot from stop i - 1 (or the origin), and
        # from each hotspot to stop i (or the destination).
        before = np.stack([self.out, *(to for to, _ in links)])
        after = np.stack([*(back for _, back in links), self.back])
        between = [self._link(a, b) for a, b in zip([None, *stops], [*stops, None], strict=True)]
        pos = np.searchsorted(self.progress[stops], self.progress, side="right")
        every = np.arange(len(pos))
        extra = before[pos, every] + after[pos, every] - np.array(between)[pos]
        total = sum(between) - self.direct
        costs = np.maximum(total + extra, 0.0) - max(total, 0.0)
        costs[stops] = np.inf
        return np.maximum(costs, 0.0)

    # --- the greedy fill ----------------------------------------------------------

    def miss(self, plan: _Plan) -> np.ndarray:
        if not plan.stops:
            return np.ones(self.rates.shape[1])
        stays = np.array([plan.stay[r] for r in plan.stops], np.float64)
        return np.exp(-(self.rates[plan.stops] * effort(stays)[:, None]).sum(0))

    def used(self, plan: _Plan) -> float:
        return (self.drive(plan.stops) + STOP_OVERHEAD_SECONDS * len(plan.stops)
                + 60.0 * sum(plan.stay.values()))

    def fill(self, plan: _Plan, available: np.ndarray, pairs: list[tuple[int, int]]) -> _Plan:
        """Add the best step per minute until nothing more fits or helps."""
        plan = plan.copy()
        seen = []
        avail = available.copy()
        avail[plan.stops] = False
        stays = self.levels * 60.0
        chunk_s = STAY_CHUNK_MINUTES * 60.0
        while True:
            state = tuple((r, plan.stay[r]) for r in plan.stops)
            if state in self._filled:
                plan = self._filled[state]
                break
            seen.append(state)
            m = self.miss(plan)
            left = self.budget - self.used(plan)
            # The best step so far: (rows, first stay level), level -1 for
            # another chunk at a stop already in the plan.
            best_score, best_level = 0.0, -1
            best_rows: tuple[int, ...] = ()
            if chunk_s <= left:  # another chunk at a stop
                for r in plan.stops:
                    if r in plan.fixed or plan.stay[r] + STAY_CHUNK_MINUTES > MAX_STAY_MINUTES:
                        continue
                    # Worth less the longer the stay already is.
                    extra = effort(plan.stay[r] + STAY_CHUNK_MINUTES) - effort(plan.stay[r])
                    chunk_score = float(m @ (1.0 - np.exp(-self.rates[r] * extra))) / chunk_s
                    if chunk_score > best_score:
                        best_score, best_rows, best_level = chunk_score, (r,), -1
            slots = self.max_stops - len(plan.stops)
            if slots >= 1 and avail.any():  # a new stop
                gains = m.sum() - self.miss_at @ m  # (first stay, hotspot)
                cost = ((self.insertion_costs(plan.stops) + STOP_OVERHEAD_SECONDS)[None, :]
                        + stays[:, None])
                scores = np.where(avail[None, :] & (cost <= left), gains / cost, -1.0)
                li, h = np.unravel_index(int(np.argmax(scores)), scores.shape)
                if scores[li, h] > best_score:
                    best_score, best_rows, best_level = float(scores[li, h]), (int(h),), int(li)
            if slots >= 2:  # two nearby hotspots as one step
                base = self.drive(plan.stops)
                for a, b in pairs:
                    if not (avail[a] and avail[b]):
                        continue
                    drive = self.drive(self.insert(plan.stops, [a, b])) - base
                    pair_cost = drive + 2 * STOP_OVERHEAD_SECONDS + 2 * stays
                    pair_gain = m.sum() - (self.miss_at[:, a] * self.miss_at[:, b]) @ m
                    pair_scores = np.where(pair_cost <= left, pair_gain / pair_cost, -1.0)
                    li2 = int(np.argmax(pair_scores))
                    if pair_scores[li2] > best_score:
                        best_score, best_rows, best_level = float(pair_scores[li2]), (a, b), li2
            if not best_rows or best_score <= 1e-12:
                break
            if best_level < 0:
                plan.stay[best_rows[0]] += STAY_CHUNK_MINUTES
            else:
                plan.stops = self.insert(plan.stops, list(best_rows))
                for r in best_rows:
                    plan.stay[r] = int(self.levels[best_level])
                    avail[r] = False
        self._filled.update(dict.fromkeys(seen, plan))
        return plan

    def best_first_stay(self, plan: _Plan, h: int) -> tuple[int, float, float]:
        """(stay minutes, expected gain, budget seconds) of adding ``h``, best per minute."""
        m = self.miss(plan)
        drive = self.drive(self.insert(plan.stops, [h])) - self.drive(plan.stops)
        gains = m.sum() - self.miss_at[:, h] @ m
        costs = drive + STOP_OVERHEAD_SECONDS + self.levels * 60.0
        li = int(np.argmax(gains / costs))
        return int(self.levels[li]), float(gains[li]), float(costs[li])

    def fit(self, pinned: list[tuple[int, int | None]]) -> _Plan:
        """The best plan around the pinned stops: (row, stay or None to choose)."""
        self._filled.clear()  # the plans depend on the pinned stops
        start = _Plan()
        for r, stay in pinned:
            start.stops = self.insert(start.stops, [r])
            start.stay[r] = self.shortest if stay is None else int(stay)
            if stay is not None:
                start.fixed.add(r)
        available = np.ones(len(self.out), bool)
        available[start.stops] = False

        m0 = self.miss(start)
        solo = (1.0 - self.miss_at[-1]) @ m0  # at the longest first stay
        tops = [int(i) for i in np.argsort(-solo, kind="stable")[:MAX_PAIR_HOTSPOTS]
                if available[i] and solo[i] > 0]
        top_set = set(tops)
        pairs = sorted({(a, b) if self.progress[a] <= self.progress[b] else (b, a)
                        for a in tops for b in self.near[a] if b in top_set})
        for r in {r for pair in pairs for r in pair}:
            self.prepare(r)

        best = self.fill(start, available, pairs)
        best_exp = _expected(self.miss(best))
        first = self.detour + STOP_OVERHEAD_SECONDS + 60.0 * self.shortest
        big = np.flatnonzero(available & (first > self.budget / 3)
                             & (first <= self.budget - self.used(start)))
        big_list = [int(i) for i in big[np.argsort(-solo[big], kind="stable")[:MAX_BIG_SEEDS]]]
        seeds: list[tuple[int, ...]] = [(i,) for i in big_list]
        if self.max_stops - len(start.stops) >= 2:
            seeds += list(combinations(big_list[:MAX_BIG_PAIR_SEEDS], 2))
        if self.max_stops - len(start.stops) < 1:
            seeds = []
        for seed in seeds:
            plan = start.copy()
            plan.stops = self.insert(plan.stops, list(seed))
            for r in seed:
                plan.stay[r] = self.shortest
            if self.used(plan) > self.budget:
                continue
            plan = self.fill(plan, available, pairs)
            e = _expected(self.miss(plan))
            if e > best_exp + 1e-9:
                best, best_exp = plan, e
        return self.improve(best, available, pairs, {r for r, _ in pinned})

    def improve(self, plan: _Plan, available: np.ndarray, pairs: list[tuple[int, int]],
                pinned: set[int]) -> _Plan:
        """Swap stops and hand their stays out again while that finds more."""
        best, best_exp = plan, _expected(self.miss(plan))
        for _ in range(MAX_IMPROVE_ROUNDS):
            tries = []
            for r in [None, *(r for r in best.stops if r not in pinned)]:
                kept = [x for x in best.stops if x != r]
                short = _Plan(kept, {x: best.stay[x] if x in best.fixed else self.shortest
                                     for x in kept}, set(best.fixed))
                same = _Plan(kept, {x: best.stay[x] for x in kept}, set(best.fixed))
                tries.append(short)
                if r is None:
                    continue
                tries += [same, *self._with_one_more(same, available, r),
                          *self._with_one_more(short, available, r)]
            found = [self.fill(p, available, pairs) for p in tries]
            expected = [_expected(self.miss(p)) for p in found]
            i = int(np.argmax(expected))
            if expected[i] <= best_exp + 1e-9:
                break
            best, best_exp = found[i], expected[i]
        return best

    def _with_one_more(self, plan: _Plan, available: np.ndarray, without: int) -> list[_Plan]:
        """``plan`` plus each of the few hotspots that add the most in the time left."""
        m = self.miss(plan)
        cost = (self.insertion_costs(plan.stops) + STOP_OVERHEAD_SECONDS)[None, :] \
            + self.levels[:, None] * 60.0
        free = available.copy()
        free[[*plan.stops, without]] = False
        gains = np.where(free[None, :] & (cost <= self.budget - self.used(plan)),
                         m.sum() - self.miss_at @ m, 0.0)
        level = np.argmax(gains, 0)
        gain = gains[level, np.arange(len(level))]
        return [_Plan(self.insert(plan.stops, [int(h)]),
                      {**plan.stay, int(h): self.shortest}, set(plan.fixed))
                for h in np.argsort(-gain, kind="stable")[:SWAPS_TRIED] if gain[h] > 0]


def _species(probs: np.ndarray, species_list: list[str]) -> list[SpeciesProb]:
    out = [SpeciesProb(name, float(p)) for name, p in zip(species_list, probs, strict=True)
           if p >= 0.001]
    out.sort(key=lambda x: x.probability, reverse=True)
    return out


def _drive_times(candidates: Mapping[int, RouteCandidate]
                 ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The candidates' locality_ids, seconds from the origin and to the destination."""
    if isinstance(candidates, CandidateArrays):
        return candidates.drive_times()
    n = len(candidates)
    drives = candidates.values()
    return (np.fromiter(candidates, np.int64, n),
            np.fromiter((d.from_origin_seconds for d in drives), np.float64, n),
            np.fromiter((d.to_destination_seconds for d in drives), np.float64, n))


def _pick_candidates(ids: np.ndarray, detour: np.ndarray, pinned: set[int], times: int = 1
                     ) -> Callable[[np.ndarray, np.ndarray], np.ndarray]:
    """Picks the hotspots worth planning with (for ``load_candidates``): the
    best by expected targets per minute (an hour's stay) and by expected
    targets, plus any the user pinned. ``times`` as many, for a first pass."""
    order = np.argsort(ids)
    ids, detour = ids[order], detour[order]
    always = np.array(sorted(pinned), np.int64)

    def pick(locality_ids: np.ndarray, solo: np.ndarray) -> np.ndarray:
        cost = detour[np.searchsorted(ids, locality_ids)] + STOP_OVERHEAD_SECONDS + 3600.0
        # Ties go by locality_id, however many hotspots come at a time.
        by_minute = np.lexsort((locality_ids, -solo / cost))[:times * MAX_CANDIDATES]
        by_targets = np.lexsort((locality_ids, -solo))[:times * MAX_CANDIDATES // 3]
        return np.unique(np.concatenate([
            by_minute, by_targets, np.flatnonzero(np.isin(locality_ids, always))]))

    return pick


def plan_route(
    db: duckdb.DuckDBPyConnection,
    life_list_names: list[str],
    start_date: date,
    end_date: date,
    candidates: Mapping[int, RouteCandidate],
    direct_seconds: float,
    budget_seconds: float,
    max_stops: int | None = None,
    pinned: dict[int, int | None] | None = None,
    drive_between: DriveBetween | None = None,
    target_species: list[str] | None = None,
    confidence: int = DEFAULT_CONFIDENCE,
    direct_by_ferry: bool = False,
    recent_years: int | None = None,
    exclude_synthetic: bool = False,
) -> RoutePlan:
    """Plan stops for a drive.

    ``candidates`` maps each hotspot near the route to its drive times (leave
    out hotspots the user removed). ``pinned`` maps stops to keep to the stay
    the user set, or None to let the optimizer pick it. ``drive_between``
    gives drive times between nearby hotspots; without it, stops are priced
    as separate trips off the route. ``recent_years`` and
    ``exclude_synthetic`` are as in ``load_candidates``. Pinned hotspots that aren't candidates,
    or have no expected targets, are left out.
    """
    pinned = pinned or {}
    days_of_year = date_range_to_days_of_year(start_date, end_date)
    candidate_ids, out_s, back_s = _drive_times(candidates)
    detour = np.maximum(out_s + back_s - direct_seconds, 0.0)

    def load(days: list[int], ids: np.ndarray, times: int = 1) -> Candidates:
        return load_candidates(
            db, days, life_list_names, locality_ids=ids, target_species=target_species,
            confidence=confidence, recent_years=recent_years,
            exclude_synthetic=exclude_synthetic,
            pick=_pick_candidates(candidate_ids, detour, set(pinned), times))

    wanted, num_candidates = candidate_ids, 0
    if len(days_of_year) > MANY_DAYS and len(candidates) > 2 * MAX_CANDIDATES:
        some = np.linspace(0, len(days_of_year) - 1, RANKING_DAYS).round().astype(int)
        first = load([days_of_year[i] for i in some], wanted, times=2)
        if first.num_qualifying:
            num_candidates = first.num_qualifying
            wanted = np.union1d(first.hotspot_info["locality_id"].to_numpy(dtype=np.int64),
                                np.array([i for i in pinned if i in candidates], np.int64))
    loaded = load(days_of_year, wanted)
    if loaded.prob_matrix.size == 0:
        return RoutePlan([], 0.0, 0.0, 0.0, budget_seconds, 0, 0, [], [],
                         ferry_on_route=direct_by_ferry)
    info, species_list = loaded.hotspot_info, loaded.species_list
    ids = info["locality_id"].to_numpy(dtype=np.int64)
    drives = [candidates[i] for i in ids.tolist()]
    out_s = np.array([d.from_origin_seconds for d in drives])
    back_s = np.array([d.to_destination_seconds for d in drives])
    rates = -np.log1p(-np.clip(loaded.prob_matrix, 0.0, 0.999))

    ferry_legs: set[tuple[int, int]] = set()
    cache: dict[tuple[int, int], float | None] = {}

    def prepare(r: int) -> None:
        if drive_between is not None and hasattr(drive_between, "prepare"):
            drive_between.prepare(int(ids[r]))

    def between(a: int, b: int) -> float | None:
        if (a, b) not in cache:
            got = drive_between(int(ids[a]), int(ids[b])) if drive_between else None
            cache[(a, b)] = None if got is None else got[0]
            if got is not None and got[1]:
                ferry_legs.add((a, b))
        return cache[(a, b)]

    fitter = StopFitter(rates, out_s, back_s, direct_seconds,
                        info["latitude"].to_numpy(np.float64),
                        info["longitude"].to_numpy(np.float64),
                        between, budget_seconds, max_stops or len(info), prepare,
                        shortest_stay(budget_seconds / 60))
    if drive_between is not None and hasattr(drive_between, "set_nearby"):
        drive_between.set_nearby({int(ids[r]): [int(ids[j]) for j in sorted(near)]
                                  for r, near in enumerate(fitter.near)})
    row_of = {int(i): r for r, i in enumerate(ids)}
    plan = fitter.fit([(row_of[i], stay) for i, stay in pinned.items() if i in row_of])

    miss = fitter.miss(plan)
    drive = fitter.drive(plan.stops)
    used = fitter.used(plan)

    def crosses_ferry(r: int, stops: list[int]) -> bool:
        if candidates[int(ids[r])].by_ferry:
            return True
        i = stops.index(r)
        legs = {(stops[i - 1], r)} if i > 0 else set()
        if i < len(stops) - 1:
            legs.add((r, stops[i + 1]))
        return bool(legs & ferry_legs)

    def stop(r: int, stay: int, added: float, seconds: float, drive_s: float,
             stops_with: list[int], fits: bool = True) -> RouteStop:
        row = info.iloc[r]
        lid = int(ids[r])
        probs = 1.0 - np.exp(-rates[r] * effort(stay))
        return RouteStop(
            locality=row["locality"], locality_id=lid,
            latitude=float(row["latitude"]), longitude=float(row["longitude"]),
            county=row["county"], state=row["state"], stay_minutes=stay,
            added_seconds=seconds, drive_seconds=drive_s,
            from_origin_seconds=candidates[lid].from_origin_seconds,
            added_expected=added, target_species=_species(probs, species_list),
            by_ferry=crosses_ferry(r, stops_with), pinned=lid in pinned,
            stay_fixed=r in plan.fixed, fits=fits,
            synthetic=bool(row["synthetic"]),
        )

    # Each stop's worth is what dropping it would lose, and its time what
    # dropping it would give back, with the other stops as they are. So the
    # stops' numbers don't add up to the plan's totals.
    stops = []
    for r in plan.stops:
        others = _Plan([x for x in plan.stops if x != r],
                       {x: s for x, s in plan.stay.items() if x != r})
        drive_s = drive - fitter.drive(others.stops)
        stops.append(stop(r, plan.stay[r], _expected(miss) - _expected(fitter.miss(others)),
                          drive_s + STOP_OVERHEAD_SECONDS + 60.0 * plan.stay[r], drive_s,
                          plan.stops))

    alternatives = []
    gains = (1.0 - fitter.miss_at[-1]) @ miss
    gains[plan.stops] = -1.0
    for r in [int(r) for r in np.argsort(-gains, kind="stable")[:NUM_ALTERNATIVES]
              if gains[r] > 0]:
        stay, gain, seconds = fitter.best_first_stay(plan, r)
        with_it = fitter.insert(plan.stops, [r])
        alternatives.append(stop(
            r, stay, gain, seconds, fitter.drive(with_it) - drive, with_it,
            fits=used + seconds <= budget_seconds and len(plan.stops) < fitter.max_stops,
        ))
    alternatives.sort(key=lambda s: -s.added_expected)

    combined = _species(1.0 - miss, species_list)
    return RoutePlan(
        stops=stops,
        total_expected=_expected(miss),
        used_seconds=used,
        drive_seconds=drive,
        budget_seconds=budget_seconds,
        num_candidate_hotspots=num_candidates or loaded.num_qualifying,
        num_potential_lifers=len(combined),
        species_combined_probs=combined,
        alternatives=alternatives,
        ferry_on_route=direct_by_ferry or any(s.by_ferry for s in stops),
    )
