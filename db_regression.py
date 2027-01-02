"""Database regression checks for a built Fledgling database.

Run by hand after a pipeline run, a schema change or an API change. Two kinds
of check:

- Invariants (checks 1 to 11): rules every build must follow, such as no
  orphan ids and frequencies between 0 and 1. Each passes, warns or fails.
  Checks on tables a build doesn't have are skipped.
- Known answers (checks 12 to 16): a snapshot of row counts, top hotspots and
  fixed API requests (hotspot details in winter, late May, September and the
  build's busiest week; a 5-hotspot plan for the state with the most hotspots;
  hotspot name search). Comparing two snapshots flags every answer that changed,
  so you can judge whether the change was meant.

Usage (from the repo root):

    # Invariants for one build
    uv run python db_regression.py check data/combined_new.duckdb

    # Invariants for both builds, then every known answer that changed
    uv run python db_regression.py compare BASE.duckdb NEW.duckdb \\
        --base-repo ~/listr-main --new-repo . --out data/regression

The known-answer checks call the API from a checkout of the code (--repo,
--base-repo, --new-repo; default: this one), so each build is read by the code
that matches its schema. compare picks the hotspots, state and search strings
from the base build and asks both builds the same questions.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb

HERE = Path(__file__).resolve().parent

# The all-years window in builds that have recent-year windows (window_years).
ALL_YEARS = 0
# Fixed date ranges for the hotspot detail probes: winter, spring migration,
# fall migration. Only the day of year matters. The build's busiest week (most
# detection rows) is added to these and used for the plan.
DATE_RANGES = (("2026-01-10", "2026-01-16"), ("2026-05-15", "2026-05-21"),
               ("2026-09-10", "2026-09-16"))
TOP_N = 10
SAMPLE_ROWS = 5
FLOAT_TOLERANCE = 1e-4


# ---------------------------------------------------------------------------
# Invariants
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Check:
    number: int
    name: str
    why: str
    tables: tuple[str, ...]
    # SQL returning (level, detail) rows, one per problem; level is 'error' or
    # 'warn'. No rows means the check passes.
    sql: Callable[[Context], str]


@dataclass(frozen=True)
class Context:
    tables: set[str]
    columns: dict[str, set[str]]

    def has(self, table: str, column: str) -> bool:
        return column in self.columns.get(table, set())

    def all_years(self, table: str, alias: str = "") -> str:
        """`AND window_years = 0` when `table` has recent-year windows."""
        prefix = f"{alias}." if alias else ""
        return (f"AND {prefix}window_years = {ALL_YEARS}"
                if self.has(table, "window_years") else "")


def context(con: duckdb.DuckDBPyConnection) -> Context:
    rows = con.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'main'").fetchall()
    columns: dict[str, set[str]] = {}
    for table, column in rows:
        columns.setdefault(table, set()).add(column)
    return Context(set(columns), columns)


def _contiguous(table: str, column: str) -> str:
    return f"""
        SELECT 'error', '{table}.{column} is not 1 to N without gaps'
        WHERE NOT (SELECT COUNT(*) = 0
                   OR (MIN({column}) = 1 AND MAX({column}) = COUNT(*)
                       AND COUNT(DISTINCT {column}) = COUNT(*))
                   FROM {table})"""


CHECKS: tuple[Check, ...] = (
    Check(1, "Unique ids",
          "The API's region filters rely on hotspot numbers running 1 to N.",
          ("hotspots", "taxa"),
          lambda c: f"""
            SELECT 'error', 'locality_id ' || locality_id || ' appears ' || COUNT(*) || ' times'
            FROM hotspots GROUP BY locality_id HAVING COUNT(*) > 1
            UNION ALL
            SELECT 'error', 'species ' || common_name || ' appears ' || COUNT(*) || ' times'
            FROM taxa GROUP BY common_name HAVING COUNT(*) > 1
            UNION ALL {_contiguous("hotspots", "hotspot_idx")}
            UNION ALL {_contiguous("taxa", "species_idx")}"""),
    Check(2, "No orphans",
          "A detection row for a missing hotspot or species breaks every lookup on it.",
          ("detection_counts", "hotspots", "taxa"),
          lambda c: """
            SELECT 'error', 'hotspot_idx ' || d.hotspot_idx || ' is not in hotspots'
            FROM (SELECT DISTINCT hotspot_idx FROM detection_counts) d
            ANTI JOIN hotspots h USING (hotspot_idx)
            UNION ALL
            SELECT 'error', 'species_idx ' || d.species_idx || ' is not in taxa'
            FROM (SELECT DISTINCT species_idx FROM detection_counts) d
            ANTI JOIN taxa t USING (species_idx)"""),
    Check(3, "Frequencies 0 to 1",
          "Detections above checklists, or zero checklists, give impossible probabilities.",
          ("detection_counts",),
          lambda c: """
            SELECT 'error', 'day ' || day_of_year || ', hotspot ' || hotspot_idx
                || ', species ' || species_idx || ': k=' || k || ', n=' || n
            FROM detection_counts WHERE n = 0 OR k > n"""),
    Check(4, "Consistent checklist counts",
          "Every species at a hotspot on a day shares one checklist count; a mismatch "
          "means the rolling window went wrong.",
          ("detection_counts",),
          lambda c: f"""
            SELECT 'error', 'day ' || day_of_year || ', hotspot ' || hotspot_idx
                || ': n from ' || MIN(n) || ' to ' || MAX(n)
            FROM detection_counts
            GROUP BY {"window_years, " if c.has("detection_counts", "window_years") else ""}
                day_of_year, hotspot_idx
            HAVING MIN(n) <> MAX(n)"""),
    Check(5, "Complete hotspots",
          "Search filters need a country, state and county, and the map needs coordinates.",
          ("hotspots",),
          lambda c: """
            SELECT 'error', locality_id || ' (' || COALESCE(locality, '?') || ')'
                || ': missing country, state or coordinates'
            FROM hotspots
            WHERE NULLIF(country, '') IS NULL OR NULLIF(state, '') IS NULL
                OR latitude IS NULL OR longitude IS NULL
                OR latitude NOT BETWEEN -90 AND 90 OR longitude NOT BETWEEN -180 AND 180
            UNION ALL
            SELECT 'warn', locality_id || ' (' || COALESCE(locality, '?') || '): no county'
            FROM hotspots WHERE NULLIF(county, '') IS NULL"""),
    Check(6, "Taxonomy coverage",
          "A species missing from the eBird taxonomy drops out of species search.",
          ("taxa", "species"),
          lambda c: """
            SELECT 'warn', common_name || ' is not in the eBird taxonomy'
            FROM taxa ANTI JOIN species USING (common_name)"""),
    Check(7, "No empty hotspots",
          "A hotspot with no checklists or no detections can't be ranked.",
          ("hotspots", "detection_counts"),
          lambda c: """
            SELECT 'error', locality_id || ' (' || locality || '): '
                || COALESCE(total_checklists, 0) || ' checklists'
            FROM hotspots WHERE COALESCE(total_checklists, 0) <= 0
            UNION ALL
            SELECT 'warn', locality_id || ' (' || locality || '): no detection rows'
            FROM hotspots h
            ANTI JOIN (SELECT DISTINCT hotspot_idx FROM detection_counts) d USING (hotspot_idx)"""),
    Check(8, "Region frequencies 0 to 1",
          "Region detections above region checklists give impossible frequencies.",
          ("region_detections", "region_checklists"),
          lambda c: """
            SELECT 'error', d.region_code || ', window ' || d.window_years || ', week '
                || d.week || ', ' || d.common_name || ': k=' || d.k
                || ', n=' || COALESCE(c.n::VARCHAR, 'missing')
            FROM region_detections d
            LEFT JOIN region_checklists c USING (region_code, window_years, week)
            WHERE c.n IS NULL OR c.n = 0 OR d.k > c.n"""),
    Check(9, "No double counting",
          "Counties can't add up to more checklists than their state, nor states more "
          "than their country; this catches mistakes from splitting a state into chunks.",
          ("region_checklists", "regions"),
          lambda c: """
            SELECT 'error', r.parent_code || ', window ' || k.window_years || ', week '
                || k.week || ': parts add up to ' || SUM(k.n) || ' > '
                || COALESCE(MAX(p.n)::VARCHAR, 'missing')
            FROM region_checklists k
            JOIN regions r ON r.region_code = k.region_code AND r.parent_code IS NOT NULL
            LEFT JOIN region_checklists p ON p.region_code = r.parent_code
                AND p.window_years = k.window_years AND p.week = k.week
            GROUP BY r.parent_code, k.window_years, k.week
            HAVING SUM(k.n) > COALESCE(MAX(p.n), 0)"""),
    Check(10, "Years present",
          "A species can't be present in more years than its region has data, and a "
          "shorter window can't hold more than a longer one.",
          ("region_species_years", "region_years", "region_checklists"),
          lambda c: """
            SELECT 'error', s.region_code || ', window ' || s.window_years || ', '
                || s.common_name || ': ' || s.years_present || ' years present, region has '
                || COALESCE(y.years_with_data::VARCHAR, 'none')
            FROM region_species_years s
            LEFT JOIN region_years y USING (region_code, window_years)
            WHERE y.years_with_data IS NULL OR s.years_present > y.years_with_data
            UNION ALL
            SELECT 'error', region_code || ', week ' || week || ': checklists by window '
                || STRING_AGG(window_years || '=' || n, ', ' ORDER BY window_years)
            FROM region_checklists
            GROUP BY region_code, week
            HAVING NOT (
                COALESCE(MAX(n) FILTER (window_years = 5), 0)
                    <= COALESCE(MAX(n) FILTER (window_years = 10), 0)
                AND COALESCE(MAX(n) FILTER (window_years = 10), 0)
                    <= COALESCE(MAX(n) FILTER (window_years = 0), 0))"""),
    Check(11, "Effort rows",
          "The hotspot insight histograms read these: every counted checklist has an "
          "effort row, no effort is negative, and stationary checklists sit at 0 km.",
          ("hotspot_checklists", "hotspots"),
          lambda c: """
            SELECT 'error', 'hotspot_idx ' || hotspot_idx || ' is not in hotspots'
            FROM (SELECT DISTINCT hotspot_idx FROM hotspot_checklists)
            ANTI JOIN hotspots USING (hotspot_idx)
            UNION ALL
            SELECT 'error', COUNT(*) || ' rows with negative distance'
            FROM hotspot_checklists WHERE distance_km < 0 HAVING COUNT(*) > 0
            UNION ALL
            SELECT 'error', COUNT(*) || ' stationary rows not at 0 km'
            FROM hotspot_checklists
            WHERE protocol = 'Stationary' AND COALESCE(distance_km, -1) <> 0
            HAVING COUNT(*) > 0
            UNION ALL
            -- total_checklists counts checklists left after the vagrant filter,
            -- effort rows every hotspot checklist, so effort rows can be more.
            SELECT 'error', h.locality_id || ' (' || h.locality || '): '
                || COALESCE(e.n, 0) || ' effort rows, ' || h.total_checklists || ' checklists'
            FROM hotspots h
            LEFT JOIN (SELECT hotspot_idx, COUNT(*) AS n FROM hotspot_checklists GROUP BY 1) e
                USING (hotspot_idx)
            WHERE COALESCE(e.n, 0) < h.total_checklists"""),
)


@dataclass
class CheckResult:
    check: Check
    status: str  # pass | warn | fail | skip
    problems: int
    samples: list[str]


def run_checks(db: str | Path) -> list[CheckResult]:
    con = duckdb.connect(str(db), read_only=True)
    try:
        ctx = context(con)
        results = []
        for check in CHECKS:
            missing = [t for t in check.tables if t not in ctx.tables]
            if missing:
                results.append(CheckResult(check, "skip", 0, [f"no {', '.join(missing)}"]))
                continue
            rows = con.execute(f"SELECT * FROM ({check.sql(ctx)})").fetchall()
            errors = [d for level, d in rows if level == "error"]
            warns = [d for level, d in rows if level != "error"]
            status = "fail" if errors else "warn" if warns else "pass"
            results.append(CheckResult(check, status, len(rows),
                                       (errors + warns)[:SAMPLE_ROWS]))
        return results
    finally:
        con.close()


def checks_report(db: str | Path, results: list[CheckResult]) -> str:
    lines = [f"Invariants for {db}", ""]
    for r in results:
        label = {"pass": "PASS", "warn": "WARN", "fail": "FAIL", "skip": "SKIP"}[r.status]
        extra = f" ({r.problems:,} problems)" if r.problems else ""
        lines.append(f"{label}  {r.check.number:>2}. {r.check.name}{extra}")
        if r.status in ("warn", "fail"):
            lines.append(f"          {r.check.why}")
        lines.extend(f"          - {s}" for s in r.samples)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Known answers
# ---------------------------------------------------------------------------

def choose_params(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """The hotspots, state and search strings the probes ask about: the busiest
    real hotspots and the state with the most hotspots."""
    ctx = context(con)
    real = "WHERE NOT COALESCE(synthetic, false)" if ctx.has("hotspots", "synthetic") else ""
    top = con.execute(
        f"SELECT locality_id, locality FROM hotspots {real} "
        "ORDER BY total_checklists DESC, locality_id LIMIT 3").fetchall()
    state = con.execute(
        "SELECT country, state FROM hotspots GROUP BY ALL "
        "ORDER BY COUNT(*) DESC, country, state LIMIT 1").fetchone()
    searches = sorted({name[:5] for _, name in top if name and len(name) >= 2})
    peak = con.execute(
        "SELECT day_of_year FROM detection_counts WHERE true "
        f"{ctx.all_years('detection_counts')} "
        "GROUP BY day_of_year ORDER BY COUNT(*) DESC, day_of_year LIMIT 1"
    ).fetchone() if "detection_counts" in ctx.tables else None
    start = date(2026, 1, 1) + timedelta(days=min(int(peak[0]) if peak else 135, 359) - 1)
    busiest = (start.isoformat(), (start + timedelta(days=6)).isoformat())
    return {
        "date ranges": [list(r) for r in DATE_RANGES] + [list(busiest)],
        "busiest week": list(busiest),
        "hotspots": [lid for lid, _ in top],
        "country": state[0] if state else None,
        "state": state[1] if state else None,
        "searches": searches,
    }


def _rows(con: duckdb.DuckDBPyConnection, sql: str) -> list[list[Any]]:
    return [list(r) for r in con.execute(sql).fetchall()]


def sql_snapshot(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Checks 12 and 13: row counts, hotspots per state and top hotspots."""
    ctx = context(con)
    counts = {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]  # type: ignore[index]
              for t in sorted(ctx.tables)}
    synthetic = ("COUNT(*) FILTER (COALESCE(synthetic, false))"
                 if ctx.has("hotspots", "synthetic") else "0")
    per_state = {f"{country} / {state}": {"real": total - syn, "synthetic": syn}
                 for country, state, total, syn in con.execute(
                     f"SELECT country, state, COUNT(*), {synthetic} FROM hotspots "
                     "GROUP BY ALL ORDER BY ALL").fetchall()}
    top_states = [s for (s,) in con.execute(
        "SELECT state FROM hotspots GROUP BY state ORDER BY COUNT(*) DESC, state LIMIT 5"
    ).fetchall()]
    top = {}
    for state in top_states:
        top[state] = _rows(con, (
            "SELECT locality_id, locality, total_checklists FROM hotspots "
            f"WHERE state = '{str(state).replace(chr(39), chr(39) * 2)}' "
            f"ORDER BY total_checklists DESC, locality_id LIMIT {TOP_N}"))
    return {"12. Row counts": {"tables": counts, "hotspots per state": per_state},
            "13. Top hotspots": top}


