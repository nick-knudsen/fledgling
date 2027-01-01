"""The .gz reader gives DuckDB the same rows as reading the file directly, and
never lets a damaged file pass for a whole one."""

import gzip
import random
import sys
import tarfile
import threading

import duckdb
import pytest

pytest.importorskip("isal")

import ebird_pipeline as ep  # noqa: E402
import frequency_data_pipeline as fdp  # noqa: E402
import world_reader  # noqa: E402
from world_reader import gz_file, gz_in_tar, open_columns  # noqa: E402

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


def _rows(source_sql, con=None):
    return (con or duckdb).execute(f"SELECT * FROM ({source_sql}) ORDER BY ALL").fetchall()


def _read(path, threads=4):
    con = duckdb.connect()
    con.execute(f"SET threads = {threads}")
    with fdp.open_ebd(con, path) as sql:
        assert "read_csv" not in sql
        return _rows(sql, con)


@pytest.mark.parametrize("threads", [1, 4])
def test_same_rows_as_duckdb(tmp_path, text, threads):
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(text))
    got = _read(path, threads)
    assert got == _rows(fdp.ebd_source_sql(path))
    assert len(got) > 1000
    assert not world_reader._in_use  # DuckDB has let go of all of it


def test_several_gzips_in_one_file_and_no_last_newline(tmp_path, text):
    whole, joined = tmp_path / "a.txt.gz", tmp_path / "b.txt.gz"
    whole.write_bytes(gzip.compress(text))
    joined.write_bytes(
        gzip.compress(text[:100_001]) + gzip.compress(text[100_001:-1]) + b"\0" * 600)
    assert _read(joined) == _rows(fdp.ebd_source_sql(whole))


def _damage(data, how):
    if how == "cut off":
        return data[:len(data) // 2]
    if how == "checksum":
        return data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
    middle = len(data) // 2
    return data[:middle] + bytes(200) + data[middle + 200:]


@pytest.mark.parametrize("how", ["cut off", "checksum", "garbled"])
def test_damaged_file_stops_the_split(tmp_path, text, how, monkeypatch):
    monkeypatch.setattr(world_reader, "READ_BYTES", 1 << 14)  # found after many rows
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(_damage(gzip.compress(text), how))
    with pytest.raises(RuntimeError, match="Reading .* failed"):
        con = duckdb.connect()
        ep.partition_to_parquet(
            con, fdp.open_ebd(con, path), "country_code", tmp_path / "split")
    assert not (tmp_path / "split_buckets" / "_SUCCESS").exists()


@pytest.mark.parametrize("query", [None, "SELECT error('stop') FROM ({})"])
def test_leaving_early_ends_the_threads(tmp_path, text, query):
    """The error is the caller's, and no thread is left waiting."""
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(text))
    before = threading.active_count()
    con = duckdb.connect()
    with pytest.raises(duckdb.Error if query else KeyError), fdp.open_ebd(con, path) as sql:
        if query is None:
            raise KeyError
        con.execute(query.format(sql))
    assert threading.active_count() == before


def test_not_read_whole(tmp_path, text):
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(text))
    with pytest.raises(RuntimeError, match="not read whole"), fdp.open_ebd(duckdb.connect(), path):
        pass


def test_text_and_numbers(tmp_path):
    """Short and long text, empty fields, Windows line ends, and text that isn't UTF-8."""
    values = [b"", b"a", b"abcd", b"abcde", b"twelve chars", b"thirteen char",
              "P\u0101teke".encode(), "\U0001f426 a longer name \u2013 ok".encode(), b"x" * 5000]
    bad = [b"\xff", b"ab\xc3", b"\xed\xa0\x80", b"\xc0\x80", b"\xf5\x80\x80\x80",
           b"\xe2\x82 long enough"]
    ids = [b"S1", b"S007", b"123", b"", b"S", b"S1x", b"S123456789012345678",
           b"S1234567890123456789", b"G0"]
    lines = [b"ID\tSKIP\tNAME"]
    lines += [i + b"\tskip \xff\t" + v for i, v in zip(ids, values, strict=True)]
    lines += [b"S5\tskip\t" + v for v in bad]
    for end in (b"\n", b"\r\n"):
        path = tmp_path / "t.gz"
        path.write_bytes(gzip.compress(end.join(lines) + end))
        con = duckdb.connect()
        with open_columns(gz_file(path), {"ID": True, "NAME": False}) as columns:
            con.register("t", columns)
            got = con.execute('SELECT "ID", "NAME" FROM t').fetchall()
        numbers = [1, 7, 123, None, None, None, 123456789012345678, None, 0]
        assert got == [(n, v.decode() or None) for n, v in zip(numbers, values, strict=True)]


def test_damaged_start(tmp_path, text):
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(text)[:60])
    assert "can't be read" in ep.observation_file_problem(gz_file(path))


def test_missing_column(tmp_path):
    path = tmp_path / "ebd.txt.gz"
    path.write_bytes(gzip.compress(b"A\tB\n1\t2\n"))
    with (pytest.raises(ValueError, match="no C column"),
          open_columns(gz_file(path), {"C": False})):
        pass


NAME = "ebd_relOct-2026"


