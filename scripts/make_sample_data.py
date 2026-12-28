"""Generate the synthetic database in sample_data/, used for development.

Usage:
    uv run python scripts/make_sample_data.py

The hotspots, checklists and detection counts are all invented, so unlike a
database built from eBird downloads this one can be committed. Only the species
and region names are real, so searching and uploading a life list behave
normally. It goes through the pipeline's own finalize_database(), so re-running
this after a schema change is enough to update it.
"""

import csv
import math
import random
import sys
import tempfile
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from frequency_data_pipeline import DAYS_IN_YEAR, STAGING_SCHEMA, finalize_database

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"
DB_NAME = "sample.duckdb"

# Far above real eBird ids, so links and recent-sighting lookups can't land on
# a real hotspot.
FIRST_LOCALITY_ID = 900_000_001

REGIONS = {
    # state: (state_code, country, country_code)
    "Vermont": ("US-VT", "United States", "US"),
    "New York": ("US-NY", "United States", "US"),
    "Maine": ("US-ME", "United States", "US"),
    "Rhode Island": ("US-RI", "United States", "US"),
    "Pennsylvania": ("US-PA", "United States", "US"),
    "Maryland": ("US-MD", "United States", "US"),
    "Ohio": ("US-OH", "United States", "US"),
    "Virginia": ("US-VA", "United States", "US"),
    "Kentucky": ("US-KY", "United States", "US"),
    "Tennessee": ("US-TN", "United States", "US"),
    "North Carolina": ("US-NC", "United States", "US"),
    "Quebec": ("CA-QC", "Canada", "CA"),
    "Ontario": ("CA-ON", "Canada", "CA"),
    "Oaxaca": ("MX-OAX", "Mexico", "MX"),
    "Canterbury": ("NZ-CAN", "New Zealand", "NZ"),
    "Chatham Islands": ("NZ-CIT", "New Zealand", "NZ"),
}

# (name, latitude, longitude, county, state, weekly checklists, species count)
# What the set covers:
# - "Washington" is a county in 11 states, more than region search's usual 10.
# - Vermont alone has over 10 hotspots, so one state fills more than a page.
# - Heron Marsh has every North American species, well past the 25 shown.
# - Lonely Pond has very few checklists, so the confidence level matters there.
# - Some hotspots have no county, and the Chathams are across the antimeridian.
HOTSPOTS: list[tuple[str, float, float, str | None, str, int, int]] = [
    ("Heron Marsh", 44.48, -73.22, "Chittenden", "Vermont", 160, 99),
    ("Sample Bay Park", 44.53, -73.27, "Chittenden", "Vermont", 90, 38),
    ("Maple Ridge Trail", 44.40, -73.10, "Chittenden", "Vermont", 45, 28),
    ("Old Mill Meadow", 44.56, -73.05, "Chittenden", "Vermont", 25, 24),
    ("Testing Creek WMA", 43.98, -73.35, "Addison", "Vermont", 70, 42),
    ("Goose Field Overlook", 44.05, -73.30, "Addison", "Vermont", 60, 30),
    ("Quarry Woods", 43.60, -72.97, "Rutland", "Vermont", 20, 26),
    ("Lonely Pond", 44.75, -71.80, "Essex", "Vermont", 3, 22),
    ("Spruce Bog Boardwalk", 44.70, -71.75, "Essex", "Vermont", 30, 27),
    ("Capital Riverwalk", 44.26, -72.57, "Washington", "Vermont", 40, 30),
    ("Granite Hill", 44.20, -72.50, "Washington", "Vermont", 15, 20),
    ("Canal Lock Preserve", 43.28, -73.55, "Washington", "New York", 35, 30),
    ("Foggy Head", 44.80, -67.10, "Washington", "Maine", 50, 34),
    ("Salt Pond Beach", 41.38, -71.55, "Washington", "Rhode Island", 80, 40),
    ("Coal Run Lake", 40.18, -80.25, "Washington", "Pennsylvania", 25, 27),
    ("Ridgeline Hawkwatch", 39.62, -77.75, "Washington", "Maryland", 30, 24),
    ("Buckeye Bottoms", 39.42, -81.48, "Washington", "Ohio", 20, 26),
    ("Creeper Trailhead", 36.71, -81.97, "Washington", "Virginia", 25, 29),
    ("Bluegrass Spring", 37.75, -85.18, "Washington", "Kentucky", 12, 22),
    ("Limestone Greenway", 36.30, -82.48, "Washington", "Tennessee", 28, 28),
    ("Cypress Lake Dock", 35.80, -76.50, "Washington", "North Carolina", 40, 36),
    ("Parc du Fleuve", 45.52, -73.53, "Montréal", "Quebec", 75, 36),
    ("Marais aux Bernaches", 46.85, -71.20, "Québec", "Quebec", 55, 32),
    ("Baie des Tests", 48.45, -68.55, None, "Quebec", 18, 24),
    ("Point Sample", 41.95, -82.52, "Essex", "Ontario", 120, 44),
    ("Harbour Spit", 43.63, -79.33, "Toronto", "Ontario", 95, 40),
    ("Jardín de Prueba", 17.07, -96.72, None, "Oaxaca", 35, 30),
    ("Presa del Ejemplo", 17.15, -96.60, None, "Oaxaca", 22, 26),
    ("Example Estuary", -43.55, 172.74, "Christchurch City", "Canterbury", 45, 14),
    ("Far Lagoon", -43.90, -176.50, None, "Chatham Islands", 6, 9),
]

