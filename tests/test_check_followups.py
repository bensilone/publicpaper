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


def test_ratio_p_is_the_printed_point_and_the_bin_range_is_separate():
    label, evidence = run_check(
        normalize_extraction(
            {
                "check": "ratio_ci",
                "location": "Table 1",
                "ratio": "OR",
                "estimate": "1.02",
                "ci_low": "1.00",
                "ci_high": "1.04",
                "p": "0.048",
                "p_method": "wald",
            },
            "table",
        )
    )
    assert label == "consistent"
    assert abs(evidence["p_recomputed"] - 0.048) < 0.005
    low, high = evidence["p_interval"]
    assert low < evidence["p_recomputed"] < high


def test_nbsp_mojibake_and_a_stripped_dash_repair_once():
    from publicpapers.textrepair import repaired_or_none

    table = "Table\u00c2 2 eligibility\u00c2 flow"
    fixed = repaired_or_none(table)
    assert fixed == "Table 2 eligibility flow"
    assert repaired_or_none(fixed) is None
    assert repaired_or_none("GC\u00e2MS and 1.74 \u00e2") is None
    assert repaired_or_none("GC\u00e2MS and 1.74 \u00e2 \u00c3") == "GC-MS and 1.74 \u00c3"
    assert repaired_or_none("Table\u00c2\u00a02") == "Table 2"
    quote = "Table\u00a02. 48 of 120 (40.0%)."
    data = normalize_extraction(
        {
            "check": "pct_count",
            "location": "Table 2",
            "total": "120",
            "rows": [{"count": "48", "percent": "40.0"}],
        },
        "table",
    )
    assert_grounded(data, quote, quote, "table")


def test_sig_stars_counts_as_a_touch_even_without_a_legend(client):
    text = "Table 5. The cell is marked **. r = 0.32, N = 80."
    item_id = add_paper(client, doi="10.9/stars", field="biology", texts=[("table", text)])[0]
    make_user(client, "star")
    posted = lease_and_submit(
        client,
        "star",
        item_id,
        {"check": "sig_stars", "location": "Table 5", "stars": "**", "r": "0.32", "n": "80"},
        text,
    )
    assert posted.status_code == 200, posted.text
    body = posted.json()
    assert body["outcome"] == "not_applicable"
    assert body["check"] == "sig_stars"
    assert body["touches"] == 1
    assert body["rows"][0]["outcome"] == "not_applicable"


def test_several_rows_are_scored_and_a_flagged_row_is_not_dropped(client):
    text = "Table 1. Group A mean 5.20 (N = 10). Group B mean 5.23 (N = 10)."
    item_id = add_paper(client, doi="10.9/rows", field="biology", texts=[("statistic", text)])[0]
    make_user(client, "rows")
    posted = client.post(
        "/api/submissions",
        headers=auth("rows"),
        json={
            "lease_id": _lease(client, "rows", item_id),
            "model": "test-model",
            "quote": text,
            "extractions": [
                {"check": "grim", "mean": "5.20", "n": 10},
                {"check": "grim", "mean": "5.23", "n": 10},
            ],
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    body = posted.json()
    assert [row["outcome"] for row in body["rows"]] == ["consistent", "statistically_impossible"]
    assert body["outcome"] == "statistically_impossible"
    assert body["touches"] == 1


def _lease(client, name: str, item_id: str) -> str:
    from datetime import timedelta

    from publicpapers.models import Contributor, Lease
    from publicpapers.service import new_id, utcnow
    from sqlalchemy import select

    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == name))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(lease)
        session.commit()
        return lease.id
    finally:
        session.close()


def test_reevaluate_turns_a_wide_ratio_into_not_applicable(client):
    from publicpapers.models import Item, Submission
    from publicpapers.service import new_id, reevaluate_submissions, utcnow

    text = "Table 4. OR 10.32 (1.46 to 126.49), exact method."
    item_id = add_paper(client, doi="10.9/wide", field="biology", texts=[("table", text)])[0]
    make_user(client, "wide")
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Contributor, Lease

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "wide"))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow(),
            submitted_at=utcnow(),
        )
        session.add(lease)
        session.flush()
        submission = Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="old",
            quote=text,
            extraction={
                "check": "ratio_ci",
                "location": "Table 4",
                "ratio": "OR",
                "estimate": "10.32",
                "ci_low": "1.46",
                "ci_high": "126.49",
                "method": "exact",
            },
            bot_label="consistent",
            server_label="inconsistent",
            server_evidence={"check": "ratio_ci", "consistent": False},
            fingerprint="old",
            created_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        changed = reevaluate_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
            check="ratio_ci",
        )
        session.commit()
        assert changed == 1
        stored = session.get(Submission, submission.id)
        assert stored.server_label == "not_applicable"
        again = reevaluate_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
            check="ratio_ci",
        )
        assert again == 0
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
    finally:
        session.close()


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
