"""Work out shortcuts across a road graph ahead of time, so long searches are quick.

    python scripts/prepare_shortcuts.py <graph_dir>

Writes ``<graph_dir>/shortcuts/``, which the app uses as soon as it's there (see
``road_shortcuts.py`` for how). ``build_drive_graph.py`` and
``reweight_drive_graph.py`` run this at the end; run it by hand for a graph built
before. North America takes about 4 minutes, 3 GB of memory and 8 GB of free disk,
3 GB of it for the result.

Each round picks places that no other picked place is linked to, the ones that
cost the fewest new links first, and takes them out. Before linking two of a
place's neighbours to each other, a small search looks for another way at least as
quick. Rounds go on until about 1% of the places are left.
"""

import argparse
import gc
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from numba import get_num_threads, get_thread_id, njit, prange

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import drive_time  # noqa: E402
import road_shortcuts  # noqa: E402
from road_shortcuts import Links  # noqa: E402

CORE_SHARE = 0.01
# Places the search for another way settles before giving up (and adding a link).
WITNESS_PLACES = 40
# Places with more links than this stay in the core.
MAX_LINKS = 24
# Stop when a round takes out less than this share of what's left.
MIN_GAIN = 0.02
BATCH = 1_000_000
# Working arrays over this size go to temporary files.
SCRATCH_BYTES = 100_000_000
HASH = 2654435761


@njit(cache=True, parallel=True)
def _choose(n, ip, ix, rp, rx, depth, max_deg):
    """This round's places: each costs less to take out than all its neighbours."""
    pri = np.empty(n, np.float32)
    for v in prange(n):
        i, o = rp[v + 1] - rp[v], ip[v + 1] - ip[v]
        # Pairs that are the same neighbour make no shortcut.
        same = 0
        a, b = ip[v], rp[v]
        while a < ip[v + 1] and b < rp[v + 1]:
            if ix[a] == rx[b]:
                same += 1
                a += 1
                b += 1
            elif ix[a] < rx[b]:
                a += 1
            else:
                b += 1
        pairs = i * o - same
        pri[v] = np.inf if max(i, o) > max_deg else 2.0 * pairs - (i + o) + depth[v]
    sel = np.zeros(n, np.uint8)
    for v in prange(n):
        p = pri[v]
        if p == np.inf:
            continue
        hv = (v * HASH) & 0xFFFFFFFF
        ok = True
        for arr_p, arr_x in ((ip, ix), (rp, rx)):
            for e in range(arr_p[v], arr_p[v + 1]):
                u = arr_x[e]
                if pri[u] < p or (pri[u] == p and ((u * HASH) & 0xFFFFFFFF) < hv):
                    ok = False
                    break
            if not ok:
                break
        sel[v] = ok
    return sel, pri


@njit(cache=True)
def _witness(ip, ix, w, sel, u, bound, settle, keys, d, state, heap_k, heap_v, touched):
    """Small search from u that avoids the picked places. Leaves the times found in
    a hash table (``keys``, ``d``) and returns how many slots of it it touched."""
    mask = keys.shape[0] - 1
    nt = 0
    s = (u * HASH) & mask
    keys[s] = u
    d[s] = 0.0
    state[s] = 0
    touched[nt] = s
    nt += 1
    heap_k[0] = 0.0
    heap_v[0] = s
    size = 1
    done = 0
    while size > 0 and done < settle:
        key, s = heap_k[0], heap_v[0]
        size -= 1
        k, v = heap_k[size], heap_v[size]
        i = 0
        while True:
            c = 2 * i + 1
            if c >= size:
                break
            if c + 1 < size and heap_k[c + 1] < heap_k[c]:
                c += 1
            if k <= heap_k[c]:
                break
            heap_k[i] = heap_k[c]
            heap_v[i] = heap_v[c]
            i = c
        heap_k[i] = k
        heap_v[i] = v
        if state[s] or key > d[s]:
            continue
        state[s] = 1
        done += 1
        x = keys[s]
        for e in range(ip[x], ip[x + 1]):
            y = ix[e]
            if sel[y]:
                continue
            nd = key + w[e]
            if nd > bound:
                continue
            t = (y * HASH) & mask
            while keys[t] != -1 and keys[t] != y:
                t = (t + 1) & mask
            if keys[t] == -1:
                if nt >= touched.shape[0] or size >= heap_k.shape[0] - 1:
                    continue
                keys[t] = y
                d[t] = nd
                state[t] = 0
                touched[nt] = t
                nt += 1
            elif nd < d[t]:
                if size >= heap_k.shape[0] - 1:
                    continue
                d[t] = nd
            else:
                continue
            i = size
            size += 1
            while i > 0:
                p = (i - 1) >> 1
                if heap_k[p] <= nd:
                    break
                heap_k[i] = heap_k[p]
                heap_v[i] = heap_v[p]
                i = p
            heap_k[i] = nd
            heap_v[i] = t
    return nt


