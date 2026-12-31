"""Fetch the eBird taxonomy and store it in a DuckDB database.

Usage:
    python fetch_taxonomy.py [db_path]    # default: data/combined.duckdb

The API key comes from the EBIRD_API_KEY environment variable, or from
`[ebird] api_key` in a gitignored secrets.toml.
"""

import json
import os
import sys
import tempfile
import tomllib
from pathlib import Path
from urllib.request import Request, urlopen

import duckdb

DEFAULT_DB_PATH = "data/combined.duckdb"
TAXONOMY_URL = (
    "https://api.ebird.org/v2/ref/taxonomy/ebird?fmt=json&cat=species,issf,domestic,form"
)


def load_api_key() -> str:
    key = os.environ.get("EBIRD_API_KEY")
    if key:
        return key
    secrets_path = Path("secrets.toml")
    if secrets_path.exists():
        with open(secrets_path, "rb") as f:
            return tomllib.load(f)["ebird"]["api_key"]
    raise RuntimeError("No eBird API key: set EBIRD_API_KEY or add it to secrets.toml")


def fetch_taxonomy(db_path: str | Path, api_key: str) -> int:
    """Replace the `species` table in db_path with the current eBird taxonomy.

    Returns the number of taxa stored.
    """
    print("Fetching eBird taxonomy...")
    req = Request(TAXONOMY_URL, headers={"X-eBirdApiToken": api_key})
    with urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read())
    print(f"Received {len(data)} entries")

    rows = [
        (
            sp["speciesCode"],
            sp["comName"],
            sp["sciName"],
            sp["category"],
            sp.get("taxonOrder", 0.0),
            sp.get("bandingCodes", []),
            sp.get("comNameCodes", []),
            sp.get("sciNameCodes", []),
        )
        for sp in data
    ]

    con = duckdb.connect(str(db_path))
    try:
        con.execute("DROP TABLE IF EXISTS species")
        con.execute("""
            CREATE TABLE species (
                species_code VARCHAR,
                common_name VARCHAR,
                scientific_name VARCHAR,
                category VARCHAR,
                taxon_order DOUBLE,
                banding_codes VARCHAR[],
                com_name_codes VARCHAR[],
                sci_name_codes VARCHAR[]
            )
        """)
        insert_species(con, rows)
        count_row = con.execute("SELECT COUNT(*) FROM species").fetchone()
        assert count_row is not None  # COUNT(*) always returns exactly one row
    finally:
        con.close()
    print(f"Stored {count_row[0]} species in {db_path}")
    return count_row[0]


SPECIES_COLUMNS = (
    "species_code", "common_name", "scientific_name", "category", "taxon_order",
    "banding_codes", "com_name_codes", "sci_name_codes",
)


def insert_species(con: duckdb.DuckDBPyConnection, rows: list[tuple]) -> None:
    """Append rows (in SPECIES_COLUMNS order) to the species table in one statement.

    executemany ran one statement per row, and the ~17,500 taxa took 10 s (0.2 s
    this way). The rows go through a JSON file read with the table's own column
    types, in the same order.
    """
    columns = con.execute(
        "SELECT column_name, data_type FROM duckdb_columns() "
        "WHERE table_name = 'species' ORDER BY column_index").fetchall()
    types = ", ".join(f"{name}: '{data_type}'" for name, data_type in columns)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "species.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump([dict(zip(SPECIES_COLUMNS, row, strict=True)) for row in rows], f)
        con.execute(f"INSERT INTO species SELECT * FROM read_json('{path.as_posix()}', "
                    f"format = 'array', columns = {{{types}}})")


if __name__ == "__main__":
    fetch_taxonomy(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DB_PATH, load_api_key())
