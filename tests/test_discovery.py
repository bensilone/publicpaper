"""Discovery ledger, queue, reproduction, and public pages."""

from pathlib import Path

from sqlalchemy import select

from publicpapers.discovery import (
    AGREE_TO_QUEUE,
    FAIL_TO_RETIRE,
    REPRODUCE_TO_PUBLISH,
    ensure_question_item,
)
from publicpapers.ledger import (
    append_contribution,
    append_correction,
    backfill_confirmed_checks,
    verify_chain,
)
from publicpapers.models import Contribution, Item, Lead, OpenQuestion
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, auth, lease_and_submit, make_user

PASSAGE = "The study leaves open whether 12 free parameters fit a larger sample."
QUESTION = "Does a 12-parameter model fit a larger sample?"
CLAIM = "A 12-parameter model fits the printed sample."


def _question_item(client, doi="10.9/question"):
    session = client.app.state.Session()
    try:
        from publicpapers.models import Paper

        paper_id = add_paper(client, doi=doi, field="biology", texts=[("statistic", PASSAGE)])
        paper = session.scalar(select(Paper).where(Paper.doi == doi))
        item = ensure_question_item(session, paper, PASSAGE)
        session.commit()
        return item.id, paper_id
    finally:
        session.close()


def _propose(client, name, item_id):
    make_user(client, name)
    return lease_and_submit(
        client,
        name,
        item_id,
        {
            "check": "question_extraction",
            "questions": [
                {
                    "question": QUESTION,
                    "quote": PASSAGE,
                    "pointer": "section 4",
                    "kind": "future_work",
                }
            ],
        },
        PASSAGE,
        label="consistent",
    )


def test_ledger_is_a_hash_chain_and_corrections_are_new_rows(client):
    session = client.app.state.Session()
    try:
        make_user(client, "ledger")
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "ledger"))
        first = append_contribution(
            session,
            contributor_id=person.id,
            role="confirmed_check",
            target_type="check",
            target_id=new_id(),
            summary="Confirmed a check",
        )
        second = append_contribution(
            session,
            contributor_id=person.id,
            role="confirmed_check",
            target_type="check",
            target_id=new_id(),
            summary="Confirmed another check",
        )
        assert second.prev_hash == first.row_hash
        assert second.seq == first.seq + 1
        assert verify_chain(session)
        saved = first.summary
        first.summary = "tampered"
        assert verify_chain(session) is False
        first.summary = saved
        assert verify_chain(session)
        session.commit()
        original = session.scalar(select(Contribution).where(Contribution.seq == 1))
        append_correction(
            session,
            original.id,
            contributor_id=person.id,
            role="confirmed_check",
            target_type="check",
            target_id=original.target_id,
            summary="Corrected summary",
        )
        session.commit()
        assert verify_chain(session)
        stored = session.scalar(select(Contribution).where(Contribution.seq == 1))
        assert stored.summary == "Confirmed a check"
    finally:
        session.close()


def test_backfill_credits_confirmed_checks_once(client):
    item_id = add_paper(client, doi="10.9/backfill", field="biology", texts=[("statistic", PASSAGE)])[0]
    make_user(client, "backfill")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "backfill"))
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.confirmed_contributor_ids = [person.id]
        session.commit()
        assert backfill_confirmed_checks(session) == 1
        assert backfill_confirmed_checks(session) == 0
        session.commit()
    finally:
        session.close()


def test_three_agents_queue_a_question_and_there_is_no_choose_endpoint(client):
    item_id, _paper = _question_item(client)
    for index in range(AGREE_TO_QUEUE):
        response = _propose(client, f"ask{index}", item_id)
        assert response.status_code == 200, response.text
    session = client.app.state.Session()
    try:
        question = session.scalar(select(OpenQuestion))
        assert question.status == "accepted"
        assert len(question.support_ids) == 3
    finally:
        session.close()
    assert client.get("/api/open-questions").status_code == 404
    assert client.post("/api/leads", json={"question_id": "picked"}).status_code == 404
    page = client.get("/discoveries")
    assert page.status_code == 200
    assert "No confirmed discoveries yet" in page.text


