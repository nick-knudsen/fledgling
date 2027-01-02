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

import contextlib
import logging
import os
import shutil
import sys
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import duckdb as dk
import numpy as np
import pandas as pd

import coast_distance
import regions as regions_stage
from hotspot_optimizer import window_count_columns
from rolling_counts import rolling_counts

if TYPE_CHECKING:
    from world_reader import GzFile

log = logging.getLogger("ebird_pipeline")

# Held while the staging database is open: regions run side by side in threads,
# and DuckDB refuses to open one file twice in a process.
STAGING_LOCK = threading.Lock()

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


def ebd_source_sql(path: str | Path, columns: str | None = None) -> str:
    """SELECT over a raw EBD TSV (plain or .gz) yielding filtered, normalized rows.

    Everything is read as VARCHAR and cast explicitly: the sniffer only samples
    the start of the file, and a bad type guess on a multi-hundred-GB world file
    would otherwise fail hours in. Rows with the wrong number of fields are
    skipped, as the old line-by-line splitter did.

    columns: a table to read instead of the file, with EBD_COLUMNS and the ids
    already reduced to their numbers (see open_ebd).
    """
    if columns:
        source = columns
    else:
        source = (f"read_csv('{path}', delim='\\t', quote='', escape='', header=true, "
                  "all_varchar=true, ignore_errors=true)")

    def number(column: str) -> str:
        digits = column if columns else f"REGEXP_EXTRACT({column}, '(\\d+)$')"
        return f"TRY_CAST({digits} AS BIGINT)"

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
        {number('"LOCALITY ID"')} AS locality_id,
        TRY_CAST("LATITUDE" AS FLOAT) AS latitude,
        TRY_CAST("LONGITUDE" AS FLOAT) AS longitude,
        TRY_CAST("OBSERVATION DATE" AS DATE) AS observation_date,
        {number('"SAMPLING EVENT IDENTIFIER"')}
            AS sampling_id,
        {number('"GROUP IDENTIFIER"')} AS group_id,
        {number('"OBSERVER ID"')} AS observer_id,
        NULLIF("EXOTIC CODE", '') AS exotic_code,
        NULLIF("PROTOCOL NAME", '') AS protocol
    FROM {source}
    WHERE {_EBD_FILTER}
    """


# The columns ebd_source_sql uses, and whether only the number it ends with is.
EBD_COLUMNS = {
    "CATEGORY": False, "COMMON NAME": False, "OBSERVATION COUNT": False, "EXOTIC CODE": False,
    "COUNTRY": False, "COUNTRY CODE": False, "STATE": False, "STATE CODE": False,
    "COUNTY": False, "COUNTY CODE": False, "LOCALITY": False, "LOCALITY ID": True,
    "LOCALITY TYPE": False, "LATITUDE": False, "LONGITUDE": False, "OBSERVATION DATE": False,
    "OBSERVER ID": True, "SAMPLING EVENT IDENTIFIER": True, "PROTOCOL NAME": False,
    "ALL SPECIES REPORTED": False, "GROUP IDENTIFIER": True,
}


@contextlib.contextmanager
def open_ebd(con, path: "str | Path | GzFile") -> Iterator[str]:
    """ebd_source_sql(path), for con to read once inside the `with` block. A .gz is
    read by world_reader, in about two thirds of the time DuckDB takes, if isal (in
    the pipeline group) is installed. A GzFile, such as one inside a tar, can only
    be read that way."""
    in_tar = not isinstance(path, str | Path)
    if in_tar or str(path).endswith(".gz"):
        try:
            from world_reader import gz_file, open_columns
        except ImportError as e:
            if in_tar:
                raise
            log.warning(f"  Reading the .gz with DuckDB alone, which is slower: {e}")
        else:
            gz = gz_file(path) if isinstance(path, str | Path) else path
            with open_columns(gz, EBD_COLUMNS) as columns:
                con.register("_ebd_columns", columns)
                try:
                    yield ebd_source_sql(str(gz), "_ebd_columns")
                finally:
                    con.unregister("_ebd_columns")
            return
    yield ebd_source_sql(str(path))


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
        total_checklists BIGINT,
        synthetic BOOLEAN
    );
    CREATE TABLE IF NOT EXISTS {prefix}count_files (file VARCHAR);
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


# Columns the observation source must have. A world split written before
# synthetic hotspots existed lacks these (it only held hotspot rows).
REQUIRED_SOURCE_COLUMNS = (
    "locality_type", "observer_id", "exotic_code", "protocol",
)

# Counts are built for all years and for the last 10 and last 5 years, so the app
# can offer "recent data only" without summing per-period rows on every query.
# detection_counts keeps one row per hotspot, day and species, with a (k, n) pair
# of columns per window (see window_count_columns). A window covers the latest
# year in the data (the EBD release's year) and the years before it: with data
# through 2026, the 5-year window is 2022-2026.
RECENT_WINDOWS = (10, 5)
ALL_YEARS = 0


EXOTIC_CODES = ("N", "P", "X")  # naturalized, provisional, escapee

# Words in hotspot names, compared with accents stripped and ignoring case, from
# a count of the wording in 353,000 names (scripts/hotspot_access_names_eda.py).
#
# Names that say access is restricted ("Smith Farm (restricted access)").
# Flagged, not dropped. Names that say "private" are PRIVATE_PATTERNS' job; a
# name can match both. "Roadside access only" isn't here: anyone can bird those
# from the road.
RESTRICTED_ACCESS_PATTERNS = (
    r"\b(restricted|limited|no public|controlled|ltd|authorized|sanctioned)[\s-]+"
    r"((public|military)[\s-]+)?(acc?ess|entry)\b",
    r"\baccess[\s-]+(now[\s-]+)?(restrict|limited|by permission|by appointment|only with)",
    r"[(\[]\s*restricted\s*[)\]]",
    r"\brestricted[\s-]+area\b",
    r"\bpermission\b",
    r"\bby[\s-]+(permit|appointment)\b|\bpermit[\s-]+(only|required|needed|access)\b",
    r"\b(registration|booking|reservations?)[\s-]+required\b|\brequires[\s-]+booking\b",
    r"\bguided[\s-]+(tours?|hikes?|walks?)[\s-]+only\b",
    r"\b(groups|members|guests|campers|employees|staff)[\s-]+only\b",
    r"[(\[]\s*((now|currently|temporarily|permanently)[\s-]+)?closed\s*[)\]]",
    r"\bclosed[\s-]+(to[\s-]+(the[\s-]+)?(public|birders)|indefinitely)\b",
    r"\b(no[\s-]+longer[\s-]+(accessible|open)|no[\s-]+internal[\s-]+access)\b",
    r"\b(perimeter|military)[\s-]+access[\s-]+only\b|\bby[\s-]+reservation[\s-]+only\b",
    r"\bno[\s-]+(public[\s-]+)?(access|entry|trespassing)\b",
    r"\bnot[\s-]+open[\s-]+to[\s-]+(the[\s-]+)?public\b",
    r"\bresidents[\s-]+only\b",
    r"\bmilitary[\s-]+zone\b|\bfiring[\s-]+zone\b",
    # Spanish, Portuguese, Italian, French
    r"\bacc?ess?o[\s-]+(restrit[oa]|condicionado|controlado|limitado|limitato|ristretto|regolamentato)\b",
    r"\bres(t)?ringid[oa]\b|\bautorizac(ao|ion)\b",
    r"\bacces[\s-]+(restreint|limite|interdit)\b",
    # Polish, Hebrew ("firing zone", "closed"), Korean ("civilian entry control zone")
    r"\bwstep[\s-]+ograniczony\b",
    r"שטח אש|[(\[]סגור[)\]]|출입통제",
)
# Hotspot names that say the place is private: a note in brackets ("Oak Top
# (private)", "Gramercy Park (private park)"), "private property" and the like
# anywhere, or "private" at the end after a dash, comma or colon. "Private"
# elsewhere is usually part of the name ("Little Private Beach", "Luangwa Lodge
# and Private Reserve", "Reserva Privada Los Olingos"), so it doesn't count.
PRIVATE_PATTERNS = (
    r"[(\[][^()\[\]]*\b(private|privad[oa]s?|privee?)\b[^()\[\]]*[)\]]",
    r"\bprivate[\s-]+(propert(y|ies)|lands?|road|residence|access|field|ranch(es)?|pond|wetlands?)\b",
    r"\bpersonal[\s-]+residence\b",
    r"\b(propiedad|propriedade)[\s-]+privada\b",
    r"\bpropriete[\s-]+privee\b",
    r"\bacc?ess?o[\s-]+privado\b",
    r"[-,:]\s*private\s*$",
)
# eBird's stakeout hotspots, made for one rare bird: "stakeout Snowy Owl, ...".
STAKEOUT_PATTERNS = (r"\bstake[\s-]?out\b",)
# eBird's catch-all hotspots for a whole park or town, which ask birders to use
# a more specific one: "Mount Mansfield--general area (please use more specific
# hotspots)".
GENERAL_AREA_PATTERNS = (
    r"\bgeneral[\s-]+(area|location|vicinity)\b",
    # A note or ending that is just "general", or starts with it
    r"[(\[/]\s*general\s*[)\],;:-]|(--|\s[-–])\s*general\s*([^\sa-z]|$)",
    r"([^e\s]\s+|/)general[\s-]+hotspot\b",  # not "use general hotspot for other areas"
    r"\bmore[\s-]+(specific|precise)\b",
    r"\b(use|using)[\s-]+(specific|precise)\b|\bwithout[\s-]+precise\b|\bunspecified[\s-]+location\b|\bwhole[\s-]+area\b",
    # Spanish, Portuguese, Italian, French, Polish. "Area general" needs something
    # other than a word after it, so "Area General Hospital" isn't one.
    r"\barea[\s-]+general\s*([^a-z\s]|$)",
    r"\barea[\s-]+(geral|generale|xeral)\b|\blocalidad[\s-]+general\b",
    r"\b(secteur|domaine|zone)[\s-]+generale?\b",
    r"\bobszar[\s-]+ogolny\b",
    r"\b(mais|mas|plus)[\s-]+(precis|especif|specifi)",
    r"\b((sub)?localidades|hotspots?|sitios)[\s-]+especifi",
    r"\blocali(dade|zacao)[\s-]+precisa\b",
    # German, Turkish, Hebrew, Arabic, Chinese ("please record by section")
    r"\bgesamt\b|\ballgemeinen?[\s-]+bereich\b",
    r"\bgenel[\s-]+(alan|area)\b|\bgenel\s*$",
    r"כללי|فضاء عام",
    r"全區|分(段|點|区|區|不同地點)[記记][錄录]",
)
# Hotspots out at sea, birded from a boat: "Monterey Bay pelagic (MTY Co., 2+ mi
# offshore)", "Westport pelagic--Offshore waters". "Offshore" counts only as a
# place of its own or after a distance, since offshore rocks are land and "beach
# and offshore" is birded from shore. "Pelagi" alone would match the Isole
# Pelagie. Names that just give the place ("Veatch Canyon") are left to
# flag_offshore.
PELAGIC_PATTERNS = (
    r"\bpela[gj]i(c|k|que|sch|sk)",
    r"\b(mi|miles?|nmi|km)\.?[\s-]+off[\s-]?shore\b",
    r"(^|--|[(\[,])\s*off[\s-]?shore\s*($|--|[)\],])",
    r"\boff[\s-]?shore[\s-]+(waters?|species|continental)\b",
    r"\b(nmi|nautical[\s-]+miles?)\b",
    r"\bseamounts?\b",
    r"(^|[(\[]|[^t\s][\s-]+)at[\s-]+sea\s*([)\]]|$)|[(\[]en mer[)\]]",
    r"\b(au[\s-]+large|ao[\s-]+largo|mar[\s-]+adentro)\b",
)

# Hotspots kept only for old checklists, which birders shouldn't use now: "Al Rams
# Rubbish Tip (historical)", "Brumadinho--Apenas Listas Históricas", "(do not
# use)". A historic place ("Fort Mose Historic SP") isn't one, nor is "do not use
# for whole refuge".
HISTORICAL_PATTERNS = (
    r"([(\[,*]|\bor )\s*\"*historic(al|o|a)?\"*\s*"
    r"([^\sa-z]|$|(to|until|before|from|only|no longer)\b)",
    r"\bhistoric(al)?\"*[\s-]+(only|data|use|protocol|location|hotspots?|lists?|checklists?|"
    r"records?|reports?|submissions?|entries|sightings)\b",
    r"\b(listas?|datos|dados|registros|solo|apenas)[\s-]+historic[oa]s?\b",
    r"\bdo not use\s*([^\sa-z]|$|(now|after|this|for current)\b)",
    r"\bne pas utiliser\b",
    r"\bno (usar|utilizar)\s*([^\sa-z]|$|para datos actuales)",
    r"\bno longer (exists?|extant|in use)\b|\bretired hotspot\b",
    r"[(\[][^()\[\]]*\b(retired|discontinued|inactive|defunct|deprecated|depracted)\s*[,;)\]-]",
    r"היסטורי|歷史[記紀资資]",
)

# A hotspot at sea by its coordinates is pelagic too, whatever its name. The
# coastline lacks some small islands and newly reclaimed land, which then look
# like sea, so it takes this far from the coast and a word for water or a boat in
# the name, or the longer distance and no word for land.
PELAGIC_KM = 3
PELAGIC_KM_UNNAMED = 10
SEA_WORDS = (
    r"\b(ferry|ferries|ferge|fergen|farjan|feribotu?|praam|fahre|veer(dienst|boot|pont)|"
    r"travers(ee|ier|ata)|travessia|traghetto|transbordador|cross(ing)?|cruce|cruise|boat|"
    r"barco|bateau|banks?|banco|canyon|cantiles|shelf|plataforma|waters?|eaux|aguas|sea|"
    r"ocean|oceano|strait|estrecho|stretto|channel|canal|gulf|golfo|golfe|bight|"
    r"off-?shore?|off|open|deep|nearshore|mar|mer|knoll|seamount|trench|trough|basin|"
    r"ledge|acik(lari)?|denizi?)\b|フェリー|航路|海域|海峡|の沖|여객선|해상|항로|앞바다|航线",
)
LAND_WORDS = (
    r"\b(islands?|isles?|islets?|islas?|islotes?|iles?|ilots?|ilhas?|isola|pulau|ko|"
    r"cayes?|cays?|keys?|atoll|rocks?|rocas?|lighthouse|light|coast|beach|wetlands?|dam|"
    r"dike|dijk|nwr|nature reserve|reserve|park|harbou?r|port|airport|kyst)\b|湿地|公园|岛$|"
    r"остров",
)


def name_matches_sql(column: str, patterns: tuple[str, ...]) -> str:
    """SQL that is true when `column`, without accents, matches any of the regex
    patterns, in any case."""
    joined = "|".join(f"({p})" for p in patterns).replace("'", "''")
    return f"COALESCE(REGEXP_MATCHES(strip_accents({column}), '{joined}', 'i'), false)"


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
        build_region_tables(con, source, latest_year, members_sql, exclude_exotic, threads)
        stats = _insert_into_combined(con, combined_db_path, region_code)
    finally:
        con.close()
        shutil.rmtree(spill_dir, ignore_errors=True)

    return stats


def build_region_tables(con, source_sql: str, latest_year: int | None = None,
                        synthetic_members_sql: str | None = None,
                        exclude_exotic: tuple[str, ...] | list[str] = (),
                        threads: int | None = None) -> None:
    """Build `hotspots`, `region_counts` and `region_names` in `con` from an
    observation source. threads is for the counting (default: one per core)."""

    # Members of a group checklist (observers birding together, each with their
    # own copy of the checklist) collapse into one checklist id so the outing
    # counts once toward both n and k. Group ids are negated so they can't
    # collide with sampling event ids.
    observations = f"""
    SELECT
        common_name, country, country_code, state, state_code, county, county_code,
        locality, locality_type, locality_id, latitude, longitude, observation_date,
        CASE WHEN group_id IS NOT NULL THEN -group_id ELSE sampling_id END
            AS checklist_id
    FROM ({source_sql})
    WHERE observation_date IS NOT NULL {protocol_filter()} {exotic_filter(exclude_exotic)}
    """

    # Step 1: one row per location, the only time names and positions are read.
    log.info("  Reading locations...")
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_locations AS
    SELECT locality_id, locality_type, country_code, state_code, county_code,
        ANY_VALUE(locality) AS locality, ANY_VALUE(country) AS country,
        ANY_VALUE(state) AS state, ANY_VALUE(county) AS county,
        SUM(latitude::DOUBLE) AS latitude_sum, SUM(longitude::DOUBLE) AS longitude_sum,
        COUNT(latitude) AS positions
    FROM ({observations})
    GROUP BY locality_id, locality_type, country_code, state_code, county_code
    """)
    build_region_names(con, "SELECT * FROM region_locations")

    # Step 2: the hotspots, numbered from 0, and which locations belong to each:
    # its own, and the personal locations the synthetic hotspot stage folded into
    # it (a synthetic one, a cluster of personal locations, or a real one they
    # joined), which take its id, name and position. Other personal locations
    # belong to none, and so go no further than this.
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE hotspot_locations AS
    SELECT l.*, m.target_locality, m.target_latitude, m.target_longitude,
        COALESCE(m.target_locality_id, l.locality_id) AS hotspot_id,
        COALESCE(m.synthetic, false) AS synthetic
    FROM region_locations l
    LEFT JOIN ({synthetic_members_sql or EMPTY_SYNTHETIC_MEMBERS_SQL}) m
        ON (CASE WHEN l.locality_type <> 'H' THEN l.locality_id END) = m.member_locality_id
    WHERE l.locality_id IS NOT NULL
        AND (l.locality_type = 'H' OR m.target_locality_id IS NOT NULL);

    CREATE OR REPLACE TABLE hotspot_places AS
    SELECT
        (ROW_NUMBER() OVER () - 1)::INTEGER AS hotspot,
        hotspot_id AS locality_id,
        ANY_VALUE(COALESCE(target_locality, locality)) AS locality,
        (SUM(COALESCE(target_latitude * positions, latitude_sum)) / SUM(positions))::FLOAT
            AS latitude,
        (SUM(COALESCE(target_longitude * positions, longitude_sum)) / SUM(positions))::FLOAT
            AS longitude,
        ANY_VALUE(country) AS country,
        ANY_VALUE(county) AS county,
        ANY_VALUE(state) AS state,
        ANY_VALUE(state_code) AS state_code,
        BOOL_OR(synthetic) AS synthetic
    FROM hotspot_locations
    GROUP BY hotspot_id;

    CREATE OR REPLACE TABLE location_hotspots AS
    SELECT DISTINCT l.locality_id, l.locality_type = 'H' AS is_hotspot, p.hotspot
    FROM hotspot_locations l JOIN hotspot_places p ON p.locality_id = l.hotspot_id;

    CREATE OR REPLACE TABLE region_species AS
    SELECT common_name, (ROW_NUMBER() OVER () - 1)::USMALLINT AS species
    FROM (SELECT DISTINCT common_name FROM ({source_sql}));

    DROP TABLE region_locations;
    DROP TABLE hotspot_locations;
    """)

    # Step 3: the sightings at those, as numbers only.
    log.info("  Reading hotspot observations...")
    sightings = con.execute(f"""--sql
    SELECT h.hotspot, sp.species, COALESCE(o.checklist_id, 0) AS checklist_id,
        DAYOFYEAR(o.observation_date)::SMALLINT AS day,
        YEAR(o.observation_date)::SMALLINT AS year
    FROM ({observations}) o
    JOIN region_species sp USING (common_name)
    JOIN location_hotspots h ON h.locality_id = o.locality_id
        AND h.is_hotspot = (o.locality_type = 'H')
    """).fetchnumpy()
    if latest_year is None:
        latest_year = int(sightings["year"].max(initial=0))

    # Step 4: rolling 7-day detection counts (see rolling_counts.py), for all
    # years and each recent window. One row per hotspot, day and species with a
    # (k, n) pair per window.
    log.info("  Calculating rolling detection counts...")
    windows = (ALL_YEARS, *RECENT_WINDOWS)
    counts, total_checklists = rolling_counts(
        sightings["hotspot"], sightings["species"], sightings["day"], sightings["year"],
        sightings["checklist_id"],
        first_years=[0 if w == ALL_YEARS else latest_year - w + 1 for w in windows],
        threads=threads or os.cpu_count() or 1)
    del sightings
    pairs = [c for w in windows for c in window_count_columns(w)]
    con.register("_counts", pd.DataFrame(
        counts, columns=["hotspot", "day_of_year", "species", *pairs], copy=False))
    con.execute(f"""--sql
    CREATE OR REPLACE TABLE region_counts AS
    SELECT p.locality_id, c.day_of_year::USMALLINT AS day_of_year, sp.common_name,
        {", ".join(f"c.{pair}" for pair in pairs)}
    FROM _counts c
    JOIN hotspot_places p USING (hotspot)
    JOIN region_species sp USING (species)
    """)
    con.unregister("_counts")
    del counts

    # Step 5: hotspots lookup table, of those with a species left
    con.register("_totals", pd.DataFrame({
        "hotspot": np.arange(len(total_checklists)), "total_checklists": total_checklists}))
    con.execute("""--sql
    CREATE OR REPLACE TABLE hotspots AS
    SELECT p.locality_id, p.locality, p.latitude, p.longitude, p.country, p.county,
        p.state, p.state_code, t.total_checklists, p.synthetic
    FROM hotspot_places p
    JOIN _totals t USING (hotspot)
    WHERE t.total_checklists > 0
    ;
    DROP TABLE hotspot_places;
    DROP TABLE location_hotspots;
    DROP TABLE region_species;
    """)
    con.unregister("_totals")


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


def apply_hotspot_flags(con) -> None:
    """(Re)compute the hotspots table's flags: restricted_access, private,
    stakeout, general_area, pelagic and historical, all from names, and pelagic from
    coordinates too. The hotspot stage of the
    pipeline: it reads only the small hotspots table, so new patterns apply in
    seconds with `ebird_pipeline.py --hotspots-only`, without reprocessing
    observations."""
    columns = {r[0] for r in con.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'hotspots'"
    ).fetchall()}
    for column in ("restricted_access", "private", "stakeout", "general_area", "pelagic",
                   "historical"):
        if column not in columns:
            con.execute(f"ALTER TABLE hotspots ADD COLUMN {column} BOOLEAN")
    con.execute(f"""
        UPDATE hotspots SET
            restricted_access = {name_matches_sql("locality", RESTRICTED_ACCESS_PATTERNS)},
            private = {name_matches_sql("locality", PRIVATE_PATTERNS)},
            stakeout = {name_matches_sql("locality", STAKEOUT_PATTERNS)},
            general_area = {name_matches_sql("locality", GENERAL_AREA_PATTERNS)},
            pelagic = {name_matches_sql("locality", PELAGIC_PATTERNS)},
            historical = {name_matches_sql("locality", HISTORICAL_PATTERNS)}
    """)
    flag_offshore(con)


def offshore_sql(km: str = "km", name: str = "locality") -> str:
    """SQL that is true for a hotspot at sea, from its distance to the coast and
    its name (see PELAGIC_KM)."""
    return (f"({km} >= {PELAGIC_KM} AND {name_matches_sql(name, SEA_WORDS)} "
            f"OR {km} >= {PELAGIC_KM_UNNAMED} AND NOT {name_matches_sql(name, LAND_WORDS)})")


def flag_offshore(con) -> None:
    """Also flag as pelagic the hotspots whose coordinates are at sea. Without the
    coastline (in the `pipeline` group), pelagic goes by name only."""
    edges = coast_distance.load_edges()
    if edges is None:
        log.warning("  No coastline installed (uv sync --group pipeline), so pelagic hotspots "
                    "are found by name only")
        return
    spots = con.execute("SELECT DISTINCT latitude, longitude FROM hotspots "
                        "WHERE latitude IS NOT NULL AND longitude IS NOT NULL").fetchdf()
    spots["km"] = coast_distance.km_offshore(spots["longitude"], spots["latitude"], edges)
    con.register("_coast", spots[spots["km"] >= PELAGIC_KM])
    con.execute(f"""
        UPDATE hotspots SET pelagic = true FROM _coast c
        WHERE hotspots.latitude = c.latitude AND hotspots.longitude = c.longitude
            AND {offshore_sql("c.km", "hotspots.locality")}
    """)
    con.unregister("_coast")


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
    """A SELECT of every region's counts and the file they came from, for a con
    with the staging DB attached as stg."""
    tables = {r[0] for r in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = 'stg'").fetchall()}
    files = [str(staged_counts_dir(staging_db_path) / f) for (f,) in con.execute(
        "SELECT file FROM stg.count_files ORDER BY file").fetchall()
    ] if "count_files" in tables else []
    parts = []
    if files:
        listed = ", ".join("'" + f.replace("'", "''") + "'" for f in files)
        parts.append(f"SELECT * FROM read_parquet([{listed}], hive_partitioning = false, "
                     "filename = true)")
    if "region_counts" in tables:  # from before the counts had files of their own
        parts.append("SELECT *, '' AS filename FROM stg.region_counts")
    if not parts:
        raise RuntimeError(f"{staging_db_path} has no processed regions")
    return " UNION ALL BY NAME ".join(parts)


def drop_repeated_hotspots(con) -> int:
    """Choose one copy of each hotspot staged by more than one region: list the
    counts to leave out in `dropped_counts` (locality_id, filename, rows), and
    return how many rows that is.

    eBird gives a few locations more than one county, state or country, so each
    region they're in stages a hotspot of its own, usually from a handful of
    checklists in all but one. Their counts can't be added up exactly (n is only
    known for days with a detection), so the copy with the most rows is kept."""
    con.execute("""--sql
    CREATE TEMP TABLE dropped_counts AS
    SELECT locality_id, filename, COUNT(*) AS rows FROM staged_counts
    WHERE locality_id IN (
        SELECT locality_id FROM stg.hotspots GROUP BY locality_id HAVING COUNT(*) > 1)
    GROUP BY locality_id, filename
    QUALIFY ROW_NUMBER() OVER (PARTITION BY locality_id ORDER BY COUNT(*) DESC, filename) > 1
    """)
    hotspots, rows = con.execute(
        "SELECT COUNT(DISTINCT locality_id), COALESCE(SUM(rows), 0)::BIGINT FROM dropped_counts"
    ).fetchone()
    if hotspots:
        log.warning(f"  {hotspots:,} hotspots are in more than one region: keeping the biggest "
                    f"copy of each, without {rows:,} count rows of the others")
    return rows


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

        dropped = drop_repeated_hotspots(con)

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
        FROM (
            SELECT * FROM stg.hotspots
            QUALIFY ROW_NUMBER() OVER (PARTITION BY locality_id ORDER BY total_checklists DESC,
                country, state, county) = 1
        );

        CREATE TABLE taxa AS
        SELECT (ROW_NUMBER() OVER (ORDER BY common_name))::USMALLINT AS species_idx,
            common_name
        FROM (SELECT DISTINCT common_name FROM staged_counts);
        """)

        apply_hotspot_flags(con)
        assign_missing_counties(con)

        log.info("  Writing sorted detection_counts (this may take a while)...")
        con.execute("PRAGMA enable_print_progress_bar;")
        without = "ANTI JOIN dropped_counts USING (locality_id, filename)" if dropped else ""
        con.execute(f"""--sql
        CREATE TABLE detection_counts AS
        SELECT r.day_of_year, h.hotspot_idx, t.species_idx,
            r.* EXCLUDE (locality_id, day_of_year, common_name, filename)
        FROM (SELECT * FROM staged_counts {without}) r
        JOIN hotspots h USING (locality_id)
        JOIN taxa t USING (common_name)
        ORDER BY r.day_of_year, h.hotspot_idx, t.species_idx;
        """)

        staged = count_rows(con, "staged_counts") - dropped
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
