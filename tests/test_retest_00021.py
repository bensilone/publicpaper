"""PR #22 retest: void restore, leftover Â, integer percents, fractional F."""

from sqlalchemy import select

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.runner import run_check
from publicpapers.models import Contributor, Lease, Submission
from publicpapers.service import (
    new_id,
    reevaluate_submissions,
    restore_voided_submissions,
    sanitize_evidence,
    utcnow,
)
from publicpapers.textrepair import repair_text
from tests.test_api import add_paper, make_user


def test_acircumflex_before_a_space_is_removed_and_age_stays():
    samples = {
        "1\u00c2 h post": "1 h post",
        "1\u00c2\u202fh post": "1 h post",
        "1\u00c2\u2009h post": "1 h post",
        "TABLE 1. 1\u00c2 h post and 1\u00c2 h post": "TABLE 1. 1 h post and 1 h post",
        "\u00c2ge": "\u00c2ge",
        "The \u00c2ge": "The \u00c2ge",
    }
    for broken, fixed in samples.items():
        assert repair_text(broken) == fixed
        assert repair_text(repair_text(broken)) == fixed


def test_integer_counts_do_not_use_a_half_unit_bin():
    def one(count: str, percent: str):
        return run_check(
            normalize_extraction(
                {
                    "check": "pct_count",
                    "location": "Table 1",
                    "total": "47",
                    "rows": [{"count": count, "percent": percent}],
                },
                "table",
            )
        )

    false_match, _evidence = one("43", "92.5")
    assert false_match == "inconsistent"
    real, _real = one("24", "41.3")
    assert real == "inconsistent"
    nearby, _nearby = one("24", "51.1")
    assert nearby == "consistent"
    exact, _exact = one("24", "51.1")
    assert exact == "consistent"
    flow, _flow = run_check(
        normalize_extraction(
            {
                "check": "flow_count",
                "location": "Figure 1",
                "relations": [{"count": "1720", "percent": "92.8", "of": "1854"}],
            },
            "table",
        )
    )
    assert flow == "consistent"


def test_reevaluate_corrects_a_stored_integer_percent(client):
    text = "Table 1. n=43, 92.5% of 47. n=24, 41.3% of 47."
    item_id = add_paper(client, doi="10.9/pct43", field="biology", texts=[("table", text)])[0]
    make_user(client, "pct43")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "pct43"))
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
                "check": "pct_count",
                "location": "Table 1",
                "total": "47",
                "rows": [
                    {"count": "43", "percent": "92.5"},
                    {"count": "24", "percent": "41.3"},
                ],
            },
            bot_label="consistent",
            server_label="consistent",
            server_evidence={"check": "pct_count", "consistent": True},
            fingerprint="old",
            created_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        changed = reevaluate_submissions(session, client.app.state.storage, client.app.state.settings, check="pct_count")
        session.commit()
        assert changed == 1
        stored = session.get(Submission, submission.id)
        assert stored.server_label == "inconsistent"
        again = reevaluate_submissions(session, client.app.state.storage, client.app.state.settings, check="pct_count")
        assert again == 0
        flow_changed = reevaluate_submissions(
            session, client.app.state.storage, client.app.state.settings, check="flow_count"
        )
        assert flow_changed == 0
    finally:
        session.close()


def test_stored_star_legend_and_a_repaired_quote_are_restored(client):
    stars_text = "Table 2. r = 0.32, N = 80. * p < 0.05."
    stars_id = add_paper(client, doi="10.9/star-restore", field="biology", texts=[("table", stars_text)])[0]
    ratio_text = "Table 4. 1 h post. OR 2.00 (1.00 to 4.00), p 0.050."
    ratio_id = add_paper(client, doi="10.9/quote-restore", field="biology", texts=[("table", ratio_text)])[0]
    make_user(client, "restore21")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "restore21"))
        stored_stars = normalize_extraction(
            {
                "check": "sig_stars",
                "location": "Table 2",
                "stars": "*",
                "legend": {"*": "0.05"},
                "r": "0.32",
                "n": "80",
            },
            "table",
        )
        assert isinstance(stored_stars["legend"], list)
        stars = _void(
            session,
            contributor.id,
            stars_id,
            stars_text,
            stored_stars,
            "bad_legend",
        )
        quoted = _void(
            session,
            contributor.id,
            ratio_id,
            "Table 4. 1\u00c2 h post. OR 2.00 (1.00 to 4.00), p 0.050.",
            {
                "check": "ratio_ci",
                "location": "Table 4",
                "ratio": "OR",
                "estimate": "2.00",
                "ci_low": "1.00",
                "ci_high": "4.00",
                "p": "0.050",
            },
            "quote_not_in_source",
        )
        session.commit()
        restored = restore_voided_submissions(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        assert restored == 2
        session.expire_all()
        assert session.get(Submission, stars.id).voided_at is None
        assert session.get(Submission, quoted.id).voided_at is None
        again = restore_voided_submissions(session, client.app.state.storage, client.app.state.settings)
        assert again == 0
    finally:
        session.close()


def _void(session, contributor_id, item_id, quote, extraction, reason):
    lease = Lease(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item_id,
        created_at=utcnow(),
        expires_at=utcnow(),
        submitted_at=utcnow(),
    )
    session.add(lease)
    session.flush()
    submission = Submission(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item_id,
        lease_id=lease.id,
        model="old",
        quote=quote,
        extraction=extraction,
        bot_label="consistent",
        server_label="consistent",
        server_evidence={"check": extraction["check"]},
        fingerprint="old",
        created_at=utcnow(),
        voided_at=utcnow(),
        void_reason=reason,
    )
    session.add(submission)
    session.flush()
    return submission


def test_fractional_f_df_is_accepted_and_a_tiny_p_stays_visible():
    label, evidence = pvalue_result(
        {"check": "pvalue", "test": "f", "statistic": "2.31", "df": "2", "df2": "74.2", "p": "0.106"}
    )
    assert label == "consistent"
    shown = sanitize_evidence(evidence)
    assert shown["p_recomputed"] != 0.0
    tiny_label, tiny = pvalue_result(
        {"check": "pvalue", "test": "f", "statistic": "109.71", "df": 1, "df2": 44, "p": "<0.001"}
    )
    assert tiny_label == "consistent"
    public = sanitize_evidence(tiny)
    assert public["p_recomputed"] != 0.0
    assert public["p_interval"] != [0.0, 0.0]
    assert public["p_recomputed"] < 1e-6
    pvalue_result(
        {"check": "pvalue", "test": "f", "statistic": "2.00", "df": "1.032", "df2": "2.064", "p": "0.29"}
    )
    try:
        pvalue_result({"check": "pvalue", "test": "r", "statistic": "0.22", "df": "0.22", "p": "0.021"})
    except ExtractionError as exc:
        assert exc.code == "bad_df"
    else:
        raise AssertionError("a fractional df is not an r degrees of freedom")
