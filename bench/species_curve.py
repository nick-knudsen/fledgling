"""Does the time curve differ by species?   python species_curve.py checklists.parquet detections.parquet
Same model as curve.py: P(species on a checklist of t minutes) = 1 - exp(-rate * (t/60)**b), one rate per group
(hotspot + season) and species, but b is fitted per species. Hotspots are split into two random halves and b is
fitted in each too: if species really differ, the halves agree."""
import sys, zlib
import duckdb, numpy as np
con = duckdb.connect(); C, S = sys.argv[1:3]
g = con.execute(f"""SELECT grp, count(*) n FROM '{C}' WHERE minutes BETWEEN 5 AND 300 GROUP BY 1
    HAVING count(*) >= 40 AND quantile_cont(minutes, .9) >= 2 * quantile_cont(minutes, .1) ORDER BY hash(grp) LIMIT 300""").fetchall()
BS = np.round(np.arange(.05, 1.96, .05), 2); LL = {}; N = {}; G = {}
names_all = {}
for grp, _ in g:
    half = zlib.crc32(str(grp).split("_")[0].split("-")[0].split("|")[0].split(" ")[0].encode()) % 2
    ck = con.execute(f"SELECT cid, minutes FROM '{C}' WHERE grp = ? AND minutes BETWEEN 5 AND 300 ORDER BY hash(cid) LIMIT 1500", [grp]).fetchnumpy()
    ids = np.sort(ck["cid"]); t = np.asarray(ck["minutes"], float)[np.argsort(ck["cid"])]
    det = con.execute(f"SELECT DISTINCT d.cid, d.species FROM '{S}' d WHERE d.cid IN (SELECT cid FROM '{C}' WHERE grp = ?)", [grp]).fetchnumpy()
    ok = np.isin(det["cid"], ids)
    if not ok.any(): continue
    names, si = np.unique(np.asarray(det["species"])[ok].astype(str), return_inverse=True)
    Y = np.zeros((len(ids), len(names)), bool); Y[np.searchsorted(ids, det["cid"][ok]), si] = True
    keep = (Y.sum(0) >= 5) & (Y.sum(0) <= len(Y) - 5); Y = Y[:, keep]; names = names[keep]; k = Y.sum(0)
    if not len(k): continue
    out = np.zeros((len(BS), len(k)))
    for bi, b in enumerate(BS):
        x = (t / 60) ** b; lo, hi = np.full(len(k), -14.0), np.full(len(k), 5.0)
        for _ in range(35):
            mid = (lo + hi) / 2; e = (1 - np.exp(-np.exp(mid)[None, :] * x[:, None])).sum(0); up = e < k
            lo = np.where(up, mid, lo); hi = np.where(up, hi, mid)
        q = np.clip(1 - np.exp(-np.exp(lo)[None, :] * x[:, None]), 1e-9, 1 - 1e-9)
        out[bi] = np.where(Y, np.log(q), np.log1p(-q)).sum(0)
    for j, s in enumerate(names):
        LL.setdefault(s, np.zeros((2, len(BS))))[half] += out[:, j]; N[s] = N.get(s, 0) + int(k[j]); G.setdefault(s, set()).add(grp)
def peak(l):
    i = int(np.argmax(l))
    if i in (0, len(BS) - 1): return BS[i], np.nan
    c = (l[i-1] - 2*l[i] + l[i+1]) / .05**2
    return BS[i] + .05 * (l[i-1] - l[i+1]) / (2 * (l[i-1] - 2*l[i] + l[i+1])), (1 / np.sqrt(-c) if c < 0 else np.nan)
rows = []
for s, l in LL.items():
    if N[s] >= 300 and len(G[s]) >= 6:
        b, se = peak(l.sum(0)); rows.append((s, b, se, peak(l[0])[0] if l[0].any() else np.nan, peak(l[1])[0] if l[1].any() else np.nan, N[s], l.sum(0).max() - l.sum(0)[np.argmin(abs(BS - .6))]))
B = np.array([r[1] for r in rows]); se = np.array([r[2] for r in rows]); h = np.array([(r[3], r[4]) for r in rows]); w = np.array([r[5] for r in rows], float)
ok = np.isfinite(h).all(1)
print(f"{len(g)} groups, {len(rows)} species with 300+ detections in 6+ groups")
print("b by species, 5/10/25/50/75/90/95th percentile:", np.round(np.percentile(B, [5,10,25,50,75,90,95]), 2), " weighted by detections: mean", round(float(np.average(B, weights=w)), 2))
print(f"spread: sd {B.std():.2f}, typical standard error {np.nanmedian(se):.2f}; two halves of hotspots: correlation {np.corrcoef(h[ok].T)[0,1]:.2f}, median gap {np.median(abs(h[ok,0]-h[ok,1])):.2f}, n {ok.sum()}")
print(f"share of species with b within 0.1 of 0.6: {np.mean(abs(B-.6)<=.1):.0%}, 0.2: {np.mean(abs(B-.6)<=.2):.0%}")
fm = lambda r: f"  {r[0][:30]:30} b {r[1]:.2f} +-{r[2]:.2f}  halves {r[3]:.2f}/{r[4]:.2f}  detections {r[5]}"
rows.sort(key=lambda r: r[1]); print("LOWEST (first minutes matter most)"); print("\n".join(map(fm, rows[:20]))); print("HIGHEST (time keeps paying)"); print("\n".join(map(fm, rows[-20:])))
print("MOST REPORTED"); print("\n".join(map(fm, sorted(rows, key=lambda r: -r[5])[:20])))
print("by detections per species: " + "; ".join(f"{a}-{z}: mean b {B[(w>=a)&(w<z)].mean():.2f} (n {((w>=a)&(w<z)).sum()})" for a, z in ((300,1000),(1000,3000),(3000,10000),(10000,10**9)) if ((w>=a)&(w<z)).any()))
import csv
with open("species_b.csv", "w", newline="", encoding="utf-8") as f:
    csv.writer(f).writerows([("species", "b", "se", "half0", "half1", "detections"), *[r[:6] for r in rows]])
keep = [s for s in LL if N[s] >= 30]
np.savez("species_ll.npz", bs=BS, names=np.array(keep, str), ll=np.array([LL[s] for s in keep]), n=np.array([N[s] for s in keep]))
