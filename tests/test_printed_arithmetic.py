"""Printed intervals, group totals, pooled estimates, diagnostic counts, F1, and overlap.

A result is inconsistent only when no value inside the printed rounding bins
satisfies the identity. A rate above 1 and at most 100 is read as a percent.
"""

import pytest

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.fingerprint import fingerprint
from publicpapers.grounding import assert_grounded
from publicpapers.labels import FLAG_LABELS, STATISTIC_LABELS, is_flag


def _run(data: dict):
    normalized = normalize_extraction(data, "table")
    return run_check(normalized)


CASES = [
    (
        "effect inside the interval",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.20", "ci_low": "1.05", "ci_high": "1.40"},
        "consistent",
    ),
    (
        "effect equal to a bound",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.05", "ci_low": "1.05", "ci_high": "1.40"},
        "consistent",
    ),
    (
        "effect shares the upper bound's rounding bin",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.2", "ci_low": "1.0", "ci_high": "1.2"},
        "consistent",
    ),
    (
        "estimate just outside the upper bound",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.3", "ci_low": "1.0", "ci_high": "1.2"},
        "effect_outside_ci",
    ),
    (
        "estimate just below the lower bound",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.04", "ci_low": "1.05", "ci_high": "1.40"},
        "effect_outside_ci",
    ),
    (
        "clearly reversed interval",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.2", "ci_low": "2.0", "ci_high": "1.0"},
        "reversed_ci",
    ),
    (
        "bounds that only meet at the rounding edge are reversed",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.2", "ci_low": "1.2", "ci_high": "1.1"},
        "reversed_ci",
    ),
    (
        "identical bounds are a point interval, not reversed",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.0", "ci_low": "1.0", "ci_high": "1.0"},
        "consistent",
    ),
    (
        "effect missing a bound",
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.20", "ci_low": "1.05"},
        "not_applicable",
    ),
    (
        "arms add to the total",
        {"check": "arm_sum", "location": "Table 1", "parts": ["40", "60"], "total": "100"},
        "consistent",
    ),
    (
        "three arms add to the total",
        {"check": "arm_sum", "location": "Table 1", "parts": ["10", "20", "70"], "total": "100"},
        "consistent",
    ),
    (
        "decimal arms agree inside their rounding bins",
        {"check": "arm_sum", "location": "Table 1", "parts": ["10.4", "20.5"], "total": "30.9"},
        "consistent",
    ),
    (
        "integer arms miss the total",
        {"check": "arm_sum", "location": "Table 1", "parts": ["40", "60"], "total": "90"},
        "arm_sum_mismatch",
    ),
    (
        "one arm is not a sum",
        {"check": "arm_sum", "location": "Table 1", "parts": ["40"], "total": "40"},
        "not_applicable",
    ),
    (
        "arms without a total",
        {"check": "arm_sum", "location": "Table 1", "parts": ["40", "60"]},
        "not_applicable",
    ),
    (
        "pooled estimate inside the subgroups",
        {"check": "pooled_effect", "location": "Figure 2", "pooled": "1.20", "subgroups": ["1.10", "1.40"]},
        "consistent",
    ),
    (
        "pooled estimate equal to the extreme subgroup",
        {"check": "pooled_effect", "location": "Figure 2", "pooled": "1.40", "subgroups": ["1.10", "1.40"]},
        "consistent",
    ),
    (
        "pooled estimate just above the largest subgroup",
        {"check": "pooled_effect", "location": "Figure 2", "pooled": "1.5", "subgroups": ["1.1", "1.4"]},
        "pooled_outside_subgroups",
    ),
    (
        "pooled estimate just below the smallest subgroup",
        {"check": "pooled_effect", "location": "Figure 2", "pooled": "1.0", "subgroups": ["1.1", "1.4"]},
        "pooled_outside_subgroups",
    ),
    (
        "one subgroup is not a pool",
        {"check": "pooled_effect", "location": "Figure 2", "pooled": "1.20", "subgroups": ["1.20"]},
        "not_applicable",
    ),
    (
        "diagnostic counts and rates agree",
        {
            "check": "diagnostic",
            "location": "Table 5",
            "tp": "40",
            "fp": "10",
            "tn": "30",
            "fn": "20",
            "n": "100",
            "sens": "0.67",
            "spec": "0.75",
            "ppv": "0.80",
            "npv": "0.60",
            "prevalence": "0.60",
            "accuracy": "0.70",
            "youden": "0.42",
            "lr_pos": "2.67",
            "lr_neg": "0.44",
        },
        "consistent",
    ),
    (
        "diagnostic rates printed as percents agree",
        {
            "check": "diagnostic",
            "location": "Table 5",
            "tp": "40",
            "fp": "10",
            "tn": "30",
            "fn": "20",
            "n": "100",
            "sens": "67",
            "spec": "75",
            "accuracy": "70",
        },
        "consistent",
    ),
    (
        "sensitivity does not match the cells",
        {
            "check": "diagnostic",
            "location": "Table 5",
            "tp": "40",
            "fp": "10",
            "tn": "30",
            "fn": "20",
            "n": "100",
            "sens": "0.90",
        },
        "diagnostic_mismatch",
    ),
    (
        "cells do not sum to N",
        {
            "check": "diagnostic",
            "location": "Table 5",
            "tp": "40",
            "fp": "10",
            "tn": "30",
            "fn": "20",
            "n": "50",
        },
        "confusion_infeasible",
    ),
    (
        "partial cells already exceed N",
        {"check": "diagnostic", "location": "Table 5", "tp": "80", "fp": "30", "n": "100"},
        "confusion_infeasible",
    ),
    (
        "partial cells that still fit are not a completed matrix",
        {"check": "diagnostic", "location": "Table 5", "tp": "40", "fp": "10", "n": "100"},
        "not_applicable",
    ),
    (
        "a negative cell is infeasible",
        {"check": "diagnostic", "location": "Table 5", "tp": "-1", "fn": "20", "sens": "0.10"},
        "confusion_infeasible",
    ),
    (
        "a rate above 100 is outside 0 to 1",
        {"check": "diagnostic", "location": "Table 5", "sens": "150"},
        "diagnostic_mismatch",
    ),
    (
        "accuracy outside sensitivity and specificity",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90", "spec": "0.80", "accuracy": "0.99"},
        "accuracy_outside_bounds",
    ),
    (
        "accuracy equal to the lower of the two rates",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90", "spec": "0.80", "accuracy": "0.80"},
        "consistent",
    ),
    (
        "accuracy just below both rates",
        {"check": "diagnostic", "location": "Table 5", "sens": "90", "spec": "80", "accuracy": "79"},
        "accuracy_outside_bounds",
    ),
    (
        "likelihood ratio matches sensitivity and specificity",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90", "spec": "0.80", "lr_pos": "4.5", "lr_neg": "0.13"},
        "consistent",
    ),
    (
        "likelihood ratio rounding edge still agrees",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90", "spec": "0.80", "lr_pos": "4.4"},
        "consistent",
    ),
    (
        "likelihood ratio does not match",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90", "spec": "0.80", "lr_pos": "1.50"},
        "lr_mismatch",
    ),
    (
        "negative likelihood ratio is not a rate",
        {"check": "diagnostic", "location": "Table 5", "lr_pos": "-1"},
        "diagnostic_mismatch",
    ),
    (
        "Youden index matches",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90", "spec": "0.80", "youden": "0.70"},
        "consistent",
    ),
    (
        "Youden index does not match",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90", "spec": "0.80", "youden": "0.50"},
        "youden_mismatch",
    ),
    (
        "diagnostic with nothing to recompute",
        {"check": "diagnostic", "location": "Table 5"},
        "not_applicable",
    ),
    (
        "one rate and no counts is not an identity",
        {"check": "diagnostic", "location": "Table 5", "sens": "0.90"},
        "not_applicable",
    ),
    (
        "F1 matches the harmonic mean",
        {"check": "f1", "location": "Table 6", "precision": "0.80", "recall": "0.40", "f1": "0.53"},
        "consistent",
    ),
    (
        "F1 printed as a percent matches",
        {"check": "f1", "location": "Table 6", "precision": "80", "recall": "40", "f1": "53"},
        "consistent",
    ),
    (
        "equal precision and recall match that F1",
        {"check": "f1", "location": "Table 6", "precision": "0.50", "recall": "0.50", "f1": "0.50"},
        "consistent",
    ),
    (
        "F1 above the harmonic mean",
        {"check": "f1", "location": "Table 6", "precision": "0.50", "recall": "0.50", "f1": "0.90"},
        "f1_exceeds_harmonic_bound",
    ),
    (
        "F1 below the harmonic mean",
        {"check": "f1", "location": "Table 6", "precision": "0.80", "recall": "0.40", "f1": "0.20"},
        "f1_exceeds_harmonic_bound",
    ),
    (
        "F1 missing recall",
        {"check": "f1", "location": "Table 6", "precision": "0.80", "f1": "0.53"},
        "not_applicable",
    ),
    (
        "IoU matches Dice",
        {"check": "segmentation", "location": "Table 6", "dice": "0.80", "iou": "0.67"},
        "consistent",
    ),
    (
        "IoU at the rounding edge of the Dice identity",
        {"check": "segmentation", "location": "Table 6", "dice": "0.50", "iou": "0.33"},
        "consistent",
    ),
    (
        "IoU and Dice printed as percents agree",
        {"check": "segmentation", "location": "Table 6", "dice": "80", "iou": "67"},
        "consistent",
    ),
    (
        "IoU equal to Dice fails the identity",
        {"check": "segmentation", "location": "Table 6", "dice": "0.50", "iou": "0.50"},
        "iou_exceeds_dice",
    ),
    (
        "IoU above Dice",
        {"check": "segmentation", "location": "Table 6", "dice": "0.50", "iou": "0.80"},
        "iou_exceeds_dice",
    ),
    (
        "Dice without IoU",
        {"check": "segmentation", "location": "Table 6", "dice": "0.80"},
        "not_applicable",
    ),
]


