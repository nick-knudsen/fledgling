"""Searching a road graph through shortcuts worked out ahead of time.

``scripts/prepare_shortcuts.py`` removes the least important places from a
road graph, round by round, adding a link wherever the quickest way between two
places left went through one removed. What's left is the *core*: about 1% of the
places, joined by shortcuts across everything else. A removed place keeps its
links to the places that outlasted it (*up* links; *down* links for the way in).

So a search climbs the up links from its start, which takes a few hundred
places, searches the core, and works out the times at hotspots from the places
above them. It gives the same times as searching every street, to within the
rounding of 32-bit numbers, and across a continent it's some 40 times quicker.
"""

import heapq
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numba import njit

# Links as (starts, places, seconds, ferry flags), one run of them per place.
type Links = tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]

FOLDER = "shortcuts"  # inside the graph's folder
# Width of the time slots the core search sorts places into.
SLOT_SECONDS = 30.0


@njit(cache=True, nogil=True)
def places_above(targets, ip, ix, level):
    """Every place below the core that the targets' times depend on, themselves
    included."""
    seen = {np.int32(-1)}
    todo = [np.int32(-1)]
    for t in targets:
        if t >= 0 and level[t] >= 0 and t not in seen:
            seen.add(t)
            todo.append(t)
    i = 1
    while i < len(todo):
        v = todo[i]
        i += 1
        for e in range(np.int64(ip[v]), np.int64(ip[v + 1])):
            u = ix[e]
            if level[u] >= 0 and u not in seen:
                seen.add(u)
                todo.append(u)
    return np.array(todo, np.int32)[1:]


@njit(cache=True, nogil=True)
def _climb(start, ip, ix, w, f, level):
    """Times from ``start`` at every place its up links lead to, core places
    included: (places, seconds, ferry flags)."""
    places = [np.int64(start)]
    seconds = [np.float32(0)]
    ferry = [np.uint8(0)]
    row = {np.int64(start): 0}
    todo = [(np.int64(level[start]), 0)]
    if level[start] < 0:
        todo.pop()
    while todo:  # links only lead to later rounds, so a place is final when its turn comes
        _, i = heapq.heappop(todo)
        v = places[i]
        for e in range(np.int64(ip[v]), np.int64(ip[v + 1])):
            u, t = np.int64(ix[e]), seconds[i] + w[e]
            if u not in row:
                row[u] = len(places)
                places.append(u)
                seconds.append(t)
                ferry.append(ferry[i] | f[e])
                if level[u] >= 0:
                    heapq.heappush(todo, (np.int64(level[u]), row[u]))
            elif t < seconds[row[u]]:
                seconds[row[u]], ferry[row[u]] = t, ferry[i] | f[e]
    return np.array(places), np.array(seconds), np.array(ferry)


