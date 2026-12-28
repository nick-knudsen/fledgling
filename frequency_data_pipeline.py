"""Turn eBird Basic Dataset observations into per-hotspot detection counts,
plus region-level weekly frequencies (eBird bar chart style).

Two stages:

1. run_pipeline() processes one region's observations into a *staging*
   database: a `hotspots` table and a `region_counts` table of rolling 7-day
   detection counts (k = checklists detecting the species, n = checklists)
   keyed by (locality_id, day_of_year, common_name), and the region tables
   (`region_names`, `region_checklists`, `region_detections`): k and n per
   country, state and county for each of eBird's 48 bar chart weeks, counted
   over every complete checklist (personal locations included), as eBird's
   bar charts are.
2. finalize_database() rewrites the accumulated staging data into the compact
   serving layout the app queries: integer surrogate keys for hotspots
   (assigned in geographic order) and species, sorted by
   (day_of_year, hotspot_idx) so regional queries skip most row groups.

Counts rather than a precomputed Wilson bound are stored so the app can apply
any confidence level at query time.

Standalone usage (builds a small database from one regional EBD download,
handy for local development):
    python frequency_data_pipeline.py <ebd_tsv> [out_db]
    python frequency_data_pipeline.py data/raw/ebd_US-VT_smp_relOct-2026.txt
"""

import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb as dk

log = logging.getLogger("ebird_pipeline")

ROLLING_HALF_WINDOW = 3  # days either side of the target day: a 7-day window
DAYS_IN_YEAR = 366  # DAYOFYEAR() ranges 1..366; the window wraps modulo this

# Observation-level filters, applied while reading the raw EBD. Only complete
# checklists, countable taxa, and non-zero counts are useful. Personal
# locations are kept for the region tables; the hotspot tables drop them in
# build_region_tables.
_EBD_FILTER = """
    "CATEGORY" IN ('species', 'issf', 'form', 'domestic')
    AND TRY_CAST("ALL SPECIES REPORTED" AS BOOLEAN) IS TRUE
    AND "OBSERVATION COUNT" != '0'
    AND "COMMON NAME" NOT LIKE '% sp.%'
"""


def ebd_source_sql(path: str | Path) -> str:
    """SELECT over a raw EBD TSV (plain or .gz) yielding filtered, normalized rows.

    Everything is read as VARCHAR and cast explicitly: the sniffer only samples
    the start of the file, and a bad type guess on a multi-hundred-GB world file
    would otherwise fail hours in. Rows with the wrong number of fields are
    skipped, as the old line-by-line splitter did.
    """
    return f"""
    SELECT
        "COMMON NAME" AS common_name,
        "COUNTRY" AS country,
        "COUNTRY CODE" AS country_code,
        "STATE" AS state,
        "STATE CODE" AS state_code,
        "COUNTY" AS county,
        "COUNTY CODE" AS county_code,
        "LOCALITY" AS locality,
        "LOCALITY TYPE" AS locality_type,
        TRY_CAST(REGEXP_EXTRACT("LOCALITY ID", '(\\d+)$') AS BIGINT) AS locality_id,
        TRY_CAST("LATITUDE" AS FLOAT) AS latitude,
        TRY_CAST("LONGITUDE" AS FLOAT) AS longitude,
        TRY_CAST("OBSERVATION DATE" AS DATE) AS observation_date,
        TRY_CAST(REGEXP_EXTRACT("SAMPLING EVENT IDENTIFIER", '(\\d+)$') AS BIGINT)
            AS sampling_id,
        TRY_CAST(REGEXP_EXTRACT("GROUP IDENTIFIER", '(\\d+)$') AS BIGINT) AS group_id
    FROM read_csv('{path}',
        delim='\\t', quote='', escape='', header=true,
        all_varchar=true, ignore_errors=true)
    WHERE {_EBD_FILTER}
    """


def _source_sql(input_path: str | Path) -> str:
    """Observation source for a region: a directory/glob of Parquet files
    written by the world split, or a raw EBD TSV."""
    p = str(input_path)
    if p.endswith(".parquet") or os.path.isdir(p):
        glob = os.path.join(p, "**", "*.parquet") if os.path.isdir(p) else p
        return f"SELECT * FROM read_parquet('{glob}')"
    return ebd_source_sql(p)


