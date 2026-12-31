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
from publicpapers.models import Contribution, Contributor, Item, Lead, Lease, OpenQuestion, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, auth, confirm_model, lease_and_submit, make_user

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
    page = client.get("/new-research")
    assert page.status_code == 200
    assert "No confirmed new research yet" in page.text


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
        assert (
            lease_and_submit(
                client, name, reproduction_id, body, CLAIM, label="reproduced", model=confirm_model(index)
            ).status_code
            == 200
        )
        again = lease_and_submit(client, name, reproduction_id, body, CLAIM, label="reproduced")
        assert again.status_code == 409
        assert again.json()["error"] == "already_submitted"
    assert client.get("/api/discoveries").json()["findings"] == []
    make_user(client, "rep-last")
    assert (
        lease_and_submit(
            client,
            "rep-last",
            reproduction_id,
            body,
            CLAIM,
            label="reproduced",
            model=confirm_model(REPRODUCE_TO_PUBLISH - 1),
        ).status_code
        == 200
    )
    public = client.get("/api/discoveries").json()["findings"]
    assert len(public) == 1
    assert public[0]["claim"] == CLAIM
    assert "disprove" not in public[0]["claim"]
    credits = {(row["login"], row["role"]) for row in public[0]["contributors"]}
    assert ("author", "proposed_lead") in credits
    assert ("rep-last", "reproduced") in credits
    for index in range(AGREE_TO_QUEUE):
        assert (f"src{index}", "raised_question") in credits
    profile = client.get("/api/contributors/author").json()
    assert profile["counts"]["proposed_lead"] == 1
    assert profile["findings"]
    page = client.get("/new-research")
    assert CLAIM in page.text
    assert 'href="/contributors/author"' in page.text


def _private_lead(client, doi: str, prefix: str) -> str:
    item_id, _paper = _question_item(client, doi=doi)
    for index in range(AGREE_TO_QUEUE):
        assert _propose(client, f"{prefix}q{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        discovery_id = session.scalar(select(Item.id).where(Item.kind == "discovery"))
    finally:
        session.close()
    make_user(client, f"{prefix}-author")
    assert (
        lease_and_submit(
            client,
            f"{prefix}-author",
            discovery_id,
            {
                "check": "discovery",
                "verdict": "lead",
                "claim": CLAIM,
                "reasoning": "Read from the passage.",
                "materials": [{"doi": doi, "pinned_version": "abc"}],
                "how_to_check": "Read the pinned record.",
            },
            PASSAGE,
            label="lead",
        ).status_code
        == 200
    )
    session = client.app.state.Session()
    try:
        return session.scalar(select(Item.id).where(Item.kind == "reproduction", Item.text.contains(CLAIM)))
    finally:
        session.close()


def _reproduce(client, name: str, reproduction_id: str, model: str):
    make_user(client, name)
    return lease_and_submit(
        client,
        name,
        reproduction_id,
        {
            "check": "reproduction",
            "verdict": "reproduced",
            "explanation": "The count matches the passage.",
        },
        CLAIM,
        label="reproduced",
        model=model,
    )


def test_discovery_publish_defaults_are_four_accounts_and_two_families(monkeypatch):
    from publicpapers.config import Settings

    monkeypatch.delenv("PUBLICPAPERS_DISCOVERY_REPRODUCE_TO_PUBLISH", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_DISCOVERY_MIN_MODEL_FAMILIES", raising=False)
    settings = Settings()
    assert settings.discovery_reproduce_to_publish == 4
    assert settings.discovery_min_model_families == 2
    monkeypatch.setenv("PUBLICPAPERS_DISCOVERY_REPRODUCE_TO_PUBLISH", "6")
    monkeypatch.setenv("PUBLICPAPERS_DISCOVERY_MIN_MODEL_FAMILIES", "3")
    overridden = Settings()
    assert overridden.discovery_reproduce_to_publish == 6
    assert overridden.discovery_min_model_families == 3


def test_four_accounts_two_families_publish_a_lead(client):
    reproduction_id = _private_lead(client, "10.9/publish-four", "p4")
    for index in range(3):
        assert _reproduce(client, f"p4r{index}", reproduction_id, confirm_model(index)).status_code == 200
    assert client.get("/api/discoveries").json()["findings"] == []
    assert _reproduce(client, "p4r-last", reproduction_id, confirm_model(3)).status_code == 200
    findings = client.get("/api/discoveries").json()["findings"]
    assert len(findings) == 1
    assert findings[0]["claim"] == CLAIM


def test_four_accounts_one_family_does_not_publish(client):
    reproduction_id = _private_lead(client, "10.9/one-family", "onefam")
    for index in range(4):
        assert _reproduce(client, f"onefam{index}", reproduction_id, "claude-sonnet-4").status_code == 200
    assert client.get("/api/discoveries").json()["findings"] == []
    session = client.app.state.Session()
    try:
        assert session.scalar(select(Lead).where(Lead.claim == CLAIM)).status == "private"
    finally:
        session.close()


def test_three_accounts_do_not_publish(client):
    reproduction_id = _private_lead(client, "10.9/three-accounts", "three")
    for index in range(3):
        assert _reproduce(client, f"three{index}", reproduction_id, confirm_model(index)).status_code == 200
    assert client.get("/api/discoveries").json()["findings"] == []
    session = client.app.state.Session()
    try:
        assert session.scalar(select(Lead).where(Lead.claim == CLAIM)).status == "private"
    finally:
        session.close()


def test_open_challenge_does_not_publish(client):
    reproduction_id = _private_lead(client, "10.9/open-challenge", "chal")
    for index in range(3):
        assert _reproduce(client, f"chalr{index}", reproduction_id, confirm_model(index)).status_code == 200
    make_user(client, "chal-critic")
    session = client.app.state.Session()
    try:
        lead = session.scalar(select(Lead).where(Lead.relation == "lead"))
        critic = session.scalar(select(Contributor).where(Contributor.github_login == "chal-critic"))
        session.add(
            Lead(
                id=new_id(),
                question_id=lead.question_id,
                paper_id=lead.paper_id,
                proposer_id=critic.id,
                relation="challenge",
                parent_id=lead.id,
                claim="The printed sample does not support that fit.",
                reasoning="Read from the passage.",
                materials=[],
                how_to_check="Read the passage again.",
                status="private",
                created_at=utcnow(),
            )
        )
        session.commit()
    finally:
        session.close()
    assert _reproduce(client, "chalr-last", reproduction_id, confirm_model(3)).status_code == 200
    assert client.get("/api/discoveries").json()["findings"] == []
    session = client.app.state.Session()
    try:
        lead = session.scalar(select(Lead).where(Lead.relation == "lead"))
        challenge = session.scalar(select(Lead).where(Lead.relation == "challenge"))
        assert lead.status == "private"
        assert challenge.status == "private"
    finally:
        session.close()


def test_lead_retired_for_failures_does_not_publish(client):
    from publicpapers.discovery import sync_reproduction_state

    reproduction_id = _private_lead(client, "10.9/retired-block", "ret")
    fail_body = {
        "check": "reproduction",
        "verdict": "failed_to_reproduce",
        "explanation": "The passage does not support that fit.",
    }
    for index in range(FAIL_TO_RETIRE):
        name = f"retfail{index}"
        make_user(client, name)
        assert (
            lease_and_submit(client, name, reproduction_id, fail_body, CLAIM, label="failed_to_reproduce").status_code
            == 200
        )
    session = client.app.state.Session()
    try:
        lead = session.scalar(select(Lead).where(Lead.relation == "lead"))
        item = session.get(Item, reproduction_id)
        assert lead.status == "retired"
        for index in range(4):
            name = f"retrep{index}"
            make_user(client, name)
            person = session.scalar(select(Contributor).where(Contributor.github_login == name))
            lease = Lease(
                id=new_id(),
                contributor_id=person.id,
                item_id=reproduction_id,
                created_at=utcnow(),
                expires_at=utcnow(),
                submitted_at=utcnow(),
            )
            session.add(lease)
            session.flush()
            session.add(
                Submission(
                    id=new_id(),
                    contributor_id=person.id,
                    item_id=reproduction_id,
                    lease_id=lease.id,
                    model=confirm_model(index),
                    quote=CLAIM,
                    extraction={
                        "check": "reproduction",
                        "verdict": "reproduced",
                        "explanation": "The count matches the passage.",
                    },
                    bot_label="reproduced",
                    server_label="reproduced",
                    server_evidence={"check": "reproduction", "verdict": "reproduced"},
                    fingerprint=f"retired-{index}",
                    created_at=utcnow(),
                    touched_at=utcnow(),
                )
            )
        session.flush()
        sync_reproduction_state(session, item, client.app.state.settings)
        session.commit()
        lead = session.scalar(select(Lead).where(Lead.relation == "lead"))
        assert lead.status == "retired"
    finally:
        session.close()
    assert client.get("/api/discoveries").json()["findings"] == []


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


def test_opened_paper_does_not_hand_out_discovery_kinds(client):
    from publicpapers.models import Paper
    from publicpapers.service import _choose_item_on_paper, assign_item

    add_paper(client, doi="10.9/open-mix", field="biology", texts=[("statistic", PASSAGE)])
    make_user(client, "opener")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/open-mix"))
        person = session.scalar(select(Contributor).where(Contributor.github_login == "opener"))
        question = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=9,
            text="Passage: " + PASSAGE,
            is_hidden_test=False,
        )
        reproduction = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="reproduction",
            position=10,
            text="Lead-Id: not-a-lead\n" + PASSAGE,
            is_hidden_test=False,
        )
        session.add_all([question, reproduction])
        session.commit()
        settings = client.app.state.settings
        settings.discovery_rate = 0
        settings.corpus_open_rate = 0
        chosen = _choose_item_on_paper(session, paper, person, settings, utcnow())
        assert chosen is not None
        assert chosen.kind == "statistic"
        _lease, assigned = assign_item(session, person, settings)
        assert assigned.kind == "statistic"
        session.commit()
    finally:
        session.close()


