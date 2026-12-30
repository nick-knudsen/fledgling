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

import regions as regions_stage
from hotspot_optimizer import window_count_columns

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
        TRY_CAST(REGEXP_EXTRACT("GROUP IDENTIFIER", '(\\d+)$') AS BIGINT) AS group_id,
        TRY_CAST(REGEXP_EXTRACT("OBSERVER ID", '(\\d+)$') AS BIGINT) AS observer_id,
        NULLIF("EXOTIC CODE", '') AS exotic_code,
        NULLIF("PROTOCOL NAME", '') AS protocol,
        TRY_CAST("TIME OBSERVATIONS STARTED" AS TIME) AS start_time,
        TRY_CAST("DURATION MINUTES" AS FLOAT) AS duration_minutes,
        TRY_CAST("EFFORT DISTANCE KM" AS FLOAT) AS distance_km,
        TRY_CAST("NUMBER OBSERVERS" AS FLOAT) AS number_observers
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


def sampling_source_sql(path: str | Path) -> str:
    """SELECT over eBird's sampling event file (one row per checklist, plain or
    .gz): the checklist columns hotspot_checklists needs, complete or not, of
    the KEPT_PROTOCOLS only. Read like the EBD: all VARCHAR, cast explicitly."""
    return f"""
    SELECT
        "LOCALITY TYPE" AS locality_type,
        TRY_CAST(REGEXP_EXTRACT("LOCALITY ID", '(\\d+)$') AS BIGINT) AS locality_id,
        TRY_CAST("OBSERVATION DATE" AS DATE) AS observation_date,
        TRY_CAST(REGEXP_EXTRACT("SAMPLING EVENT IDENTIFIER", '(\\d+)$') AS BIGINT)
            AS sampling_id,
        TRY_CAST(REGEXP_EXTRACT("GROUP IDENTIFIER", '(\\d+)$') AS BIGINT) AS group_id,
        NULLIF("PROTOCOL NAME", '') AS protocol,
        TRY_CAST("TIME OBSERVATIONS STARTED" AS TIME) AS start_time,
        TRY_CAST("DURATION MINUTES" AS FLOAT) AS duration_minutes,
        TRY_CAST("EFFORT DISTANCE KM" AS FLOAT) AS distance_km,
        TRY_CAST("NUMBER OBSERVERS" AS FLOAT) AS number_observers,
        COALESCE(TRY_CAST("ALL SPECIES REPORTED" AS BOOLEAN), false) AS complete
    FROM read_csv('{path}',
        delim='\\t', quote='', escape='', header=true,
        all_varchar=true, ignore_errors=true)
    WHERE true {protocol_filter('"PROTOCOL NAME"')}
    """


def hotspot_checklists_sql(sampling_sql: str, synthetic_members_sql: str | None = None) -> str:
    """One row per hotspot checklist with its effort (start time, duration,
    distance, protocol, party size, complete or not), for the hotspot insight
    histograms, from the sampling event file rather than the observations, so
    incomplete checklists are in (Nick, Dec 30). Raw rows rather than binned
    counts, so the bins can be chosen later without rebuilding.

    Personal-location checklists count where the synthetic hotspot stage folded
    their location into a hotspot. A group checklist counts once, with its first
    member's effort. Stationary checklists leave distance blank in eBird; they
    count as 0 km, so the distance histograms include them (Nick, Dec 29)."""
    return f"""
    WITH located AS (
        SELECT
            CASE WHEN s.locality_type = 'H' THEN s.locality_id
                 ELSE m.target_locality_id END AS locality_id,
            CASE WHEN s.group_id IS NOT NULL THEN -s.group_id ELSE s.sampling_id END
                AS checklist_id,
            s.*
        FROM ({sampling_sql}) s
        LEFT JOIN ({synthetic_members_sql or EMPTY_SYNTHETIC_MEMBERS_SQL}) m
            ON (CASE WHEN s.locality_type <> 'H' THEN s.locality_id END)
                = m.member_locality_id
        WHERE s.observation_date IS NOT NULL AND s.sampling_id IS NOT NULL
    ),
    effort AS (
        SELECT locality_id, checklist_id,
            ARG_MIN({{
                'observation_date': observation_date, 'start_time': start_time,
                'duration_minutes': duration_minutes, 'distance_km': distance_km,
                'protocol': protocol, 'number_observers': number_observers,
                'complete': complete
            }}, sampling_id) AS e
        FROM located
        WHERE locality_id IS NOT NULL
        GROUP BY locality_id, checklist_id
    )
    SELECT
        locality_id,
        e.observation_date AS observation_date,
        (HOUR(e.start_time) * 60 + MINUTE(e.start_time))::USMALLINT AS start_minute,
        LEAST(e.duration_minutes, 65535)::USMALLINT AS duration_minutes,
        (CASE WHEN e.protocol = 'Stationary' THEN COALESCE(e.distance_km, 0)
              ELSE e.distance_km END)::FLOAT AS distance_km,
        e.protocol AS protocol,
        LEAST(e.number_observers, 255)::UTINYINT AS number_observers,
        e.complete AS complete
    FROM effort
    """


