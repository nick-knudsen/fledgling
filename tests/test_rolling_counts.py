"""rolling_counts against a plain Python version of its rules."""

from collections import defaultdict

import numpy as np
import pytest

from rolling_counts import rolling_counts

FIRST_YEARS = [0, 2017, 2022]


def _by_hand(rows):
    """({(hotspot, day, species): (k, n, k, n, k, n)}, {hotspot: checklists})."""
    years: dict[tuple, set[int]] = defaultdict(set)
    for h, s, _, y, _ in rows:
        years[h, s].add(y)
    rows = [r for r in rows if len(years[r[0], r[1]]) > 2]
    latest_list: dict[tuple, int] = defaultdict(int)
    latest_seen: dict[tuple, int] = defaultdict(int)
    for h, s, d, y, c in rows:
        latest_list[h, d, c] = max(latest_list[h, d, c], y)
        latest_seen[h, d, s, c] = max(latest_seen[h, d, s, c], y)
    lists: dict[tuple, int] = defaultdict(int)
    seen: dict[tuple, int] = defaultdict(int)
    for w, first in enumerate(FIRST_YEARS):
        for (h, d, _), y in latest_list.items():
            lists[h, d, w] += y >= first
        for (h, d, s, _), y in latest_seen.items():
            seen[h, d, s, w] += y >= first
    expected = {}
    for h, day in {(h, d) for h, d, _ in latest_list}:
        near = [(day - 1 + off) % 366 + 1 for off in range(-3, 4)]
        for s in {s for hotspot, s in years if hotspot == h}:
            pairs = []
            for w in range(len(FIRST_YEARS)):
                k = sum(seen.get((h, d, s, w), 0) for d in near)
                n = sum(lists.get((h, d, w), 0) for d in near)
                pairs += [k, n] if k and lists[h, day, w] else [0, 0]
            if pairs[0]:
                expected[h, day, s] = tuple(pairs)
    totals: dict[int, set[int]] = defaultdict(set)
    for h, _, _, _, c in rows:
        totals[h].add(c)
    return expected, {h: len(c) for h, c in totals.items()}


@pytest.mark.parametrize("threads", [1, 3])
def test_matches_the_rules(threads):
    rng = np.random.default_rng(3)
    n = 6000
    days = np.array([1, 2, 3, 5, 60, 180, 184, 363, 365, 366])  # around the year's end too
    checklist = rng.integers(-60, 400, n)  # group checklists are negative
    hotspot = np.where(checklist % 7 == 0, 5, checklist % 4)  # 4 has none
    # A checklist has one day, except that group copies sometimes have another.
    day = days[np.where((checklist < 0) & (rng.random(n) < 0.3), 2, checklist % len(days))]
    year = np.where(checklist < 0, rng.integers(2012, 2027, n), 2012 + checklist % 15)
    species = rng.zipf(1.4, n) % 300  # some are rare enough to be vagrants
    rows = list(zip(*(a.tolist() for a in (hotspot, species, day, year, checklist)), strict=True))
    expected, totals = _by_hand(rows)

    counts, checklists = rolling_counts(
        hotspot.astype(np.int32), species.astype(np.uint16), day.astype(np.int16),
        year.astype(np.int16), checklist.astype(np.int64), FIRST_YEARS, threads)

    assert len(counts) == len(expected) > 100
    assert {tuple(r[:3]): tuple(r[3:]) for r in counts.tolist()} == expected
    assert {h: t for h, t in enumerate(checklists.tolist()) if t} == totals
    assert checklists[4] == 0


def test_no_sightings():
    none = np.zeros(0, np.int64)
    counts, checklists = rolling_counts(none, none, none, none, none, FIRST_YEARS)
    assert counts.shape == (0, 9) and len(checklists) == 0
