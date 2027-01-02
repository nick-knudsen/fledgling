"""EDA of hotspot names, to find every way they say a hotspot has restricted
access, is private, is a general area that asks for a more specific hotspot, is a
stakeout for one rare bird, is out at sea (pelagic), or is kept only for old
checklists (historical), in any language, before the name filters are settled.

Run it on the world database (hotspots worldwide), or on one state's eBird
Basic Dataset file or a Parquet copy of one:

    uv run python scripts/hotspot_access_names_eda.py data/combined.duckdb \\
        --out data/eda/hotspot-names

It doesn't guess languages. It counts three things:

1. Every tag in brackets, like "(restricted access)", "(acceso restringido)"
   or "(please use more specific hotspots)", by how many hotspots and countries
   use it. eBird hotspot names put such notes in tags, so they show up near the
   top in whatever language they're written.
2. Phrases around access-like, general-area, stakeout, pelagic and historical words from
   lists in many languages and scripts, to catch notes written outside brackets ("Finca X -
   propiedad privada", "Parque Y--area geral").
3. What the current filters catch, by country.

With --sampling, eBird's sampling event file (one row per checklist), it also
compares ways to find pelagic hotspots: by name, by the share of a hotspot's
checklists that use the pelagic protocol, and by both:

    uv run python scripts/hotspot_access_names_eda.py data/combined.duckdb \\
        --out data/eda/hotspot-names --sampling data/ebd_sampling_relFeb-2026.txt

Where the coastline is installed (`uv run --group pipeline`), it compares finding
them by distance from land as well.

The sampling file is read whole once, and the counts per hotspot are kept in --out,
so a later run with the same file is quick.

Each tag or phrase is marked with how much of it the current filters already
match. Outputs, in --out: report.md, tags.csv and phrases.csv, and with
--sampling pelagic.csv, and with the coastline offshore.csv. Nothing is uploaded anywhere.
"""

import argparse
import gzip
import os
import sys
from pathlib import Path

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import coast_distance  # noqa: E402
import frequency_data_pipeline as fdp  # noqa: E402

