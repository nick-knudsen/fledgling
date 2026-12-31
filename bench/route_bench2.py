"""Second round: use each hotspot's real checklist length, and a curve for how detections grow with time.

    python route_bench2.py REPO_DIR OUT_DIR durations.csv [CURVE_EXPONENT ...]   (route_bench.py beside this file)
durations.csv: when,locality_id,n,median_minutes   (when = winter | may); one row per when with locality_id 0 = all hotspots.
A species found on a share p of checklists of typical length D is found in t minutes with
1 - (1-p) ** ((t/D) ** b). b=1 is today's constant odds per minute; b<1 means the first minutes find most.
"""
import csv, inspect, sys
from pathlib import Path
args = sys.argv[4:]; DUR = sys.argv[3]
src = (Path(__file__).parent / "route_bench.py").read_text(encoding="utf-8").split("\nfor part in PARTS:")[0]
sys.argv = sys.argv[:3]
exec(compile(src, "route_bench.py", "exec"))
CURVES = [float(x) for x in args] or [1.0, 0.7, 0.5]

code = inspect.getsource(rp.StopFitter)
def sub(a, b):
    global code
    assert code.count(a) == 1, a; code = code.replace(a, b)
sub("(self.levels[:, None, None]\n                                                    / REFERENCE_MINUTES))", "G(self.levels)[:, None, None])")
sub("float(m @ (1.0 - self.chunk_miss[r]))", "float(m @ (1.0 - np.exp(-self.rates[r] * (G(plan.stay[r] + STAY_CHUNK_MINUTES) - G(plan.stay[r])))))")
sub("np.exp(-(self.rates[plan.stops] * stays[:, None]).sum(0) / REFERENCE_MINUTES)", "np.exp(-(self.rates[plan.stops] * G(stays)[:, None]).sum(0))")
B_ = [1.0]
ns = dict(vars(rp)); ns["G"] = lambda t: (np.asarray(t, float) / 60.0) ** B_[0]
exec("from __future__ import annotations\n" + code, ns); rp.StopFitter = ns["StopFitter"]

dur, overall = {}, {}
for r in csv.DictReader(open(DUR, encoding="utf-8")):
    if int(r["locality_id"]) == 0: overall[r["when"]] = float(r["median_minutes"])
    else: dur[r["when"], int(r["locality_id"])] = (int(r["n"]), float(r["median_minutes"]))
def lengths(d, when):
    """Median minutes, pulled toward the overall median where few checklists have one."""
    o = np.log(overall[when]); out = []
    for i in d["ids"]:
        n, m = dur.get((when, int(i)), (0, 1.0)); out.append(np.exp((n * np.log(max(m, 5)) + 5 * o) / (n + 5)))
    return np.array(out)

def scaled(p, D, b):  # the chance in 60 minutes that the fitter expects
    return 1 - np.exp(np.log1p(-np.clip(p, 0, .999)) * ((60.0 / D) ** b)[:, None])
def val(p60, rows, stays, b):
    if not rows: return 0.0
    q = np.clip(p60[rows], 0, .999999)
    return float((1 - np.exp((np.log1p(-q) * ((np.array(stays) / 60.0) ** b)[:, None]).sum(0))).sum())

tot = {}
for route in ROUTES:
    for when in DATES:
        d = load(route, when); A = near_matrix(d); D = lengths(d, when)
        ests = {r: estimate(r, d["K"], d["n"], A) for r in ("wilson90", "shrunk10")}
        for B in (40, 70, 120, 240):
            plans = {}
            B_[0] = 1.0
            plans["today: hour, wilson90"] = fit(route, d, ests["wilson90"], B)
            for b in CURVES:
                B_[0] = b
                for e in ests: plans[f"length, {e}, b={b}"] = fit(route, d, scaled(ests[e], D, b), B)
                plans[f"hour, wilson90, b={b}"] = fit(route, d, ests["wilson90"], B)
            for b in CURVES:
                truth = scaled(ests["shrunk10"], D, b)
                for k, (rows, st) in plans.items(): tot.setdefault((B, b, k), []).append((val(truth, rows, st, b), len(rows)))
            if B in (70, 120):
                print(f"\n{route} {when} {B} min, all species (each value assumes the row's own curve is true)")
                for k, (rows, st) in plans.items():
                    b = float(k.split("b=")[1]) if "b=" in k else 1.0
                    names = "; ".join(f"{str(d['names'][r])[:36]} [n={d['n'][r]}, usual {D[r]:.0f}m, +{(d['out'][r]+d['back'][r]-d['direct'])/60:.0f}m, stay {s}]" for r, s in zip(rows, st)) or "none"
                    print(f"  {k:27} {val(scaled(ests['shrunk10'], D, b), rows, st, b):6.2f}  {names}")
print("\nSUMMARY: mean targets over routes and dates if the true curve is b (real checklist lengths), with mean stops")
for B in (40, 70, 120, 240):
    for b in CURVES:
        print(f" {B} min, truth b={b}")
        base = np.mean([x[0] for x in tot[B, b, "today: hour, wilson90"]])
        for (B2, b2, k), v in tot.items():
            if (B2, b2) == (B, b): print(f"    {k:27} {np.mean([x[0] for x in v]):6.2f} ({100*(np.mean([x[0] for x in v])/base-1):+.1f}%)  stops {np.mean([x[1] for x in v]):.2f}")
