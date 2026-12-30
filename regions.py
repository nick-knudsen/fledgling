"""The regions tables: eBird's countries, states and counties, plus our own
major regions (Lower 48, ABA Area, ...) and frequency rows for the major ones.

Major regions sit above countries but don't nest them: Lower 48 is part of
one country, the ABA Area spans three, and a state can be in both. So they
are a table of their own with a membership table, not rows or a column in
`regions`.

Sources, merged in this order:

1. The regions seen in the eBird data (written by the observation stage).
2. eBird's subnational1.csv (country_code, country_name, subnational1_code,
   subnational1_name): names for every country and state, observed or not.
3. region_data/major_regions.csv, kept in the repo: our own regions above the
   country level. Each row includes or excludes one eBird region:

       major_code,major_name,member_code,exclude
       L48,Lower 48,US,false
       L48,Lower 48,US-AK,true

   A major region is the regions it includes minus the ones it excludes, so
   Lower 48 is the US minus Alaska and Hawaii, and the ABA Area is the US,
   Canada, St. Pierre et Miquelon and Midway. Add a region by adding rows.
   The regions follow eBird's listing regions (ABA Area, ABA Continental, AOU
   Area, the continents, Eurasia, Middle East, Western Palearctic), as its
   glossary defines them; codes are our own, since eBird's ("na", "sa", ...)
   are two letters and would clash with country codes.

Outputs, in the serving database:

- regions (region_code, level, name, parent_code, first_year, last_year,
  source): level is 'country', 'subnational1' or 'subnational2'.
- major_regions (major_code, name).
- major_region_members (major_code, member_code, member_level): each major
  region as countries or states that don't overlap (Lower 48 becomes 49
  states, DC included; the ABA Area three countries). A member can be a
  country or a state, since Lower 48 is made of states.
- rows for each major region in region_checklists, region_detections,
  region_years and region_species_years,
  keyed by its major_code: the sums of its members' rows (for the year masks,
  their bitwise OR). That is exact,
  because every checklist is in exactly one country and one state.

This is a small stage: it reads no observations, so it reruns in seconds with
`ebird_pipeline.py --hotspots-only`.
"""

import csv
import logging
from pathlib import Path

log = logging.getLogger("ebird_pipeline")

MAJOR_REGIONS_CSV = Path(__file__).resolve().parent / "region_data" / "major_regions.csv"
LEVELS = ("country", "subnational1", "subnational2")


def read_major_regions(path: str | Path = MAJOR_REGIONS_CSV) -> list[tuple[str, str, str, bool]]:
    """[(major_code, major_name, member_code, exclude)] from the definitions file."""
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            exclude = row["exclude"].strip().lower()
            if exclude not in ("true", "false"):
                raise ValueError(f"{path}: exclude must be true or false, got {row['exclude']!r}")
            rows.append((row["major_code"].strip(), row["major_name"].strip(),
                         row["member_code"].strip(), exclude == "true"))
    codes = {code for code, *_ in rows}
    clash = [c for c in codes if len(c) == 2 or "-" in c]
    if clash:  # eBird codes are 2 letters (countries) or contain a dash
        raise ValueError(f"Major region codes {clash} could clash with eBird region codes")
    return rows


def resolve_members(definitions: list[tuple[str, str, str, bool]],
                    children: dict[str, list[str]]) -> dict[str, list[str]]:
    """{major_code: [member codes]} with exclusions applied: an included region
    with an excluded region inside it is replaced by its children, recursively,
    so the members never overlap."""
    resolved: dict[str, list[str]] = {}
    for major in dict.fromkeys(code for code, *_ in definitions):
        include = [m for c, _, m, ex in definitions if c == major and not ex]
        exclude = {m for c, _, m, ex in definitions if c == major and ex}
        members: list[str] = []
        stack = list(reversed(include))
        while stack:
            code = stack.pop()
            if code in exclude:
                continue
            if any(e.startswith(code + "-") for e in exclude):
                kids = children.get(code, [])
                if not kids:
                    # Neither the data nor subnational1.csv lists its states, so
                    # this build has no data for it either: leave it out.
                    log.warning(f"  {major}: left out {code}, whose excluded parts have "
                                "no known subregions to split it by")
                    continue
                stack.extend(reversed(kids))
            else:
                members.append(code)
        overlap = [a for a in members for b in members if a != b and a.startswith(b + "-")]
        if overlap:
            raise ValueError(f"{major}: members overlap ({', '.join(overlap)})")
        resolved[major] = sorted(set(members))
    return resolved


