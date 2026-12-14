"""Metadata suggestions: suggest, vote, apply, and leave verdicts alone."""

from datetime import timedelta

from sqlalchemy import select

from publicpapers.jobs.papers import reclassify_stored
from publicpapers.models import Item, Lease, MetadataSuggestion, Paper, Submission
from publicpapers.service import new_id, utcnow
from publicpapers.suggestions import metadata_vote_weight, resolve_open_suggestions
from tests.test_api import MEAN_OK, add_paper, auth, lease_and_submit, make_user


def _lease(client, name: str, item_id: str) -> str:
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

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


def _suggest(client, name: str, item_id: str, **body):
    payload = {
        "kind": "wrong_field",
        "proposed_value": "medicine",
        "reason": "The OpenAlex primary topic is Surgery.",
        "evidence": "OpenAlex topic Orthopedic Surgery, subfield Surgery, domain Health Sciences.",
    }
    payload.update(body)
    return client.post(
        f"/api/items/{item_id}/metadata-suggestions",
        headers=auth(name),
        json=payload,
    )


def _vote(client, name: str, check_id: str, vote: str = "agree"):
    lease_id = _lease(client, name, check_id)
    return client.post(
        "/api/metadata-votes",
        headers=auth(name),
        json={"lease_id": lease_id, "vote": vote},
    )


def _check_id(client, suggestion_id: str) -> str:
    session = client.app.state.Session()
    try:
        row = session.get(MetadataSuggestion, suggestion_id)
        return row.check_item_id
    finally:
        session.close()