@pytest.mark.parametrize(("name", "payload", "label"), CASES, ids=[case[0] for case in CASES])
def test_printed_arithmetic(name, payload, label):
    got, evidence = _run(payload)
    assert got == label, evidence.get("summary")
    assert evidence["check"] == payload["check"]
    if label == "not_applicable":
        assert "consistent" not in evidence
    else:
        assert evidence["consistent"] is (label == "consistent")
    if label not in {"consistent", "not_applicable"}:
        assert label in FLAG_LABELS
        assert label in STATISTIC_LABELS
        assert is_flag(label)


def test_accuracy_bound_wins_when_the_cells_also_disagree():
    label, evidence = _run(
        {
            "check": "diagnostic",
            "location": "Table 5",
            "tp": "40",
            "fp": "10",
            "tn": "30",
            "fn": "20",
            "n": "100",
            "sens": "0.67",
            "spec": "0.75",
            "accuracy": "0.99",
        }
    )
    assert label == "accuracy_outside_bounds"
    assert "accuracy 0.99" in evidence["summary"]
    assert "does not match the printed counts" in evidence["summary"]


def test_likelihood_ratio_wins_over_youden_when_both_fail():
    label, evidence = _run(
        {
            "check": "diagnostic",
            "location": "Table 5",
            "sens": "0.90",
            "spec": "0.80",
            "lr_pos": "1.50",
            "youden": "0.50",
        }
    )
    assert label == "lr_mismatch"
    assert "youden" in evidence["summary"]