@njit(cache=True, parallel=True)
def _shortcuts(nodes, offs, ip, ix, w, f, rp, rx, rw, rf, sel, settle, src, dst, sw, sf, cnt):
    """Shortcuts for each picked place, into its slice of the output."""
    T = get_num_threads()
    H = 4096
    keys = np.full((T, H), -1, np.int64)
    d = np.empty((T, H), np.float32)
    st = np.empty((T, H), np.uint8)
    hk = np.empty((T, H), np.float32)
    hv = np.empty((T, H), np.int64)
    tc = np.empty((T, H // 2), np.int64)
    for j in prange(nodes.shape[0]):
        t = get_thread_id()
        v = nodes[j]
        out = offs[j]
        c = 0
        o0, o1 = ip[v], ip[v + 1]
        top = np.float32(0)
        for e in range(o0, o1):
            top = max(top, w[e])
        for a in range(rp[v], rp[v + 1]):
            u = rx[a]
            if u == v:
                continue
            n_other = 0
            for e in range(o0, o1):
                n_other += ix[e] != u
            if n_other == 0:
                continue
            nt = _witness(ip, ix, w, sel, u, rw[a] + top, settle, keys[t], d[t], st[t], hk[t],
                          hv[t], tc[t])
            for e in range(o0, o1):
                x = ix[e]
                if x == u or x == v:  # noqa: SIM109 (numba has no mixed-type "in")
                    continue
                cand = rw[a] + w[e]
                s = (x * HASH) & (H - 1)
                while keys[t, s] != -1 and keys[t, s] != x:
                    s = (s + 1) & (H - 1)
                if keys[t, s] == x and d[t, s] <= cand:
                    continue
                src[out + c] = u
                dst[out + c] = x
                sw[out + c] = cand
                sf[out + c] = rf[a] | f[e]
                c += 1
            for k in range(nt):
                keys[t, tc[t, k]] = -1
        cnt[j] = c


class Scratch:
    """Big working arrays in temporary files, so the OS can page them out.
    Each file goes when its array does."""

    def __init__(self, folder, at_least=100_000_000):
        self.folder, self.at_least = folder, at_least

    def __call__(self, n, dtype):
        if n * np.dtype(dtype).itemsize < self.at_least:
            return np.empty(n, dtype)
        with tempfile.TemporaryFile(dir=self.folder) as f:
            return np.asarray(np.memmap(f, dtype, "w+", shape=(int(n),)))


@njit(cache=True, parallel=True)
def _count(new, ip, ix, c):
    for v in prange(new.shape[0]):
        if new[v] >= 0:
            k = 0
            for e in range(ip[v], ip[v + 1]):
                k += new[ix[e]] >= 0
            c[new[v] + 1] = k


@njit(cache=True)
def _count_more(new, src, c):
    for s in src:
        c[new[s] + 1] += 1


@njit(cache=True)
def _sums(c):
    for i in range(1, c.shape[0]):
        c[i] += c[i - 1]


@njit(cache=True, parallel=True)
def _fill(new, ip, ix, w, f, c, fill, X, W, F):
    for v in prange(new.shape[0]):
        a = new[v]
        if a >= 0:
            k = c[a]
            for e in range(ip[v], ip[v + 1]):
                b = new[ix[e]]
                if b >= 0:
                    X[k] = b
                    W[k] = w[e]
                    F[k] = f[e]
                    k += 1
            fill[a] = k - c[a]


@njit(cache=True)
def _fill_more(new, src, dst, sw, sf, c, fill, X, W, F):
    for i in range(src.shape[0]):
        a = new[src[i]]
        k = c[a] + fill[a]
        fill[a] += 1
        X[k] = new[dst[i]]
        W[k] = sw[i]
        F[k] = sf[i]


@njit(cache=True, parallel=True)
def _tidy(n, c, X, W, F, size):
    """Sort each place's links by (target, weight) and keep the best of each."""
    for a in prange(n):
        lo, hi = c[a], c[a + 1]
        for i in range(lo + 1, hi):
            x, y, z = X[i], W[i], F[i]
            j = i
            while j > lo and (X[j - 1] > x or (X[j - 1] == x and W[j - 1] > y)):
                X[j] = X[j - 1]
                W[j] = W[j - 1]
                F[j] = F[j - 1]
                j -= 1
            X[j] = x
            W[j] = y
            F[j] = z
        k = lo
        for i in range(lo, hi):
            if X[i] != a and (k == lo or X[k - 1] != X[i]):
                X[k] = X[i]
                W[k] = W[i]
                F[k] = F[i]
                k += 1
        size[a + 1] = k - lo


@njit(cache=True, parallel=True)
def _pack(n, c, q, X, W, F, X2, W2, F2):
    for a in prange(n):
        k = q[a + 1] - q[a]
        X2[q[a]:q[a] + k] = X[c[a]:c[a] + k]
        W2[q[a]:q[a] + k] = W[c[a]:c[a] + k]
        F2[q[a]:q[a] + k] = F[c[a]:c[a] + k]


def _bucket(scratch: Scratch, n: int, new: np.ndarray, links: Links, src: np.ndarray,
            dst: np.ndarray, sw: np.ndarray, sf: np.ndarray) -> Links:
    """Remaining links plus shortcuts as a sorted, deduplicated CSR."""
    ip, ix, w, f = links
    c = scratch(n + 1, np.int64)
    c[:] = 0
    _count(new, ip, ix, c)
    _count_more(new, src, c)
    _sums(c)
    X, W, F = scratch(c[n], np.int32), scratch(c[n], np.float32), scratch(c[n], np.uint8)
    fill = np.zeros(n, np.int32)
    _fill(new, ip, ix, w, f, c, fill, X, W, F)
    _fill_more(new, src, dst, sw, sf, c, fill, X, W, F)
    del fill
    q = scratch(n + 1, np.int64)
    q[:] = 0
    _tidy(n, c, X, W, F, q)
    _sums(q)
    X2, W2, F2 = scratch(q[n], np.int32), scratch(q[n], np.float32), scratch(q[n], np.uint8)
    _pack(n, c, q, X, W, F, X2, W2, F2)
    return q, X2, W2, F2


@njit(cache=True, parallel=True)
def _take(nodes, ids, ip, ix, w, f, o, X, W, F):
    """Picked places' links, neighbours by their number in the whole graph."""
    for j in prange(nodes.shape[0]):
        k = o[j]
        for e in range(ip[nodes[j]], ip[nodes[j] + 1]):
            X[k] = ids[ix[e]]
            W[k] = w[e]
            F[k] = f[e]
            k += 1


@njit(cache=True, parallel=True)
def _deepen(nodes, ip, ix, rp, rx, depth):
    for j in prange(nodes.shape[0]):  # threads may race here, but it's only a priority
        v = nodes[j]
        for e in range(ip[v], ip[v + 1]):
            depth[ix[e]] = max(depth[ix[e]], depth[v] + 1)
        for e in range(rp[v], rp[v + 1]):
            depth[rx[e]] = max(depth[rx[e]], depth[v] + 1)


@njit(cache=True, parallel=True)
def _mask(offs, cnt):
    k = np.zeros(offs[-1], np.bool_)
    for j in prange(cnt.shape[0]):
        k[offs[j]:offs[j] + cnt[j]] = True
    return k


@njit(cache=True, parallel=True)
def _place(q, X, W, F, nodes, o, x, w, f):
    for j in prange(nodes.shape[0]):
        a = q[nodes[j]]
        k = o[j + 1] - o[j]
        X[a:a + k] = x[o[j]:o[j + 1]]
        W[a:a + k] = w[o[j]:o[j + 1]]
        F[a:a + k] = f[o[j]:o[j + 1]]


def contract(out_links: Links, in_links: Links, folder: Path, core_share: float = CORE_SHARE,
             log=print) -> np.ndarray:
    """Take places out round by round and write what's left and each place's
    links to ``folder``. Links are (starts, places, seconds, ferry flags), by the
    place they leave and by the place they lead to. Returns the core's places."""
    scratch = Scratch(folder, SCRATCH_BYTES)
    N = len(out_links[0]) - 1
    t0 = time.time()
    g, r = out_links, in_links
    ids = np.arange(N, dtype=np.int32)
    depth = np.zeros(N, np.float32)
    level = np.full(N, -1, np.int16)  # the round a place went in, -1 = core
    parts: dict[str, list] = {"up": [], "down": []}
    rnd = 0

    def save(name, arr):
        np.save(folder / f"{name}.npy", arr)

    while True:
        n = len(ids)
        sel, _ = _choose(n, g[0], g[1], r[0], r[1], depth, MAX_LINKS)
        nodes = np.flatnonzero(sel)
        if n <= core_share * N or len(nodes) < MIN_GAIN * n:
            break
        deg_i = r[0][nodes + 1] - r[0][nodes]
        deg_o = g[0][nodes + 1] - g[0][nodes]
        new_links = []
        for lo in range(0, len(nodes), BATCH):
            b = nodes[lo:lo + BATCH]
            offs = np.r_[0, np.cumsum(deg_i[lo:lo + BATCH] * deg_o[lo:lo + BATCH])]
            S = np.empty(offs[-1], np.int32)
            D = np.empty(offs[-1], np.int32)
            SW = np.empty(offs[-1], np.float32)
            SF = np.empty(offs[-1], np.uint8)
            cnt = np.zeros(len(b), np.int64)
            _shortcuts(b, offs, *g, *r, sel, WITNESS_PLACES, S, D, SW, SF, cnt)
            keep = _mask(offs, cnt)
            new_links.append((S[keep], D[keep], SW[keep], SF[keep]))
            del S, D, SW, SF, keep
        S, D, SW, SF = (np.concatenate(x) for x in zip(*new_links, strict=True))
        del new_links
        for name, side, deg in (("up", g, deg_o), ("down", r, deg_i)):
            o = np.r_[0, np.cumsum(deg)]
            out = scratch(o[-1], np.int32), scratch(o[-1], np.float32), scratch(o[-1], np.uint8)
            _take(nodes, ids, *side, o, *out)
            parts[name].append((ids[nodes], o, *out))
        level[ids[nodes]] = rnd
        _deepen(nodes, g[0], g[1], r[0], r[1], depth)
        new = np.full(n, -1, np.int32)
        left = np.flatnonzero(sel == 0)
        new[left] = np.arange(len(left), dtype=np.int32)
        del nodes, deg_i, deg_o, sel, out, side
        g = _bucket(scratch, len(left), new, g, S, D, SW, SF)
        r = _bucket(scratch, len(left), new, r, D, S, SW, SF)
        ids, depth = ids[left], depth[left]
        rnd += 1
        log(f"round {rnd}: {len(left):,} left, {len(g[1]):,} links "
            f"({len(g[1]) / max(len(left), 1):.1f} each), {len(S):,} shortcuts, "
            f"{time.time() - t0:.0f} s")
        del S, D, SW, SF, new, left
        gc.collect()
    save("level", level)
    save("core_ids", ids)
    for core, arrs in (("core", g), ("rcore", r)):
        for k, v in zip(("ip", "ix", "w", "f"), arrs, strict=True):
            save(f"{core}_{k}", v)
    total = {}
    for name in ("up", "down"):
        q = np.zeros(N + 1, np.int64)
        for p in parts[name]:
            q[p[0] + 1] = np.diff(p[1])
        _sums(q)
        total[name] = int(q[-1])
        final = [np.lib.format.open_memmap(folder / f"{name}_{k}.npy", "w+", t, (total[name],))
               for k, t in (("ix", np.int32), ("w", np.float32), ("f", np.uint8))]
        while parts[name]:
            _place(q, *(np.asarray(x) for x in final), *parts[name].pop())
        del final
        if total[name] >= 2**32:
            raise RuntimeError("too many links for 32-bit starts")
        save(f"{name}_ip", q.astype(np.uint32))
    log(f"done: core {len(ids):,} of {N:,}, {len(g[1]):,} core links, {total['up']:,} up, "
        f"{total['down']:,} down, {time.time() - t0:.0f} s")
    return ids


@njit(cache=True, parallel=True)
def _flag_reversed(ip, ix, f, rp, rx, out):
    """Ferry flags for the links by the place they lead to."""
    for v in prange(rp.shape[0] - 1):
        for e in range(rp[v], rp[v + 1]):
            u = rx[e]
            for k in range(ip[u], ip[u + 1]):
                if ix[k] == v and f[k]:
                    out[e] = 1
                    break


def prepare(graph_dir: str | Path, core_share: float = CORE_SHARE, log=print) -> None:
    """Write ``graph_dir``'s shortcuts, replacing any it has once they're done."""
    graph_dir = Path(graph_dir)
    g = drive_time.DriveTimeGraph(graph_dir)
    if not g.has_reverse:
        raise RuntimeError(f"{graph_dir} has no reversed graph; rebuild it")
    final = graph_dir / road_shortcuts.FOLDER
    folder = final.with_name(final.name + ".tmp")
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir()

    rev_ferry = g.rev_edge_ferry
    if not (graph_dir / "rev_edge_ferry.npy").exists():  # graphs built before Dec 2026
        rev_ferry = np.zeros(len(g.rev_indices), np.uint8)
        _flag_reversed(g.indptr, g.indices, g.edge_ferry, g.rev_indptr, g.rev_indices, rev_ferry)
    core_ids = contract((g.indptr, g.indices, g.weights, g.edge_ferry),
                        (g.rev_indptr, g.rev_indices, g.rev_weights, rev_ferry), folder,
                        core_share, log)

    # What the graph's own hotspots need, so the app doesn't have to look it up.
    targets = np.unique(np.concatenate([g._hs_u, g._hs_v, g._hs_land, g._hs_land_sink]))
    targets = targets[targets >= 0]

    files = {p.stem: np.asarray(np.load(p, mmap_mode="r")) for p in folder.glob("*.npy")}
    for name, links in (("base_out", "down"), ("base_back", "up")):
        lookup = road_shortcuts.Lookup()
        lookup.add(core_ids)
        layer = road_shortcuts.make_layer(
            targets, road_shortcuts.links_of(files, links), files["level"], lookup)
        for k in ("places", "ip", "ix", "w", "f"):
            np.save(folder / f"{name}_{k}.npy", getattr(layer, k))
    del layer, files
    gc.collect()  # Windows can't rename a folder with files still open in it
    (folder / "done.json").write_text(json.dumps(
        {"graph": road_shortcuts.graph_stamp(g.meta, g.n_nodes, len(g.indices)),
         "core_places": len(core_ids)}, indent=2))
    if final.exists():
        shutil.rmtree(final)
    folder.rename(final)
    log(f"wrote {final}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("graph_dir")
    prepare(ap.parse_args(argv).graph_dir)


if __name__ == "__main__":
    main()
