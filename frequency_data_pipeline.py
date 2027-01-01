"""Turn eBird Basic Dataset observations into per-hotspot detection counts.

Two stages:

1. run_pipeline() processes one region's observations into *staging*: a
   database with a `hotspots` table and `region_names` (the name and parent of
   every country, state and county in the data), and beside it a Parquet file of
   rolling 7-day detection counts (k = checklists detecting the species, n =
   checklists) keyed by (locality_id, day_of_year, common_name).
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
import shutil
import sys
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

import duckdb as dk

import regions as regions_stage
from hotspot_optimizer import window_count_columns

log = logging.getLogger("ebird_pipeline")

# Held while the staging database is open: regions run side by side in threads,
# and DuckDB refuses to open one file twice in a process.
STAGING_LOCK = threading.Lock()

ROLLING_HALF_WINDOW = 3  # days either side of the target day: a 7-day window
DAYS_IN_YEAR = 366  # DAYOFYEAR() ranges 1..366; the window wraps modulo this

# Observation-level filters, applied while reading the raw EBD. Only complete
# checklists, countable taxa, and non-zero counts are useful. Personal
# locations are kept for synthetic hotspots; the hotspot tables drop the ones
# no synthetic hotspot takes in build_region_tables.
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
        NULLIF("PROTOCOL NAME", '') AS protocol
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
        synthetic BOOLEAN
    );
    CREATE TABLE IF NOT EXISTS {prefix}count_files (file VARCHAR);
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
        parent_code VARCHAR
    );
"""


def staged_counts_dir(staging_db_path) -> Path:
    """Where the regions' region_counts go, one Parquet file each; the staging
    database's count_files lists the finished ones. In the staging database
    itself, every region took longer to add than the last: a small one went from
    0.3 s to 1.1 s over the December 2026 world build (948M rows)."""
    path = Path(staging_db_path)
    return path.with_name(path.stem + "_counts")


def remove_staging(staging_db_path) -> None:
    """Delete a staging database and its count files."""
    Path(staging_db_path).unlink(missing_ok=True)
    shutil.rmtree(staged_counts_dir(staging_db_path), ignore_errors=True)


# Columns the observation source must have. A world split written before the
# region tables existed lacks these (it only held hotspot rows).
REQUIRED_SOURCE_COLUMNS = (
    "locality_type", "observer_id", "exotic_code", "protocol",
)

# Every count table is built for all years (window_years = 0) and for the last
# 10 and last 5 years, so the app can offer "recent data only" without summing
# per-period rows on every query. detection_counts keeps one row per hotspot, day and species,
# with a (k, n) pair of columns per window (see window_count_columns), which
# stores the shared keys once. A window
# covers the latest year in the data (the EBD release's year) and the years
# before it: with data through 2026, the 5-year window is 2022-2026.
RECENT_WINDOWS = (10, 5)
ALL_YEARS = 0


EXOTIC_CODES = ("N", "P", "X")  # naturalized, provisional, escapee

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


# Synthetic hotspot mapping rows (see synthetic_hotspots.py): personal
# locations to fold into a hotspot, real or synthetic. An empty relation of the
# same shape when there is no mapping.
EMPTY_SYNTHETIC_MEMBERS_SQL = """
    SELECT NULL::BIGINT AS member_locality_id, NULL::BIGINT AS target_locality_id,
        NULL::VARCHAR AS target_locality, NULL::FLOAT AS target_latitude,
        NULL::FLOAT AS target_longitude, NULL::BOOLEAN AS synthetic
    WHERE false
"""

# Region levels, named as eBird names them, with the columns that hold each
# level's code, its display name and its parent's code.
REGION_LEVELS = (
    ("country", "country_code", "country", "NULL"),
    ("subnational1", "state_code", "state", "country_code"),
    ("subnational2", "county_code", "county", "state_code"),
)


