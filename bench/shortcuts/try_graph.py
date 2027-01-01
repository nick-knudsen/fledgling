"""Prepare shortcuts for a road graph and compare searches with today's.

python try_graph.py <repo checkout> <graph dir> <output folder> [core share, default 0.01]
Big working arrays are temporary files in the output folder, several GB for North America.
"""
import sys
import time
from pathlib import Path
import numpy as np
sys.path[:0] = [str(Path(__file__).resolve().parent), sys.argv[1]]
import drive_time as d  # noqa: E402
import shortcuts as S  # noqa: E402

def peak():
    try:
        import psutil
        m = psutil.Process().memory_info()
        return f"now {m.rss / 1e9:.1f} GB with files, peak {getattr(m, 'peak_wset', m.rss) / 1e9:.1f}; own peak {getattr(m, 'peak_pagefile', 0) / 1e9:.1f} GB"
    except ImportError:
        return "no psutil"

g = d.DriveTimeGraph(sys.argv[2])
share = float(sys.argv[4]) if len(sys.argv) > 4 else .01
out = sys.argv[3]
if (Path(out) / "done.json").exists():
    r = S.load(out)
else:
    t = time.time()
    r = S.prepare(g.indptr, g.indices, g.weights, g.edge_ferry, g.rev_indptr, g.rev_indices,
                  g.rev_weights, g.rev_edge_ferry, out, core_share=share)
    print(f"prepared in {time.time() - t:.0f} s, {peak()}, "
          f"{sum(a.nbytes for a in r.values()) / 1e9:.2f} GB of arrays")
T = np.unique(np.concatenate([g._hs_u, g._hs_v, g._hs_land, g._hs_land_sink])); T = T[T >= 0]
t = time.time(); q = S.Searcher(r, T)
print(f"{len(T):,} places to read, below the core: {[len(s[1]) for s in q.sides]} places, "
      f"{[len(s[3]) for s in q.sides]} links; set up in {time.time() - t:.1f} s; {peak()}")

NA = {"NYC": (40.75, -73.99), "LA": (34.05, -118.24), "Seattle": (47.61, -122.33),
      "Miami": (25.77, -80.2), "Burlington": (44.48, -73.21), "Chicago": (41.88, -87.63),
      "Kansas": (38.5, -98.3)}
NZ = {"Auckland": (-36.85, 174.76), "Wellington": (-41.29, 174.78),
      "Christchurch": (-43.53, 172.63), "Queenstown": (-45.03, 168.66)}
at = {k: n for k, p in {**NA, **NZ}.items() if (n := g._snap_one(*p)) >= 0}
warm = next(iter(at.values()))
q.run(warm, 60.0, end=warm); q.run(warm, 60.0, True)

print("\none start to every hotspot place, ms (median of 5) against bounded_dijkstra")
for name, s in at.items():
    for hours in (1, 8, 48) if name in ("NYC", "Auckland") else (1, 8):
        for back in (False, True):
            ms = []
            for _ in range(5):
                t = time.perf_counter(); dist, fer, pos, _ = q.run(s, hours * 3600, back)
                ms.append((time.perf_counter() - t) * 1e3)
            D, F = np.zeros(g.n_nodes, np.float32), np.zeros(g.n_nodes, np.uint8)
            gr = ((g.rev_indptr, g.rev_indices, g.rev_weights, g.rev_edge_ferry) if back
                  else (g.indptr, g.indices, g.weights, g.edge_ferry))
            t = time.perf_counter(); d.bounded_dijkstra(*gr, s, np.float32(hours * 3600), D, F)
            old = (time.perf_counter() - t) * 1e3
            a, b = dist[pos[T]].astype(float), D[T].astype(float)
            lim = hours * 3600 + 1
            a[a > lim] = 0
            both = (a > 0) & (b > 0)
            edge = (a > 0) != (b > 0)
            near_edge = np.maximum(a, b) > lim - .1
            diff = np.abs(a - b)[both]
            print(f"{name:12}{hours:3} h {'to  ' if back else 'from'} {np.median(ms):8.1f} now {old:8.0f}"
                  f" | reached {both.sum():,}, only one reached {(edge & ~near_edge).sum()}, "
                  f"most seconds apart {diff.max() if len(diff) else 0:.3f}, over 0.1 s: {(diff > .1).sum()}, "
                  f"ferry flag differs {((fer[pos[T]] ^ F[T])[both] & 1).sum()}, core visited {q.visited:,}")

print("\nroutes: both ways for every hotspot place, 480 extra minutes")
names = list(at)
for a, b in zip(names, names[1:] + names[:1]):
    t = time.perf_counter()
    *_, (direct, _) = q.run(at[a], 48 * 3600, end=at[b], extra=480 * 60)
    q.run(at[b], direct + 480 * 60, back=True) if np.isfinite(direct) else None
    print(f"{a} to {b}: direct {direct / 3600:.2f} h, {(time.perf_counter() - t) * 1e3:.0f} ms")
print(peak())
