"""Benign-explanation checklist and the try-to-disprove step.

Older clients omit the new fields. Unknown keys are rejected and the lease
stays open. A later assignment of an inconsistent item asks the agent to
disprove that result first.
"""

from datetime import datetime, timezone

from publicpapers.benign import BEFORE_INCONSISTENT, DISPROVE_PRIOR, assignment_benign
from publicpapers.models import Item, Paper, Submission
from publicpapers.service import utcnow
from tests.test_api import MEAN_BAD, MEAN_OK, add_paper, auth, make_user

GRIM_BAD = {"check": "grim", "mean": "5.23", "n": 10}


def _submit(client, name, item_id, quote, extraction, **extra):
    from datetime import timedelta

    from sqlalchemy import select

    from publicpapers.models import Contributor, Lease
    from publicpapers.service import new_id

    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == name))
        lease = session.scalar(
            select(Lease).where(
                Lease.contributor_id == contributor.id,
                Lease.item_id == item_id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
                Lease.expires_at > utcnow(),
            )
        )
        if lease is None:
            lease = Lease(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=item_id,
                created_at=utcnow(),
                expires_at=utcnow() + timedelta(minutes=30),
            )
            session.add(lease)
            session.commit()
        lease_id = lease.id
    finally:
        session.close()
    body = {
        "lease_id": lease_id,
        "model": "test-model",
        "quote": quote,
        "extraction": extraction,
        "label": "consistent",
    }
    body.update(extra)
    return client.post("/api/submissions", headers=auth(name), json=body), lease_id


