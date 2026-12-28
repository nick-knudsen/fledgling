# Region frequency snapshots

Fledgling publishes weekly species frequency for every country, state and county as small
SQLite files, one per region. Birdbrain bundles its home state (Vermont, `US-VT.sqlite`) and
downloads other regions when needed. This schema is the only thing the two apps share.

## How the numbers are made

`frequency_data_pipeline.py` counts, for each region and each eBird bar chart week:

- **n**: complete checklists in the region (all years together)
- **k**: those checklists that report the species

over every complete checklist at any locality type, hotspots and personal locations alike, which
is how eBird's own bar charts count. Members of a group checklist count once. Spuhs, slashes and
hybrids are left out; subspecies groups count toward their species. Observations with an exotic
code chosen at build time (`--exclude-exotic`) are left out. There is no vagrant filter:
a species reported once keeps its small frequency. Frequency is k / n.

Each count exists three times, in `window_years`: 0 for all years, 10 and 5 for only the latest
10 or 5 years of data (through the year of the eBird release, so with relOct-2026 the 5-year
window is 2022-2026).

Weeks follow eBird's bar charts: each month has four, days 1-7, 8-14, 15-21 and 22 to the end of
the month, so week 1 is Jan 1-7 and week 48 is Dec 22-31.

## Files

`region_snapshots.py` writes, under `<out>/v<schema_version>/`:

- `<state code>.sqlite` for each state or province: the state and all its counties
- `<country code>.sqlite` for each country: the country-level rows only
- `manifest.json`: every file with its region, size, SHA-256, species count and the EBD release

The schema version is in the path, so an app keeps reading the layout it understands after a
breaking change ships as `v2/`. A new EBD release keeps the same paths with new contents; compare
`sha256` (or `ebd_release`) in the manifest to see whether a download is out of date.

## Schema (version 1)

`PRAGMA user_version` is the schema version.

```sql
CREATE TABLE snapshot_info (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE regions (
    region_code TEXT PRIMARY KEY,          -- eBird region code: US, US-VT, US-VT-007
    level TEXT NOT NULL,                   -- country | subnational1 | subnational2
    name TEXT NOT NULL,
    parent_code TEXT                       -- NULL for a country
) WITHOUT ROWID;
CREATE TABLE checklists (
    region_code TEXT NOT NULL,
    window_years INTEGER NOT NULL,         -- 0 all years, 10 or 5 the latest years
    week INTEGER NOT NULL,                 -- 1-48
    n INTEGER NOT NULL,                    -- complete checklists that week
    PRIMARY KEY (region_code, window_years, week)
) WITHOUT ROWID;
CREATE TABLE frequency (
    region_code TEXT NOT NULL,
    window_years INTEGER NOT NULL,
    species_code TEXT NOT NULL,            -- eBird species code, e.g. amerob
    weekly BLOB NOT NULL,                  -- 48 bytes, byte i is week i + 1
    PRIMARY KEY (region_code, window_years, species_code)
) WITHOUT ROWID;
```

`snapshot_info` keys: `schema_version`, `region_code`, `ebd_release`, `built_at`,
`frequency_encoding`, `weeks`, `source`, `window_years`.

Storage is sparse: `frequency` has a row only for species reported in that region, and
`checklists` has a row only for weeks with at least one checklist. A week missing from
`checklists` has no data, which is different from a frequency of 0 in a week with many checklists.

## Frequency encoding (`sqrt-u8`)

Each byte is `floor(255 * sqrt(k / n) + 0.5)`, raised to 1 for any detection, so 0 means "not
reported that week". Decode with `(byte / 255) ** 2`.

| frequency | byte |
|---|---|
| 0 (not reported) | 0 |
| above 0, up to ~0.0035% | 1 (decodes to ~0.0015%) |
| 0.1% | 8 |
| 1% | 26 |
| 10% | 81 |
| 50% | 180 |
| 100% | 255 |

The square root spends more of the 255 steps on the low frequencies most species have than a
straight `255 * k / n` would, which would round everything under 0.2% to 0.

## Credit

The data comes from the eBird Basic Dataset (Cornell Lab of Ornithology), which allows
non-commercial use with credit. Apps showing these numbers should credit eBird.
