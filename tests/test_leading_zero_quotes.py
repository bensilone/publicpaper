"""Printed numbers with leading zeros still match the quote after normalization."""

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.grounding import appears, assert_grounded
from tests.test_api import add_paper, lease_and_submit, make_user


PCT_QUOTE = "Table 1. The printed total is 00 and the count is 00 (0%)."
FLOW_QUOTE = "Table 2. Parts 08.94 and 01.06 add to 10.00."


def test_leading_zeros_in_the_quote_match_the_normalized_value():
    assert appears("0", "The printed total is 00.")
    assert appears("00", "The printed total is 00.")
    assert appears("8.94", "Parts 08.94 and 01.06.")
    assert appears("08.94", "Parts 08.94 and 01.06.")
    assert appears("1.06", "Parts 08.94 and 01.06.")
    pct = normalize_extraction(
        {
            "check": "pct_count",
            "location": "Table 1",
            "total": "00",
            "rows": [{"count": "00", "percent": "0"}],
        },
        "table",
    )
    assert pct["total"] == "0"
    assert_grounded(pct, PCT_QUOTE, PCT_QUOTE, "table")
    flow = normalize_extraction(
        {
            "check": "flow_count",
            "location": "Table 2",
            "sums": [{"parts": ["08.94", "01.06"], "total": "10.00"}],
        },
        "table",
    )
    assert flow["sums"][0]["parts"] == ["8.94", "1.06"]
    assert_grounded(flow, FLOW_QUOTE, FLOW_QUOTE, "table")


def test_leading_zero_matching_still_rejects_absent_numbers():
    assert not appears("8.94", "The printed value is 18.94.")
    assert not appears("0", "The printed total is 10.")
    assert not appears("0", "The printed p is 0.01.")
    assert not appears("5.2", "mean score of 5.20")
    assert not appears("8.94", "Parts 08.940")
    try:
        pct = normalize_extraction(
            {
                "check": "pct_count",
                "location": "Table 1",
                "total": "12",
                "rows": [{"count": "00", "percent": "0"}],
            },
            "table",
        )
        assert_grounded(pct, PCT_QUOTE, PCT_QUOTE, "table")
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
        assert "12" in exc.message
    else:
        raise AssertionError("a total that is not in the quote was accepted")


def test_submission_accepts_printed_leading_zeros(client):
    item_id = add_paper(
        client,
        doi="10.9/leading-zeros",
        field="biology",
        texts=[("table", PCT_QUOTE)],
    )[0]
    make_user(client, "leading-zeros")
    posted = lease_and_submit(
        client,
        "leading-zeros",
        item_id,
        {
            "check": "pct_count",
            "location": "Table 1",
            "total": "00",
            "rows": [{"count": "00", "percent": "0"}],
        },
        PCT_QUOTE,
        label="consistent",
    )
    assert posted.status_code == 200, posted.text
    assert posted.json().get("error") != "number_not_in_quote"

    flow_id = add_paper(
        client,
        doi="10.9/leading-zeros-flow",
        field="biology",
        texts=[("table", FLOW_QUOTE)],
    )[0]
    make_user(client, "leading-zeros-flow")
    flowed = lease_and_submit(
        client,
        "leading-zeros-flow",
        flow_id,
        {
            "check": "flow_count",
            "location": "Table 2",
            "sums": [{"parts": ["08.94", "01.06"], "total": "10.00"}],
        },
        FLOW_QUOTE,
        label="consistent",
    )
    assert flowed.status_code == 200, flowed.text
    assert flowed.json()["outcome"] == "consistent"
