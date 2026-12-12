import itertools

import pytest

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.grimmer import grimmer_result, min_sum_squares
from publicpapers.checks.grimmer import _realizable
from publicpapers.labels import CONSISTENT, STATISTICALLY_IMPOSSIBLE


def _exhaustive(n, lo, hi):
    found = set()
    for combo in itertools.combinations_with_replacement(range(lo, hi + 1), n):
        found.add((sum(combo), sum(value * value for value in combo)))
    return found


def test_integer_search_matches_exhaustive_enumeration():
    n, lo, hi = 3, 0, 4
    universe = _exhaustive(n, lo, hi)
    for total in range(lo * n, hi * n + 1):
        for sum_sq in range(0, hi * hi * n + 1):
            assert _realizable(n, total, sum_sq, lo, hi) is ((total, sum_sq) in universe)


def test_known_sample_passes_and_a_fine_sd_fails():
    # 1,2,3,4,5 -> mean 3, sample sd sqrt(2.5) which prints as 1.58.
    label, evidence = grimmer_result({"mean": "3.00", "sd": "1.58", "n": 5})
    assert label == CONSISTENT
    assert evidence["total"] == 15
    assert evidence["sd_divisor"] == "n-1"

    label, evidence = grimmer_result({"mean": "3.00", "sd": "0.10", "n": 5})
    assert label == STATISTICALLY_IMPOSSIBLE
    assert evidence["reason"] == "no_sum_of_squares_in_rounding_bin"


def test_grim_failure_short_circuits_grimmer():
    label, evidence = grimmer_result({"mean": "5.23", "sd": "1.20", "n": 10})
    assert label == STATISTICALLY_IMPOSSIBLE
    assert evidence["reason"] == "mean_fails_grim"


def test_scale_bounds_reject_an_sd_unbounded_integers_allow():
    # Sum of squares 57 prints as sd 1.73 and needs a value outside 1..5.
    bounded = {"mean": "3.00", "sd": "1.73", "n": 5, "low": 1, "high": 5}
    label, evidence = grimmer_result(bounded)
    assert label == STATISTICALLY_IMPOSSIBLE
    assert evidence["reason"] == "sum_of_squares_not_realizable"

    label, evidence = grimmer_result({"mean": "3.00", "sd": "1.73", "n": 5})
    assert label == CONSISTENT
    assert evidence["sum_of_squares"] == 57
    assert evidence["sum_of_squares"] >= min_sum_squares(5, 15)


def test_mean_must_be_the_printed_string():
    with pytest.raises(ExtractionError):
        grimmer_result({"mean": 3.0, "sd": "1.58", "n": 5})
