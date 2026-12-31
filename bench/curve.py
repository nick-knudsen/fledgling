"""How detections grow with checklist length.   python curve.py checklists.parquet detections.parquet
checklists: cid (int), grp (hotspot + season, any type), minutes. detections: cid, species. Complete checklists only.
Model within a group: P(species on a checklist of t minutes) = 1 - exp(-rate * (t/60)**b), one rate per group and
species, one b for all. Prints the log likelihood by b, and observed against predicted species per checklist."""
import sys
import duckdb, numpy as np
con = duckdb.connect(); C, S = sys.argv[1:3]
g = con.execute(f"""SELECT grp, count(*) n FROM '{C}' WHERE minutes BETWEEN 5 AND 300 GROUP BY 1
    HAVING count(*) >= 40 AND quantile_cont(minutes, .9) >= 2 * quantile_cont(minutes, .1) ORDER BY hash(grp) LIMIT 300""").fetchall()
BS = [.2, .3, .4, .5, .6, .7, .8, .9, 1.0, 1.2]; ll = np.zeros(len(BS)); bins = [5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 301]
obs = np.zeros(len(bins) - 1); cnt = obs.copy(); pred = np.zeros((len(BS), len(bins) - 1))
for (grp, _) in g:
    ck = con.execute(f"SELECT cid, minutes FROM '{C}' WHERE grp = ? AND minutes BETWEEN 5 AND 300 ORDER BY hash(cid) LIMIT 1500", [grp]).fetchnumpy()
    ids = np.sort(ck["cid"]); t = np.asarray(ck["minutes"], float)[np.argsort(ck["cid"])]
    det = con.execute(f"SELECT DISTINCT d.cid, d.species FROM '{S}' d WHERE d.cid IN (SELECT cid FROM '{C}' WHERE grp = ?)", [grp]).fetchnumpy()
    ok = np.isin(det["cid"], ids)
    if not ok.any(): continue
    names, si = np.unique(np.asarray(det["species"])[ok].astype(str), return_inverse=True)
    Y = np.zeros((len(ids), len(names)), bool); Y[np.searchsorted(ids, det["cid"][ok]), si] = True
    Y = Y[:, Y.sum(0) >= 3]; k = Y.sum(0)
    if not len(k): continue
    w = np.digitize(t, bins) - 1; np.add.at(obs, w, Y.sum(1)); np.add.at(cnt, w, 1)
    for bi, b in enumerate(BS):
        x = (t / 60) ** b; lo, hi = np.full(len(k), -14.0), np.full(len(k), 5.0)
        for _ in range(45):
            mid = (lo + hi) / 2; e = (1 - np.exp(-np.exp(mid)[None, :] * x[:, None])).sum(0); up = e < k
            lo = np.where(up, mid, lo); hi = np.where(up, hi, mid)
        q = np.clip(1 - np.exp(-np.exp(lo)[None, :] * x[:, None]), 1e-9, 1 - 1e-9)
        ll[bi] += np.where(Y, np.log(q), np.log1p(-q)).sum(); np.add.at(pred[bi], w, q.sum(1))
print(len(g), "groups,", int(cnt.sum()), "checklists"); print("log likelihood relative to best:", {b: round(float(x - ll.max()), 1) for b, x in zip(BS, ll)})
print("minutes      checklists  observed " + " ".join(f"b={b:<4}" for b in BS))
for i in range(len(cnt)):
    if cnt[i]: print(f"{bins[i]:3d}-{bins[i+1]-1:3d} {int(cnt[i]):12d} {obs[i]/cnt[i]:9.2f} " + " ".join(f"{pred[j,i]/cnt[i]:6.2f}" for j in range(len(BS))))