# Lower-case stems, compared with accents stripped. Discovery only: a hit here
# is a candidate for the reader to judge, not a flag.
ACCESS_STEMS: tuple[str, ...] = (
    # English
    "access", "restrict", "limited", "permission", "permit", "closed",
    "members", "residents", "authori", "no entry", "trespass", "gated",
    # Spanish, Portuguese, Italian, French, Catalan
    "acceso", "acesso", "accesso", "acces", "restring", "restrit", "ristrett",
    "restreint", "limitad", "limitat", "permiso",
    "permis", "permes", "autoriz", "autoris", "cerrad", "fechad", "chius", "ferme",
    "prohib", "proib", "interdit", "vietat", "socios", "residentes", "solo con", "somente",
    "apenas com", "sur rendez", "con cita", "agendad",
    # German, Dutch, Nordic
    "zugang", "zutritt", "eingeschrank", "beschrank", "genehmig", "verbot",
    "betreten", "toegang", "beperkt", "verboden", "tilgang", "adgang",
    "tilltrade", "atkomst",
    # Central and Eastern Europe, Turkey
    "dostep", "pristup", "zakaz", "erisim",
    # Cyrillic, Greek, Hebrew, Arabic
    "доступ", "закрыт", "пропуск", "πρόσβαση", "גישה", "ممنوع",
    # Chinese, Japanese, Korean, Thai
    "禁止", "立入", "非公開", "許可", "限定", "出入",
    "출입", "통제", "ห้าม",
)
PRIVATE_STEMS: tuple[str, ...] = (
    # English, Spanish, Portuguese, Italian, French, Catalan, German, Dutch, Nordic
    "private", "privad", "privat", "prive", "propiedad", "propriedade", "propriet",
    # Central and Eastern Europe, Turkey
    "prywat", "soukrom", "ozel",
    # Cyrillic, Greek, Hebrew, Arabic
    "частн", "приват", "ιδιωτικ", "פרטי", "خاص",
    # Chinese, Japanese, Korean, Thai
    "私人", "私有", "私家", "사유지", "ส่วนบุคคล",
)
GENERAL_AREA_STEMS: tuple[str, ...] = (
    # English
    "general area", "more specific", "use a specific", "general location", "vicinity",
    # Spanish, Portuguese, Italian, French, Catalan
    "area general", "zona general", "area geral", "zona geral", "area generale",
    "zona generale", "zone generale", "secteur general", "especific", "specifiq",
    "specific", "precis", "generic", "generica", "generico", "en general",
    # German, Dutch, Nordic, Eastern Europe
    "allgemein", "gesamtgebiet", "algemeen", "algemeen gebied", "generelt",
    "allmant", "ogolny", "obecn",
    # Cyrillic, Greek, CJK
    "общ", "γενικ", "一般", "全域", "全体", "全区", "전체", "일반",
)
# Stakeouts are hotspots made for one rare bird, usually for a short time, so
# besides "stakeout" look for words for a rarity, a vagrant and a temporary spot.
STAKEOUT_STEMS: tuple[str, ...] = (
    # English
    "stakeout", "stake-out", "stake out", "staked out", "rarity", "rare bird", "vagrant",
    "twitch", "temporary", "continuing",
    # Spanish, Portuguese, Italian, French, Catalan
    "rareza", "ave rara", "aves raras", "divagante", "accidental", "temporal", "raridade",
    "vagante", "temporari", "rarita", "uccello raro", "accidentale",
    "rarete", "oiseau rare", "erratique", "occasionnel", "temporaire",
    # German, Dutch, Nordic
    "seltenheit", "seltener vogel", "irrgast", "ausnahmeerscheinung", "zeldzaamheid",
    "dwaalgast", "zeldzame", "tijdelijk", "sjaelden", "sallsynt", "harvinainen", "sjelden",
    # Central and Eastern Europe, Turkey
    "rzadkosc", "zalatuj", "vzacn", "nadir",
    # Cyrillic, Greek, Hebrew, Arabic
    "залет", "залёт", "редк", "σπάνι", "נדיר", "نادر",
    # Chinese, Japanese, Korean, Thai
    "迷鸟", "迷鳥", "稀有", "珍鳥", "珍稀", "희귀", "미조", "หายาก",
)
# Pelagic hotspots are out at sea, birded from a boat. Ferry hits are often the
# terminal, and open water can be a lake, so read those with care.
PELAGIC_STEMS: tuple[str, ...] = (
    # English
    "pelagic", "offshore", "off shore", "nautical", "nmi", "seamount", "open ocean",
    "open water", "at sea", "ferry",
    # Spanish, Portuguese, Italian, French, Catalan
    "pelagiq", "altamar", "alta mar", "alto mar", "mar adentro", "mar abierto", "mar aberto",
    "mare aperto", "haute mer", "pleine mer", "au large", "millas", "milhas", "transbordador",
    # German, Dutch, Nordic
    "pelagisch", "pelagisk", "hochsee", "offene see", "volle zee", "apent hav", "oppna havet",
    # Central and Eastern Europe, Turkey
    "pelagicz", "otwarte morze", "acik deniz",
    # Cyrillic, Greek, Hebrew, Arabic
    "пелаг", "открытое море", "πελαγ", "πελάγ", "ים פתוח", "عرض البحر",
    # Chinese, Japanese, Korean, Thai
    "外海", "外洋", "遠洋", "远洋", "航路", "먼바다", "원양", "ทะเลเปิด",
)
HISTORICAL_STEMS = [
    "historical", "historic ", "historico", "historica", "historique", "do not use", "no usar",
    "no utilizar", "nao usar", "nao utilizar", "ne pas utiliser", "nicht nutzen", "niet gebruiken",
    "retired", "inactive", "defunct", "deprecated", "obsolete", "no longer", "歷史記", "历史记",
    "היסטורי",
]
CATEGORIES = {
    "restricted_access": (ACCESS_STEMS, fdp.RESTRICTED_ACCESS_PATTERNS),
    "private": (PRIVATE_STEMS, fdp.PRIVATE_PATTERNS),
    "general_area": (GENERAL_AREA_STEMS, fdp.GENERAL_AREA_PATTERNS),
    "stakeout": (STAKEOUT_STEMS, fdp.STAKEOUT_PATTERNS),
    "pelagic": (PELAGIC_STEMS, fdp.PELAGIC_PATTERNS),
    "historical": (HISTORICAL_STEMS, fdp.HISTORICAL_PATTERNS),
}


