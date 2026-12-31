"""Compare ways of scoring route stops, on the real graph and database (read only).

    python route_bench.py REPO_DIR OUT_DIR [part ...]     parts: diag estimators minutes named
Each (route, date) candidate load is cached in OUT_DIR, so reruns are quick.

Held-out test: each hotspot's checklists for the middle day of the trip are split at
random, 70% to choose the stops and 30% to score the chosen stops. No rule sees the
checklists it's scored on.
"""
import json, os, sys, time
from datetime import date
from pathlib import Path
REPO, OUT = Path(sys.argv[1]).resolve(), Path(sys.argv[2]); OUT.mkdir(parents=True, exist_ok=True)
PARTS = sys.argv[3:] or ["diag", "estimators", "minutes", "named"]
os.environ.setdefault("EBIRD_API_KEY", "not-set")
sys.path.insert(0, str(REPO))
import numpy as np
import api, route_planner as rp
from hotspot_optimizer import confidence_to_z, date_range_to_days_of_year

P = {"BTV": (44.476, -73.212), "NYC": (40.713, -74.006), "BOS": (42.360, -71.058), "MTL": (45.502, -73.567),
     "ALB": (42.652, -73.756), "BGR": (44.801, -68.777), "PHL": (39.953, -75.165), "DC": (38.907, -77.037),
     "CHI": (41.878, -87.630), "MSN": (43.073, -89.401), "SEA": (47.606, -122.332), "PDX": (45.515, -122.679),
     "LA": (34.052, -118.244), "SAN": (32.716, -117.161), "HOU": (29.760, -95.370), "CRP": (27.801, -97.396),
     "BZN": (45.677, -111.043), "MSO": (46.872, -113.994)}
ROUTES = ["BTV-NYC", "BTV-BOS", "BTV-MTL", "BTV-ALB", "BOS-BGR", "PHL-DC", "CHI-MSN", "SEA-PDX", "LA-SAN", "HOU-CRP", "BZN-MSO"]
DATES = {"winter": (date(2026, 12, 31), date(2027, 1, 6)), "may": (date(2027, 5, 15), date(2027, 5, 21))}
BUDGETS = [40, 70, 120, 240]
MAXB = max(BUDGETS)