def build_effort_stage(staging_db_path: str | Path, sampling_path: str | Path,
                       synthetic_members_path: str | Path | None = None,
                       memory_limit: str = "2GB", temp_dir: str = "data/tmp") -> int:
    """(Re)fill staging's hotspot_checklists from the sampling event file. It reads
    no observations, so it runs once for the whole build, after the regions.
    Returns the number of rows."""
    log.info(f"Hotspot checklist effort from {Path(sampling_path).name}...")
    os.makedirs(temp_dir, exist_ok=True)
    con = dk.connect(str(staging_db_path))
    try:
        configure(con, memory_limit, temp_dir)
        members_sql = (f"SELECT * FROM read_parquet('{synthetic_members_path}')"
                       if synthetic_members_path else None)
        # Replaced whole, so a staging DB from before the complete column still works.
        con.execute("BEGIN TRANSACTION")
        con.execute(f"CREATE OR REPLACE TABLE hotspot_checklists AS "
                    f"{hotspot_checklists_sql(sampling_source_sql(sampling_path), members_sql)}")
        rows = count_rows(con, "hotspot_checklists")
        # Marks the stage done, so a re-run after a failed finalize skips it.
        con.execute("CREATE OR REPLACE TABLE effort_stage AS "
                    "SELECT ? AS sampling_file, ? AS rows, current_timestamp AS built_at",
                    [Path(sampling_path).name, rows])
        con.execute("COMMIT")
    finally:
        con.close()
    log.info(f"  {rows:,} hotspot checklists, incomplete ones included")
    return rows