# Shares of pelagic-protocol checklists to try as the cut for a pelagic hotspot.
PELAGIC_CUTS = (0.1, 0.25, 0.5, 0.75, 0.9)
# Below this many checklists a share says little, so only the name counts.
MIN_CHECKLISTS = 5
RECENT_YEARS = 10


def names_sql(path: Path, con: duckdb.DuckDBPyConnection,
              columns_sql: str = "locality, country") -> str:
    """The distinct `columns_sql` of real eBird hotspots. A .duckdb file is
    attached to `con` read-only as `src`."""
    if path.suffix == ".duckdb":
        con.execute(f"ATTACH IF NOT EXISTS '{path}' AS src (READ_ONLY)")
        columns = {r[0] for r in con.execute(
            "SELECT column_name FROM duckdb_columns() "
            "WHERE database_name = 'src' AND table_name = 'hotspots'").fetchall()}
        real = "WHERE NOT COALESCE(synthetic, false)" if "synthetic" in columns else ""
        return f"SELECT DISTINCT {columns_sql} FROM src.hotspots {real}"
    if path.suffix == ".parquet":
        return (f"SELECT DISTINCT {columns_sql} FROM read_parquet('{path}') "
                "WHERE locality_type = 'H'")
    return (f"SELECT DISTINCT {columns_sql} FROM ({fdp.ebd_source_sql(path)}) "
            "WHERE locality_type = 'H'")


