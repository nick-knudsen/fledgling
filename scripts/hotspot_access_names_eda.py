"""EDA of hotspot names, to find every way they say a hotspot has restricted
access, is private, is a general area that asks for a more specific hotspot, is a
stakeout for one rare bird, or is out at sea (pelagic), in any language, before
the name filters are settled.

Run it on the world database (hotspots worldwide), or on one state's eBird
Basic Dataset file or a Parquet copy of one:

    uv run python scripts/hotspot_access_names_eda.py data/combined.duckdb \\
        --out data/eda/hotspot-names

It doesn't guess languages. It counts three things:

1. Every tag in brackets, like "(restricted access)", "(acceso restringido)"
   or "(please use more specific hotspots)", by how many hotspots and countries
   use it. eBird hotspot names put such notes in tags, so they show up near the
   top in whatever language they're written.
2. Phrases around access-like, general-area, stakeout and pelagic words from lists in
   many languages and scripts, to catch notes written outside brackets ("Finca X -
   propiedad privada", "Parque Y--area geral").
3. What the current filters catch, by country.

Each tag or phrase is marked with how much of it the current filters already
match. Outputs, in --out: report.md, tags.csv and phrases.csv. Nothing is
uploaded anywhere.
"""

import argparse
import sys
from pathlib import Path

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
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
CATEGORIES = {
    "restricted_access": (ACCESS_STEMS, fdp.RESTRICTED_ACCESS_PATTERNS),
    "private": (PRIVATE_STEMS, fdp.PRIVATE_PATTERNS),
    "general_area": (GENERAL_AREA_STEMS, fdp.GENERAL_AREA_PATTERNS),
    "stakeout": (STAKEOUT_STEMS, fdp.STAKEOUT_PATTERNS),
    "pelagic": (PELAGIC_STEMS, fdp.PELAGIC_PATTERNS),
}


def names_sql(path: Path, con: duckdb.DuckDBPyConnection) -> str:
    """A (locality, country) relation with one row per real eBird hotspot.
    A .duckdb file is attached to `con` read-only as `src`."""
    if path.suffix == ".duckdb":
        con.execute(f"ATTACH '{path}' AS src (READ_ONLY)")
        columns = {r[0] for r in con.execute(
            "SELECT column_name FROM duckdb_columns() "
            "WHERE database_name = 'src' AND table_name = 'hotspots'").fetchall()}
        real = "WHERE NOT COALESCE(synthetic, false)" if "synthetic" in columns else ""
        return f"SELECT DISTINCT locality, country FROM src.hotspots {real}"
    if path.suffix == ".parquet":
        return (f"SELECT DISTINCT locality, country FROM read_parquet('{path}') "
                "WHERE locality_type = 'H'")
    return (f"SELECT DISTINCT locality, country FROM ({fdp.ebd_source_sql(path)}) "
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
            "by_country": by_country}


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


def report(result: dict[str, pd.DataFrame], source: Path) -> str:
    s = result["summary"].iloc[0]
    tags, phrases = result["tags"], result["phrases"]
    flagged = ", ".join(f"{int(s[name]):,} {name}" for name in CATEGORIES)
    lines = [f"# Restricted-access, private, general-area, stakeout and pelagic wording in "
             f"hotspot names ({source.name})", "",
             f"{int(s['hotspots']):,} hotspots; the current filters flag {flagged}.", ""]
    for name in CATEGORIES:
        lines += [f"## Bracketed tags that look like {name}", "",
                  table(tags[tags["looks_like"].fillna("").str.contains(name)], 100), "",
                  f"## {name} phrases the filter mostly misses", "",
                  table(phrases[(phrases["category"] == name)
                                & (phrases["pct_already_flagged"] < 50)], 150), ""]
    lines += ["## All bracketed tags, most used first",
              "Scan these for notes in a language the word lists miss.", "",
              table(tags, 150), "",
              "## What the filters flag now, by country", "",
              table(result["by_country"], 60), ""]
    return "\n".join(lines)


def write_outputs(result: dict[str, pd.DataFrame], source: Path, out: Path) -> Path:
    """Write report.md, tags.csv and phrases.csv to `out`; return the report's path."""
    out.mkdir(parents=True, exist_ok=True)
    result["tags"].to_csv(out / "tags.csv", index=False)
    result["phrases"].to_csv(out / "phrases.csv", index=False)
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
    args = parser.parse_args()
    print(f"Wrote {write_outputs(analyse(args.source, args.top), args.source, args.out)}")


if __name__ == "__main__":
    main()
