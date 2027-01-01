"""Time curve of bird finding, worldwide, by region and by family.

  python world_curve.py pick  SAMPLING.txt WORK      choose hotspots and checklists from the world sampling file
  python world_curve.py fetch WORK MAX_REQUESTS [REPO]  get their species from the eBird API: one request a second,
                                                     resumable, stops at once on 403 or repeated 429
  python world_curve.py fit   WORK                   the curves
WORK keeps eBird data: never publish it. The key is read where the app reads it and only sent to eBird.
"""
import json, os, sys, time, urllib.error, urllib.request
from pathlib import Path
import duckdb, numpy as np
API = os.environ.get("EBIRD_TEST_API", "https://api.ebird.org") + "/v2"
ROUNDS, PER_BIN, MIN_ROUNDS, GOOD_SE = 30, 14, 12, .04
REG = {  # country (or state) codes
 "US Southwest": "US-AZ US-NM US-NV", "US Gulf": "US-TX US-LA US-FL US-MS US-AL", "US Pacific": "US-CA US-OR US-WA",
 "US Interior": "US-CO US-UT US-MT US-WY US-ID US-ND US-SD US-NE US-KS", "US Northeast": "US-NY US-PA US-NJ US-CT US-MA US-VT US-NH US-ME US-MD",
 "Alaska and N Canada": "US-AK CA-YT CA-NT CA-NU", "Canada": "CA", "Mexico": "MX", "Central America": "CR PA GT HN NI BZ SV",
 "Caribbean": "CU JM DO PR TT BS BB HT VI GP MQ", "Northern Andes": "CO EC PE VE BO", "Brazil and Guianas": "BR GY SR GF",
 "Southern South America": "AR CL UY PY", "Northwest Europe": "GB IE FR NL BE DE CH AT LU DK", "Northern and Eastern Europe": "SE NO FI EE LV LT PL CZ SK HU RO BG UA RU RS HR SI IS",
 "Mediterranean": "ES PT IT GR TR CY MA TN DZ", "Middle East": "IL JO AE OM QA KW SA EG BH", "East Africa": "KE TZ UG RW ET", "Southern Africa": "ZA NA BW ZW ZM MZ SZ LS MG",
 "West and Central Africa": "GH NG CM GM SN SL CI GA CG CD ST", "South Asia": "IN LK NP BD BT PK", "Southeast Asia": "TH VN MY SG ID PH KH LA MM BN", "East Asia": "TW JP KR HK CN MN",
 "Australia": "AU", "New Zealand and Pacific": "NZ PG FJ NC SB GU US-HI"}
CODE = {c: r for r, cs in REG.items() for c in cs.split()}