def configure(con, memory_limit: str, temp_dir: str) -> None:
    con.execute(f"SET temp_directory = '{temp_dir}';")
    con.execute(f"SET memory_limit = '{memory_limit}';")
    con.execute("SET preserve_insertion_order = false;")


STAGING_SCHEMA = """
    CREATE TABLE IF NOT EXISTS {prefix}hotspots (
        locality_id BIGINT,
        locality VARCHAR,
        latitude FLOAT,
        longitude FLOAT,
        country VARCHAR,
        county VARCHAR,
        state VARCHAR,
        state_code VARCHAR,
        total_checklists BIGINT
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_counts (
        locality_id BIGINT,
        day_of_year USMALLINT,
        common_name VARCHAR,
        k UINTEGER,
        n UINTEGER
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_names (
        region_code VARCHAR,
        level VARCHAR,
        name VARCHAR,
        parent_code VARCHAR
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_checklists (
        region_code VARCHAR,
        week UTINYINT,
        n UINTEGER
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_detections (
        region_code VARCHAR,
        week UTINYINT,
        common_name VARCHAR,
        k UINTEGER
    );
"""

# Columns the observation source must have. A world split written before the
# region tables existed lacks locality_type (it only held hotspot rows).
REQUIRED_SOURCE_COLUMNS = ("locality_type",)

# eBird bar charts split each month into four "weeks": days 1-7, 8-14, 15-21
# and 22 to the end of the month, so a year has 48 of them.
WEEKS_PER_YEAR = 48


def ebird_week_sql(date_expr: str) -> str:
    """SQL for the 1-48 eBird bar chart week of a DATE expression."""
    return f"((MONTH({date_expr}) - 1) * 4 + LEAST(3, (DAY({date_expr}) - 1) // 7) + 1)"