def api_snapshot(client: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Checks 14 to 16, through the API: hotspot details, a plan and name search."""

    def post(path: str, body: dict[str, Any]) -> Any:
        r = client.post(path, json=body)
        return r.json() if r.status_code == 200 else {"status": r.status_code}

    details: dict[str, Any] = {}
    for lid in params["hotspots"]:
        for start, end in params["date ranges"]:
            out = post("/api/hotspot-details", {
                "locality_id": lid, "start_date": start, "end_date": end,
                "life_list": [], "include_recent": False})
            species = out.get("target_species", []) if isinstance(out, dict) else []
            details[f"{lid} {start[5:]} to {end[5:]}"] = {
                "locality": out.get("locality") if isinstance(out, dict) else None,
                "top species": [[s["common_name"], s["probability"]]
                                for s in species[:TOP_N]],
            }

    plan: dict[str, Any] = {}
    if params.get("state"):
        start, end = params["busiest week"]
        out = post("/api/optimize", {
            "start_date": start, "end_date": end, "k": 5,
            "life_list": [], "states": [params["state"]], "country": params["country"],
            "include_recent": False})
        plan = {"request": f"{params['state']}, {start} to {end}, 5 hotspots"}
        if "hotspots" in out:
            plan["total expected"] = out["total_expected_lifers"]
            plan["hotspots"] = [[h["rank"], h["locality_id"], h["locality"],
                                 h["marginal_gain"]] for h in out["hotspots"]]
            plan["top species"] = [[s["common_name"], s["probability"]]
                                   for s in out["species_combined_probs"][:TOP_N]]
        else:
            plan["response"] = out

    search: dict[str, Any] = {}
    for q in params["searches"]:
        r = client.get("/api/search-hotspots", params={"q": q})
        hits = r.json() if r.status_code == 200 else []
        search[q] = {"matches": len(hits),
                     "first": [[h["locality_id"], h["locality"]] for h in hits[:TOP_N]]}

    return {"14. Hotspot details": details, "15. Plan results": plan,
            "16. Hotspot name search": search}


def snapshot(db: str | Path, api_module: Any, params: dict[str, Any] | None = None
             ) -> dict[str, Any]:
    """Every known answer for one build, read with `api_module` (an imported api)."""
    from fastapi.testclient import TestClient

    con = duckdb.connect(str(db), read_only=True)
    try:
        params = params or choose_params(con)
        out: dict[str, Any] = {"params": params}
        out.update(sql_snapshot(con))
    finally:
        con.close()

    saved = {name: getattr(api_module, name, None)
             for name in ("DB_PATH", "_db", "_search_areas_cache", "_taxonomy_cache",
                          "_dataset_info_cache")}
    api_module.DB_PATH = str(db)
    for name in ("_db", "_search_areas_cache", "_taxonomy_cache", "_dataset_info_cache"):
        if hasattr(api_module, name):
            setattr(api_module, name, None)
    try:
        out.update(api_snapshot(TestClient(api_module.app), params))
    finally:
        db_conn = getattr(api_module, "_db", None)
        if db_conn is not None:
            db_conn.close()
        for name, value in saved.items():
            if hasattr(api_module, name):
                setattr(api_module, name, value)
    return _rounded(out)


def _rounded(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_rounded(v) for v in value]
    return value


def import_api(repo: Path) -> Any:
    """Import api.py from a checkout of the code."""
    os.environ.setdefault("EBIRD_API_KEY", "regression-check")
    sys.path.insert(0, str(repo))
    import api

    return api


# ---------------------------------------------------------------------------
# Comparing snapshots
# ---------------------------------------------------------------------------

def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        try:
            return math.isclose(float(a), float(b), abs_tol=FLOAT_TOLERANCE)
        except (TypeError, ValueError):
            return False
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def _changes(a: Any, b: Any, path: str) -> list[str]:
    """Readable differences between two snapshot parts."""
    if _same(a, b):
        return []
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(a.keys() | b.keys(), key=str):
            where = f"{path} / {k}" if path else str(k)
            if k not in b:
                out.append(f"{where}: only in base ({_short(a[k])})")
            elif k not in a:
                out.append(f"{where}: only in new ({_short(b[k])})")
            else:
                out.extend(_changes(a[k], b[k], where))
        return out
    if (isinstance(a, list) and isinstance(b, list) and a and b
            and all(isinstance(x, list) for x in a + b)):
        out = []
        for i in range(max(len(a), len(b))):
            x = a[i] if i < len(a) else None
            y = b[i] if i < len(b) else None
            if not _same(x, y):
                out.append(f"{path} #{i + 1}: {_short(x)} -> {_short(y)}")
        return out
    return [f"{path}: {_short(a)} -> {_short(b)}"]


def _short(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 160 else text[:157] + "..."


def diff_report(base: dict[str, Any], new: dict[str, Any]) -> str:
    lines = ["Known answers, base -> new", ""]
    for section in sorted((base.keys() | new.keys()) - {"params"}):
        changes = _changes(base.get(section), new.get(section), "")
        lines.append(f"{'SAME' if not changes else 'CHANGED'}  {section}"
                     + (f" ({len(changes)} differences)" if changes else ""))
        lines.extend(f"          - {c}" for c in changes)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _snapshot_in_subprocess(db: Path, repo: Path, out: Path,
                            params: Path | None = None) -> dict[str, Any]:
    """Run `snapshot` in a fresh interpreter, so each build is read by its own
    checkout's api.py."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "snapshot", str(db),
           "--repo", str(repo), "--out", str(out)]
    if params:
        cmd += ["--params", str(params)]
    subprocess.run(cmd, check=True, cwd=str(repo))
    result: dict[str, Any] = json.loads(out.read_text())
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="Run the invariants (checks 1 to 11) on one build")
    p_check.add_argument("db", type=Path)
    p_snap = sub.add_parser("snapshot", help="Write the known answers (12 to 16) as JSON")
    p_snap.add_argument("db", type=Path)
    p_snap.add_argument("--out", type=Path, required=True)
    p_snap.add_argument("--repo", type=Path, default=HERE,
                        help="Checkout whose api.py reads the build (default: this one)")
    p_snap.add_argument("--params", type=Path,
                        help="Ask the questions in this snapshot's params instead")
    p_diff = sub.add_parser("diff", help="Compare two snapshots")
    p_diff.add_argument("base", type=Path)
    p_diff.add_argument("new", type=Path)
    p_cmp = sub.add_parser("compare", help="check both builds, snapshot both, diff")
    p_cmp.add_argument("base", type=Path)
    p_cmp.add_argument("new", type=Path)
    p_cmp.add_argument("--base-repo", type=Path, default=HERE)
    p_cmp.add_argument("--new-repo", type=Path, default=HERE)
    p_cmp.add_argument("--out", type=Path, default=Path("data/regression"))
    args = parser.parse_args(argv)

    if args.command == "check":
        results = run_checks(args.db)
        print(checks_report(args.db, results))
        return 1 if any(r.status == "fail" for r in results) else 0

    if args.command == "snapshot":
        api = import_api(args.repo.expanduser().resolve())
        params = json.loads(args.params.read_text())["params"] if args.params else None
        snap = snapshot(args.db.expanduser().resolve(), api, params)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(snap, indent=1, ensure_ascii=False) + "\n")
        return 0

    if args.command == "diff":
        print(diff_report(json.loads(args.base.read_text()), json.loads(args.new.read_text())))
        return 0

    out: Path = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    base_db, new_db = args.base.expanduser().resolve(), args.new.expanduser().resolve()
    sections = []
    failed = False
    for label, db in (("base", base_db), ("new", new_db)):
        results = run_checks(db)
        failed |= any(r.status == "fail" for r in results)
        sections.append(f"[{label}] " + checks_report(db, results))
    base_snap = _snapshot_in_subprocess(base_db, args.base_repo.expanduser().resolve(),
                                        out / "base.json")
    new_snap = _snapshot_in_subprocess(new_db, args.new_repo.expanduser().resolve(),
                                       out / "new.json", params=out / "base.json")
    sections.append(diff_report(base_snap, new_snap))
    report = "\n\n".join(sections) + "\n"
    (out / "report.txt").write_text(report)
    print(report)
    print(f"Saved to {out}/report.txt (snapshots: base.json, new.json)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
