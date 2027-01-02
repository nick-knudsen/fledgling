"""Marimo notebook: restricted-access, private, general-area, stakeout and pelagic
wording in hotspot names.

Run it on your own computer, from the repository root:

    uv run --group pipeline --with marimo marimo edit notebooks/hotspot_names_eda.py

Point it at the world database (data/combined.duckdb), an EBD file, or the
Parquet copy of one. The work is
done by scripts/hotspot_access_names_eda.py, which also runs without the
notebook.
"""

import marimo

__generated_with = "0.26.0"
app = marimo.App(width="full")


@app.cell
def _():
    import sys
    from pathlib import Path

    import marimo as mo

    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root / "scripts"))
    import hotspot_access_names_eda as eda

    return Path, eda, mo, root


@app.cell
def _(mo):
    mo.md("""
    # Hotspot names: access, private, general areas, stakeouts and pelagics

    Bracketed tags are counted whatever language they're in, so access,
    general-area, stakeout and pelagic notes show up near the top of the tag list even
    where the word lists miss them. Phrases are pairs of neighbouring words
    that hold an access-like, general-area, stakeout or pelagic word from the lists.
    The `pct_` columns say how much of each the pipeline's current patterns
    already catch.

    Pick the source, press Run, then send back `report.md` from the output folder.
    """)
    return


@app.cell
def _(mo, root):
    source = mo.ui.text(value=str(root / "data" / "combined.duckdb"), label="Source",
                        full_width=True)
    out = mo.ui.text(value=str(root / "data" / "eda" / "hotspot-names"), label="Output folder",
                     full_width=True)
    sampling = mo.ui.text(value="", label="Sampling event file, to compare pelagic hotspots by "
                          "name and by protocol (optional, one long read)", full_width=True)
    top = mo.ui.number(start=50, stop=5000, step=50, value=300, label="Tags to keep")
    run = mo.ui.run_button(label="Run")
    mo.vstack([source, out, sampling, top, run])
    return out, run, sampling, source, top


@app.cell
def _(Path, eda, mo, out, run, sampling, source, top):
    mo.stop(not run.value, mo.md("Press **Run** to scan the hotspot names."))
    src = Path(source.value).expanduser()
    mo.stop(not src.exists(), mo.md(f"**Not found:** `{src}`"))
    with mo.status.spinner(title=f"Scanning {src.name}..."):
        result = eda.analyse(src, int(top.value))
        result |= eda.compare_offshore(src) or {}
        if sampling.value:
            counts = eda.protocol_counts(Path(sampling.value).expanduser(),
                                         Path(out.value).expanduser())
            result |= eda.compare_pelagic(src, counts)
    return result, src


@app.cell
def _(eda, mo, result):
    s = result["summary"].iloc[0]
    mo.hstack([mo.stat(f"{int(s['hotspots']):,}", label="hotspots")]
              + [mo.stat(f"{int(s[c]):,}", label=f"flagged {c} now") for c in eda.CATEGORIES])
    return


@app.cell
def _(eda, mo, result):
    tags, phrases = result["tags"], result["phrases"]
    tabs = {}
    for name in eda.CATEGORIES:
        tabs[f"{name}: tags"] = mo.ui.table(
            tags[tags["looks_like"].fillna("").str.contains(name)], page_size=25)
        tabs[f"{name}: phrases"] = mo.ui.table(
            phrases[phrases["category"] == name], page_size=25)
    if "offshore" in result:
        tabs["pelagic: distance from land"] = mo.vstack([
            mo.ui.table(result["offshore_rules"], selection=None),
            mo.ui.table(result["offshore"], page_size=25)])
    if "pelagic" in result:
        tabs["pelagic: name or protocol"] = mo.vstack([
            mo.ui.table(result["pelagic_rules"], selection=None),
            mo.ui.table(result["pelagic_shares"], selection=None),
            mo.ui.table(result["pelagic"], page_size=25)])
    tabs["All tags"] = mo.ui.table(tags, page_size=25)
    tabs["By country"] = mo.ui.table(result["by_country"], page_size=25)
    tabs["Unflagged tags by country"] = mo.ui.table(result["unflagged"], page_size=25)
    mo.ui.tabs(tabs)
    return


@app.cell
def _(Path, eda, mo, out, result, src):
    report = eda.write_outputs(result, src, Path(out.value).expanduser())
    mo.md(f"Wrote `{report}`, with `tags.csv` and `phrases.csv` beside it. "
          "Send `report.md` back to settle the filters.")
    return


if __name__ == "__main__":
    app.run()
