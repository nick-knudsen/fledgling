import io
import json

import duckdb

import fetch_taxonomy

# Shaped like the eBird API's taxonomy: missing optional keys, empty and
# multi-code lists, a null, whole-number and fractional taxon orders, and
# names with quotes, apostrophes, accents and other scripts.
TAXA = [
    {"sciName": "Struthio camelus", "comName": "Common Ostrich", "speciesCode": "ostric2",
     "category": "species", "taxonOrder": 1.0, "bandingCodes": [],
     "comNameCodes": ["COOS"], "sciNameCodes": ["STCA"]},
    {"sciName": "Gyps rueppelli", "comName": "Rüppell's Griffon", "speciesCode": "rupgri1",
     "category": "species", "taxonOrder": 8321, "bandingCodes": ["RUGR", "RGRI"],
     "comNameCodes": ["RUGR"], "sciNameCodes": ["GYRU"]},
    {"sciName": "Anas sp.", "comName": "dabbling duck sp.", "speciesCode": "dabduc1",
     "category": "spuh", "taxonOrder": 343.5},
    {"sciName": "Anser anser (Domestic type)", "comName": 'Graylag Goose "Domestic"',
     "speciesCode": "gragoo2", "category": "domestic", "taxonOrder": 214.0123456789,
     "bandingCodes": None, "comNameCodes": ["GRGO"], "sciNameCodes": []},
    {"sciName": "Pitta nympha", "comName": "Fairy Pitta 仙八色鶇 \\ back\nslash",
     "speciesCode": "faipit1", "category": "species", "bandingCodes": ["FAPI"],
     "comNameCodes": [], "sciNameCodes": ["PINY"]},
] + [
    {"sciName": f"Genus species{i}", "comName": f"Bird {i}", "speciesCode": f"bird{i}",
     "category": "issf" if i % 7 == 0 else "species", "taxonOrder": 10_000 + i / 3,
     "bandingCodes": [f"B{i}"] if i % 2 else [], "comNameCodes": [f"C{i}"],
     "sciNameCodes": [f"S{i}"]}
    for i in range(3000)
]


def executemany_species(db_path, taxa):
    """The table as the earlier one-row-per-statement insert wrote it."""
    rows = [(sp["speciesCode"], sp["comName"], sp["sciName"], sp["category"],
             sp.get("taxonOrder", 0.0), sp.get("bandingCodes", []),
             sp.get("comNameCodes", []), sp.get("sciNameCodes", [])) for sp in taxa]
    con = duckdb.connect(str(db_path))
    con.execute("""CREATE TABLE species (species_code VARCHAR, common_name VARCHAR,
        scientific_name VARCHAR, category VARCHAR, taxon_order DOUBLE,
        banding_codes VARCHAR[], com_name_codes VARCHAR[], sci_name_codes VARCHAR[])""")
    con.executemany("INSERT INTO species VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.close()


def test_species_table_matches_row_by_row_insert(tmp_path, monkeypatch):
    def fake_urlopen(req, timeout):
        return io.BytesIO(json.dumps(TAXA).encode())

    monkeypatch.setattr(fetch_taxonomy, "urlopen", fake_urlopen)
    assert fetch_taxonomy.fetch_taxonomy(tmp_path / "new.duckdb", "key") == len(TAXA)
    executemany_species(tmp_path / "old.duckdb", TAXA)

    con = duckdb.connect()
    con.execute(f"ATTACH '{tmp_path / 'new.duckdb'}' AS new; "
                f"ATTACH '{tmp_path / 'old.duckdb'}' AS old")
    schema = "SELECT column_name, data_type FROM duckdb_columns() " \
             "WHERE database_name = ? ORDER BY column_index"
    assert con.execute(schema, ["new"]).fetchall() == con.execute(schema, ["old"]).fetchall()
    # Same rows in the same stored order.
    in_order = "SELECT * FROM {}.species ORDER BY rowid"
    assert con.execute(in_order.format("new")).fetchall() == \
        con.execute(in_order.format("old")).fetchall()
