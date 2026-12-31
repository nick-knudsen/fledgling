"""Marimo notebook: results of the pipeline test runs on Vermont and Massachusetts.

Run it on your own computer, from the repository root:

    uv run --group eda marimo edit notebooks/pipeline_test_runs.py

It reads each state's run under data/test-runs/<state>/ (see the first cell for
how to make one) and compares them side by side. The numbers come from
scripts/pipeline_run_summary.py.

--root picks another folder, of runs or of one run. To run it without the editor:

    uv run --group eda marimo export html notebooks/pipeline_test_runs.py \
        -o report.html -- --root ~/fledgling-runs/US-VT
"""

import marimo

__generated_with = "0.26.0"
app = marimo.App(width="full")


@app.cell
def _():
    import sys
    from pathlib import Path

    import marimo as mo

    root_dir = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root_dir / "scripts"))
    import pipeline_run_summary as prs

    return Path, mo, prs, root_dir


@app.cell
def _(mo):
    mo.md(r"""
    # Pipeline test runs: Vermont and Massachusetts

    Each state runs in a data directory of its own, so nothing touches the world
    build. For each state, with its EBD file downloaded and unzipped:

    ```bash
    STATE=US-VT   # then US-MA
    FILE=~/Downloads/ebd_${STATE}_relNov-2026/ebd_${STATE}_relNov-2026.txt
    mkdir -p data/test-runs/$STATE/raw
    ln -sf "$FILE" data/test-runs/$STATE/raw/ebd_relNov-2026.txt
    time uv run --all-groups python ebird_pipeline.py --release relNov-2026 \
        --data-dir data/test-runs/$STATE
    uv run --group pipeline python scripts/synthetic_hotspots_eda.py "$FILE" \
        --out data/test-runs/$STATE/eda
    ```

    The run writes `combined_new.duckdb`, `pipeline.log` and `synthetic/` into
    that folder. Then press Refresh below. When both states are in, the last cell
    writes `data/test-runs/summary.md` to send back.
    """)
    return


@app.cell
def _(mo, root_dir):
    root = mo.ui.text(value=str(mo.cli_args().get("root") or root_dir / "data" / "test-runs"),
                      label="Test runs folder, or one run's folder", full_width=True)
    refresh = mo.ui.button(label="Refresh", value=0, on_click=lambda v: v + 1)
    mo.hstack([root, refresh], align="end")
    return refresh, root


@app.cell
def _(Path, mo, prs, refresh, root):
    refresh.value  # rerun when pressed
    runs = prs.find_runs(Path(root.value).expanduser())
    expected = ["US-VT", "US-MA"]
    missing = [s for s in expected if s not in runs]
    mo.stop(not runs, mo.md(
        f"**No runs found in `{root.value}` yet.** Run the commands above for "
        f"{' and '.join(expected)}, then press Refresh."))
    mo.md(f"Runs found: **{', '.join(runs)}**."
          + (f" Still to run: {', '.join(missing)}." if missing else ""))
    return (runs,)


@app.cell
def _(mo, prs, runs):
    comparison = prs.compare(runs)
    mo.vstack([mo.md("## Side by side"), mo.ui.table(comparison.reset_index(names="measure"),
                                                      page_size=40, selection=None)])
    return (comparison,)


