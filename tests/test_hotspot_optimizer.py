from datetime import date

import numpy as np
import pytest
from conftest import TAXA, expected_matrix, expected_prob, wilson_lower_bound

import hotspot_optimizer
from hotspot_optimizer import (
    CONFIDENCE_LEVELS,
    confidence_to_z,
    date_range_to_days_of_year,
    greedy_optimize,
    load_candidates,
    load_probability_matrix,
    optimize_hotspots,
    picks_are_exact,
)

# --- date_range_to_days_of_year -------------------------------------------


def test_date_range_single_day():
    assert date_range_to_days_of_year(date(2023, 4, 10), date(2023, 4, 10)) == [100]


def test_date_range_normal_span():
    days = date_range_to_days_of_year(date(2023, 1, 1), date(2023, 1, 5))
    assert days == [1, 2, 3, 4, 5]


def test_date_range_wraps_year_boundary():
    # Dec 28 - Jan 3: should count forward through Dec 31, wrapping into
    # the next year's day-of-year numbering for Jan 1-3.
    days = date_range_to_days_of_year(date(2023, 12, 28), date(2023, 1, 3))
    assert days == [362, 363, 364, 365, 1, 2, 3]


def test_date_range_wrap_ending_on_feb_29():
    # Mar 1 - Feb 29 of a leap year: Feb 29 has no counterpart a year on,
    # so this used to raise.
    days = date_range_to_days_of_year(date(2024, 3, 1), date(2024, 2, 29))
    assert sorted(days) == list(range(1, 367))
    assert days[0] == 61 and days[-1] == 60


def test_date_range_whole_leap_year_has_every_day_once():
    assert date_range_to_days_of_year(date(2024, 1, 1), date(2024, 12, 31)) == list(range(1, 367))


def test_date_range_spanning_centuries_is_every_day_once():
    days = date_range_to_days_of_year(date(1897, 6, 1), date(9999, 12, 31))
    assert sorted(days) == list(range(1, 367))
    assert days[0] == 152


def test_date_range_across_a_year_end_without_wrapping():
    days = date_range_to_days_of_year(date(2023, 12, 30), date(2024, 1, 2))
    assert days == [364, 365, 1, 2]


# --- greedy_optimize ---------------------------------------------------
# 3 hotspots x 3 species, hand-computable submodular selection order:
#   hotspot 0: [0.9, 0.5, 0.0]
#   hotspot 1: [0.3, 0.0, 0.8]
#   hotspot 2: [0.0, 0.6, 0.2]
# Row-sum-greedy picks hotspot 0 first (gain 1.4); after down-weighting by
# (1 - p), hotspot 1 beats hotspot 2 next (0.83 vs 0.5); hotspot 2 last.

PROB_MATRIX = np.array(
    [
        [0.9, 0.5, 0.0],
        [0.3, 0.0, 0.8],
        [0.0, 0.6, 0.2],
    ]
)


def test_greedy_optimize_picks_highest_value_first():
    selected, gains, _ = greedy_optimize(PROB_MATRIX, k=1)
    assert selected == [0]
    assert gains == pytest.approx([1.4])


def test_greedy_optimize_submodular_order_and_gains():
    selected, gains, final_miss = greedy_optimize(PROB_MATRIX, k=3)
    assert selected == [0, 1, 2]
    assert gains == pytest.approx([1.4, 0.83, 0.34])
    assert final_miss == pytest.approx([0.07, 0.2, 0.16])


def test_greedy_optimize_no_duplicate_selections():
    selected, _, _ = greedy_optimize(PROB_MATRIX, k=3)
    assert len(selected) == len(set(selected))


def test_greedy_optimize_k_larger_than_hotspot_count_is_clamped():
    selected, gains, _ = greedy_optimize(PROB_MATRIX, k=100)
    assert len(selected) == 3
    assert len(gains) == 3


def test_greedy_optimize_k_zero_returns_nothing():
    selected, gains, final_miss = greedy_optimize(PROB_MATRIX, k=0)
    assert selected == []
    assert gains == []
    assert final_miss == pytest.approx([1.0, 1.0, 1.0])