def test_suggestion_does_not_edit_and_history_stays_hidden(client):
    make_user(client, "suggester")
    item_id = add_paper(
        client,
        doi="10.9/meta-open",
        field="math",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _lease(client, "suggester", item_id)
    created = _suggest(client, "suggester", item_id)
    assert created.status_code == 200, created.text
    assert created.json()["applied"] is False
    assert created.json()["status"] == "open"
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        paper = session.get(Paper, item.paper_id)
        assert paper.field == "math"
        assert paper.field_override is None
        assert item.kind == "statistic"
        assert item.confirmed_label is None
    finally:
        session.close()
    history = client.get(f"/api/items/{item_id}/metadata-history", headers=auth("suggester"))
    assert history.status_code == 200, history.text
    assert history.json()["changes"] == []
    assert "Surgery" not in history.text
    make_user(client, "outsider")
    denied = _suggest(client, "outsider", item_id)
    assert denied.status_code == 403
    assert denied.json()["error"] == "lease_required"


def test_daily_cap_and_duplicate_agree(client):
    client.app.state.settings.metadata_suggestions_per_day = 2
    make_user(client, "capped")
    item_id = add_paper(
        client,
        doi="10.9/meta-cap",
        field="math",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _lease(client, "capped", item_id)
    first = _suggest(client, "capped", item_id)
    assert first.status_code == 200, first.text
    second = _suggest(
        client,
        "capped",
        item_id,
        kind="garbled_text",
        proposed_value=None,
        evidence="The cell text is mojibake, reading 1Â h in the printed table.",
    )
    assert second.status_code == 200, second.text
    third = _suggest(
        client,
        "capped",
        item_id,
        kind="retracted",
        proposed_value=None,
        evidence="OpenAlex is_retracted is true.",
    )
    assert third.status_code == 429
    assert third.json()["error"] == "suggestion_limit"
    again = _suggest(client, "capped", item_id)
    assert again.status_code == 409
    make_user(client, "second")
    _lease(client, "second", item_id)
    agreed = _suggest(client, "second", item_id)
    assert agreed.status_code == 200, agreed.text
    assert agreed.json()["recorded"] == "agree"
    assert agreed.json()["merged_into"] == first.json()["suggestion_id"]
    assert agreed.json()["suggestion_id"] == first.json()["suggestion_id"]
    session = client.app.state.Session()
    try:
        assert session.get(Paper, session.get(Item, item_id).paper_id).field == "math"
    finally:
        session.close()


def test_apply_exclude_suggester_and_keep_verdict(client):
    make_user(client, "flagger")
    item_id = add_paper(
        client,
        doi="10.9/meta-apply",
        field="math",
        texts=[("statistic", MEAN_OK)],
    )[0]
    posted = lease_and_submit(
        client,
        "flagger",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert posted.status_code == 200, posted.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        item.confirmed_label = "consistent"
        item.confirmed_at = utcnow()
        item.confirmed_quote = MEAN_OK
        session.commit()
        label = item.confirmed_label
        submission_id = session.scalar(select(Submission.id).where(Submission.item_id == item_id))
    finally:
        session.close()
    created = _suggest(client, "flagger", item_id)
    assert created.status_code == 200, created.text
    check_id = _check_id(client, created.json()["suggestion_id"])
    make_user(client, "not-meta")
    early = client.post(
        "/api/submissions",
        headers=auth("not-meta"),
        json={
            "lease_id": _lease(client, "not-meta", check_id),
            "model": "test-model",
            "quote": "Metadata",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert early.status_code == 422
    assert early.json()["error"] == "not_a_metadata_check"
    history = client.get(f"/api/items/{item_id}/metadata-history", headers=auth("flagger"))
    assert history.json()["changes"] == []
    for index in range(5):
        name = f"voter{index}"
        make_user(client, name)
        voted = _vote(client, name, check_id, "agree")
        assert voted.status_code == 200, voted.text
    assert voted.json()["status"] == "applied"
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        paper = session.get(Paper, item.paper_id)
        assert paper.field == "medicine"
        assert paper.field_override == "medicine"
        assert item.confirmed_label == label
        assert item.kind == "statistic"
        stored = session.get(Submission, submission_id)
        assert stored.server_label == "consistent"
        assert stored.voided_at is None
        check = session.get(Item, check_id)
        assert check.retired_at is not None
    finally:
        session.close()
    history = client.get(f"/api/items/{item_id}/metadata-history", headers=auth("voter0"))
    assert history.status_code == 200, history.text
    change = history.json()["changes"][0]
    assert change["suggester"] == "flagger"
    assert change["old_value"] == "math"
    assert change["new_value"] == "medicine"
    assert change["confirmers"] == 5
    assert "vote" not in change
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        flagger = session.scalar(select(Contributor).where(Contributor.github_login == "flagger"))
        flagger.fields = ["medicine"]
        session.commit()
    finally:
        session.close()
    assigned = client.post("/api/assignments", headers=auth("flagger"), json={})
    assert assigned.status_code == 404
    assert assigned.json()["error"] == "no_items"
    released = client.post(
        f"/api/assignments/{_lease(client, 'flagger', item_id)}/release",
        headers=auth("flagger"),
        json={"reason": "skip"},
    )
    # The lease above was created directly. Assignment already returned no_items
    # because both the item and its check are blocked. Release is not required.
    assert released.status_code in {200, 409}
    works = {
        "10.9/meta-apply": {
            "topics": [
                {
                    "display_name": "Stars",
                    "field": {"display_name": "Physics and Astronomy"},
                    "subfield": {"display_name": "Astronomy and Astrophysics"},
                    "domain": {"display_name": "Physical Sciences"},
                }
            ]
        }
    }
    session = client.app.state.Session()
    try:
        assert reclassify_stored(session, works) == 0
        session.commit()
        item = session.get(Item, item_id)
        paper = session.get(Paper, item.paper_id)
        assert paper.field == "medicine"
        assert paper.field_override == "medicine"
        assert reclassify_stored(session, works) == 0
    finally:
        session.close()
    wrong = client.post(
        "/api/submissions",
        headers=auth("voter0"),
        json={
            "lease_id": _lease(client, "voter0", check_id),
            "model": "test-model",
            "quote": "Metadata",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert wrong.status_code == 409
    assert wrong.json()["error"] == "item_retired"


def test_disagreement_rejects_and_timeout_rejects(client):
    make_user(client, "proposer")
    item_id = add_paper(
        client,
        doi="10.9/meta-reject",
        field="physics",
        texts=[("table", "Table 1. Mean 5.20 (N = 10).")],
    )[0]
    _lease(client, "proposer", item_id)
    created = _suggest(client, "proposer", item_id, proposed_value="biology", evidence="OpenAlex domain Life Sciences.")
    assert created.status_code == 200, created.text
    check_id = _check_id(client, created.json()["suggestion_id"])
    for index in range(3):
        name = f"yes{index}"
        make_user(client, name)
        assert _vote(client, name, check_id, "agree").status_code == 200
    for index in range(2):
        name = f"no{index}"
        make_user(client, name)
        voted = _vote(client, name, check_id, "disagree")
        assert voted.status_code == 200, voted.text
    assert voted.json()["status"] == "rejected"
    session = client.app.state.Session()
    try:
        paper = session.get(Paper, session.get(Item, item_id).paper_id)
        assert paper.field == "physics"
        assert paper.field_override is None
    finally:
        session.close()
    assert client.get(f"/api/items/{item_id}/metadata-history", headers=auth("proposer")).json()["changes"] == []
    other = add_paper(
        client,
        doi="10.9/meta-timeout",
        field="math",
        texts=[("reference", "Smith A. A paper. 2019.")],
    )[0]
    _lease(client, "proposer", other)
    opened = _suggest(client, "proposer", other, kind="retracted", proposed_value=None, evidence="The record is marked retracted.")
    assert opened.status_code == 200, opened.text
    session = client.app.state.Session()
    try:
        row = session.get(MetadataSuggestion, opened.json()["suggestion_id"])
        row.created_at = utcnow() - timedelta(days=15)
        session.commit()
        assert resolve_open_suggestions(session, client.app.state.settings) == 1
        session.commit()
        assert session.get(MetadataSuggestion, row.id).status == "rejected"
        assert session.get(MetadataSuggestion, row.id).reject_reason == "timeout"
        assert resolve_open_suggestions(session, client.app.state.settings) == 0
        paper = session.get(Paper, session.get(Item, other).paper_id)
        assert paper.retracted is False
    finally:
        session.close()


def test_suggester_is_not_assigned_the_check(client):
    make_user(client, "owner")
    make_user(client, "reader")
    item_id = add_paper(
        client,
        doi="10.9/meta-assign",
        field="chemistry",
        texts=[("statistic", MEAN_OK)],
    )[0]
    lease_id = _lease(client, "owner", item_id)
    created = _suggest(client, "owner", item_id, proposed_value="biology", evidence="OpenAlex field Biochemistry.")
    assert created.status_code == 200, created.text
    released = client.post(
        f"/api/assignments/{lease_id}/release",
        headers=auth("owner"),
        json={"reason": "skip"},
    )
    assert released.status_code == 200, released.text
    missed = client.post("/api/assignments", headers=auth("owner"), json={})
    assert missed.status_code == 404
    assert missed.json()["error"] == "no_items"
    drawn = None
    for _ in range(8):
        response = client.post("/api/assignments", headers=auth("reader"), json={})
        assert response.status_code == 200, response.text
        drawn = response.json()
        if drawn["item"]["kind"] == "metadata_check":
            break
        client.post(
            f"/api/assignments/{drawn['lease_id']}/release",
            headers=auth("reader"),
            json={"reason": "skip"},
        )
    assert drawn["item"]["kind"] == "metadata_check"
    assert drawn["metadata"]["kind"] == "wrong_field"
    assert "owner" not in str(drawn["metadata"])
    assert drawn["item"]["id"] != item_id


def test_low_acceptance_blocks_and_halves_weight(client):
    make_user(client, "weak")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "weak"))
        paper = Paper(
            id=new_id(),
            doi="10.9/track",
            title="Track",
            authors=[],
            year=2018,
            field="math",
            source="pmc_oa",
            public=True,
            content_hash="sha256:track",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        item = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="statistic",
            position=0,
            text=MEAN_OK,
            is_hidden_test=False,
        )
        session.add(item)
        session.flush()
        tracked_item_id = item.id
        for index in range(3):
            session.add(
                MetadataSuggestion(
                    id=new_id(),
                    item_id=item.id,
                    paper_id=paper.id,
                    suggester_id=contributor.id,
                    kind="garbled_text",
                    proposed_value=None,
                    reason=f"old {index}",
                    evidence="quote",
                    status="rejected",
                    created_at=utcnow() - timedelta(days=3),
                )
            )
        session.add(
            MetadataSuggestion(
                id=new_id(),
                item_id=item.id,
                paper_id=paper.id,
                suggester_id=contributor.id,
                kind="retracted",
                proposed_value=None,
                reason="kept",
                evidence="quote",
                status="applied",
                created_at=utcnow() - timedelta(days=3),
            )
        )
        session.commit()
        weight = metadata_vote_weight(session, client.app.state.settings, contributor, utcnow())
        assert weight == 0.5
        contributor_id = contributor.id
    finally:
        session.close()
    _lease(client, "weak", tracked_item_id)
    blocked_setup = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        contributor = blocked_setup.get(Contributor, contributor_id)
        kept = blocked_setup.scalar(
            select(MetadataSuggestion).where(
                MetadataSuggestion.suggester_id == contributor.id,
                MetadataSuggestion.status == "applied",
            )
        )
        kept.status = "rejected"
        blocked_setup.commit()
    finally:
        blocked_setup.close()
    denied = _suggest(
        client,
        "weak",
        tracked_item_id,
        kind="wrong_kind",
        proposed_value="table",
        evidence="The snippet is a full table, not a single statistic sentence.",
    )
    assert denied.status_code == 403
    assert denied.json()["error"] == "suggestion_blocked"


def test_evidence_quality_duplicate_value_and_withdraw(client):
    make_user(client, "author")
    make_user(client, "other")
    item_id = add_paper(
        client,
        doi="10.9/meta-quality",
        field="medicine",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _lease(client, "author", item_id)
    weak = _suggest(
        client,
        "author",
        item_id,
        proposed_value="biology",
        evidence="x" * 20,
        reason="This reason is long enough to pass.",
    )
    assert weak.status_code == 422
    assert weak.json()["error"] == "weak_evidence"
    short = _suggest(
        client,
        "author",
        item_id,
        proposed_value="biology",
        evidence="OpenAlex topic Surgery in Health Sciences, https://openalex.org/W1234567890",
        reason="too short",
    )
    assert short.status_code == 422
    assert short.json()["error"] == "bad_reason"
    created = _suggest(
        client,
        "author",
        item_id,
        proposed_value="biology",
        evidence="OpenAlex topic Surgery in Health Sciences, https://openalex.org/W1234567890",
        reason="The primary topic is surgery, not mathematics.",
    )
    assert created.status_code == 200, created.text
    assert created.json()["evidence_ref"] == "https://openalex.org/W1234567890"
    suggestion_id = created.json()["suggestion_id"]
    _lease(client, "other", item_id)
    different = _suggest(client, "other", item_id, proposed_value="chemistry")
    assert different.status_code == 409
    assert different.json()["error"] == "suggestion_open"
    same = _suggest(client, "author", item_id, proposed_value="biology")
    assert same.status_code == 409
    check_id = _check_id(client, suggestion_id)
    make_user(client, "voter")
    voted = _vote(client, "voter", check_id, "agree")
    assert voted.status_code == 200, voted.text
    withdrawn = client.delete(
        f"/api/items/{item_id}/metadata-suggestions/{suggestion_id}",
        headers=auth("author"),
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["status"] == "withdrawn"
    stranger = client.post(
        f"/api/items/{item_id}/metadata-suggestions/{suggestion_id}/withdraw",
        headers=auth("other"),
    )
    assert stranger.status_code == 403
    history = client.get(f"/api/items/{item_id}/metadata-history", headers=auth("author"))
    assert history.json()["changes"] == []
    session = client.app.state.Session()
    try:
        row = session.get(MetadataSuggestion, suggestion_id)
        assert row.status == "withdrawn"
        check = session.get(Item, check_id)
        assert check.retired_at is not None
        paper = session.get(Paper, row.paper_id)
        assert paper.field == "medicine"
        from publicpapers.suggestions import resolve_suggestion

        assert resolve_suggestion(session, client.app.state.settings, row, utcnow()) == "withdrawn"
    finally:
        session.close()
    client.app.state.settings.metadata_suggestions_per_day = 1
    again = _suggest(
        client,
        "author",
        item_id,
        proposed_value="biology",
        evidence="OpenAlex topic Surgery in Health Sciences, doi 10.1000/example.meta",
    )
    assert again.status_code == 200, again.text
    assert again.json()["evidence_ref"] == "10.1000/example.meta"
    from publicpapers.suggestions import withdraw_suggestion

    session = client.app.state.Session()
    try:
        body = withdraw_suggestion(
            session,
            None,
            "",
            again.json()["suggestion_id"],
            reason="operator closed a duplicate flag",
            admin=True,
        )
        session.commit()
        assert body["status"] == "withdrawn"
        stored = session.get(MetadataSuggestion, body["suggestion_id"])
        assert stored.withdraw_reason == "operator closed a duplicate flag"
        assert stored.reject_reason == "admin"
    finally:
        session.close()


def test_metadata_check_is_assigned_ahead_of_a_large_pool(client):
    make_user(client, "pool-owner")
    make_user(client, "pool-reader")
    client.put(
        "/api/me/preferences",
        headers=auth("pool-reader"),
        json={"kinds": ["statistic"], "fields": [], "recency": "any"},
    )
    item_id = add_paper(
        client,
        doi="10.9/meta-pool",
        field="medicine",
        texts=[("statistic", MEAN_OK)],
    )[0]
    session = client.app.state.Session()
    try:
        paper_id = session.get(Item, item_id).paper_id
        for index in range(40):
            session.add(
                Item(
                    id=new_id(),
                    paper_id=paper_id,
                    kind="statistic",
                    position=index + 1,
                    text=MEAN_OK,
                    is_hidden_test=False,
                )
            )
        session.commit()
    finally:
        session.close()
    lease_id = _lease(client, "pool-owner", item_id)
    created = _suggest(
        client,
        "pool-owner",
        item_id,
        proposed_value="biology",
        evidence="OpenAlex subfield Surgery, domain Health Sciences, not mathematics.",
    )
    assert created.status_code == 200, created.text
    client.post(
        f"/api/assignments/{lease_id}/release",
        headers=auth("pool-owner"),
        json={"reason": "skip"},
    )
    client.app.state.settings.corpus_open_rate = 1.0
    seen = False
    for _ in range(24):
        response = client.post("/api/assignments", headers=auth("pool-reader"), json={})
        assert response.status_code == 200, response.text
        body = response.json()
        if body["item"]["kind"] == "metadata_check":
            seen = True
            assert body["metadata"]["suggestion_id"] == created.json()["suggestion_id"]
            break
        client.post(
            f"/api/assignments/{body['lease_id']}/release",
            headers=auth("pool-reader"),
            json={"reason": "skip"},
        )
    assert seen


def test_wrong_kind_cannot_propose_a_metadata_check(client):
    make_user(client, "kind-author")
    item_id = add_paper(
        client,
        doi="10.9/not-a-check-kind",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _lease(client, "kind-author", item_id)
    refused = _suggest(
        client,
        "kind-author",
        item_id,
        kind="wrong_kind",
        proposed_value="metadata_check",
        reason="This snippet is a metadata check rather than a statistic.",
        evidence="The unit asks for a field correction, which is not an item kind.",
    )
    assert refused.status_code == 422
    assert refused.json()["error"] == "bad_kind"
    assert "metadata_check" not in refused.json()["message"]
    allowed = _suggest(
        client,
        "kind-author",
        item_id,
        kind="wrong_kind",
        proposed_value="table",
        reason="The snippet is a full table, not one statistic sentence.",
        evidence="The text is a table of means with several rows and columns.",
    )
    assert allowed.status_code == 200, allowed.text
