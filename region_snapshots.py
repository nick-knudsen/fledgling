"""Export per-region SQLite snapshots of weekly species frequency for Birdbrain.

Reads the region tables that the pipeline writes into the serving database
(`regions`, `region_checklists`, `region_detections`, plus the `species`
taxonomy) and writes one small SQLite file per region:

- one per state/province (eBird "subnational1"): the state and its counties
- one per country: the country-level rows only (its states have their own files)
- one per major region of our own (Lower 48, ABA Area): its rows only

and a manifest.json listing every file with its size and SHA-256, so an app can
tell when a snapshot has changed. The SQLite schema, documented in
docs/region-snapshots.md, is the contract with Birdbrain: bump SCHEMA_VERSION
whenever it changes in a way an existing reader would misread.

Usage:
    python region_snapshots.py [--db data/combined.duckdb] [--out data/region_snapshots]
    python region_snapshots.py --region US-VT --region US-NH   # just these regions
"""

import argparse
import hashlib
import json
import logging
import math
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from frequency_data_pipeline import WEEKS_PER_YEAR

log = logging.getLogger("region_snapshots")

DEFAULT_DB_PATH = "data/combined.duckdb"
DEFAULT_OUT_DIR = "data/region_snapshots"

# Version of the SQLite layout. Also the snapshot's PRAGMA user_version and the
# name of the directory files are written to (v1/US-VT.sqlite), so readers of
# an older layout keep finding files they understand.
SCHEMA_VERSION = 1

# Frequency (k/n) is stored in one byte as 255 * sqrt(k/n), rounded half up, with any
# detection at least 1 so "seen" and "never seen" stay distinct. sqrt spends
# more of the 255 steps on the low frequencies most species have: 1% is 26,
# 0.1% is 8, and the smallest step above zero is ~0.0015%.
FREQUENCY_ENCODING = "sqrt-u8"

SNAPSHOT_SCHEMA = f"""
PRAGMA user_version = {SCHEMA_VERSION};

CREATE TABLE snapshot_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE regions (
    region_code TEXT PRIMARY KEY,
    level TEXT NOT NULL CHECK (level IN ('major', 'country', 'subnational1', 'subnational2')),
    name TEXT NOT NULL,
    parent_code TEXT
) WITHOUT ROWID;

CREATE TABLE checklists (
    region_code TEXT NOT NULL REFERENCES regions,
    window_years INTEGER NOT NULL,
    week INTEGER NOT NULL CHECK (week BETWEEN 1 AND {WEEKS_PER_YEAR}),
    n INTEGER NOT NULL CHECK (n > 0),
    PRIMARY KEY (region_code, window_years, week)
) WITHOUT ROWID;

CREATE TABLE frequency (
    region_code TEXT NOT NULL REFERENCES regions,
    window_years INTEGER NOT NULL,
    species_code TEXT NOT NULL,
    weekly BLOB NOT NULL CHECK (length(weekly) = {WEEKS_PER_YEAR}),
    PRIMARY KEY (region_code, window_years, species_code)
) WITHOUT ROWID;
"""


def encode_frequency(k: int, n: int) -> int:
    """One-byte frequency for k detections out of n checklists (Python twin of
    the SQL in _frequency_rows)."""
    if k <= 0 or n <= 0:
        return 0
    return max(1, min(255, math.floor(255 * math.sqrt(k / n) + 0.5)))


def decode_frequency(q: int) -> float:
    """Approximate frequency (0-1) back from its byte."""
    return (q / 255) ** 2


ALL_REGIONS_SQL = """
    SELECT region_code, level, name, parent_code FROM regions
    UNION ALL
    SELECT major_code, 'major', name, NULL FROM major_regions
"""