def test_greedy_optimize_stops_early_when_no_positive_gain():
    # A hotspot with all-zero probabilities never yields a positive gain,
    # so greedy should stop selecting once every remaining candidate is 0.
    matrix = np.array([[0.5, 0.0], [0.0, 0.0]])
    selected, gains, _ = greedy_optimize(matrix, k=2)
    assert selected == [0]
    assert gains == pytest.approx([0.5])


def test_greedy_optimize_empty_matrix():
    selected, gains, final_miss = greedy_optimize(np.empty((0, 0)), k=5)
    assert selected == []
    assert gains == []
    assert final_miss.shape == (0,)


# --- load_probability_matrix --------------------------------------------
# Fixture data (see conftest.py): 3 hotspots (loc 1-3), all observed on
# day_of_year=100. Species alphabetical order: American Robin, Blue Jay,
# Cedar Waxwing.


def test_load_probability_matrix_no_filters_returns_all_hotspots(sample_con):
    hotspot_info, prob_matrix, species_list = load_probability_matrix(
        sample_con, days_of_year=[100], life_list_names=[]
    )
    assert list(hotspot_info["locality_id"]) == [1, 2, 3]
    assert species_list == ["American Robin", "Blue Jay", "Cedar Waxwing"]
    assert prob_matrix == pytest.approx(expected_matrix([1, 2, 3], TAXA))


def test_load_probability_matrix_filters_by_state(sample_con):
    hotspot_info, _, _ = load_probability_matrix(
        sample_con, days_of_year=[100], life_list_names=[], states=["NH"]
    )
    assert list(hotspot_info["locality_id"]) == [3]


def test_load_probability_matrix_filters_by_state_county(sample_con):
    hotspot_info, _, _ = load_probability_matrix(
        sample_con,
        days_of_year=[100],
        life_list_names=[],
        state_counties=[("NH", "County2")],
    )
    assert list(hotspot_info["locality_id"]) == [3]


def test_state_county_join_matches_only_the_named_state(sample_con):
    # County2 is in NH; the same county name under another state matches nothing
    hotspot_info, _, _ = load_probability_matrix(
        sample_con, days_of_year=[100], life_list_names=[],
        state_counties=[("VT", "County2"), ("NH", "County2")],
    )
    assert list(hotspot_info["locality_id"]) == [3]
    hotspot_info, _, _ = load_probability_matrix(
        sample_con, days_of_year=[100], life_list_names=[],
        state_counties=[("VT", "County2")],
    )
    assert hotspot_info.empty


def test_state_county_join_picks_the_same_hotspots_as_each_county_alone(sample_db_path):
    both = optimize_hotspots(
        sample_db_path, [], date(2023, 4, 10), date(2023, 4, 10), k=5,
        state_counties=[("VT", "County1"), ("NH", "County2")],
    )
    assert [h.locality_id for h in both.selected_hotspots] == [1, 2, 3]
    # The views are gone afterwards, so the next search on the connection works
    again = optimize_hotspots(
        sample_db_path, ["Blue Jay"], date(2023, 4, 10), date(2023, 4, 10), k=5,
        state_counties=[("NH", "County2")],
    )
    assert [h.locality_id for h in again.selected_hotspots] == [3]


def test_load_probability_matrix_states_and_countries_combine_with_and(sample_con):
    hotspot_info, _, _ = load_probability_matrix(
        sample_con,
        days_of_year=[100],
        life_list_names=[],
        states=["VT"],
        countries=["US"],
    )
    assert list(hotspot_info["locality_id"]) == [1, 2]


def test_load_probability_matrix_filters_by_locality_ids(sample_con):
    hotspot_info, _, _ = load_probability_matrix(
        sample_con, days_of_year=[100], life_list_names=[], locality_ids=[2, 3]
    )
    assert list(hotspot_info["locality_id"]) == [2, 3]


def test_load_probability_matrix_excludes_locality_ids(sample_con):
    hotspot_info, _, _ = load_probability_matrix(
        sample_con,
        days_of_year=[100],
        life_list_names=[],
        exclude_locality_ids=[1],
    )
    assert list(hotspot_info["locality_id"]) == [2, 3]


