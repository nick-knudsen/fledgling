# /// script
# requires-python = ">=3.11"
# dependencies = ["duckdb>=1.1", "isal>=1.6", "numba>=0.60", "numpy"]
# ///
"""Sample whole checklists from the world EBD .txt.gz, to measure how quickly birds are found.

    uv run --no-project sample_world_checklists.py EBD.txt.gz OUT_DIR --trial      reads the first 2 GB, prints the pace
    uv run --no-project sample_world_checklists.py EBD.txt.gz OUT_DIR              the whole file

1. Reads the file once, start to end, and keeps complete hotspot checklists since 2015 at a random
   share of hotspots (by the last two digits of the locality id; every hotspot in countries with few).
   Hotspots are sampled, not checklists: a curve needs many checklists from the same place.
2. Picks hotspots with enough short, medium and long visits in one season: up to --hotspots per world
   region at random, plus the best ones for species those miss. Keeps one copy of a shared checklist.

It only reads the world file and writes only to OUT_DIR. The result is OUT_DIR/world_sample.parquet; OUT_DIR/kept.tsv.gz
holds the sightings kept by the read and is never changed or deleted once complete; other files are deleted at the end.
Runs at the lowest CPU and disk priority and stops itself above 1.5 GB of memory. If it stops after the read, running it
again carries on from there. The result is eBird data: don't publish it.
"""
import argparse
import contextlib
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import duckdb
import numpy as np
from isal import igzip, isal_zlib
from numba import njit

MEMORY_LIMIT = 1_500_000_000
# Percent of hotspots read, by country; 100 for the rest.
SHARE = {"US": 12, "CA": 12, "GB": 30, "IN": 30, "AU": 25, "ES": 25,
         **dict.fromkeys("DE FR PT IT MX CO BR AR CL CR EC PE TW".split(), 50)}
COLUMNS = ["CATEGORY", "COMMON NAME", "OBSERVATION COUNT", "COUNTRY CODE", "STATE CODE", "LOCALITY ID", "LOCALITY TYPE",
           "OBSERVATION DATE", "SAMPLING EVENT IDENTIFIER", "DURATION MINUTES", "ALL SPECIES REPORTED", "GROUP IDENTIFIER"]
CATEGORY, NAME, COUNT, COUNTRY, STATE, LOCALITY, TYPE, DATE, LIST, MINUTES, COMPLETE, GROUP = range(12)
REGIONS = {
    "US Southwest": "US-AZ US-NM US-NV", "US Gulf": "US-TX US-LA US-FL US-MS US-AL", "US Pacific": "US-CA US-OR US-WA",
    "US Interior": "US-CO US-UT US-MT US-WY US-ID US-ND US-SD US-NE US-KS",
    "US Northeast": "US-NY US-PA US-NJ US-CT US-MA US-VT US-NH US-ME US-MD US-RI US-DE", "Alaska and N Canada": "US-AK CA-YT CA-NT CA-NU",
    "US Midwest and Southeast": "US", "Canada": "CA", "Mexico": "MX", "Central America": "CR PA GT HN NI BZ SV",
    "Caribbean": "CU JM DO PR TT BS BB HT VI GP MQ KY AG LC GD VC DM CW AW BQ", "Northern Andes": "CO EC PE VE BO",
    "Brazil and Guianas": "BR GY SR GF", "Southern South America": "AR CL UY PY FK",
    "Northwest Europe": "GB IE FR NL BE DE CH AT LU DK", "Northern and Eastern Europe": "SE NO FI EE LV LT PL CZ SK HU RO BG UA RU RS HR SI IS GE",
    "Mediterranean": "ES PT IT GR TR CY MA TN DZ MT GI", "Middle East and Central Asia": "IL JO AE OM QA KW SA EG BH IR KZ UZ KG TJ AM AZ",
    "East Africa": "KE TZ UG RW ET BI SS", "Southern Africa": "ZA NA BW ZW ZM MZ SZ LS MG MW AO MU RE SC",
    "West and Central Africa": "GH NG CM GM SN SL CI GA CG CD ST CV BJ TG GQ", "South Asia": "IN LK NP BD BT PK MV",
    "Southeast Asia": "TH VN MY SG ID PH KH LA MM BN TL", "East Asia": "TW JP KR HK CN MN MO", "Australia": "AU",
    "New Zealand and Pacific": "NZ PG FJ NC SB GU US-HI VU WS PF PW MP"}