# Seasons decide how detectability moves through the year (see season_factor).
RESIDENT, SUMMER, WINTER, MIGRANT = "resident", "summer", "winter", "migrant"

NORTH_AMERICAN_SPECIES = [
    ("Canada Goose", "Branta canadensis", RESIDENT),
    ("Mallard", "Anas platyrhynchos", RESIDENT),
    ("Mourning Dove", "Zenaida macroura", RESIDENT),
    ("Ring-billed Gull", "Larus delawarensis", RESIDENT),
    ("Great Blue Heron", "Ardea herodias", RESIDENT),
    ("Bald Eagle", "Haliaeetus leucocephalus", RESIDENT),
    ("Red-tailed Hawk", "Buteo jamaicensis", RESIDENT),
    ("Barred Owl", "Strix varia", RESIDENT),
    ("Belted Kingfisher", "Megaceryle alcyon", RESIDENT),
    ("Red-bellied Woodpecker", "Melanerpes carolinus", RESIDENT),
    ("Downy Woodpecker", "Dryobates pubescens", RESIDENT),
    ("Hairy Woodpecker", "Dryobates villosus", RESIDENT),
    ("Pileated Woodpecker", "Dryocopus pileatus", RESIDENT),
    ("Blue Jay", "Cyanocitta cristata", RESIDENT),
    ("American Crow", "Corvus brachyrhynchos", RESIDENT),
    ("Common Raven", "Corvus corax", RESIDENT),
    ("Black-capped Chickadee", "Poecile atricapillus", RESIDENT),
    ("Tufted Titmouse", "Baeolophus bicolor", RESIDENT),
    ("White-breasted Nuthatch", "Sitta carolinensis", RESIDENT),
    ("Carolina Wren", "Thryothorus ludovicianus", RESIDENT),
    ("European Starling", "Sturnus vulgaris", RESIDENT),
    ("American Robin", "Turdus migratorius", RESIDENT),
    ("Cedar Waxwing", "Bombycilla cedrorum", RESIDENT),
    ("House Finch", "Haemorhous mexicanus", RESIDENT),
    ("American Goldfinch", "Spinus tristis", RESIDENT),
    ("Song Sparrow", "Melospiza melodia", RESIDENT),
    ("Northern Cardinal", "Cardinalis cardinalis", RESIDENT),
    ("Wood Duck", "Aix sponsa", SUMMER),
    ("Ruby-throated Hummingbird", "Archilochus colubris", SUMMER),
    ("Osprey", "Pandion haliaetus", SUMMER),
    ("Eastern Phoebe", "Sayornis phoebe", SUMMER),
    ("Red-eyed Vireo", "Vireo olivaceus", SUMMER),
    ("Tree Swallow", "Tachycineta bicolor", SUMMER),
    ("Barn Swallow", "Hirundo rustica", SUMMER),
    ("Gray Catbird", "Dumetella carolinensis", SUMMER),
    ("Wood Thrush", "Hylocichla mustelina", SUMMER),
    ("Bicknell's Thrush", "Catharus bicknelli", SUMMER),
    ("Bobolink", "Dolichonyx oryzivorus", SUMMER),
    ("Baltimore Oriole", "Icterus galbula", SUMMER),
    ("Common Yellowthroat", "Geothlypis trichas", SUMMER),
    ("Scarlet Tanager", "Piranga olivacea", SUMMER),
    ("Snow Goose", "Anser caerulescens", WINTER),
    ("Common Goldeneye", "Bucephala clangula", WINTER),
    ("Snowy Owl", "Bubo scandiacus", WINTER),
    ("Snow Bunting", "Plectrophenax nivalis", WINTER),
    ("Dark-eyed Junco", "Junco hyemalis", WINTER),
    ("American Tree Sparrow", "Spizelloides arborea", WINTER),
    ("Semipalmated Sandpiper", "Calidris pusilla", MIGRANT),
    ("Greater Yellowlegs", "Tringa melanoleuca", MIGRANT),
    ("Blackburnian Warbler", "Setophaga fusca", MIGRANT),
    ("Wilson's Warbler", "Cardellina pusilla", MIGRANT),
    ("Blackpoll Warbler", "Setophaga striata", MIGRANT),
]
MEXICAN_SPECIES = [
    ("Great Kiskadee", "Pitangus sulphuratus", RESIDENT),
    ("Berylline Hummingbird", "Saucerottia beryllina", RESIDENT),
    ("Gray-breasted Woodpecker", "Melanerpes hypopolius", RESIDENT),
    ("Boucard's Wren", "Campylorhynchus jocosus", RESIDENT),
    ("White-throated Towhee", "Melozone albicollis", RESIDENT),
    ("Vermilion Flycatcher", "Pyrocephalus rubinus", RESIDENT),
]
NEW_ZEALAND_SPECIES = [
    ("Tui", "Prosthemadera novaeseelandiae", RESIDENT),
    ("New Zealand Bellbird", "Anthornis melanura", RESIDENT),
    ("New Zealand Fantail", "Rhipidura fuliginosa", RESIDENT),
    ("Silvereye", "Zosterops lateralis", RESIDENT),
    ("Black Swan", "Cygnus atratus", RESIDENT),
    ("Paradise Shelduck", "Tadorna variegata", RESIDENT),
    ("Chatham Oystercatcher", "Haematopus chathamensis", RESIDENT),
    ("Wrybill", "Anarhynchus frontalis", RESIDENT),
    ("Bar-tailed Godwit", "Limosa lapponica", WINTER),
    ("Mallard", "Anas platyrhynchos", RESIDENT),
    ("European Starling", "Sturnus vulgaris", RESIDENT),
    ("Song Thrush", "Turdus philomelos", RESIDENT),
]
ALL_SPECIES = {
    name: scientific
    for name, scientific, _ in NORTH_AMERICAN_SPECIES + MEXICAN_SPECIES + NEW_ZEALAND_SPECIES
}