def snapshot_regions(con, region_code: str) -> list[str]:
    """Region codes that go in region_code's snapshot: a state brings its
    counties; a country or county is on its own."""
    row = con.execute("SELECT level FROM all_regions WHERE region_code = ?",
                      [region_code]).fetchone()
    if row is None:
        raise ValueError(f"No region {region_code!r} in the database")
    if row[0] == "subnational1":
        children = con.execute(
            "SELECT region_code FROM all_regions WHERE parent_code = ? AND level = 'subnational2' "
            "ORDER BY region_code", [region_code]
        ).fetchall()
        return [region_code] + [c for (c,) in children]
    return [region_code]


def _frequency_rows(con, codes: list[str]) -> list[tuple[str, int, str, bytes]]:
    """(region_code, window_years, species_code, 48-byte weekly frequency) for
    each species seen in each region and window. Weeks without checklists or
    detections are 0."""
    return con.execute(f"""--sql
        WITH encoded AS (
            SELECT d.region_code, d.window_years, s.species_code, d.week,
                CASE WHEN d.k = 0 THEN 0
                     ELSE GREATEST(1, LEAST(255, FLOOR(255 * SQRT(d.k / c.n) + 0.5)))
                END::UTINYINT AS q
            FROM region_detections d
            JOIN region_checklists c USING (region_code, window_years, week)
            JOIN species s ON s.common_name = d.common_name AND s.category = 'species'
            WHERE d.region_code IN (SELECT UNNEST(?::VARCHAR[]))
        ),
        seen AS (SELECT DISTINCT region_code, window_years, species_code FROM encoded),
        weeks AS (SELECT range::UTINYINT AS week FROM range(1, {WEEKS_PER_YEAR + 1}))
        SELECT seen.region_code, seen.window_years, seen.species_code,
            UNHEX(STRING_AGG(LPAD(HEX(COALESCE(e.q, 0)), 2, '0'), '' ORDER BY weeks.week))
        FROM seen
        CROSS JOIN weeks
        LEFT JOIN encoded e USING (region_code, window_years, species_code, week)
        GROUP BY ALL
        ORDER BY 1, 2, 3
    """, [codes]).fetchall()


def unmatched_species(con) -> list[str]:
    """Observed common names with no species-level taxonomy entry: their rows
    are left out of every snapshot."""
    return [name for (name,) in con.execute("""
        SELECT DISTINCT common_name FROM region_detections
        WHERE common_name NOT IN (
            SELECT common_name FROM species WHERE category = 'species'
        )
        ORDER BY 1
    """).fetchall()]


def export_snapshot(con, region_code: str, out_path: Path, info: dict[str, str]) -> dict:
    """Write region_code's snapshot to out_path. Returns its manifest entry."""
    codes = snapshot_regions(con, region_code)
    regions = con.execute(
        "SELECT region_code, level, name, parent_code FROM all_regions "
        "WHERE region_code IN (SELECT UNNEST(?::VARCHAR[])) ORDER BY region_code", [codes]
    ).fetchall()
    checklists = con.execute(
        "SELECT region_code, window_years, week, n FROM region_checklists "
        "WHERE region_code IN (SELECT UNNEST(?::VARCHAR[])) AND n > 0 "
        "ORDER BY region_code, window_years, week", [codes]
    ).fetchall()
    frequency = _frequency_rows(con, codes)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    tmp_path.unlink(missing_ok=True)
    lite = sqlite3.connect(tmp_path)
    try:
        lite.executescript(SNAPSHOT_SCHEMA)
        snapshot_info = {**info, "region_code": region_code}
        lite.executemany("INSERT INTO snapshot_info VALUES (?, ?)", sorted(snapshot_info.items()))
        lite.executemany("INSERT INTO regions VALUES (?, ?, ?, ?)", regions)
        lite.executemany("INSERT INTO checklists VALUES (?, ?, ?, ?)", checklists)
        lite.executemany("INSERT INTO frequency VALUES (?, ?, ?, ?)", frequency)
        lite.commit()
        lite.execute("VACUUM")
    finally:
        lite.close()
    tmp_path.replace(out_path)  # readers never see a half-written file

    data = out_path.read_bytes()
    level, name = next((lvl, nm) for code, lvl, nm, _ in regions if code == region_code)
    return {
        "region_code": region_code,
        "level": level,
        "name": name,
        "file": out_path.name,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "regions": len(regions),
        "species": len({species for code, _, species, _ in frequency if code == region_code}),
    }


