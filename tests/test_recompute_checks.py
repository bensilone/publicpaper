"""Percent, flow, regression, ratio, and marker checks.

A result is inconsistent only when no value inside the printed rounding
ranges reconciles. Contributors do not set that outcome.
"""

import pytest

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.fingerprint import fingerprint
from publicpapers.grounding import assert_grounded

LEGEND = {"*": "0.05", "**": "0.01", "***": "0.001"}


def _run(data: dict):
    normalized = normalize_extraction(data, "table")
    return run_check(normalized)


def test_pct_count_matches_and_rejects():
    ok, _evidence = _run(
        {
            "check": "pct_count",
            "location": "Table 2",
            "total": "120",
            "rows": [
                {"count": "48", "percent": "40.0"},
                {"count": "72", "percent": "60.0"},
            ],
        }
    )
    assert ok == "consistent"
    # 33.3% of 300 rounds to the printed count 100, and three such rows sum to 100.
    edge, _evidence = _run(
        {
            "check": "pct_count",
            "location": "Table 1",
            "total": "300",
            "rows": [
                {"count": "100", "percent": "33.3"},
                {"count": "100", "percent": "33.3"},
                {"count": "100", "percent": "33.3"},
            ],
        }
    )
    assert edge == "consistent"
    bad, evidence = _run(
        {
            "check": "pct_count",
            "location": "Table 2",
            "total": "120",
            "rows": [{"count": "60", "percent": "40"}],
        }
    )
    assert bad == "inconsistent"
    assert evidence["consistent"] is False


def test_flow_count_matches_the_worked_example_and_a_broken_sum():
    ok, _evidence = _run(
        {
            "check": "flow_count",
            "location": "Figure 1",
            "relations": [{"count": "1,720", "percent": "92.8", "of": "1,854"}],
            "sums": [{"parts": ["940", "780"], "total": "1720"}],
        }
    )
    assert ok == "consistent"
    bad, _evidence = _run(
        {
            "check": "flow_count",
            "location": "Figure 1",
            "relations": [{"count": "1720", "percent": "50.0", "of": "1854"}],
            "sums": [{"parts": ["940", "780"], "total": "1700"}],
        }
    )
    assert bad == "inconsistent"
    empty, _evidence = _run({"check": "flow_count", "location": "Figure 1"})
    assert empty == "not_applicable"


def test_regression_row_interval_and_a_bad_bound():
    ok, evidence = _run(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "t",
            "statistic": "3.82",
            "df": 98,
            "p": "0.0002",
            "ci_low": "0.20",
            "ci_high": "0.64",
        }
    )
    assert ok == "consistent"
    assert evidence["p_interval"][0] <= 0.0002 <= evidence["p_interval"][1]
    bad, _evidence = _run(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "z",
            "statistic": "2.10",
            "ci_low": "0.20",
            "ci_high": "0.64",
        }
    )
    assert bad == "inconsistent"
    skewed, skewed_evidence = _run(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "z",
            "ci_low": "0.05",
            "ci_high": "0.64",
        }
    )
    assert skewed == "not_applicable"
    assert skewed_evidence["reason"] == "asymmetric_interval"
    nothing, _evidence = _run(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "z",
        }
    )
    assert nothing == "not_applicable"


def test_ratio_interval_is_symmetric_on_the_log_scale():
    ok, _evidence = _run(
        {
            "check": "ratio_ci",
            "location": "Table 4",
            "ratio": "OR",
            "estimate": "2.00",
            "ci_low": "1.00",
            "ci_high": "4.00",
            "p": "0.050",
        }
    )
    assert ok == "consistent"
    # 1.84 with bounds 1.12 and 3.02 is symmetric once rounding is allowed.
    edge, _evidence = _run(
        {
            "check": "ratio_ci",
            "location": "Table 4",
            "ratio": "HR",
            "estimate": "1.84",
            "ci_low": "1.12",
            "ci_high": "3.02",
        }
    )
    assert edge == "consistent"
    bad, _evidence = _run(
        {
            "check": "ratio_ci",
            "location": "Table 4",
            "ratio": "RR",
            "estimate": "1.84",
            "ci_low": "1.12",
            "ci_high": "1.90",
            "p": "0.80",
        }
    )
    assert bad == "inconsistent"


def test_significance_markers_use_the_printed_legend():
    ok, evidence = _run(
        {
            "check": "sig_stars",
            "location": "Table 5",
            "stars": "**",
            "legend": LEGEND,
            "r": "0.32",
            "n": "80",
        }
    )
    assert ok == "consistent"
    assert evidence["p_interval"][1] < 0.01
    bad, _evidence = _run(
        {
            "check": "sig_stars",
            "location": "Table 5",
            "stars": "***",
            "legend": LEGEND,
            "r": "0.32",
            "n": "80",
        }
    )
    assert bad == "inconsistent"
    # A coarser legend in the note makes the same r consistent with a single star.
    coarse, _evidence = _run(
        {
            "check": "sig_stars",
            "location": "Table 5",
            "stars": "*",
            "legend": {"*": "0.05"},
            "beta": "0.42",
            "se": "0.11",
        }
    )
    assert coarse == "consistent"


def test_quote_must_contain_the_location_and_the_numbers():
    data = normalize_extraction(
        {
            "check": "pct_count",
            "location": "Table 2",
            "total": "120",
            "rows": [{"count": "48", "percent": "40.0"}],
        },
        "statistic",
    )
    quote = "Table 2. 48 of 120 (40.0%)."
    assert_grounded(data, quote, quote, "statistic")
    with pytest.raises(ExtractionError) as caught:
        assert_grounded(data, "Table 2. no counts here.", "Table 2. no counts here.", "statistic")
    assert caught.value.code == "number_not_in_quote"
    with pytest.raises(ExtractionError):
        normalize_extraction(
            {"check": "pct_count", "location": "Table 2", "total": "10", "rows": [{"count": "4", "percent": "40"}]},
            "reference",
        )


def test_same_printed_number_has_one_fingerprint():
    spaced = normalize_extraction(
        {
            "check": "flow_count",
            "location": "Figure 1",
            "relations": [{"count": "1,720", "percent": "92.8", "of": "1854"}],
        },
        "table",
    )
    plain = normalize_extraction(
        {
            "check": "flow_count",
            "location": "figure 1",
            "relations": [{"count": "1720", "percent": "92.8", "of": "1854"}],
        },
        "table",
    )
    assert fingerprint(spaced, "table") == fingerprint(plain, "table")


def test_findings_filter_accepts_the_new_checks(client):
    response = client.get("/findings/items", params={"kind": "pct_count"})
    assert response.status_code == 200
    assert "Percent" in response.text
    assert "Participant flow" in response.text
    assert "Regression row" in response.text
    assert "Ratio interval" in response.text
    assert "Significance markers" in response.text
    home = client.get("/")
    assert "participant-flow" not in home.text
    assert "fraud" not in home.text.casefold()
    how = client.get("/how-it-works")
    assert how.status_code == 200
    assert "participant-flow" in how.text
