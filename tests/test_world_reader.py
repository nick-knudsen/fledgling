"""The .gz reader gives DuckDB the same rows as reading the file directly, and
never lets a damaged file pass for a whole one."""

import gzip
import random
import threading

import duckdb
import pytest

pytest.importorskip("isal")

import ebird_pipeline as ep  # noqa: E402
import frequency_data_pipeline as fdp  # noqa: E402
from world_reader import trimmed_columns  # noqa: E402

COLUMNS = ["GLOBAL UNIQUE IDENTIFIER", *fdp.EBD_COLUMNS, "SPECIES COMMENTS", ""]


def _line(i, rng):
    values = dict.fromkeys(COLUMNS, "")
    values |= {
        "GLOBAL UNIQUE IDENTIFIER": f"URN:{i}", "CATEGORY": rng.choice(["species", "issf", "spuh"]),
        "COMMON NAME": rng.choice(["Gray Jay", 'The "Quoted" Bird', "Pāteke", "gull sp."]),
        "OBSERVATION COUNT": rng.choice(["X", "0", "3"]), "COUNTRY": "United States",
        "COUNTRY CODE": rng.choice(["US", "CA"]), "STATE": "Vermont", "STATE CODE": "US-VT",
        "COUNTY": "Orange", "COUNTY CODE": "US-VT-017", "LOCALITY": f"Route 5, mile {i % 50}",
        "LOCALITY ID": f"L{i % 50}", "LOCALITY TYPE": rng.choice("HP"), "LATITUDE": "44.1",
        "LONGITUDE": "-72.5", "OBSERVATION DATE": rng.choice(["2024-05-01", "", "bad"]),
        "OBSERVER ID": rng.choice([f"obsr{i}", "", "obsr", "obsr1x"]),
        "SAMPLING EVENT IDENTIFIER": f"S{i}", "PROTOCOL NAME": "Stationary",
        "ALL SPECIES REPORTED": rng.choice("01"), "GROUP IDENTIFIER": rng.choice(["", "G77"]),
        "SPECIES COMMENTS": "x" * rng.choice([0, 10, 4000]),
    }
    return "\t".join(values.values())


@pytest.fixture(scope="module")
def text():
    rng = random.Random(1)
    lines = [_line(i, rng) for i in range(20_000)]
    lines[7] = "too\tfew"
    lines[8] += "\ttoo many"
    lines[9] = ""
    return ("\t".join(COLUMNS) + "\n" + "\n".join(lines) + "\n").encode()


def _rows(source_sql, threads=4):
    con = duckdb.connect()
    con.execute(f"SET threads = {threads}")
    return con.execute(f"SELECT * FROM ({source_sql}) ORDER BY ALL").fetchall()


@pytest.mark.parametrize("threads", [1, 4])
def test_same_rows_as_duckdb(tmp_path, text, threads):
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(text))
    with fdp.open_ebd(path) as sql:
        assert "ebd.txt.gz" not in sql
        got = _rows(sql, threads)
    assert got == _rows(fdp.ebd_source_sql(path))
    assert len(got) > 1000


def test_several_gzips_in_one_file_and_no_last_newline(tmp_path, text):
    whole, joined = tmp_path / "a.txt.gz", tmp_path / "b.txt.gz"
    whole.write_bytes(gzip.compress(text))
    joined.write_bytes(
        gzip.compress(text[:100_001]) + gzip.compress(text[100_001:-1]) + b"\0" * 600)
    with fdp.open_ebd(joined) as sql:
        assert _rows(sql) == _rows(fdp.ebd_source_sql(whole))


def _damage(data, how):
    if how == "cut off":
        return data[:len(data) // 2]
    if how == "checksum":
        return data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
    middle = len(data) // 2
    return data[:middle] + bytes(200) + data[middle + 200:]


@pytest.mark.parametrize("how", ["cut off", "checksum", "garbled"])
def test_damaged_file_stops_the_split(tmp_path, text, how):
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(_damage(gzip.compress(text), how))
    with pytest.raises(RuntimeError, match="Reading .* failed"):
        ep.partition_to_parquet(
            duckdb.connect(), fdp.open_ebd(path), "country_code", tmp_path / "split")
    assert not (tmp_path / "split_buckets" / "_SUCCESS").exists()


@pytest.mark.parametrize("query", [None, "SELECT error('stop') FROM ({})"])
def test_leaving_early_ends_the_threads(tmp_path, text, query):
    """The error is the caller's, and nothing is left waiting on a pipe."""
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(text))
    before = threading.active_count()
    with pytest.raises(duckdb.Error if query else KeyError), fdp.open_ebd(path) as sql:
        if query is None:
            raise KeyError
        duckdb.connect().execute(query.format(sql))
    assert threading.active_count() == before


def test_missing_column(tmp_path):
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(b"A\tB\n1\t2\n"))
    with pytest.raises(ValueError, match="no C column"), trimmed_columns(path, {"C": False}):
        pass
