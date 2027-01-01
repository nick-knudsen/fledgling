"""Prototype: contract unimportant places, round by round, leaving a small core.

prepare(...)  -> dict of arrays; Searcher answers one-to-all-hotspots queries.
Distances stay exact (float32 rounding aside).
"""
import gc
import heapq
import json
import tempfile
import time
from pathlib import Path
import numpy as np
from numba import njit, prange, get_num_threads, get_thread_id


@njit(cache=True, parallel=True)
def _choose(n, ip, ix, rp, rx, depth, max_deg):
    """An independent set of the nodes cheapest to contract (by in*out shortcuts)."""
    pri = np.empty(n, np.float32)
    for v in prange(n):
        i, o = rp[v + 1] - rp[v], ip[v + 1] - ip[v]
        # Pairs that are the same neighbour make no shortcut.
        same = 0
        a, b = ip[v], rp[v]
        while a < ip[v + 1] and b < rp[v + 1]:
            if ix[a] == rx[b]:
                same += 1; a += 1; b += 1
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
        hv = (v * 2654435761) & 0xFFFFFFFF
        ok = True
        for arr_p, arr_x in ((ip, ix), (rp, rx)):
            for e in range(arr_p[v], arr_p[v + 1]):
                u = arr_x[e]
                if pri[u] < p or (pri[u] == p and ((u * 2654435761) & 0xFFFFFFFF) < hv):
                    ok = False
                    break
            if not ok:
                break
        sel[v] = ok
    return sel, pri


@njit(cache=True)
def _witness(ip, ix, w, sel, u, bound, settle, keys, d, state, heap_k, heap_v, touched):
    """Small search from u avoiding chosen nodes; fills an open-address table."""
    mask = keys.shape[0] - 1
    nt = 0
    s = (u * 2654435761) & mask
    keys[s] = u; d[s] = 0.0; state[s] = 0; touched[nt] = s; nt += 1
    heap_k[0] = 0.0; heap_v[0] = s; size = 1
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
            heap_k[i] = heap_k[c]; heap_v[i] = heap_v[c]; i = c
        heap_k[i] = k; heap_v[i] = v
        if state[s] or key > d[s]:
            continue
        state[s] = 1; done += 1
        x = keys[s]
        for e in range(ip[x], ip[x + 1]):
            y = ix[e]
            if sel[y]:
                continue
            nd = key + w[e]
            if nd > bound:
                continue
            t = (y * 2654435761) & mask
            while keys[t] != -1 and keys[t] != y:
                t = (t + 1) & mask
            if keys[t] == -1:
                if nt >= touched.shape[0] or size >= heap_k.shape[0] - 1:
                    continue
                keys[t] = y; d[t] = nd; state[t] = 0; touched[nt] = t; nt += 1
            elif nd < d[t]:
                if size >= heap_k.shape[0] - 1:
                    continue
                d[t] = nd
            else:
                continue
            i = size; size += 1
            while i > 0:
                p = (i - 1) >> 1
                if heap_k[p] <= nd:
                    break
                heap_k[i] = heap_k[p]; heap_v[i] = heap_v[p]; i = p
            heap_k[i] = nd; heap_v[i] = t
    return nt