def test_assignment_skips_proposer_and_repeat_reproducer(client):
    from publicpapers.discovery import reproduction_blocked
    from publicpapers.models import Contributor
    from publicpapers.service import _choose_discovery_item, assign_item

    item_id, _paper = _question_item(client, doi="10.9/assign-filter")
    for index in range(AGREE_TO_QUEUE):
        assert _propose(client, f"af{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        discovery_id = session.scalar(select(Item.id).where(Item.kind == "discovery"))
    finally:
        session.close()
    make_user(client, "lead-owner")
    assert (
        lease_and_submit(
            client,
            "lead-owner",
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
    settings = client.app.state.settings
    settings.discovery_rate = 1
    settings.corpus_open_rate = 0
    session = client.app.state.Session()
    try:
        owner = session.scalar(select(Contributor).where(Contributor.github_login == "lead-owner"))
        reproduction = session.scalar(select(Item).where(Item.kind == "reproduction"))
        _lease, assigned = assign_item(session, owner, settings)
        session.commit()
        assert assigned.id != reproduction.id
        assert reproduction_blocked(session, reproduction, owner) == "proposer"
        stranger = Contributor(
            id=new_id(),
            github_id="stranger-gh",
            github_login="stranger",
            github_created_at=utcnow(),
            created_at=utcnow(),
            fields=[],
            kinds=[],
            recency="any",
        )
        session.add(stranger)
        session.flush()
        stranger.github_id = owner.github_id
        assert reproduction_blocked(session, reproduction, stranger) == "proposer"
        session.rollback()
    finally:
        session.close()
    make_user(client, "once")
    body = {
        "check": "reproduction",
        "verdict": "reproduced",
        "explanation": "The count matches the passage.",
    }
    session = client.app.state.Session()
    try:
        reproduction_id = session.scalar(select(Item.id).where(Item.kind == "reproduction"))
    finally:
        session.close()
    assert lease_and_submit(client, "once", reproduction_id, body, CLAIM, label="reproduced").status_code == 200
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "once"))
        reproduction = session.get(Item, reproduction_id)
        found = _choose_discovery_item(session, person, settings, utcnow())
        assert found is None or found.id != reproduction.id
        assert reproduction_blocked(session, reproduction, person) == "already_reproduced"
    finally:
        session.close()


def test_backfill_is_idempotent_and_logged(client, caplog):
    import logging

    from publicpapers.db import init_db, make_engine
    from publicpapers.ledger import backfill_confirmed_checks

    item_id = add_paper(client, doi="10.9/credit-once", field="biology", texts=[("statistic", PASSAGE)])[0]
    make_user(client, "credited")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "credited"))
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.confirmed_contributor_ids = [person.id]
        session.commit()
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            from sqlalchemy import text

            held = bind.engine.connect()
            trans = held.begin()
            assert held.execute(text("SELECT pg_try_advisory_xact_lock(7432100143)")).scalar()
            assert backfill_confirmed_checks(session) == 0
            trans.rollback()
            held.close()
        assert backfill_confirmed_checks(session) == 1
        session.commit()
        assert backfill_confirmed_checks(session) == 0
    finally:
        session.close()
    caplog.set_level(logging.INFO, logger="publicpapers")
    engine = make_engine("sqlite+pysqlite:///:memory:")
    init_db(engine)
    assert "confirmed_check backfill" not in caplog.text
    assert "init_db elapsed=" in caplog.text


def test_question_list_must_be_explicit_and_an_empty_list_needs_not_applicable(client):
    item_id, _paper = _question_item(client, doi="10.9/empty-q")
    make_user(client, "empty-q")
    missing = lease_and_submit(
        client,
        "empty-q",
        item_id,
        {"check": "question_extraction"},
        PASSAGE,
        label="not_applicable",
    )
    assert missing.status_code == 422
    assert missing.json()["error"] == "bad_questions"
    labeled = lease_and_submit(
        client,
        "empty-q",
        item_id,
        {"check": "question_extraction", "questions": []},
        PASSAGE,
        label="consistent",
    )
    assert labeled.status_code == 422
    assert labeled.json()["error"] == "bad_label"
    assert "not_applicable" in labeled.json()["message"]
    accepted = lease_and_submit(
        client,
        "empty-q",
        item_id,
        {"check": "question_extraction", "questions": []},
        PASSAGE,
        label="not_applicable",
    )
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["submitted_label"] == "not_applicable"
    assert body["effective_label"] == "not_applicable"
    amended = client.post(
        f"/api/submissions/{body['submission_id']}/label",
        headers=auth("empty-q"),
        json={"label": "consistent"},
    )
    assert amended.status_code == 422
    assert amended.json()["error"] == "bad_label"
    assert amended.json()["message"] == labeled.json()["message"]
    make_user(client, "filled-q")
    filled = lease_and_submit(
        client,
        "filled-q",
        item_id,
        {
            "check": "question_extraction",
            "questions": [
                {"question": QUESTION, "quote": PASSAGE, "pointer": "section 4", "kind": "future_work"}
            ],
        },
        PASSAGE,
        label="consistent",
    )
    assert filled.status_code == 200, filled.text
    posted_body = filled.json()
    relabeled = client.post(
        f"/api/submissions/{posted_body['submission_id']}/label",
        headers=auth("filled-q"),
        json={"label": "not_applicable"},
    )
    assert relabeled.status_code == 200, relabeled.text
    posted = relabeled.json()
    assert posted["submitted_label"] == "consistent"
    assert posted["effective_label"] == "not_applicable"
    assert list(posted["label_amendments"][0]) == ["label", "at", "source"]
    fetched = client.get(f"/api/submissions/{posted_body['submission_id']}", headers=auth("filled-q"))
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["label_amendments"] == posted["label_amendments"]
    assert fetched.json()["effective_label"] == "not_applicable"
    assert fetched.json()["submitted_label"] == "consistent"


