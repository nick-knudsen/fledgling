import calendar
import logging
from dataclasses import dataclass
from datetime import date
from statistics import NormalDist
from typing import Final

import duckdb
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# User-selectable confidence levels for the Wilson score lower bound, as
# two-sided interval widths (90 -> z=1.645, i.e. a one-sided 95% lower bound).
# Detection counts (k, n) are stored rather than precomputed bounds, so adding
# or retuning a level here needs no data rebuild.
CONFIDENCE_LEVELS = (90, 75, 60)
DEFAULT_CONFIDENCE: Final = 90


def confidence_to_z(confidence: int) -> float:
    if confidence not in CONFIDENCE_LEVELS:
        raise ValueError(f"confidence must be one of {CONFIDENCE_LEVELS}, got {confidence}")
    return NormalDist().inv_cdf(0.5 + confidence / 200)


def wilson_lower_bound_sql(k: str, n: str, z: float) -> str:
    """SQL expression for the Wilson score lower bound of k successes in n trials.

    z is inlined as a literal: it always comes from confidence_to_z, never from
    raw user input.
    """
    z2 = f"{z * z:.9f}"
    p = f"({k}::DOUBLE / {n})"
    return (
        f"(({p} + {z2} / (2 * {n})"
        f" - {z:.9f} * SQRT(GREATEST({p} * (1 - {p}) / {n} + {z2} / (4 * {n} * {n}), 0)))"
        f" / (1 + {z2} / {n}))"
    )


@dataclass
class SpeciesProb:
    common_name: str
    probability: float


@dataclass
class HotspotResult:
    rank: int
    locality: str
    locality_id: int
    latitude: float
    longitude: float
    county: str
    state: str
    marginal_gain: float
    cumulative_expected: float
    target_species: list[SpeciesProb]


@dataclass
class OptimizationResult:
    selected_hotspots: list[HotspotResult]
    total_expected_lifers: float
    num_candidate_hotspots: int
    num_potential_lifers: int
    date_range: tuple[date, date]
    geographic_filter: str
    species_combined_probs: list[SpeciesProb]
    num_total_hotspots: int = 0
    has_more: bool = False  # another hotspot would still add expected species
    num_qualifying_hotspots: int = 0  # hotspots with any wanted-species detection
    picks_exact: bool = True  # False if the candidate limit may have changed the picks


# Most hotspots loaded into the dense (hotspot x species) matrix at once. If
# the greedy picks can't be shown exact with this many, the set is widened up
# to MAX_HOTSPOTS_EXPANDED (see optimize_hotspots).
MAX_HOTSPOTS: Final = 5000
MAX_HOTSPOTS_EXPANDED: Final = 20000


@dataclass
class Candidates:
    hotspot_info: pd.DataFrame
    prob_matrix: np.ndarray
    species_list: list[str]
    num_qualifying: int  # hotspots with any wanted-species detection, before the limit
    best_excluded_gain: float | None  # highest solo gain among hotspots left out


def picks_are_exact(gains: list[float], wanted: int, best_excluded_gain: float | None) -> bool:
    """Whether greedy picks over a limited candidate set match picks over all of them.

    A left-out hotspot's marginal gain never exceeds its solo gain, and greedy
    marginal gains never increase, so if the last pick gained at least the
    best left-out solo gain, no left-out hotspot could have been picked at any
    step.
    """
    if best_excluded_gain is None:
        return True
    return len(gains) >= wanted and gains[-1] >= best_excluded_gain


def _day_of_year(d: date) -> int:
    return d.timetuple().tm_yday


def _year_length(year: int) -> int:
    return 366 if calendar.isleap(year) else 365


def date_range_to_days_of_year(start_date: date, end_date: date) -> list[int]:
    """Convert a date range to its day_of_year integers (1-366), each once, in
    calendar order from the start date.

    Handles year-boundary wrapping (e.g., Dec 28 - Jan 3): an end date before
    the start date means the range runs on into the next year. Works a year at
    a time and stops once every day of the year is in, so a range spanning
    many years costs no more than one spanning a few.
    """
    if end_date < start_date:
        # The end's own calendar numbers its days, so Feb 29 needs no shifting
        segments = [
            (_day_of_year(start_date), _year_length(start_date.year)),
            (1, _day_of_year(end_date)),
        ]
    else:
        segments = []
        for year in range(start_date.year, end_date.year + 1):
            first = _day_of_year(start_date) if year == start_date.year else 1
            last = _day_of_year(end_date) if year == end_date.year else _year_length(year)
            segments.append((first, last))
            # Day 366 only comes from a leap year, so up to 8 years can pass
            # without one (1897 to 1903). Every day is in after that.
            if year - start_date.year >= 8:
                break

    days: list[int] = []
    seen: set[int] = set()
    for first, last in segments:
        for day in range(first, last + 1):
            if day not in seen:
                seen.add(day)
                days.append(day)
    return days


