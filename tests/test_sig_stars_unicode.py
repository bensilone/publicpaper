"""Unicode significance markers, quote matching, and the dry-run preview."""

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
from tests.test_api import add_paper, auth, make_user

UNICODE_LEGEND = {"∗": "0.1", "∗∗": "0.05", "∗∗∗": "0.01"}
ASCII_LEGEND = {"*": "0.1", "**": "0.05", "***": "0.01"}
TABLE5_QUOTE = (
    "Table 5. β −0.083∗∗ (SE 0.038). "
    "p ∗ 0.1; < p ∗ ∗ 0.05; < p ∗ ∗ ∗ 0.01"
)
TABLE5_ROW = {
    "check": "sig_stars",
    "location": "Table 5",
    "stars": "∗∗",
    "legend": UNICODE_LEGEND,
    "beta": "-0.083",
    "se": "0.038",
}


def _run(data: dict):
    return run_check(normalize_extraction(data, "table"))


def test_unicode_table5_marker_is_consistent_with_recomputed_p():
    label, evidence = _run(TABLE5_ROW)
    assert label == "consistent"
    assert evidence["stars"] == "**"
    assert evidence["p_interval"][0] < 0.05
    assert evidence["p_interval"][1] > 0.01
    mixed, mixed_evidence = _run({**TABLE5_ROW, "stars": "**", "legend": UNICODE_LEGEND})
    assert mixed == "consistent"
    assert mixed_evidence["stars"] == "**"
    ascii_stars, _ascii = _run({**TABLE5_ROW, "stars": "**", "legend": ASCII_LEGEND})
    assert ascii_stars == "consistent"


def test_asterisk_lookalikes_score_the_same_marker():
    for mark in ("∗", "⁎", "＊", "✱", "٭", "⋆", "★"):
        legend = {mark: "0.1", mark * 2: "0.05", mark * 3: "0.01"}
        label, evidence = _run({**TABLE5_ROW, "stars": mark * 2, "legend": legend})
        assert label == "consistent", mark
        assert evidence["stars"] == "**"


def test_ascii_or_unicode_stars_match_a_unicode_quote():
    data = normalize_extraction({**TABLE5_ROW, "stars": "**"}, "table")
    assert_grounded(data, TABLE5_QUOTE, TABLE5_QUOTE, "table")
    unicode_stars = normalize_extraction(TABLE5_ROW, "table")
    assert_grounded(unicode_stars, TABLE5_QUOTE, TABLE5_QUOTE, "table")
    ascii_legend = normalize_extraction({**TABLE5_ROW, "legend": ASCII_LEGEND, "stars": "**"}, "table")
    assert_grounded(ascii_legend, TABLE5_QUOTE, TABLE5_QUOTE, "table")


def test_reordered_legend_text_maps_the_printed_thresholds():
    parsed = parse_legend_text("p ∗ 0.1; < p ∗ ∗ 0.05; < p ∗ ∗ ∗ 0.01")
    assert parsed == {"*": "0.1", "**": "0.05", "***": "0.01"}
    standard = parse_legend_text("* p < 0.1; ** p < 0.05; *** p < 0.01")
    assert standard == parsed
    label, evidence = _run({**TABLE5_ROW, "legend": "p ∗ 0.1; < p ∗ ∗ 0.05; < p ∗ ∗ ∗ 0.01"})
    assert label == "consistent"
    assert evidence["stars"] == "**"
    stored = normalize_extraction(
        {**TABLE5_ROW, "legend": "p ∗ 0.1; < p ∗ ∗ 0.05; < p ∗ ∗ ∗ 0.01"},
        "table",
    )
    assert stored["legend"] == [
        {"marker": "***", "alpha": "0.01"},
        {"marker": "**", "alpha": "0.05"},
        {"marker": "*", "alpha": "0.1"},
    ]


def test_wrong_unicode_marker_stays_inconsistent():
    label, _evidence = _run({**TABLE5_ROW, "stars": "∗∗∗"})
    assert label == "inconsistent"