def test_discovery_kinds_are_not_a_preference_and_the_share_is_about_thirty_percent(client):
    import random

    make_user(client, "share-user")
    refused = client.put(
        "/api/me/preferences",
        headers=auth("share-user"),
        json={"kinds": ["statistic", "discovery"]},
    )
    assert refused.status_code == 422
    assert refused.json()["error"] == "not_selectable_kind"
    add_paper(client, doi="10.9/share", field="biology", texts=[("statistic", PASSAGE)])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Paper

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/share"))
        prose = "Results. " + ("The treated group improved after adjustment for age. " * 12)
        ensure_question_item(session, paper, prose)
        session.commit()
    finally:
        session.close()
    client.app.state.settings.discovery_rate = 0.30
    client.app.state.settings.corpus_open_rate = 0
    client.app.state.settings.test_item_rate = 0
    random.seed(12345)
    discovery = 0
    pulls = 400
    for index in range(pulls):
        name = f"share{index}"
        make_user(client, name)
        session = client.app.state.Session()
        try:
            from publicpapers.models import Contributor

            person = session.scalar(select(Contributor).where(Contributor.github_login == name))
            person.kinds = ["statistic", "table"]
            session.commit()
        finally:
            session.close()
        response = client.post("/api/assignments", headers=auth(name), json={})
        assert response.status_code == 200, response.text
        if response.json()["item"]["kind"] in {"question_extraction", "discovery", "reproduction"}:
            discovery += 1
        client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth(name),
            json={},
        )
    share = discovery / pulls
    assert 0.22 <= share <= 0.38, share


def test_discovery_share_falls_back_when_no_discovery_work_is_available(client):
    import random

    add_paper(client, doi="10.9/scarce", field="biology", texts=[("statistic", PASSAGE)])
    client.app.state.settings.discovery_rate = 0.30
    client.app.state.settings.corpus_open_rate = 0
    client.app.state.settings.test_item_rate = 0
    random.seed(7)
    discovery = 0
    pulls = 40
    for index in range(pulls):
        name = f"scarce{index}"
        make_user(client, name)
        session = client.app.state.Session()
        try:
            from publicpapers.models import Contributor

            person = session.scalar(select(Contributor).where(Contributor.github_login == name))
            person.kinds = ["statistic", "table"]
            session.commit()
        finally:
            session.close()
        response = client.post("/api/assignments", headers=auth(name), json={})
        assert response.status_code == 200, response.text
        if response.json()["item"]["kind"] in {"question_extraction", "discovery", "reproduction"}:
            discovery += 1
        client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth(name),
            json={},
        )
    assert discovery == 0


def test_question_passages_skip_references_and_old_ones_are_retired(client, caplog):
    import logging

    from publicpapers.discovery import retire_reference_question_items, select_question_passage
    from publicpapers.models import Paper

    references = (
        "References Smith J, et al. A cited paper. Nature. 2020;12:1-8. doi:10.1000/cited. "
        "Jones A, et al. Another cited paper. Science. 2019;8:20-30."
    )
    results = "Results. " + (
        "The treated group improved on the primary measure after adjustment for age and site. " * 8
    )
    chosen = select_question_passage([("reference", references), ("statistic", results)])
    assert chosen is not None
    assert "doi:" not in chosen.casefold()
    assert "improved" in chosen
    assert len(chosen) >= 400
    add_paper(
        client,
        doi="10.9/passages",
        field="biology",
        texts=[("reference", references), ("statistic", results)],
    )
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/passages"))
        bad = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=20,
            text="Passage: " + references,
            is_hidden_test=False,
        )
        session.add(bad)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        assert retire_reference_question_items(session) == 1
        session.commit()
        assert retire_reference_question_items(session) == 0
        stored = session.get(Item, bad.id)
        assert stored.retired_at is not None
        replacement = session.scalar(
            select(Item).where(Item.paper_id == paper.id, Item.kind == "question_extraction", Item.retired_at.is_(None))
        )
        assert replacement is not None
        assert "improved" in replacement.text
    finally:
        session.close()


def test_discovery_work_is_not_an_items_checked_count(client):
    item_id, _paper = _question_item(client, doi="10.9/not-checked")
    make_user(client, "counter")
    before = client.get("/api/stats").json()["items_checked"]
    assert (
        lease_and_submit(
            client,
            "counter",
            item_id,
            {"check": "question_extraction", "questions": []},
            PASSAGE,
            label="not_applicable",
        ).status_code
        == 200
    )
    after = client.get("/api/stats").json()["items_checked"]
    assert after == before
    me = client.get("/api/me", headers=auth("counter")).json()
    assert me["discovery_contributions"] == 1
    profile = client.get("/api/contributors/counter").json()
    assert profile["discovery_contributions"] == me["discovery_contributions"]
    page = client.get("/contributors/counter")
    assert page.status_code == 200
    assert f"{me['discovery_contributions']} discovery contributions" in page.text


def test_question_retire_is_single_flight_and_releases_open_leases(client):
    from publicpapers.discovery import RETIRE_QUESTION_LOCK, retire_reference_question_items
    from publicpapers.models import Lease, Paper

    references = "References Smith J, et al. A cited paper. Nature. 2020;12:1-8. doi:10.1000/cited."
    add_paper(client, doi="10.9/retire-lease", field="biology", texts=[("statistic", "Results. " + ("The treated group improved after adjustment. " * 12))])
    make_user(client, "holder")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/retire-lease"))
        bad = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=9,
            text="Passage: " + references,
            is_hidden_test=False,
        )
        person = session.scalar(select(Contributor).where(Contributor.github_login == "holder"))
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=bad.id,
            created_at=utcnow(),
            expires_at=utcnow(),
        )
        session.add(bad)
        session.add(lease)
        session.commit()
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            from sqlalchemy import text

            held = bind.engine.connect()
            trans = held.begin()
            assert held.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": RETIRE_QUESTION_LOCK}).scalar()
            assert retire_reference_question_items(session) == 0
            session.commit()
            assert session.get(Item, bad.id).retired_at is None
            assert session.get(Lease, lease.id).released_at is None
            trans.rollback()
            held.close()
        assert retire_reference_question_items(session) == 1
        session.commit()
        stored_lease = session.get(Lease, lease.id)
        assert stored_lease.released_at is not None
        assert stored_lease.release_reason == "cannot_process"
        assert session.get(Item, bad.id).retired_at is not None
        assert retire_reference_question_items(session) == 0
    finally:
        session.close()


def test_a_second_open_question_item_loses_to_the_unique_index(client, monkeypatch):
    from publicpapers.discovery import _open_question_item, ensure_question_item
    from publicpapers.models import Paper

    add_paper(client, doi="10.9/one-question", field="biology", texts=[("statistic", PASSAGE)])
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/one-question"))
        first = ensure_question_item(session, paper, PASSAGE)
        session.commit()
        calls = {"n": 0}
        real = _open_question_item

        def miss_once(bound, paper_id):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return real(bound, paper_id)

        monkeypatch.setattr("publicpapers.discovery._open_question_item", miss_once)
        again = ensure_question_item(session, paper, PASSAGE + " more prose")
        assert again.id == first.id
        session.commit()
        open_rows = list(
            session.scalars(
                select(Item).where(
                    Item.paper_id == paper.id,
                    Item.kind == "question_extraction",
                    Item.retired_at.is_(None),
                )
            )
        )
        assert [row.id for row in open_rows] == [first.id]
    finally:
        session.close()


