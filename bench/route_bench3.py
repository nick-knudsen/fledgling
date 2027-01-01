"""Do finer time curves change the routes? One exponent for all (0.6 as in PR 24, or a lower one) against family and species curves.

    python route_bench3.py REPO_DIR OUT_DIR FIT_DIR      REPO_DIR on PR 24's branch; FIT_DIR from fit_world_sample.py
Plans are scored as if the species curves were true, so the gain shown for them is the most they could bring."""
import csv, inspect, sys
from pathlib import Path
FIT = Path(sys.argv[3]); src = (Path(__file__).parent / "route_bench.py").read_text(encoding="utf-8").split("\nfor part in PARTS:")[0]
sys.argv = sys.argv[:3]; exec(compile(src, "route_bench.py", "exec"))
SHARED = 0.525
NIGHT = ("Nightjars", "Owls", "Barn-Owls", "Potoos", "Owlet-nightjars", "Frogmouths", "Oilbird")  # fitted from odd checklists
code = inspect.getsource(rp.StopFitter)
for a, b in (("effort(self.levels)[:, None, None]", "E(self.levels)[:, None, :]"), ("effort(stays)[:, None]", "E(stays)"),
             ("effort(plan.stay[r] + STAY_CHUNK_MINUTES) - effort(plan.stay[r])", "E(plan.stay[r] + STAY_CHUNK_MINUTES) - E(plan.stay[r])")):
    assert code.count(a) == 1, a; code = code.replace(a, b)
CUR = [None]
def E(t): return (np.asarray(t, float)[..., None] / 60.0) ** CUR[0]
ns = dict(vars(rp)); ns["E"] = E; exec("from __future__ import annotations\n" + code, ns); rp.StopFitter = ns["StopFitter"]
fam = {r["family"]: float(r["pulled_b"]) for r in csv.DictReader(open(FIT / "family_curves.csv", encoding="utf-8"))}
spc = {r["species"]: (float(r["pulled_b"]), r["family"]) for r in csv.DictReader(open(FIT / "species_curves.csv", encoding="utf-8"))}
night = lambda f: any(f == x or f.startswith(x + " ") for x in NIGHT)
def curves(names):
    f = np.array([SHARED if n not in spc or night(spc[n][1]) else fam[spc[n][1]] for n in names]); s = np.array([SHARED if n not in spc or night(spc[n][1]) else spc[n][0] for n in names])
    k = len(names); return {"every minute alike": np.ones(k), "0.6 (PR 24)": np.full(k, .6), f"{SHARED} shared": np.full(k, SHARED), "by family": f, "by species": s}
def val(p, rows, stays, b):
    if not rows: return 0.0
    return float((1 - np.exp((np.log1p(-np.clip(p[rows], 0, .999)) * (np.array(stays, float)[:, None] / 60) ** b).sum(0))).sum())
rec, moved, unknown = {}, [], set()
for route in ROUTES:
    for when in DATES:
        d = load(route, when); est = estimate("wilson90", d["K"], d["n"], None); allc = curves([str(x) for x in d["species"]]); unknown |= {str(x) for x in d["species"]} - set(spc)
        for tag, cols in [("all species", np.arange(len(d["species"])))] + [("one species", np.array([j])) for j in pick_species(d, 5)]:
            p = est[:, cols]; C = {k: v[cols] for k, v in allc.items()}; truth = C["by species"]
            for B in (40, 70, 120):
                plans = {}
                for k, b in C.items(): CUR[0] = b; plans[k] = fit(route, d, p, B)
                v = {k: val(p, *plans[k], truth) for k in plans}; base = plans["0.6 (PR 24)"]
                for k, (rows, st) in plans.items():
                    rec.setdefault((tag, B, k), []).append((v[k], len(rows), np.mean(st) if st else np.nan, rows == base[0], rows == base[0] and st == base[1], (v[k] - v["0.6 (PR 24)"]) / max(v["0.6 (PR 24)"], 1e-9)))
                moved.append((v["by species"] - v["0.6 (PR 24)"], v["by species"] / max(v["0.6 (PR 24)"], 1e-9) - 1, route, when, B, tag if len(cols) > 1 else f"{d['species'][cols[0]]} (b {truth[0]:.2f})", plans, d))
        print(f"[{route} {when}]", flush=True)
print(f"species without a curve of their own (on {SHARED}): {len(unknown)} {sorted(unknown)[:6]}")
print("\nScored with the species curves as the truth. Gain against 0.6: mean, worst and best route; same = same hotspots as 0.6, and same stays too")
for tag in ("all species", "one species"):
    for B in (40, 70, 120):
        print(f" {tag}, {B} min")
        for (t, b, k), x in rec.items():
            if (t, b) == (tag, B): x = np.array(x, float); print(f"   {k:20} {x[:,0].mean():7.3f} targets, {100 * (x[:,0].mean() / np.mean([y[0] for y in rec[tag, B, '0.6 (PR 24)']]) - 1):+.2f}% [{100*x[:,5].min():+.1f}, {100*x[:,5].max():+.1f}]  stops {x[:,1].mean():.2f}  stay {np.nanmean(x[:,2]):.0f} min  same hotspots {x[:,3].mean():.0%}, same plan {x[:,4].mean():.0%}")
show = lambda d, pl: "; ".join(f"{str(d['names'][r])[:38]} {s}m" for r, s in zip(*pl)) or "none"
def part(title, rows):
    print("\n" + title)
    for g, pc, route, when, B, what, plans, d in rows:
        print(f" {route} {when} {B} min, {what}: {g:+.3f} ({100*pc:+.1f}%)")
        for k in ("0.6 (PR 24)", f"{SHARED} shared", "by family", "by species"): print(f"    {k:14} {show(d, plans[k])}")
part("BURLINGTON TO NEW YORK, all species", [m for m in moved if m[2] == "BTV-NYC" and m[5] == "all species" and m[4] in (70, 120)])
part("BIGGEST GAINS, all species", sorted((m for m in moved if m[5] == "all species"), key=lambda m: -m[1])[:4])
part("BIGGEST GAINS, one species", sorted((m for m in moved if m[5] != "all species"), key=lambda m: -m[0])[:6])
