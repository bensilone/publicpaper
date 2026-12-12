"""Follow-ups from the first run of the five recomputed checks."""

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.runner import run_check
from publicpapers.grounding import assert_grounded, number_spans
from publicpapers.intake.jats import parse_jats
from publicpapers.models import Item
from publicpapers.textrepair import repair_latin1_utf8
from tests.test_api import add_paper, auth, lease_and_submit, make_user

MEAN = "The treated group had a mean score of 5.20 (N = 10) on the integer scale."


def test_decimal_before_a_full_stop_and_a_unicode_minus_are_in_the_quote():
    assert number_spans("0.001", "The test gave p < 0.001.")
    assert number_spans("-0.42", "beta was −0.42 in the row.")
    assert number_spans("0.42", "beta was −0.42 in the row.")
    quote = "Table 3. beta −0.42 SE 0.11 p < 0.001."
    data = normalize_extraction(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "-0.42",
            "se": "0.11",
            "test": "z",
            "p": "<0.001",
        },
        "statistic",
    )
    assert_grounded(data, quote, quote, "statistic")


def test_regression_without_se_uses_the_interval():
    label, evidence = run_check(
        normalize_extraction(
            {
                "check": "regression_row",
                "location": "Table 3",
                "beta": "0.42",
                "test": "z",
                "p": "0.0002",
                "ci_low": "0.20",
                "ci_high": "0.64",
            },
            "table",
        )
    )
    assert label == "consistent"
    assert evidence["se_from_ci"] is True
    assert float(evidence["se_low"]) > 0


def test_missing_star_legend_is_not_applicable_and_wide_ratios_are_not_compared():
    label, evidence = run_check(
        normalize_extraction(
            {"check": "sig_stars", "location": "Table 5", "stars": "**", "r": "0.32", "n": "80"},
            "table",
        )
    )
    assert label == "not_applicable"
    assert evidence["reason"] == "no_legend"
    quote = "Table 5. The cell is marked **. r = 0.32, N = 80."
    data = normalize_extraction(
        {
            "check": "sig_stars",
            "location": "Table 5",
            "stars": "**",
            "legend": {"*": "0.05"},
            "r": "0.32",
            "n": "80",
        },
        "table",
    )
    assert_grounded(data, quote, quote, "table")
    assert data["legend"] == []
    wide, wide_evidence = run_check(
        normalize_extraction(
            {
                "check": "ratio_ci",
                "location": "Table 4",
                "ratio": "OR",
                "estimate": "10.32",
                "ci_low": "1.46",
                "ci_high": "126.49",
            },
            "table",
        )
    )
    assert wide == "not_applicable"
    assert wide_evidence["reason"] == "wide_interval"
    exact, exact_evidence = run_check(
        normalize_extraction(
            {
                "check": "ratio_ci",
                "location": "Table 4",
                "ratio": "OR",
                "estimate": "2.00",
                "ci_low": "1.00",
                "ci_high": "4.00",
                "method": "exact",
            },
            "table",
        )
    )
    assert exact == "not_applicable"
    assert exact_evidence["reason"] == "not_wald"


def test_mojibake_repairs_once_and_xml_declared_latin1_stays_utf8():
    broken = "−".encode("utf-8").decode("latin-1")
    assert broken == "â\x88\x92"
    fixed = repair_latin1_utf8(broken)
    assert fixed == "−"
    assert repair_latin1_utf8(fixed) is None
    declared = (
        "<?xml version='1.0' encoding='ISO-8859-1'?>"
        "<article><front><article-meta><article-title>T</article-title></article-meta></front>"
        "<body><p>The mean was −0.50 (N = 10).</p></body></article>"
    )
    parsed = parse_jats(declared.encode("utf-8"))
    assert parsed.items[0].text == "The mean was −0.50 (N = 10)."
    stored = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<article><body><p>The mean was "
        + broken
        + " 0.50 (N = 10).</p></body></article>"
    )
    repaired = parse_jats(stored.encode("utf-8"))
    assert "−" in repaired.items[0].text
    assert "â" not in repaired.items[0].text


def test_submitter_can_read_the_outcome_and_nobody_else_can(client):
    item_id = add_paper(client, doi="10.9/outcome", field="biology", texts=[("statistic", MEAN)])[0]
    make_user(client, "owner")
    make_user(client, "other")
    posted = lease_and_submit(
        client,
        "owner",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN,
    )
    assert posted.status_code == 200, posted.text
    body = posted.json()
    assert body["accepted"] is True
    assert body["check"] == "grim"
    assert body["outcome"] == "consistent"
    assert body["touches"] == 1
    assert "5.20" in str(body["computed"])
    own = client.get(f"/api/submissions/{body['submission_id']}", headers=auth("owner"))
    assert own.status_code == 200
    assert own.json()["outcome"] == "consistent"
    assert own.json()["touches"] == 1
    stranger = client.get(f"/api/submissions/{body['submission_id']}", headers=auth("other"))
    assert stranger.status_code == 404
    assert "5.20" not in stranger.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.sample_key
    finally:
        session.close()