@njit(cache=True, parallel=True)
def _shortcuts(nodes, offs, ip, ix, w, f, rp, rx, rw, rf, sel, settle, src, dst, sw, sf, cnt):
    """Shortcuts for each chosen node, into its slice of the output."""
    T = get_num_threads()
    H = 4096
    keys = np.full((T, H), -1, np.int64); d = np.empty((T, H), np.float32)
    st = np.empty((T, H), np.uint8); hk = np.empty((T, H), np.float32)
    hv = np.empty((T, H), np.int64); tc = np.empty((T, H // 2), np.int64)
    for j in prange(nodes.shape[0]):
        t = get_thread_id()
        v = nodes[j]; out = offs[j]; c = 0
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
                if x == u or x == v:
                    continue
                cand = rw[a] + w[e]
                s = (x * 2654435761) & (H - 1)
                while keys[t, s] != -1 and keys[t, s] != x:
                    s = (s + 1) & (H - 1)
                if keys[t, s] == x and d[t, s] <= cand:
                    continue
                src[out + c] = u; dst[out + c] = x; sw[out + c] = cand
                sf[out + c] = rf[a] | f[e]; c += 1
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
        with tempfile.TemporaryFile(dir=self.folder) as f:   # starts as zeros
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
                    X[k] = b; W[k] = w[e]; F[k] = f[e]; k += 1
            fill[a] = k - c[a]


@njit(cache=True)
def _fill_more(new, src, dst, sw, sf, c, fill, X, W, F):
    for i in range(src.shape[0]):
        a = new[src[i]]; k = c[a] + fill[a]; fill[a] += 1
        X[k] = new[dst[i]]; W[k] = sw[i]; F[k] = sf[i]


@njit(cache=True, parallel=True)
def _tidy(n, c, X, W, F, size):
    """Sort each node's links by (target, weight) and keep the best of each."""
    for a in prange(n):
        lo, hi = c[a], c[a + 1]
        for i in range(lo + 1, hi):
            x, y, z = X[i], W[i], F[i]
            j = i
            while j > lo and (X[j - 1] > x or (X[j - 1] == x and W[j - 1] > y)):
                X[j] = X[j - 1]; W[j] = W[j - 1]; F[j] = F[j - 1]; j -= 1
            X[j] = x; W[j] = y; F[j] = z
        k = lo
        for i in range(lo, hi):
            if X[i] != a and (k == lo or X[k - 1] != X[i]):
                X[k] = X[i]; W[k] = W[i]; F[k] = F[i]; k += 1
        size[a + 1] = k - lo


@njit(cache=True, parallel=True)
def _pack(n, c, q, X, W, F, X2, W2, F2):
    for a in prange(n):
        k = q[a + 1] - q[a]
        X2[q[a]:q[a] + k] = X[c[a]:c[a] + k]
        W2[q[a]:q[a] + k] = W[c[a]:c[a] + k]
        F2[q[a]:q[a] + k] = F[c[a]:c[a] + k]


def _bucket(scratch, n, new, ip, ix, w, f, src, dst, sw, sf):
    """Remaining links plus shortcuts as a sorted, deduplicated CSR."""
    c = scratch(n + 1, np.int64); c[:] = 0
    _count(new, ip, ix, c)
    _count_more(new, src, c)
    _sums(c)
    X, W, F = scratch(c[n], np.int32), scratch(c[n], np.float32), scratch(c[n], np.uint8)
    fill = np.zeros(n, np.int32)
    _fill(new, ip, ix, w, f, c, fill, X, W, F)
    _fill_more(new, src, dst, sw, sf, c, fill, X, W, F)
    del fill
    q = scratch(n + 1, np.int64); q[:] = 0
    _tidy(n, c, X, W, F, q)
    _sums(q)
    X2, W2, F2 = scratch(q[n], np.int32), scratch(q[n], np.float32), scratch(q[n], np.uint8)
    _pack(n, c, q, X, W, F, X2, W2, F2)
    return q, X2, W2, F2


@njit(cache=True, parallel=True)
def _take(nodes, ids, ip, ix, w, f, o, X, W, F):
    """Chosen nodes' links, neighbours as original ids."""
    for j in prange(nodes.shape[0]):
        k = o[j]
        for e in range(ip[nodes[j]], ip[nodes[j] + 1]):
            X[k] = ids[ix[e]]; W[k] = w[e]; F[k] = f[e]; k += 1


@njit(cache=True, parallel=True)
def _deepen(nodes, ip, ix, rp, rx, depth):
    for j in prange(nodes.shape[0]):   # racy max is harmless: only a priority
        v = nodes[j]
        for e in range(ip[v], ip[v + 1]):
            depth[ix[e]] = max(depth[ix[e]], depth[v] + 1)
        for e in range(rp[v], rp[v + 1]):
            depth[rx[e]] = max(depth[rx[e]], depth[v] + 1)


def prepare(ip, ix, w, f, rp, rx, rw, rf, folder, core_share=0.01, settle=40, max_deg=24,
            log=print, min_gain=0.02, batch=1_000_000, scratch_over=100_000_000):
    """Writes the prepared arrays to ``folder`` as .npy files."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    scratch = Scratch(folder, scratch_over)
    N = len(ip) - 1
    t0 = time.time()
    g, r = (ip, ix, w, f), (rp, rx, rw, rf)
    ids = np.arange(N, dtype=np.int32)
    depth = np.zeros(N, np.float32)
    level = np.full(N, -1, np.int16)      # round contracted in; -1 = core
    parts = {"up": [], "down": []}
    rnd = 0

    def save(name, arr):
        np.save(folder / f"{name}.npy", arr)

    while True:
        n = len(ids)
        sel, _ = _choose(n, g[0], g[1], r[0], r[1], depth, max_deg)
        nodes = np.flatnonzero(sel)
        if n <= core_share * N or len(nodes) < min_gain * n:
            break
        deg_i = r[0][nodes + 1] - r[0][nodes]; deg_o = g[0][nodes + 1] - g[0][nodes]
        new_links = []
        for lo in range(0, len(nodes), batch):
            b = nodes[lo:lo + batch]
            offs = np.r_[0, np.cumsum(deg_i[lo:lo + batch] * deg_o[lo:lo + batch])]
            S = np.empty(offs[-1], np.int32); D = np.empty(offs[-1], np.int32)
            SW = np.empty(offs[-1], np.float32); SF = np.empty(offs[-1], np.uint8)
            cnt = np.zeros(len(b), np.int64)
            _shortcuts(b, offs, *g, *r, sel, settle, S, D, SW, SF, cnt)
            keep = _mask(offs, cnt)
            new_links.append((S[keep], D[keep], SW[keep], SF[keep]))
            del S, D, SW, SF, keep
        S, D, SW, SF = (np.concatenate(x) for x in zip(*new_links))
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
        g = _bucket(scratch, len(left), new, *g, S, D, SW, SF)
        r = _bucket(scratch, len(left), new, *r, D, S, SW, SF)
        ids, depth = ids[left], depth[left]
        rnd += 1
        log(f"round {rnd}: {len(left):,} left, {len(g[1]):,} links "
            f"({len(g[1]) / max(len(left), 1):.1f} each), {len(S):,} shortcuts, "
            f"{time.time() - t0:.0f} s")
        del S, D, SW, SF, new, left
        gc.collect()
    save("level", level)
    save("core_ids", ids)
    for side, arrs in (("core", g), ("rcore", r)):
        for k, v in zip(("ip", "ix", "w", "f"), arrs):
            save(f"{side}_{k}", v)
    total = {}
    for name in ("up", "down"):
        q = np.zeros(N + 1, np.int64)
        for p in parts[name]:
            q[p[0] + 1] = np.diff(p[1])
        _sums(q)
        total[name] = int(q[-1])
        out = [np.lib.format.open_memmap(folder / f"{name}_{k}.npy", "w+", t, (total[name],))
               for k, t in (("ix", np.int32), ("w", np.float32), ("f", np.uint8))]
        while parts[name]:
            _place(q, *(np.asarray(x) for x in out), *parts[name].pop())
        del out
        save(f"{name}_ip", q.astype(np.uint32 if total[name] < 2**32 else np.int64))
    log(f"done: core {len(ids):,} of {N:,}, {len(g[1]):,} core links, {total['up']:,} up, "
        f"{total['down']:,} down, {time.time() - t0:.0f} s")
    (folder / "done.json").write_text(json.dumps({"places": N, "core": len(ids)}))
    return load(folder)


def load(folder):
    return {p.stem: np.load(p, mmap_mode="r") for p in Path(folder).glob("*.npy")}


@njit(cache=True, parallel=True)
def _mask(offs, cnt):
    k = np.zeros(offs[-1], np.bool_)
    for j in prange(cnt.shape[0]):
        k[offs[j]:offs[j] + cnt[j]] = True
    return k


@njit(cache=True, parallel=True)
def _place(q, X, W, F, nodes, o, x, w, f):
    for j in prange(nodes.shape[0]):
        a = q[nodes[j]]; k = o[j + 1] - o[j]
        X[a:a + k] = x[o[j]:o[j + 1]]; W[a:a + k] = w[o[j]:o[j + 1]]; F[a:a + k] = f[o[j]:o[j + 1]]


# --- searching ---------------------------------------------------------------

@njit(cache=True)
def _closure(targets, ip, ix, level):
    """Every contracted node a target's time can depend on, highest round first."""
    seen = np.zeros(level.shape[0], np.uint8)
    cap = 1024; st = np.empty(cap, np.int32); n = 0
    for t in targets:
        if t >= 0 and level[t] >= 0 and not seen[t]:
            seen[t] = 1
            if n == cap:
                st = np.concatenate((st, np.empty(cap, np.int32))); cap *= 2
            st[n] = t; n += 1
    i = 0
    while i < n:
        v = st[i]; i += 1
        for e in range(np.int64(ip[v]), np.int64(ip[v + 1])):
            u = ix[e]
            if level[u] >= 0 and not seen[u]:
                seen[u] = 1
                if n == cap:
                    st = np.concatenate((st, np.empty(cap, np.int32))); cap *= 2
                st[n] = u; n += 1
    return st[:n]


@njit(cache=True)
def _climb(s, ip, ix, w, f, level):
    """Search up from one place. Returns nodes, times, ferry flags (all reached)."""
    nodes = [np.int64(s)]; ds = [np.float32(0)]; fs = [np.uint8(0)]; at = {np.int64(s): 0}
    todo = [(np.int64(level[s]), 0)]
    if level[s] < 0:
        todo.pop()
    while todo:    # rounds only go up, so each place is final when popped
        _, i = heapq.heappop(todo)
        v = nodes[i]
        for e in range(np.int64(ip[v]), np.int64(ip[v + 1])):
            u = np.int64(ix[e]); nd = ds[i] + w[e]
            if u not in at:
                at[u] = len(nodes); nodes.append(u); ds.append(nd); fs.append(fs[i] | f[e])
                if level[u] >= 0:
                    heapq.heappush(todo, (np.int64(level[u]), at[u]))
            elif nd < ds[at[u]]:
                ds[at[u]] = nd; fs[at[u]] = fs[i] | f[e]
    return np.array(nodes), np.array(ds), np.array(fs)


@njit(cache=True, nogil=True)
def _core(ip, ix, w, f, starts, sd, sf, limit, slot_s, dist, fer, ends, ed, extra):
    """Time-slot search over the core from several starts. dist: time + 1, 0 = not reached.
    With ends (and their extra times ed), stops at the best way to them + extra."""
    ns = int(limit / slot_s) + 2
    head = np.full(ns, -1, np.int64)
    cap = 1 << 16
    node = np.empty(cap, np.int32); nxt = np.empty(cap, np.int64); n = 0
    done = np.zeros(dist.shape[0], np.uint8)
    for i in range(starts.shape[0]):
        v = starts[i]
        if sd[i] <= limit and (dist[v] == 0 or sd[i] + 1 < dist[v]):
            dist[v] = sd[i] + 1; fer[v] = sf[i]
            k = int(sd[i] / slot_s); node[n] = v; nxt[n] = head[k]; head[k] = n; n += 1
    slot = 0; count = 0; best = np.inf
    while slot < ns and slot * slot_s <= limit:
        while head[slot] >= 0:
            i = head[slot]; head[slot] = nxt[i]; u = node[i]
            du = dist[u]
            if int((du - 1) / slot_s) < slot or (done[u] and done[u] == 1):
                continue
            done[u] = 1; count += 1
            for e in range(ip[u], ip[u + 1]):
                v = ix[e]; nd = du + w[e]
                if nd - 1 <= limit and (dist[v] == 0 or nd < dist[v]):
                    dist[v] = nd; fer[v] = fer[u] | f[e]; done[v] = 0
                    if n == cap:
                        node = np.concatenate((node, np.empty(cap, np.int32)))
                        nxt = np.concatenate((nxt, np.empty(cap, np.int64))); cap *= 2
                    k = max(slot, int((nd - 1) / slot_s))
                    node[n] = v; nxt[n] = head[k]; head[k] = n; n += 1
        slot += 1
        if ends.shape[0]:
            for i in range(ends.shape[0]):
                if dist[ends[i]] > 0:
                    best = min(best, dist[ends[i]] - 1 + ed[i])
            limit = min(limit, best + extra)
    return count


@njit(cache=True, nogil=True)
def _settle_down(ip, ix, w, f, ncore, dist, fer):
    """Times at the closure, highest first. dist holds core then closure."""
    for j in range(ip.shape[0] - 1):
        a = ncore + j
        best = dist[a] if dist[a] > 0 else np.float32(np.inf)
        bf = fer[a]
        for e in range(ip[j], ip[j + 1]):
            du = dist[ix[e]]
            if du > 0 and du + w[e] < best:
                best = du + w[e]; bf = fer[ix[e]] | f[e]
        if best < np.inf:
            dist[a] = best; fer[a] = bf


class Searcher:
    """``targets``: every node whose time will be read."""

    def __init__(self, r, targets):
        self.r = r
        self.n_core = len(r["core_ids"])
        self.level = r["level"]
        self.core_of = np.full(len(self.level), -1, np.int32)
        self.core_of[r["core_ids"]] = np.arange(self.n_core, dtype=np.int32)
        self.sides = []
        for down in ("down", "up"):   # forward times come down in-links; backward ones out-links
            c = _closure(targets.astype(np.int32), r[down + "_ip"], r[down + "_ix"], self.level)
            c = c[np.lexsort((c, -self.level[c].astype(np.int32)))]
            at = self.core_of.copy()
            at[c] = self.n_core + np.arange(len(c), dtype=np.int32)
            a = r[down + "_ip"][c].astype(np.int64); k = r[down + "_ip"][c + 1].astype(np.int64) - a
            o = np.r_[0, np.cumsum(k)]
            e = np.repeat(a - o[:-1], k) + np.arange(o[-1])
            self.sides.append((at, c, o, at[r[down + "_ix"][e]], r[down + "_w"][e], r[down + "_f"][e]))

    def run(self, s, limit, back=False, slot_s=60.0, end=None, extra=0.0):
        """(dist + 1, ferry, index of node) from s, or to s with back."""
        r, (at, c, o, x, w, f) = self.r, self.sides[int(back)]
        up, other, core = ("down", "up", "rcore_") if back else ("up", "down", "core_")
        nodes, ds, fs = _climb(int(s), r[up + "_ip"], r[up + "_ix"], r[up + "_w"], r[up + "_f"],
                               self.level)
        dist = np.zeros(self.n_core + len(c), np.float32); fer = np.zeros(len(dist), np.uint8)
        k = self.core_of[nodes]; incore = k >= 0
        here = at[nodes]; h = (here >= self.n_core)
        ends, ed = np.empty(0, np.int32), np.empty(0, np.float32)
        if end is not None:
            en, edd, ef = _climb(int(end), r[other + "_ip"], r[other + "_ix"], r[other + "_w"],
                                 r[other + "_f"], self.level)
            ends = self.core_of[en]; ed = edd[ends >= 0]; ends = ends[ends >= 0]
        self.visited = _core(r[core + "ip"], r[core + "ix"], r[core + "w"], r[core + "f"],
                             k[incore], ds[incore], fs[incore], np.float32(limit), slot_s, dist,
                             fer, ends, ed, extra)
        dist[here[h]] = ds[h] + 1; fer[here[h]] = fs[h]
        _settle_down(o, x, w, f, self.n_core, dist, fer)
        direct = None
        if end is not None:   # through the core, or meeting below it
            both = dict(zip(nodes.tolist(), zip(ds.tolist(), fs.tolist())))
            direct = (np.inf, 0)
            for v, d2, f2 in zip(en.tolist(), edd.tolist(), ef.tolist()):
                j = self.core_of[v]
                if j >= 0 and dist[j] > 0:
                    direct = min(direct, (float(dist[j]) - 1 + d2, int(fer[j]) | f2))
                elif v in both:
                    direct = min(direct, (both[v][0] + d2, both[v][1] | f2))
        return dist, fer, at, direct
