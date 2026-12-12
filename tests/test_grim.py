from publicpapers.checks.grim import grim_result, grim_totals
from publicpapers.labels import CONSISTENT, NOT_APPLICABLE, STATISTICALLY_IMPOSSIBLE


def test_possible_and_impossible_means():
    assert grim_totals("5.20", 10) == [52]
    assert grim_totals("5.23", 10) == []
    assert 8 in grim_totals("2.67", 3)
    assert grim_totals("2.66", 3) == []


def test_grim_labels():
    label, evidence = grim_result({"mean": "5.20", "n": 10})
    assert label == CONSISTENT
    assert evidence["possible_totals"] == [52]

    label, evidence = grim_result({"mean": "5.23", "n": 10})
    assert label == STATISTICALLY_IMPOSSIBLE
    assert evidence["consistent"] is False
    assert evidence["possible_totals"] == []


def test_trailing_zero_sets_the_granule():
    # 3/2 = 1.5 exactly, which prints as 1.50 and as 1.5, but 1.50 is a
    # finer claim and is still exact. 1.51 at two places is impossible.
    assert grim_totals("1.50", 2)
    assert grim_totals("1.51", 2) == []


def test_non_integer_measure_is_not_a_grim_claim():
    label, evidence = grim_result({"mean": "5.23", "n": 10, "integers": False})
    assert label == NOT_APPLICABLE
    assert evidence["reason"] == "not_integer_data"