@njit(nogil=True, cache=False)
def keep_lines(text, column_of, n_columns, share, out):
    """Copy the wanted columns of the wanted lines of TSV into out; returns (bytes, lines read, lines kept)."""
    start, end = np.zeros(12, np.int64), np.zeros(12, np.int64)
    size = lines = kept = field = field_start = 0
    for i in range(len(text)):
        c = text[i]
        if c != 9 and c != 10:
            continue
        if field < n_columns and column_of[field] >= 0:
            start[column_of[field]], end[column_of[field]] = field_start, i
        field += 1
        field_start = i + 1
        if c != 10:
            continue
        whole = field == n_columns
        field = 0
        lines += 1
        if not whole:
            continue
        if text[start[TYPE]] != 72 or text[start[COMPLETE]] not in (49, 84, 116):  # H; 1, T, t
            continue
        a, b = start[COUNTRY], end[LOCALITY]
        if end[COUNTRY] - a != 2 or end[MINUTES] == start[MINUTES] or end[DATE] - start[DATE] < 10:
            continue
        x, y = text[a] - 65, text[a + 1] - 65
        number = (text[b - 2] - 48) * 10 + text[b - 1] - 48 if b - start[LOCALITY] >= 3 else 100
        if not (0 <= x < 26 and 0 <= y < 26) or not 0 <= number < share[x * 26 + y]:
            continue
        d = start[DATE]
        if (text[d] - 48) * 1000 + (text[d+1] - 48) * 100 + (text[d+2] - 48) * 10 + text[d+3] - 48 < 2015:
            continue
        # species, issf, form, domestic; not spuh, slash, hybrid, intergrade
        g = start[CATEGORY]
        if not (text[g] == 102 or text[g] == 100 or (text[g] == 105 and text[g+1] == 115)
                or (text[g] == 115 and text[g+1] == 112 and text[g+2] == 101)):
            continue
        if end[COUNT] - start[COUNT] == 1 and text[start[COUNT]] == 48:
            continue
        for w in (LIST, GROUP, LOCALITY, COUNTRY, STATE, DATE, MINUTES, NAME):
            for j in range(start[w], end[w]):
                out[size] = text[j]
                size += 1
            out[size] = 9
            size += 1
        out[size - 1] = 10
        kept += 1
    return size, lines, kept


class Order:
    """How the file is sorted, from a few thousand lines of each block: decides if part of it could do."""

    def __init__(self, column_of: np.ndarray):
        self.at = {k: int(np.flatnonzero(column_of == k)[0]) for k in (LIST, NAME, COUNTRY, LOCALITY)}
        self.same = dict.fromkeys(self.at, 0)
        self.values: dict[int, set[str]] = {k: set() for k in self.at}
        self.pairs = 0

    def add(self, text: bytes) -> None:
        rows = [x.split("\t") for x in text[:2_000_000].decode("utf-8", "replace").split("\n")[:2000]]
        rows = [x for x in rows if len(x) > max(self.at.values())]
        for a, b in zip(rows, rows[1:], strict=False):
            self.pairs += 1
            for k, i in self.at.items():
                self.same[k] += a[i] == b[i]
        for k in (COUNTRY, NAME):
            self.values[k].update(x[self.at[k]] for x in rows)

    def report(self) -> None:
        pct = {k: self.same[k] / max(self.pairs, 1) for k in self.same}
        print(f"Row order: the next row has the same checklist {pct[LIST]:.0%}, species {pct[NAME]:.0%}, hotspot {pct[LOCALITY]:.0%}, "
              f"country {pct[COUNTRY]:.0%} of the time. Countries seen: {len(self.values[COUNTRY])} "
              f"({', '.join(sorted(self.values[COUNTRY])[:12])}), species seen: {len(self.values[NAME])}.")