def run_pipeline(region_code, input_path, combined_db_path,
                 memory_limit="2GB", temp_dir="data/tmp", latest_year=None,
                 synthetic_members_path=None, exclude_exotic=(), threads=None, where=None):
    """Process one region's observations and append them to the staging DB.

    Intermediate tables live in an in-memory scratch DuckDB, which spills to
    temp_dir past memory_limit; results are inserted into `combined_db_path`
    via ATTACH. latest_year anchors the recent
    windows (default: the latest year in this region's data, which is only
    right for a single-region build). synthetic_members_path is a Parquet file
    from synthetic_hotspots.py mapping personal locations to hotspots.
    exclude_exotic lists eBird exotic codes whose observations are dropped
    (X escapee, P provisional, N naturalized). threads limits DuckDB's (default:
    one per core). where is a SQL condition picking the rows of input_path that
    belong to the region (default: all).

    Returns {"hotspots": int, "wilson_rows": int} on success.
    """
    os.makedirs(temp_dir, exist_ok=True)
    # A scratch DB file left by a failed run of an older version.
    old_scratch_path = os.path.join(temp_dir, f"{region_code}_scratch.duckdb")
    if os.path.exists(old_scratch_path):
        os.remove(old_scratch_path)

    # In memory rather than a file: a 10M-row piece ran in 3.4 s instead of
    # 5.2 s, peaking at 1.9 GB on a 2 GB limit (1.5 GB with a file).
    con = dk.connect()
    # Its own folder: DuckDBs running side by side would overwrite each other's
    # spill files, which have the same names.
    spill_dir = os.path.join(temp_dir, f"spill_{region_code}")
    configure(con, memory_limit, spill_dir)
    if threads:
        con.execute(f"SET threads = {int(threads)}")

    try:
        members_sql = (f"SELECT * FROM read_parquet('{synthetic_members_path}')"
                       if synthetic_members_path else None)
        source = _source_sql(input_path)
        if where:
            source = f"SELECT * FROM ({source}) WHERE {where}"
        build_region_tables(con, source, latest_year, members_sql, exclude_exotic)
        stats = _insert_into_combined(con, combined_db_path, region_code)
    finally:
        con.close()
        shutil.rmtree(spill_dir, ignore_errors=True)

    return stats