def ebird_week(d) -> int:
    """The 1-48 eBird bar chart week of a date (Python twin of ebird_week_sql)."""
    return (d.month - 1) * 4 + min(3, (d.day - 1) // 7) + 1


# Region levels, named as eBird names them, with the columns that hold each
# level's code, its display name and its parent's code.
REGION_LEVELS = (
    ("country", "country_code", "country", "NULL"),
    ("subnational1", "state_code", "state", "country_code"),
    ("subnational2", "county_code", "county", "state_code"),
)


def run_pipeline(region_code, input_path, combined_db_path,
                 memory_limit="2GB", temp_dir="data/tmp"):
    """Process one region's observations and append them to the staging DB.

    Intermediate tables live in a per-region scratch DuckDB file; results are
    inserted into `combined_db_path` via ATTACH.

    Returns {"hotspots": int, "wilson_rows": int} on success.
    """
    os.makedirs(temp_dir, exist_ok=True)
    scratch_db_path = os.path.join(temp_dir, f"{region_code}_scratch.duckdb")

    # Clean up any leftover scratch DB from a previous failed run
    if os.path.exists(scratch_db_path):
        os.remove(scratch_db_path)

    con = dk.connect(scratch_db_path)
    configure(con, memory_limit, temp_dir)

    try:
        build_region_tables(con, _source_sql(input_path))
        stats = _insert_into_combined(con, combined_db_path)
    finally:
        con.close()
        if os.path.exists(scratch_db_path):
            os.remove(scratch_db_path)

    return stats


def build_region_tables(con, source_sql: str) -> None:
    """Build `hotspots` and `region_counts` in `con` from an observation source."""

    # Step 1: materialize the region's observations, every locality type.
    # Members of a group checklist (observers birding together, each with
    # their own copy of the checklist) collapse into one checklist id so the
    # outing counts once toward both n and k. Group ids are negated so they
    # can't collide with sampling event ids.
    log.info("  Reading observations...")
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE observations AS
    SELECT
        common_name, country, country_code, state, state_code, county, county_code,
        locality, locality_type, locality_id, latitude, longitude, observation_date,
        CASE WHEN group_id IS NOT NULL THEN -group_id ELSE sampling_id END
            AS checklist_id
    FROM ({source_sql})
    WHERE observation_date IS NOT NULL
    ;
    """)

    build_region_frequency_tables(con)

    # Hotspot tables use hotspot checklists only.
    con.execute("""--sql
    CREATE OR REPLACE TABLE sightings AS
    SELECT
        common_name, country, state, state_code, county, locality,
        locality_id, latitude, longitude, observation_date, checklist_id
    FROM observations
    WHERE locality_type = 'H' AND locality_id IS NOT NULL
    ;
    DROP TABLE observations;
    """)

    # Step 2: drop one-off vagrants - species seen at a hotspot in 2 or fewer
    # distinct years.
    log.info("  Filtering vagrants...")
    con.execute("""--sql
    CREATE OR REPLACE TABLE sightings_filtered AS
    SELECT s.locality_id, s.common_name, s.observation_date, s.checklist_id
    FROM sightings s
    SEMI JOIN (
        SELECT locality_id, common_name
        FROM sightings
        GROUP BY locality_id, common_name
        HAVING COUNT(DISTINCT YEAR(observation_date)) > 2
    ) keep USING (locality_id, common_name)
    ;
    """)

    # Step 3: hotspots lookup table
    log.info("  Building hotspots lookup table...")
    con.execute("""--sql
    CREATE OR REPLACE TABLE hotspots AS
    WITH checklist_totals AS (
        SELECT locality_id, COUNT(DISTINCT checklist_id) AS total_checklists
        FROM sightings_filtered
        GROUP BY locality_id
    )
    SELECT
        s.locality_id,
        ANY_VALUE(s.locality) AS locality,
        AVG(s.latitude)::FLOAT AS latitude,
        AVG(s.longitude)::FLOAT AS longitude,
        ANY_VALUE(s.country) AS country,
        ANY_VALUE(s.county) AS county,
        ANY_VALUE(s.state) AS state,
        ANY_VALUE(s.state_code) AS state_code,
        ANY_VALUE(c.total_checklists) AS total_checklists
    FROM sightings s
    JOIN checklist_totals c USING (locality_id)
    GROUP BY s.locality_id
    ;
    DROP TABLE sightings;
    """)

    # Step 4: rolling 7-day detection counts.
    # Each per-day count is fanned out to the 7 target days whose window it
    # falls in (wrapping across the year boundary) and summed - linear in the
    # input, unlike a self-join on a day range. Output is limited to target
    # days that had at least one checklist themselves.
    log.info("  Calculating rolling detection counts...")
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_counts AS
    WITH daily_checklists AS (
        SELECT locality_id, DAYOFYEAR(observation_date) AS doy,
            COUNT(DISTINCT checklist_id) AS c
        FROM sightings_filtered
        GROUP BY ALL
    ),
    daily_detections AS (
        SELECT locality_id, DAYOFYEAR(observation_date) AS doy, common_name,
            COUNT(DISTINCT checklist_id) AS d
        FROM sightings_filtered
        GROUP BY ALL
    ),
    offsets AS (
        SELECT range AS off
        FROM range(-{ROLLING_HALF_WINDOW}, {ROLLING_HALF_WINDOW + 1})
    ),
    rolling_n AS (
        SELECT c.locality_id,
            ((c.doy - 1 + o.off + {DAYS_IN_YEAR}) % {DAYS_IN_YEAR}) + 1 AS doy,
            SUM(c.c) AS n
        FROM daily_checklists c CROSS JOIN offsets o
        GROUP BY ALL
    ),
    rolling_k AS (
        SELECT d.locality_id,
            ((d.doy - 1 + o.off + {DAYS_IN_YEAR}) % {DAYS_IN_YEAR}) + 1 AS doy,
            d.common_name,
            SUM(d.d) AS k
        FROM daily_detections d CROSS JOIN offsets o
        GROUP BY ALL
    )
    SELECT
        k.locality_id,
        k.doy::USMALLINT AS day_of_year,
        k.common_name,
        k.k::UINTEGER AS k,
        n.n::UINTEGER AS n
    FROM rolling_k k
    JOIN rolling_n n USING (locality_id, doy)
    SEMI JOIN daily_checklists USING (locality_id, doy)
    ;
    DROP TABLE sightings_filtered;
    """)