def test_load_probability_matrix_life_list_excludes_seen_species(sample_con):
    _, prob_matrix, species_list = load_probability_matrix(
        sample_con,
        days_of_year=[100],
        life_list_names=["American Robin"],
    )
    assert species_list == ["Blue Jay", "Cedar Waxwing"]
    assert prob_matrix == pytest.approx(
        expected_matrix([1, 2, 3], ["Blue Jay", "Cedar Waxwing"])
    )


def test_load_probability_matrix_target_species_overrides_life_list(sample_con):
    hotspot_info, prob_matrix, species_list = load_probability_matrix(
        sample_con,
        days_of_year=[100],
        life_list_names=["Cedar Waxwing"],  # would normally exclude it
        target_species=["Cedar Waxwing"],
    )
    assert species_list == ["Cedar Waxwing"]
    assert list(hotspot_info["locality_id"]) == [2, 3]
    assert prob_matrix == pytest.approx(expected_matrix([2, 3], ["Cedar Waxwing"]))


@pytest.mark.parametrize("confidence", CONFIDENCE_LEVELS)
def test_load_probability_matrix_applies_confidence_level(sample_con, confidence):
    _, prob_matrix, _ = load_probability_matrix(
        sample_con, days_of_year=[100], life_list_names=[], confidence=confidence
    )
    assert prob_matrix == pytest.approx(expected_matrix([1, 2, 3], TAXA, confidence))


def test_lower_confidence_gives_higher_probabilities(sample_con):
    matrices = [
        load_probability_matrix(sample_con, [100], [], confidence=c)[1]
        for c in sorted(CONFIDENCE_LEVELS, reverse=True)
    ]
    for stricter, looser in zip(matrices, matrices[1:], strict=False):
        assert (looser >= stricter).all()
        assert (looser > stricter).any()


def test_load_probability_matrix_takes_max_over_days(sample_con):
    # A second day where hotspot 1 saw Blue Jay on every checklist: the
    # optimizer uses the best day in the range, so it should win.
    sample_con.execute(
        "INSERT INTO detection_counts "
        "SELECT 101, hotspot_idx, (SELECT species_idx FROM taxa WHERE common_name = 'Blue Jay'),"
        " 10, 10 FROM hotspots WHERE locality_id = 1"
    )
    _, prob_matrix, species_list = load_probability_matrix(sample_con, [100, 101], [])
    assert prob_matrix[0, species_list.index("Blue Jay")] == pytest.approx(
        wilson_lower_bound(10, 10)
    )


def test_confidence_to_z_matches_two_sided_interval():
    assert confidence_to_z(90) == pytest.approx(1.6449, abs=1e-4)
    assert confidence_to_z(75) == pytest.approx(1.1503, abs=1e-4)
    assert confidence_to_z(60) == pytest.approx(0.8416, abs=1e-4)
    with pytest.raises(ValueError):
        confidence_to_z(80)


def test_load_probability_matrix_no_matching_days_returns_empty(sample_con):
    hotspot_info, prob_matrix, species_list = load_probability_matrix(
        sample_con, days_of_year=[1], life_list_names=[]
    )
    assert hotspot_info.empty
    assert prob_matrix.shape == (0, 0)
    assert species_list == []


# --- optimize_hotspots (end-to-end against a real DuckDB file) ----------


def test_optimize_hotspots_end_to_end(sample_db_path):
    result = optimize_hotspots(
        sample_db_path,
        life_list_names=[],
        start_date=date(2023, 4, 10),
        end_date=date(2023, 4, 10),
        k=3,
    )

    assert [h.locality_id for h in result.selected_hotspots] == [1, 2, 3]
    assert [h.rank for h in result.selected_hotspots] == [1, 2, 3]
    _, expected_gains, _ = greedy_optimize(expected_matrix([1, 2, 3], TAXA), 3)
    assert [h.marginal_gain for h in result.selected_hotspots] == pytest.approx(expected_gains)
    # Cumulative expected lifers should be monotonically increasing.
    cumulative = [h.cumulative_expected for h in result.selected_hotspots]
    assert cumulative == sorted(cumulative)
    assert cumulative[-1] == pytest.approx(result.total_expected_lifers)

    assert result.num_candidate_hotspots == 3
    assert result.num_potential_lifers == 3
    assert result.geographic_filter == "All areas"