@app.cell
def _(mo, prs, runs):
    summaries = {state: prs.summarize(prs.database(run)) for state, run in runs.items()}
    logs = {state: prs.parse_log(run / "pipeline.log") for state, run in runs.items()}

    def _naming_view(state):
        naming = prs.synthetic_naming(runs[state])
        if naming is None:
            return mo.md("No naming numbers: this run has no `synthetic/clusters.parquet` "
                         "from this branch.")
        return mo.vstack([
            mo.md("**How synthetic hotspots get their names.** Rule: at least 3 observers, and "
                  "at least 40% of the cluster's observers, typed the same name (after "
                  "normalizing). Otherwise the name has to come from Nominatim."),
            mo.ui.table(naming["split"], selection=None),
            mo.md("Named from typed names under other rules (min observers by share):"),
            mo.ui.table(naming["rule_grid"], selection=None),
            mo.md("Busiest named from typed names:"),
            mo.ui.table(naming["agreed_examples"], selection=None),
            mo.md("Busiest that would need Nominatim, with their best typed name:"),
            mo.ui.table(naming["nominatim_examples"], selection=None),
        ])

    def _run_view(state):
        s, log, run = summaries[state], logs[state], runs[state]
        report = run / "eda" / "report.md"
        timing = (f"Started {log['started']}, finished {log['finished']}: "
                  f"**{log['wall_minutes']} minutes**. {log.get('processing') or ''}"
                  if log else "No pipeline.log in this run's folder.")
        problems = log.get("warnings", []) + log.get("errors", []) if log else []
        sections = {
            "Run": mo.vstack([mo.md(timing),
                              mo.md("**Warnings and errors**\n\n" + "\n".join(
                                  f"- {p}" for p in problems) if problems
                                  else "No warnings or errors."),
                              mo.ui.table(s["tables"], selection=None),
                              mo.ui.table(s["dataset_info"], selection=None)]),
            "Hotspots": mo.vstack([mo.ui.table(s["hotspots"], selection=None),
                                   mo.md("**Busiest hotspots**"),
                                   mo.ui.table(s["top_hotspots"], selection=None)]),
            "Flags": mo.ui.table(s["flagged_hotspots"], page_size=25, selection=None),
            "Synthetic": mo.vstack([
                mo.ui.table(s["synthetic_hotspots"], page_size=25, selection=None),
                _naming_view(state)]),
            "Regions": mo.vstack([mo.ui.table(s.get("regions"), selection=None),
                                  mo.ui.table(s.get("region_checklists"), page_size=25,
                                              selection=None)]),
            "Windows": mo.ui.table(s["windows"], selection=None),
            "EDA report": mo.md(report.read_text(encoding="utf-8")) if report.exists()
            else mo.md(f"No `{report}` yet."),
        }
        return mo.ui.tabs(sections)

    mo.vstack([mo.md("## Each run"), mo.ui.tabs({state: _run_view(state) for state in runs})])
    return logs, summaries


@app.cell
def _(mo, runs):
    run_pick = mo.ui.dropdown(options=list(runs), value=next(iter(runs)), label="Run")
    window_pick = mo.ui.dropdown(options={"All years": 0, "Last 10 years": 10,
                                          "Last 5 years": 5}, value="All years",
                                 label="Years")
    mo.vstack([mo.md("## Bar chart check"), mo.hstack([run_pick, window_pick])])
    return run_pick, window_pick


@app.cell
def _(mo, run_pick, summaries):
    _codes = summaries[run_pick.value].get("region_checklists")
    _options = sorted(set(_codes["region_code"])) if _codes is not None else [run_pick.value]
    region_pick = mo.ui.dropdown(options=_options, value=run_pick.value
                                 if run_pick.value in _options else _options[0], label="Region")
    region_pick
    return (region_pick,)


@app.cell
def _(mo, prs, region_pick, run_pick, runs):
    _species = prs.species_in(prs.database(runs[run_pick.value]), region_pick.value)
    species_pick = mo.ui.dropdown(options=_species, value=_species[0] if _species else None,
                                  label="Species", searchable=True)
    species_pick
    return (species_pick,)


@app.cell
def _(mo, prs, region_pick, run_pick, runs, species_pick, window_pick):
    mo.stop(not species_pick.value, mo.md("Pick a species."))
    chart = prs.bar_chart(prs.database(runs[run_pick.value]), region_pick.value,
                          species_pick.value, window_pick.value)
    _top = max(chart["frequency"].max(), 0.01)
    _bars = "".join(
        f'<rect x="{(w - 1) * 12}" y="{100 - 100 * f / _top:.1f}" width="10" '
        f'height="{100 * f / _top:.1f}" fill="currentColor"><title>week {w}: '
        f'{f:.1%} of {n} checklists</title></rect>'
        for w, f, n in zip(chart["week"], chart["frequency"].fillna(0),
                           chart["checklists"].fillna(0).astype(int), strict=True))
    mo.vstack([
        mo.md(f"**{species_pick.value}** in {region_pick.value}: peak "
              f"{chart['frequency'].max():.1%} of checklists. Compare with eBird's bar chart "
              "for the same region; weeks are eBird's 48 (four a month)."),
        mo.Html(f'<svg viewBox="0 0 576 100" width="100%" height="120" '
                f'preserveAspectRatio="none">{_bars}</svg>'),
        mo.ui.table(chart, page_size=48, selection=None),
    ])
    return


