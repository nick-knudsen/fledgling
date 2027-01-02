"""Rolling 7-day detection counts for one region, from its hotspot sightings.

For every hotspot, day of year and species: k, the checklists that detected the
species on that day or within ROLLING_HALF_WINDOW days of it, and n, all its
checklists in those days. Both are counted for all years and for each recent
window of years. The rules:

- A species seen at a hotspot in VAGRANT_YEARS or fewer different years is left
  out there, and a checklist with no other species doesn't count towards n.
- A checklist counts once per hotspot and day of year, with the latest year it
  has there; a window counts it when that year is in the window. That also holds
  for a group checklist whose copies carry different years on the same day of
  year (eBird group 10815074: June 24, 2018 and 2023).
- The days wrap around the year's end.
- There is a row for each day with a checklist of its own where the species was
  detected within the 7 days. A window's pair is (0, 0) where the window has no
  such detection, or no checklist on the day itself.

Each hotspot's counts fit in a small (species, day) table, so this takes a few
passes over arrays. As SQL, copying each day's count to the 7 days it belongs to
and grouping them again took most of a region's time.
"""

from concurrent.futures import ThreadPoolExecutor

import numpy as np
from numba import njit

ROLLING_HALF_WINDOW = 3  # days either side of the target day: a 7-day window
DAYS_IN_YEAR = 366  # DAYOFYEAR() ranges 1..366; the window wraps modulo this
VAGRANT_YEARS = 2


@njit(nogil=True, cache=True)
def _group_by_hotspot(hotspot, starts, species, day, year, checklist):
    """The sightings with each hotspot's together, the order otherwise kept.
    starts[h] is where hotspot h's begin."""
    at = starts[:-1].copy()
    out = (np.empty_like(species), np.empty_like(day), np.empty_like(year),
           np.empty_like(checklist))
    for i in range(len(hotspot)):
        to = at[hotspot[i]]
        at[hotspot[i]] += 1
        out[0][to], out[1][to] = species[i], day[i]
        out[2][to], out[3][to] = year[i], checklist[i]
    return out


@njit(nogil=True, cache=True)
def _keep_regular(species, year, local, seen_years, n_years):
    """Number the hotspot's species that were seen in more than VAGRANT_YEARS
    years from 0, in `local` (-1 for the rest). Returns how many there are.
    seen_years and n_years are scratch."""
    for i in range(len(species)):
        n_years[species[i]] = 0
    for i in range(len(species)):
        s, y = species[i], year[i]
        n = n_years[s]
        if n > VAGRANT_YEARS:
            continue
        for j in range(n):
            if seen_years[s, j] == y:
                break
        else:
            seen_years[s, n] = y
            n_years[s] = n + 1
    kept = 0
    for i in range(len(species)):
        s = species[i]
        if n_years[s] > VAGRANT_YEARS:
            local[s] = kept
            kept += 1
            n_years[s] = -1  # numbered
        elif n_years[s] >= 0:
            local[s] = -1
    return kept