def test_optimize_hotspots_geographic_filter_description(sample_db_path):
    result = optimize_hotspots(
        sample_db_path,
        life_list_names=[],
        start_date=date(2023, 4, 10),
        end_date=date(2023, 4, 10),
        k=1,
        states=["VT"],
    )
    assert result.geographic_filter == "VT"
    assert result.num_candidate_hotspots == 2


def test_optimize_hotspots_no_data_returns_empty_result(sample_db_path):
    result = optimize_hotspots(
        sample_db_path,
        life_list_names=[],
        start_date=date(2023, 1, 1),
        end_date=date(2023, 1, 1),
        k=5,
    )
    assert result.selected_hotspots == []
    assert result.total_expected_lifers == 0.0
    assert result.num_candidate_hotspots == 0


# --- candidate limit ------------------------------------------------------
# Hotspot A (loc 1) has the most checklists, so the old limit, which kept the
# busiest hotspots before looking at species, would have kept it first.


def test_candidate_limit_skips_hotspots_without_target_species(sample_con):
    # Only B and C have Cedar Waxwing; A must not take the one slot.
    cands = load_candidates(
        sample_con, [100], [], target_species=["Cedar Waxwing"], max_hotspots=1
    )
    assert list(cands.hotspot_info["locality_id"]) == [2]
    assert cands.num_qualifying == 2
    assert cands.best_excluded_gain == pytest.approx(expected_prob(3, "Cedar Waxwing"))


def test_candidate_limit_ranks_by_solo_gain_not_checklists(sample_con):
    # With American Robin seen, B (Cedar Waxwing 8/10) beats A (Blue Jay 5/10)
    # and C (Blue Jay 6/10 + Cedar Waxwing 2/10), despite fewer checklists.
    cands = load_candidates(sample_con, [100], ["American Robin"], max_hotspots=1)
    assert list(cands.hotspot_info["locality_id"]) == [2]
    assert cands.num_qualifying == 3
    assert cands.best_excluded_gain == pytest.approx(
        expected_prob(3, "Blue Jay") + expected_prob(3, "Cedar Waxwing")
    )


def test_candidate_limit_not_hit_reports_nothing_excluded(sample_con):
    cands = load_candidates(sample_con, [100], [], max_hotspots=10)
    assert cands.num_qualifying == 3
    assert cands.best_excluded_gain is None


def test_picks_are_exact():
    assert picks_are_exact([2.0, 1.0], 2, None)
    assert picks_are_exact([2.0, 1.0], 2, 1.0)
    assert not picks_are_exact([2.0, 1.0], 2, 1.5)
    assert not picks_are_exact([2.0], 2, 0.5)  # ran out of candidates


def test_optimize_hotspots_widens_limit_to_match_unlimited(sample_db_path, monkeypatch):
    unlimited = optimize_hotspots(
        sample_db_path, [], date(2023, 4, 10), date(2023, 4, 10), k=3
    )
    monkeypatch.setattr(hotspot_optimizer, "MAX_HOTSPOTS", 1)
    monkeypatch.setattr(hotspot_optimizer, "MAX_HOTSPOTS_EXPANDED", 3)
    limited = optimize_hotspots(
        sample_db_path, [], date(2023, 4, 10), date(2023, 4, 10), k=3
    )
    assert [h.locality_id for h in limited.selected_hotspots] == [
        h.locality_id for h in unlimited.selected_hotspots
    ]
    assert limited.picks_exact
    assert limited.num_qualifying_hotspots == 3


def test_optimize_hotspots_flags_inexact_picks(sample_db_path, monkeypatch):
    monkeypatch.setattr(hotspot_optimizer, "MAX_HOTSPOTS", 1)
    monkeypatch.setattr(hotspot_optimizer, "MAX_HOTSPOTS_EXPANDED", 2)
    result = optimize_hotspots(
        sample_db_path, [], date(2023, 4, 10), date(2023, 4, 10), k=3
    )
    assert not result.picks_exact
    assert result.has_more
    assert result.num_qualifying_hotspots == 3