def pick(src, work):
    work.mkdir(parents=True, exist_ok=True); con = duckdb.connect(str(work / "pick.duckdb"))
    con.execute("SET memory_limit='1500MB'; SET threads=4; SET preserve_insertion_order=false"); con.execute(f"SET temp_directory='{(work/'tmp').as_posix()}'")
    con.execute("CREATE OR REPLACE TABLE codes(code VARCHAR, region VARCHAR)"); con.executemany("INSERT INTO codes VALUES (?,?)", list(CODE.items()))
    con.execute(f"""CREATE OR REPLACE TABLE lists AS SELECT min(sub) sub, loc, any_value(cc) cc, any_value(region) region, season, arg_min(minutes, sub) AS minutes FROM (
        SELECT "SAMPLING EVENT IDENTIFIER" sub, COALESCE(NULLIF("GROUP IDENTIFIER", ''), "SAMPLING EVENT IDENTIFIER") gid, "LOCALITY ID" loc, "COUNTRY CODE" cc,
            COALESCE(a.region, b.region) region, ((month("OBSERVATION DATE"::DATE) % 12) // 3)::INT season, TRY_CAST("DURATION MINUTES" AS DOUBLE) AS minutes
        FROM read_csv('{Path(src).as_posix()}', delim='\t', header=true, quote='', all_varchar=true, null_padding=true) s
        LEFT JOIN codes a ON a.code = s."STATE CODE" LEFT JOIN codes b ON b.code = s."COUNTRY CODE"
        WHERE "ALL SPECIES REPORTED" IN ('1','TRUE','true') AND "LOCALITY TYPE" = 'H' AND "OBSERVATION DATE" >= '2015-01-01')
        WHERE region IS NOT NULL AND minutes BETWEEN 5 AND 300 GROUP BY gid, loc, season""")
    con.execute(f"""CREATE OR REPLACE TABLE cells AS SELECT region, cc, loc, season, count(*) n FROM lists GROUP BY ALL
        HAVING count(*) FILTER (minutes <= 30) >= {PER_BIN} AND count(*) FILTER (minutes > 30 AND minutes < 90) >= {PER_BIN} AND count(*) FILTER (minutes >= 90) >= {PER_BIN}""")
    # One season per hotspot; countries take turns within a region.
    con.execute("""CREATE OR REPLACE TABLE chosen AS SELECT *, row_number() OVER (PARTITION BY region ORDER BY turn, hash(loc)) AS round FROM (
        SELECT *, row_number() OVER (PARTITION BY region, cc ORDER BY hash(loc)) turn FROM (
        SELECT * FROM cells QUALIFY row_number() OVER (PARTITION BY loc ORDER BY hash(loc || season)) = 1))""")
    con.execute(f"DELETE FROM chosen WHERE round > {ROUNDS}")
    con.execute(f"""COPY (SELECT round, c.region, c.cc, loc || '_' || season grp, sub, minutes FROM lists l JOIN chosen c USING (loc, season)
        QUALIFY row_number() OVER (PARTITION BY loc, season, CASE WHEN minutes <= 30 THEN 0 WHEN minutes < 90 THEN 1 ELSE 2 END ORDER BY hash(sub)) <= {PER_BIN}
        ORDER BY round, c.region, grp, sub) TO '{(work/'plan.parquet').as_posix()}'""")
    print("region: hotspots that qualify, hotspots kept, countries kept")
    for r in con.execute("""SELECT r.region, count(DISTINCT x.loc), count(DISTINCT c.loc), count(DISTINCT c.cc) FROM (SELECT DISTINCT region FROM codes) r
        LEFT JOIN cells x USING (region) LEFT JOIN chosen c ON c.region = r.region AND c.loc = x.loc GROUP BY 1 ORDER BY 1""").fetchall(): print("  ", *r)

def get(url, key=None):
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"X-eBirdApiToken": key} if key else {}), timeout=40))

def done(work):
    f = work / "got.jsonl"; return [json.loads(x) for x in open(f, encoding="utf-8")] if f.exists() else []

def fetch(work, cap, repo):
    if repo: sys.path.insert(0, repo); os.chdir(repo)
    from fetch_taxonomy import load_api_key
    key = load_api_key(); plan = duckdb.sql(f"SELECT * FROM '{(work/'plan.parquet').as_posix()}' ORDER BY round, region, grp, sub").fetchall()
    have = {r["sub"] for r in done(work)}; stop = set(); used = bad = 0; last_round = 0; t0 = time.time()
    with open(work / "got.jsonl", "a", encoding="utf-8") as out:
        for rnd, region, cc, grp, sub, minutes in plan:
            if rnd != last_round:
                last_round = rnd; out.flush()
                if rnd > MIN_ROUNDS:
                    stop = {r for r, (b, se, n) in region_fit(work).items() if n >= MIN_ROUNDS and se <= GOOD_SE}
                print(f"round {rnd}, {used} requests, {time.time()-t0:.0f}s, regions done: {sorted(stop)}", flush=True)
            if sub in have or region in stop: continue
            if used >= cap: print("request cap reached", flush=True); return
            started = time.time(); used += 1
            try:
                d = get(f"{API}/product/checklist/view/{sub}", key); bad = 0
                out.write(json.dumps({"sub": sub, "ok": bool(d.get("allObsReported")), "codes": sorted({o["speciesCode"] for o in d.get("obs", [])})}) + "\n")
            except urllib.error.HTTPError as e:
                if e.code in (401, 403): print(f"stopped: eBird answered {e.code} after {used} requests", flush=True); return
                if e.code == 429:
                    bad += 1
                    if bad > 2: print(f"stopped: rate limited after {used} requests", flush=True); return
                    time.sleep(60 * bad)
                else: out.write(json.dumps({"sub": sub, "ok": False, "codes": []}) + "\n")
            except (OSError, ValueError) as e:
                bad += 1
                if bad > 20: print(f"stopped: network errors ({type(e).__name__})", flush=True); return
                time.sleep(5 * bad)
            time.sleep(max(0.0, float(os.environ.get("EBIRD_TEST_GAP", 1)) - (time.time() - started)))
    print(f"all planned checklists fetched, {used} requests", flush=True)