@njit(nogil=True, cache=True)
def _count_hotspots(first, last, starts, species, day, year, checklist, n_species, first_years,
                    totals):
    """Rows (hotspot, day, species, then k and n per window) for hotspots
    first..last - 1, and in totals the checklists of each."""
    windows = len(first_years)
    rows = np.empty((1 << 16, 3 + 2 * windows), np.uint32)
    n_rows = 0
    local = np.empty(n_species, np.int32)
    n_years = np.empty(n_species, np.int32)
    seen_years = np.empty((n_species, VAGRANT_YEARS + 1), np.int32)
    checklists = np.empty((windows, DAYS_IN_YEAR), np.uint32)
    rolled_n = np.empty(windows, np.uint32)
    k = np.empty(windows, np.uint32)
    for h in range(first, last):
        a, b = starts[h], starts[h + 1]
        kept = _keep_regular(species[a:b], year[a:b], local, seen_years, n_years)
        totals[h] = 0
        if kept == 0:
            continue
        # Sightings of one checklist on one day of year together.
        order = np.argsort(checklist[a:b] * 512 + day[a:b]) + a
        names = np.empty(kept, np.int64)
        detected = np.zeros((kept, windows, DAYS_IN_YEAR), np.uint32)
        checklists[:] = 0
        latest = np.full(kept, -1, np.int32)  # year of each species on this checklist
        on_list = np.empty(kept, np.int32)
        last_checklist, any_checklist = np.int64(0), False
        i = 0
        while i < len(order):
            c, d = checklist[order[i]], day[order[i]]
            n_on, list_year = 0, np.int32(-1)
            while i < len(order) and checklist[order[i]] == c and day[order[i]] == d:
                row = order[i]
                i += 1
                s = local[species[row]]
                if s < 0:
                    continue
                if latest[s] < 0:
                    on_list[n_on] = s
                    n_on += 1
                    names[s] = species[row]
                latest[s] = max(latest[s], year[row])
                list_year = max(list_year, year[row])
            if n_on == 0:
                continue
            if not any_checklist or c != last_checklist:
                totals[h] += 1
                last_checklist, any_checklist = c, True
            for w in range(windows):
                if list_year >= first_years[w]:
                    checklists[w, d - 1] += 1
            for j in range(n_on):
                s = on_list[j]
                for w in range(windows):
                    if latest[s] >= first_years[w]:
                        detected[s, w, d - 1] += 1
                latest[s] = -1
        for d in range(DAYS_IN_YEAR):
            if checklists[0, d] == 0:
                continue
            if n_rows + kept > len(rows):
                bigger = np.empty((max(2 * len(rows), n_rows + kept), rows.shape[1]), np.uint32)
                bigger[:n_rows] = rows[:n_rows]
                rows = bigger
            rolled_n[:] = 0
            for off in range(-ROLLING_HALF_WINDOW, ROLLING_HALF_WINDOW + 1):
                for w in range(windows):
                    rolled_n[w] += checklists[w, (d + off) % DAYS_IN_YEAR]
            for s in range(kept):
                k[:] = 0
                for w in range(windows):
                    for off in range(-ROLLING_HALF_WINDOW, ROLLING_HALF_WINDOW + 1):
                        k[w] += detected[s, w, (d + off) % DAYS_IN_YEAR]
                if k[0] == 0:
                    continue
                out = rows[n_rows]
                n_rows += 1
                out[0], out[1], out[2] = h, d + 1, names[s]
                for w in range(windows):
                    here = k[w] > 0 and checklists[w, d] > 0
                    out[3 + 2 * w] = k[w] if here else 0
                    out[4 + 2 * w] = rolled_n[w] if here else 0
    return rows[:n_rows]


def rolling_counts(hotspot: np.ndarray, species: np.ndarray, day: np.ndarray, year: np.ndarray,
                   checklist: np.ndarray, first_years: list[int], threads: int = 1
                   ) -> tuple[np.ndarray, np.ndarray]:
    """The counts for sightings given as one array per column: hotspots and
    species numbered from 0, day of year, year, checklist id. first_years is the
    first year of each window; the first window has to be all years.

    Returns (rows, total checklists per hotspot). A row is (hotspot, day,
    species, then k and n for each window)."""
    if not len(hotspot):
        return np.empty((0, 3 + 2 * len(first_years)), np.uint32), np.zeros(0, np.int64)
    n_hotspots = int(hotspot.max()) + 1
    starts = np.zeros(n_hotspots + 1, np.int64)
    np.cumsum(np.bincount(hotspot, minlength=n_hotspots), out=starts[1:])
    species, day, year, checklist = _group_by_hotspot(
        hotspot, starts, species.astype(np.int32), day.astype(np.int32), year.astype(np.int32),
        checklist)
    totals = np.zeros(n_hotspots, np.int64)
    n_species = int(species.max()) + 1
    windows = np.array(first_years, np.int32)
    # Runs of hotspots with about the same number of sightings each.
    cuts = np.searchsorted(starts, np.linspace(0, len(hotspot), 8 * threads + 1)[1:-1])
    edges = np.unique(np.concatenate([[0], cuts, [n_hotspots]]))

    def count(part: tuple[int, int]) -> np.ndarray:
        return _count_hotspots(part[0], part[1], starts, species, day, year, checklist, n_species,
                               windows, totals)

    with ThreadPoolExecutor(threads) as pool:
        blocks = list(pool.map(count, zip(edges[:-1], edges[1:], strict=True)))
    return np.concatenate(blocks), totals
