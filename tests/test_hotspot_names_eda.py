import sys
from pathlib import Path

import duckdb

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
    tags = result["tags"].set_index("tag")
    assert tags.loc["acceso restringido", "looks_like"] == "restricted_access"
    assert tags.loc["acceso restringido", "pct_restricted_access"] == 0  # missed for now
    assert tags.loc["restricted access", "pct_restricted_access"] == 100
    assert tags.loc["private", "looks_like"] == "private"
    assert tags.loc["private", "pct_private"] == 100
    assert tags.loc["private", "pct_restricted_access"] == 0
    assert tags.loc["propriedade privada", "looks_like"] == "private"
    assert tags.loc["propriedade privada", "pct_private"] == 0  # missed for now
    assert int(result["summary"].iloc[0]["private"]) == 1
    assert tags.loc["area general", "looks_like"] == "general_area"
    assert tags.loc["please use more specific hotspots", "pct_general_area"] == 100
    assert tags.loc["vermont", "looks_like"] is None
    assert tags.loc["rareza: flamenco andino", "looks_like"] == "stakeout"
    assert tags.loc["rareza: flamenco andino", "pct_stakeout"] == 0  # missed for now
    assert int(result["summary"].iloc[0]["stakeout"]) == 1  # the English one
    phrases = result["phrases"]
    missed = set(phrases[phrases["pct_already_flagged"] < 50]["phrase"])
    assert {"propiedad privada", "acesso restrito"} <= missed
    private = phrases[phrases["category"] == "private"]
    assert "propiedad privada" in set(private["phrase"])
    assert int(result["summary"].iloc[0]["pelagic"]) == 1  # the English one
    pelagic = phrases[phrases["category"] == "pelagic"].set_index("phrase")
    assert pelagic.loc["bay pelagic", "pct_already_flagged"] == 100
    assert pelagic.loc["sector pelagico", "pct_already_flagged"] == 0  # missed for now


def test_writes_report_and_csvs(tmp_path):
    source = _db(tmp_path)
    report = eda.write_outputs(eda.analyse(source), source, tmp_path / "out")
    text = report.read_text(encoding="utf-8")
    assert "acceso restringido" in text and "area general" in text and "rareza" in text
    assert "## Bracketed tags that look like stakeout" in text
    assert "## Bracketed tags that look like private" in text
    assert "## Bracketed tags that look like pelagic" in text
    assert (tmp_path / "out" / "phrases.csv").exists()