BS = np.round(np.arange(.05, 1.96, .05), 2)
def taxonomy(work):
    f = work / "taxonomy.json"
    if not f.exists(): f.write_text(json.dumps(get(f"{API}/ref/taxonomy/ebird?fmt=json")), encoding="utf-8")
    t = {x["speciesCode"]: x for x in json.loads(f.read_text(encoding="utf-8"))}; out = {}
    for c, x in t.items():
        s = c if x["category"] == "species" else x.get("reportAs")
        if s in t and t[s]["category"] == "species": out[c] = (s, t[s].get("familyComName", "?"), t[s].get("order", "?"))
    return out

CACHE = {}
def units(work):
    """Log likelihood by b for every (hotspot, family), rates fitted per hotspot and species."""
    tax = taxonomy(work); got = {r["sub"]: r for r in done(work) if r["ok"]}; by = {}
    for region, cc, grp, sub, m in duckdb.sql(f"SELECT region, cc, grp, sub, minutes FROM '{(work/'plan.parquet').as_posix()}'").fetchall():
        if sub in got: by.setdefault((region, cc, grp), []).append((m, {tax[c] for c in got[sub]["codes"] if c in tax}))
    U = []
    for (region, cc, grp), L in by.items():
        if len(L) < 30: continue
        if (grp, len(L)) not in CACHE:
            t = np.array([x[0] for x in L]); sp = sorted(set().union(*(x[1] for x in L))); Y = np.array([[s in x[1] for s in sp] for x in L], bool).reshape(len(L), -1)
            k = Y.sum(0); keep = (k >= 2) & (k <= len(L) - 1); Y = Y[:, keep]; sp = [s for s, q in zip(sp, keep) if q]; k = k[keep]; ll = np.zeros((len(BS), len(k)))
            for bi, b in enumerate(BS):
                x = (t / 60) ** b; lo, hi = np.full(len(k), -14.0), np.full(len(k), 6.0)
                for _ in range(35):
                    mid = (lo + hi) / 2; up = (1 - np.exp(-np.exp(mid)[None, :] * x[:, None])).sum(0) < k; lo = np.where(up, mid, lo); hi = np.where(up, hi, mid)
                q = np.clip(1 - np.exp(-np.exp(lo)[None, :] * x[:, None]), 1e-9, 1 - 1e-9); ll[bi] = np.where(Y, np.log(q), np.log1p(-q)).sum(0)
            fam = np.array([s[1] for s in sp]); od = {s[1]: s[2] for s in sp}
            CACHE[grp, len(L)] = [(f, od[f], ll[:, fam == f].sum(1), int(k[fam == f].sum()), int((fam == f).sum())) for f in sorted(set(fam))]
        U += [(region, cc, grp, *u) for u in CACHE[grp, len(L)]]
    return U

def peak(l):
    i = int(np.argmax(l))
    if i in (0, len(BS) - 1): return float(BS[i])
    return float(BS[i] + .05 * (l[i-1] - l[i+1]) / (2 * (l[i-1] - 2*l[i] + l[i+1])))
def jack(us):
    """b and its standard error, leaving out one hotspot at a time."""
    g = {}
    for u in us: g[u[2]] = g.get(u[2], 0) + u[5]
    L = np.array(list(g.values())); n = len(L); tot = L.sum(0)
    if n < 3: return peak(tot), np.nan, n
    j = np.array([peak(tot - x) for x in L]); return peak(tot), float(np.sqrt((n - 1) / n * ((j - j.mean()) ** 2).sum())), n
def groups(U, i):
    d = {}
    for u in U: d.setdefault(u[i], []).append(u)
    return d
def region_fit(work): return {r: jack(us) for r, us in groups(units(work), 0).items()}

