"""Respectively legends, percent thresholds, and the stored-legend recheck."""

import json

from sqlalchemy import select

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.checks.stars import parse_legend_text
from publicpapers.grounding import assert_grounded
from publicpapers.jobs.consensus import _load_retry_papers
from publicpapers.jobs.submissions import main as submissions_main
from publicpapers.labels import CONSISTENT, INCONSISTENT
from publicpapers.models import Contributor, Item, JobWatermark, Lease, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, lease_and_submit, make_user

RESPECTIVELY = "*, and ** indicate significance at the 1% and 5% levels, respectively"
PERCENT_QUOTE = (
    "Table 7. The cell is 0.5822. "
    "*, and ** indicate significance at the 1% and 5% levels, respectively."
)
KNOWN_SUBMISSION = "62726d8c-f5d7-47e0-90e1-d291ae79a238"

# Shared false-flag cases. A stored percent legend must not score an unmarked
# p = 0.5822 as inconsistent.
FALSE_FLAG_CASES = [
    {
        "id": "62726d8c",
        "submission_id": KNOWN_SUBMISSION,
        "quote": PERCENT_QUOTE,
        "extraction": {
            "check": "sig_stars",
            "location": "Table 7",
            "stars": "",
            "legend": [{"marker": "*", "alpha": "1"}, {"marker": "**", "alpha": "5"}],
            "p": "0.5822",
        },
        "expect": CONSISTENT,
    }
]


def _run(data: dict):
    return run_check(normalize_extraction(data, "table"))


def test_respectively_legend_maps_percent_thresholds():
    parsed = parse_legend_text(RESPECTIVELY)
    assert parsed == {"*": "0.01", "**": "0.05"}
    stored = normalize_extraction(
        {
            "check": "sig_stars",
            "location": "Table 7",
            "stars": "",
            "legend": RESPECTIVELY,
            "p": "0.5822",
        },
        "table",
    )
    assert stored["legend"] == [
        {"marker": "*", "alpha": "0.01"},
        {"marker": "**", "alpha": "0.05"},
    ]
    label, evidence = run_check(stored)
    assert label == CONSISTENT
    assert evidence["stars"] == "ns"
    assert_grounded(stored, PERCENT_QUOTE, PERCENT_QUOTE, "table")


def test_percent_object_legend_converts_and_does_not_false_flag():
    stored = normalize_extraction(
        {
            "check": "sig_stars",
            "location": "Table 7",
            "stars": "",
            "legend": {"*": "1%", "**": "5%"},
            "p": "0.5822",
        },
        "table",
    )
    assert stored["legend"] == [
        {"marker": "*", "alpha": "0.01"},
        {"marker": "**", "alpha": "0.05"},
    ]
    label, _evidence = run_check(stored)
    assert label == CONSISTENT
    marked, _marked = _run(
        {
            "check": "sig_stars",
            "location": "Table 7",
            "stars": "*",
            "legend": {"*": "1%", "**": "5%"},
            "p": "0.03",
        }
    )
    assert marked == INCONSISTENT


def test_threshold_above_one_is_rejected():
    for legend in ({"*": "5", "**": "1"}, {"*": 5}, {"*": "1.5"}):
        try:
            normalize_extraction(
                {
                    "check": "sig_stars",
                    "location": "Table 7",
                    "stars": "*",
                    "legend": legend,
                    "p": "0.03",
                },
                "table",
            )
        except ExtractionError as exc:
            assert exc.code == "bad_legend"
            assert "at most 1" in exc.message
        else:
            raise AssertionError(f"expected bad_legend for {legend}")
    try:
        normalize_extraction(
            {
                "check": "sig_stars",
                "location": "Table 7",
                "stars": "*",
                "legend": {"*": "nope"},
                "p": "0.03",
            },
            "table",
        )
    except ExtractionError as exc:
        assert exc.code == "bad_legend"
    else:
        raise AssertionError("expected bad_legend for an unparseable threshold")


def test_false_flag_fixtures_do_not_score_percent_legends_as_inconsistent():
    assert {case["id"] for case in FALSE_FLAG_CASES} >= {"62726d8c"}
    for case in FALSE_FLAG_CASES:
        stored = normalize_extraction(case["extraction"], "table")
        label, evidence = run_check(stored)
        assert label == case["expect"], case["id"]
        assert label != INCONSISTENT
        assert evidence["stars"] == "ns"