def build_region_frequency_tables(con) -> None:
    """Build `region_names`, `region_checklists` and `region_detections` in
    `con` from its `observations` table.

    Counts follow eBird's bar charts: n is the number of complete checklists in
    the region and week (all years together), k the number of those reporting
    the species, at any locality type. Unlike the hotspot tables no vagrant
    filter applies: a species seen once in a region keeps its (tiny) frequency.

    Counts are additive across disjoint sets of checklists, so a country
    processed in several pieces (by state or county) yields partial rows that
    finalize_database sums.
    """
    log.info("  Counting region checklists and detections by week...")
    week = ebird_week_sql("observation_date")
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE checklist_detections AS
    SELECT DISTINCT
        checklist_id, {week}::UTINYINT AS week, common_name,
        country_code, state_code, county_code
    FROM observations
    WHERE checklist_id IS NOT NULL
    ;
    """)

    def unpivot(columns: str) -> str:
        return "\nUNION ALL\n".join(
            f"SELECT {code_col} AS region_code, {columns} FROM checklist_detections "
            f"WHERE NULLIF({code_col}, '') IS NOT NULL"
            for _level, code_col, _name, _parent in REGION_LEVELS
        )

    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_checklists AS
    SELECT region_code, week, COUNT(DISTINCT checklist_id)::UINTEGER AS n
    FROM ({unpivot("week, checklist_id")})
    GROUP BY ALL
    ;
    CREATE OR REPLACE TABLE region_detections AS
    SELECT region_code, week, common_name, COUNT(DISTINCT checklist_id)::UINTEGER AS k
    FROM ({unpivot("week, common_name, checklist_id")})
    GROUP BY ALL
    ;
    DROP TABLE checklist_detections;
    """)

    names = "\nUNION ALL\n".join(
        f"SELECT DISTINCT {code_col} AS region_code, '{level}' AS level, "
        f"{name_col} AS name, {parent_col} AS parent_code FROM observations "
        f"WHERE NULLIF({code_col}, '') IS NOT NULL"
        for level, code_col, name_col, parent_col in REGION_LEVELS
    )
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_names AS
    SELECT region_code, ANY_VALUE(level) AS level, ANY_VALUE(name) AS name,
        ANY_VALUE(parent_code) AS parent_code
    FROM ({names})
    GROUP BY region_code
    ;
    """)


def count_rows(con, table: str) -> int:
    """Row count for `table`. COUNT(*) always returns exactly one row."""
    row = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    assert row is not None
    return row[0]


def _insert_into_combined(con, combined_db_path):
    """ATTACH the staging DB and append this region's tables to it."""
    log.info(f"  Inserting into {combined_db_path}...")
    con.execute(f"ATTACH '{combined_db_path}' AS combined")
    con.execute(STAGING_SCHEMA.format(prefix="combined."))

    # One transaction, so a crash can't leave some of a region's tables in
    # staging without the region being recorded as processed.
    con.execute("BEGIN TRANSACTION")
    for table in ("hotspots", "region_counts", "region_names", "region_checklists",
                  "region_detections"):
        con.execute(f"INSERT INTO combined.{table} SELECT * FROM {table}")
    con.execute("COMMIT")
    stats = {
        "hotspots": count_rows(con, "hotspots"),
        "wilson_rows": count_rows(con, "region_counts"),
    }
    con.execute("DETACH combined")
    return stats