def effort_stage_done(staging_db_path: str | Path, sampling_path: str | Path) -> bool:
    """Whether staging's hotspot_checklists was already built from this sampling file."""
    if not os.path.exists(staging_db_path):
        return False
    con = dk.connect(str(staging_db_path), read_only=True)
    try:
        tables = {r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables").fetchall()}
        if "effort_stage" not in tables:
            return False
        row = con.execute("SELECT sampling_file FROM effort_stage").fetchone()
        return row is not None and row[0] == Path(sampling_path).name
    finally:
        con.close()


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
        total_checklists BIGINT,
        synthetic BOOLEAN,
        first_year SMALLINT,
        last_year SMALLINT
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_counts (
        locality_id BIGINT,
        day_of_year USMALLINT,
        common_name VARCHAR,
        k UINTEGER,
        n UINTEGER,
        k_10y UINTEGER,
        n_10y UINTEGER,
        k_5y UINTEGER,
        n_5y UINTEGER
    );
    CREATE TABLE IF NOT EXISTS {prefix}hotspot_checklists (
        locality_id BIGINT,
        observation_date DATE,
        start_minute USMALLINT,
        duration_minutes USMALLINT,
        distance_km FLOAT,
        protocol VARCHAR,
        number_observers UTINYINT,
        complete BOOLEAN
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_names (
        region_code VARCHAR,
        level VARCHAR,
        name VARCHAR,
        parent_code VARCHAR,
        first_year SMALLINT,
        last_year SMALLINT
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_checklists (
        region_code VARCHAR,
        window_years UTINYINT,
        week UTINYINT,
        n UINTEGER
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_detections (
        region_code VARCHAR,
        window_years UTINYINT,
        week UTINYINT,
        common_name VARCHAR,
        k UINTEGER
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_years (
        region_code VARCHAR,
        window_years UTINYINT,
        year_mask UBIGINT
    );
    CREATE TABLE IF NOT EXISTS {prefix}region_species_years (
        region_code VARCHAR,
        window_years UTINYINT,
        common_name VARCHAR,
        year_mask UBIGINT
    );
"""

# Columns the observation source must have. A world split written before the
# region tables existed lacks these (it only held hotspot rows).
REQUIRED_SOURCE_COLUMNS = (
    "locality_type", "observer_id", "exotic_code", "protocol", "start_time",
    "duration_minutes", "distance_km", "number_observers",
)

# Every count table is built for all years (window_years = 0) and for the last
# 10 and last 5 years, so the app can offer "recent data only" without summing
# per-period rows on every query. The region tables keep one row per window
# (window_years); detection_counts keeps one row per hotspot, day and species,
# with a (k, n) pair of columns per window (see window_count_columns), which
# stores the shared keys once. A window
# covers the latest year in the data (the EBD release's year) and the years
# before it: with data through 2026, the 5-year window is 2022-2026.
RECENT_WINDOWS = (10, 5)
ALL_YEARS = 0


EXOTIC_CODES = ("N", "P", "X")  # naturalized, provisional, escapee

# Hotspot names that say access is restricted ("Smith Farm (restricted
# access)"), matched case-insensitively. Flagged, not dropped.
RESTRICTED_ACCESS_PATTERNS = (
    r"\b(restricted|limited|private|no public|controlled)[\s-]+access\b",
    r"\baccess[\s-]+(restricted|limited|by permission|by appointment|only with)",
    r"\b(by|with)[\s-]+permission\b",
    r"\bpermission[\s-]+(only|required|needed)\b",
    r"\bpermit[\s-]+(only|required|needed)\b",
    r"\bprivate[\s-]+(property|land|road|residence)\b",
    r"\bclosed[\s-]+to[\s-]+(the[\s-]+)?public\b",
    r"\bno[\s-]+(public[\s-]+)?(access|entry|trespassing)\b",
    r"\bnot[\s-]+open[\s-]+to[\s-]+(the[\s-]+)?public\b",
    r"\bresidents[\s-]+only\b",
)
# eBird's stakeout hotspots, made for one rare bird: "stakeout Snowy Owl, ...".
STAKEOUT_PATTERNS = (r"\bstake[\s-]?out\b",)
# eBird's catch-all hotspots for a whole park or town, which ask birders to use
# a more specific one: "Mount Mansfield--general area (please use more specific
# hotspots)". English only until the name EDA (scripts/hotspot_access_names_eda.py)
# shows what other languages say.
GENERAL_AREA_PATTERNS = (
    r"\bgeneral[\s-]+area\b",
    r"\buse[\s-]+(a[\s-]+)?more[\s-]+specific\b",
)


def name_matches_sql(column: str, patterns: tuple[str, ...]) -> str:
    """SQL that is true when `column` matches any of the regex patterns."""
    joined = "|".join(f"({p})" for p in patterns).replace("'", "''")
    return f"COALESCE(REGEXP_MATCHES({column}, '{joined}', 'i'), false)"


# Checklist protocols kept (Nick, Dec 30): the standard Traveling and
# Stationary counts, plus pelagic and nocturnal flight call counts, as eBird's
# data names them. Incidental, Historical, Area and the project protocols are
# dropped from every table, along with incomplete checklists (_EBD_FILTER).
KEPT_PROTOCOLS = ("Traveling", "Stationary", "eBird Pelagic Protocol",
                  "Nocturnal Flight Call Count")


def protocol_filter(column: str = "protocol") -> str:
    """An `AND ...` clause keeping only checklists with a KEPT_PROTOCOLS protocol."""
    names = ", ".join(f"'{p}'" for p in KEPT_PROTOCOLS)
    return f"AND {column} IN ({names})"


def exotic_filter(exclude: tuple[str, ...] | list[str]) -> str:
    """An `AND ...` clause dropping observations with these eBird exotic codes.
    Native observations (no code) always pass."""
    bad = [c for c in exclude if c not in EXOTIC_CODES]
    if bad:
        raise ValueError(f"Unknown exotic codes {bad}; expected some of {EXOTIC_CODES}")
    if not exclude:
        return ""
    codes = ", ".join(f"'{c}'" for c in exclude)
    return f"AND (exotic_code IS NULL OR exotic_code NOT IN ({codes}))"


def windows_sql(latest_year: int) -> str:
    """A (window_years, first_year) relation: one row per window."""
    rows = ", ".join([f"({ALL_YEARS}, 0)"] + [f"({w}, {latest_year - w + 1})"
                                              for w in RECENT_WINDOWS])
    return f"(SELECT * FROM (VALUES {rows}) t(window_years, first_year))"


# Synthetic hotspot mapping rows (see synthetic_hotspots.py): personal
# locations to fold into a hotspot, real or synthetic. An empty relation of the
# same shape when there is no mapping.
EMPTY_SYNTHETIC_MEMBERS_SQL = """
    SELECT NULL::BIGINT AS member_locality_id, NULL::BIGINT AS target_locality_id,
        NULL::VARCHAR AS target_locality, NULL::FLOAT AS target_latitude,
        NULL::FLOAT AS target_longitude, NULL::BOOLEAN AS synthetic
    WHERE false
"""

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
                 memory_limit="2GB", temp_dir="data/tmp", latest_year=None,
                 synthetic_members_path=None, exclude_exotic=()):
    """Process one region's observations and append them to the staging DB.

    Intermediate tables live in a per-region scratch DuckDB file; results are
    inserted into `combined_db_path` via ATTACH. latest_year anchors the recent
    windows (default: the latest year in this region's data, which is only
    right for a single-region build). synthetic_members_path is a Parquet file
    from synthetic_hotspots.py mapping personal locations to hotspots.
    exclude_exotic lists eBird exotic codes whose observations are dropped
    (X escapee, P provisional, N naturalized).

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
        members_sql = (f"SELECT * FROM read_parquet('{synthetic_members_path}')"
                       if synthetic_members_path else None)
        build_region_tables(con, _source_sql(input_path), latest_year, members_sql,
                            exclude_exotic)
        stats = _insert_into_combined(con, combined_db_path)
    finally:
        con.close()
        if os.path.exists(scratch_db_path):
            os.remove(scratch_db_path)

    return stats


def sightings_sql(synthetic_members_sql: str | None = None) -> str:
    """Hotspot observations from the `observations` table, with personal-location
    rows folded into their synthetic (or merged) hotspot."""
    return f"""
    SELECT
        o.common_name, o.country, o.state, o.state_code, o.county,
        COALESCE(m.target_locality, o.locality) AS locality,
        COALESCE(m.target_locality_id, o.locality_id) AS locality_id,
        COALESCE(m.target_latitude, o.latitude) AS latitude,
        COALESCE(m.target_longitude, o.longitude) AS longitude,
        o.observation_date, o.checklist_id,
        COALESCE(m.synthetic, false) AS synthetic, o.sampling_id,
        o.protocol, o.start_time, o.duration_minutes, o.distance_km, o.number_observers
    FROM observations o
    LEFT JOIN ({synthetic_members_sql or EMPTY_SYNTHETIC_MEMBERS_SQL}) m
        -- One equality, so DuckDB plans a hash join. A second condition here
        -- (locality_type <> 'H' AND ...) made it a nested loop join over every
        -- observation and member: most of each county's time in the Vermont run.
        ON (CASE WHEN o.locality_type <> 'H' THEN o.locality_id END) = m.member_locality_id
    WHERE o.locality_id IS NOT NULL
        AND (o.locality_type = 'H' OR m.target_locality_id IS NOT NULL)
    """


def build_region_tables(con, source_sql: str, latest_year: int | None = None,
                        synthetic_members_sql: str | None = None,
                        exclude_exotic: tuple[str, ...] | list[str] = ()) -> None:
    """Build `hotspots`, `region_counts` and the region frequency tables in
    `con` from an observation source."""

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
            AS checklist_id,
        sampling_id, protocol, start_time, duration_minutes, distance_km, number_observers
    FROM ({source_sql})
    WHERE observation_date IS NOT NULL {protocol_filter()} {exotic_filter(exclude_exotic)}
    ;
    """)
    if latest_year is None:
        row = con.execute("SELECT MAX(YEAR(observation_date)) FROM observations").fetchone()
        latest_year = row[0] if row and row[0] is not None else 0
    windows = windows_sql(latest_year)

    build_region_frequency_tables(con, windows, latest_year)

    log.info("  Folding personal locations into hotspots...")
    # Hotspot tables use hotspot checklists, plus personal-location checklists
    # that the synthetic hotspot stage folded into a hotspot: a synthetic one
    # (a cluster of personal locations), or a real one nearby (a merge). Such
    # rows take their target's id, name and position.
    con.execute(f"CREATE OR REPLACE TABLE sightings AS {sightings_sql(synthetic_members_sql)}")
    con.execute("DROP TABLE observations")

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
        ANY_VALUE(c.total_checklists) AS total_checklists,
        BOOL_OR(s.synthetic) AS synthetic,
        MIN(YEAR(s.observation_date))::SMALLINT AS first_year,
        MAX(YEAR(s.observation_date))::SMALLINT AS last_year
    FROM sightings s
    JOIN checklist_totals c USING (locality_id)
    GROUP BY s.locality_id
    ;
    DROP TABLE sightings;
    """)

    # Step 4: rolling 7-day detection counts, for all years and each recent
    # window. Each per-day count is fanned out to the 7 target days whose
    # window it falls in (wrapping across the year boundary) and summed -
    # linear in the input, unlike a self-join on a day range. Output is limited
    # to target days that had at least one checklist themselves (in that
    # window). The vagrant filter above looks at all years, so a species
    # doesn't vanish from a recent window just for being rarer there.
    log.info("  Calculating rolling detection counts...")
    window_pairs = ",\n        ".join(
        f"COALESCE(MAX(k) FILTER (window_years = {w}), 0)::UINTEGER AS {k_col}, "
        f"COALESCE(MAX(n) FILTER (window_years = {w}), 0)::UINTEGER AS {n_col}"
        for w in (ALL_YEARS, *RECENT_WINDOWS)
        for k_col, n_col in [window_count_columns(w)])
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE sightings_windowed AS
    SELECT s.locality_id, w.window_years, DAYOFYEAR(s.observation_date) AS doy,
        s.common_name, s.checklist_id
    FROM sightings_filtered s
    JOIN {windows} w ON YEAR(s.observation_date) >= w.first_year
    ;
    DROP TABLE sightings_filtered;

    CREATE OR REPLACE TABLE region_counts AS
    WITH daily_checklists AS (
        SELECT locality_id, window_years, doy, COUNT(DISTINCT checklist_id) AS c
        FROM sightings_windowed
        GROUP BY ALL
    ),
    daily_detections AS (
        SELECT locality_id, window_years, doy, common_name,
            COUNT(DISTINCT checklist_id) AS d
        FROM sightings_windowed
        GROUP BY ALL
    ),
    offsets AS (
        SELECT range AS off
        FROM range(-{ROLLING_HALF_WINDOW}, {ROLLING_HALF_WINDOW + 1})
    ),
    rolling_n AS (
        SELECT c.locality_id, c.window_years,
            ((c.doy - 1 + o.off + {DAYS_IN_YEAR}) % {DAYS_IN_YEAR}) + 1 AS doy,
            SUM(c.c) AS n
        FROM daily_checklists c CROSS JOIN offsets o
        GROUP BY ALL
    ),
    rolling_k AS (
        SELECT d.locality_id, d.window_years,
            ((d.doy - 1 + o.off + {DAYS_IN_YEAR}) % {DAYS_IN_YEAR}) + 1 AS doy,
            d.common_name,
            SUM(d.d) AS k
        FROM daily_detections d CROSS JOIN offsets o
        GROUP BY ALL
    ),
    by_window AS (
        SELECT k.locality_id, k.window_years, k.doy, k.common_name, k.k, n.n
        FROM rolling_k k
        JOIN rolling_n n USING (locality_id, window_years, doy)
        SEMI JOIN daily_checklists USING (locality_id, window_years, doy)
    )
    -- One row per hotspot, day and species with a (k, n) pair per window.
    -- Every recent window's rows are also all-years rows (its checklists are a
    -- subset), so the all-years pair is never missing; a recent pair is 0 where
    -- that window has no row.
    SELECT
        locality_id,
        doy::USMALLINT AS day_of_year,
        common_name,
        {window_pairs}
    FROM by_window
    GROUP BY locality_id, doy, common_name
    ;
    DROP TABLE sightings_windowed;
    """)


# Years present are kept as a bit mask: bit i is set when there's data in
# year latest_year - i. 64 bits cover every recent window exactly; the
# all-years window counts only the latest 64 years.
YEAR_MASK_BITS = 64


def year_mask_sql(year: str, latest_year: int) -> str:
    """The one-bit mask for `year`, 0 for a year outside the mask."""
    offset = f"({latest_year} - {year})"
    return (f"CASE WHEN {offset} BETWEEN 0 AND {YEAR_MASK_BITS - 1} "
            f"THEN (1::UBIGINT << {offset}) ELSE 0::UBIGINT END")


def build_region_frequency_tables(con, windows: str, latest_year: int = 0) -> None:
    """Build `region_names`, `region_checklists`, `region_detections`,
    `region_years` and `region_species_years` in `con` from its `observations`
    table, for each window in `windows` (see windows_sql).

    Counts follow eBird's bar charts: n is the number of complete checklists in
    the region and week (all years together), k the number of those reporting
    the species, at any locality type. Unlike the hotspot tables no vagrant
    filter applies: a species seen once in a region keeps its (tiny) frequency.

    Counts are additive across disjoint sets of checklists, so a country
    processed in several pieces (by state or county) yields partial rows that
    finalize_database sums. Year masks (which years had any checklist, and
    which reported the species) combine the same way with a bitwise OR; they
    back the years-present count used to tell regulars from vagrants.
    """
    log.info("  Counting region checklists and detections by week...")
    # Aggregate once per county, year, week and species. A checklist has one
    # date and one county, so these counts add up exactly to any window and
    # region level, and the steps below work on a few rows per species and
    # week instead of one row per checklist and species for every window and
    # level (far slower for busy counties).
    week = ebird_week_sql("observation_date")
    codes = "country_code, state_code, county_code"
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE county_year_detections AS
    SELECT {codes}, YEAR(observation_date) AS year, {week}::UTINYINT AS week, common_name,
        COUNT(DISTINCT checklist_id)::UINTEGER AS k
    FROM observations
    WHERE checklist_id IS NOT NULL
    GROUP BY ALL
    ;
    CREATE OR REPLACE TABLE county_year_checklists AS
    SELECT {codes}, YEAR(observation_date) AS year, {week}::UTINYINT AS week,
        COUNT(DISTINCT checklist_id)::UINTEGER AS n
    FROM observations
    WHERE checklist_id IS NOT NULL
    GROUP BY ALL
    ;
    """)

    def by_region(table: str, columns: str, aggregate: str) -> str:
        """`aggregate` of `table` per region, window and `columns`, all levels."""
        return "\nUNION ALL\n".join(
            f"SELECT {code_col} AS region_code, w.window_years::UTINYINT AS window_years, "
            f"{columns}, {aggregate} FROM {table} JOIN {windows} w ON year >= w.first_year "
            f"WHERE NULLIF({code_col}, '') IS NOT NULL GROUP BY ALL"
            for _level, code_col, _name, _parent in REGION_LEVELS
        )

    mask = year_mask_sql("year", latest_year)
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_checklists AS
    {by_region("county_year_checklists", "week", "SUM(n)::UINTEGER AS n")}
    ;
    CREATE OR REPLACE TABLE region_detections AS
    {by_region("county_year_detections", "week, common_name", "SUM(k)::UINTEGER AS k")}
    ;
    CREATE OR REPLACE TABLE region_years AS
    SELECT region_code, window_years, year_mask FROM (
        {by_region("county_year_checklists", "1 AS one", f"BIT_OR({mask}) AS year_mask")}
    )
    ;
    CREATE OR REPLACE TABLE region_species_years AS
    {by_region("county_year_detections", "common_name", f"BIT_OR({mask}) AS year_mask")}
    ;
    DROP TABLE county_year_detections;
    DROP TABLE county_year_checklists;
    """)

    names = "\nUNION ALL\n".join(
        f"SELECT {code_col} AS region_code, '{level}' AS level, "
        f"ANY_VALUE({name_col}) AS name, ANY_VALUE({parent_col}) AS parent_code, "
        f"MIN(YEAR(observation_date)) AS first_year, MAX(YEAR(observation_date)) AS last_year "
        f"FROM observations WHERE NULLIF({code_col}, '') IS NOT NULL GROUP BY 1"
        for level, code_col, name_col, parent_col in REGION_LEVELS
    )
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_names AS
    SELECT region_code, ANY_VALUE(level) AS level, ANY_VALUE(name) AS name,
        ANY_VALUE(parent_code) AS parent_code,
        MIN(first_year)::SMALLINT AS first_year, MAX(last_year)::SMALLINT AS last_year
    FROM ({names})
    GROUP BY region_code
    ;
    """)


def apply_hotspot_flags(con) -> None:
    """(Re)compute the hotspots table's name-based flags: restricted_access,
    stakeout and general_area. The hotspot stage of the pipeline: it reads only the small
    hotspots table, so new patterns apply in seconds with
    `ebird_pipeline.py --hotspots-only`, without reprocessing observations."""
    columns = {r[0] for r in con.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'hotspots'"
    ).fetchall()}
    for column in ("restricted_access", "stakeout", "general_area"):
        if column not in columns:
            con.execute(f"ALTER TABLE hotspots ADD COLUMN {column} BOOLEAN")
    con.execute(f"""
        UPDATE hotspots SET
            restricted_access = {name_matches_sql("locality", RESTRICTED_ACCESS_PATTERNS)},
            stakeout = {name_matches_sql("locality", STAKEOUT_PATTERNS)},
            general_area = {name_matches_sql("locality", GENERAL_AREA_PATTERNS)}
    """)