def build_regions(con, subnational1_csv: str | Path | None = None,
                  major_regions_csv: str | Path = MAJOR_REGIONS_CSV) -> dict[str, int]:
    """(Re)build regions and region_members in con, and the major regions'
    frequency rows. Returns row counts for logging."""
    tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
    observed = (
        "SELECT region_code, level, name, parent_code, first_year, last_year FROM regions"
        if "regions" in tables else
        "SELECT NULL::VARCHAR AS region_code, NULL::VARCHAR AS level, NULL::VARCHAR AS name, "
        "NULL::VARCHAR AS parent_code, NULL::SMALLINT AS first_year, "
        "NULL::SMALLINT AS last_year WHERE false"
    )
    listed: list[tuple[str, str, str, str | None]] = []
    if subnational1_csv and Path(subnational1_csv).exists():
        with open(subnational1_csv, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                code, sub = row["country_code"], row["subnational1_code"]
                listed.append((code, "country", row["country_name"], None))
                if sub and sub != f"{code}-":
                    listed.append((sub, "subnational1", row["subnational1_name"], code))
    elif subnational1_csv:
        log.warning(f"  {subnational1_csv} not found: region names come from the eBird data only")

    definitions = read_major_regions(major_regions_csv)
    con.execute("CREATE OR REPLACE TEMP TABLE _listed (region_code VARCHAR, level VARCHAR, "
                "name VARCHAR, parent_code VARCHAR)")
    if listed:
        con.executemany("INSERT INTO _listed VALUES (?, ?, ?, ?)", list(dict.fromkeys(listed)))
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE _base AS
        SELECT region_code,
            COALESCE(l.level, o.level) AS level,
            COALESCE(l.name, o.name) AS name,
            COALESCE(l.parent_code, o.parent_code) AS parent_code,
            o.first_year, o.last_year,
            CASE WHEN l.region_code IS NULL THEN 'ebd'
                 WHEN o.region_code IS NULL THEN 'subnational1.csv'
                 ELSE 'ebd+subnational1.csv' END AS source
        FROM ({observed}) o
        FULL OUTER JOIN _listed l USING (region_code)
    """)

    children: dict[str, list[str]] = {}
    for code, parent in con.execute(
            "SELECT region_code, parent_code FROM _base WHERE parent_code IS NOT NULL "
            "ORDER BY region_code").fetchall():
        children.setdefault(parent, []).append(code)
    members = resolve_members(definitions, children)
    names = {code: name for code, name, *_ in definitions}
    if listed:
        # With eBird's full list loaded, a member it doesn't know is a typo or
        # a code eBird spells differently; it would quietly add no data.
        known = {r[0] for r in con.execute("SELECT region_code FROM _base").fetchall()}
        unknown = sorted({c for codes in members.values() for c in codes} - known)
        if unknown:
            log.warning(f"  Major region members not in eBird's region list: "
                        f"{', '.join(unknown)}")

    con.execute("CREATE OR REPLACE TABLE regions AS SELECT * FROM _base ORDER BY region_code")
    con.execute("CREATE OR REPLACE TABLE major_regions (major_code VARCHAR, name VARCHAR)")
    con.executemany("INSERT INTO major_regions VALUES (?, ?)", list(names.items()))
    con.execute("""CREATE OR REPLACE TABLE major_region_members (
        major_code VARCHAR, member_code VARCHAR, member_level VARCHAR)""")
    con.executemany(
        "INSERT INTO major_region_members SELECT ?, ?, "
        "COALESCE((SELECT level FROM regions WHERE region_code = ?), "
        "CASE WHEN length(?) = 2 THEN 'country' ELSE 'subnational1' END)",
        [(m, c, c, c) for m, codes in members.items() for c in codes])

    if {"region_checklists", "region_detections"} <= tables:
        con.execute("""
            DELETE FROM region_checklists
                WHERE region_code NOT IN (SELECT region_code FROM regions);
            DELETE FROM region_detections
                WHERE region_code NOT IN (SELECT region_code FROM regions);
            INSERT INTO region_checklists BY NAME
            SELECT m.major_code AS region_code, c.window_years, c.week, SUM(c.n)::UINTEGER AS n
            FROM region_checklists c JOIN major_region_members m ON c.region_code = m.member_code
            GROUP BY ALL;
            INSERT INTO region_detections BY NAME
            SELECT m.major_code AS region_code, d.window_years, d.common_name, d.week,
                SUM(d.k)::UINTEGER AS k
            FROM region_detections d JOIN major_region_members m
                ON d.region_code = m.member_code
            GROUP BY ALL;
        """)
    for table, count_col, keys in (("region_years", "years_with_data", ""),
                                   ("region_species_years", "years_present", "common_name, ")):
        if table in tables:
            # A major region had data in a year when any member did.
            con.execute(f"""
                DELETE FROM {table} WHERE region_code NOT IN (SELECT region_code FROM regions);
                INSERT INTO {table} BY NAME
                SELECT m.major_code AS region_code, y.window_years, {keys}
                    BIT_OR(y.year_mask) AS year_mask,
                    BIT_COUNT(BIT_OR(y.year_mask))::UTINYINT AS {count_col}
                FROM {table} y JOIN major_region_members m ON y.region_code = m.member_code
                GROUP BY ALL;
            """)
    con.execute("DROP TABLE _listed; DROP TABLE _base;")
    counts = {level: n for level, n in con.execute(
        "SELECT level, COUNT(*) FROM regions GROUP BY level").fetchall()}
    counts["major"] = len(names)
    log.info("  Regions table: " + ", ".join(f"{counts.get(lv, 0):,} {lv}"
                                               for lv in ("major", *LEVELS))
             + " (every country and state is listed, observed or not)")
    return counts