def load(route, when):
    f = OUT / f"{route}_{when}.npz"
    if f.exists():
        z = np.load(f, allow_pickle=True); return {k: z[k] for k in z.files}
    t = time.time(); a, b = route.split("-")
    found = api.route_detour_hotspots(P[a], P[b], MAXB)
    ids = list(found.hotspots)
    con = api.get_cursor()
    days = date_range_to_days_of_year(*DATES[when]); day = days[len(days) // 2]
    con.execute("CREATE OR REPLACE TEMP TABLE cand AS SELECT unnest(?::BIGINT[]) AS locality_id", [ids])
    df = con.execute("""SELECT h.locality_id, h.locality, h.latitude, h.longitude, t.common_name, r.k, r.n
        FROM detection_counts r JOIN hotspots h USING (hotspot_idx) JOIN taxa t USING (species_idx)
        WHERE r.day_of_year = ? AND h.locality_id IN (SELECT locality_id FROM cand)""", [day]).fetchdf()
    con.close()
    hot = df.drop_duplicates("locality_id").sort_values("locality_id").reset_index(drop=True)
    sp = np.array(sorted(df.common_name.unique()), object)
    hi = np.searchsorted(hot.locality_id.to_numpy(), df.locality_id.to_numpy())
    si = np.searchsorted(sp.astype(str), df.common_name.to_numpy().astype(str))
    K = np.zeros((len(hot), len(sp)), np.int32); K[hi, si] = df.k.to_numpy()
    c = [found.hotspots[int(i)][0] for i in hot.locality_id]
    d = dict(ids=hot.locality_id.to_numpy(np.int64), names=hot.locality.to_numpy(object), lat=hot.latitude.to_numpy(float),
             lon=hot.longitude.to_numpy(float), n=hot.n.to_numpy(np.int64), K=K, species=sp,
             out=np.array([x.from_origin_seconds for x in c]), back=np.array([x.to_destination_seconds for x in c]),
             direct=np.float64(found.direct_seconds))
    np.savez_compressed(f, **d)
    print(f"[load {route} {when}: {len(hot)} hotspots, {len(sp)} species, {time.time()-t:.0f}s]", flush=True)
    return d

def wilson(K, n, z):
    n = np.maximum(n, 1)[:, None].astype(float); p = K / n
    w = (p + z*z/(2*n) - z*np.sqrt(np.maximum(p*(1-p)/n + z*z/(4*n*n), 0))) / (1 + z*z/n)
    return np.where(K > 0, np.maximum(w, 0), 0.0)

def near_matrix(d, km=30.0):
    la, lo = np.radians(d["lat"]), np.radians(d["lon"])
    x = np.stack([np.cos(la)*np.cos(lo), np.cos(la)*np.sin(lo), np.sin(la)], 1)
    return (x @ x.T > np.cos(km / 6371.0)).astype(np.float32)

def shrunk(K, n, A, s):
    """The hotspot's own rate pulled toward nearby hotspots' (each hotspot counts for at most
    50 checklists there), as if s checklists had been seen at the nearby rate."""
    cap = np.minimum(1.0, 50.0 / np.maximum(n, 1))
    k_, n_ = K * cap[:, None], n * cap
    allr = k_.sum(0) / max(n_.sum(), 1)
    num = A @ k_.astype(np.float32) - k_; den = A @ n_.astype(np.float32) - n_
    prior = (num + 5 * allr) / (den[:, None] + 5)
    return np.where(n[:, None] > 0, (K + s * prior) / (n[:, None] + s), 0.0)

RULES = ["wilson90", "wilson75", "wilson60", "raw", "shrunk5", "shrunk10", "shrunk20", "shrunk40"]
def estimate(rule, K, n, A):
    if rule == "raw": return K / np.maximum(n, 1)[:, None]
    if rule.startswith("wilson"): return wilson(K, n, confidence_to_z(int(rule[6:])))
    return shrunk(K, n, A, float(rule[6:]))

BETWEEN = {}
def between_for(route, d):
    """Drives between hotspots, shared by every rule on a route."""
    if route not in BETWEEN:
        region = api.driving_region(*P[route.split("-")[0]])
        graph, ids, access = api._get_hotspot_positions(region)
        db = api.DriveBetweenHotspots(graph, ids, access)
        BETWEEN[route] = (db, {})
    return BETWEEN[route]

def fit(route, d, prob, budget, ref=60.0, max_stops=5, overhead=300.0):
    rp.REFERENCE_MINUTES, rp.STOP_OVERHEAD_SECONDS = ref, overhead
    detour = np.maximum(d["out"] + d["back"] - d["direct"], 0)
    ok = np.flatnonzero((detour + overhead + 600 <= budget * 60) & (prob.sum(1) > 0))
    if not len(ok): return [], []
    rows = ok[rp._keep_candidates(prob[ok], detour[ok], set())]
    db, cache = between_for(route, d)
    def between(a, b):
        key = (int(d["ids"][rows[a]]), int(d["ids"][rows[b]]))
        if key not in cache:
            got = db(*key); cache[key] = None if got is None else got[0]
        return cache[key]
    f = rp.StopFitter(-np.log1p(-np.clip(prob[rows], 0, 0.999)), d["out"][rows], d["back"][rows], float(d["direct"]),
                      d["lat"][rows], d["lon"][rows], between, budget * 60.0, max_stops)
    plan = f.fit([])
    return [int(rows[r]) for r in plan.stops], [plan.stay[r] for r in plan.stops]

def value(prob, rows, stays, ref=60.0):
    if not rows: return 0.0
    q = np.clip(prob[rows], 0, 0.999)
    return float((1 - np.exp((np.log1p(-q) * (np.array(stays)[:, None] / ref)).sum(0))).sum())

def heldout(test, guess, rows, stays):
    """Held-out value, linear in the held-out rates (around the training guess), so a stop with
    few held-out checklists is scored noisily but not favourably."""
    if not rows: return 0.0
    g = np.clip(guess[rows], 0, 0.98); a = np.array(stays)[:, None] / 60.0
    miss = np.exp((np.log1p(-g) * a).sum(0))
    return float((1 - miss).sum() + (miss[None, :] * a / (1 - g) * (test[rows] - g)).sum())

def pick_species(d, count=3):
    """Single-species targets from common to scarce along this route."""
    rate = d["K"].sum(0) / d["n"].sum(); order = np.argsort(-rate)
    order = [j for j in order if (d["K"][:, j] > 0).sum() >= 8]
    return [int(order[int(q * (len(order) - 1))]) for q in np.linspace(0.05, 0.9, count)] if order else []

def desc(d, rows, stays):
    detour = np.maximum(d["out"] + d["back"] - d["direct"], 0) / 60
    return "; ".join(f"{str(d['names'][r])[:38]} [n={d['n'][r]}, +{detour[r]:.0f}m drive, stay {s}]" for r, s in zip(rows, stays)) or "none"

def part_diag():
    for when in DATES:
        d = load("BTV-NYC", when); A = near_matrix(d); K, n = d["K"], d["n"]
        a, b = P["BTV"], P["NYC"]
        print(f"\n== DIAG BTV-NYC {when}, 70 min, all species. App's own answer:")
        found = api.route_detour_hotspots(a, b, 70)
        plan = rp.plan_route(api.get_cursor(), [], *DATES[when], {i: c for i, (c, _) in found.hotspots.items()},
                             found.direct_seconds, 4200, 5, drive_between=found.drive_between)
        for tag, lst in (("STOP", plan.stops), ("alt", plan.alternatives[:12])):
            for s in lst:
                print(f"  {tag:4} {s.locality[:42]:42} shown +{s.added_expected:5.2f} at {s.stay_minutes:3d} min stay, takes {s.added_seconds/60:4.0f} min ({s.drive_seconds/60:.0f} drive) fits={s.fits}")
        detour = np.maximum(d["out"] + d["back"] - d["direct"], 0) / 60
        stay = np.minimum(70 - 5 - detour, 180); ok = stay >= 10
        est = {r: estimate(r, K, n, A) for r in ("wilson90", "wilson60", "raw", "shrunk10")}
        score = {r: np.where(ok, (1 - (1 - np.clip(p, 0, .999)) ** (np.maximum(stay, 0)[:, None] / 60)).sum(1), 0) for r, p in est.items()}
        rank = {r: np.argsort(np.argsort(-s)) + 1 for r, s in score.items()}
        show = sorted(set(sum([list(np.argsort(-s)[:10]) for s in score.values()], [])) , key=lambda i: rank["wilson90"][i])
        print(f"  {ok.sum()} hotspots fit alone; median checklists {np.median(n[ok]):.0f}. One stop using the whole 70 min, targets (rank):")
        for i in show:
            print(f"  {str(d['names'][i])[:40]:40} n={n[i]:5d} detour {detour[i]:3.0f} stay {stay[i]:3.0f} seen={int((K[i]>0).sum()):3d} avg/list={K[i].sum()/max(n[i],1):5.1f} | "
                  + "  ".join(f"{r} {score[r][i]:5.1f} (#{rank[r][i]})" for r in est))
        small = {r: np.median((est["wilson90"][ok].sum(1) / np.maximum(est["raw"][ok].sum(1), 1e-9))[(n[ok] >= lo) & (n[ok] < hi)]) if ((n[ok] >= lo) & (n[ok] < hi)).any() else np.nan
                 for r, (lo, hi) in {"n<5": (1, 5), "5-20": (5, 20), "20-100": (20, 100), "100-500": (100, 500), "500+": (500, 10**9)}.items()}
        print("  share of the raw average wilson90 keeps, by checklists:", {k: round(float(v), 2) for k, v in small.items()})

def part_estimators(reps=3):
    rng = np.random.default_rng(7); rec = []
    t_end = time.time() + float(os.environ.get("BENCH_SECONDS", 900))
    for rep in range(reps):
        for route in ROUTES:
            for when in DATES:
                if time.time() > t_end: break
                d = load(route, when); A = near_matrix(d); K, n = d["K"], d["n"]
                n1 = rng.binomial(n, 0.7); K1 = rng.hypergeometric(K, n[:, None] - K, n1[:, None] * np.ones_like(K)) 
                n2, K2 = n - n1, K - K1
                test = K2 / np.maximum(n2, 1)[:, None]
                ests = {r: estimate(r, K1, n1, A) for r in RULES}
                usable = n2 > 0  # can't score a stop nobody visited in the held-out part
                for tag, cols in [("all", np.arange(K.shape[1]))] + [("one", np.array([j])) for j in pick_species(d)]:
                    for B in BUDGETS:
                        row = dict(rep=rep, route=route, when=when, target=tag, sp=str(d["species"][cols[0]]) if tag == "one" else "", budget=B)
                        for r in RULES:
                            p = np.where(usable[:, None], ests[r][:, cols], 0)
                            rows, stays = fit(route, d, p, B)
                            row[r] = heldout(test[:, cols], ests["shrunk10"][:, cols], rows, stays); row[r + "_said"] = value(p, rows, stays)
                            row[r + "_n"] = float(np.median(n1[rows])) if rows else np.nan; row[r + "_stops"] = len(rows)
                        rec.append(row)
                print(f"[rep {rep} {route} {when} done]", flush=True)
    (OUT / "estimators.json").write_text(json.dumps(rec))
    def table(sel, label):
        rs = [x for x in rec if sel(x)]
        if not rs: return
        base = np.array([x["wilson90"] for x in rs])
        print(f"\n{label} ({len(rs)} cases). held-out targets | vs wilson90 (+-SE over routes) | predicted | median checklists | stops")
        keys = np.array([x["route"] + x["when"] for x in rs])
        for r in RULES:
            v = np.array([x[r] for x in rs]); dif = v - base
            g = np.array([dif[keys == k].mean() for k in sorted(set(keys))]); se = g.std(ddof=1) / len(g) ** .5 if len(g) > 1 else np.nan
            print(f"  {r:9} {v.mean():7.3f} | {dif.mean():+.3f} +-{se:.3f} ({100*dif.mean()/base.mean():+.1f}%) | {np.mean([x[r+'_said'] for x in rs]):7.3f} | {np.nanmedian([x[r+'_n'] for x in rs]):6.0f} | {np.mean([x[r+'_stops'] for x in rs]):.2f}")
    for tag in ("all", "one"):
        table(lambda x: x["target"] == tag, f"TARGET={tag}, every budget")
        for B in BUDGETS: table(lambda x: x["target"] == tag and x["budget"] == B, f"TARGET={tag}, {B} min")
        for w in DATES: table(lambda x: x["target"] == tag and x["when"] == w, f"TARGET={tag}, {w}")

def part_minutes():
    """If an hour isn't what a checklist covers: choose assuming one length, score under another."""
    refs = [30, 60, 120]; tot = {}
    for route in ROUTES:
        for when in DATES:
            d = load(route, when); p = shrunk(d["K"], d["n"], near_matrix(d), 10)
            for B in BUDGETS:
                for a in refs:
                    rows, stays = fit(route, d, p, B, ref=a)
                    for t in refs: tot.setdefault((B, a, t), []).append(value(p, rows, stays, ref=t))
                    tot.setdefault((B, a, "stops"), []).append(len(rows))
    print("\nMINUTES: rows = checklist length assumed when choosing; columns = true length 30/60/120, then stops")
    for B in BUDGETS:
        for a in refs: print(f"  {B:3d} min, assume {a:3d}: " + "  ".join(f"{np.mean(tot[(B, a, t)]):6.2f}" for t in refs) + f"   stops {np.mean(tot[(B, a, 'stops')]):.2f}")

def part_named():
    for route in ROUTES:
        for when in DATES:
            d = load(route, when); A = near_matrix(d); ref = estimate("shrunk10", d["K"], d["n"], A)
            sp = pick_species(d)
            for tag, cols in [("ALL SPECIES", np.arange(len(d["species"])))] + [(str(d["species"][j]), np.array([j])) for j in (sp[:2] if route in ("BTV-NYC", "BTV-BOS", "LA-SAN") else [])]:
                for B in (70, 120):
                    print(f"\n{route} {when} {B} min, {tag}")
                    for r in ("wilson90", "wilson60", "shrunk10", "shrunk20"):
                        p = estimate(r, d["K"], d["n"], A)[:, cols]; rows, stays = fit(route, d, p, B)
                        print(f"  {r:9} {value(ref[:, cols], rows, stays):6.2f}  {desc(d, rows, stays)}")

for part in PARTS:
    t = time.time(); globals()["part_" + part](); print(f"[{part}: {time.time()-t:.0f}s]", flush=True)