def analyse(path: Path, top: int = 300) -> dict[str, pd.DataFrame]:
    """Tags, phrases and per-country counts for the hotspot names in `path`."""
    con = duckdb.connect()
    sql = names_sql(path, con)
    flags = ", ".join(f"{fdp.name_matches_sql('locality', patterns)} AS {name}"
                      for name, (_, patterns) in CATEGORIES.items())
    con.execute(f"""CREATE TABLE names AS SELECT locality, country,
                    lower(strip_accents(locality)) AS plain, {flags}
                    FROM ({sql}) WHERE locality IS NOT NULL""")
    counts = ", ".join(f"count(*) FILTER ({name})" for name in CATEGORIES)
    summary = con.execute(f"SELECT count(*) AS hotspots, {counts} FROM names").fetchdf()
    summary.columns = ["hotspots", *CATEGORIES]

    stems = pd.DataFrame([{"category": name, "stem": s.lower()}
                          for name, (words, _) in CATEGORIES.items() for s in words])
    con.register("stems_df", stems.drop_duplicates())
    con.execute(r"""CREATE TABLE tags AS
        SELECT trim(lower(strip_accents(tag))) AS tag, * EXCLUDE (tag, plain)
        FROM (SELECT unnest(regexp_extract_all(locality, '[(\[]([^()\[\]]+)[)\]]', 1)) AS tag,
                     * FROM names)""")
    pct = ", ".join(f"round(100 * avg({name}::INT)) AS pct_{name}" for name in CATEGORIES)
    tags = con.execute(f"""
        SELECT tag, count(*) AS hotspots, count(DISTINCT country) AS countries, {pct},
            (SELECT string_agg(DISTINCT category, ', ') FROM stems_df
             WHERE contains(tag, stem)) AS looks_like,
            arg_min(locality, length(locality)) AS example
        FROM tags GROUP BY tag ORDER BY hotspots DESC LIMIT {top}""").fetchdf()

    # The same by country, without the flagged ones: a note used in one country, in
    # its language, is too rare to show up among the world's tags.
    unflagged = con.execute(f"""
        SELECT country, tag, count(*) AS hotspots, arg_min(locality, length(locality)) AS example
        FROM tags WHERE NOT ({' OR '.join(CATEGORIES)}) GROUP BY country, tag HAVING count(*) > 1
        QUALIFY row_number() OVER (PARTITION BY country ORDER BY count(*) DESC, tag) <= 45
        ORDER BY country, hotspots DESC, tag""").fetchdf()

    # Phrases: pairs of neighbouring words with a stem in them, so "propiedad
    # privada" and "acceso restringido" are counted across every hotspot that
    # uses them, whatever else the name says.
    con.execute(r"""CREATE TABLE bigrams AS
        WITH words AS (
            SELECT locality, country, * EXCLUDE (locality, country, plain),
                string_split_regex(trim(regexp_replace(plain, '[\s()\[\],;:/."\-–—]+', ' ', 'g')),
                                   ' ') AS w
            FROM names
        )
        SELECT locality, country, * EXCLUDE (locality, country, w, i),
            w[i] || ' ' || w[i + 1] AS phrase
        FROM (SELECT *, unnest(range(1, len(w))) AS i FROM words)""")
    phrases = []
    for name in CATEGORIES:
        df = con.execute(f"""
            SELECT '{name}' AS category, phrase,
                count(DISTINCT locality) AS hotspots, count(DISTINCT country) AS countries,
                round(100 * avg({name}::INT)) AS pct_already_flagged,
                arg_min(locality, length(locality)) AS example
            FROM bigrams
            WHERE EXISTS (SELECT 1 FROM stems_df s
                          WHERE s.category = '{name}' AND contains(phrase, s.stem))
            GROUP BY phrase ORDER BY hotspots DESC""").fetchdf()
        phrases.append(df)

    by_country = con.execute(f"""
        SELECT country, count(*) AS hotspots, {counts.replace('count(*) FILTER', 'count(*) FILTER')}
        FROM names GROUP BY country ORDER BY 3 DESC, 4 DESC LIMIT 100""").fetchdf()
    by_country.columns = ["country", "hotspots", *CATEGORIES]
    con.close()
    return {"summary": summary, "tags": tags, "phrases": pd.concat(phrases, ignore_index=True),
            "by_country": by_country, "unflagged": unflagged}


def protocol_counts(sampling: Path, out: Path) -> Path:
    """Checklists per hotspot and year, and how many used the pelagic protocol,
    from eBird's sampling event file (.txt or .txt.gz), as a Parquet file in
    `out`. Kept there, named after the file and its size, because the world's
    file is over 40 GB. A shared checklist counts once. Only the protocols the
    pipeline keeps count, complete or not."""
    out.mkdir(parents=True, exist_ok=True)
    name = f"{sampling.name.split('.')[0]}_{sampling.stat().st_size}"
    counts = out / f"protocol_counts_{name}.parquet"
    if counts.exists():
        return counts
    opener = gzip.open if sampling.suffix == ".gz" else open
    with opener(sampling, "rt", encoding="utf-8") as f:
        header = f.readline().rstrip("\r\n").split("\t")
    # Older releases call the column PROTOCOL TYPE.
    protocol = next((c for c in ("PROTOCOL NAME", "PROTOCOL TYPE") if c in header), None)
    if protocol is None or "LOCALITY ID" not in header:
        raise SystemExit(f"{sampling} doesn't look like eBird's sampling event file")

    def number(column: str) -> str:
        return f"TRY_CAST(regexp_extract(\"{column}\", '(\\d+)$', 1) AS BIGINT)"

    con = duckdb.connect()
    fdp.configure(con, "3GB", str(out / "tmp"))
    partial = counts.with_suffix(".partial")
    con.execute(f"""COPY (
        WITH checklists AS (
            SELECT {number("LOCALITY ID")} AS locality_id,
                COALESCE(-{number("GROUP IDENTIFIER")},
                         {number("SAMPLING EVENT IDENTIFIER")}) AS checklist_id,
                min(year(TRY_CAST("OBSERVATION DATE" AS DATE))) AS year,
                bool_or("{protocol}" ILIKE '%pelagic%') AS pelagic
            FROM read_csv('{sampling}', delim='\t', quote='', escape='', header=true,
                          all_varchar=true, ignore_errors=true)
            WHERE "LOCALITY TYPE" = 'H' AND ("{protocol}" ILIKE '%pelagic%'
                OR (true {fdp.protocol_filter(f'"{protocol}"')}))
            GROUP BY 1, 2
        )
        SELECT locality_id, year, count(*) AS checklists,
            count(*) FILTER (pelagic) AS pelagic_checklists
        FROM checklists GROUP BY 1, 2
    ) TO '{partial}' (FORMAT parquet)""")
    con.close()
    os.replace(partial, counts)
    return counts


