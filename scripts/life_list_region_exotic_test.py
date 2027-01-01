"""Test Nick's idea for dropping escapees from an uploaded life list (Jan 1, 2027):
a life-list sighting is dropped when the species has no records left in the
sighting's region in a PR 21 database (built with escapee/X records removed).
A species leaves the life list only when every one of its sightings is dropped.

Run from the Fledgling repo on PR 21, with one or more PR 21 serving databases
(the VT and MA test builds):

    uv run python scripts/life_list_region_exotic_test.py MyEBirdData.csv path/to/vt.duckdb path/to/ma.duckdb

Reads only; changes nothing. Sightings outside the states the databases cover
can't be tested and are kept. Prints the totals at county level (state when the
county is blank or unknown) and at state level, and which species each drops.
"""
import argparse
import csv
import sys
from collections import defaultdict

EXPECTED = ("Ring-necked Pheasant", "Helmeted Guineafowl")  # Nick's escapees on eBird


def base_name(name: str) -> str:
    """The name the app uses: the part before ' (' (as static/app.js does)."""
    i = name.find(" (")
    return name[:i] if i != -1 else name


def read_life_list(path):
    """Sightings as the app reads them: (name, state code, county, date, raw name)."""
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            raw = r.get("Common Name") or ""
            sci = r.get("Scientific Name") or ""
            if (r.get("Count") or "") == "0":
                continue
            name = base_name(raw)
            if not name or "/" in name or " sp." in name or " x " in sci:
                continue
            rows.append((name, r.get("State/Province") or "", (r.get("County") or "").strip(),
                         r.get("Date") or "", raw))
    return rows


def load_presence(db_paths, k_col="k"):
    """(state_code, county lower) -> names and state_code -> names with a detection
    left in the database, plus the states covered. Domestic-type rows don't count."""
    import duckdb
    county, state, covered = defaultdict(set), defaultdict(set), set()
    for p in db_paths:
        con = duckdb.connect(p, read_only=True)
        try:
            covered |= {s for (s,) in con.execute(
                "SELECT DISTINCT state_code FROM hotspots WHERE state_code IS NOT NULL").fetchall()}
            for sc, cty, name in con.execute(f"""
                SELECT DISTINCT h.state_code, h.county, t.common_name
                FROM detection_counts d
                JOIN hotspots h USING (hotspot_idx)
                JOIN taxa t USING (species_idx)
                WHERE d.{k_col} > 0""").fetchall():
                if "Domestic type" in name:
                    continue
                n = base_name(name)
                state[sc].add(n)
                if cty:
                    county[(sc, cty.lower())].add(n)
        finally:
            con.close()
    return county, state, covered


def evaluate(sightings, county, state, covered, level):
    """Which species leave the list. level is 'county' or 'state'."""
    kept, dropped = defaultdict(int), defaultdict(list)
    untested = defaultdict(int)
    for name, sc, cty, date, raw in sightings:
        if "Domestic type" in raw:
            dropped[name].append((date, sc, cty, "domestic type"))
            continue
        if sc not in covered:
            untested[name] += 1
            kept[name] += 1
            continue
        if level == "county" and cty and (sc, cty.lower()) in county:
            present = name in county[(sc, cty.lower())]
        else:
            present = name in state.get(sc, set())
        if present:
            kept[name] += 1
        else:
            dropped[name].append((date, sc, cty, "no records in region"))
    all_names = {s[0] for s in sightings}
    gone = sorted(n for n in all_names if kept[n] == 0)
    only_untested = sorted(n for n in all_names if untested[n] and untested[n] == kept[n])
    return all_names, gone, dropped, only_untested


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv")
    ap.add_argument("db", nargs="+")
    ap.add_argument("--window", default="k", help="k (all years, default) or k_10y / k_5y")
    a = ap.parse_args()
    sightings = read_life_list(a.csv)
    county, state, covered = load_presence(a.db, a.window)
    print(f"States covered by the databases: {', '.join(sorted(covered))}")
    for level in ("county", "state"):
        names, gone, dropped, only_untested = evaluate(sightings, county, state, covered, level)
        print(f"\n== {level} level ==")
        print(f"Life list now: {len(names)} species. After the filter: {len(names) - len(gone)}.")
        print(f"Species kept only by sightings outside the covered states (untested): {len(only_untested)}")
        print(f"Dropped ({len(gone)}):")
        for n in gone:
            ex = "; ".join(f"{d} {s} {c or '-'} ({why})" for d, s, c, why in dropped[n][:3])
            more = f" +{len(dropped[n]) - 3} more" if len(dropped[n]) > 3 else ""
            print(f"  {'*' if n in EXPECTED else ' '} {n}: {ex}{more}")
        for n in EXPECTED:
            if n not in names:
                print(f"  note: {n} isn't on this life list")
            elif n in only_untested:
                print(f"  note: {n} is kept only by sightings outside the covered states, so this test can't reach it")
            elif n not in gone:
                print(f"  note: {n} stays (a covered sighting's region still has records)")
    print("\n* = one of the two species eBird leaves out (escapees). Others are false drops.")


if __name__ == "__main__":
    sys.exit(main())
