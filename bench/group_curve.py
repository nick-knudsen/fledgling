"""One time curve per family and per order, every group found.   python group_curve.py species_ll.npz taxonomy.json [other_state.npz]
Each group's b comes from all its species with 30+ detections together, so thin species count for little."""
import json, sys
import numpy as np
tax = {t["comName"]: t for t in json.load(open(sys.argv[2], encoding="utf-8"))}
def peak(bs, l):
    i = int(np.argmax(l))
    if i in (0, len(bs) - 1): return bs[i], np.nan
    c = l[i-1] - 2*l[i] + l[i+1]; d = bs[1] - bs[0]
    return bs[i] + d * (l[i-1] - l[i+1]) / (2*c), d / np.sqrt(-c)
def fit(path, key):
    z = np.load(path); bs, names, ll, n = z["bs"], z["names"], z["ll"], z["n"]; lab = np.array([tax[s][key] if s in tax else "?" for s in names]); out = {}
    for g in sorted(set(lab) - {"?"}):
        i = np.flatnonzero(lab == g); b, se = peak(bs, ll[i].sum((0, 1))); h = [peak(bs, ll[i, k].sum(0))[0] if ll[i, k].any() else np.nan for k in (0, 1)]
        loglik_gain = ll[i].sum((0, 1)).max() - ll[i].sum((0, 1))[np.argmin(abs(bs - .6))]
        out[g] = (b, se, h[0], h[1], len(i), int(n[i].sum()), loglik_gain)
    sp = ll.sum(1); best1 = sp.sum(0).max(); bygroup = sum(ll[lab == g].sum((0, 1)).max() for g in set(lab)); each = sp.max(1).sum()
    print(f"{path} {key}: {len(out)} groups, {len(names)} species. Fit gained over one shared curve: by {key} {bygroup-best1:.0f} with {len(out)-1} extra values, by species {each-best1:.0f} with {len(names)-1}; group values explain {100*(bygroup-best1)/max(each-best1,1e-9):.0f}%")
    return out
def corr(a, b, w=None):
    a, b = np.array(a), np.array(b); ok = np.isfinite(a) & np.isfinite(b); return f"{np.corrcoef(a[ok], b[ok])[0,1]:.2f} (n {ok.sum()})"
for key in ("order", "familyComName"):
    A = fit(sys.argv[1], key); solid = {g: v for g, v in A.items() if v[1] <= .1}
    print(f"  the two halves of hotspots agree across groups with se <= 0.1: correlation {corr([v[2] for v in solid.values()], [v[3] for v in solid.values()])}")
    B = fit(sys.argv[3], key) if len(sys.argv) > 3 else {}
    if B:
        both = [g for g in A if g in B and A[g][1] <= .1 and B[g][1] <= .1]; print(f"  the two states agree: correlation {corr([A[g][0] for g in both], [B[g][0] for g in both])}")
    print("  group, b +- se (low = found early, high = time keeps paying), halves, species, detections" + ("; other state" if B else ""))
    for g, v in sorted(A.items(), key=lambda x: x[1][0]):
        o = f" | {B[g][0]:.2f} +-{B[g][1]:.2f}" if g in B else ""
        print(f"  {g[:40]:40} {v[0]:.2f} +-{v[1]:.2f}  {v[2]:.2f}/{v[3]:.2f}  {v[4]:3d} {v[5]:7d}{o}")
    for g in sorted(set(B) - set(A)): print(f"  {g[:40]:40} other state only {B[g][0]:.2f} +-{B[g][1]:.2f}  {B[g][4]:3d} {B[g][5]:7d}")