@njit(cache=True, nogil=True)
def _nearby(start, targets, up_ip, up_ix, up_w, up_f, down_ip, down_ix, down_w, down_f,
            ip, ix, w, f, core_ids, level, limit):
    """(seconds + 1, or 0 if not within ``limit``; ferry) at a few ``targets``
    (-1: none) close to ``start``: a climb from each, and a search of the core
    between them that stops once no target can get a better time."""
    n = targets.shape[0]
    best = np.full(n, np.float32(np.inf))
    flag = np.zeros(n, np.uint8)
    places, seconds, ferry = _climb(start, up_ip, up_ix, up_w, up_f, level)
    # Dicts and lists start with an entry for no place, which gives numba their types.
    none = np.int64(-1)
    below = {none: 0}  # place under the core -> its row in places
    time, by = {none: np.float32(0)}, {none: np.uint8(0)}
    todo = [(np.float32(0), none)]
    todo.pop()
    for i in range(places.shape[0]):
        p = places[i]
        if level[p] < 0:
            c = np.int64(np.searchsorted(core_ids, np.int32(p)))
            time[c], by[c] = seconds[i], ferry[i]
            heapq.heappush(todo, (seconds[i], c))
        else:
            below[p] = i
    # Core place -> the targets under it, as a linked list.
    first = {none: 0}
    who, rest, last, then = [0], [np.float32(0)], [np.uint8(0)], [0]
    for k in range(n):
        if targets[k] < 0:
            continue
        places_k, seconds_k, ferry_k = _climb(targets[k], down_ip, down_ix, down_w, down_f, level)
        for i in range(places_k.shape[0]):
            p = places_k[i]
            if level[p] < 0:
                c = np.int64(np.searchsorted(core_ids, np.int32(p)))
                who.append(k)
                rest.append(seconds_k[i])
                last.append(ferry_k[i])
                then.append(first.get(c, 0))
                first[c] = len(who) - 1
            elif p in below:
                j = below[p]
                t = seconds[j] + seconds_k[i]
                if t < best[k]:
                    best[k], flag[k] = t, ferry[j] | ferry_k[i]
    worst = np.float32(np.inf)
    settled = 0
    while todo:
        t, u = heapq.heappop(todo)
        if t > limit:
            break
        if t > time[u]:
            continue
        j = first.get(u, 0)
        while j > 0:
            k = who[j]
            if t + rest[j] < best[k]:
                best[k], flag[k] = t + rest[j], by[u] | last[j]
            j = then[j]
        settled += 1
        if settled % 16 == 0 or u in first:  # not every time: it goes over all the targets
            worst = np.float32(0)
            for k in range(n):
                if targets[k] >= 0:
                    worst = max(worst, best[k])
        if t >= worst:
            break
        for e in range(ip[u], ip[u + 1]):
            v, nt = np.int64(ix[e]), t + w[e]
            if nt <= limit and (v not in time or nt < time[v]):
                time[v], by[v] = nt, by[u] | f[e]
                heapq.heappush(todo, (nt, v))
    out = np.zeros(n, np.float32)
    for k in range(n):
        if best[k] <= limit:
            out[k] = best[k] + 1
    return out, flag


@njit(cache=True, nogil=True)
def _search_core(ip, ix, w, f, starts, start_s, start_f, limit, dist, ferry, ends, end_s, extra):
    """Shortest times over the core from several starts, up to ``limit``.

    ``dist`` (zeros on entry) gets time + 1, 0 = not reached. With ``ends``,
    and their seconds on to the destination, the limit comes down to
    ``extra`` past the quickest way there once it's found.
    """
    n_slots = int(limit / SLOT_SECONDS) + 2
    first = np.full(n_slots, -1, np.int64)
    room = 1 << 16
    place, after = np.empty(room, np.int32), np.empty(room, np.int64)
    n = 0
    expanded = np.zeros(ip.shape[0] - 1, np.bool_)
    for i in range(starts.shape[0]):
        v = starts[i]
        if start_s[i] <= limit:
            dist[v], ferry[v] = start_s[i] + np.float32(1), start_f[i]
            k = int(start_s[i] / SLOT_SECONDS)
            if n == room:
                place = np.concatenate((place, np.empty(room, np.int32)))
                after = np.concatenate((after, np.empty(room, np.int64)))
                room *= 2
            place[n], after[n] = v, first[k]
            first[k] = n
            n += 1
    slot = 0
    while slot < n_slots and slot * SLOT_SECONDS <= limit:
        while first[slot] >= 0:
            i = first[slot]
            first[slot] = after[i]
            u = place[i]
            if expanded[u]:  # already, at the time it has now
                continue
            expanded[u] = True
            du = dist[u]
            for e in range(ip[u], ip[u + 1]):
                v, t = ix[e], du + w[e]
                if t - 1 <= limit and (dist[v] == 0 or t < dist[v]):
                    dist[v], ferry[v] = t, ferry[u] | f[e]
                    expanded[v] = False
                    if n == room:
                        place = np.concatenate((place, np.empty(room, np.int32)))
                        after = np.concatenate((after, np.empty(room, np.int64)))
                        room *= 2
                    k = max(slot, int((t - 1) / SLOT_SECONDS))
                    place[n], after[n] = v, first[k]
                    first[k] = n
                    n += 1
        slot += 1
        for i in range(ends.shape[0]):
            if dist[ends[i]] > 0:
                limit = min(limit, dist[ends[i]] - 1 + end_s[i] + extra)


