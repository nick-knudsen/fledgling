"""Does family explain a species' time curve?   python family_curve.py species_b.csv taxonomy.json
taxonomy.json: https://api.ebird.org/v2/ref/taxonomy/ebird?fmt=json&cat=species"""
import csv, json, sys
import numpy as np
tax = {t["comName"]: t for t in json.load(open(sys.argv[2], encoding="utf-8"))}
R = [r for r in csv.DictReader(open(sys.argv[1], encoding="utf-8"))]
miss = [r["species"] for r in R if r["species"] not in tax]; R = [r for r in R if r["species"] in tax and np.isfinite(float(r["se"]))]
b = np.array([float(r["b"]) for r in R]); se = np.maximum(np.array([float(r["se"]) for r in R]), .03)
print(len(R), "species matched; not in taxonomy:", miss[:10], len(miss))
def levels(key): return np.array([tax[r["species"]][key] for r in R])
def loo(lab, shrink):
    """Predict each species from the others in its group, pulled toward the overall mean by `shrink` species."""
    p = np.empty(len(b))
    for i in range(len(b)):
        o = np.arange(len(b)) != i; m = b[o].mean(); s = o & (lab == lab[i]); p[i] = (b[s].sum() + shrink * m) / (s.sum() + shrink)
    return np.mean((b - p) ** 2)
rng = np.random.default_rng(0); noise = np.mean(se ** 2)
base = loo(np.arange(len(b)), 1)
print(f"spread between species: sd {b.std():.3f}; typical fitting error {np.sqrt(noise):.3f}")
for key in ("order", "familyComName"):
    lab = levels(key); multi = np.isin(lab, [x for x in set(lab) if (lab == x).sum() > 1])
    err = {s: loo(lab, s) for s in (.5, 1, 2, 4)}; best = min(err, key=err.get)
    perm = [loo(rng.permutation(lab), best) for _ in range(500)]
    print(f"{key}: {len(set(lab))} groups, {multi.sum()} species share one. Leave-one-out error vs one shared value: "
          + ", ".join(f"pull {s}: {100 * (e / base - 1):+.0f}%" for s, e in err.items())
          + f"; best possible about {100 * (noise / base - 1):+.0f}%; shuffled labels do as well in {np.mean(np.array(perm) <= err[best]):.1%} of tries")
lab = levels("familyComName"); print("families (mean b, sd between species, species)")
for x in sorted(set(lab), key=lambda x: b[lab == x].mean()):
    i = np.flatnonzero(lab == x); i = i[np.argsort(b[i])]
    print(f"  {b[i].mean():.2f} sd {b[i].std():.2f} n {len(i):2d}  {x[:38]:38} " + ", ".join(f"{R[j]['species']} {b[j]:.2f}" for j in i[:12]))