def compare_pelagic(path: Path, counts: Path) -> dict[str, pd.DataFrame]:
    """Pelagic hotspots by name, by protocol and by both, for hotspots in `path`
    with the checklists in `counts` (see protocol_counts)."""
    con = duckdb.connect()
    sql = names_sql(path, con, "locality_id, locality, country, latitude, longitude")
    con.execute(f"""CREATE TABLE spots AS
        WITH per_hotspot AS (
            SELECT locality_id, sum(checklists)::BIGINT AS checklists,
                sum(pelagic_checklists)::BIGINT AS pelagic_checklists,
                sum(checklists) FILTER (recent)::BIGINT AS recent_checklists,
                sum(pelagic_checklists) FILTER (recent)::BIGINT AS recent_pelagic
            FROM (SELECT *, year > max(year) OVER () - {RECENT_YEARS} AS recent
                  FROM read_parquet('{counts}'))
            GROUP BY 1
        )
        SELECT h.*, {fdp.name_matches_sql('locality', fdp.PELAGIC_PATTERNS)} AS by_name,
            COALESCE(checklists, 0) AS checklists,
            COALESCE(pelagic_checklists, 0) AS pelagic_checklists,
            pelagic_checklists / checklists AS share,
            recent_pelagic / recent_checklists AS recent_share,
            COALESCE(checklists, 0) >= {MIN_CHECKLISTS} AS enough
        FROM ({sql}) h LEFT JOIN per_hotspot USING (locality_id)""")

    rules = con.execute(f"""
        SELECT printf('%d%% or more', round(100 * cut)::INT) AS pelagic_share,
            count(*) FILTER (by_name) AS name_only_rule,
            count(*) FILTER (enough AND share >= cut) AS protocol_rule,
            count(*) FILTER (by_name OR (enough AND share >= cut)) AS name_or_protocol,
            count(*) FILTER (by_name AND enough AND share >= cut) AS name_and_protocol,
            count(*) FILTER (NOT by_name AND enough AND share >= cut) AS protocol_adds
        FROM spots, (SELECT unnest([{', '.join(map(str, PELAGIC_CUTS))}]) AS cut)
        GROUP BY cut ORDER BY cut""").fetchdf()
    shares = con.execute("""
        SELECT CASE WHEN share = 0 THEN 'none' WHEN share = 1 THEN 'all'
                    ELSE printf('%d-%d%%', 10 * floor(10 * share)::INT,
                                10 * floor(10 * share)::INT + 10) END AS pelagic_share,
            count(*) AS hotspots, count(*) FILTER (by_name) AS named_pelagic
        FROM spots WHERE enough GROUP BY 1 ORDER BY min(share)""").fetchdf()
    spots = con.execute("""
        SELECT locality_id, locality, country, latitude, longitude, by_name, checklists,
            pelagic_checklists, round(100 * share) AS pct_pelagic,
            round(100 * recent_share) AS pct_pelagic_recent
        FROM spots WHERE by_name OR pelagic_checklists > 0
        ORDER BY checklists DESC, locality_id""").fetchdf()
    con.close()
    return {"pelagic_rules": rules, "pelagic_shares": shares, "pelagic": spots}