def assign_missing_counties(con, neighbours: int = 5, max_km: float = 50.0) -> dict[str, int]:
    """Fill in the county of hotspots eBird leaves without one (mostly large
    hotspots that straddle counties) from the nearest hotspots in the same
    state that have one: a vote of the `neighbours` nearest within `max_km`,
    ties going to the closest. Such rows get county_inferred = true. Hotspots
    with no neighbour that close (far offshore, say) keep no county.

    Part of the hotspot stage, so it reruns with `--hotspots-only`; a rerun
    first clears what an earlier run inferred."""
    con.execute("ALTER TABLE hotspots ADD COLUMN IF NOT EXISTS county_inferred BOOLEAN")
    con.execute("UPDATE hotspots SET county = NULL WHERE county_inferred")
    con.execute("UPDATE hotspots SET county_inferred = false")
    con.execute(f"""
        WITH missing AS (
            SELECT hotspot_idx, latitude, longitude, state_code FROM hotspots
            WHERE NULLIF(county, '') IS NULL
        ),
        known AS (
            SELECT latitude, longitude, state_code, county FROM hotspots
            WHERE NULLIF(county, '') IS NOT NULL
        ),
        pairs AS (
            SELECT m.hotspot_idx, k.county,
                2 * 6371.0088 * ASIN(SQRT(
                    POWER(SIN(RADIANS(k.latitude - m.latitude) / 2), 2)
                    + COS(RADIANS(m.latitude)) * COS(RADIANS(k.latitude))
                      * POWER(SIN(RADIANS(k.longitude - m.longitude) / 2), 2))) AS km
            FROM missing m JOIN known k
                ON k.state_code = m.state_code
                AND ABS(k.latitude - m.latitude) < {max_km / 111:.4f}
                AND ABS(k.longitude - m.longitude) < {max_km / 111 * 3:.4f}
        ),
        nearest AS (
            SELECT * FROM pairs WHERE km <= {max_km}
            QUALIFY ROW_NUMBER() OVER (PARTITION BY hotspot_idx ORDER BY km) <= {neighbours}
        ),
        votes AS (
            SELECT hotspot_idx, county, COUNT(*) AS n, MIN(km) AS closest
            FROM nearest GROUP BY ALL
        ),
        best AS (
            SELECT hotspot_idx, ARG_MAX(county, n * 1000000 - closest) AS county
            FROM votes GROUP BY hotspot_idx
        )
        UPDATE hotspots SET county = best.county, county_inferred = true
        FROM best WHERE hotspots.hotspot_idx = best.hotspot_idx
    """)
    row = con.execute("""
        SELECT COUNT(*) FILTER (WHERE county_inferred),
            COUNT(*) FILTER (WHERE NULLIF(county, '') IS NULL) FROM hotspots
    """).fetchone() or (0, 0)
    stats = {"assigned": row[0], "still_missing": row[1]}
    log.info(f"  Hotspots without a county: {stats['assigned']:,} assigned from nearby "
             f"hotspots, {stats['still_missing']:,} left without one")
    return stats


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
    for table in ("hotspots", "region_counts", "region_names",
                  "region_checklists", "region_detections", "region_years",
                  "region_species_years"):
        con.execute(f"INSERT INTO combined.{table} BY NAME SELECT * FROM {table}")
    con.execute("COMMIT")
    stats = {
        "hotspots": count_rows(con, "hotspots"),
        "wilson_rows": count_rows(con, "region_counts"),
    }
    con.execute("DETACH combined")
    return stats