@njit(cache=True, nogil=True)
def _work_out(rows, ip, ix, w, f, offset, dist, ferry):
    """Times at places below the core, in order, from the ones above them.
    ``rows`` are the ones wanted, or empty for all."""
    n = rows.shape[0]
    for j in range(n if n else ip.shape[0] - 1):
        r = rows[j] if n else j
        best, flag = dist[offset + r], ferry[offset + r]
        for e in range(ip[r], ip[r + 1]):
            du = dist[ix[e]]
            if du > 0 and (best == 0 or du + w[e] < best):
                best, flag = du + w[e], ferry[ix[e]] | f[e]
        dist[offset + r], ferry[offset + r] = best, flag


@njit(cache=True, nogil=True)
def _rows_above(rows, ip, ix, offset, base_ip, base_ix, n_core, wanted, base_wanted):
    """Mark the rows that ``rows`` (positions, core first) depend on."""
    todo = [np.int64(-1)]
    for p in rows:
        todo.append(np.int64(p))
    while len(todo) > 1:
        p = todo.pop()
        if p < n_core:
            continue
        if p < offset:
            r = p - n_core
            if base_wanted[r]:
                continue
            base_wanted[r] = True
            for e in range(base_ip[r], base_ip[r + 1]):
                todo.append(np.int64(base_ix[e]))
        else:
            r = p - offset
            if wanted[r]:
                continue
            wanted[r] = True
            for e in range(ip[r], ip[r + 1]):
                todo.append(np.int64(ix[e]))


@dataclass
class Layer:
    """Places below the core, latest round first, each with its links from the
    places above as positions: the core's, then the base layer's, then this one's."""

    places: np.ndarray
    ip: np.ndarray
    ix: np.ndarray
    w: np.ndarray
    f: np.ndarray


def _frozen(arr: np.ndarray) -> np.ndarray:
    arr.flags.writeable = False  # like a loaded file, so numba compiles once
    return arr


class Lookup:
    """Positions of places, from sorted copies rather than an array as long as the graph."""

    def __init__(self) -> None:
        self.parts: list[tuple[np.ndarray, np.ndarray | None, int]] = []
        self.size = 0

    def add(self, places: np.ndarray) -> None:
        order = None
        if len(places) > 1 and not (places[1:] > places[:-1]).all():
            order = np.argsort(places).astype(np.int32)
            places = places[order]
        self.parts.append((places, order, self.size))
        self.size += len(places if order is None else order)

    def __call__(self, places: np.ndarray) -> np.ndarray:
        """Position of each place, -1 if it has none."""
        out = np.full(len(places), -1, np.int64)
        for known, order, offset in self.parts:
            if not len(known):
                continue
            at = np.minimum(np.searchsorted(known, places), len(known) - 1)
            hit = known[at] == places
            out[hit] = offset + (at[hit] if order is None else order[at[hit]])
        return out


def make_layer(targets: np.ndarray, links: Links, level: np.ndarray, lookup: Lookup) -> Layer:
    """The places ``targets`` depend on that ``lookup`` doesn't have yet, which
    get added to it."""
    ip, ix, w, f = links
    places = places_above(targets.astype(np.int32), ip, ix, level)
    places = places[lookup(places) < 0]
    places = places[np.lexsort((places, -level[places].astype(np.int32)))]
    lookup.add(places)
    starts = ip[places].astype(np.int64)
    counts = ip[places + 1].astype(np.int64) - starts
    offsets = np.concatenate([[0], np.cumsum(counts)])
    at = np.repeat(starts - offsets[:-1], counts) + np.arange(offsets[-1])
    return Layer(_frozen(places), _frozen(offsets), _frozen(lookup(ix[at]).astype(np.int32)),
                 _frozen(np.asarray(w[at])), _frozen(np.asarray(f[at])))