def compare_offshore(path: Path) -> dict[str, pd.DataFrame] | None:
    """Pelagic hotspots by name and by distance from land, for hotspots in
    `path`, or None if the coastline isn't installed."""
    edges = coast_distance.load_edges()
    if edges is None:
        return None
    con = duckdb.connect()
    sql = names_sql(path, con, "locality_id, locality, country, latitude, longitude")
    spots = con.execute(f"SELECT * FROM ({sql}) WHERE latitude IS NOT NULL").fetchdf()
    spots["km"] = coast_distance.km_offshore(
        spots["longitude"].to_numpy(), spots["latitude"].to_numpy(), edges)
    con.register("spots_df", spots)
    con.execute(f"""CREATE TABLE spots AS SELECT *,
        {fdp.name_matches_sql('locality', fdp.PELAGIC_PATTERNS)} AS by_name,
        {fdp.offshore_sql()} AS offshore FROM spots_df""")
    rules = con.execute(f"""
        SELECT count(*) FILTER (by_name) AS by_name,
            count(*) FILTER (offshore) AS offshore,
            count(*) FILTER (by_name OR offshore) AS either,
            count(*) FILTER (by_name AND offshore) AS both,
            count(*) FILTER (NOT by_name AND NOT offshore
                             AND km >= {fdp.PELAGIC_KM}) AS neither_but_out
        FROM spots""").fetchdf()
    listed = con.execute(f"""
        SELECT locality_id, locality, country, round(km, 1) AS km, by_name, offshore
        FROM spots WHERE by_name OR km >= {fdp.PELAGIC_KM}
        ORDER BY km DESC, locality_id""").fetchdf()
    con.close()
    return {"offshore_rules": rules, "offshore": listed}


def table(df: pd.DataFrame, limit: int) -> str:
    """A Markdown table of the first `limit` rows."""
    if df.empty:
        return "_none_"

    def cell(v: object) -> str:
        return "" if pd.isna(v) else str(v).replace("|", "\\|")  # type: ignore[call-overload]

    rows = df.head(limit)
    lines = ["| " + " | ".join(rows.columns) + " |", "|" + "---|" * len(rows.columns)]
    lines += ["| " + " | ".join(cell(v) for v in r) + " |" for r in rows.itertuples(index=False)]
    return "\n".join(lines)


def pelagic_report(result: dict[str, pd.DataFrame]) -> list[str]:
    """The report's lines comparing the ways to find pelagic hotspots."""
    spots = result["pelagic"][["locality", "country", "by_name", "checklists",
                               "pct_pelagic", "pct_pelagic_recent"]]
    enough = spots["checklists"] >= MIN_CHECKLISTS
    by_name, pct = spots["by_name"], spots["pct_pelagic"]
    return [
        "## Pelagic hotspots: name, protocol or both", "",
        "`pct_pelagic` is the share of a hotspot's checklists that use eBird's pelagic protocol, "
        f"and `pct_pelagic_recent` the same for the latest {RECENT_YEARS} years. Hotspots with "
        f"fewer than {MIN_CHECKLISTS} checklists are judged by name only.", "",
        "How many hotspots each rule finds, by where the share is cut:", "",
        table(result["pelagic_rules"], 20), "",
        "How the share is spread. A good cut is where few hotspots fall:", "",
        table(result["pelagic_shares"], 20), "",
        "### Half or more pelagic checklists, but the name doesn't say so", "",
        table(spots[enough & ~by_name & (pct >= 50)], 100), "",
        "### In between (10-50%), and the name doesn't say so", "",
        "Often a mix of boat trips and lists from shore.", "",
        table(spots[enough & ~by_name & (pct >= 10) & (pct < 50)], 100), "",
        "### Named pelagic, but under 10% pelagic checklists", "",
        "Either the name pattern is wrong, or the lists used another protocol.", "",
        table(spots[enough & by_name & (pct < 10)], 100), ""]