def test_ascii_stars_submission_is_accepted_against_unicode_quote(client):
    item_id = add_paper(
        client,
        doi="10.9/stars-unicode",
        field="biology",
        texts=[("table", TABLE5_QUOTE)],
    )[0]
    make_user(client, "stars-unicode")
    headers = auth("stars-unicode")
    client.put(
        "/api/me/preferences",
        headers=headers,
        json={"fields": ["biology"], "recency": "any", "kinds": ["table"]},
    )
    assigned = client.post("/api/assignments", headers=headers, json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == item_id
    posted = client.post(
        "/api/submissions",
        headers=headers,
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": TABLE5_QUOTE,
            "extraction": {**TABLE5_ROW, "stars": "**", "legend": ASCII_LEGEND},
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    body = posted.json()
    assert body["outcome"] == "consistent"


def test_recompute_sig_stars_dry_run_reports_label_changes(client, monkeypatch, capsys):
    item_id = add_paper(
        client,
        doi="10.9/stars-preview",
        field="biology",
        texts=[("table", TABLE5_QUOTE)],
    )[0]
    make_user(client, "stars-preview")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "stars-preview"))
        item = session.get(Item, item_id)
        item.confirmed_label = INCONSISTENT
        item.confirmed_at = utcnow()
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
            id="ef3b292a-2d36-4e8b-a2b0-e82382b3fbfe",
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="test-model",
            quote=TABLE5_QUOTE,
            extraction={
                "check": "sig_stars",
                "location": "Table 5",
                "stars": "∗∗",
                "legend": [
                    {"marker": "∗∗∗", "alpha": "0.01"},
                    {"marker": "∗∗", "alpha": "0.05"},
                    {"marker": "∗", "alpha": "0.1"},
                ],
                "beta": "-0.083",
                "se": "0.038",
            },
            bot_label="consistent",
            server_label=INCONSISTENT,
            server_evidence={"check": "sig_stars", "consistent": False, "stars": "**"},
            fingerprint="preview",
            created_at=utcnow(),
            touched_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        submission_id = submission.id
    finally:
        session.close()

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
        raise AssertionError("dry-run must not run init_db or migrations")

    monkeypatch.setattr("publicpapers.jobs.submissions.init_db", _no_init)
    assert submissions_main(["recompute-sig-stars", "--dry-run"]) == 0
    printed = capsys.readouterr().out
    assert "dry-run" in printed
    assert "matched=1" in printed
    assert "changed=1" in printed
    assert f"submission={submission_id}" in printed
    assert "from=inconsistent to=consistent" in printed
    assert "confirmed_flag item=" in printed
    assert item_id in printed
    assert "dry-run wrote nothing" in printed

    session = client.app.state.Session()
    try:
        stored = session.get(Submission, submission_id)
        assert stored.server_label == INCONSISTENT
        item = session.get(Item, item_id)
        assert item.confirmed_label == INCONSISTENT
    finally:
        session.close()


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


def _store_unicode_stars_submission(client, *, login: str, doi: str, submission_id: str):
    item_id = add_paper(
        client,
        doi=doi,
        field="biology",
        texts=[("table", TABLE5_QUOTE)],
    )[0]
    make_user(client, login)
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == login))
        item = session.get(Item, item_id)
        item.confirmed_label = INCONSISTENT
        item.confirmed_at = utcnow()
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
            id=submission_id,
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="test-model",
            quote=TABLE5_QUOTE,
            extraction={
                "check": "sig_stars",
                "location": "Table 5",
                "stars": "∗∗",
                "legend": [
                    {"marker": "∗∗∗", "alpha": "0.01"},
                    {"marker": "∗∗", "alpha": "0.05"},
                    {"marker": "∗", "alpha": "0.1"},
                ],
                "beta": "-0.083",
                "se": "0.038",
            },
            bot_label="consistent",
            server_label=INCONSISTENT,
            server_evidence={"check": "sig_stars", "consistent": False, "stars": "**"},
            fingerprint="preview",
            created_at=utcnow(),
            touched_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        return item_id, item.paper_id, submission.id, submission.touched_at
    finally:
        session.close()


def test_recompute_sig_stars_apply_rewrites_labels_and_queues_consensus(client, monkeypatch, capsys):
    item_id, paper_id, submission_id, _previous_touch = _store_unicode_stars_submission(
        client,
        login="stars-apply",
        doi="10.9/stars-apply",
        submission_id="aaaaaaaa-2d36-4e8b-a2b0-e82382b3fbfe",
    )
    _patch_submissions_job(client, monkeypatch)
    assert submissions_main(["recompute-sig-stars"]) == 0
    dry = capsys.readouterr().out
    assert "dry-run" in dry
    assert "changed=1" in dry
    session = client.app.state.Session()
    try:
        stored = session.get(Submission, submission_id)
        assert stored.server_label == INCONSISTENT
    finally:
        session.close()

    assert submissions_main(["recompute-sig-stars", "--apply", "--batch-size", "1", "--sleep", "0"]) == 0
    printed = capsys.readouterr().out
    assert "wrote" in printed
    assert "matched=1" in printed
    assert "changed=1" in printed
    assert "queued_items=1" in printed
    assert f"submission={submission_id}" in printed
    assert "from=inconsistent to=consistent" in printed

    session = client.app.state.Session()
    try:
        stored = session.get(Submission, submission_id)
        assert stored.server_label == CONSISTENT
        assert stored.server_evidence["consistent"] is True
        assert stored.fingerprint != "preview"
        assert stored.touched_at is not None
        item = session.get(Item, item_id)
        assert item.confirmed_label == INCONSISTENT
        retry = _load_retry_papers(session)
        assert paper_id in retry
        mark = session.get(JobWatermark, "cons_retry")
        assert mark is not None
        assert paper_id in json.loads(mark.cursor)
    finally:
        session.close()

    assert submissions_main(["recompute-sig-stars", "--apply", "--sleep", "0"]) == 0
    again = capsys.readouterr().out
    assert "changed=0" in again
    session = client.app.state.Session()
    try:
        stored = session.get(Submission, submission_id)
        assert stored.server_label == CONSISTENT
    finally:
        session.close()


def test_unparsed_legend_text_is_rejected():
    try:
        normalize_extraction({**TABLE5_ROW, "legend": "no markers here"}, "table")
    except ExtractionError as exc:
        assert exc.code == "bad_legend"
    else:
        raise AssertionError("expected bad_legend")