def links_of(files: dict[str, np.ndarray], name: str) -> Links:
    return (files[f"{name}_ip"], files[f"{name}_ix"], files[f"{name}_w"], files[f"{name}_f"])


@dataclass
class Found:
    """A search's values, by position."""

    dist: np.ndarray  # time + 1, 0 = not reached
    ferry: np.ndarray
    # To the search's ``end``: inf if there's no way.
    direct_seconds: float = np.inf
    direct_by_ferry: bool = False


class _Side:
    """Searching one way: out from a place, or back to one."""

    def __init__(self, files: dict[str, np.ndarray], core_ids: np.ndarray, back: bool,
                 targets: np.ndarray):
        up, down, core = ("down", "up", "rcore") if back else ("up", "down", "core")
        self.level = files["level"]
        self.up, self.down, self.core = (links_of(files, name) for name in (up, down, core))
        self.n_core = len(core_ids)
        self.at = Lookup()
        self.core_ids = core_ids
        self.at.add(core_ids)
        name = "base_back" if back else "base_out"
        self.base = Layer(*(files[f"{name}_{k}"] for k in ("places", "ip", "ix", "w", "f")))
        self.at.add(self.base.places)
        # Hotspots added since the graph was built, and ferry terminals.
        self.newer = make_layer(targets[self.at(targets) < 0], self.down, self.level, self.at)

    def search(self, start: int, limit: float, end: int | None = None,
               extra: float = 0.0) -> Found:
        """Search the core for the times from ``start`` (or to it), up to ``limit``.

        With ``end``, stops ``extra`` seconds past the drive there. Call
        ``work_out`` for the places below the core.
        """
        places, seconds, ferry = _climb(start, *self.up, self.level)
        at = self.at(places)
        in_core = (at >= 0) & (at < self.n_core)
        found = Found(np.zeros(self.at.size, np.float32), np.zeros(self.at.size, np.uint8))
        ends, end_s, end_f = np.empty(0, np.int64), np.empty(0, np.float32), np.empty(0, np.uint8)
        if end is not None:
            end_places, end_s, end_f = _climb(end, *self.down, self.level)
            # The ways that never reach the core.
            _, i, j = np.intersect1d(places, end_places, return_indices=True)
            if len(i):
                k = int(np.argmin(seconds[i] + end_s[j]))
                found.direct_seconds = float(seconds[i[k]]) + float(end_s[j[k]])
                found.direct_by_ferry = bool(ferry[i[k]] | end_f[j[k]])
                limit = min(limit, found.direct_seconds + extra)
            ends = self.at(end_places)
            keep = (ends >= 0) & (ends < self.n_core)
            ends, end_s, end_f = ends[keep], end_s[keep], end_f[keep]
        _search_core(*self.core, at[in_core], seconds[in_core], ferry[in_core], float(limit),
                     found.dist, found.ferry, ends, end_s, float(extra))
        if len(ends):
            there = found.dist[ends].astype(np.float64)
            t = np.where(there > 0, there - 1 + end_s, np.inf)
            k = int(np.argmin(t))
            if t[k] < found.direct_seconds:
                found.direct_seconds = float(t[k])
                found.direct_by_ferry = bool(found.ferry[ends[k]] | end_f[k])
        below = at >= self.n_core
        found.dist[at[below]], found.ferry[at[below]] = seconds[below] + 1, ferry[below]
        return found

    def nearby(self, start: int, targets: np.ndarray, limit: float
               ) -> tuple[np.ndarray, np.ndarray]:
        """(seconds + 1, or 0 if not within ``limit``; ferry) at a few places near ``start``."""
        return _nearby(start, targets.astype(np.int64), *self.up, *self.down, *self.core,
                       self.core_ids, self.level, np.float32(limit))

    def work_out(self, found: Found, limit: float, rows: np.ndarray | None = None) -> None:
        """Fill in the times below the core, all of them or what ``rows`` need.
        Places further than ``limit`` seconds count as not reached."""
        n_base, n_newer = len(self.base.places), len(self.newer.places)
        offset = self.n_core + n_base
        base_rows = newer_rows = np.empty(0, np.int64)
        if rows is not None:
            base_wanted, newer_wanted = np.zeros(n_base, np.bool_), np.zeros(n_newer, np.bool_)
            _rows_above(rows, self.newer.ip, self.newer.ix, offset, self.base.ip, self.base.ix,
                        self.n_core, newer_wanted, base_wanted)
            base_rows, newer_rows = np.flatnonzero(base_wanted), np.flatnonzero(newer_wanted)
        for layer, first, wanted in ((self.base, self.n_core, base_rows),
                                     (self.newer, offset, newer_rows)):
            if rows is None or len(wanted):
                _work_out(wanted, layer.ip, layer.ix, layer.w, layer.f, first, found.dist,
                          found.ferry)
        found.dist[found.dist > np.float32(limit + 1)] = 0


