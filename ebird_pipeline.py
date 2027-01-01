"""Automated eBird world data pipeline.

Reads the eBird world dataset from its tar, splits it by country into pre-filtered
Parquet, processes each region into a staging database, then writes a
compact, query-optimized combined_new.duckdb. The live database is untouched
until a final swap at the end.

Download the world tar yourself first (eBird's login can't be scripted
reliably, and wget -c resumes a ~200 GB download that drops):

    wget -c -O data/raw/ebd_relOct-2026.tar '<link copied from your browser>'

Usage:
    python ebird_pipeline.py --release relOct-2026                  # split + process
    python ebird_pipeline.py --release relOct-2026 --dry-run        # show region sizes
    python ebird_pipeline.py --release relOct-2026 --finalize-only  # rebuild combined_new
    python ebird_pipeline.py --swap-only [--live-dir DIR]           # combined_new -> combined

Every stage is resumable: re-running the same command picks up after the last
completed stage or region.
"""

import argparse
import gzip
import heapq
import logging
import math
import os
import re
import shutil
import sys
import tarfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb

import frequency_data_pipeline as fdp
import regions as regions_stage
import synthetic_hotspots as syn
from fetch_taxonomy import fetch_taxonomy, load_api_key

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
RELEASE_PATTERN = re.compile(r"^rel[A-Z][a-z]{2}-\d{4}$")

DATA_DIR = Path("data")
RAW_DIR = DATA_DIR / "raw"
SPLIT_DIR = RAW_DIR / "split"
SPLIT_DONE_MARKER = SPLIT_DIR / "_SUCCESS"
TEMP_DIR = DATA_DIR / "tmp"
COMBINED_STAGING = DATA_DIR / "combined_staging.duckdb"
COMBINED_NEW = DATA_DIR / "combined_new.duckdb"
COMBINED_LIVE = DATA_DIR / "combined.duckdb"
COMBINED_OLD = DATA_DIR / "combined_old.duckdb"
FAILED_LOG = DATA_DIR / "failed_regions.txt"
# eBird's list of countries and states, kept next to the served database.
SUBNATIONAL1_CSV = DATA_DIR / "subnational1.csv"
SYNTHETIC_DIR = DATA_DIR / "synthetic"
SYNTHETIC_DONE_MARKER = SYNTHETIC_DIR / "_SUCCESS"
PIPELINE_LOG = DATA_DIR / "pipeline.log"