def finalize_database(staging_db_path, out_db_path, memory_limit="2GB",
                      temp_dir="data/tmp", dataset_info=None):
    """Write the serving database from accumulated staging data.

    Builds into a fresh file (rather than sorting in place) so the result
    carries no dead blocks from dropped intermediate tables.
    """
    out_db_path = Path(out_db_path)
    if out_db_path.exists():
        out_db_path.unlink()
    os.makedirs(temp_dir, exist_ok=True)

    con = dk.connect(str(out_db_path))
    try:
        configure(con, memory_limit, temp_dir)
        con.execute(f"ATTACH '{staging_db_path}' AS stg (READ_ONLY)")

        log.info("  Assigning hotspot and species ids...")
        # Geographic order: a country/state/county filter then selects a
        # contiguous hotspot_idx range.
        con.execute("""--sql
        CREATE TABLE hotspots AS
        SELECT
            (ROW_NUMBER() OVER (
                ORDER BY country, state, county, latitude, longitude, locality_id
            ))::UINTEGER AS hotspot_idx,
            *
        FROM stg.hotspots;

        CREATE TABLE taxa AS
        SELECT (ROW_NUMBER() OVER (ORDER BY common_name))::USMALLINT AS species_idx,
            common_name
        FROM (SELECT DISTINCT common_name FROM stg.region_counts);
        """)

        log.info("  Writing sorted detection_counts (this may take a while)...")
        con.execute("PRAGMA enable_print_progress_bar;")
        con.execute("""--sql
        CREATE TABLE detection_counts AS
        SELECT r.day_of_year, h.hotspot_idx, t.species_idx, r.k, r.n
        FROM stg.region_counts r
        JOIN hotspots h USING (locality_id)
        JOIN taxa t USING (common_name)
        ORDER BY r.day_of_year, h.hotspot_idx, t.species_idx;
        """)

        staged = count_rows(con, "stg.region_counts")
        written = count_rows(con, "detection_counts")
        if staged != written:
            raise RuntimeError(
                f"detection_counts has {written:,} rows but staging had {staged:,}; "
                "check for duplicate locality_ids in stg.hotspots"
            )

        log.info("  Writing region frequency tables...")
        # Sums, because a country processed in pieces stages partial rows.
        con.execute("""--sql
        CREATE TABLE regions AS
        SELECT region_code, ANY_VALUE(level) AS level, ANY_VALUE(name) AS name,
            ANY_VALUE(parent_code) AS parent_code
        FROM stg.region_names
        GROUP BY region_code
        ORDER BY region_code;

        CREATE TABLE region_checklists AS
        SELECT region_code, week, SUM(n)::UINTEGER AS n
        FROM stg.region_checklists
        GROUP BY ALL
        ORDER BY region_code, week;

        CREATE TABLE region_detections AS
        SELECT region_code, common_name, week, SUM(k)::UINTEGER AS k
        FROM stg.region_detections
        GROUP BY ALL
        ORDER BY region_code, common_name, week;
        """)
        if count_rows(con, "region_checklists") == 0 and written > 0:
            log.warning("  No region frequency rows: the staging DB predates the region "
                        "tables. Re-run the pipeline from a fresh split to build them.")

        con.execute("""--sql
        CREATE TABLE processed_regions AS SELECT * FROM stg.processed_regions;
        CREATE TABLE dataset_info (key VARCHAR PRIMARY KEY, value VARCHAR);
        """)
        info = {"built_at": datetime.now(UTC).isoformat(timespec="seconds")}
        info.update(dataset_info or {})
        con.executemany("INSERT INTO dataset_info VALUES (?, ?)", list(info.items()))

        con.execute("DETACH stg")
        stats = {
            "hotspots": count_rows(con, "hotspots"),
            "taxa": count_rows(con, "taxa"),
            "detection_rows": written,
            "regions": count_rows(con, "processed_regions"),
            "region_frequency_rows": count_rows(con, "region_detections"),
        }
    finally:
        con.close()
    log.info(
        f"Final database: {stats['hotspots']:,} hotspots, {stats['taxa']:,} taxa, "
        f"{stats['detection_rows']:,} detection rows, {stats['regions']} regions, "
        f"{stats['region_frequency_rows']:,} region frequency rows"
    )
    return stats


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    input_path = Path(sys.argv[1])
    out_db = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("data/combined.duckdb")
    staging_db = out_db.with_name(out_db.stem + "_staging.duckdb")
    region_code = input_path.name.split(".")[0]

    staging_db.unlink(missing_ok=True)
    stg = dk.connect(str(staging_db))
    stg.execute(STAGING_SCHEMA.format(prefix=""))
    stg.execute("""CREATE TABLE processed_regions (
        region_code TEXT PRIMARY KEY, processed_at TIMESTAMP,
        hotspot_count BIGINT, wilson_row_count BIGINT)""")
    stg.close()

    log.info(f"Processing {input_path}...")
    stats = run_pipeline(region_code, input_path, str(staging_db))
    stg = dk.connect(str(staging_db))
    stg.execute("INSERT INTO processed_regions VALUES (?, current_timestamp, ?, ?)",
                [region_code, stats["hotspots"], stats["wilson_rows"]])
    stg.close()
    finalize_database(staging_db, out_db)
    staging_db.unlink()
    print(f"\nDone: {out_db}. Run fetch_taxonomy.py to add the species table.")