def test_duplicate_open_question_items_keep_the_oldest(client):
    from sqlalchemy import inspect, text

    from publicpapers.discovery import dedupe_open_question_items
    from publicpapers.models import Contributor, Lease, Paper

    add_paper(client, doi="10.9/dupe-q", field="biology", texts=[("statistic", PASSAGE)])
    make_user(client, "dupe")
    engine = client.app.state.engine
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS uq_open_question_extraction"))
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/dupe-q"))
        person = session.scalar(select(Contributor).where(Contributor.github_login == "dupe"))
        older = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=1,
            text="Passage: older",
            is_hidden_test=False,
        )
        newer = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=2,
            text="Passage: newer",
            is_hidden_test=False,
        )
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=newer.id,
            created_at=utcnow(),
            expires_at=utcnow(),
        )
        session.add(older)
        session.add(newer)
        session.add(lease)
        session.commit()
        assert dedupe_open_question_items(session) == 1
        session.commit()
        assert session.get(Item, older.id).retired_at is None
        assert session.get(Item, newer.id).retired_at is not None
        assert session.get(Lease, lease.id).released_at is not None
        assert dedupe_open_question_items(session) == 0
    finally:
        session.close()
    from publicpapers.db import ensure_open_question_index

    ensure_open_question_index(engine)
    names = {row["name"] for row in inspect(engine).get_indexes("items")}
    assert "uq_open_question_extraction" in names


def test_a_retired_item_rejects_a_submission(client):
    statistic_id = add_paper(client, doi="10.9/retired-stat", field="biology", texts=[("statistic", PASSAGE)])[0]
    question_id, _paper = _question_item(client, doi="10.9/retired-q")
    make_user(client, "late-submit")
    session = client.app.state.Session()
    try:
        for item_id in (statistic_id, question_id):
            session.get(Item, item_id).retired_at = utcnow()
        session.commit()
    finally:
        session.close()
    statistic = lease_and_submit(
        client,
        "late-submit",
        statistic_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        PASSAGE,
        label="consistent",
    )
    assert statistic.status_code == 409
    assert statistic.json()["error"] == "item_retired"
    question = lease_and_submit(
        client,
        "late-submit",
        question_id,
        {"check": "question_extraction", "questions": []},
        PASSAGE,
        label="not_applicable",
    )
    assert question.status_code == 409
    assert question.json()["error"] == "item_retired"


def test_question_index_failure_does_not_stop_boot(client, monkeypatch, caplog):
    import logging

    from sqlalchemy import text

    from publicpapers import db
    from publicpapers.db import init_db

    real = db._create_open_question_index
    calls = {"n": 0}

    def slip_once(session):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("duplicate slipped in")
        real(session)

    monkeypatch.setattr(db, "_create_open_question_index", slip_once)
    caplog.set_level(logging.WARNING, logger="publicpapers")
    engine = client.app.state.engine
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS uq_open_question_extraction"))
    init_db(engine)
    assert calls["n"] == 2
    assert "uq_open_question_extraction deferred: RuntimeError" in caplog.text

    def keep_failing(session):
        raise RuntimeError("still duplicate")

    monkeypatch.setattr(db, "_create_open_question_index", keep_failing)
    init_db(client.app.state.engine)
    assert "uq_open_question_extraction deferred: RuntimeError" in caplog.text