def finalize_database(staging_db_path, out_db_path, memory_limit="2GB",
                      temp_dir="data/tmp", dataset_info=None, subnational1_csv=None):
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

        apply_hotspot_flags(con)
        assign_missing_counties(con)

        log.info("  Writing sorted detection_counts (this may take a while)...")
        con.execute("PRAGMA enable_print_progress_bar;")
        con.execute("""--sql
        CREATE TABLE detection_counts AS
        SELECT r.day_of_year, h.hotspot_idx, t.species_idx,
            r.* EXCLUDE (locality_id, day_of_year, common_name)
        FROM stg.region_counts r
        JOIN hotspots h USING (locality_id)
        JOIN taxa t USING (common_name)
        ORDER BY r.day_of_year, h.hotspot_idx, t.species_idx;
        """)

        con.execute("""--sql
        CREATE TABLE hotspot_checklists AS
        SELECT h.hotspot_idx, c.* EXCLUDE (locality_id)
        FROM stg.hotspot_checklists c
        JOIN hotspots h USING (locality_id)
        ORDER BY h.hotspot_idx, c.observation_date;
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
            ANY_VALUE(parent_code) AS parent_code,
            MIN(first_year)::SMALLINT AS first_year, MAX(last_year)::SMALLINT AS last_year
        FROM stg.region_names
        GROUP BY region_code
        ORDER BY region_code;

        CREATE TABLE region_checklists AS
        SELECT region_code, window_years, week, SUM(n)::UINTEGER AS n
        FROM stg.region_checklists
        GROUP BY ALL
        ORDER BY region_code, window_years, week;

        CREATE TABLE region_detections AS
        SELECT region_code, window_years, common_name, week, SUM(k)::UINTEGER AS k
        FROM stg.region_detections
        GROUP BY ALL
        ORDER BY region_code, window_years, common_name, week;

        CREATE TABLE region_years AS
        SELECT region_code, window_years, BIT_OR(year_mask) AS year_mask,
            BIT_COUNT(BIT_OR(year_mask))::UTINYINT AS years_with_data
        FROM stg.region_years
        GROUP BY ALL
        ORDER BY region_code, window_years;

        CREATE TABLE region_species_years AS
        SELECT region_code, window_years, common_name, BIT_OR(year_mask) AS year_mask,
            BIT_COUNT(BIT_OR(year_mask))::UTINYINT AS years_present
        FROM stg.region_species_years
        GROUP BY ALL
        ORDER BY region_code, window_years, common_name;
        """)
        # Names for every region, our own major regions, and their sums.
        regions_stage.build_regions(con, subnational1_csv)
        if count_rows(con, "region_checklists") == 0 and written > 0:
            log.warning("  No region frequency rows. If the staging DB predates the region "
                        "tables, re-run the pipeline from a fresh split to build them.")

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
        f"{stats['detection_rows']:,} detection rows, "
        f"{stats['regions']} pieces processed (counties or larger), "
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