DEFAULT_MEMORY_LIMIT = "2GB"
# Regions with more (pre-filtered) observation rows than this are processed a
# few counties at a time, so each DuckDB run stays comfortably within the memory
# limit. Roughly matches the old 7 GB-of-raw-TSV threshold.
DEFAULT_MAX_REGION_ROWS = 10_000_000
# Small regions run this many at a time: DuckDB can't keep every core busy on one
# county, so Vermont's took 11 s four at a time instead of 18 s in turn, and eight
# small regions on 3 cores 4.4 s two at a time instead of 6.5 s. They
# share --memory and the cores, so only regions with at most this fraction of
# --max-region-rows qualify.
DEFAULT_PARALLEL_REGIONS = max(1, min(4, ((os.cpu_count() or 2) + 1) // 2))
# Partitioned writes go through this many hash buckets first (see
# partition_to_parquet): DuckDB buffers per open partition per thread, and
# that memory isn't all under memory_limit, so ~250 countries at once ran a
# 2 GB limit out of memory on the world file.
PARTITION_BUCKETS = 8
# Values with more rows than this skip the partitioned writer in the second
# pass and get a plain single-file COPY, which streams in bounded memory. The
# partitioned writer buffers and spills a huge partition: the US bucket (17 GB)
# grew past 2.6 GB RSS on a 2 GB limit and was OOM-killed.
LARGE_PARTITION_ROWS = 20_000_000
# Countries that get their own first-pass partition in the world split instead
# of sharing a hash bucket, so the second pass just moves them into place
# (without this, US and AU shared a 17 GB bucket that pass 2 had to rescan and
# rewrite). Picked as the countries above ~1% of all checklists, roughly where
# LARGE_PARTITION_ROWS falls; only a speedup - a country missing from the list
# still gets the LARGE_PARTITION_ROWS path, and a small one listed is harmless.
LARGE_COUNTRIES = ("US", "CA", "AU", "GB", "IN", "ES")
# The world split writes each large country by state (country_code=US/
# state_code=US-VT/), so processing a state reads only its own rows. Its
# first-pass rows go to this many partitions by hash(state), so the second pass
# writes a handful of states at a time; 6 countries x 4 keeps the first pass
# near the few dozen open partitions the bucket scheme allows.
LARGE_COUNTRY_STATE_BUCKETS = 4
# Exotic codes dropped unless --exclude-exotic says otherwise: escapees (X)
# always; naturalized species (N) are kept. Provisional (P) is kept by default;
# pass --exclude-exotic X,P to drop it too.
DEFAULT_EXCLUDE_EXOTIC: tuple[str, ...] = ("X",)

log = logging.getLogger("ebird_pipeline")


def set_data_dir(path: str | Path) -> None:
    """Point every data path at `path`, so a test run on one state's file
    (`--data-dir data/test-runs/US-VT`) keeps its split, staging, database and
    log apart from the world build. subnational1.csv still comes from the
    default data dir when `path` has none."""
    global DATA_DIR, RAW_DIR, SPLIT_DIR, SPLIT_DONE_MARKER, TEMP_DIR, COMBINED_STAGING
    global COMBINED_NEW, COMBINED_LIVE, COMBINED_OLD, FAILED_LOG, SUBNATIONAL1_CSV
    global SYNTHETIC_DIR, SYNTHETIC_DONE_MARKER, PIPELINE_LOG
    default_subnational1 = SUBNATIONAL1_CSV
    DATA_DIR = Path(path)
    RAW_DIR = DATA_DIR / "raw"
    SPLIT_DIR = RAW_DIR / "split"
    SPLIT_DONE_MARKER = SPLIT_DIR / "_SUCCESS"
    TEMP_DIR = DATA_DIR / "tmp"
    COMBINED_STAGING = DATA_DIR / "combined_staging.duckdb"
    COMBINED_NEW = DATA_DIR / "combined_new.duckdb"
    COMBINED_LIVE = DATA_DIR / "combined.duckdb"
    COMBINED_OLD = DATA_DIR / "combined_old.duckdb"
    FAILED_LOG = DATA_DIR / "failed_regions.txt"
    SUBNATIONAL1_CSV = DATA_DIR / "subnational1.csv"
    if not SUBNATIONAL1_CSV.exists():
        SUBNATIONAL1_CSV = default_subnational1
    SYNTHETIC_DIR = DATA_DIR / "synthetic"
    SYNTHETIC_DONE_MARKER = SYNTHETIC_DIR / "_SUCCESS"
    PIPELINE_LOG = DATA_DIR / "pipeline.log"


def world_download_url(release: str) -> str:
    return f"https://download.ebird.org/ebd/prepackaged/ebd_{release}.tar"


def log_download_instructions(release, archive_path):
    for link, target in broken_links(release).items():
        log.error(f"{link} links to {target}, which doesn't exist. Make the link again with "
                  "the file's real path (on WSL, Windows files are under /mnt/c/Users/...).")
    if Path("data") != DATA_DIR:
        log.error(f"No observations file at {RAW_DIR}/ebd_{release}.txt (or .txt.gz). For a "
                  "test run, link or copy the state's EBD observations file there.")
        return
    log.error(f"No {archive_path.name}, extracted world file, or completed split "
              f"in {RAW_DIR}. Download the world tar first:")
    log.error("  1. Log into eBird in your browser and start downloading the world "
              "EBD file from your download page.")
    log.error("  2. Copy the download's link (Chrome: Ctrl+J, right-click, Copy link "
              "address), then cancel it.")
    log.error(f"  3. wget -c -O {archive_path} '<copied link>'")
    log.error(f"     If that saves a login page, add --header='Cookie: <your browser's "
              f"cookie>' and use {world_download_url(release)}")
    log.error("     Re-run the same wget command to resume if it drops.")


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def extract_tar(archive_path, extract_dir):
    """Extract tar archive, flattening directory structure. Deletes tar when done."""
    archive_path = Path(archive_path)
    extract_dir = Path(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    log.info(f"Extracting {archive_path}...")
    with tarfile.open(archive_path) as tf:
        members = tf.getmembers()
        log.info(f"  Archive contains {len(members)} entries")
        for member in members:
            if member.isfile():
                member.name = os.path.basename(member.name)
                tf.extract(member, extract_dir, filter="data")
                log.info(f"  Extracted: {member.name}")

    archive_path.unlink()
    log.info("Deleted tar to reclaim disk space")




# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------

def world_file_in_tar(archive_path, release):
    """The world observations file inside the downloaded tar, to read without
    extracting it: that would copy ~200 GB and need twice the disk space. None if
    it isn't in there as a .gz or can't be read that way here (see fdp.open_ebd)."""
    try:
        from world_reader import gz_in_tar
    except ImportError as e:
        log.warning(f"Extracting the tar first, which is slower: {e}")
        return None
    return gz_in_tar(archive_path, f"ebd_{release}.txt.gz")


def find_world_file(release):
    """The extracted world observations file: prefer an already-decompressed
    .txt (DuckDB parses it in parallel), else read the .gz directly - which
    avoids writing ~800 GB of decompressed text to disk."""
    for suffix in (".txt", ".txt.gz"):
        path = RAW_DIR / f"ebd_{release}{suffix}"
        if path.exists():
            return path
    return None


def sampling_file_names(release):
    """Names the sampling event file can have in RAW_DIR: the world download's
    (ebd_sampling_<release>) and the one a test run links (ebd_<release>_sampling)."""
    return [f"{stem}{suffix}" for stem in (f"ebd_sampling_{release}", f"ebd_{release}_sampling")
            for suffix in (".txt", ".txt.gz")]


def sampling_file_in_tar(archive_path, release):
    """The sampling event file inside its downloaded tar, to read without
    extracting it, like world_file_in_tar. None if it isn't in there as a .gz or
    can't be read that way here."""
    try:
        from world_reader import gz_in_tar
    except ImportError as e:
        log.warning(f"Extracting the sampling event tar first, which is slower: {e}")
        return None
    return gz_in_tar(archive_path, f"ebd_sampling_{release}.txt.gz")


def find_sampling_file(release):
    """The sampling event file (one row per checklist, incomplete ones too), which
    hotspot_checklists is built from, or None. Read straight from its tar when the
    tar is there (see sampling_file_in_tar), else the extracted file."""
    archive = RAW_DIR / f"ebd_sampling_{release}.tar"
    # The tar comes first: with it still here, an extracted file next to it may
    # be from an extraction that didn't finish (that deletes the tar).
    if archive.exists():
        in_tar = sampling_file_in_tar(archive, release)
        if in_tar is not None:
            return in_tar
        extract_tar(archive, RAW_DIR)
    for name in sampling_file_names(release):
        if (RAW_DIR / name).exists():
            return RAW_DIR / name
    return None


def log_sampling_instructions(release):
    names = sampling_file_names(release)
    log.error(f"No sampling event file in {RAW_DIR} ({names[0]}, {names[2]} or .txt.gz). "
              "hotspot_checklists is built from it, incomplete checklists included.")
    if Path("data") != DATA_DIR:
        log.error(f"  For a test run, link the state's ..._sampling.txt (it comes with the "
                  f"observations file) to {RAW_DIR / names[2]}.")
    else:
        log.error(f"  Download it from eBird's download page with the world file: it's the "
                  f"separate Sampling Event Data download, ebd_sampling_{release}.tar. Put "
                  f"the tar or the extracted file in {RAW_DIR}.")
    log.error("  Or pass --no-effort to build without hotspot_checklists.")


def broken_links(release):
    """Links in RAW_DIR named like the world file whose target doesn't exist,
    as {link: target}. A link made with a path that isn't there (on WSL, say,
    ~/Downloads instead of /mnt/c/Users/<name>/Downloads) looks like a missing
    file otherwise."""
    links = {}
    for suffix in (".txt", ".txt.gz"):
        path = RAW_DIR / f"ebd_{release}{suffix}"
        if path.is_symlink() and not path.exists():
            links[path] = os.readlink(path)
    return links


# The observations file has these columns; the sampling event file
# (..._sampling.txt) has the checklists without them.
OBSERVATION_COLUMNS = ("COMMON NAME", "OBSERVATION COUNT")


def observation_file_problem(path):
    """Why `path` isn't an EBD observations file, or None when it looks like one."""
    opener = gzip.open if str(path).endswith(".gz") else open
    try:
        if isinstance(path, Path | str):
            with opener(path, "rt", encoding="utf-8", errors="replace") as f:
                header = f.readline().rstrip("\r\n").split("\t")
        else:
            from world_reader import header as gz_header
            header = gz_header(path)
    except OSError as e:
        return f"{path} can't be read: {e}"
    missing = [c for c in OBSERVATION_COLUMNS if c not in header]
    if not missing:
        return None
    if "SAMPLING EVENT IDENTIFIER" in header:
        return (f"{path} looks like the sampling event file (checklists without species). "
                "Use the observations file: the one without _sampling in its name.")
    return f"{path} isn't an EBD observations file: its header has no {', '.join(missing)}."


def _duckdb_scratch(memory_limit):
    con = duckdb.connect()
    fdp.configure(con, memory_limit, str(TEMP_DIR))
    con.execute("PRAGMA enable_print_progress_bar;")
    return con


def _sql_str(value):
    return "'" + str(value).replace("'", "''") + "'"


def _copy_partitioned(con, source_sql, column, out_dir, write_partition_columns=True):
    con.execute(f"""
        COPY ({source_sql}) TO '{out_dir}' (
            FORMAT parquet,
            COMPRESSION zstd,
            PARTITION_BY ({column}),
            WRITE_PARTITION_COLUMNS {str(write_partition_columns).lower()}
        )
    """)


def large_values(con, source_sql, column):
    """Non-null values of `column` with more than LARGE_PARTITION_ROWS rows."""
    return [v for (v,) in con.execute(f"""
        SELECT {column} FROM ({source_sql}) WHERE {column} IS NOT NULL
        GROUP BY 1 HAVING count(*) > {LARGE_PARTITION_ROWS} ORDER BY 1
    """).fetchall()]


def _write_bucket(con, bucket, column, scratch):
    """Write a first-pass bucket's rows to `scratch`, hive-partitioned by `column`."""
    # COLUMNS(...) rather than EXCLUDE: buckets written before the first
    # pass stopped storing _bucket still have the column.
    source = (f"SELECT COLUMNS(c -> c <> '_bucket') FROM "
              f"read_parquet('{bucket}/*.parquet', hive_partitioning = false)")
    large = large_values(con, source, column)
    rest = source
    if large:
        in_list = ", ".join(_sql_str(v) for v in large)
        rest = f"{source} WHERE {column} IS NULL OR {column} NOT IN ({in_list})"
    _copy_partitioned(con, rest, column, scratch)
    scratch.mkdir(parents=True, exist_ok=True)  # absent if `rest` was empty
    for value in large:
        log.info(f"    {column}={value}: large, written on its own")
        part = scratch / f"{column}={value}"
        part.mkdir()
        con.execute(f"""
            COPY ({source} WHERE {column} = {_sql_str(value)})
            TO '{part / "data_0.parquet"}' (FORMAT parquet, COMPRESSION zstd)
        """)


def partition_to_parquet(con, source, column, out_dir, resume=False, own_partitions=(),
                         own_by=None):
    """Write a source to out_dir as Parquet, hive-partitioned by `column`.

    source: a context manager giving the SQL to read, as fdp.open_ebd does. It is
    read once, and not entered when resuming after the first pass.

    Done in two passes so no write has more than a few dozen partitions open:
    first into PARTITION_BUCKETS buckets by hash(column), then each bucket into
    its own partitions. Each bucket is written to a scratch dir and moved into
    out_dir only once complete, so a crash never leaves a partial partition.

    Values in own_partitions (known-large ones) get a first-pass partition of
    their own, which the second pass moves into place without rewriting it. With
    own_by (a column such as state_code), they instead get
    LARGE_COUNTRY_STATE_BUCKETS first-pass partitions by hash(own_by), and the
    second pass writes each value's rows partitioned by own_by inside its
    partition (country_code=US/state_code=US-VT/), so it never needs splitting
    by own_by again.

    resume=True keeps the buckets of a finished first pass across runs (the
    world split's first pass reads the whole .gz and takes hours); only buckets
    not yet moved into out_dir are redone. Use it only when the source is the
    same on every run.
    """
    out_dir = Path(out_dir)
    bucket_dir = out_dir.with_name(out_dir.name + "_buckets")
    first_pass_done = bucket_dir / "_SUCCESS"

    if resume and first_pass_done.exists():
        log.info(f"  Resuming from first-pass buckets in {bucket_dir}")
    else:
        for d in (out_dir, bucket_dir):
            if d.exists():
                shutil.rmtree(d)
        bucket_expr = f"'b' || CAST(hash({column}) % {PARTITION_BUCKETS} AS VARCHAR)"
        if own_partitions:
            in_list = ", ".join(_sql_str(v) for v in own_partitions)
            own_expr = f"'v_' || {column}"
            if own_by:
                own_expr += (f" || '_' || CAST(hash({own_by}) % {LARGE_COUNTRY_STATE_BUCKETS} "
                             "AS VARCHAR)")
            bucket_expr = (f"CASE WHEN {column} IN ({in_list}) THEN {own_expr} "
                           f"ELSE {bucket_expr} END")
        log.info(f"  Pass 1/2: {PARTITION_BUCKETS} buckets by hash({column})"
                 + (f", plus own partitions for {', '.join(own_partitions)}"
                    if own_partitions else ""))
        with source as source_sql:
            _copy_partitioned(
                con, f"SELECT *, {bucket_expr} AS _bucket FROM ({source_sql})",
                "_bucket", bucket_dir, write_partition_columns=False,
            )
        # Only after the block: leaving it raises if the file couldn't be read whole.
        bucket_dir.mkdir(parents=True, exist_ok=True)  # absent if the source was empty
        first_pass_done.touch()

    out_dir.mkdir(parents=True, exist_ok=True)
    buckets = sorted(bucket_dir.glob("_bucket=*"))
    for i, bucket in enumerate(buckets, 1):
        own_prefix = "_bucket=v_"
        scratch = bucket_dir / f"_writing_{bucket.name}"
        if scratch.exists():
            shutil.rmtree(scratch)
        if bucket.name.startswith(own_prefix) and own_by and "_" in bucket.name[len(own_prefix):]:
            value = bucket.name[len(own_prefix):].rsplit("_", 1)[0]
            log.info(f"  Pass 2/2: bucket {i}/{len(buckets)} ({column}={value}, by {own_by})")
            _write_bucket(con, bucket, own_by, scratch)
            # Each state is in one bucket, so a state already at the target came
            # from an earlier, interrupted attempt at this same bucket.
            target = out_dir / f"{column}={value}"
            target.mkdir(parents=True, exist_ok=True)
            for part in scratch.iterdir():
                if (target / part.name).exists():
                    shutil.rmtree(target / part.name)
                part.rename(target / part.name)
            shutil.rmtree(scratch)
            shutil.rmtree(bucket)
            continue
        if bucket.name.startswith(own_prefix):
            value = bucket.name[len(own_prefix):]
            log.info(f"  Pass 2/2: bucket {i}/{len(buckets)} ({column}={value}, moved as is)")
            target = out_dir / f"{column}={value}"
            if target.exists():
                shutil.rmtree(target)
            bucket.rename(target)
            continue
        log.info(f"  Pass 2/2: bucket {i}/{len(buckets)}")
        _write_bucket(con, bucket, column, scratch)
        # Buckets hold disjoint values, so anything already at the target came
        # from an earlier, interrupted attempt at this same bucket.
        for part in scratch.iterdir():
            target = out_dir / part.name
            if target.exists():
                shutil.rmtree(target)
            part.rename(target)
        shutil.rmtree(scratch)
        shutil.rmtree(bucket)
    shutil.rmtree(bucket_dir)


def release_year(release):
    """relOct-2026 -> 2026: the latest year in that release's data."""
    return int(release[-4:])


def build_synthetic_stage(config, geocode_url, memory_limit):
    """Cluster personal locations across the whole split into synthetic
    hotspots (see synthetic_hotspots.py). Runs before any region is processed,
    because every region reads its mapping."""
    if SYNTHETIC_DONE_MARKER.exists():
        log.info(f"Synthetic hotspots already built in {SYNTHETIC_DIR}")
        return
    if get_processed_regions(COMBINED_STAGING):
        raise SystemExit(
            f"{COMBINED_STAGING} already has processed regions but {SYNTHETIC_DIR} is not "
            "complete. Delete the staging DB to rebuild with synthetic hotspots, or pass "
            "--no-synthetic.")
    source = (f"SELECT * FROM read_parquet('{SPLIT_DIR}/**/*.parquet', "
              f"hive_partitioning = false) WHERE true {fdp.protocol_filter()}")
    geocoder = syn.nominatim_geocoder(geocode_url) if geocode_url else None
    syn.build_synthetic_hotspots(source, SYNTHETIC_DIR, config, geocoder,
                                 memory_limit=memory_limit, temp_dir=str(TEMP_DIR))
    SYNTHETIC_DONE_MARKER.touch()


def check_split_columns(con, regions):
    """Stop with instructions if a completed split predates a column the
    pipeline needs (a split from before the region tables held hotspot rows
    only, so it can't be patched up)."""
    if not regions:
        return
    _, part, _ = regions[0]
    columns = {c[0] for c in con.execute(
        f"SELECT * FROM read_parquet('{part}/**/*.parquet', hive_partitioning = false) LIMIT 0"
    ).description}
    missing = [c for c in fdp.REQUIRED_SOURCE_COLUMNS if c not in columns]
    if missing:
        log.error(f"The split in {SPLIT_DIR} has no {', '.join(missing)} column: it was "
                  "written by an older version of the pipeline.")
        log.error(f"Delete {SPLIT_DIR} and {COMBINED_STAGING} and re-run to split the world "
                  "file again.")
        sys.exit(1)


def list_partitions(con, parent_dir, column, parent_code=None):
    """[(region_code, partition_dir, row_count)] for a hive-partitioned dir."""
    regions = []
    for part in sorted(Path(parent_dir).glob(f"{column}=*")):
        code = part.name.split("=", 1)[1]
        if code in ("", "NULL", "__HIVE_DEFAULT_PARTITION__"):
            # Keep codes unique across parents in processed_regions
            code = f"{parent_code or 'XX'}-unknown"
        rows = con.execute(
            f"SELECT COALESCE(SUM(num_rows), 0) FROM parquet_file_metadata('{part}/**/*.parquet')"
        ).fetchone()[0]
        regions.append((code, part, rows))
    return regions


def split_world_file(world_file, memory_limit):
    """Split the world file into per-country Parquet partitions under SPLIT_DIR.

    Observation filters and column projection (see fdp.ebd_source_sql) are
    applied here, so the split is a small fraction of the raw file and later
    stages read only what they need. A marker file records completion so an
    interrupted split is redone rather than mistaken for a finished one.
    """
    log.info(f"Splitting {world_file} by country into Parquet...")
    start = time.time()
    con = _duckdb_scratch(memory_limit)
    try:
        partition_to_parquet(
            con, fdp.open_ebd(con, world_file), "country_code", SPLIT_DIR,
            resume=True, own_partitions=LARGE_COUNTRIES, own_by="state_code",
        )
        SPLIT_DONE_MARKER.touch()
        regions = list_partitions(con, SPLIT_DIR, "country_code")
    finally:
        con.close()
    total = sum(rows for _, _, rows in regions)
    log.info(
        f"Split complete in {(time.time() - start) / 60:.0f} minutes: "
        f"{total:,} observations across {len(regions)} countries"
    )
    return regions


# ---------------------------------------------------------------------------
# Staging DB management
# ---------------------------------------------------------------------------

def init_staging_db(db_path, release):
    """Create staging tables if needed; refuse to resume a different release."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute(fdp.STAGING_SCHEMA.format(prefix=""))
        con.execute("""
            CREATE TABLE IF NOT EXISTS processed_regions (
                region_code TEXT PRIMARY KEY,
                processed_at TIMESTAMP,
                hotspot_count BIGINT,
                wilson_row_count BIGINT
            );
            CREATE TABLE IF NOT EXISTS staging_info (release VARCHAR);
        """)
        row = con.execute("SELECT release FROM staging_info").fetchone()
        if row is None:
            con.execute("INSERT INTO staging_info VALUES (?)", [release])
        elif row[0] != release:
            raise SystemExit(
                f"{db_path} holds partial results for {row[0]}, not {release}. "
                "Delete it to start over."
            )
        listed = {f for (f,) in con.execute("SELECT file FROM count_files").fetchall()}
    finally:
        con.close()
    # Count files of a region that was cut off, or of a staging DB since deleted.
    for file in fdp.staged_counts_dir(db_path).glob("*.parquet"):
        if file.name not in listed:
            file.unlink()


def get_processed_regions(db_path):
    """Return set of region codes already processed in the staging DB."""
    if not os.path.exists(db_path):
        return set()
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        tables = {r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
        ).fetchall()}
        if "processed_regions" not in tables:
            return set()
        rows = con.execute("SELECT region_code FROM processed_regions").fetchall()
        # A batch of counties is recorded as "US-VT-001,US-VT-003".
        return {code for (codes,) in rows for code in codes.split(",")}
    finally:
        con.close()


def record_success(db_path, region_code, stats):
    """Record a successfully processed region in the metadata table."""
    with fdp.STAGING_LOCK:
        con = duckdb.connect(str(db_path))
        con.execute("""
            INSERT OR REPLACE INTO processed_regions
            (region_code, processed_at, hotspot_count, wilson_row_count)
            VALUES (?, current_timestamp, ?, ?)
        """, [region_code, stats.get("hotspots", 0), stats.get("wilson_rows", 0)])
        con.close()


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------

def process_region(region_code, data_path, memory_limit, options=None):
    """Run the frequency pipeline for one region. Returns stats or None.

    options: extra run_pipeline arguments (latest_year, synthetic_members_path,
    exclude_exotic, and for part of a region, where)."""
    try:
        stats = fdp.run_pipeline(
            region_code=region_code,
            input_path=str(data_path),
            combined_db_path=str(COMBINED_STAGING),
            memory_limit=memory_limit,
            temp_dir=str(TEMP_DIR),
            **(options or {}),
        )
        return stats
    except Exception as e:
        log.error(f"Pipeline failed for {region_code}: {e}")
        return None


def log_failure(region_code, reason):
    """Append a failed region to the failure log."""
    with open(FAILED_LOG, "a") as f:
        f.write(f"{region_code}\t{datetime.now().isoformat()}\t{reason}\n")


@dataclass(frozen=True)
class Batch:
    """Counties of a region too large to process in one go, done together."""
    codes: tuple[str, ...]  # as recorded in processed_regions
    column: str  # county_code, or state_code for rows without a county
    values: tuple[str | None, ...]
    rows: tuple[int, ...]  # of each

    def where(self):
        named = ", ".join(_sql_str(v) for v in self.values if v is not None)
        any_of = ([f"{self.column} IN ({named})"] if named else []) + (
            [f"NULLIF({self.column}, '') IS NULL"] if None in self.values else [])
        return f"({' OR '.join(any_of)})" + (
            "" if self.column == "county_code" else " AND NULLIF(county_code, '') IS NULL")

    def halves(self):
        mid = len(self.codes) // 2
        return [Batch(self.codes[s], self.column, self.values[s], self.rows[s])
                for s in (slice(mid), slice(mid, None))]


def county_batches(con, path, region_code, max_rows, already_done=()):
    """Group a region's counties into batches of at most max_rows rows (a bigger
    county is one on its own), leaving out those in already_done. Rows without a
    county are grouped by state instead, as "<state>-unknown".

    Each batch reads the region's files and skips the other counties' rows, which
    takes far less time than writing the region out by county first."""
    rows = con.execute(f"""
        SELECT NULLIF(county_code, '') AS county, NULLIF(state_code, '') AS state, COUNT(*)
        FROM read_parquet('{path}/**/*.parquet') GROUP BY ALL ORDER BY 1, 2
    """).fetchall()
    counties: dict[str | None, tuple[str, int]] = {}
    stateless: dict[str | None, tuple[str, int]] = {}
    for county, state, n in rows:
        if state in already_done:  # a whole state, by an older version
            continue
        if county:
            counties[county] = (county, counties.get(county, (county, 0))[1] + n)
        else:
            stateless[state] = (f"{state or region_code}-unknown", n)
    batches = []
    for column, found in (("county_code", counties), ("state_code", stateless)):
        left = sorted(((n, code, value) for value, (code, n) in found.items()
                       if code not in already_done), key=lambda u: (-u[0], u[1]))
        groups = [[u] for u in left if u[0] > max_rows]
        left = left[len(groups):]
        groups += _even_groups(left, max_rows)
        batches += [Batch(tuple(code for _, code, _ in g), column,
                          tuple(value for *_, value in g), tuple(n for n, *_ in g))
                    for g in groups]
    return batches


def _even_groups(units, max_rows):
    """(rows, ...) tuples, biggest first, in as few groups of at most max_rows rows
    as putting each into the emptiest group allows."""
    bins = math.ceil(sum(u[0] for u in units) / max_rows)
    while True:
        groups: list[list[tuple]] = [[] for _ in range(bins)]
        heap = [(0, i) for i in range(bins)]
        for unit in units:
            size, i = heapq.heappop(heap)
            groups[i].append(unit)
            heapq.heappush(heap, (size + unit[0], i))
        if all(size <= max_rows for size, _ in heap):
            return groups
        bins += 1


class RegionFormatter(logging.Formatter):
    """Starts each line logged by a region running beside others with its code."""

    def formatMessage(self, record):
        name = record.threadName or ""
        if name.startswith("region "):
            record.message = f"  [{name.removeprefix('region ')}]{record.message}"
        return super().formatMessage(record)


def process_side_by_side(regions, memory_limit, parallel, options):
    """Process small regions, `parallel` at a time on an equal share of the
    memory and cores each. Returns (stats, regions that failed)."""
    share = {**(options or {}), "threads": max(1, (os.cpu_count() or 1) // parallel)}
    share_limit = syn.share_of(memory_limit, 1 / parallel)

    def run(region):
        code, path, rows = region
        threading.current_thread().name = f"region {code}"
        start = time.time()
        stats = process_region(code, path, share_limit, share)
        if stats:
            record_success(COMBINED_STAGING, code, stats)
            shutil.rmtree(path, ignore_errors=True)
            log.info(f" {rows:,} rows: {stats['hotspots']} hotspots, "
                     f"{stats['wilson_rows']:,} count rows ({time.time() - start:.0f}s)")
        return stats

    with ThreadPoolExecutor(parallel) as pool:
        results = list(pool.map(run, regions))
    totals = {k: sum(stats[k] for stats in results if stats)
              for k in ("hotspots", "wilson_rows")}
    return totals, [r for r, stats in zip(regions, results, strict=True) if not stats]


def process_in_batches(region_code, path, memory_limit, max_rows, options, already_done,
                       indent=""):
    """Process a region too large to do in one go, a few counties at a time. A
    batch that fails is tried again in halves, down to single counties.
    Returns (stats, failed codes)."""
    con = _duckdb_scratch(memory_limit)
    try:
        batches = county_batches(con, path, region_code, max_rows, already_done)
    finally:
        con.close()
    totals = {"hotspots": 0, "wilson_rows": 0}
    failed = []
    queue = deque(batches)
    done = 0
    while queue:
        batch = queue.popleft()
        done += 1
        label = batch.codes[0] if len(batch.codes) == 1 else f"{region_code} batch {done}"
        log.info(f"{indent}[{done}/{done + len(queue)}] {label} ({len(batch.codes)} "
                 f"{'county' if len(batch.codes) == 1 else 'counties'}, "
                 f"{sum(batch.rows):,} rows): processing...")
        start = time.time()
        stats = process_region(label.replace(" ", "-"), path, memory_limit,
                               {**(options or {}), "where": batch.where()})
        elapsed = time.time() - start
        if stats:
            record_success(COMBINED_STAGING, ",".join(batch.codes), stats)
            for k in totals:
                totals[k] += stats[k]
            log.info(f"{indent}  {label}: {stats['hotspots']} hotspots, "
                     f"{stats['wilson_rows']:,} count rows ({elapsed:.0f}s)")
        elif len(batch.codes) > 1:
            log.warning(f"{indent}  {label} failed ({elapsed:.0f}s): trying it in halves")
            queue.extendleft(reversed(batch.halves()))
        else:
            log_failure(label, "pipeline_failed")
            failed.append(label)
            log.error(f"{indent}  {label}: FAILED ({elapsed:.0f}s)")
    return totals, failed


def process_regions(regions, memory_limit, max_rows, depth=0, options=None,
                    parallel=DEFAULT_PARALLEL_REGIONS):
    """Process [(code, partition_dir, rows)], oversized ones in parts.

    Small regions go first, several at a time; one that fails there is tried
    again on its own, with all the memory.

    Records each processed leaf region, skips ones already recorded (resume),
    and deletes each partition once handled. Returns (stats, failed_codes).
    """
    already_done = get_processed_regions(COMBINED_STAGING)
    totals = {"hotspots": 0, "wilson_rows": 0}
    failed = []
    indent = "  " * (depth + 1)

    def started(code):
        """Whether an earlier run did some of this region's states or counties: the
        rest then has to be done in parts too, whatever max_rows is now."""
        return any(d.startswith(f"{code}-") for d in already_done)

    small = [r for r in regions if r[0] not in already_done and r[2] <= max_rows // parallel
             and not started(r[0])]
    if parallel > 1 and len(small) > 1:
        log.info(f"{indent}{len(small)} small regions, {parallel} at a time...")
        totals, retry = process_side_by_side(small, memory_limit, parallel, options)
        finished = {r[0] for r in small} - {r[0] for r in retry}
        regions = [r for r in regions if r[0] not in finished]

    for i, (code, path, rows) in enumerate(regions, 1):
        prefix = f"{indent}[{i}/{len(regions)}] {code} ({rows:,} rows)"
        if code in already_done:
            log.info(f"{prefix}: already processed, skipping")
            shutil.rmtree(path, ignore_errors=True)
            continue

        start = time.time()
        presplit = depth == 0 and any(Path(path).glob("state_code=*"))
        in_parts = rows > max_rows or started(code)
        if in_parts and presplit:
            # The world split already wrote this country by state: process its
            # states, each from its own files.
            column = "state_code"
            log.info(f"{prefix}: processing it by state")
            con = duckdb.connect()
            try:
                sub_regions = list_partitions(con, path, column, parent_code=code)
            finally:
                con.close()
            sub_stats, sub_failed = process_regions(sub_regions, memory_limit, max_rows,
                                                    depth + 1, options, parallel)
            if not sub_failed:
                shutil.rmtree(path, ignore_errors=True)
            totals["hotspots"] += sub_stats["hotspots"]
            totals["wilson_rows"] += sub_stats["wilson_rows"]
            failed.extend(sub_failed)
            continue
        if in_parts:
            log.info(f"{prefix}: processing it in batches of counties")
            try:
                sub_stats, sub_failed = process_in_batches(
                    code, path, memory_limit, max_rows, options, already_done, indent + "  ")
            except Exception as e:
                log.error(f"{indent}Failed to list the counties of {code}: {e}")
                log_failure(code, "listing_counties_failed")
                failed.append(code)
                continue
            if not sub_failed:
                shutil.rmtree(path, ignore_errors=True)
            totals["hotspots"] += sub_stats["hotspots"]
            totals["wilson_rows"] += sub_stats["wilson_rows"]
            failed.extend(sub_failed)
            continue

        log.info(f"{prefix}: processing...")
        stats = process_region(code, path, memory_limit, options)
        elapsed = time.time() - start
        if stats:
            record_success(COMBINED_STAGING, code, stats)
            totals["hotspots"] += stats["hotspots"]
            totals["wilson_rows"] += stats["wilson_rows"]
            log.info(f"{indent}  {code}: {stats['hotspots']} hotspots, "
                     f"{stats['wilson_rows']:,} count rows ({elapsed:.0f}s)")
            shutil.rmtree(path, ignore_errors=True)
        else:
            log_failure(code, "pipeline_failed")
            failed.append(code)
            log.error(f"{indent}  {code}: FAILED ({elapsed:.0f}s)")

    return totals, failed


# ---------------------------------------------------------------------------
# Finalize + swap
# ---------------------------------------------------------------------------

def check_taxonomy_coverage(db_path):
    """Warn about observed names missing from the taxonomy - a sign the EBD
    release and the eBird API taxonomy are on different versions."""
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        missing = con.execute("""
            SELECT common_name FROM taxa
            WHERE common_name NOT IN (SELECT common_name FROM species)
            ORDER BY common_name
        """).fetchall()
    finally:
        con.close()
    if missing:
        names = ", ".join(r[0] for r in missing[:20])
        log.warning(f"{len(missing)} observed taxa are not in the eBird taxonomy: {names}"
                    + (" ..." if len(missing) > 20 else ""))
        log.warning("If this is more than a handful, check that the EBD release and "
                    "the eBird API taxonomy are the same version.")
    else:
        log.info("All observed taxa found in the eBird taxonomy.")


def finalize(release, memory_limit, build_info=None):
    """Build combined_new.duckdb from staging, then add the current taxonomy.
    build_info is extra dataset_info (how the build was configured)."""
    if not COMBINED_STAGING.exists():
        log.error(f"{COMBINED_STAGING} does not exist; nothing to finalize.")
        sys.exit(1)
    log.info(f"Finalizing {COMBINED_STAGING} -> {COMBINED_NEW}...")
    start = time.time()
    fdp.finalize_database(
        COMBINED_STAGING, COMBINED_NEW, memory_limit=memory_limit, temp_dir=str(TEMP_DIR),
        dataset_info={"release": release, **(build_info or {})},
        subnational1_csv=SUBNATIONAL1_CSV,
    )
    log.info(f"Finalize took {(time.time() - start) / 60:.0f} minutes")

    # The taxonomy is fetched fresh rather than copied from the live DB:
    # in a taxonomy-update year the old species table no longer matches.
    try:
        fetch_taxonomy(COMBINED_NEW, load_api_key())
        check_taxonomy_coverage(COMBINED_NEW)
    except Exception as e:
        log.error(f"Taxonomy fetch failed: {e}")
        log.error(f"Run `python fetch_taxonomy.py {COMBINED_NEW}` before swapping.")


def swap_databases(live_dir=None):
    """Move combined_new.duckdb to <live_dir>/combined.duckdb, keeping the old
    one as <live_dir>/combined_old.duckdb.

    live_dir may be on another filesystem than data/ (e.g. the pipeline runs on
    an attached volume while the app serves from the root disk); the new DB is
    then copied across, which needs its size free in live_dir.
    """
    live_dir = Path(live_dir) if live_dir else DATA_DIR
    live, old = live_dir / COMBINED_LIVE.name, live_dir / COMBINED_OLD.name
    if not COMBINED_NEW.exists():
        log.error(f"{COMBINED_NEW} does not exist, nothing to swap.")
        sys.exit(1)

    log.info("Swapping databases...")
    if live.exists():
        if old.exists():
            old.unlink()
        live.rename(old)
        log.info(f"  {live} -> {old}")

    shutil.move(COMBINED_NEW, live)
    log.info(f"  {COMBINED_NEW} -> {live}")
    # Staging is only needed to re-run finalize; once swapped, drop it so the
    # next release starts clean.
    fdp.remove_staging(COMBINED_STAGING)
    log.info("Swap complete. Restart the Docker container to pick up the new DB.")
    log.info(f"Once verified, delete {old} to reclaim disk space.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Automated eBird world data pipeline")
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="Use this directory instead of data/ for everything the run "
                             "reads and writes, as for a test run on one state's file "
                             "(put it at DIR/raw/ebd_<release>.txt)")
    parser.add_argument("--release",
                        help="EBD release to build, e.g. relOct-2026 (required unless "
                             "--swap-only)")
    # Kept so old commands still parse: there's no download step any more,
    # and extraction runs only if the tar is present.
    parser.add_argument("--skip-download", "--skip-extract", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--swap-only", action="store_true",
                        help="Only swap combined_new.duckdb -> combined.duckdb")
    parser.add_argument("--live-dir",
                        help="Directory holding the served combined.duckdb, for "
                             f"--swap-only (default: {DATA_DIR})")
    parser.add_argument("--hotspots-only", metavar="DB", nargs="?", const=str(COMBINED_NEW),
                        help="Only rerun the small stages in DB: counties for hotspots eBird "
                             "left without one, and the regions tables with major regions "
                             f"(default: {COMBINED_NEW}); stop the app first if DB is the "
                             "one it serves")
    parser.add_argument("--finalize-only", "--sort-only", action="store_true",
                        help="Only rebuild combined_new.duckdb from the staging DB")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what regions would be processed, then exit")
    parser.add_argument("--memory", default=DEFAULT_MEMORY_LIMIT,
                        help=f"DuckDB memory limit (default: {DEFAULT_MEMORY_LIMIT})")
    parser.add_argument("--max-region-rows", type=int, default=DEFAULT_MAX_REGION_ROWS,
                        help="Subdivide regions with more observations than this "
                             f"(default: {DEFAULT_MAX_REGION_ROWS:,})")
    parser.add_argument("--parallel-regions", type=int, default=DEFAULT_PARALLEL_REGIONS,
                        help="Process small regions this many at a time, sharing --memory "
                             "(default: %(default)s)")
    parser.add_argument("--no-synthetic", action="store_true",
                        help="Don't build synthetic hotspots from personal locations")
    parser.add_argument("--overlap-rule", choices=syn.OVERLAP_RULES,
                        default=syn.SyntheticConfig.overlap_rule,
                        help="Synthetic clusters near a real hotspot: keep them separate, "
                             "or discard them "
                             f"(default: {syn.SyntheticConfig.overlap_rule})")
    parser.add_argument("--geocode-url",
                        help="Nominatim-compatible /reverse URL for naming synthetic hotspots "
                             "no typed name fits (default: name them by coordinates)")
    parser.add_argument("--hotspot-km", type=float, default=syn.SyntheticConfig.hotspot_km,
                        help="Before clustering, add each personal location this close to a real "
                             "hotspot to it; 0 turns this off (default: %(default)s)")
    parser.add_argument("--hotspot-name-km", type=float,
                        default=syn.SyntheticConfig.hotspot_name_km,
                        help="Also add locations this close whose name shares a rare, local word "
                             "with the hotspot's (default: %(default)s, off)")
    parser.add_argument("--hotspot-density-pins", type=int,
                        default=syn.SyntheticConfig.hotspot_density_pins,
                        help="Shrink --hotspot-km where locations are dense, to about what would "
                             "hold this many; 0 turns this off (default: %(default)s)")
    parser.add_argument("--cleanup-km", type=float, default=syn.SyntheticConfig.cleanup_km,
                        help="After clustering, move locations closer to a real hotspot than to "
                             "their cluster, or in no kept cluster, to a real hotspot within this "
                             "distance; 0 turns this off (default: %(default)s)")
    parser.add_argument("--max-observer-share", type=float,
                        default=syn.SyntheticConfig.max_observer_share,
                        help="Drop a synthetic hotspot if one observer logged more than this share "
                             "of its checklists; 1 turns this off (default: %(default)s)")
    parser.add_argument("--solo-observer-share", action=argparse.BooleanOptionalAction,
                        default=syn.SyntheticConfig.solo_observer_share,
                        help="Count only an observer's checklists without company towards "
                             "--max-observer-share, not shared ones (default: %(default)s)")
    parser.add_argument("--home-checklists", type=int,
                        default=syn.SyntheticConfig.home_checklists,
                        help="Leave out personal locations with at least this many checklists, "
                             "nearly all of them one observer's stationary counts; 0 turns this "
                             "off (default: %(default)s)")
    parser.add_argument("--workers", type=int, default=syn.SyntheticConfig.workers,
                        help="Processes for clustering synthetic hotspots")
    parser.add_argument("--no-effort", action="store_true",
                        help="Leave hotspot_checklists empty, so no sampling event file is "
                             "needed")
    parser.add_argument("--exclude-exotic", default=",".join(DEFAULT_EXCLUDE_EXOTIC),
                        help="Comma-separated eBird exotic codes to drop (X escapee, "
                             "P provisional, N naturalized); empty keeps all "
                             f"(default: {','.join(DEFAULT_EXCLUDE_EXOTIC) or 'none'})")
    args = parser.parse_args()

    if not args.swap_only and not args.hotspots_only:
        if not args.release:
            parser.error("--release is required (e.g. --release relOct-2026)")
        if not RELEASE_PATTERN.match(args.release):
            parser.error(f"--release should look like relOct-2026, got {args.release!r}")

    if args.parallel_regions < 1:
        parser.error("--parallel-regions must be at least 1")

    memory_limit = args.memory
    release = args.release

    if args.data_dir:
        set_data_dir(args.data_dir)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(str(PIPELINE_LOG)), logging.StreamHandler()]
    for handler in handlers:
        handler.setFormatter(RegionFormatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=handlers)

    if args.swap_only:
        swap_databases(args.live_dir)
        return

    if args.hotspots_only:
        con = duckdb.connect(args.hotspots_only)
        try:
            fdp.assign_missing_counties(con)
            regions_stage.build_regions(con, SUBNATIONAL1_CSV)
        finally:
            con.close()
        log.info(f"Counties and regions updated in {args.hotspots_only}")
        return

    if args.finalize_only:
        finalize(release, memory_limit)
        return

    # Setup directories
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)

    archive_path = RAW_DIR / f"ebd_{release}.tar"
    # Checked before hours of region work, not at the end.
    sampling_file = None if args.no_effort else find_sampling_file(release)
    if not args.no_effort and sampling_file is None:
        log_sampling_instructions(release)
        sys.exit(1)

    # Use a completed split if there is one, otherwise split the world file.
    # Each country's partition is deleted once it's processed, so a finished
    # run leaves an empty split. With nothing in staging either (a fresh run
    # after clearing it), that split is used up: split the file again.
    regions = []
    if SPLIT_DONE_MARKER.exists():
        con = duckdb.connect()
        regions = list_partitions(con, SPLIT_DIR, "country_code")
        check_split_columns(con, regions)
        con.close()
        if not regions and not get_processed_regions(COMBINED_STAGING):
            log.info(f"The split in {SPLIT_DIR} was used up by an earlier run and staging is "
                     "empty, so the observations file is split again.")
            shutil.rmtree(SPLIT_DIR)
        else:
            log.info(f"Found completed split with {len(regions)} remaining countries in "
                     f"{SPLIT_DIR}")
    if not SPLIT_DONE_MARKER.exists():
        # The tar comes first: with it still here, an extracted file next to it
        # may be from an extraction that didn't finish (that deletes the tar).
        world_file = None
        if archive_path.exists():
            world_file = world_file_in_tar(archive_path, release)
            if world_file is None:
                extract_tar(archive_path, RAW_DIR)
        world_file = world_file or find_world_file(release)
        if world_file is None:
            log_download_instructions(release, archive_path)
            sys.exit(1)
        problem = observation_file_problem(world_file)
        if problem:
            log.error(problem)
            sys.exit(1)
        regions = split_world_file(world_file, memory_limit)
        used = archive_path if archive_path.exists() else world_file
        log.info(f"{used} is no longer needed; delete it to reclaim disk space.")

    init_staging_db(COMBINED_STAGING, release)
    exclude_exotic = tuple(c.strip().upper() for c in args.exclude_exotic.split(",") if c.strip())
    fdp.exotic_filter(exclude_exotic)  # validates the codes before hours of work
    options = {"latest_year": release_year(release), "exclude_exotic": exclude_exotic}
    if not args.no_synthetic:
        build_synthetic_stage(
            syn.SyntheticConfig(overlap_rule=args.overlap_rule, workers=args.workers,
                                hotspot_km=args.hotspot_km,
                                hotspot_name_km=args.hotspot_name_km,
                                hotspot_density_pins=args.hotspot_density_pins,
                                cleanup_km=args.cleanup_km,
                                max_observer_share=args.max_observer_share,
                                solo_observer_share=args.solo_observer_share,
                                home_checklists=args.home_checklists),
            args.geocode_url, memory_limit)
        options["synthetic_members_path"] = str(SYNTHETIC_DIR / "members.parquet")
    already_done = get_processed_regions(COMBINED_STAGING)
    to_process = [r for r in regions if r[0] not in already_done]
    log.info(f"Already processed: {len(already_done)}")
    log.info(f"Remaining: {len(to_process)}")

    if args.dry_run:
        for code, _path, rows in to_process:
            label = "SPLIT" if rows > args.max_region_rows else "process"
            log.info(f"  [{label}] {code} ({rows:,} rows)")
        log.info(f"\n{len(to_process)} regions would be processed.")
        return

    if to_process:
        total_start = time.time()
        totals, failed = process_regions(to_process, memory_limit, args.max_region_rows,
                                         options=options, parallel=args.parallel_regions)
        total_elapsed = time.time() - total_start
        log.info(f"\nProcessing complete in {int(total_elapsed // 60)}m "
                 f"{int(total_elapsed % 60)}s: {totals['hotspots']:,} hotspots, "
                 f"{totals['wilson_rows']:,} count rows")
        if failed:
            log.error(f"  Failed regions: {', '.join(sorted(failed))}")
            log.error(f"  See {FAILED_LOG}. Fix and re-run the same command; "
                      "finalize runs once every region has succeeded.")
            sys.exit(1)
    else:
        log.info("All regions already processed.")

    if sampling_file is not None and not fdp.effort_stage_done(COMBINED_STAGING, sampling_file):
        fdp.build_effort_stage(
            COMBINED_STAGING, sampling_file, options.get("synthetic_members_path"),
            memory_limit=memory_limit, temp_dir=str(TEMP_DIR))

    finalize(release, memory_limit, {
        "recent_windows": ",".join(str(w) for w in fdp.RECENT_WINDOWS),
        "latest_year": str(release_year(release)),
        "exclude_exotic": ",".join(exclude_exotic),
        "synthetic_hotspots": "off" if args.no_synthetic else args.overlap_rule,
        "hotspot_checklists": ("off" if sampling_file is None
                               else fdp.sampling_file_name(sampling_file)),
    })

    log.info(f"\nNew database ready at {COMBINED_NEW}")
    log.info("To swap it in:")
    log.info("  1. docker compose stop")
    log.info("  2. python ebird_pipeline.py --swap-only [--live-dir <app's data dir>]")
    log.info("  3. docker compose start")
    log.info(f"  4. Once verified, delete {COMBINED_OLD}")


if __name__ == "__main__":
    main()
