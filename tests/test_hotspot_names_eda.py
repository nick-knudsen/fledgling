import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import hotspot_access_names_eda as eda  # noqa: E402

NAMES = [
    ("Alto Pinheiro (acceso restringido)", "Brazil"),
    ("Fazenda Boa Vista (acesso restrito)", "Brazil"),
    ("Finca El Roble--propiedad privada", "Colombia"),
    ("Smith Farm (restricted access)", "United States"),
    ("Oak Top (private)", "United States"),
    ("Fazenda Santa Rita (propriedade privada)", "Brazil"),
    ("Mount Mansfield--general area", "United States"),
    ("Parque Nacional Iguazú (área general)", "Argentina"),
    ("Hinesburg (please use more specific hotspots)", "United States"),
    ("stakeout Snowy Owl, Burlington Waterfront", "United States"),
    ("Playa Larga (rareza: Flamenco Andino)", "Chile"),
    ("Monterey Bay pelagic (MTY Co., 2+ mi offshore)", "United States"),
    ("Golfo de Fonseca--Sector pelágico 3-10 km sureste de Amapala", "Honduras"),
    ("Skogstjern (privat område)", "Norway"),
    ("Lake Champlain (Vermont)", "United States"),
    ("Lake Placid (New York)", "United States"),
]


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "combined.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE hotspots (locality VARCHAR, country VARCHAR, synthetic BOOLEAN)")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, false)", NAMES)
    con.execute("INSERT INTO hotspots VALUES ('Gore Road (acceso restringido)', 'x', true)")
    con.close()
    return path


def test_finds_wording_in_other_languages(tmp_path):
    result = eda.analyse(_db(tmp_path))
    assert int(result["summary"].iloc[0]["hotspots"]) == len(NAMES)  # synthetic left out
    assert result["unflagged"].empty  # needs a tag twice in a country
    tags = result["tags"].set_index("tag")
    assert tags.loc["acceso restringido", "looks_like"] == "restricted_access"
    assert tags.loc["acceso restringido", "pct_restricted_access"] == 100
    assert tags.loc["restricted access", "pct_restricted_access"] == 100
    assert tags.loc["private", "looks_like"] == "private"
    assert tags.loc["private", "pct_private"] == 100
    assert tags.loc["private", "pct_restricted_access"] == 0
    assert tags.loc["propriedade privada", "looks_like"] == "private"
    assert tags.loc["propriedade privada", "pct_private"] == 100
    assert tags.loc["privat omrade", "looks_like"] == "private"
    assert tags.loc["privat omrade", "pct_private"] == 0  # missed for now
    assert int(result["summary"].iloc[0]["private"]) == 3
    assert tags.loc["area general", "looks_like"] == "general_area"
    assert tags.loc["please use more specific hotspots", "pct_general_area"] == 100
    assert tags.loc["vermont", "looks_like"] is None
    assert tags.loc["rareza: flamenco andino", "looks_like"] == "stakeout"
    assert tags.loc["rareza: flamenco andino", "pct_stakeout"] == 0  # missed for now
    assert int(result["summary"].iloc[0]["stakeout"]) == 1  # the English one
    phrases = result["phrases"]
    missed = set(phrases[phrases["pct_already_flagged"] < 50]["phrase"])
    assert "privat omrade" in missed and "acesso restrito" not in missed
    private = phrases[phrases["category"] == "private"]
    assert "propiedad privada" in set(private["phrase"])
    assert int(result["summary"].iloc[0]["pelagic"]) == 2
    pelagic = phrases[phrases["category"] == "pelagic"].set_index("phrase")
    assert pelagic.loc["bay pelagic", "pct_already_flagged"] == 100
    assert pelagic.loc["sector pelagico", "pct_already_flagged"] == 100


def test_writes_report_and_csvs(tmp_path):
    source = _db(tmp_path)
    report = eda.write_outputs(eda.analyse(source), source, tmp_path / "out")
    text = report.read_text(encoding="utf-8")
    assert "acceso restringido" in text and "area general" in text and "rareza" in text
    assert "## Bracketed tags that look like stakeout" in text
    assert "## Bracketed tags that look like private" in text
    assert "## Bracketed tags that look like pelagic" in text
    assert (tmp_path / "out" / "phrases.csv").exists()


def _sampling(tmp_path: Path, protocol_column: str = "PROTOCOL NAME") -> Path:
    """Checklists at hotspots 1 (canyon at sea, all pelagic), 2 (named pelagic, none
    by protocol), 3 (shore, one of ten pelagic) and 4 (too few to judge)."""
    columns = ["LOCALITY ID", "LOCALITY TYPE", "OBSERVATION DATE", "SAMPLING EVENT IDENTIFIER",
               protocol_column, "GROUP IDENTIFIER"]
    rows = [("L1", "H", "eBird Pelagic Protocol", "")] * 6
    rows += [("L2", "H", "Traveling", "")] * 8
    rows += [("L3", "H", "Stationary", "")] * 9 + [("L3", "H", "eBird Pelagic Protocol", "")]
    rows += [("L4", "H", "eBird Pelagic Protocol", "G7")] * 9  # one shared checklist
    rows += [("L1", "H", "Incidental", "")] * 20 + [("L9", "P", "eBird Pelagic Protocol", "")]
    path = tmp_path / "ebd_sampling_relFeb-2026.txt"
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(columns) + "\t\n")
        for i, (loc, kind, protocol, group) in enumerate(rows):
            f.write("\t".join([loc, kind, "2020-05-01", f"S{i + 1}", protocol, group]) + "\t\n")
    return path


@pytest.mark.parametrize("column", ["PROTOCOL NAME", "PROTOCOL TYPE"])
def test_compares_pelagic_by_name_and_protocol(tmp_path, column):
    source = tmp_path / "combined.duckdb"
    con = duckdb.connect(str(source))
    con.execute("CREATE TABLE hotspots (locality_id BIGINT, locality VARCHAR, country VARCHAR, "
                "latitude FLOAT, longitude FLOAT, synthetic BOOLEAN)")
    con.executemany("INSERT INTO hotspots VALUES (?, ?, 'x', 0, 0, false)", [
        (1, "Veatch Canyon"), (2, "Ocean City pelagic"), (3, "Lighthouse Pt."), (4, "Shoal"),
        (5, "Empty pelagic")])
    con.close()
    sampling = _sampling(tmp_path, column)
    out = tmp_path / "out"
    counts = eda.protocol_counts(sampling, out)
    result = eda.compare_pelagic(source, counts)

    spots = result["pelagic"].set_index("locality_id")
    assert set(spots.index) == {1, 2, 3, 4, 5}
    assert (spots.loc[1, "checklists"], spots.loc[1, "pct_pelagic"]) == (6, 100)  # no Incidental
    assert spots.loc[3, "pct_pelagic"] == 10
    assert spots.loc[4, "checklists"] == 1
    half = result["pelagic_rules"].set_index("pelagic_share").loc["50% or more"]
    assert half.to_dict() == {"name_only_rule": 2, "protocol_rule": 1, "name_or_protocol": 3,
                              "name_and_protocol": 0, "protocol_adds": 1}

    result |= eda.analyse(source)
    text = eda.write_outputs(result, source, out).read_text(encoding="utf-8")
    adds = text.split("### Half or more pelagic")[1].split("###")[0]
    assert "Veatch Canyon" in adds and "Shoal" not in adds
    assert (out / "pelagic.csv").exists()
    written = counts.stat().st_mtime_ns
    assert eda.protocol_counts(sampling, out).stat().st_mtime_ns == written  # not read again