@app.cell
def _(mo, runs):
    cut_run = mo.ui.dropdown(options=list(runs), value=next(iter(runs)), label="Run")
    cut_window = mo.ui.dropdown(options={"Last 10 years": 10, "Last 5 years": 5,
                                         "All years": 0}, value="Last 10 years", label="Years")
    mo.vstack([mo.md("""
    ## Vagrant cutoff

    How many distinct years of the window a species must turn up in a region to
    count as regular. Each column says how many species, and what share of all
    detections, a cutoff would drop; a cutoff of 1 drops nothing. Fledgling's
    hotspot rule today is 3 (dropped when seen in 2 or fewer years). Check that
    known vagrants fall out and rare regulars and irruptive species (winter
    finches) stay, and whether quiet counties lose too much.
    """), mo.hstack([cut_run, cut_window])])
    return cut_run, cut_window


@app.cell
def _(cut_run, cut_window, mo, prs, runs):
    _db = prs.database(runs[cut_run.value])
    mo.stop(not prs.has_year_masks(_db), mo.md(
        "This run's database has no years-present counts: it was built before they were "
        "added. Pull the branch and run it again."))
    cutoffs = prs.vagrant_cutoffs(_db, cut_window.value)
    boundary_region = mo.ui.dropdown(
        options=list(cutoffs["region_code"]),
        value=cut_run.value if cut_run.value in set(cutoffs["region_code"])
        else cutoffs["region_code"].iloc[0], label="Species near the cutoff in")
    mo.vstack([mo.ui.table(cutoffs, page_size=20, selection=None), boundary_region])
    return boundary_region, cutoffs


@app.cell
def _(boundary_region, cut_run, cut_window, mo, prs, runs):
    near = prs.boundary_species(prs.database(runs[cut_run.value]), boundary_region.value,
                                cut_window.value)
    mo.vstack([mo.md(f"**{len(near)} species** in {boundary_region.value} turned up in 5 or "
                     "fewer years of the window, rarest first."),
               mo.ui.table(near, page_size=25, selection=None)])
    return


@app.cell
def _(Path, comparison, logs, mo, prs, root, runs, summaries):
    _lines = ["# Pipeline test runs", "", "## Side by side", "",
              prs.markdown_table(comparison.reset_index(names="measure"))]
    for _state in runs:
        _s, _log = summaries[_state], logs[_state]
        _lines += ["", f"## {_state}", "",
                   f"Run minutes: {_log.get('wall_minutes')}; "
                   f"warnings: {len(_log.get('warnings', []))}; "
                   f"errors: {len(_log.get('errors', []))}", "",
                   *(f"- {p}" for p in _log.get("warnings", []) + _log.get("errors", [])),
                   "", "### Flagged hotspots", "",
                   prs.markdown_table(_s["flagged_hotspots"]), "",
                   "### Synthetic hotspots", "",
                   prs.markdown_table(_s["synthetic_hotspots"]), "",
                   "### Windows", "", prs.markdown_table(_s["windows"])]
        _naming = prs.synthetic_naming(runs[_state])
        if _naming is not None:
            _lines += ["", "### Synthetic hotspot names: typed names or Nominatim", "",
                       prs.markdown_table(_naming["split"]), "",
                       prs.markdown_table(_naming["rule_grid"]), "",
                       prs.markdown_table(_naming["nominatim_examples"])]
        _db = prs.database(runs[_state])
        if prs.has_year_masks(_db):
            _cuts = prs.vagrant_cutoffs(_db, 10)
            _lines += ["", "### Vagrant cutoff, last 10 years", "",
                       prs.markdown_table(_cuts[_cuts["level"] != "subnational2"]), "",
                       "Counties:", "", prs.markdown_table(_cuts[_cuts["level"] == "subnational2"]),
                       "", f"### Species in 5 or fewer of the last 10 years in {_state}", "",
                       prs.markdown_table(prs.boundary_species(_db, _state, 10))]
    _out = Path(root.value).expanduser() / "summary.md"
    _out.write_text("\n".join(_lines), encoding="utf-8")
    mo.md(f"Wrote `{_out}`. Send it back with each run's `eda/report.md`.")
    return


if __name__ == "__main__":
    app.run()