def species_pool(country: str) -> list[tuple[str, str, str]]:
    if country == "New Zealand":
        return NEW_ZEALAND_SPECIES
    if country == "Mexico":
        # Mexico's own species first, so every hotspot there has them
        return MEXICAN_SPECIES + NORTH_AMERICAN_SPECIES
    return NORTH_AMERICAN_SPECIES


def season_factor(season: str, day: int) -> float:
    """Detectability on a day of the year, from 0 to 1.

    Off-season birds keep a trace rate, which only rounds up to a detection at
    busy hotspots. That keeps Heron Marsh above 40 species all year.
    """
    off_season = 0.05
    summer = (1 - math.cos(2 * math.pi * (day - 15) / DAYS_IN_YEAR)) / 2  # peaks mid-July
    if season == SUMMER:
        return summer ** 2 if summer > 0.3 else off_season
    if season == WINTER:
        return (1 - summer) ** 2 if summer < 0.6 else off_season
    if season == MIGRANT:  # mid-May and mid-September
        return max(off_season, *(math.exp(-(((day - peak) / 14) ** 2)) for peak in (135, 258)))
    return 1


def add_hotspot_counts(rng: random.Random, locality_id: int, hotspot: tuple) -> list[tuple]:
    """region_counts rows for one hotspot. Counts change weekly, to compress well."""
    _, _, _, _, state, checklists, species_count = hotspot
    pool = species_pool(REGIONS[state][1])
    if species_count >= len(pool):
        species = pool
    else:
        own = MEXICAN_SPECIES if state == "Oaxaca" else []
        others = [sp for sp in pool if sp not in own]
        species = own + rng.sample(others, species_count - len(own))
    peak_rates = {name: rng.uniform(0.05, 0.9) for name, _, _ in species}

    rows = []
    for first_day in range(1, DAYS_IN_YEAR + 1, 7):
        n = max(1, round(checklists * rng.uniform(0.8, 1.2)))
        for name, _, season in species:
            rate = peak_rates[name] * season_factor(season, first_day)
            k = min(n, round(n * rate * rng.uniform(0.85, 1.15)))
            if k:
                last_day = min(first_day + 6, DAYS_IN_YEAR)
                # All years only (window_years 0): the sample has no recent windows.
                rows += [
                    (locality_id, 0, day, name, k, n) for day in range(first_day, last_day + 1)
                ]
    return rows