def fit(work):
    U = units(work); b, se, n = jack(U); print(f"{len(done(work))} checklists fetched, {n} hotspots used. One shared curve: b {b:.2f} +-{se:.2f}")
    print("by region: b +-se, hotspots, detections")
    R = {r: (*jack(us), sum(u[6] for u in us)) for r, us in groups(U, 0).items()}
    for r, v in sorted(R.items(), key=lambda x: x[1][0]): print(f"  {r:30} {v[0]:.2f} +-{v[1]:.2f}  {v[2]:3d} {v[3]:7d}")
    def spread(vals):
        x = np.array([(v[0], max(v[1], .01)) for v in vals if np.isfinite(v[1]) and v[1] < .25]); w = 1 / x[:, 1] ** 2; m = (w * x[:, 0]).sum() / w.sum(); Q = (w * (x[:, 0] - m) ** 2).sum(); k = len(x) - 1
        return f"real spread (sd) about {np.sqrt(max(0, (Q - k) / (w.sum() - (w**2).sum() / w.sum()))):.3f} across {k+1}"
    print("  between regions:", spread(R.values()))
    S = {("DJF", "MAM", "JJA", "SON")[int(r)]: jack(us) for r, us in groups([(*u[:2], u[2], *u[3:], u[2][-1]) for u in U], 8).items()}; print("by season:", {k: f"{v[0]:.2f} +-{v[1]:.2f}" for k, v in S.items()})
    for name, i in (("order", 4), ("family", 3)):
        F = {f: (*jack(us), sum(u[6] for u in us), len({u[0] for u in us})) for f, us in groups(U, i).items()}
        print(f"by {name}: b +-se, hotspots, detections, regions   between them: {spread(F.values())}")
        for f, v in sorted(F.items(), key=lambda x: x[1][0]): print(f"  {f[:42]:42} {v[0]:.2f} +-{v[1]:.2f}  {v[2]:3d} {v[3]:6d} {v[4]:3d}{'   thin' if not v[1] <= .15 else ''}")
    # Hotspots held out in fifths: which set of values predicts new hotspots best?
    hs = sorted({u[2] for u in U}); rng = np.random.default_rng(0); fold = dict(zip(hs, rng.permutation(len(hs)) % 5)); gain = {}
    at = lambda l, b: float(np.interp(b, BS, l))
    def shrunk(us, m, sd):
        b, s, n = jack(us); s = s if np.isfinite(s) and s > 0 else 1.0; return (b / s**2 + m / sd**2) / (1 / s**2 + 1 / sd**2)
    for k in range(5):
        tr = [u for u in U if fold[u[2]] != k]; m = jack(tr)[0]; r = {g: shrunk(us, m, .08) for g, us in groups(tr, 0).items()}; f = {g: shrunk(us, m, .15) for g, us in groups(tr, 3).items()}; o = {g: shrunk(us, m, .15) for g, us in groups(tr, 4).items()}
        for u in U:
            if fold[u[2]] != k: continue
            c = {"b = 1 (old)": 1.0, "b = 0.6": .6, "one shared": m, "by region": r.get(u[0], m), "by order": o.get(u[4], m), "by family": f.get(u[3], m), "family and region": f.get(u[3], m) + r.get(u[0], m) - m}
            for kk, b in c.items(): gain.setdefault(kk, {}); gain[kk][u[2]] = gain[kk].get(u[2], 0) + at(u[5], float(np.clip(b, .05, 1.95)))
    print("on held-out hotspots, log likelihood against one shared curve (higher is better, +-se over hotspots)")
    base = np.array([gain["one shared"][h] for h in hs])
    for kk, g in gain.items():
        d = np.array([g[h] for h in hs]) - base; print(f"  {kk:20} {d.sum():+9.1f} +-{d.std() * np.sqrt(len(d)):.1f}")

if __name__ == "__main__":
    a = sys.argv
    if a[1] == "pick": pick(a[2], Path(a[3]).resolve())
    if a[1] == "fetch": fetch(Path(a[2]).resolve(), int(a[3]), str(Path(a[4]).resolve()) if len(a) > 4 else None)
    if a[1] == "fit": fit(Path(a[2]).resolve())