def load_candidates(
    con: duckdb.DuckDBPyConnection,
    days_of_year: list[int],
    life_list_names: list[str],
    state_counties: list[tuple[str, str]] | None = None,
    states: list[str] | None = None,
    countries: list[str] | None = None,
    locality_ids: list[int] | None = None,
    target_species: list[str] | None = None,
    exclude_locality_ids: list[int] | None = None,
    confidence: int = DEFAULT_CONFIDENCE,
    max_hotspots: int = MAX_HOTSPOTS,
) -> Candidates:
    """Load and prepare the probability matrix from the database.

    Registers life_list_names, and any state/county pairs, as temporary views:
    the life list so no user data is stored, the pairs so the filter is a join
    whose cost doesn't grow with how many are picked.

    Only hotspots with a detection of a wanted species are candidates. When
    more than max_hotspots qualify, the ones with the highest solo expected
    gain are kept, and Candidates says how many qualified and the best solo
    gain left out.
    """
    # For wide date ranges, sample every Nth day to reduce the scan size.
    # Rolling windows make adjacent days nearly identical, so the MAX()
    # aggregate gives very similar results with fewer days.
    if len(days_of_year) > 30:
        step = max(1, len(days_of_year) // 30)
        sampled_days = days_of_year[::step]
        # Always include the last day so the range endpoints are represented
        if days_of_year[-1] not in sampled_days:
            sampled_days.append(days_of_year[-1])
        day_list = ", ".join(str(d) for d in sampled_days)
    else:
        day_list = ", ".join(str(d) for d in days_of_year)

    geo_filter = "1=1"
    params: list = []
    views: list[str] = []
    if locality_ids:
        id_placeholders = ", ".join("?" for _ in locality_ids)
        geo_filter = f"h.locality_id IN ({id_placeholders})"
        params.extend(locality_ids)
    elif state_counties:
        # A semi join, not one OR term per pair. Pairs keep their state, since
        # county names repeat across states.
        con.register("county_view", pd.DataFrame(state_counties, columns=["state", "county"]))
        views.append("county_view")
        geo_filter = (
            "EXISTS (SELECT 1 FROM county_view w "
            "WHERE w.state = h.state AND w.county = h.county)"
        )
    elif states:
        state_placeholders = ", ".join("?" for _ in states)
        geo_filter = f"h.state IN ({state_placeholders})"
        params.extend(states)
        if countries:
            geo_filter += f" AND h.country IN ({', '.join('?' for _ in countries)})"
            params.extend(countries)
    elif countries:
        geo_filter = f"h.country IN ({', '.join('?' for _ in countries)})"
        params.extend(countries)

    if exclude_locality_ids:
        exclude_placeholders = ", ".join("?" for _ in exclude_locality_ids)
        geo_filter += f" AND h.locality_id NOT IN ({exclude_placeholders})"
        params.extend(exclude_locality_ids)

    # Species are stored as integer ids (see taxa table); filters translate
    # names to ids up front so the big scan never touches strings.
    if target_species:
        species_placeholders = ", ".join("?" for _ in target_species)
        species_filter = (
            "r.species_idx IN (SELECT species_idx FROM taxa "
            f"WHERE common_name IN ({species_placeholders}))"
        )
        params.extend(target_species)
    elif life_list_names:
        life_df = pd.DataFrame({"common_name": life_list_names})
        con.register("life_list_view", life_df)
        views.append("life_list_view")
        species_filter = (
            "r.species_idx NOT IN (SELECT t.species_idx FROM taxa t "
            "JOIN life_list_view l ON t.common_name = l.common_name)"
        )
    else:
        species_filter = "1=1"

    detection_prob = wilson_lower_bound_sql("r.k", "r.n", confidence_to_z(confidence))

    # Species first: only (hotspot, species) pairs with a detection of a
    # wanted species in the window are kept, so the limit below never spends a
    # slot on a hotspot that can't add anything. When more than max_hotspots
    # hotspots qualify, keep the ones with the highest solo expected gain (the
    # sum of their wanted-species probabilities), not the most checklists.
    #
    # hotspot_idx is assigned in geographic order and detection_counts is
    # sorted by (day_of_year, hotspot_idx), so a regional filter covers a
    # narrow hotspot_idx range and the scan skips most row groups.
    query = f"""
    WITH region_hotspots AS (
        SELECT h.hotspot_idx FROM hotspots h WHERE {geo_filter}
    ),
    filtered_freq AS MATERIALIZED (
        SELECT
            r.hotspot_idx,
            r.species_idx,
            MAX(GREATEST({detection_prob}, 0)) AS detection_prob
        FROM detection_counts r
        WHERE r.day_of_year IN ({day_list})
          AND {species_filter}
          AND r.hotspot_idx IN (SELECT hotspot_idx FROM region_hotspots)
        GROUP BY r.hotspot_idx, r.species_idx
        HAVING MAX(GREATEST({detection_prob}, 0)) > 0
    ),
    ranked AS MATERIALIZED (
        SELECT
            hotspot_idx,
            SUM(detection_prob) AS solo_gain,
            ROW_NUMBER() OVER (ORDER BY SUM(detection_prob) DESC, hotspot_idx) AS solo_rank
        FROM filtered_freq
        GROUP BY hotspot_idx
    )
    SELECT
        h.locality_id,
        h.locality,
        h.latitude,
        h.longitude,
        h.county,
        h.state,
        t.common_name,
        f.detection_prob,
        (SELECT COUNT(*) FROM ranked) AS num_qualifying,
        (SELECT MAX(solo_gain) FROM ranked WHERE solo_rank > {int(max_hotspots)})
            AS best_excluded_gain
    FROM filtered_freq f
    JOIN ranked USING (hotspot_idx)
    JOIN hotspots h ON f.hotspot_idx = h.hotspot_idx
    JOIN taxa t ON f.species_idx = t.species_idx
    WHERE ranked.solo_rank <= {int(max_hotspots)}
    ORDER BY h.locality_id, t.common_name
    """

    try:
        df = con.execute(query, params).fetchdf()
    finally:
        for view in views:
            con.unregister(view)

    if df.empty:
        empty_columns = ["locality", "locality_id", "latitude", "longitude", "county", "state"]
        empty_info = pd.DataFrame(columns=empty_columns)
        return Candidates(empty_info, np.empty((0, 0)), [], 0, None)

    num_qualifying = int(df["num_qualifying"].iloc[0])
    best_excluded = df["best_excluded_gain"].iloc[0]
    best_excluded_gain = None if pd.isna(best_excluded) else float(best_excluded)

    # Dense (hotspot x species) matrix. Rows come back sorted by locality_id
    # and (locality_id, common_name) is unique, so scatter straight into numpy
    # rather than going through pivot_table.
    row_codes, _ = pd.factorize(df["locality_id"], sort=True)
    col_codes, species_names = pd.factorize(df["common_name"], sort=True)
    species_list = list(species_names)
    prob_matrix = np.zeros((row_codes.max() + 1, len(species_list)), dtype=np.float64)
    prob_matrix[row_codes, col_codes] = df["detection_prob"].to_numpy(dtype=np.float64)

    hotspot_info = (
        df[["locality_id", "locality", "latitude", "longitude", "county", "state"]]
        .drop_duplicates(subset="locality_id")
        .sort_values("locality_id")
        .reset_index(drop=True)
    )

    return Candidates(hotspot_info, prob_matrix, species_list, num_qualifying, best_excluded_gain)


def load_probability_matrix(
    con: duckdb.DuckDBPyConnection,
    days_of_year: list[int],
    life_list_names: list[str],
    **kwargs,
) -> tuple[pd.DataFrame, np.ndarray, list[str]]:
    """load_candidates, returning only (hotspot_info, prob_matrix, species_list)."""
    c = load_candidates(con, days_of_year, life_list_names, **kwargs)
    return c.hotspot_info, c.prob_matrix, c.species_list


def greedy_optimize(
    prob_matrix: np.ndarray, k: int
) -> tuple[list[int], list[float], np.ndarray]:
    """Run greedy submodular optimization.

    Args:
        prob_matrix: shape (H, S), detection probabilities per hotspot/species
        k: number of hotspots to select

    Returns:
        selected_indices: row indices into prob_matrix
        marginal_gains: expected new lifers added at each step
        final_miss_probs: shape (S,), miss probability for each species
    """
    H, S = prob_matrix.shape
    k = min(k, H)

    miss_prob = np.ones(S, dtype=np.float64)
    selected = []
    gains = []
    available_mask = np.ones(H, dtype=bool)

    for _ in range(k):
        candidate_gains = prob_matrix @ miss_prob
        candidate_gains[~available_mask] = -1.0
        best_idx = int(np.argmax(candidate_gains))
        best_gain = candidate_gains[best_idx]

        if best_gain <= 0:
            break

        selected.append(best_idx)
        gains.append(float(best_gain))
        available_mask[best_idx] = False
        miss_prob *= 1.0 - prob_matrix[best_idx]

    return selected, gains, miss_prob


def optimize_hotspots(
    db: str | duckdb.DuckDBPyConnection,
    life_list_names: list[str],
    start_date: date,
    end_date: date,
    k: int = 5,
    offset: int = 0,
    state_counties: list[tuple[str, str]] | None = None,
    states: list[str] | None = None,
    countries: list[str] | None = None,
    locality_ids: list[int] | None = None,
    target_species: list[str] | None = None,
    exclude_locality_ids: list[int] | None = None,
    confidence: int = DEFAULT_CONFIDENCE,
) -> OptimizationResult:
    """Main entry point for the hotspot optimizer.

    `db` is either a database path (opened read-only for this call) or an
    existing connection, which is used as-is and left open.

    `offset` skips that many of the best hotspots and returns the next `k`.
    Totals and combined probabilities still cover the skipped ones.
    """
    days_of_year = date_range_to_days_of_year(start_date, end_date)

    geo_parts = []
    if state_counties:
        geo_parts.append(", ".join(c for _, c in state_counties))
    if states:
        geo_parts.append(", ".join(states))
    if countries:
        geo_parts.append(", ".join(countries))
    geo_description = ", ".join(geo_parts) if geo_parts else "All areas"

    wanted = offset + k
    owns_con = isinstance(db, str)
    con = duckdb.connect(db, read_only=True) if isinstance(db, str) else db
    try:
        # Greedy over the top hotspots by solo gain. If that can't be shown to
        # match greedy over every qualifying hotspot, widen the set once.
        max_hotspots = MAX_HOTSPOTS
        while True:
            cands = load_candidates(
                con, days_of_year, life_list_names,
                state_counties=state_counties, states=states, countries=countries,
                locality_ids=locality_ids, target_species=target_species,
                exclude_locality_ids=exclude_locality_ids, confidence=confidence,
                max_hotspots=max_hotspots,
            )
            if cands.prob_matrix.size == 0:
                break
            selected_indices, marginal_gains, final_miss_probs = greedy_optimize(
                cands.prob_matrix, wanted
            )
            exact = picks_are_exact(marginal_gains, wanted, cands.best_excluded_gain)
            if exact or max_hotspots >= MAX_HOTSPOTS_EXPANDED:
                break
            max_hotspots = MAX_HOTSPOTS_EXPANDED
    finally:
        if owns_con:
            con.close()

    hotspot_info, prob_matrix, species_list = (
        cands.hotspot_info, cands.prob_matrix, cands.species_list
    )

    if prob_matrix.size == 0:
        return OptimizationResult(
            selected_hotspots=[],
            total_expected_lifers=0.0,
            num_candidate_hotspots=0,
            num_potential_lifers=0,
            date_range=(start_date, end_date),
            geographic_filter=geo_description,
            species_combined_probs=[],
        )

    if not exact:
        logger.warning(
            "Greedy picks may not be exact: %d hotspots qualified, %d loaded",
            cands.num_qualifying, len(hotspot_info),
        )
    remaining_gains = prob_matrix @ final_miss_probs
    remaining_gains[selected_indices] = 0
    # Left-out hotspots always have a positive solo gain, so one more hotspot
    # would still add expected species.
    has_more = bool((remaining_gains > 0).any()) or cands.best_excluded_gain is not None

    # Assemble results
    hotspots = []
    cumulative = 0.0
    for rank_idx, (mat_idx, gain) in enumerate(zip(selected_indices, marginal_gains, strict=True)):
        cumulative += gain
        if rank_idx < offset:
            continue
        row = hotspot_info.iloc[mat_idx]

        species_probs = []
        for s_idx, sp_name in enumerate(species_list):
            p = prob_matrix[mat_idx, s_idx]
            if p >= 0.001:
                species_probs.append(SpeciesProb(sp_name, float(p)))
        species_probs.sort(key=lambda x: x.probability, reverse=True)

        hotspots.append(HotspotResult(
            rank=rank_idx + 1,
            locality=row["locality"],
            locality_id=int(row["locality_id"]),
            latitude=float(row["latitude"]),
            longitude=float(row["longitude"]),
            county=row["county"],
            state=row["state"],
            marginal_gain=gain,
            cumulative_expected=cumulative,
            target_species=species_probs,
        ))

    # Combined probability for each species across all selected hotspots
    combined_probs = []
    for s_idx, sp_name in enumerate(species_list):
        combined_p = 1.0 - final_miss_probs[s_idx]
        if combined_p >= 0.001:
            combined_probs.append(SpeciesProb(sp_name, combined_p))
    combined_probs.sort(key=lambda x: x.probability, reverse=True)

    return OptimizationResult(
        selected_hotspots=hotspots,
        total_expected_lifers=cumulative,
        num_candidate_hotspots=len(hotspot_info),
        num_potential_lifers=len(combined_probs),
        date_range=(start_date, end_date),
        geographic_filter=geo_description,
        species_combined_probs=combined_probs,
        has_more=has_more,
        num_qualifying_hotspots=cands.num_qualifying,
        picks_exact=exact,
    )