def name_code(name: str, length: int) -> str:
    """A code from a name's words in eBird's style: "Blue Jay" -> "blujay" or "bljay"."""
    words = name.lower().replace("'", "").replace("-", " ").split()
    if len(words) == 1:
        return words[0][:length]
    return words[0][: length // 2] + words[-1][: length - length // 2]


def write_species_table(db_path: Path) -> None:
    """The table fetch_taxonomy.py would fetch from eBird. Its codes are approximations."""
    con = duckdb.connect(str(db_path))
    try:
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
        con.executemany(
            "INSERT INTO species VALUES (?, ?, ?, 'species', ?, ?, ?, ?)",
            [
                (
                    name_code(name, 6), name, scientific, float(i),
                    [name_code(name, 4).upper()],
                    [name_code(name, 4).upper()],
                    [name_code(scientific, 4).upper()],
                )
                for i, (name, scientific) in enumerate(ALL_SPECIES.items(), start=1)
            ],
        )
    finally:
        con.close()


def build(out_dir: Path) -> Path:
    """Write the database and region names to out_dir. Returns the database's path."""
    rng = random.Random(20261226)  # fixed, so rebuilding gives the same data
    hotspot_rows, count_rows = [], []
    for locality_id, hotspot in enumerate(HOTSPOTS, start=FIRST_LOCALITY_ID):
        name, latitude, longitude, county, state, checklists, _ = hotspot
        state_code, country, _ = REGIONS[state]
        hotspot_rows.append((
            locality_id, name, latitude, longitude, country, county, state, state_code,
            checklists * 52, False, 2015, 2025,
        ))
        count_rows += add_hotspot_counts(rng, locality_id, hotspot)

    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / DB_NAME
    with open(out_dir / "subnational1.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["country_code", "country_name", "subnational1_code", "subnational1_name"])
        for state, (state_code, country, country_code) in REGIONS.items():
            writer.writerow([country_code, country, state_code, state])

    with tempfile.TemporaryDirectory() as tmp:
        counts_csv = Path(tmp) / "counts.csv"
        with open(counts_csv, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(count_rows)
        staging = Path(tmp) / "staging.duckdb"
        con = duckdb.connect(str(staging))
        try:
            con.execute(STAGING_SCHEMA.format(prefix=""))
            con.execute(
                "CREATE TABLE processed_regions (region_code TEXT PRIMARY KEY, "
                "processed_at TIMESTAMP, hotspot_count BIGINT, wilson_row_count BIGINT)"
            )
            con.executemany(
                "INSERT INTO hotspots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", hotspot_rows)
            con.execute(f"COPY region_counts FROM '{counts_csv.as_posix()}' (HEADER false)")
        finally:
            con.close()
        finalize_database(staging, db_path, temp_dir=tmp, dataset_info={"source": "synthetic"},
                          subnational1_csv=out_dir / "subnational1.csv")
    write_species_table(db_path)

    return db_path


if __name__ == "__main__":
    path = build(SAMPLE_DIR)
    print(f"Wrote {path} ({path.stat().st_size / 1e6:.1f} MB)")