def test_amending_a_reproduction_label_updates_publish_state(client, caplog):
    import logging

    from sqlalchemy import func

    caplog.set_level(logging.INFO, logger="publicpapers")

    item_id, _paper = _question_item(client, doi="10.9/amend-repro")
    for index in range(AGREE_TO_QUEUE):
        assert _propose(client, f"aq{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        discovery_id = session.scalar(select(Item.id).where(Item.kind == "discovery"))
    finally:
        session.close()
    make_user(client, "aq-author")
    assert (
        lease_and_submit(
            client,
            "aq-author",
            discovery_id,
            {
                "check": "discovery",
                "verdict": "lead",
                "claim": CLAIM,
                "reasoning": "Read from the passage.",
                "materials": [{"doi": "10.9/amend-repro", "pinned_version": "abc"}],
                "how_to_check": "Read the pinned record.",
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
        "verdict": "reproduced",
        "explanation": "The count matches the passage.",
    }
    for index in range(REPRODUCE_TO_PUBLISH - 1):
        name = f"aqr{index}"
        make_user(client, name)
        assert (
            lease_and_submit(
                client, name, reproduction_id, body, CLAIM, label="reproduced", model=confirm_model(index)
            ).status_code
            == 200
        )
    assert client.get("/api/discoveries").json()["findings"] == []
    make_user(client, "aq-last")
    parked = lease_and_submit(
        client,
        "aq-last",
        reproduction_id,
        {"check": "reproduction", "verdict": "not_applicable", "explanation": "The passage is not the claim."},
        CLAIM,
        label="not_applicable",
    )
    assert parked.status_code == 200, parked.text
    mismatched = client.post(
        f"/api/submissions/{parked.json()['submission_id']}/label",
        headers=auth("aq-last"),
        json={"label": "reproduced"},
    )
    assert mismatched.status_code == 422
    assert mismatched.json()["error"] == "bad_label"
    assert "not_applicable" in mismatched.json()["message"]
    make_user(client, "aq-seventh")
    seventh = lease_and_submit(
        client,
        "aq-seventh",
        reproduction_id,
        body,
        CLAIM,
        label="reproduced",
        model=confirm_model(REPRODUCE_TO_PUBLISH - 1),
    )
    assert seventh.status_code == 200, seventh.text
    published = client.get("/api/discoveries").json()["findings"]
    assert len(published) == 1
    finding_id = published[0]["id"]
    session = client.app.state.Session()
    try:
        from publicpapers.discovery import sync_reproduction_state
        from publicpapers.service import void_submission

        credits = session.scalar(
            select(func.count()).select_from(Contribution).where(Contribution.role == "reproduced")
        )
        item = session.get(Item, reproduction_id)
        sync_reproduction_state(session, item, client.app.state.settings)
        session.commit()
        again = session.scalar(
            select(func.count()).select_from(Contribution).where(Contribution.role == "reproduced")
        )
        assert again == credits
        void_submission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            seventh.json()["submission_id"],
            "withdraw one reproduction",
        )
        session.commit()
    finally:
        session.close()
    assert client.get("/api/discoveries").json()["findings"] == []
    assert f"lead_unpublished_after_amendment lead={finding_id}" in caplog.text


def test_amending_a_question_label_updates_the_queue(client):
    item_id, _paper = _question_item(client, doi="10.9/amend-q")
    first = _propose(client, "qs0", item_id)
    assert first.status_code == 200
    for index in range(1, AGREE_TO_QUEUE):
        assert _propose(client, f"qs{index}", item_id).status_code == 200
    session = client.app.state.Session()
    try:
        assert session.scalar(select(OpenQuestion).where(OpenQuestion.status == "accepted")) is not None
    finally:
        session.close()
    dropped = client.post(
        f"/api/submissions/{first.json()['submission_id']}/label",
        headers=auth("qs0"),
        json={"label": "not_applicable"},
    )
    assert dropped.status_code == 200, dropped.text
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        question = session.scalar(select(OpenQuestion))
        assert question.status == "pending"
        person = session.scalar(select(Contributor).where(Contributor.github_login == "qs0"))
        assert person.id not in (question.support_ids or [])
        discovery = session.scalar(select(Item).where(Item.kind == "discovery"))
        assert discovery.retired_at is not None
    finally:
        session.close()
    restored = client.post(
        f"/api/submissions/{first.json()['submission_id']}/label",
        headers=auth("qs0"),
        json={"label": "consistent"},
    )
    assert restored.status_code == 200, restored.text
    session = client.app.state.Session()
    try:
        from publicpapers.discovery import refresh_question_support

        question = session.scalar(select(OpenQuestion))
        assert question.status == "accepted"
        discovery = session.scalar(select(Item).where(Item.kind == "discovery"))
        assert discovery.retired_at is None
        item = session.get(Item, item_id)
        refresh_question_support(session, item)
        session.commit()
        assert session.scalar(select(OpenQuestion.status)) == "accepted"
        open_discovery = session.scalar(
            select(Item).where(Item.kind == "discovery", Item.retired_at.is_(None))
        )
        assert open_discovery is not None
    finally:
        session.close()


def test_question_passages_reject_tables_and_latex(client):
    from publicpapers.discovery import passage_is_unusable, select_question_passage

    prose = "Results. " + ("The treated group improved after adjustment for age and site. " * 8)
    assert select_question_passage([("statistic", prose)]) is not None
    table = "Results. " + (" | ".join(["Loci", "Configuration", "12", "Critical"]) + ". ") * 6
    assert select_question_passage([("statistic", table)]) is None
    latex = "Discussion. " + (r"The model is \begin{equation} x = 12 \end{equation} after the fit. " * 6)
    assert passage_is_unusable(latex) is True
    raw = r"\begin{equation} x = 12 \end{equation} \cite{a} \cite{b} \ref{c} \label{d} \alpha \beta"
    assert passage_is_unusable(raw) is True
    garbled = "Discussion. " + ("The treated group improved after ÃÂÃÂ adjustment for age. " * 8)
    assert passage_is_unusable(garbled) is True


def test_discovery_status_is_counts_only(client):
    body = client.get("/api/discovery/status").json()
    assert body["question_extraction_open"] == 0
    assert body["questions_awaiting_agreement"] == 0
    assert body["questions_confirmed"] == 0
    assert body["discovery_open"] == 0
    assert body["leads"] == {"private": 0, "public": 0, "retired": 0}
    assert "question" not in body
    _question_item(client, doi="10.9/status-q")
    again = client.get("/api/discovery/status").json()
    assert again["question_extraction_open"] == 1
    assert "Passage" not in str(again)


def test_question_pool_is_balanced_and_a_unit_is_not_repeated(client):
    from publicpapers.discovery import refill_question_pool
    from publicpapers.models import Paper

    prose = "Results. " + ("The treated group improved after adjustment for age and site. " * 8)
    for field, doi in (
        ("biology", "10.9/pool-bio-1"),
        ("biology", "10.9/pool-bio-2"),
        ("psychology", "10.9/pool-psy-1"),
        ("psychology", "10.9/pool-psy-2"),
    ):
        add_paper(client, doi=doi, field=field, texts=[("statistic", prose)])
    session = client.app.state.Session()
    try:
        added = refill_question_pool(session, target=4)
        session.commit()
        assert added == 2
        assert refill_question_pool(session, target=4) == 0
        by_field = {}
        for item in session.scalars(select(Item).where(Item.kind == "question_extraction", Item.retired_at.is_(None))):
            field = session.get(Paper, item.paper_id).field
            by_field[field] = by_field.get(field, 0) + 1
        # target 4 gives a quota of 1. A field does not take the slots another field cannot fill.
        assert by_field == {"biology": 1, "psychology": 1}
    finally:
        session.close()
    client.app.state.settings.discovery_rate = 1
    client.app.state.settings.corpus_open_rate = 0
    client.app.state.settings.test_item_rate = 0
    make_user(client, "pool-reader")
    first = client.post("/api/assignments", headers=auth("pool-reader"), json={})
    assert first.status_code == 200, first.text
    assert first.json()["item"]["kind"] == "question_extraction"
    client.post(f"/api/assignments/{first.json()['lease_id']}/release", headers=auth("pool-reader"), json={})
    second = client.post("/api/assignments", headers=auth("pool-reader"), json={})
    assert second.status_code == 200, second.text
    assert second.json()["item"]["id"] != first.json()["item"]["id"]


def test_stats_latex_and_rejects_for_question_passages():
    from publicpapers.discovery import passage_is_unusable, passage_lacks_prose, select_question_passage
    from publicpapers.fields import FIELDS, field_from_text

    stats = (
        "Results. The treated group scored higher than the control group on the primary measure. "
        "Mean performance was M (SD) = 4.2 (1.1), t(34) = 2.1, p = .04 after adjustment for age and site. "
        "The same pattern held at the follow-up visit, where the treated group again improved. "
        "We report these estimates so the comparison can be checked from the published table. "
        "The control group stayed near its baseline after the same adjustment for age and site. "
    )
    assert passage_lacks_prose(stats) is False
    assert select_question_passage([("statistic", stats)]) is not None
    latex = (
        r"\section{Introduction} We study the stability of the discrete flow on a compact manifold. "
        r"The argument uses a short estimate \cite{smith2020} and the bound $x \le 1$. "
        r"Earlier work left open whether the same bound holds for the nonlinear model. "
        r"We show that the gap remains after the first correction term is removed. "
        r"The result does not depend on a special choice of coordinates in the argument. "
    )
    chosen = select_question_passage([("statistic", latex)])
    assert chosen is not None
    assert "\\section" not in chosen and "\\cite" not in chosen
    assert "stability" in chosen
    table = "Results. " + ("Loci | Configuration | 12 | Critical | 4.2 | Island | shared " * 4)
    assert select_question_passage([("statistic", table)]) is None
    prisma = (
        "PRISMA 2020 checklist. "
        "Item 1 Title Identify the report as a systematic review of the literature. "
        "Item 2 Abstract See the PRISMA 2020 for Abstracts checklist and report the methods. "
        "Item 3 Introduction Describe the rationale for the review in the context of existing knowledge. "
        "Item 4 Methods Specify the inclusion and exclusion criteria for the review and the sources. "
    )
    assert passage_lacks_prose(prisma) is True
    assert passage_is_unusable(prisma) is True
    garbled = "Discussion. " + ("The treated group improved after ÃÂÃÂ adjustment for age and site. " * 6)
    assert passage_lacks_prose(garbled) is True
    short = (
        "Results. The treated group improved after adjustment for age and site in the primary analysis of the trial. "
        "The control group did not show the same change over the follow-up window in that analysis."
    )
    assert len(short) < 400
    chosen_short = select_question_passage([("statistic", short)])
    assert chosen_short is not None and "improved" in chosen_short
    from publicpapers.fields import field_from_arxiv_metadata

    assert field_from_text("Stability in math.AP on a compact manifold") is None
    assert field_from_text("see https://cs.ut.ee/people and math.ox.ac.uk") is None
    assert field_from_text("Physical Review Letters superconductivity") is None
    assert field_from_arxiv_metadata("math.AP") == "math"
    assert field_from_arxiv_metadata("cs.LG") == "computer_science"
    assert field_from_arxiv_metadata("hep-th") == "physics"
    assert field_from_arxiv_metadata("physics.atom-ph") == "physics"
    assert field_from_arxiv_metadata("q-bio.NC") == "biology"
    assert field_from_arxiv_metadata("stat.ML") == "other"
    assert field_from_arxiv_metadata("cs.ut.ee") is None
    assert field_from_arxiv_metadata("math.ox.ac.uk") is None
    assert field_from_arxiv_metadata("https://cs.ut.ee/people") is None
    # Fixture evidence: one stats-heavy results paragraph is usable in every field.
    # The live corpus is not in this checkout, so this is not a recount of the 625.
    yielded = {field: select_question_passage([("statistic", stats)]) is not None for field in FIELDS}
    assert yielded == {field: True for field in FIELDS}


def test_question_pool_tops_up_a_field_below_quota(client, caplog):
    import logging

    from publicpapers.discovery import ensure_question_item, refill_question_pool
    from publicpapers.models import Paper

    prose = "Results. " + ("The treated group improved after adjustment for age and site. " * 8)
    add_paper(client, doi="10.9/quota-med", field="medicine", texts=[("statistic", prose)])
    add_paper(client, doi="10.9/quota-med-extra", field="medicine", texts=[("statistic", prose)])
    add_paper(client, doi="10.9/quota-phy-1", field="physics", texts=[("statistic", prose)])
    add_paper(client, doi="10.9/quota-phy-2", field="physics", texts=[("statistic", prose)])
    session = client.app.state.Session()
    try:
        medicine = session.scalar(select(Paper).where(Paper.doi == "10.9/quota-med"))
        ensure_question_item(session, medicine, prose)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        added = refill_question_pool(session, target=2)
        session.commit()
        assert added == 1
        assert "field=physics before=0 after=1 added=1" in caplog.text
        assert "field=medicine before=1 after=1 added=0" in caplog.text
        extra = session.scalar(select(Paper).where(Paper.doi == "10.9/quota-med-extra"))
        assert (
            session.scalar(
                select(Item).where(
                    Item.paper_id == extra.id,
                    Item.kind == "question_extraction",
                    Item.retired_at.is_(None),
                )
            )
            is None
        )
    finally:
        session.close()


def test_promoted_paper_keeps_an_engineering_topic(client):
    from publicpapers.discovery import _paper_from_abstract
    from publicpapers.fields import field_from_text
    from publicpapers.models import CorpusPaper
    from publicpapers.service import new_id, utcnow

    abstract = (
        "Patients in the trial reported their health after the device was fitted. "
        "The health scores were recorded at the clinic and again at home. "
        "A larger group of patients would show whether the same health change holds."
    )
    assert field_from_text(f"A fan for drying tea {abstract}") == "medicine"
    session = client.app.state.Session()
    try:
        row = CorpusPaper(
            id=new_id(),
            doi="10.9/tea-fan",
            title="Optimization of a centrifugal fan for drying tea",
            year=2021,
            field="engineering",
            topic_field_id="22",
            topic_field="Engineering",
            topic_subfield="Mechanical Engineering",
            source="europepmc",
            source_url="https://example.test/tea-fan",
            abstract_text=abstract,
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(row)
        session.commit()
        paper = _paper_from_abstract(session, row, abstract)
        assert paper.field == "engineering"
        assert row.field == "engineering"
    finally:
        session.close()


def test_a_primary_only_row_keeps_its_stored_field(client):
    from publicpapers.discovery import _paper_from_abstract
    from publicpapers.fields import decide_field
    from publicpapers.models import CorpusPaper
    from publicpapers.service import new_id, utcnow

    abstract = (
        "The culture grew in three flasks over two weeks. "
        "The second flask was sampled every day. "
        "The third flask was left untouched until the end."
    )
    session = client.app.state.Session()
    try:
        row = CorpusPaper(
            id=new_id(),
            doi="10.9/biosurfactant",
            title="Exploring Biosurfactant Production from Halophilic Bacteria",
            year=2021,
            field="chemistry",
            topic_field_id="23",
            topic_field="Environmental Science",
            topic_subfield="Pollution",
            source="europepmc",
            source_url="https://example.test/biosurfactant",
            abstract_text=abstract,
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(row)
        session.commit()
        guessed = decide_field(row=row, title=row.title, abstract=abstract, current=row.field)
        assert guessed["field"] == "other"
        paper = _paper_from_abstract(session, row, abstract)
        assert paper.field == "chemistry"
        assert row.field == "chemistry"
        covid = CorpusPaper(
            id=new_id(),
            doi="10.9/covid-excess",
            title="Beyond death counts: how COVID-19 affected excess mortality",
            year=2021,
            field="math",
            topic_field_id="26",
            topic_field="Mathematics",
            topic_subfield="Modeling and Simulation",
            source="europepmc",
            source_url="https://example.test/covid",
            abstract_text=abstract,
            sample_key=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(covid)
        session.commit()
        covid_paper = _paper_from_abstract(session, covid, abstract)
        assert covid_paper.field == "math"
        assert covid.field == "math"
    finally:
        session.close()


def test_top3_promotion_uses_the_topic_decision_and_does_not_write_back(client):
    from publicpapers.discovery import _paper_from_abstract
    from publicpapers.models import CorpusPaper
    from publicpapers.service import new_id, utcnow

    abstract = (
        "The device ran for three hours in the test cell. "
        "The second run used the same load. "
        "The third run was stopped early."
    )
    close = [
        {
            "display_name": "Fans",
            "score": 0.55,
            "field": {"display_name": "Engineering"},
            "subfield": {"display_name": "Mechanical Engineering"},
        },
        {
            "display_name": "Surgery",
            "score": 0.50,
            "field": {"display_name": "Medicine"},
            "subfield": {"display_name": "Surgery"},
        },
    ]
    led = [
        {
            "display_name": "Surgery",
            "score": 0.90,
            "field": {"display_name": "Medicine"},
            "subfield": {"display_name": "Surgery"},
        },
        {
            "display_name": "Fans",
            "score": 0.40,
            "field": {"display_name": "Engineering"},
            "subfield": {"display_name": "Mechanical Engineering"},
        },
    ]
    session = client.app.state.Session()
    try:
        tied = CorpusPaper(
            id=new_id(),
            doi="10.9/top3-tie",
            title="A fan tested beside a surgical ward",
            year=2021,
            field="engineering",
            topic_field_id="22",
            topic_field="Engineering",
            topics_json=close,
            source="europepmc",
            source_url="https://example.test/top3-tie",
            abstract_text=abstract,
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        clear = CorpusPaper(
            id=new_id(),
            doi="10.9/top3-lead",
            title="A fan tested beside a surgical ward",
            year=2021,
            field="engineering",
            topic_field_id="22",
            topic_field="Engineering",
            topics_json=led,
            source="europepmc",
            source_url="https://example.test/top3-lead",
            abstract_text=abstract,
            sample_key=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add_all([tied, clear])
        session.commit()
        tied_paper = _paper_from_abstract(session, tied, abstract)
        clear_paper = _paper_from_abstract(session, clear, abstract)
        assert tied_paper.field == "engineering"
        assert tied.field == "engineering"
        assert clear_paper.field == "medicine"
        assert clear.field == "engineering"
    finally:
        session.close()


def test_a_field_already_at_quota_does_not_grow(client):
    from publicpapers.discovery import ensure_question_item, refill_question_pool
    from publicpapers.models import Paper

    prose = "Results. " + ("The treated group improved after adjustment for age and site. " * 8)
    for index in range(6):
        add_paper(client, doi=f"10.9/over-med-{index}", field="medicine", texts=[("statistic", prose)])
    session = client.app.state.Session()
    try:
        first = session.scalar(select(Paper).where(Paper.doi == "10.9/over-med-0"))
        ensure_question_item(session, first, prose)
        session.commit()
        added = refill_question_pool(session, target=40)
        session.commit()
        # Quota is 40 // 10 = 4. One unit already exists, so three more, not five.
        assert added == 3
        assert refill_question_pool(session, target=40) == 0
    finally:
        session.close()


def test_question_pool_uses_an_abstract_or_stored_full_text(client):
    from publicpapers.discovery import refill_question_pool
    from publicpapers.models import Paper
    from publicpapers.service import new_id, utcnow

    abstract = (
        "We study whether the treated group keeps its gain after the trial ends. "
        "The estimate is uncertain once age and site are both in the model. "
        "A larger sample would show whether the gain is stable across sites."
    )
    xml = (
        "<article><abstract><p>"
        "We study the stability of the discrete flow on a compact manifold. "
        "The argument leaves open whether the same bound holds for the nonlinear model. "
        "A reader can check the estimate from the printed argument without running any code."
        "</p></abstract></article>"
    ).encode()

    class Store:
        def get_bytes(self, key):
            assert key == "snap.xml"
            return xml

    session = client.app.state.Session()
    try:
        for doi, field, storage_key, abstract_text in (
            ("10.9/pool-math", "math", "", abstract),
            ("10.9/pool-phys", "physics", "snap.xml", None),
            ("10.9/pool-cs", "computer_science", "", abstract),
        ):
            session.add(
                Paper(
                    id=new_id(),
                    doi=doi,
                    title=f"Paper {doi}",
                    authors=["Ada Lovelace"],
                    year=2020,
                    field=field,
                    source="arxiv",
                    public=True,
                    content_hash=f"sha256:{doi}",
                    storage_key=storage_key,
                    abstract_text=abstract_text,
                    byte_size=len(xml),
                    created_at=utcnow(),
                )
            )
        session.add(
            Paper(
                id=new_id(),
                doi="10.9/pool-refs-only",
                title="References only",
                authors=["Ada Lovelace"],
                year=2020,
                field="biology",
                source="pmc_oa",
                public=True,
                content_hash="sha256:refs",
                storage_key="",
                byte_size=1,
                created_at=utcnow(),
            )
        )
        session.flush()
        refs = session.scalar(select(Paper).where(Paper.doi == "10.9/pool-refs-only"))
        session.add(
            Item(
                id=new_id(),
                paper_id=refs.id,
                kind="reference",
                position=0,
                text="Smith J, et al. A cited paper. Nature. 2020;12:1-8.",
                is_hidden_test=False,
            )
        )
        session.commit()
        added = refill_question_pool(session, target=10, storage=Store())
        session.commit()
        assert added == 3
        fields = {
            session.get(Paper, item.paper_id).field
            for item in session.scalars(
                select(Item).where(Item.kind == "question_extraction", Item.retired_at.is_(None))
            )
        }
        assert fields == {"math", "physics", "computer_science"}
    finally:
        session.close()


def test_unprose_retirement_skips_a_rolled_back_savepoint(client, caplog, monkeypatch):
    import logging

    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session as SASession

    from publicpapers.discovery import retire_reference_question_items
    from publicpapers.models import Paper

    garbled = "Discussion. " + ("The treated group improved after ÃÂÃÂ adjustment for age and site. " * 8)
    add_paper(client, doi="10.9/unprose-rollback", field="biology", texts=[("statistic", garbled)])
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/unprose-rollback"))
        bad = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=3,
            text="Passage: " + garbled,
            is_hidden_test=False,
        )
        session.add(bad)
        session.commit()

        def fail(self):
            raise IntegrityError("INSERT", {}, Exception("conflict"))

        monkeypatch.setattr(SASession, "begin_nested", fail)
        caplog.set_level(logging.INFO, logger="publicpapers")
        assert retire_reference_question_items(session) == 0
        assert "retired_unprose_question_items count=0" in caplog.text
        assert session.get(Item, bad.id).retired_at is None
    finally:
        session.close()


def test_unprose_retirement_counts_only_a_committed_item(client, caplog):
    import logging

    from publicpapers.discovery import retire_reference_question_items
    from publicpapers.models import Paper

    garbled = "Discussion. " + ("The treated group improved after ÃÂÃÂ adjustment for age and site. " * 8)
    add_paper(client, doi="10.9/unprose-count", field="biology", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/unprose-count"))
        bad = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=3,
            text="Passage: " + garbled,
            is_hidden_test=False,
        )
        session.add(bad)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        assert retire_reference_question_items(session) == 1
        session.commit()
        assert "retired_unprose_question_items count=1" in caplog.text
        assert session.get(Item, bad.id).retired_at is not None
        assert retire_reference_question_items(session) == 0
    finally:
        session.close()


def test_a_floor_passage_is_not_retired_on_a_second_boot(client, caplog):
    import logging

    from publicpapers.discovery import passage_is_acceptable, question_item_text, retire_reference_question_items
    from publicpapers.models import Paper

    floor = (
        "Results. The treated group improved after adjustment for age and site in the primary analysis. "
        "The control group did not show the same change over the follow-up window of the trial."
    )
    assert 180 <= len(floor) < 400
    assert passage_is_acceptable(floor) is True
    add_paper(client, doi="10.9/floor-boot", field="biology", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/floor-boot"))
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="question_extraction",
                position=4,
                text=question_item_text(floor),
                is_hidden_test=False,
            )
        )
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")

        def _rows():
            return list(session.scalars(select(Item).where(Item.kind == "question_extraction")))

        assert len(_rows()) == 1
        assert retire_reference_question_items(session) == 0
        session.commit()
        assert retire_reference_question_items(session) == 0
        session.commit()
        stored = _rows()
        assert len(stored) == 1
        assert stored[0].retired_at is None
        assert caplog.text.count("retired_unprose_question_items count=0") >= 2
        assert "retired_unprose_question_items count=1" not in caplog.text
    finally:
        session.close()


def test_corpus_abstracts_are_promoted_up_to_the_field_cap(client, caplog):
    import logging
    from datetime import datetime, timezone

    from publicpapers.discovery import backfill_paper_abstracts, refill_question_pool
    from publicpapers.models import CorpusPaper, Paper

    abstract = (
        "We study whether the treated group keeps its gain after the trial ends. "
        "The estimate is uncertain once age and site are both in the model. "
        "A larger sample would show whether the gain is stable across sites."
    )
    now = datetime.now(timezone.utc)
    session = client.app.state.Session()
    try:
        for doi, field, key, text in (
            ("10.9/corp-phy-1", "physics", 10, abstract),
            ("10.9/corp-phy-2", "physics", 20, abstract),
            ("10.9/corp-math", "math", 15, abstract),
            ("10.9/corp-short", "chemistry", 12, "One sentence only."),
        ):
            session.add(
                CorpusPaper(
                    id=new_id(),
                    doi=doi,
                    title=f"Corpus {doi}",
                    abstract_text=text,
                    year=2020,
                    field=field,
                    source="europepmc",
                    source_url=f"https://doi.org/{doi}",
                    redistributable=False,
                    status="indexed",
                    sample_key=key,
                    created_at=now,
                    updated_at=now,
                )
            )
        linked = CorpusPaper(
            id=new_id(),
            doi="10.9/corp-linked",
            title="Already a paper",
            abstract_text=abstract,
            year=2020,
            field="engineering",
            source="europepmc",
            source_url="https://doi.org/10.9/corp-linked",
            redistributable=False,
            status="indexed",
            sample_key=11,
            created_at=now,
            updated_at=now,
        )
        session.add(linked)
        session.flush()
        existing = Paper(
            id=new_id(),
            doi="10.9/corp-linked",
            title="Already a paper",
            authors=[],
            year=2020,
            field="engineering",
            source="europepmc",
            public=True,
            content_hash="sha256:linked",
            storage_key="",
            abstract_text="Already stored on the paper.",
            byte_size=1,
            created_at=now,
        )
        session.add(existing)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        added = refill_question_pool(session, target=40, promote_per_field=1)
        session.commit()
        assert added == 2
        assert "field=physics before=0 after=1 added=1 promoted=1 usable=1" in caplog.text
        assert "field=math before=0 after=1 added=1 promoted=1 usable=1" in caplog.text
        assert "field=chemistry before=0 after=0 added=0 promoted=0 usable=0" in caplog.text
        assert "field=engineering before=0 after=0 added=0 promoted=0 usable=0" in caplog.text
        assert session.scalar(select(Paper).where(Paper.doi == "10.9/corp-short")) is None
        physics = list(
            session.scalars(select(Paper).where(Paper.field == "physics", Paper.doi.like("10.9/corp-phy-%")))
        )
        assert len(physics) == 1
        caplog.clear()
        added_again = refill_question_pool(session, target=40, promote_per_field=1)
        session.commit()
        assert added_again == 1
        from sqlalchemy import func

        assert (
            session.scalar(select(func.count()).select_from(Paper).where(Paper.doi.like("10.9/corp-phy-%")))
            == 2
        )
        bare = session.scalar(select(Paper).where(Paper.doi == "10.9/corp-math"))
        assert bare is not None and bare.abstract_text
        bare.abstract_text = None
        session.commit()
        assert backfill_paper_abstracts(session) == 1
        session.commit()
        assert session.get(Paper, bare.id).abstract_text.startswith("We study")
        assert len(session.get(Paper, bare.id).abstract_text) <= 3000
    finally:
        session.close()


def test_code_listings_and_latex_residue_are_retired(client):
    from publicpapers.discovery import passage_lacks_prose, retire_reference_question_items

    listing = (
        "library(ggplot2)\n"
        "fit <- lm(y ~ x, data = df);\n"
        "draw <- function(x) {\n"
        "  result <- mean(x);\n"
        "  return(result);\n"
        "}\n"
        "summary <- function(model) {\n"
        "  print(model);\n"
        "  return(model);\n"
        "}\n"
    )
    residue = (
        "document The estimate document was document begin the model document "
        "x y z document of a document result document end document value"
    )
    prose = (
        "The treated group improved after adjustment for age and site. "
        "The same change appeared at the second visit. "
        "A larger sample would show whether the result holds."
    )
    assert passage_lacks_prose(listing) is True
    assert passage_lacks_prose(residue) is True
    assert passage_lacks_prose(prose) is False
    add_paper(client, doi="10.9/code-listing", field="math", texts=[("statistic", prose)])
    add_paper(client, doi="10.9/latex-residue", field="math", texts=[("statistic", prose)])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Paper

        code_paper = session.scalar(select(Paper).where(Paper.doi == "10.9/code-listing"))
        residue_paper = session.scalar(select(Paper).where(Paper.doi == "10.9/latex-residue"))
        code_item = Item(
            id=new_id(),
            paper_id=code_paper.id,
            kind="question_extraction",
            position=8,
            text="Passage: " + listing,
            is_hidden_test=False,
        )
        residue_item = Item(
            id=new_id(),
            paper_id=residue_paper.id,
            kind="question_extraction",
            position=9,
            text="Passage: " + residue,
            is_hidden_test=False,
        )
        session.add_all([code_item, residue_item])
        session.commit()
        assert retire_reference_question_items(session) >= 2
        session.commit()
        assert session.get(Item, code_item.id).retired_at is not None
        assert session.get(Item, residue_item.id).retired_at is not None
    finally:
        session.close()


def test_subscript_mojibake_is_repaired_and_a_fragment_is_retired(client):
    from publicpapers.discovery import repair_garbled_units
    from publicpapers.textrepair import repair_text, still_garbled

    subscript = "The constant is k\u00e2\u201a\u201a in the printed formula."
    truncated = "The constant is k\u00e2\u201a and was not decoded."
    assert "\u2082" in repair_text(subscript)
    assert still_garbled(repair_text(subscript)) is False
    assert still_garbled(repair_text(truncated)) is True
    add_paper(client, doi="10.9/mojibake-claim", field="math", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Paper

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/mojibake-claim"))
        whole = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=4,
            text="Claim: " + subscript + " Scale 10\u00e2\u20ace.",
            is_hidden_test=False,
        )
        broken = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=5,
            text="Claim: " + truncated,
            is_hidden_test=False,
        )
        session.add_all([whole, broken])
        session.commit()
        repaired, retired = repair_garbled_units(session)
        session.commit()
        assert repaired >= 1
        assert retired >= 1
        assert "\u2082" in session.get(Item, whole.id).text
        assert session.get(Item, whole.id).retired_at is None
        assert session.get(Item, broken.id).retired_at is not None
    finally:
        session.close()


def test_question_draws_cover_large_fields(client):
    from publicpapers.models import Contributor, Paper
    from publicpapers.service import _choose_discovery_item

    make_user(client, "drawer")
    prose = (
        "The treated group improved after adjustment for age and site. "
        "The same change appeared at the second visit."
    )
    fields = {
        "medicine": 12,
        "psychology": 8,
        "biology": 4,
        "social_science": 4,
        "math": 4,
    }
    session = client.app.state.Session()
    try:
        running = 0
        for field, count in fields.items():
            for index in range(count):
                running += 1
                paper = Paper(
                    id=new_id(),
                    doi=f"10.9/draw-{field}-{index}",
                    title=f"Paper {field} {index}",
                    authors=[],
                    year=2020,
                    field=field,
                    source="pmc_oa",
                    public=True,
                    content_hash=f"sha256:draw-{field}-{index}",
                    storage_key="",
                    byte_size=1,
                    created_at=utcnow(),
                )
                session.add(paper)
                session.flush()
                session.add(
                    Item(
                        id=new_id(),
                        paper_id=paper.id,
                        kind="question_extraction",
                        position=1,
                        text="Passage: " + prose,
                        is_hidden_test=False,
                        sample_key=running * 50000,
                    )
                )
        session.commit()
        person = session.scalar(select(Contributor).where(Contributor.github_login == "drawer"))
        person.fields = []
        session.commit()
        settings = client.app.state.settings
        seen: dict[str, int] = {}
        for _ in range(200):
            item = _choose_discovery_item(session, person, settings, utcnow())
            assert item is not None and item.kind == "question_extraction"
            field = session.get(Paper, item.paper_id).field
            seen[field] = seen.get(field, 0) + 1
        assert set(fields) <= set(seen)
        assert seen["medicine"] > seen["math"]
        assert seen["psychology"] > seen["biology"]
    finally:
        session.close()


def test_stored_r_listing_and_document_residue_are_retired(client):
    """The live items are a two-assignment R listing and a leading 'document' leftover."""
    from publicpapers.discovery import passage_is_acceptable, question_item_text, retire_reference_question_items

    listing = (
        "fit <- glm(y ~ x + z, data = study)\n"
        "pred <- predict(fit, type = \"response\")\n"
        "The printed output lists the coefficients for each term in the model. "
        "The same fit is repeated on the held out rows from the second site. "
        "A reader can compare the two sets of coefficients after the refit.\n"
    )
    residue = (
        "document The treated group improved after adjustment for age and site. "
        "The same change appeared at the second visit in the follow up sample. "
        "A larger sample would show whether the result holds in the next cohort."
    )
    kept = (
        "This document reports that the treated group improved after adjustment for age and site. "
        "The same change appeared at the second visit in the follow up sample. "
        "A larger sample would show whether the result holds in the next cohort."
    )
    unicode_arrow = (
        "The R code is: library(randomForest) # [18] library(mixOmics) # [20], "
        "D <\u2010 liver.toxicity$gene[, 1:20]"
    )
    assert passage_is_acceptable(unicode_arrow) is False
    assert passage_is_acceptable(listing) is False
    assert passage_is_acceptable(residue) is False
    assert passage_is_acceptable(kept) is True
    add_paper(client, doi="10.9/r-two-assign", field="math", texts=[("statistic", kept)])
    add_paper(client, doi="10.9/leading-document", field="math", texts=[("statistic", kept)])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Paper

        code_paper = session.scalar(select(Paper).where(Paper.doi == "10.9/r-two-assign"))
        residue_paper = session.scalar(select(Paper).where(Paper.doi == "10.9/leading-document"))
        code_item = Item(
            id=new_id(),
            paper_id=code_paper.id,
            kind="question_extraction",
            position=8,
            text=question_item_text(listing),
            is_hidden_test=False,
        )
        residue_item = Item(
            id=new_id(),
            paper_id=residue_paper.id,
            kind="question_extraction",
            position=8,
            text=question_item_text(residue),
            is_hidden_test=False,
        )
        session.add_all([code_item, residue_item])
        session.commit()
        assert retire_reference_question_items(session) >= 2
        session.commit()
        assert session.get(Item, code_item.id).retired_at is not None
        assert session.get(Item, residue_item.id).retired_at is not None
    finally:
        session.close()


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