def snapshot_units(con) -> list[str]:
    """Every region that gets its own file: major regions, countries and states."""
    return [code for (code,) in con.execute(
        "SELECT region_code FROM all_regions WHERE level IN ('major', 'country', 'subnational1') "
        "ORDER BY region_code"
    ).fetchall()]


def export_all(db_path: str | Path, out_dir: str | Path,
               region_codes: list[str] | None = None) -> Path:
    """Write snapshots (all countries and states, or just region_codes) and the
    manifest into out_dir/v{SCHEMA_VERSION}/. Returns the manifest's path."""
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        missing = {"regions", "region_checklists", "region_detections", "species"} - tables
        if missing:
            raise SystemExit(f"{db_path} has no {', '.join(sorted(missing))} table(s). Build it "
                             "with the current pipeline (and fetch_taxonomy.py for species).")
        dataset = dict(con.execute("SELECT key, value FROM dataset_info").fetchall()) \
            if "dataset_info" in tables else {}
        con.execute("CREATE TEMP VIEW all_regions AS " + (
            ALL_REGIONS_SQL if "major_regions" in tables
            else "SELECT region_code, level, name, parent_code FROM regions"))
        release = dataset.get("release", "unknown")
        info = {
            "schema_version": str(SCHEMA_VERSION),
            "ebd_release": release,
            "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "frequency_encoding": FREQUENCY_ENCODING,
            "weeks": f"{WEEKS_PER_YEAR}: days 1-7, 8-14, 15-21 and 22-end of each month",
            "source": "eBird Basic Dataset, Cornell Lab of Ornithology",
            "window_years": "0 = all years; 10 and 5 = only the latest that many years "
                            f"(through {dataset.get('latest_year', 'the release year')})",
        }

        missing_names = unmatched_species(con)
        if missing_names:
            log.warning(f"{len(missing_names)} observed names have no species in the taxonomy "
                        f"and are left out: {', '.join(missing_names[:20])}"
                        + (" ..." if len(missing_names) > 20 else ""))

        version_dir = Path(out_dir) / f"v{SCHEMA_VERSION}"
        units = region_codes or snapshot_units(con)
        entries = []
        for i, code in enumerate(units, 1):
            entry = export_snapshot(con, code, version_dir / f"{code}.sqlite", info)
            entries.append(entry)
            log.info(f"[{i}/{len(units)}] {code}: {entry['species']} species, "
                     f"{entry['regions']} regions, {entry['bytes'] / 1024:.0f} KB")
    finally:
        con.close()

    manifest_path = version_dir / "manifest.json"
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "ebd_release": release,
        "built_at": info["built_at"],
        "snapshots": entries,
    }
    if region_codes and manifest_path.exists():
        # A partial export updates its entries and keeps the others.
        kept = [e for e in json.loads(manifest_path.read_text())["snapshots"]
                if e["region_code"] not in set(region_codes)]
        manifest["snapshots"] = sorted(kept + entries, key=lambda e: e["region_code"])
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=DEFAULT_DB_PATH,
                        help=f"Serving DuckDB database (default: {DEFAULT_DB_PATH})")
    parser.add_argument("--out", default=DEFAULT_OUT_DIR,
                        help=f"Output directory (default: {DEFAULT_OUT_DIR})")
    parser.add_argument("--region", action="append", dest="regions",
                        help="Export only this region (repeatable), e.g. US-VT")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        stream=sys.stdout)
    manifest = export_all(args.db, args.out, args.regions)
    log.info(f"Wrote {manifest}")


if __name__ == "__main__":
    main()
