"""Automated eBird world data pipeline.

Downloads the eBird world dataset, splits it by country into pre-filtered
Parquet, processes each region into a staging database, then writes a
compact, query-optimized combined_new.duckdb. The live database is untouched
until a final swap at the end.

Usage:
    python ebird_pipeline.py --release relOct-2026                  # full run
    python ebird_pipeline.py --release relOct-2026 --skip-download  # extract tar + process
    python ebird_pipeline.py --release relOct-2026 --skip-extract   # process from data/raw/
    python ebird_pipeline.py --release relOct-2026 --finalize-only  # rebuild combined_new
    python ebird_pipeline.py --swap-only                            # combined_new -> combined

Every stage is resumable: re-running with --skip-extract picks up after the
last completed region.
"""

import argparse
import logging
import os
import re
import shutil
import sys
import tarfile
import time
from datetime import datetime
from getpass import getpass
from pathlib import Path

import duckdb
import httpx
from playwright.sync_api import sync_playwright

import frequency_data_pipeline as fdp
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
PIPELINE_LOG = DATA_DIR / "pipeline.log"

DEFAULT_MEMORY_LIMIT = "2GB"
# Regions with more (pre-filtered) observation rows than this are subdivided
# by state, then county, so each DuckDB run stays comfortably within the
# memory limit. Roughly matches the old 7 GB-of-raw-TSV threshold.
DEFAULT_MAX_REGION_ROWS = 10_000_000

log = logging.getLogger("ebird_pipeline")


def world_download_url(release: str) -> str:
    return f"https://download.ebird.org/ebd/prepackaged/ebd_{release}.tar"


# ---------------------------------------------------------------------------
# Login + download
# ---------------------------------------------------------------------------

def get_session_cookies(username, password):
    """Log into eBird via Playwright and return session cookies."""
    log.info("Launching browser for eBird login...")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()

        page.goto("https://ebird.org/home?forceLogin=true")
        page.wait_for_selector("#input-user-name", timeout=15_000)
        page.fill("#input-user-name", username)
        page.fill("#input-password", password)
        page.click("#form-submit")
        # Wait for navigation after login — may redirect through several URLs
        page.wait_for_load_state("networkidle", timeout=30_000)

        # Check if login succeeded by looking for the session cookie
        cookies = {c["name"]: c["value"] for c in context.cookies()}
        # Login may have failed — check if we're still on the login page
        if "EBIRD_SESSIONID" not in cookies and ("cassso" in page.url or "forceLogin" in page.url):
            raise RuntimeError(
                "Login failed. Check your credentials. "
                f"Current URL: {page.url}"
            )
        log.info(f"Login successful. Current URL: {page.url}")
        browser.close()

    return cookies


def download_world_dataset(cookies, dest_path, release):
    """Stream-download the world dataset tar using session cookies."""
    url = world_download_url(release)
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
    headers = {"Cookie": cookie_header}
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    log.info(f"Downloading {url}...")
    log.info(f"  Destination: {dest_path}")
    start = time.time()
    size = 0

    with (
        httpx.Client(follow_redirects=True, timeout=httpx.Timeout(600.0)) as client,
        client.stream("GET", url, headers=headers) as resp,
    ):
        if resp.status_code == 302 or resp.status_code == 401:
            raise RuntimeError(
                f"Authentication failed (HTTP {resp.status_code}). "
                "Session cookies may be invalid."
            )
        resp.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                f.write(chunk)
                size += len(chunk)
                # Log progress every 1 GB
                if size % (1024 ** 3) < 1024 * 1024:
                    log.info(f"  {size / (1024 ** 3):.1f} GB downloaded...")

    elapsed = time.time() - start
    log.info(f"Download complete: {size / (1024 ** 3):.1f} GB in {elapsed / 60:.0f} minutes")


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

def find_world_file(release):
    """The extracted world observations file: prefer an already-decompressed
    .txt (DuckDB parses it in parallel), else read the .gz directly - which
    avoids writing ~800 GB of decompressed text to disk."""
    for suffix in (".txt", ".txt.gz"):
        path = RAW_DIR / f"ebd_{release}{suffix}"
        if path.exists():
            return path
    return None


def _duckdb_scratch(memory_limit):
    con = duckdb.connect()
    fdp.configure(con, memory_limit, str(TEMP_DIR))
    con.execute("PRAGMA enable_print_progress_bar;")
    return con


def partition_to_parquet(con, source_sql, column, out_dir):
    """Write `source_sql` to out_dir as Parquet, hive-partitioned by `column`."""
    out_dir = Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    con.execute(f"""
        COPY ({source_sql}) TO '{out_dir}' (
            FORMAT parquet,
            COMPRESSION zstd,
            PARTITION_BY ({column}),
            WRITE_PARTITION_COLUMNS true
        )
    """)


