"""Do finer time curves change the routes? One exponent for all (0.6 as in PR 24, or a lower one) against family and species curves.

    python route_bench3.py REPO_DIR OUT_DIR FIT_DIR run [ROUTE ...]     plans each route, one result file per route in OUT_DIR/curves (finished ones are skipped)
    python route_bench3.py REPO_DIR OUT_DIR FIT_DIR list | report        names of the routes | tables from every finished route
REPO_DIR on PR 24's branch; FIT_DIR from fit_world_sample.py
Plans are scored as if the species curves were true, so the gain shown for them is the most they could bring."""
import csv, inspect, pickle, sys
from pathlib import Path
FIT, MODE, ONLY = Path(sys.argv[3]), sys.argv[4], sys.argv[5:]; src = (Path(__file__).parent / "route_bench.py").read_text(encoding="utf-8").split("\nfor part in PARTS:")[0]
sys.argv = sys.argv[:3]; exec(compile(src, "route_bench.py", "exec"))
P.update(ATL=(33.749, -84.388), SAV=(32.081, -81.091), MIA=(25.762, -80.192), EYW=(24.555, -81.780), TPA=(27.951, -82.457), MCO=(28.538, -81.379), DEN=(39.739, -104.990), SLC=(40.761, -111.891), PHX=(33.448, -112.074), TUS=(32.222, -110.975),
         SVC=(32.770, -108.280), ABQ=(35.084, -106.650), SAF=(35.687, -105.938), SFO=(37.775, -122.419), FAT=(36.738, -119.787), RNO=(39.530, -119.814), MSP=(44.978, -93.265), DLH=(46.787, -92.100), MSY=(29.951, -90.072), MOB=(30.695, -88.040), STL=(38.627, -90.199),
         MCI=(39.100, -94.579), CLE=(41.499, -81.694), TOL=(41.653, -83.538), TOR=(43.653, -79.383), OTT=(45.421, -75.697), HFX=(44.649, -63.575), YSJ=(45.273, -66.063), VAN=(49.283, -123.121), KEL=(49.888, -119.496), CGY=(51.045, -114.057), EDM=(53.546, -113.494),
         ANC=(61.218, -149.900), HOM=(59.643, -151.548), SAT=(29.424, -98.494), MCA=(26.204, -98.230), RDU=(35.780, -78.639), OBX=(35.908, -75.676), OKC=(35.468, -97.516), ICT=(37.687, -97.330), BOI=(43.615, -116.202), BNA=(36.163, -86.781), AVL=(35.595, -82.551),
         OAX=(17.073, -96.727), PXM=(15.861, -97.072), CUN=(21.161, -86.852), MID=(20.967, -89.593), SJO=(9.928, -84.091), PQS=(9.432, -84.162), AKL=(-36.848, 174.763), ROT=(-38.137, 176.251), CHC=(-43.532, 172.636), DUD=(-45.879, 170.503))
ROUTES += ["ATL-SAV", "MIA-EYW", "TPA-MCO", "DEN-SLC", "PHX-TUS", "TUS-SVC", "ABQ-SAF", "SFO-FAT", "SFO-RNO", "MSP-DLH", "MSY-MOB", "STL-MCI", "CLE-TOL", "TOR-OTT", "HFX-YSJ", "VAN-KEL", "CGY-EDM", "ANC-HOM", "SAT-MCA", "RDU-OBX", "OKC-ICT",
           "BOI-SLC", "BNA-AVL", "OAX-PXM", "CUN-MID", "SJO-PQS", "AKL-ROT", "CHC-DUD"]
DONE = OUT / "curves"; DONE.mkdir(exist_ok=True)
def between_for(route, d):  # reads times only at this route's hotspots
    if route not in BETWEEN:
        graph, ids, access = api._get_hotspot_positions(api.driving_region(*P[route.split("-")[0]])); near = np.flatnonzero(np.isin(ids, np.concatenate([load(route, w)["ids"] for w in DATES])))
        BETWEEN[route] = (api.DriveBetweenHotspots(graph, ids[near], access.subset(near)), {})
    return BETWEEN[route]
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
show = lambda d, pl: "; ".join(f"{str(d['names'][r])[:38]} {s}m" for r, s in zip(*pl)) or "none"
def run(route):
    rec, moved, unknown = {}, [], set(); BETWEEN.clear()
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
                moved.append((v["by species"] - v["0.6 (PR 24)"], v["by species"] / max(v["0.6 (PR 24)"], 1e-9) - 1, route, when, B, tag if len(cols) > 1 else f"{d['species'][cols[0]]} (b {truth[0]:.2f})", {k: show(d, pl) for k, pl in plans.items()}))
        print(f"[{route} {when}]", flush=True)
    return rec, moved, unknown

if MODE == "list": print(" ".join(ROUTES)); sys.exit()
if MODE == "run":
    for route in ONLY or ROUTES:
        f = DONE / f"{route}.pkl"
        if f.exists(): continue
        t = time.time()
        try: got = run(route)
        except Exception as e: print(f"[{route} left out: {type(e).__name__} {e}]", flush=True); continue
        f.with_suffix(".tmp").write_bytes(pickle.dumps(got)); f.with_suffix(".tmp").replace(f); print(f"[{route} {time.time() - t:.0f}s]", flush=True)
    sys.exit()
rec, moved, unknown = {}, [], set(); files = [DONE / f"{r}.pkl" for r in ROUTES if (DONE / f"{r}.pkl").exists()]
for f in files:
    a, b, c = pickle.loads(f.read_bytes()); moved += b; unknown |= c
    for k, v in a.items(): rec.setdefault(k, []).extend(v)
print(f"{len(files)} routes, 2 dates: {' '.join(f.stem for f in files)}")
print(f"species without a curve of their own (on {SHARED}): {len(unknown)} {sorted(unknown)[:6]}")
print("\nScored with the species curves as the truth. Gain against 0.6: mean, worst and best route; same = same hotspots as 0.6, and same stays too")
for tag in ("all species", "one species"):
    for B in (40, 70, 120):
        print(f" {tag}, {B} min")
        for (t, b, k), x in rec.items():
            if (t, b) == (tag, B): x = np.array(x, float); print(f"   {k:20} {x[:,0].mean():7.3f} targets, {100 * (x[:,0].mean() / np.mean([y[0] for y in rec[tag, B, '0.6 (PR 24)']]) - 1):+.2f}% [{100*x[:,5].min():+.1f}, {100*x[:,5].max():+.1f}]  stops {x[:,1].mean():.2f}  stay {np.nanmean(x[:,2]):.0f} min  same hotspots {x[:,3].mean():.0%}, same plan {x[:,4].mean():.0%}")
def part(title, rows):
    print("\n" + title)
    for g, pc, route, when, B, what, plans in rows:
        print(f" {route} {when} {B} min, {what}: {g:+.3f} ({100*pc:+.1f}%)")
        for k in ("0.6 (PR 24)", f"{SHARED} shared", "by family", "by species"): print(f"    {k:14} {plans[k]}")
part("BURLINGTON TO NEW YORK, all species", [m for m in moved if m[2] == "BTV-NYC" and m[5] == "all species" and m[4] in (70, 120)])
part("BIGGEST GAINS, all species", sorted((m for m in moved if m[5] == "all species"), key=lambda m: -m[1])[:4])
part("BIGGEST GAINS, one species", sorted((m for m in moved if m[5] != "all species"), key=lambda m: -m[0])[:6])
