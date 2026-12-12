"""PR #20 retest: bundles, voids, encoding, and regression intervals."""

import pytest

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.runner import run_check
from publicpapers.service import _bundle_label
from publicpapers.textrepair import repair_text
from tests.test_api import add_paper, auth, make_user

PCT_CONSISTENT = [
    {
        "check": "pct_count",
        "location": "Table 2",
        "total": "120",
        "rows": [{"count": "48", "percent": "40"}],
    },
    {
        "check": "pct_count",
        "location": "Table 2",
        "total": "120",
        "rows": [{"count": "72", "percent": "60"}],
    },
]
PCT_NA = [
    {"check": "pct_count", "location": "Table 2", "total": "120", "rows": [{"count": "48"}]},
    {"check": "pct_count", "location": "Table 2", "total": "120", "rows": [{"count": "72"}]},
]
PCT_MIXED = [
    PCT_CONSISTENT[0],
    {
        "check": "pct_count",
        "location": "Table 2",
        "total": "120",
        "rows": [{"count": "60", "percent": "40"}],
    },
]
FLOW_CONSISTENT = [
    {
        "check": "flow_count",
        "location": "Figure 1",
        "relations": [{"count": "1720", "percent": "92.8", "of": "1854"}],
    },
    {
        "check": "flow_count",
        "location": "Figure 1",
        "sums": [{"parts": ["940", "780"], "total": "1720"}],
    },
]
FLOW_NA = [
    {"check": "flow_count", "location": "Figure 1"},
    {"check": "flow_count", "location": "Figure 1"},
]
FLOW_MIXED = [
    FLOW_CONSISTENT[0],
    {
        "check": "flow_count",
        "location": "Figure 1",
        "relations": [{"count": "1720", "percent": "50.0", "of": "1854"}],
    },
]
REG = {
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
REG_NA = {"check": "regression_row", "location": "Table 3", "beta": "0.42", "se": "0.11", "test": "z"}
REG_BAD = {**REG_NA, "statistic": "2.10"}
RATIO = {
    "check": "ratio_ci",
    "location": "Table 4",
    "ratio": "OR",
    "estimate": "2.00",
    "ci_low": "1.00",
    "ci_high": "4.00",
    "p": "0.050",
}
RATIO_NA = {"check": "ratio_ci", "location": "Table 4", "ratio": "OR", "estimate": "2.00"}
RATIO_BAD = {
    "check": "ratio_ci",
    "location": "Table 4",
    "ratio": "RR",
    "estimate": "1.84",
    "ci_low": "1.12",
    "ci_high": "1.90",
}
STARS = {
    "check": "sig_stars",
    "location": "Table 5",
    "stars": "**",
    "legend": {"*": "0.05", "**": "0.01", "***": "0.001"},
    "r": "0.32",
    "n": "80",
}
STARS_NA = {"check": "sig_stars", "location": "Table 5", "stars": "**", "r": "0.32", "n": "80"}
STARS_BAD = {**STARS, "stars": "***"}

QUOTES = {
    "pct_count": "Table 2. 48 (40%) and 72 (60%) and 60 (40%) of 120.",
    "flow_count": "Figure 1. 1720 is 92.8% of 1854 and also 50.0%. Subgroups 940 and 780.",
    "regression_row": "Table 3. beta 0.42 SE 0.11 t 3.82 df 98 p 0.0002 CI 0.20 to 0.64 and t 2.10.",
    "ratio_ci": "Table 4. OR 2.00 (1.00 to 4.00), p 0.050. Also RR 1.84 (1.12 to 1.90).",
    "sig_stars": "Table 5. r = 0.32, N = 80. * p < 0.05, ** p < 0.01, *** p < 0.001. Cells ** and ***.",
}


def _lease(client, name: str, item_id: str) -> str:
    from datetime import timedelta

    from sqlalchemy import select

    from publicpapers.models import Contributor, Lease
    from publicpapers.service import new_id, utcnow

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


@pytest.mark.parametrize(
    ("check", "rows", "expected"),
    [
        ("pct_count", PCT_CONSISTENT, "consistent"),
        ("pct_count", PCT_NA, "not_applicable"),
        ("pct_count", PCT_MIXED, "inconsistent"),
        ("flow_count", FLOW_CONSISTENT, "consistent"),
        ("flow_count", FLOW_NA, "not_applicable"),
        ("flow_count", FLOW_MIXED, "inconsistent"),
        ("regression_row", [REG, REG], "consistent"),
        ("regression_row", [REG_NA, REG_NA], "not_applicable"),
        ("regression_row", [REG, REG_BAD], "inconsistent"),
        ("ratio_ci", [RATIO, RATIO], "consistent"),
        ("ratio_ci", [RATIO_NA, RATIO_NA], "not_applicable"),
        ("ratio_ci", [RATIO, RATIO_BAD], "inconsistent"),
        ("sig_stars", [STARS, STARS], "consistent"),
        ("sig_stars", [STARS_NA, STARS_NA], "not_applicable"),
        ("sig_stars", [STARS, STARS_BAD], "inconsistent"),
    ],
)
def test_multi_row_bundles(client, check, rows, expected):
    name = f"b-{check[:6]}-{expected[:3]}".replace("_", "")
    text = QUOTES[check]
    kind = "table" if check != "regression_row" else "statistic"
    item_id = add_paper(client, doi=f"10.9/{name}", field="biology", texts=[(kind, text)])[0]
    make_user(client, name)
    posted = client.post(
        "/api/submissions",
        headers=auth(name),
        json={
            "lease_id": _lease(client, name, item_id),
            "model": "test-model",
            "quote": text,
            "extractions": rows,
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["outcome"] == expected
    assert posted.json()["touches"] == 1


def test_bundle_label_names_are_imported():
    assert _bundle_label(["consistent", "consistent"]) == "consistent"
    assert _bundle_label(["not_applicable", "not_applicable"]) == "not_applicable"
    assert _bundle_label(["consistent", "inconsistent"]) == "inconsistent"
    assert _bundle_label(["consistent", "not_applicable"]) == "consistent"


def test_p_reported_keeps_the_comparator():
    _label, evidence = pvalue_result(
        {"test": "t", "statistic": "4.00", "df": 40, "p": "<0.001", "tails": 2}
    )
    assert evidence["p_reported"].startswith("<")
    assert "0.001" in evidence["p_reported"]


def test_cp1252_sequences_repair_once():
    samples = {
        "–".encode("utf-8").decode("cp1252"): "–",
        "×".encode("utf-8").decode("cp1252"): "×",
        "N°".encode("utf-8").decode("cp1252"): "N°",
        "δ".encode("utf-8").decode("cp1252"): "δ",
        "±".encode("utf-8").decode("cp1252"): "±",
        "pâ€value": "p–value",
    }
    for broken, fixed in samples.items():
        assert repair_text(broken) == fixed
        assert repair_text(repair_text(broken)) == fixed


def test_regression_bootstrap_and_asymmetric_intervals_are_not_applicable():
    label, evidence = run_check(
        normalize_extraction(
            {
                "check": "regression_row",
                "location": "Table 3",
                "beta": "0.42",
                "se": "0.11",
                "test": "z",
                "ci_low": "0.20",
                "ci_high": "0.90",
                "method": "bootstrap",
            },
            "statistic",
        )
    )
    assert label == "not_applicable"
    assert evidence["reason"] == "not_wald"
    skewed, skewed_evidence = run_check(
        normalize_extraction(
            {
                "check": "regression_row",
                "location": "Table 3",
                "beta": "0.42",
                "se": "0.11",
                "test": "z",
                "ci_low": "0.10",
                "ci_high": "0.45",
            },
            "statistic",
        )
    )
    assert skewed == "not_applicable"
    assert skewed_evidence["reason"] == "asymmetric_interval"


def test_repaired_quote_is_not_voided_and_a_bad_star_is_not_applicable(client):
    from publicpapers.models import Item, Submission
    from publicpapers.service import new_id, restore_voided_submissions, utcnow, void_invalid_submissions

    text = "Table 5. r = 0.32, N = 80. * p < 0.05. The cell is marked ****."
    item_id = add_paper(client, doi="10.9/starvoid", field="biology", texts=[("table", text)])[0]
    make_user(client, "starvoid")
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Contributor, Lease

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "starvoid"))
        item = session.get(Item, item_id)
        # The item text is repaired; the stored quote still has a stray Â.
        item.text = text
        broken_quote = text.replace("Table ", "Table\u00c2 ")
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
            quote=broken_quote,
            extraction={
                "check": "sig_stars",
                "location": "Table 5",
                "stars": "****",
                "legend": {"*": "0.05"},
                "r": "0.32",
                "n": "80",
            },
            bot_label="consistent",
            server_label="inconsistent",
            server_evidence={"check": "sig_stars", "consistent": False},
            fingerprint="old",
            created_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        void_invalid_submissions(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        stored = session.get(Submission, submission.id)
        assert stored.voided_at is None
        session.expire_all()
        stored.voided_at = utcnow()
        stored.void_reason = "quote_not_in_source"
        session.commit()
        restore_voided_submissions(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        stored = session.get(Submission, submission.id)
        assert stored.voided_at is None
        assert stored.void_reason is None
    finally:
        session.close()


def test_reevaluate_unvoids_a_wide_ratio_and_marks_it_not_applicable(client):
    from publicpapers.models import Submission
    from publicpapers.service import new_id, reevaluate_submissions, submission_outcome, utcnow

    text = "Table 4. OR 10.32 (1.46 to 126.49)."
    item_id = add_paper(client, doi="10.9/reeval", field="biology", texts=[("table", text)])[0]
    make_user(client, "reeval")
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Contributor, Lease

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "reeval"))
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
            },
            bot_label="consistent",
            server_label="inconsistent",
            server_evidence={"check": "ratio_ci", "consistent": False},
            fingerprint="old",
            voided_at=utcnow(),
            void_reason="quote_not_in_source",
            created_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        changed = reevaluate_submissions(
            session, client.app.state.storage, client.app.state.settings, check="all"
        )
        session.commit()
        assert changed == 1
        stored = session.get(Submission, submission.id)
        assert stored.voided_at is None
        assert stored.server_label == "not_applicable"
        assert submission_outcome(session, stored)["touches"] == 1
        again = reevaluate_submissions(
            session, client.app.state.storage, client.app.state.settings, check="all"
        )
        assert again == 0
    finally:
        session.close()