def list_partitions(con, parent_dir, column, parent_code=None):
    """[(region_code, partition_dir, row_count)] for a hive-partitioned dir."""
    regions = []
    for part in sorted(Path(parent_dir).glob(f"{column}=*")):
        code = part.name.split("=", 1)[1]
        if code in ("", "NULL", "__HIVE_DEFAULT_PARTITION__"):
            # Keep codes unique across parents in processed_regions
            code = f"{parent_code or 'XX'}-unknown"
        rows = con.execute(
            f"SELECT COALESCE(SUM(num_rows), 0) FROM parquet_file_metadata('{part}/*.parquet')"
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
    log.info(f"Splitting {world_file.name} by country into Parquet...")
    start = time.time()
    con = _duckdb_scratch(memory_limit)
    try:
        partition_to_parquet(con, fdp.ebd_source_sql(world_file), "country_code", SPLIT_DIR)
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
    finally:
        con.close()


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
        return {r[0] for r in rows}
    finally:
        con.close()


def record_success(db_path, region_code, stats):
    """Record a successfully processed region in the metadata table."""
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

def process_region(region_code, data_path, memory_limit):
    """Run the frequency pipeline for one region. Returns stats or None."""
    try:
        stats = fdp.run_pipeline(
            region_code=region_code,
            input_path=str(data_path),
            combined_db_path=str(COMBINED_STAGING),
            memory_limit=memory_limit,
            temp_dir=str(TEMP_DIR),
        )
        return stats
    except Exception as e:
        log.error(f"Pipeline failed for {region_code}: {e}")
        return None


def log_failure(region_code, reason):
    """Append a failed region to the failure log."""
    with open(FAILED_LOG, "a") as f:
        f.write(f"{region_code}\t{datetime.now().isoformat()}\t{reason}\n")


# Subdivision order for regions too large to process in one go.
SUBDIVISION_COLUMNS = ("state_code", "county_code")


def process_regions(regions, memory_limit, max_rows, depth=0):
    """Process [(code, partition_dir, rows)], subdividing oversized regions.

    Records each processed leaf region, skips ones already recorded (resume),
    and deletes each partition once handled. Returns (stats, failed_codes).
    """
    already_done = get_processed_regions(COMBINED_STAGING)
    totals = {"hotspots": 0, "wilson_rows": 0}
    failed = []
    indent = "  " * (depth + 1)

    for i, (code, path, rows) in enumerate(regions, 1):
        prefix = f"{indent}[{i}/{len(regions)}] {code} ({rows:,} rows)"
        if code in already_done:
            log.info(f"{prefix}: already processed, skipping")
            shutil.rmtree(path, ignore_errors=True)
            continue

        start = time.time()
        if rows > max_rows and depth < len(SUBDIVISION_COLUMNS):
            column = SUBDIVISION_COLUMNS[depth]
            log.info(f"{prefix}: exceeds {max_rows:,} rows, splitting by {column}...")
            sub_dir = TEMP_DIR / f"{code}_by_{column}"
            try:
                con = _duckdb_scratch(memory_limit)
                try:
                    partition_to_parquet(
                        con, f"SELECT * FROM read_parquet('{path}/*.parquet')", column, sub_dir
                    )
                    sub_regions = list_partitions(con, sub_dir, column, parent_code=code)
                finally:
                    con.close()
            except Exception as e:
                log.error(f"{indent}Failed to split {code}: {e}")
                log_failure(code, f"split_by_{column}_failed")
                failed.append(code)
                continue
            shutil.rmtree(path, ignore_errors=True)
            sub_stats, sub_failed = process_regions(sub_regions, memory_limit, max_rows, depth + 1)
            shutil.rmtree(sub_dir, ignore_errors=True)
            totals["hotspots"] += sub_stats["hotspots"]
            totals["wilson_rows"] += sub_stats["wilson_rows"]
            failed.extend(sub_failed)
            continue

        log.info(f"{prefix}: processing...")
        stats = process_region(code, path, memory_limit)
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


def finalize(release, memory_limit):
    """Build combined_new.duckdb from staging, then add the current taxonomy."""
    if not COMBINED_STAGING.exists():
        log.error(f"{COMBINED_STAGING} does not exist; nothing to finalize.")
        sys.exit(1)
    log.info(f"Finalizing {COMBINED_STAGING} -> {COMBINED_NEW}...")
    start = time.time()
    fdp.finalize_database(
        COMBINED_STAGING, COMBINED_NEW, memory_limit=memory_limit, temp_dir=str(TEMP_DIR),
        dataset_info={"release": release},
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


def swap_databases():
    """Swap combined_new.duckdb -> combined.duckdb, keeping the old as backup."""
    if not COMBINED_NEW.exists():
        log.error(f"{COMBINED_NEW} does not exist, nothing to swap.")
        sys.exit(1)

    log.info("Swapping databases...")
    if COMBINED_LIVE.exists():
        if COMBINED_OLD.exists():
            COMBINED_OLD.unlink()
        COMBINED_LIVE.rename(COMBINED_OLD)
        log.info(f"  {COMBINED_LIVE.name} -> {COMBINED_OLD.name}")

    COMBINED_NEW.rename(COMBINED_LIVE)
    log.info(f"  {COMBINED_NEW.name} -> {COMBINED_LIVE.name}")
    # Staging is only needed to re-run finalize; once swapped, drop it so the
    # next release starts clean.
    COMBINED_STAGING.unlink(missing_ok=True)
    log.info("Swap complete. Restart the Docker container to pick up the new DB.")
    log.info(f"Once verified, delete {COMBINED_OLD} to reclaim disk space.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Automated eBird world data pipeline")
    parser.add_argument("--release",
                        help="EBD release to build, e.g. relOct-2026 (required unless "
                             "--swap-only)")
    parser.add_argument("--skip-download", action="store_true",
                        help="Skip download, but still extract and process")
    parser.add_argument("--skip-extract", action="store_true",
                        help="Skip download and extract, resume processing from data/raw/")
    parser.add_argument("--swap-only", action="store_true",
                        help="Only swap combined_new.duckdb -> combined.duckdb")
    parser.add_argument("--finalize-only", "--sort-only", action="store_true",
                        help="Only rebuild combined_new.duckdb from the staging DB")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what regions would be processed, then exit")
    parser.add_argument("--memory", default=DEFAULT_MEMORY_LIMIT,
                        help=f"DuckDB memory limit (default: {DEFAULT_MEMORY_LIMIT})")
    parser.add_argument("--max-region-rows", type=int, default=DEFAULT_MAX_REGION_ROWS,
                        help="Subdivide regions with more observations than this "
                             f"(default: {DEFAULT_MAX_REGION_ROWS:,})")
    args = parser.parse_args()

    if not args.swap_only:
        if not args.release:
            parser.error("--release is required (e.g. --release relOct-2026)")
        if not RELEASE_PATTERN.match(args.release):
            parser.error(f"--release should look like relOct-2026, got {args.release!r}")

    memory_limit = args.memory
    release = args.release

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(str(PIPELINE_LOG)),
            logging.StreamHandler(),
        ],
    )

    if args.swap_only:
        swap_databases()
        return

    if args.finalize_only:
        finalize(release, memory_limit)
        return

    # Setup directories
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)

    archive_path = RAW_DIR / f"ebd_{release}.tar"
    if not args.skip_download and not args.skip_extract:
        print("eBird credentials (not stored):")
        username = input("  Username: ").strip()
        password = getpass("  Password: ")

        cookies = get_session_cookies(username, password)
        download_world_dataset(cookies, archive_path, release)
        extract_tar(archive_path, RAW_DIR)
    elif args.skip_download and not args.skip_extract and archive_path.exists():
        extract_tar(archive_path, RAW_DIR)

    # Use a completed split if there is one, otherwise split the world file
    if SPLIT_DONE_MARKER.exists():
        con = duckdb.connect()
        regions = list_partitions(con, SPLIT_DIR, "country_code")
        con.close()
        log.info(f"Found completed split with {len(regions)} remaining countries in {SPLIT_DIR}")
    else:
        world_file = find_world_file(release)
        if world_file is None:
            log.error(f"No world file (ebd_{release}.txt[.gz]) in {RAW_DIR} "
                      f"and no completed split in {SPLIT_DIR}.")
            log.error("Run without --skip-extract to download and extract first.")
            sys.exit(1)
        regions = split_world_file(world_file, memory_limit)
        log.info(f"{world_file} is no longer needed; delete it to reclaim disk space.")

    init_staging_db(COMBINED_STAGING, release)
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
        totals, failed = process_regions(to_process, memory_limit, args.max_region_rows)
        total_elapsed = time.time() - total_start
        log.info(f"\nProcessing complete in {int(total_elapsed // 60)}m "
                 f"{int(total_elapsed % 60)}s: {totals['hotspots']:,} hotspots, "
                 f"{totals['wilson_rows']:,} count rows")
        if failed:
            log.error(f"  Failed regions: {', '.join(sorted(failed))}")
            log.error(f"  See {FAILED_LOG}. Fix and re-run with --skip-extract; "
                      "finalize runs once every region has succeeded.")
            sys.exit(1)
    else:
        log.info("All regions already processed.")

    finalize(release, memory_limit)

    log.info(f"\nNew database ready at {COMBINED_NEW}")
    log.info("To swap it in:")
    log.info("  1. docker compose stop")
    log.info("  2. python ebird_pipeline.py --swap-only")
    log.info("  3. docker compose start")
    log.info(f"  4. Once verified, delete {COMBINED_OLD}")


if __name__ == "__main__":
    main()