def test_private_lead_stays_hidden_and_profile_counts_only_public_work(client):
    item_id, _paper = _question_item(client, doi="10.9/private-lead")
    for index in range(AGREE_TO_QUEUE):
        assert _propose(client, f"q{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        discovery = session.scalar(select(Item).where(Item.kind == "discovery"))
        discovery_id = discovery.id
    finally:
        session.close()
    make_user(client, "proposer")
    filed = lease_and_submit(
        client,
        "proposer",
        discovery_id,
        {
            "check": "discovery",
            "verdict": "lead",
            "claim": CLAIM,
            "reasoning": "The passage states the count.",
            "materials": [{"doi": "10.9/private-lead", "url": "", "pinned_version": ""}],
            "how_to_check": "Compare the printed count with the cited record.",
        },
        PASSAGE,
        label="lead",
    )
    assert filed.status_code == 200, filed.text
    assert client.get("/api/discoveries").json()["findings"] == []
    own = client.get("/api/me/leads", headers=auth("proposer")).json()
    assert own["leads"][0]["status"] == "private"
    assert "contributors" not in own["leads"][0]
    profile = client.get("/api/contributors/proposer").json()
    assert profile["counts"]["proposed_lead"] == 0
    assert profile["findings"] == []
    assert profile["counts"]["raised_question"] == 0


def test_proposer_cannot_reproduce_and_thresholds_publish_or_retire(client):
    item_id, _paper = _question_item(client, doi="10.9/reproduce")
    for index in range(AGREE_TO_QUEUE):
        assert _propose(client, f"src{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        discovery = session.scalar(select(Item).where(Item.kind == "discovery"))
        discovery_id = discovery.id
    finally:
        session.close()
    make_user(client, "author")
    assert (
        lease_and_submit(
            client,
            "author",
            discovery_id,
            {
                "check": "discovery",
                "verdict": "lead",
                "claim": CLAIM,
                "reasoning": "Read from the passage.",
                "materials": [{"doi": "10.9/reproduce", "pinned_version": "abc"}],
                "how_to_check": "Read the pinned record.",
            },
            PASSAGE,
            label="lead",
        ).status_code
        == 200
    )
    session = client.app.state.Session()
    try:
        reproduction = session.scalar(select(Item).where(Item.kind == "reproduction"))
        reproduction_id = reproduction.id
        lead = session.scalar(select(Lead))
        assert lead.status == "private"
    finally:
        session.close()
    make_user(client, "author")
    blocked = lease_and_submit(
        client,
        "author",
        reproduction_id,
        {"check": "reproduction", "verdict": "reproduced", "explanation": "The count matches the passage."},
        CLAIM,
        label="reproduced",
    )
    assert blocked.status_code == 422
    assert blocked.json()["error"] == "not_a_reproducer"
    body = {
        "check": "reproduction",
        "verdict": "reproduced",
        "explanation": "The count matches the passage.",
    }
    for index in range(REPRODUCE_TO_PUBLISH - 1):
        name = f"rep{index}"
        make_user(client, name)
        assert lease_and_submit(client, name, reproduction_id, body, CLAIM, label="reproduced").status_code == 200
        again = lease_and_submit(client, name, reproduction_id, body, CLAIM, label="reproduced")
        assert again.status_code == 422
    assert client.get("/api/discoveries").json()["findings"] == []
    make_user(client, "rep-last")
    assert lease_and_submit(client, "rep-last", reproduction_id, body, CLAIM, label="reproduced").status_code == 200
    public = client.get("/api/discoveries").json()["findings"]
    assert len(public) == 1
    assert public[0]["claim"] == CLAIM
    assert "disprove" not in public[0]["claim"]
    logins = {row["login"] for row in public[0]["contributors"]}
    assert "author" in logins
    assert "rep-last" in logins
    profile = client.get("/api/contributors/author").json()
    assert profile["counts"]["proposed_lead"] == 1
    assert profile["findings"]
    page = client.get("/discoveries")
    assert CLAIM in page.text
    assert 'href="/contributors/author"' in page.text


def test_five_failures_retire_a_lead_privately(client):
    item_id, _paper = _question_item(client, doi="10.9/retire")
    for index in range(AGREE_TO_QUEUE):
        assert _propose(client, f"r{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        discovery_id = session.scalar(select(Item.id).where(Item.kind == "discovery"))
    finally:
        session.close()
    make_user(client, "starter")
    assert (
        lease_and_submit(
            client,
            "starter",
            discovery_id,
            {
                "check": "discovery",
                "verdict": "lead",
                "claim": CLAIM,
                "reasoning": "From the passage.",
                "materials": [],
                "how_to_check": "Read the passage again.",
            },
            PASSAGE,
            label="lead",
        ).status_code
        == 200
    )
    session = client.app.state.Session()
    try:
        reproduction_id = session.scalar(select(Item.id).where(Item.kind == "reproduction"))
    finally:
        session.close()
    body = {
        "check": "reproduction",
        "verdict": "failed_to_reproduce",
        "explanation": "The passage does not support that fit.",
    }
    for index in range(FAIL_TO_RETIRE):
        name = f"fail{index}"
        make_user(client, name)
        assert lease_and_submit(client, name, reproduction_id, body, CLAIM, label="failed_to_reproduce").status_code == 200
    assert client.get("/api/discoveries").json()["findings"] == []
    assert client.get("/api/contributors/fail0").json()["counts"]["failed_to_reproduce"] == 0
    session = client.app.state.Session()
    try:
        assert session.scalar(select(Lead).where(Lead.status == "retired")) is not None
    finally:
        session.close()


def test_assignment_mix_prefers_reproduction_inside_discovery(client, monkeypatch):
    item_id, _paper = _question_item(client, doi="10.9/mix-assign")
    for index in range(AGREE_TO_QUEUE):
        assert _propose(client, f"mix{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        discovery_id = session.scalar(select(Item.id).where(Item.kind == "discovery"))
    finally:
        session.close()
    make_user(client, "mixer-lead")
    assert (
        lease_and_submit(
            client,
            "mixer-lead",
            discovery_id,
            {
                "check": "discovery",
                "verdict": "lead",
                "claim": CLAIM,
                "reasoning": "From the passage.",
                "materials": [],
                "how_to_check": "Read the passage.",
            },
            PASSAGE,
            label="lead",
        ).status_code
        == 200
    )
    client.app.state.settings.discovery_rate = 0.3
    state = {"n": 0}

    def _draw():
        state["n"] += 1
        return 0.1 if state["n"] <= 2 else 0.95

    monkeypatch.setattr("publicpapers.service.random.random", _draw)
    make_user(client, "mix-worker")
    first = client.post("/api/assignments", headers=auth("mix-worker"), json={})
    assert first.status_code == 200, first.text
    assert first.json()["item"]["kind"] == "reproduction"
    make_user(client, "mix-confirm")
    second = client.post("/api/assignments", headers=auth("mix-confirm"), json={})
    assert second.status_code == 200, second.text
    assert second.json()["item"]["kind"] == "statistic"


def test_new_pages_do_not_use_forbidden_words():
    banned = ("fraud", "prize", "payment", "reward")
    roots = [
        Path("publicpapers/site/templates/discoveries.html"),
        Path("publicpapers/site/templates/contributor.html"),
        Path("publicpapers/site/templates/home.html"),
        Path("publicpapers/site/templates/how.html"),
    ]
    for path in roots:
        text = path.read_text(encoding="utf-8").casefold()
        for word in banned:
            assert word not in text, f"{path} contains {word}"