class RoadShortcuts:
    """A graph's prepared shortcuts, for times at ``targets`` (road places)."""

    def __init__(self, folder: Path, targets: np.ndarray):
        files = {p.stem: np.asarray(np.load(p, mmap_mode="r")) for p in folder.glob("*.npy")}
        self.out, self.back = (_Side(files, files["core_ids"], back, targets)
                               for back in (False, True))


def side_by_side[A, B](first: Callable[[], A], second: Callable[[], B]) -> tuple[A, B]:
    """Both at once: the searches leave Python's lock free."""
    with ThreadPoolExecutor(1) as pool:
        later = pool.submit(second)
        return first(), later.result()


def graph_stamp(meta: dict, n_nodes: int, n_links: int) -> dict:
    """What ties shortcuts to the graph they were made from."""
    return {"n_nodes": n_nodes, "n_links": n_links, "built_at": meta.get("built_at"),
            "reweighted_at": meta.get("reweighted_at")}


def usable(graph_dir: Path, stamp: dict) -> bool:
    """Whether the graph has shortcuts, made from it as it is now."""
    done = graph_dir / FOLDER / "done.json"
    return done.exists() and json.loads(done.read_text())["graph"] == stamp


def compile_kernels() -> None:
    """Run each compiled search once (see ``drive_time.compile_kernels``)."""
    def file(values, dtype):
        return _frozen(np.array(values, dtype))

    # Place 0 is below the core, which is places 1 and 2.
    links = {"ix": file([1], np.int32), "w": file([1], np.float32), "f": file([0], np.uint8)}
    below = {"ip": file([0, 1, 1, 1], np.uint32), **links}
    core = {"ip": file([0, 1, 1], np.int64), **links}
    files = {"level": file([0, -1, -1], np.int16), "core_ids": file([1, 2], np.int32)}
    for names, arrays in ((("up", "down"), below), (("core", "rcore"), core)):
        files |= {f"{name}_{k}": arr for name in names for k, arr in arrays.items()}
    for name in ("base_out", "base_back"):
        files |= {f"{name}_{k}": v for k, v in
                  (("places", file([], np.int32)), ("ip", file([0], np.int64)),
                   ("ix", file([], np.int32)), ("w", file([], np.float32)),
                   ("f", file([], np.uint8)))}
    side = _Side(files, files["core_ids"], False, np.array([0]))
    side.nearby(0, np.array([2, -1]), 9.0)
    found = side.search(0, 9.0, 1, 1.0)
    side.work_out(found, 9.0, np.array([2]))
    side.work_out(found, 9.0)