def test_percent_legend_submission_is_accepted(client):
    item_id = add_paper(
        client,
        doi="10.9/stars-percent",
        field="biology",
        texts=[("table", PERCENT_QUOTE)],
    )[0]
    make_user(client, "stars-percent")
    posted = lease_and_submit(
        client,
        "stars-percent",
        item_id,
        {
            "check": "sig_stars",
            "location": "Table 7",
            "stars": "",
            "legend": {"*": "1%", "**": "5%"},
            "p": "0.5822",
        },
        PERCENT_QUOTE,
        label="consistent",
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["outcome"] == "consistent"

    item_id = add_paper(
        client,
        doi="10.9/stars-respectively",
        field="biology",
        texts=[("table", PERCENT_QUOTE)],
    )[0]
    make_user(client, "stars-respectively")
    posted = lease_and_submit(
        client,
        "stars-respectively",
        item_id,
        {
            "check": "sig_stars",
            "location": "Table 7",
            "stars": "",
            "legend": RESPECTIVELY,
            "p": "0.5822",
        },
        PERCENT_QUOTE,
        label="consistent",
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["outcome"] == "consistent"


def test_threshold_above_one_submission_is_rejected(client):
    item_id = add_paper(
        client,
        doi="10.9/stars-bad-threshold",
        field="biology",
        texts=[("table", PERCENT_QUOTE)],
    )[0]
    make_user(client, "stars-bad-threshold")
    posted = lease_and_submit(
        client,
        "stars-bad-threshold",
        item_id,
        {
            "check": "sig_stars",
            "location": "Table 7",
            "stars": "*",
            "legend": {"*": "5", "**": "1"},
            "p": "0.03",
        },
        PERCENT_QUOTE,
        label="consistent",
    )
    assert posted.status_code == 422, posted.text
    assert posted.json()["error"] == "bad_legend"


def _patch_submissions_job(client, monkeypatch):
    monkeypatch.setattr(
        "publicpapers.jobs.submissions.get_settings",
        lambda: client.app.state.settings,
    )
    monkeypatch.setattr(
        "publicpapers.jobs.submissions.make_engine",
        lambda _url: client.app.state.engine,
    )
    monkeypatch.setattr(
        "publicpapers.jobs.submissions.make_session_factory",
        lambda _engine: client.app.state.Session,
    )

    def _no_init(*_args, **_kwargs):
        raise AssertionError("recompute-sig-stars must not run init_db or migrations")

    monkeypatch.setattr("publicpapers.jobs.submissions.init_db", _no_init)


def test_recompute_sig_stars_finds_and_repairs_stored_percent_thresholds(client, monkeypatch, capsys):
    item_id = add_paper(
        client,
        doi="10.9/stars-stored-percent",
        field="biology",
        texts=[("table", PERCENT_QUOTE)],
    )[0]
    make_user(client, "stars-stored-percent")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(
            select(Contributor).where(Contributor.github_login == "stars-stored-percent")
        )
        item = session.get(Item, item_id)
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
            id=KNOWN_SUBMISSION,
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="test-model",
            quote=PERCENT_QUOTE,
            extraction={
                "check": "sig_stars",
                "location": "Table 7",
                "stars": "",
                "legend": [{"marker": "*", "alpha": "1"}, {"marker": "**", "alpha": "5"}],
                "p": "0.5822",
            },
            bot_label="consistent",
            server_label=INCONSISTENT,
            server_evidence={"check": "sig_stars", "consistent": False, "stars": "ns"},
            fingerprint="stored-percent",
            created_at=utcnow(),
            touched_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        paper_id = item.paper_id
    finally:
        session.close()

    _patch_submissions_job(client, monkeypatch)
    assert submissions_main(["recompute-sig-stars", "--dry-run"]) == 0
    printed = capsys.readouterr().out
    assert "dry-run" in printed
    assert "matched=1" in printed
    assert "changed=1" in printed
    assert f"submission={KNOWN_SUBMISSION}" in printed
    assert "from=inconsistent to=consistent" in printed
    session = client.app.state.Session()
    try:
        stored = session.get(Submission, KNOWN_SUBMISSION)
        assert stored.server_label == INCONSISTENT
        assert stored.extraction["legend"][0]["alpha"] == "1"
    finally:
        session.close()

    assert submissions_main(["recompute-sig-stars", "--apply", "--sleep", "0"]) == 0
    applied = capsys.readouterr().out
    assert "wrote" in applied
    assert "changed=1" in applied
    session = client.app.state.Session()
    try:
        stored = session.get(Submission, KNOWN_SUBMISSION)
        assert stored.server_label == CONSISTENT
        assert stored.extraction["legend"] == [
            {"marker": "*", "alpha": "0.01"},
            {"marker": "**", "alpha": "0.05"},
        ]
        retry = _load_retry_papers(session)
        assert paper_id in retry
        mark = session.get(JobWatermark, "cons_retry")
        assert mark is not None
        assert paper_id in json.loads(mark.cursor)
    finally:
        session.close()

    assert submissions_main(["recompute-sig-stars", "--apply", "--sleep", "0"]) == 0
    again = capsys.readouterr().out
    assert "matched=0" in again
    assert "changed=0" in again


def _store_percent_legend_submission(client, *, login: str, doi: str, submission_id: str, quote: str):
    item_id = add_paper(
        client,
        doi=doi,
        field="biology",
        texts=[("table", quote)],
    )[0]
    make_user(client, login)
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == login))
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
        session.add(
            Submission(
                id=submission_id,
                contributor_id=contributor.id,
                item_id=item_id,
                lease_id=lease.id,
                model="test-model",
                quote=quote,
                extraction={
                    "check": "sig_stars",
                    "location": "Table 7",
                    "stars": "",
                    "legend": [{"marker": "*", "alpha": "1"}, {"marker": "**", "alpha": "5"}],
                    "p": "0.5822",
                },
                bot_label="consistent",
                server_label=INCONSISTENT,
                server_evidence={"check": "sig_stars", "consistent": False, "stars": "ns"},
                fingerprint="batch-" + submission_id[:8],
                created_at=utcnow(),
                touched_at=utcnow(),
            )
        )
        session.commit()
        return item_id
    finally:
        session.close()