def test_four_cells_that_sum_to_n_are_consistent():
    label, _evidence = _run(
        {"check": "diagnostic", "location": "Table 5", "tp": "40", "fp": "10", "tn": "30", "fn": "20", "n": "100"}
    )
    assert label == "consistent"


def test_numbers_must_appear_in_the_quote():
    quote = "Table 4. Difference 1.20 (1.05 to 1.40)."
    extraction = normalize_extraction(
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.20", "ci_low": "1.05", "ci_high": "1.40"},
        "statistic",
    )
    assert_grounded(extraction, quote, quote, "statistic")
    missing = dict(extraction)
    missing["estimate"] = "9.99"
    with pytest.raises(ExtractionError) as caught:
        assert_grounded(missing, quote, quote, "statistic")
    assert caught.value.code == "number_not_in_quote"


def test_a_reference_cannot_use_these_checks():
    with pytest.raises(ExtractionError) as caught:
        normalize_extraction(
            {"check": "arm_sum", "location": "Table 1", "parts": ["40", "60"], "total": "100"},
            "reference",
        )
    assert caught.value.code == "bad_check"


def test_parts_must_be_a_list():
    with pytest.raises(ExtractionError) as caught:
        normalize_extraction({"check": "arm_sum", "location": "Table 1", "parts": "40", "total": "40"}, "table")
    assert caught.value.code == "bad_parts"


def test_fingerprint_keeps_printed_precision():
    left = normalize_extraction(
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.20", "ci_low": "1.05", "ci_high": "1.40"},
        "table",
    )
    right = normalize_extraction(
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.2", "ci_low": "1.05", "ci_high": "1.40"},
        "table",
    )
    assert fingerprint(left, "table") != fingerprint(right, "table")
    again = normalize_extraction(
        {"check": "effect_ci", "location": "Table 4", "estimate": "1.20", "ci_low": "1.05", "ci_high": "1.40"},
        "table",
    )
    assert fingerprint(left, "table") == fingerprint(again, "table")
