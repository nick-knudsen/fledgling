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
            "Inferred counties": mo.ui.table(s["flagged_hotspots"], page_size=25, selection=None),
            "Synthetic": mo.vstack([
                mo.ui.table(s["synthetic_hotspots"], page_size=25, selection=None),
                _naming_view(state)]),
            "Regions": mo.ui.table(s.get("regions"), selection=None),
            "Windows": mo.ui.table(s["windows"], selection=None),
            "Effort": mo.vstack([mo.ui.table(s.get("effort"), selection=None),
                                 mo.ui.table(s.get("start_hours"), selection=None)]),
            "EDA report": mo.md(report.read_text(encoding="utf-8")) if report.exists()
            else mo.md(f"No `{report}` yet."),
        }
        return mo.ui.tabs(sections)

    mo.vstack([mo.md("## Each run"), mo.ui.tabs({state: _run_view(state) for state in runs})])
    return logs, summaries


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
                   "", "### Hotspots with an inferred county", "",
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
    _out = Path(root.value).expanduser() / "summary.md"
    _out.write_text("\n".join(_lines), encoding="utf-8")
    mo.md(f"Wrote `{_out}`. Send it back with each run's `eda/report.md`.")
    return


if __name__ == "__main__":
    app.run()