def test_recompute_sig_stars_walks_sig_stars_rows_in_batches(client, monkeypatch, capsys):
    from publicpapers.sig_stars_recompute import load_sig_stars_batch

    ids = [
        "11111111-f5d7-47e0-90e1-d291ae79a238",
        "22222222-f5d7-47e0-90e1-d291ae79a238",
        "33333333-f5d7-47e0-90e1-d291ae79a238",
    ]
    for index, submission_id in enumerate(ids):
        _store_percent_legend_submission(
            client,
            login=f"stars-batch-{index}",
            doi=f"10.9/stars-batch-{index}",
            submission_id=submission_id,
            quote=PERCENT_QUOTE,
        )
    grim_item = add_paper(
        client,
        doi="10.9/stars-batch-grim",
        field="biology",
        texts=[("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale.")],
    )[0]
    make_user(client, "stars-batch-grim")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "stars-batch-grim"))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=grim_item,
            created_at=utcnow(),
            expires_at=utcnow(),
            submitted_at=utcnow(),
        )
        session.add(lease)
        session.flush()
        session.add(
            Submission(
                id="44444444-f5d7-47e0-90e1-d291ae79a238",
                contributor_id=contributor.id,
                item_id=grim_item,
                lease_id=lease.id,
                model="test-model",
                quote="The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
                extraction={"check": "grim", "mean": "5.20", "n": 10},
                bot_label="consistent",
                server_label=CONSISTENT,
                server_evidence={"check": "grim"},
                fingerprint="grim-batch",
                created_at=utcnow(),
                touched_at=utcnow(),
            )
        )
        session.commit()
        first = load_sig_stars_batch(session, after_id="", batch_size=1)
        assert len(first) == 1
        assert first[0].extraction["check"] == "sig_stars"
        second = load_sig_stars_batch(session, after_id=first[0].id, batch_size=1)
        assert len(second) == 1
        assert second[0].id > first[0].id
        page = load_sig_stars_batch(session, after_id="", batch_size=10)
        assert {row.id for row in page} == set(ids)
        assert all(row.extraction["check"] == "sig_stars" for row in page)
    finally:
        session.close()

    _patch_submissions_job(client, monkeypatch)
    assert submissions_main(["recompute-sig-stars", "--apply", "--batch-size", "1", "--sleep", "0"]) == 0
    printed = capsys.readouterr().out
    assert "batch=1 " in printed
    assert "batch=2 " in printed
    assert "batch=3 " in printed
    assert "matched=3" in printed
    assert "changed=3" in printed
    assert "rewritten=3" in printed
    session = client.app.state.Session()
    try:
        for submission_id in ids:
            stored = session.get(Submission, submission_id)
            assert stored.server_label == CONSISTENT
            assert stored.extraction["legend"][0]["alpha"] == "0.01"
        grim = session.get(Submission, "44444444-f5d7-47e0-90e1-d291ae79a238")
        assert grim.server_label == CONSISTENT
        assert grim.fingerprint == "grim-batch"
    finally:
        session.close()