def sightings_sql(synthetic_members_sql: str | None = None,
                  observations: str = "SELECT * FROM observations") -> str:
    """Hotspot observations from `observations` (a query with the columns
    build_region_tables reads), with personal-location rows folded into their
    synthetic or real hotspot and the rest of them left out."""
    return f"""
    SELECT
        o.common_name, o.country, o.state, o.state_code, o.county,
        COALESCE(m.target_locality, o.locality) AS locality,
        COALESCE(m.target_locality_id, o.locality_id) AS locality_id,
        COALESCE(m.target_latitude, o.latitude) AS latitude,
        COALESCE(m.target_longitude, o.longitude) AS longitude,
        o.observation_date, o.checklist_id,
        COALESCE(m.synthetic, false) AS synthetic
    FROM ({observations}) o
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
    """Build `hotspots`, `region_counts` and `region_names` in `con` from an
    observation source."""

    # Step 1: read the region's observations. Members of a group checklist
    # (observers birding together, each with their own copy of the checklist)
    # collapse into one checklist id so the outing counts once toward both n
    # and k. Group ids are negated so they can't collide with sampling event ids.
    # Only hotspot rows and the personal-location rows the synthetic hotspot
    # stage folded into a hotspot are kept (a synthetic one, a cluster of
    # personal locations, or a real one they joined); such rows take
    # their target's id, name and position. Other personal locations are never
    # copied: region names come from a narrow read of their own.
    observations = f"""
    SELECT
        common_name, country, country_code, state, state_code, county, county_code,
        locality, locality_type, locality_id, latitude, longitude, observation_date,
        CASE WHEN group_id IS NOT NULL THEN -group_id ELSE sampling_id END
            AS checklist_id
    FROM ({source_sql})
    WHERE observation_date IS NOT NULL {protocol_filter()} {exotic_filter(exclude_exotic)}
    """
    # Sightings hold only numbers (species by an id of their own, until the end
    # of step 4): copying the names onto every row took longer than reading them.
    # Each hotspot's name and position come from a second, narrow read.
    log.info("  Reading hotspot observations...")
    kept = sightings_sql(synthetic_members_sql, observations)
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_species AS
    SELECT common_name, (ROW_NUMBER() OVER ())::USMALLINT AS species
    FROM (SELECT DISTINCT common_name FROM ({observations}));
    CREATE OR REPLACE TABLE sightings AS
    SELECT s.locality_id, sp.species, s.observation_date, s.checklist_id
    FROM ({kept}) s
    JOIN region_species sp USING (common_name);
    CREATE OR REPLACE TABLE hotspot_places AS
    SELECT
        locality_id,
        ANY_VALUE(locality) AS locality,
        AVG(latitude)::FLOAT AS latitude,
        AVG(longitude)::FLOAT AS longitude,
        ANY_VALUE(country) AS country,
        ANY_VALUE(county) AS county,
        ANY_VALUE(state) AS state,
        ANY_VALUE(state_code) AS state_code,
        BOOL_OR(synthetic) AS synthetic
    FROM ({kept})
    GROUP BY locality_id
    ;
    """)
    if latest_year is None:
        row = con.execute("SELECT MAX(YEAR(observation_date)) FROM sightings").fetchone()
        latest_year = row[0] if row and row[0] is not None else 0

    build_region_names(con, observations)

    # Step 2: drop one-off vagrants - species seen at a hotspot in 2 or fewer
    # distinct years.
    log.info("  Filtering vagrants...")
    con.execute("""--sql
    CREATE OR REPLACE TABLE sightings_filtered AS
    SELECT s.*
    FROM sightings s
    SEMI JOIN (
        SELECT locality_id, species
        FROM sightings
        GROUP BY locality_id, species
        HAVING COUNT(DISTINCT YEAR(observation_date)) > 2
    ) keep USING (locality_id, species)
    ;
    DROP TABLE sightings;
    """)

    # Step 3: hotspots lookup table, of those with a species left
    log.info("  Building hotspots lookup table...")
    con.execute("""--sql
    CREATE OR REPLACE TABLE hotspots AS
    WITH checklist_totals AS (
        SELECT locality_id, COUNT(DISTINCT checklist_id) AS total_checklists
        FROM sightings_filtered
        GROUP BY locality_id
    )
    SELECT p.locality_id, p.locality, p.latitude, p.longitude, p.country, p.county,
        p.state, p.state_code, c.total_checklists, p.synthetic
    FROM hotspot_places p
    JOIN checklist_totals c USING (locality_id)
    ;
    DROP TABLE hotspot_places;
    """)

    # Step 4: rolling 7-day detection counts, for all years and each recent
    # window. Each checklist is reduced to one row per hotspot and day of year
    # (and species) with the latest year it has there; a window counts it on
    # that day when that year is in the window. That is exactly a distinct count
    # per window, also for a group checklist whose copies carry different years
    # on the same day of year (eBird group 10815074: June 24, 2018 and 2023),
    # which counts once. Each daily count is then fanned out to the 7 target
    # days whose window it falls in (wrapping across the year boundary) and
    # summed - linear in the input, unlike a self-join on a day range. Output is
    # limited to target days that had at least one checklist themselves (in that
    # window). The vagrant filter above looks at all years, so a species doesn't
    # vanish from a recent window just for being rarer there.
    log.info("  Calculating rolling detection counts...")
    windows = [(w, *window_count_columns(w), 0 if w == ALL_YEARS else latest_year - w + 1)
               for w in (ALL_YEARS, *RECENT_WINDOWS)]

    def by_window(prefix: str) -> str:
        """Checklists counted in each window, as {prefix}{suffix} columns."""
        return ", ".join(
            f"COUNT(*) FILTER (last_year >= {first}) AS {prefix}{k[1:]}"
            for _w, k, _n, first in windows)

    def rolled(prefix: str) -> str:
        return ", ".join(f"SUM({prefix}{k[1:]}) AS {prefix}{k[1:]}" for _w, k, _n, _f in windows)

    # A window's pair is kept where it detected the species within the 7 days
    # and had a checklist on the target day itself; elsewhere it is (0, 0).
    # Every recent window's checklists are a subset of all years', so a row
    # always has its all-years pair.
    pairs = ",\n        ".join(
        f"(CASE WHEN k.d{k[1:]} > 0 AND day.c{k[1:]} > 0 THEN k.d{k[1:]} ELSE 0 END)::UINTEGER "
        f"AS {k}, "
        f"(CASE WHEN k.d{k[1:]} > 0 AND day.c{k[1:]} > 0 THEN n.c{k[1:]} ELSE 0 END)::UINTEGER "
        f"AS {n}"
        for _w, k, n, _f in windows)
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_counts AS
    WITH checklist_days AS (
        SELECT locality_id, DAYOFYEAR(observation_date) AS doy, checklist_id,
            MAX(YEAR(observation_date)) AS last_year
        FROM sightings_filtered
        GROUP BY ALL
    ),
    detection_days AS (
        SELECT locality_id, DAYOFYEAR(observation_date) AS doy, species, checklist_id,
            MAX(YEAR(observation_date)) AS last_year
        FROM sightings_filtered
        GROUP BY ALL
    ),
    daily_checklists AS (
        SELECT locality_id, doy, {by_window("c")}
        FROM checklist_days
        GROUP BY ALL
    ),
    daily_detections AS (
        SELECT locality_id, doy, species, {by_window("d")}
        FROM detection_days
        GROUP BY ALL
    ),
    offsets AS (
        SELECT range AS off
        FROM range(-{ROLLING_HALF_WINDOW}, {ROLLING_HALF_WINDOW + 1})
    ),
    rolling_n AS (
        SELECT c.locality_id,
            ((c.doy - 1 + o.off + {DAYS_IN_YEAR}) % {DAYS_IN_YEAR}) + 1 AS doy,
            {rolled("c")}
        FROM daily_checklists c CROSS JOIN offsets o
        GROUP BY ALL
    ),
    rolling_k AS (
        SELECT d.locality_id,
            ((d.doy - 1 + o.off + {DAYS_IN_YEAR}) % {DAYS_IN_YEAR}) + 1 AS doy,
            d.species,
            {rolled("d")}
        FROM daily_detections d CROSS JOIN offsets o
        -- Only days with a checklist get a row in the result, so rolling the
        -- others is wasted work (it halved this step on dense pieces).
        SEMI JOIN daily_checklists dc ON dc.locality_id = d.locality_id
            AND dc.doy = ((d.doy - 1 + o.off + {DAYS_IN_YEAR}) % {DAYS_IN_YEAR}) + 1
        GROUP BY ALL
    )
    -- One row per hotspot, day and species with a (k, n) pair per window.
    SELECT
        k.locality_id,
        k.doy::USMALLINT AS day_of_year,
        sp.common_name,
        {pairs}
    FROM rolling_k k
    JOIN rolling_n n USING (locality_id, doy)
    JOIN daily_checklists day USING (locality_id, doy)
    JOIN region_species sp USING (species)
    ;
    DROP TABLE sightings_filtered;
    DROP TABLE region_species;
    """)


def build_region_names(con, observations: str = "SELECT * FROM observations") -> None:
    """Build `region_names` in `con` from `observations`: the name and parent of
    every country, state and county. Reads only the region columns, into a small
    table of their distinct combinations, so every locality type counts without
    copying personal-location rows."""
    con.execute("CREATE OR REPLACE TEMP TABLE region_rows AS SELECT DISTINCT "
                "country_code, country, state_code, state, county_code, county "
                f"FROM ({observations})")
    names = "\nUNION ALL\n".join(
        f"SELECT {code_col} AS region_code, '{level}' AS level, "
        f"ANY_VALUE({name_col}) AS name, ANY_VALUE({parent_col}) AS parent_code "
        f"FROM region_rows WHERE NULLIF({code_col}, '') IS NOT NULL GROUP BY 1"
        for level, code_col, name_col, parent_col in REGION_LEVELS
    )
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_names AS
    SELECT region_code, ANY_VALUE(level) AS level, ANY_VALUE(name) AS name,
        ANY_VALUE(parent_code) AS parent_code
    FROM ({names})
    GROUP BY region_code
    ;
    DROP TABLE region_rows;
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


def _insert_into_combined(con, combined_db_path, region_code):
    """Write this region's counts to a file of their own (staged_counts_dir) and
    append its other tables to the staging DB."""
    log.info(f"  Inserting into {combined_db_path}...")
    counts_dir = staged_counts_dir(combined_db_path)
    counts_dir.mkdir(parents=True, exist_ok=True)
    # A name of its own each time, so a rerun never replaces a listed file.
    file = f"{region_code}-{uuid.uuid4().hex}.parquet"
    con.execute(f"COPY region_counts TO '{counts_dir / file}' (FORMAT parquet, COMPRESSION zstd)")

    with STAGING_LOCK:
        con.execute(f"ATTACH '{combined_db_path}' AS combined")
        con.execute(STAGING_SCHEMA.format(prefix="combined."))
        # One transaction, so a crash can't leave only some of a region's tables
        # in staging. A file it didn't get to list is ignored.
        con.execute("BEGIN TRANSACTION")
        for table in ("hotspots", "region_names"):
            con.execute(f"INSERT INTO combined.{table} BY NAME SELECT * FROM {table}")
        con.execute("INSERT INTO combined.count_files VALUES (?)", [file])
        con.execute("COMMIT")
        con.execute("DETACH combined")
    return {
        "hotspots": count_rows(con, "hotspots"),
        "wilson_rows": count_rows(con, "region_counts"),
    }


def staged_counts_sql(con, staging_db_path) -> str:
    """A SELECT of every region's counts, for a con with the staging DB attached
    as stg."""
    tables = {r[0] for r in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = 'stg'").fetchall()}
    files = [str(staged_counts_dir(staging_db_path) / f) for (f,) in con.execute(
        "SELECT file FROM stg.count_files ORDER BY file").fetchall()
    ] if "count_files" in tables else []
    parts = []
    if files:
        listed = ", ".join("'" + f.replace("'", "''") + "'" for f in files)
        parts.append(f"SELECT * FROM read_parquet([{listed}], hive_partitioning = false)")
    if "region_counts" in tables:  # from before the counts had files of their own
        parts.append("SELECT * FROM stg.region_counts")
    if not parts:
        raise RuntimeError(f"{staging_db_path} has no processed regions")
    return " UNION ALL BY NAME ".join(parts)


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
        con.execute("CREATE TEMP VIEW staged_counts AS "
                    + staged_counts_sql(con, staging_db_path))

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
        FROM (SELECT DISTINCT common_name FROM staged_counts);
        """)

        assign_missing_counties(con)

        log.info("  Writing sorted detection_counts (this may take a while)...")
        con.execute("PRAGMA enable_print_progress_bar;")
        con.execute("""--sql
        CREATE TABLE detection_counts AS
        SELECT r.day_of_year, h.hotspot_idx, t.species_idx,
            r.* EXCLUDE (locality_id, day_of_year, common_name)
        FROM staged_counts r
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

        staged = count_rows(con, "staged_counts")
        written = count_rows(con, "detection_counts")
        if staged != written:
            raise RuntimeError(
                f"detection_counts has {written:,} rows but staging had {staged:,}; "
                "check for duplicate locality_ids in stg.hotspots"
            )

        # One row per region, because a country processed in pieces stages each
        # state and the country itself several times.
        con.execute("""--sql
        CREATE TABLE regions AS
        SELECT region_code, ANY_VALUE(level) AS level, ANY_VALUE(name) AS name,
            ANY_VALUE(parent_code) AS parent_code
        FROM stg.region_names
        GROUP BY region_code
        ORDER BY region_code;
        """)
        # Names for every region, and our own major regions.
        regions_stage.build_regions(con, subnational1_csv)

        con.execute("""--sql
        CREATE TABLE processed_regions AS SELECT * FROM stg.processed_regions;
        CREATE TABLE dataset_info (key VARCHAR PRIMARY KEY, value VARCHAR);
        """)
        info = {"built_at": datetime.now(UTC).isoformat(timespec="seconds")}
        info.update(dataset_info or {})
        con.executemany("INSERT INTO dataset_info VALUES (?, ?)", list(info.items()))

        con.execute("DROP VIEW staged_counts; DETACH stg")
        stats = {
            "hotspots": count_rows(con, "hotspots"),
            "taxa": count_rows(con, "taxa"),
            "detection_rows": written,
            "regions": count_rows(con, "processed_regions"),
        }
    finally:
        con.close()
    log.info(
        f"Final database: {stats['hotspots']:,} hotspots, {stats['taxa']:,} taxa, "
        f"{stats['detection_rows']:,} detection rows, "
        f"{stats['regions']} pieces processed (counties or larger)"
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

    remove_staging(staging_db)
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
    remove_staging(staging_db)
    print(f"\nDone: {out_db}. Run fetch_taxonomy.py to add the species table.")