def offshore_report(result: dict[str, pd.DataFrame]) -> list[str]:
    """The report's lines comparing names with distance from land."""
    spots = result["offshore"]
    by_name, offshore = spots["by_name"], spots["offshore"]
    columns = ["locality", "country", "km"]
    return [
        "## Pelagic hotspots: name or distance from land", "",
        f"Offshore means {fdp.PELAGIC_KM} km or more from land with a word for water or a boat in "
        f"the name, or {fdp.PELAGIC_KM_UNNAMED} km or more with no word for land. The coastline "
        "lacks some small islands and reclaimed land. `offshore.csv` has every one.", "",
        table(result["offshore_rules"], 1), "",
        "### Offshore, but the name doesn't say so", "",
        table(spots.loc[offshore & ~by_name, columns], 150), "",
        "### Far from land, but left out for its name", "",
        "Mostly islands and coasts the coastline lacks.", "",
        table(spots.loc[~offshore & ~by_name, columns], 100), ""]


def report(result: dict[str, pd.DataFrame], source: Path) -> str:
    s = result["summary"].iloc[0]
    tags, phrases = result["tags"], result["phrases"]
    flagged = ", ".join(f"{int(s[name]):,} {name}" for name in CATEGORIES)
    lines = [f"# Restricted-access, private, general-area, stakeout, pelagic and "
             f"historical wording in hotspot names ({source.name})", "",
             f"{int(s['hotspots']):,} hotspots; the current filters flag {flagged}.", ""]
    for name in CATEGORIES:
        lines += [f"## Bracketed tags that look like {name}", "",
                  table(tags[tags["looks_like"].fillna("").str.contains(name)], 100), "",
                  f"## {name} phrases the filter mostly misses", "",
                  table(phrases[(phrases["category"] == name)
                                & (phrases["pct_already_flagged"] < 50)], 150), ""]
    if "offshore" in result:
        lines += offshore_report(result)
    if "pelagic" in result:
        lines += pelagic_report(result)
    lines += ["## All bracketed tags, most used first",
              "Scan these for notes in a language the word lists miss.", "",
              table(tags, 150), "",
              "## What the filters flag now, by country", "",
              table(result["by_country"], 60), ""]
    return "\n".join(lines)


def write_outputs(result: dict[str, pd.DataFrame], source: Path, out: Path) -> Path:
    """Write report.md, tags.csv, phrases.csv, unflagged_by_country.csv and, if
    compared, pelagic.csv and offshore.csv to `out`; return the report's path."""
    out.mkdir(parents=True, exist_ok=True)
    result["tags"].to_csv(out / "tags.csv", index=False)
    result["phrases"].to_csv(out / "phrases.csv", index=False)
    result["unflagged"].to_csv(out / "unflagged_by_country.csv", index=False)
    if "pelagic" in result:
        result["pelagic"].to_csv(out / "pelagic.csv", index=False)
    if "offshore" in result:
        result["offshore"].to_csv(out / "offshore.csv", index=False)
    path = out / "report.md"
    path.write_text(report(result, source), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path,
                        help="combined.duckdb, an EBD .txt/.txt.gz, or observations.parquet")
    parser.add_argument("--out", type=Path, default=Path("data/eda/hotspot-names"))
    parser.add_argument("--top", type=int, default=300, help="How many tags to keep")
    parser.add_argument("--sampling", type=Path,
                        help="eBird's sampling event file (.txt or .txt.gz), to compare finding "
                             "pelagic hotspots by name, by protocol and by both")
    args = parser.parse_args()
    result = analyse(args.source, args.top)
    result |= compare_offshore(args.source) or {}
    if args.sampling:
        print(f"Counting protocols in {args.sampling.name}...", flush=True)
        result |= compare_pelagic(args.source, protocol_counts(args.sampling, args.out))
    print(f"Wrote {write_outputs(result, args.source, args.out)}")


if __name__ == "__main__":
    main()