def read_file(src: Path, out: Path, trial_bytes: int | None) -> bool:
    share = np.zeros(676, np.int64) + 100
    for code, percent in SHARE.items():
        share[(ord(code[0]) - 65) * 26 + ord(code[1]) - 65] = percent
    total = src.stat().st_size
    limit = min(total, trial_bytes or total)
    blocks: queue.Queue = queue.Queue(2)
    failed: list[BaseException] = []
    count = {"lines": 0, "kept": 0, "text": 0}
    column_of = None
    order = None

    def work() -> None:
        room = np.empty(0, np.uint8)
        try:
            with igzip.open(out.with_suffix(".tmp"), "wb", compresslevel=1) as f:
                while (block := blocks.get()) is not None:
                    if len(room) < len(block):
                        room = np.empty(len(block) * 5 // 4, np.uint8)
                    size, lines, kept = keep_lines(np.frombuffer(block, np.uint8), column_of, len(column_of), share, room)
                    f.write(memoryview(room)[:size])
                    count["lines"] += lines
                    count["kept"] += kept
                    count["text"] += len(block)
        except BaseException as e:  # raised in the main thread
            failed.append(e)
            while blocks.get() is not None:
                pass

    worker = threading.Thread(target=work)
    started = last = time.monotonic()
    done, rest = 0, b""
    unpacker = isal_zlib.decompressobj(31)
    with open(src, "rb") as f:
        try:
            while done < limit and not failed and (packed := f.read(1 << 20)):
                done += len(packed)
                while packed:
                    if unpacker.eof:  # a .gz may be several, one after the other, or padded
                        packed = packed.lstrip(b"\0")
                        if not packed:
                            break
                        unpacker = isal_zlib.decompressobj(31)
                    text = rest + unpacker.decompress(packed)
                    packed = unpacker.unused_data if unpacker.eof else b""
                    cut = text.rfind(b"\n") + 1
                    rest, text = text[cut:], text[:cut]
                    if column_of is None:
                        if not text:
                            continue
                        first, text = text.split(b"\n", 1)
                        names = first.decode("utf-8-sig").rstrip("\r").split("\t")
                        if missing := [c for c in COLUMNS if c not in names]:
                            sys.exit(f"{src} has no column {', '.join(missing)}. Its columns: {names}")
                        column_of = np.array([COLUMNS.index(c) if c in COLUMNS else -1 for c in names], np.int64)
                        order = Order(column_of)
                        worker.start()
                    if text:
                        if trial_bytes and order:
                            order.add(text)
                        blocks.put(text)
                if time.monotonic() - last > 60:
                    last = time.monotonic()
                    pace = done / (last - started)
                    print(f"{done / total:6.1%} read, {count['kept']:,} sightings kept, {pace / 1e6:.0f} MB/s, "
                          f"about {(limit - done) / pace / 60:.0f} minutes left", flush=True)
        finally:
            if worker.ident:
                blocks.put(None)
                worker.join()
    if failed:
        raise failed[0]
    seconds = time.monotonic() - started
    print(f"read {done / 1e9:.1f} GB in {seconds / 60:.1f} minutes: {count['lines']:,} sightings, kept {count['kept']:,}, {count['text'] / seconds / 1e6:.0f} MB of text a second", flush=True)
    if trial_bytes and order:
        order.report()
    if trial_bytes:
        print(f"Trial only. At this pace the whole file takes about {total / done * seconds / 3600:.1f} hours and the "
              f"intermediate file at most about {out.with_suffix('.tmp').stat().st_size * total / done / 1e9:.1f} GB "
              "(a rough guess: the start of the file isn't typical).")
        out.with_suffix(".tmp").unlink()
        return False
    if rest or not unpacker.eof:
        sys.exit("The file ends too early: it is cut off or still being written.")
    out.with_suffix(".tmp").rename(out)
    return True


PARTS = 64
SUMMARY_ROWS = 20_000_000


@njit(nogil=True, cache=False)
def route(text, part_of_line, line_end, years, countries):
    """Which part each line goes to, by its hotspot, so a hotspot's rows end up together. Returns the number of lines."""
    lines = field = field_start = 0
    part = 0
    for i in range(len(text)):
        c = text[i]
        if c != 9 and c != 10:
            continue
        if field == 2:  # L123456
            number = 0
            for j in range(field_start + 1, i):
                number = number * 10 + text[j] - 48
            part = (number // 100) % PARTS
        elif field == 3:
            countries[(text[field_start] - 65) * 26 + text[field_start + 1] - 65] += 1
        elif field == 5:
            d = field_start
            years[(text[d+1] - 48) * 100 + (text[d+2] - 48) * 10 + text[d+3] - 48] += 1
        field += 1
        field_start = i + 1
        if c == 10:
            part_of_line[lines] = part
            line_end[lines] = i + 1
            lines += 1
            field = 0
    return lines


@njit(nogil=True, cache=False)
def gather(text, part_of_line, line_end, lines, out, starts):
    """The lines sorted by part, in out; part p is out[starts[p]:starts[p + 1]]."""
    starts[:] = 0
    begin = 0
    for k in range(lines):
        starts[part_of_line[k] + 1] += line_end[k] - begin
        begin = line_end[k]
    for p in range(PARTS):
        starts[p + 1] += starts[p]
    at = starts[:-1].copy()
    begin = 0
    for k in range(lines):
        size = line_end[k] - begin
        p = part_of_line[k]
        out[at[p]:at[p] + size] = text[begin:line_end[k]]
        at[p] += size
        begin = line_end[k]


def split(rows: Path, parts: Path) -> None:
    """Deal the kept rows into PARTS files by hotspot, so each can be worked through in little memory."""
    parts.mkdir(exist_ok=True)
    years, countries = np.zeros(1000, np.int64), np.zeros(676, np.int64)
    total = summarized = 0
    rest = b""
    print("splitting the kept rows by hotspot (what each stretch of the file holds, as a check on its order):", flush=True)

    def summary() -> None:
        share = np.cumsum(years) / max(years.sum(), 1)
        low, mid, high = (2000 + int(np.searchsorted(share, q)) for q in (.1, .5, .9))
        top = ", ".join(f"{chr(65 + i // 26)}{chr(65 + i % 26)} {countries[i] / countries.sum():.0%}" for i in np.argsort(-countries)[:4])
        print(f"  rows to {total / 1e6:.0f} million: years {low}-{high}, middle {mid}; {top}", flush=True)
        years[:] = 0
        countries[:] = 0

    files = [igzip.open(parts / f"{p}.tsv.gz", "wb", compresslevel=1) for p in range(PARTS)]
    with igzip.open(rows, "rb") as f:
        while True:
            block = f.read(8 << 20)
            text = rest + block if block else rest
            cut = text.rfind(b"\n") + 1
            rest, text = text[cut:], text[:cut]
            if text:
                data = np.frombuffer(text, np.uint8)
                part_of_line, line_end = np.empty(len(data) // 16 + 1, np.int64), np.empty(len(data) // 16 + 1, np.int64)
                lines = route(data, part_of_line, line_end, years, countries)
                out, starts = np.empty(len(data), np.uint8), np.empty(PARTS + 1, np.int64)
                gather(data, part_of_line, line_end, lines, out, starts)
                for p in range(PARTS):
                    files[p].write(memoryview(out)[starts[p]:starts[p + 1]])
                total += lines
                if total - summarized >= SUMMARY_ROWS:
                    summarized = total
                    summary()
            if not block:
                break
    for file in files:
        file.close()
    if total > summarized:
        summary()
    (parts / "complete").write_text(str(total))


def work_through(con: duckdb.DuckDBPyConnection, part: Path, per_bin: int) -> None:
    """One part: its hotspots that can show a curve, how often species are seen there, and the checklists to take."""
    for table in ("raw", "lists", "good", "take", "sightings"):
        con.execute(f"DROP TABLE IF EXISTS {table}")
    con.execute(f"""CREATE TEMP TABLE raw AS SELECT substr(list, 2)::BIGINT AS list, TRY_CAST(substr(grp, 2) AS BIGINT) AS grp, substr(loc, 2)::BIGINT AS loc,
            cc, sc, (month(day::DATE) % 12) // 3 AS season, TRY_CAST(mins AS DOUBLE) AS mins, name FROM
        read_csv('{part}', delim='\t', quote='', escape='', header=false, auto_detect=false, ignore_errors=true, compression='gzip',
        columns={{'list': 'VARCHAR', 'grp': 'VARCHAR', 'loc': 'VARCHAR', 'cc': 'VARCHAR', 'sc': 'VARCHAR', 'day': 'VARCHAR', 'mins': 'VARCHAR', 'name': 'VARCHAR'}})""")
    # One copy of a shared checklist. Group ids are made negative so they can't match a checklist's own.
    con.execute("""CREATE TEMP TABLE lists AS SELECT min(list) AS list, loc, cc, sc, season, arg_min(mins, list) AS mins FROM (
            SELECT list, any_value(COALESCE(-grp, list)) AS shared, any_value(loc) AS loc, any_value(cc) AS cc, any_value(sc) AS sc,
                any_value(season) AS season, any_value(mins) AS mins FROM raw GROUP BY list)
        WHERE mins BETWEEN 5 AND 300 GROUP BY shared, loc, cc, sc, season""")
    con.execute("""CREATE TEMP TABLE good AS SELECT COALESCE(a.region, b.region, 'Elsewhere') AS region, cc, loc, season, count(*) AS n
        FROM lists l LEFT JOIN codes a ON a.code = l.sc LEFT JOIN codes b ON b.code = l.cc GROUP BY ALL
        HAVING count(*) FILTER (mins <= 30) >= 14 AND count(*) FILTER (mins > 30 AND mins < 90) >= 14 AND count(*) FILTER (mins >= 90) >= 14""")
    con.execute("INSERT INTO cells SELECT * FROM good")
    con.execute("""CREATE TEMP TABLE sightings AS SELECT DISTINCT l.loc, l.season, l.list, r.name
        FROM raw r JOIN lists l USING (list) SEMI JOIN good g ON g.loc = l.loc AND g.season = l.season""")
    con.execute("""INSERT INTO counts SELECT g.region, g.cc, g.loc, g.season, s.name, count(*) AS k, g.n
        FROM sightings s JOIN good g USING (loc, season) GROUP BY ALL HAVING count(*) >= 5""")
    con.execute(f"""CREATE TEMP TABLE take AS SELECT l.loc, l.season, l.list, l.mins FROM lists l SEMI JOIN good g ON g.loc = l.loc AND g.season = l.season
        QUALIFY row_number() OVER (PARTITION BY loc, season, CASE WHEN mins <= 30 THEN 0 WHEN mins < 90 THEN 1 ELSE 2 END ORDER BY hash(list)) <= {per_bin}""")
    con.execute("INSERT INTO taken SELECT loc, season, list, t.mins, name FROM sightings JOIN take t USING (loc, season, list)")


def choose(rows: Path, out_dir: Path, memory: str, hotspots: int, per_bin: int) -> None:
    parts, scratch = out_dir / "parts", out_dir / "scratch.duckdb"
    if not (parts / "complete").exists():
        split(rows, parts)
    for left_over in (scratch, out_dir / "scratch.duckdb.wal"):
        left_over.unlink(missing_ok=True)
    shutil.rmtree(out_dir / "duckdb_tmp", ignore_errors=True)
    con = duckdb.connect(str(scratch))
    con.execute(f"SET memory_limit='{memory}'; SET threads=2; SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{out_dir / 'duckdb_tmp'}'")
    con.execute("CREATE TABLE codes(code VARCHAR, region VARCHAR)")
    con.executemany("INSERT INTO codes VALUES (?, ?)", [(c, r) for r, cs in REGIONS.items() for c in cs.split()])
    con.execute("CREATE TABLE cells(region VARCHAR, cc VARCHAR, loc BIGINT, season BIGINT, n BIGINT)")
    con.execute("CREATE TABLE counts(region VARCHAR, cc VARCHAR, loc BIGINT, season BIGINT, name VARCHAR, k BIGINT, n BIGINT)")
    con.execute("CREATE TABLE taken(loc BIGINT, season BIGINT, list BIGINT, mins DOUBLE, name VARCHAR)")
    started = time.monotonic()
    for p in range(PARTS):
        work_through(con, parts / f"{p}.tsv.gz", per_bin)
        if p % 8 == 7:
            pace = (time.monotonic() - started) / (p + 1)
            print(f"looked for hotspots in {p + 1} of {PARTS} parts, about {pace * (PARTS - p - 1) / 60:.0f} minutes left", flush=True)
    for table in ("raw", "lists", "good", "take", "sightings"):
        con.execute(f"DROP TABLE IF EXISTS {table}")
    # At random: one season per hotspot, and countries take turns within a region.
    con.execute(f"""CREATE TABLE chosen AS SELECT region, cc, loc, season, 'random' AS why FROM (
        SELECT *, row_number() OVER (PARTITION BY region, cc ORDER BY hash(loc)) AS turn FROM (
            SELECT * FROM cells QUALIFY row_number() OVER (PARTITION BY loc ORDER BY hash(loc * 10 + season)) = 1))
        QUALIFY row_number() OVER (PARTITION BY region ORDER BY turn, hash(loc)) <= {hotspots}""")
    # Species at fewer than 12 of those hotspots get up to 8 more, where they're reported most evenly.
    con.execute("""INSERT INTO chosen SELECT DISTINCT region, cc, loc, season, 'rare species' FROM (
        SELECT c.*, h.loc IS NOT NULL AS have FROM counts c LEFT JOIN chosen h USING (loc, season)
        QUALIFY count(h.loc) OVER (PARTITION BY name) < 12) WHERE NOT have
        QUALIFY row_number() OVER (PARTITION BY name ORDER BY k / n * (1 - k / n) DESC, loc, season) <= 8""")
    result = out_dir / "world_sample.parquet"
    # One row per species on a checklist.
    con.execute(f"""COPY (SELECT c.region, c.cc, loc, season, c.why, t.list, t.mins, t.name FROM taken t JOIN chosen c USING (loc, season)
        ORDER BY region, loc, season, list, name) TO '{result}' (FORMAT parquet, COMPRESSION zstd)""")
    print("\nregion | hotspots that qualify | hotspots | countries | checklists (random picks)")
    for row in con.execute(f"""SELECT r.region, (SELECT count(DISTINCT loc) FROM cells c WHERE c.region = r.region), r.h, r.c, r.l FROM (
            SELECT region, count(DISTINCT loc) AS h, count(DISTINCT cc) AS c, count(DISTINCT list) AS l FROM '{result}' WHERE why = 'random'
            GROUP BY 1) r ORDER BY 1""").fetchall():
        print("  " + " | ".join(map(str, row)))
    total = con.execute(f"SELECT count(DISTINCT list), count(DISTINCT loc), count(DISTINCT loc) FILTER (why <> 'random') FROM '{result}'").fetchall()[0]
    con.close()
    scratch.unlink()
    shutil.rmtree(parts)
    shutil.rmtree(out_dir / "duckdb_tmp", ignore_errors=True)
    print(f"\nDone: {result}, {result.stat().st_size / 1e6:.0f} MB, {total[0]:,} checklists at {total[1]:,} hotspots "
          f"({total[2]:,} added for rarer species).\n{rows} is kept in case the picks need redoing; delete it when they don't.")


def be_polite() -> None:
    """Lowest priority, first to go if the server runs short, and a memory limit of its own."""
    os.nice(19)
    with contextlib.suppress(OSError):
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], check=False)
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")

    def watch() -> None:
        while True:
            used = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
            if used > MEMORY_LIMIT:
                print(f"stopped: using {used / 1e9:.1f} GB of memory", file=sys.stderr, flush=True)
                os._exit(3)
            time.sleep(0.5)

    threading.Thread(target=watch, daemon=True).start()


def main() -> None:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("source", type=Path)
    p.add_argument("out_dir", type=Path)
    p.add_argument("--trial", action="store_true", help="read only the first 2 GB, to see the pace")
    p.add_argument("--memory", default="700MB", help="for DuckDB, after the read")
    p.add_argument("--hotspots", type=int, default=250, help="per region")
    p.add_argument("--per-bin", type=int, default=30, help="short, medium and long checklists per hotspot")
    a = p.parse_args()
    be_polite()
    a.out_dir = a.out_dir.resolve()
    a.out_dir.mkdir(parents=True, exist_ok=True)
    rows = a.out_dir / "kept.tsv.gz"
    if a.trial or not rows.exists():
        if not read_file(a.source, rows, 2_000_000_000 if a.trial else None):
            return
    else:
        print(f"{rows} is there already: not reading the world file again")
    choose(rows, a.out_dir, a.memory, a.hotspots, a.per_bin)


if __name__ == "__main__":
    main()