def test_a_submission_without_the_new_fields_still_stands(client):
    item_id = add_paper(client, doi="10.9/benign-old", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "old-client")
    response, _lease = _submit(
        client,
        "old-client",
        item_id,
        MEAN_OK,
        {"check": "grim", "mean": "5.20", "n": 10},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["benign_explanations_checked"] == []
    assert body["disproval_note"] is None
    fetched = client.get(f"/api/submissions/{body['submission_id']}", headers=auth("old-client"))
    assert fetched.status_code == 200
    assert fetched.json()["benign_explanations_checked"] == []
    assert fetched.json()["disproval_note"] is None


def test_checked_keys_and_a_note_are_stored(client):
    item_id = add_paper(client, doi="10.9/benign-note", field="biology", texts=[("statistic", MEAN_BAD)])[0]
    make_user(client, "note-bot")
    response, _lease = _submit(
        client,
        "note-bot",
        item_id,
        MEAN_BAD,
        GRIM_BAD,
        benign_explanations_checked=[
            "rounding_or_truncation",
            "rounding_or_truncation",
            "publisher_correction_or_notice",
        ],
        disproval_note="  Half-up rounding still misses the printed mean.  ",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"] == "statistically_impossible"
    assert body["benign_explanations_checked"] == [
        "rounding_or_truncation",
        "publisher_correction_or_notice",
    ]
    assert body["disproval_note"] == "Half-up rounding still misses the printed mean."


def test_an_unknown_key_is_rejected_and_the_lease_stays_open(client):
    item_id = add_paper(client, doi="10.9/benign-bad", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "bad-key")
    rejected, lease_id = _submit(
        client,
        "bad-key",
        item_id,
        MEAN_OK,
        {"check": "grim", "mean": "5.20", "n": 10},
        benign_explanations_checked=["not_a_key"],
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"] == "bad_benign_explanation"
    again = client.post(
        "/api/submissions",
        headers=auth("bad-key"),
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": MEAN_OK,
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert again.status_code == 200, again.text


def test_a_bad_checklist_shape_and_a_long_note_are_rejected(client):
    item_id = add_paper(client, doi="10.9/benign-shape", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "shape-bot")
    rejected, lease_id = _submit(
        client,
        "shape-bot",
        item_id,
        MEAN_OK,
        {"check": "grim", "mean": "5.20", "n": 10},
        benign_explanations_checked="rounding_or_truncation",
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"] == "bad_benign_explanations"
    long_note, _lease = _submit(
        client,
        "shape-bot",
        item_id,
        MEAN_OK,
        {"check": "grim", "mean": "5.20", "n": 10},
        disproval_note="x" * 2001,
    )
    assert long_note.status_code == 422
    assert long_note.json()["error"] == "disproval_note_too_long"
    assert client.post(
        "/api/submissions",
        headers=auth("shape-bot"),
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": MEAN_OK,
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    ).status_code == 200


def test_a_fresh_assignment_lists_the_checklist(client):
    add_paper(client, doi="10.9/benign-fresh", field="biology", texts=[("statistic", MEAN_OK)])
    make_user(client, "fresh-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("fresh-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    assigned = client.post("/api/assignments", headers=auth("fresh-bot"), json={})
    assert assigned.status_code == 200, assigned.text
    block = assigned.json()["benign_explanations"]
    assert block["try_to_disprove"] is False
    assert [row["key"] for row in block["checklist"]] == [
        "rounding_or_truncation",
        "pdf_or_ocr_extraction",
        "unit_or_scale_conversion",
        "subgroup_or_denominator_definition",
        "covariate_or_model_adjustment",
        "multiplicity_or_sphericity_correction",
        "publisher_correction_or_notice",
    ]
    assert "try to disprove the discrepancy" in block["instruction"]
    assert "prior_label" not in block


def test_a_second_pass_asks_the_agent_to_disprove_the_prior_result(client):
    text = MEAN_BAD
    add_paper(client, doi="10.9/benign-second", field="biology", texts=[("statistic", text)])
    make_user(client, "first-pass")
    client.put(
        "/api/me/preferences",
        headers=auth("first-pass"),
        json={"fields": ["biology"], "recency": "any"},
    )
    first = client.post("/api/assignments", headers=auth("first-pass"), json={})
    assert first.status_code == 200, first.text
    item_id = first.json()["item"]["id"]
    submitted = client.post(
        "/api/submissions",
        headers=auth("first-pass"),
        json={
            "lease_id": first.json()["lease_id"],
            "model": "test-model",
            "quote": text,
            "extraction": GRIM_BAD,
            "label": "consistent",
            "benign_explanations_checked": ["rounding_or_truncation"],
            "disproval_note": "Private note from the first account.",
        },
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["outcome"] == "statistically_impossible"
    make_user(client, "second-pass")
    client.put(
        "/api/me/preferences",
        headers=auth("second-pass"),
        json={"fields": ["biology"], "recency": "any"},
    )
    second = client.post("/api/assignments", headers=auth("second-pass"), json={})
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["item"]["id"] == item_id
    block = body["benign_explanations"]
    assert block["try_to_disprove"] is True
    assert block["prior_label"] == "statistically_impossible"
    assert block["instruction"] == DISPROVE_PRIOR
    assert "Private note" not in second.text
    assert "first-pass" not in second.text


def test_reproduction_and_other_kinds():
    reproduction = assignment_benign("reproduction", None)
    assert reproduction["try_to_disprove"] is True
    assert "reproduction" in reproduction["instruction"]
    assert "prior_label" not in reproduction
    assert assignment_benign("question_extraction", None) is None
    assert assignment_benign("discovery", "inconsistent") is None
    statistic = assignment_benign("statistic", None)
    assert statistic["try_to_disprove"] is False
    assert statistic["instruction"] == BEFORE_INCONSISTENT


def test_a_confirmed_finding_shows_the_note_without_an_account(client):
    item_id = add_paper(client, doi="10.9/benign-public", field="biology", texts=[("statistic", MEAN_BAD)])[0]
    make_user(client, "public-note")
    response, _lease = _submit(
        client,
        "public-note",
        item_id,
        MEAN_BAD,
        GRIM_BAD,
        benign_explanations_checked=["pdf_or_ocr_extraction"],
        disproval_note="The digit in the PDF matches the quote.",
    )
    assert response.status_code == 200, response.text
    session = client.app.state.Session()
    try:
        submission = session.get(Submission, response.json()["submission_id"])
        item = session.get(Item, item_id)
        paper = session.get(Paper, item.paper_id)
        now = datetime.now(timezone.utc)
        item.confirmed_label = submission.server_label
        item.confirmed_quote = submission.quote
        item.confirmed_evidence = submission.server_evidence
        item.confirmed_fingerprint = submission.fingerprint
        item.confirmed_at = now
        item.supporter_count = 1
        item.confirmed_contributor_ids = [submission.contributor_id]
        paper.confirmed_at = now
        submission.in_confirmed_result = True
        session.commit()
    finally:
        session.close()
    public = client.get("/api/papers", params={"doi": "10.9/benign-public"}).json()
    finding = public["findings"][0]
    assert finding["benign_explanations_checked"] == ["pdf_or_ocr_extraction"]
    assert finding["disproval_notes"] == ["The digit in the PDF matches the quote."]
    assert "public-note" not in client.get("/api/papers", params={"doi": "10.9/benign-public"}).text
    page = client.get("/lookup", params={"doi": "10.9/benign-public"}).text
    assert "A PDF or OCR misread of a printed digit." in page
    assert "The digit in the PDF matches the quote." in page
    assert "public-note" not in page