def _tar(folder, text):
    """A tar like eBird's: the observations file between others."""
    files = {"terms_of_use.txt": b"terms", f"{NAME}.txt.gz": gzip.compress(text),
             f"{NAME}_sampling.txt.gz": gzip.compress(b"A\tB\n")}
    for name, data in files.items():
        (folder / name).write_bytes(data)
    with tarfile.open(folder / f"{NAME}.tar", "w") as tar:
        for name in files:
            tar.add(folder / name, f"{NAME}/{name}")
            (folder / name).unlink()
    return folder / f"{NAME}.tar"


def test_reads_inside_a_tar(tmp_path, text):
    plain = tmp_path / "ebd.txt.gz"
    plain.write_bytes(gzip.compress(text))
    archive = _tar(tmp_path, text)
    gz = gz_in_tar(archive, f"{NAME}.txt.gz")
    assert gz is not None and ep.observation_file_problem(gz) is None
    assert "sampling event file" not in ep.observation_file_problem(
        gz_in_tar(archive, f"{NAME}_sampling.txt.gz"))
    assert gz_in_tar(archive, "other.txt.gz") is None
    assert _read(gz) == _rows(fdp.ebd_source_sql(plain))


def test_cut_off_tar(tmp_path, text):
    archive = _tar(tmp_path, text)
    data = archive.read_bytes()
    archive.write_bytes(data[:len(data) // 2])
    with pytest.raises(tarfile.ReadError):
        gz_in_tar(archive, f"{NAME}.txt.gz")


@pytest.mark.parametrize("has_isal", [True, False])
def test_build_from_a_tar(tmp_path, text, monkeypatch, has_isal):
    """The split is made without extracting the tar, or by extracting it if need be."""
    for name, value in list(vars(ep).items()):  # set_data_dir changes them; put them back
        if name.isupper():
            monkeypatch.setattr(ep, name, value)
    raw = tmp_path / "raw"
    raw.mkdir()
    archive = _tar(raw, text)
    if not has_isal:
        monkeypatch.setitem(sys.modules, "world_reader", None)
    monkeypatch.setattr(sys, "argv", [
        "ebird_pipeline.py", "--release", "relOct-2026", "--data-dir", str(tmp_path),
        "--dry-run", "--no-synthetic", "--no-effort"])
    ep.main()
    assert archive.exists() == has_isal
    assert (raw / f"{NAME}.txt.gz").exists() != has_isal
    rows = duckdb.execute(f"SELECT count(*) FROM read_parquet('{raw}/split/**/*.parquet')")
    plain = tmp_path / "ebd.txt.gz"
    plain.write_bytes(gzip.compress(text))
    assert rows.fetchone() == (len(_rows(fdp.ebd_source_sql(plain))),)


def _sampling_text(rng, n=5_000):
    columns = ["LAST EDITED DATE", *fdp.SAMPLING_COLUMNS, "TRIP COMMENTS", ""]
    lines = []
    for i in range(n):
        values = dict.fromkeys(columns, "")
        values |= {
            "LOCALITY TYPE": rng.choice("HHP"), "LOCALITY ID": f"L{i % 40}",
            "OBSERVATION DATE": rng.choice(["2024-05-01", "2019-12-31", "", "bad"]),
            "SAMPLING EVENT IDENTIFIER": f"S{i}", "GROUP IDENTIFIER": rng.choice(["", f"G{i % 9}"]),
            "PROTOCOL NAME": rng.choice(["Stationary", "Traveling", "Incidental"]),
            "TIME OBSERVATIONS STARTED": rng.choice(["07:15:00", "", "25:00:00"]),
            "DURATION MINUTES": rng.choice(["30", "", "x"]),
            "EFFORT DISTANCE KM": rng.choice(["1.5", ""]),
            "NUMBER OBSERVERS": rng.choice(["1", "3", "400", ""]),
            "ALL SPECIES REPORTED": rng.choice("01"),
            "TRIP COMMENTS": "y" * rng.choice([0, 3000]),
        }
        lines.append("\t".join(values.values()))
    return ("\t".join(columns) + "\n" + "\n".join(lines) + "\n").encode()


def test_effort_stage_reads_the_sampling_tar(tmp_path):
    """hotspot_checklists comes out the same read straight from the sampling
    event tar as from the extracted file, and counts as built for that file."""
    text = _sampling_text(random.Random(2))
    plain = tmp_path / "ebd_sampling_relOct-2026.txt"
    plain.write_bytes(text)
    gz = tmp_path / "ebd_sampling_relOct-2026.txt.gz"
    gz.write_bytes(gzip.compress(text))
    archive = tmp_path / "ebd_sampling_relOct-2026.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(gz, f"ebd_sampling_relOct-2026/{gz.name}")
    in_tar = gz_in_tar(archive, gz.name)
    assert in_tar is not None

    tables = {}
    for name, source in (("plain", plain), ("tar", in_tar)):
        staging = tmp_path / f"{name}.duckdb"
        ep.init_staging_db(staging, "relOct-2026")
        fdp.build_effort_stage(staging, source, None, "1GB", str(tmp_path / "tmp"))
        tables[name] = duckdb.connect(str(staging)).execute(
            "SELECT * FROM hotspot_checklists ORDER BY ALL").fetchall()
        assert fdp.effort_stage_done(staging, source)
    assert fdp.effort_stage_done(tmp_path / "tar.duckdb", gz)  # the same file, extracted
    assert tables["tar"] == tables["plain"]
    assert tables["tar"]
