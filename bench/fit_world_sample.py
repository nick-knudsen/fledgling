"""Time curves from world_sample.parquet.   python fit_world_sample.py world_sample.parquet taxonomy.json OUT_DIR [processes]

P(species on a checklist of t minutes) = 1 - exp(-rate * (t/60)**b), with a rate for every hotspot (in one season) and
species, and b shared by all, a region, a season, an order, a family or a species. Low b: found early. 1: every minute alike.
Groups are pulled toward the level above by how uncertain they are and how much such groups really differ.
taxonomy.json: https://api.ebird.org/v2/ref/taxonomy/ebird?fmt=json"""
import csv, json, sys, time
from multiprocessing import Pool
from pathlib import Path
import duckdb, numpy as np
SOUTH = ("Australia", "New Zealand and Pacific", "Southern Africa", "Southern South America")  # seasons turned round
TROPICS = ("Brazil and Guianas", "Caribbean", "Central America", "East Africa", "Northern Andes", "Southeast Asia", "West and Central Africa", "Elsewhere")  # one season
BS = np.round(np.arange(.05, 2.0, .1), 2); MIN_K = 3

def cell_ll(job):
    """Log likelihood by b for each species at one hotspot, at the best rate for that b."""
    cell, t, species, Y = job; k = Y.sum(0); n = len(t); keep = (k >= MIN_K) & (k <= n - MIN_K)
    if not keep.any(): return cell, species[:0], np.zeros((0, len(BS)), np.float32), k[:0]
    Y, k, species = Y[:, keep], k[keep], species[keep]; out = np.zeros((len(k), len(BS)), np.float32)
    for i, b in enumerate(BS):
        x = (t / 60) ** b; lo, hi = np.full(len(k), -12.0), np.full(len(k), 6.0)
        for _ in range(26):
            mid = (lo + hi) / 2; up = (1 - np.exp(-np.exp(mid)[None, :] * x[:, None])).sum(0) < k; lo = np.where(up, mid, lo); hi = np.where(up, hi, mid)
        q = np.clip(1 - np.exp(-np.exp(lo)[None, :] * x[:, None]), 1e-9, 1 - 1e-9); out[:, i] = np.where(Y, np.log(q), np.log1p(-q)).sum(0)
    return cell, species, out, k

def jobs(path, names):
    con = duckdb.connect(); con.execute("SET threads=2; SET memory_limit='1GB'")
    at = {n: i for i, n in enumerate(names)}; cells = []
    cur = con.execute(f"SELECT region, cc, loc, season, why, list, mins, name FROM '{path}' ORDER BY loc, season, list")
    hold, key = [], None
    def done(rows, key):
        lists = {}; 
        for r in rows: lists.setdefault(r[5], len(lists))
        t = np.zeros(len(lists)); sp = np.array(sorted({at[r[7]] for r in rows if r[7] in at}), int); pos = {s: i for i, s in enumerate(sp)}; Y = np.zeros((len(lists), len(sp)), bool)
        for r in rows:
            t[lists[r[5]]] = r[6]
            if r[7] in at: Y[lists[r[5]], pos[at[r[7]]]] = True
        cells.append((rows[0][0], rows[0][1], rows[0][2], int(rows[0][3]), rows[0][4])); return len(cells) - 1, t, sp, Y
    while chunk := cur.fetchmany(200_000):
        for r in chunk:
            if key is not None and (r[2], r[3]) != key: yield done(hold, key); hold = []
            key = (r[2], r[3]); hold.append(r)
    if hold: yield done(hold, key)
    jobs.cells = cells

def peak(L):
    """Best b for each row of summed log likelihoods."""
    L = np.atleast_2d(L).astype(float); i = np.clip(L.argmax(1), 1, len(BS) - 2); r = np.arange(len(L)); a, m, z = L[r, i-1], L[r, i], L[r, i+1]; c = a - 2*m + z
    return np.clip(BS[i] + .1 * np.where(c < 0, (a - z) / (2 * np.where(c < 0, c, -1)), 0), BS[0], BS[-1])

def estimate(L, cells):
    """b and its standard error for rows that belong together, leaving out a block of hotspots at a time."""
    tot = L.sum(0); w = np.exp(tot - tot.max()); w /= w.sum(); own = float(np.sqrt((w * (BS - (w * BS).sum()) ** 2).sum()))  # what the likelihood alone allows
    u, inv = np.unique(cells, return_inverse=True); n = len(u)
    if n < 3: return peak(tot)[0], max(own, .2), n
    g = min(n, 60); S = np.zeros((g, len(BS))); np.add.at(S, (inv * 7919) % n % g, L); j = peak(tot - S); return peak(tot)[0], max(own, float(np.sqrt((g - 1) / g * ((j - j.mean()) ** 2).sum()))), n

def levels(L, cells, lab):
    """{label: (b, se, hotspots)}"""
    order = np.argsort(lab, kind="stable"); lab = lab[order]; cut = np.flatnonzero(lab[1:] != lab[:-1]) + 1
    return {lab[i[0]]: estimate(L[order[i]], cells[order[i]]) for i in np.split(np.arange(len(lab)), cut)}

def spread(x):
    """Real standard deviation between groups, beyond their errors, and their average."""
    v = np.array([(b, max(s, .01)) for b, s, n in x if np.isfinite(s) and s < .3])
    if len(v) < 3: return .05, np.nan
    w = 1 / v[:, 1] ** 2; m = (w * v[:, 0]).sum() / w.sum(); Q = (w * (v[:, 0] - m) ** 2).sum(); return float(np.sqrt(max(1e-4, (Q - len(v) + 1) / (w.sum() - (w ** 2).sum() / w.sum())))), m

def pull(est, parent, sd):
    out = {}
    for g, (b, s, n) in est.items():
        p = parent[g] if isinstance(parent, dict) else parent; s = s if np.isfinite(s) else .5; s = max(s, .02); out[g] = (b / s**2 + p / sd**2) / (1 / s**2 + 1 / sd**2)
    return out

def main():
    path, tax, out = sys.argv[1], json.load(open(sys.argv[2], encoding="utf-8")), Path(sys.argv[3]); out.mkdir(parents=True, exist_ok=True); procs = int(sys.argv[4]) if len(sys.argv) > 4 else 3
    t0 = time.time(); tax = [x for x in tax if x["category"] == "species"]; names = [x["comName"] for x in tax]
    missing = duckdb.sql(f"SELECT name, count(*) n FROM '{path}' GROUP BY 1 ORDER BY 2 DESC").fetchall(); known = set(names); lost = [m for m in missing if m[0] not in known]
    print(f"names not in the taxonomy: {len(lost)}, {sum(m[1] for m in lost)} of {sum(m[1] for m in missing)} sightings {lost[:5]}")
    C, S, LL, K = [], [], [], []
    with Pool(procs) as pool:
        for c, sp, ll, k in pool.imap(cell_ll, jobs(path, names), chunksize=8): C.append(np.full(len(sp), c)); S.append(sp); LL.append(ll); K.append(k)
    # the generator runs in this process, so its list of cells is here
    cells = jobs.cells; C, S, LL, K = np.concatenate(C), np.concatenate(S), np.concatenate(LL), np.concatenate(K)
    region = np.array([c[0] for c in cells])[C]; loc = np.array([c[2] for c in cells])[C]; season = np.array(["tropics" if c[0] in TROPICS else ("winter", "spring", "summer", "autumn")[(c[3] + 2 * (c[0] in SOUTH)) % 4] for c in cells])[C]; rnd = np.array([c[4] == "random" for c in cells])[C]
    fam = np.array([x.get("familyComName", "?") for x in tax])[S]; order = np.array([x.get("order", "?") for x in tax])[S]
    print(f"{len(cells)} hotspot-seasons, {len(S)} hotspot-species, {len(set(S))} species, {K.sum()} detections, {time.time()-t0:.0f}s", flush=True)
    R = rnd
    b0, s0, n0 = estimate(LL[R], loc[R]); print(f"\nONE SHARED CURVE (random hotspots): b {b0:.3f} +-{s0:.3f}, {n0} hotspots; log likelihood lost at 0.6: {LL[R].sum(0).max() - np.interp(.6, BS, LL[R].sum(0)):.0f}, at 1.0: {LL[R].sum(0).max() - np.interp(1, BS, LL[R].sum(0)):.0f}")
    def show(title, est, det=None, top=None):
        sd, m = spread(est.values()); print(f"\n{title}: real spread (sd) {sd:.3f} across {len(est)}")
        rows = sorted(est.items(), key=lambda x: x[1][0])
        for g, (b, s, n) in rows: print(f"  {str(g)[:44]:44} {b:.2f} +-{s:.2f} {n:5d}")
        return sd
    show("BY REGION", levels(LL[R], loc[R], region[R])); show("BY LOCAL SEASON", levels(LL[R], loc[R], season[R])); show("BY ORDER", levels(LL, loc, order))
    F = levels(LL, loc, fam); sdF = show("BY FAMILY (b, se, hotspots)", F); Fp = pull(F, b0, sdF)
    # Does place change a family's curve? Same family, two halves of the world's regions, and by season.
    def agree(mask, label):
        a, b = levels(LL[mask], loc[mask], fam[mask]), levels(LL[~mask], loc[~mask], fam[~mask]); g = [x for x in a if x in b and a[x][1] < .08 and b[x][1] < .08]
        if len(g) > 4: print(f"  {label}: families correlate {np.corrcoef([a[x][0] for x in g], [b[x][0] for x in g])[0,1]:.2f}, typical gap {np.median([abs(a[x][0]-b[x][0]) for x in g]):.2f} (n {len(g)})")
    print("\nDO FAMILIES AGREE ACROSS PLACES AND SEASONS"); regs = sorted(set(region)); america = np.array([r.startswith(("US", "Alaska", "Canada", "Mexico", "Caribbean", "Central Am", "Northern Andes", "Brazil", "Southern South")) for r in region])
    agree(america, "Americas against the rest"); agree(np.isin(region, regs[::2]), "every other region"); agree(loc % 2 == 0, "two random halves of hotspots"); 
    for a, b in (("winter", "summer"), ("winter", "spring"), ("spring", "autumn"), ("spring", "summer")):
        for what, lab in (("families", fam), ("species", S)):
            x, y = (levels(LL[season == q], loc[season == q], lab[season == q]) for q in (a, b)); g = [i for i in x if i in y and x[i][1] < .1 and y[i][1] < .1]
            if len(g) > 4: print(f"  {a} against {b}: {what} correlate {np.corrcoef([x[i][0] for i in g], [y[i][0] for i in g])[0,1]:.2f}, typical gap {np.median([abs(x[i][0]-y[i][0]) for i in g]):.2f}, {b} higher by {np.mean([y[i][0]-x[i][0] for i in g]):+.2f} (n {len(g)})")
    Sp = levels(LL, loc, S); fam_of = {s: f for s, f in zip(S, fam)}
    dev = [(b - Fp[fam_of[s]], e, n) for s, (b, e, n) in Sp.items() if np.isfinite(e)]; sdS = spread(dev)[0]; Spp = pull(Sp, {s: Fp[fam_of[s]] for s in Sp}, sdS)
    sdall = spread(Sp.values())[0]; print(f"\nSPECIES: {len(Sp)}; real spread between all species {sdall:.3f}, within families {sdS:.3f}; so family explains about {100 * max(0, 1 - sdS**2 / sdall**2):.0f}% of it")
    nest = lambda a, b: np.char.add(a.astype(str), np.char.add("|", b.astype(str))); SR, FR, FS = nest(S, region), nest(fam, region), nest(fam, season); SS, SRS = nest(S, season), nest(SR, season)
    print("\nHOW MANY STAND ON THEIR OWN (+-0.10 or better; +-0.05 or better; of all with any usable data)")
    for label, lab, mask in (("families", fam, slice(None)), ("species", S, slice(None)), ("family and region pairs", FR, slice(None)), ("species and region pairs", SR, slice(None)), ("species and season pairs", SS, slice(None)), ("species, region and season", SRS, slice(None))):
        e = np.array([x[1] for x in levels(LL[mask], loc[mask], lab[mask]).values()]); print(f"  {label:26} {np.sum(e <= .1):6d} {np.sum(e <= .05):6d} {len(e):6d}")
    # Hotspots held out in fifths: which set of curves predicts new hotspots best?
    u, inv = np.unique(loc, return_inverse=True); fold = np.random.default_rng(0).permutation(len(u))[inv] % 5; gain = {}
    def at(L, b): b = np.clip(b, BS[0], BS[-1] - 1e-6); i = ((b - BS[0]) / .1).astype(int); w = (b - BS[i]) / .1; r = np.arange(len(L)); return L[r, i] * (1 - w) + L[r, i + 1] * w
    for k in range(5):
        tr, te = fold != k, (fold == k) & R; m = estimate(LL[tr & R], loc[tr & R])[0]; get = lambda d, lab: np.array([d.get(x, np.nan) for x in lab]); fill = lambda x, y: np.where(np.isnan(x), y, x)
        def lev(lab, parent=m):
            e = levels(LL[tr], loc[tr], lab[tr]); d = spread(e.values())[0]; return pull(e, parent, d)
        rb, sb, ob, fb = (fill(get(lev(x), x[te]), m) for x in (region, season, order, fam)); ff = lev(fam); e = levels(LL[tr], loc[tr], S[tr]); par = {s: ff[fam_of[s]] for s in e}
        d = spread([(b - par[s], q, n) for s, (b, q, n) in e.items() if np.isfinite(q)])[0]; spb = fill(get(pull(e, par, d), S[te]), fb)
        shift = rb - m
        def pairs(lab, parent_of, fallback):
            """Curves for pairs such as species|region, each pulled toward parent_of(first, second)."""
            e = levels(LL[tr], loc[tr], lab[tr]); par = {x: parent_of(*x.rsplit("|", 1)) for x in e}; d = spread([(b - par[s], q, n) for s, (b, q, n) in e.items()])[0]; c = pull(e, par, d)
            return fill(get(c, lab[te]), fallback), d, c
        rs = dict(zip(region[te], shift)); sps = pull(e, par, d)
        ses = dict(zip(season[te], sb - m)); fsb, d1, _ = pairs(FS, lambda f, q: ff[f] + ses.get(q, 0), fb + sb - m); frb, d2, _ = pairs(FR, lambda f, g: ff[f] + rs.get(g, 0), fb + shift); srb, d3, src = pairs(SR, lambda s, g: sps[int(s)] + rs.get(g, 0), spb + shift)
        ssb, d4, ssc = pairs(SS, lambda s, q: sps[int(s)] + ses.get(q, 0), spb + sb - m)
        seasonal = lambda s, q: ssc[f"{s}|{q}"] - sps[int(s)]  # how this species' curve moves in this season, worldwide
        srsb, d5, _ = pairs(SRS, lambda x, q: src[x] + seasonal(x.split("|")[0], q), srb + ssb - spb)
        if k == 0: print(f"\nreal spread left: species within family {d:.3f}, family by season {d1:.3f}, family by region {d2:.3f}, species by region {d3:.3f}, species by season {d4:.3f}, species by region and season {d5:.3f}")
        one = np.full(te.sum(), m)
        for name, b in {"1.0, every minute alike": one * 0 + 1, "0.6 (PR 24)": one * 0 + .6, "one shared": one, "by season": sb, "by region": rb, "by order": ob, "by family": fb, "family + region shift": fb + shift, "family by season": fsb, "family by region": frb, "by species": spb, "species + region shift": spb + shift, "species by region": srb, "species + season shift": spb + sb - m, "species by season": ssb, "species by region + season": srb + ssb - spb, "species by region by season": srsb}.items():
            g = gain.setdefault(name, np.zeros(len(u))); np.add.at(g, inv[te], at(LL[te], b))
    base = gain["one shared"]; used = base != 0; best = gain["1.0, every minute alike"]
    print(f"\nPREDICTING HELD-OUT HOTSPOTS: log likelihood against one shared curve, +-se over {used.sum()} hotspots; share of hotspots improved")
    temperate = np.zeros(len(u), bool); temperate[inv[season != "tropics"]] = True
    for a, b in (("by season", "one shared"), ("family by season", "by family"), ("species by season", "by species"), ("species by region + season", "species by region"), ("species by region by season", "species by region"), ("species by region by season", "species by region + season"), ("species by region", "by species"), ("by species", "by family")):
        d = (gain[a] - gain[b])[used]; dt = (gain[a] - gain[b])[used & temperate]; print(f"  {a} over {b}: {d.sum():+.0f} +-{d.std() * np.sqrt(len(d)):.0f}; outside the tropics {dt.sum():+.0f} +-{dt.std() * np.sqrt(len(dt)):.0f}")
    print()
    for name, g in gain.items(): d = (g - base)[used]; print(f"  {name:28} {d.sum():+10.0f} +-{d.std() * np.sqrt(len(d)):.0f}   {np.mean(d > 0):.0%}")
    with open(out / "family_curves.csv", "w", newline="", encoding="utf-8") as f: w = csv.writer(f); w.writerow(["family", "b", "se", "hotspots", "pulled_b"]); w.writerows([g, round(b, 3), round(s, 3), n, round(Fp[g], 3)] for g, (b, s, n) in sorted(F.items()))
    with open(out / "species_curves.csv", "w", newline="", encoding="utf-8") as f: w = csv.writer(f); w.writerow(["species", "family", "b", "se", "hotspots", "pulled_b"]); w.writerows([names[g], fam_of[g], round(b, 3), round(s, 3), n, round(Spp[g], 3)] for g, (b, s, n) in Sp.items())
    print(f"\n{time.time()-t0:.0f}s")

if __name__ == "__main__": main()
