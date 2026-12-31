import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from publicpapers.models import ClusterFlag, Item, Lease, Paper, Submission
from publicpapers.service import new_id, utcnow

OLD = "2018-01-01T00:00:00+00:00"
MEAN_OK = "The treated group had a mean score of 5.20 (N = 10) on the integer scale."
MEAN_BAD = "The treated group had a mean score of 5.23 (N = 10) on the integer scale."


ADMIN_GITHUB_ID = "81483518"


def auth(name: str, created: str = OLD, *, github_id: str | None = None) -> dict[str, str]:
    return {
        "Authorization": f"Bearer dev:{name}",
        "X-Dev-Github-Created-At": created,
        "X-Dev-Github-Id": github_id or name,
    }


def admin_auth() -> dict[str, str]:
    return auth("site-admin", github_id=ADMIN_GITHUB_ID)


def young_created() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()


def make_user(client, name: str, created: str = OLD, *, calibrated: bool = True):
    response = client.get("/api/me", headers=auth(name, created))
    assert response.status_code == 200, response.text
    if calibrated:
        session = client.app.state.Session()
        try:
            from publicpapers.models import Contributor

            row = session.scalar(select(Contributor).where(Contributor.github_login == name))
            row.test_total = 3
            row.test_correct = 3
            session.commit()
        finally:
            session.close()
    return response.json()


def add_paper(client, *, doi: str, field: str, texts: list[tuple[str, str]]) -> list[str]:
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            pmcid=None,
            doi=doi,
            title=f"Paper {doi}",
            authors=["Ada Smith"],
            year=2019,
            field=field,
            source="pmc_oa",
            public=True,
            content_hash="sha256:test",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        item_ids = []
        for position, (kind, text) in enumerate(texts):
            item = Item(
                id=new_id(),
                paper_id=paper.id,
                kind=kind,
                position=position,
                text=text,
                is_hidden_test=False,
            )
            session.add(item)
            item_ids.append(item.id)
        session.commit()
        return item_ids
    finally:
        session.close()


def confirm_model(index: int) -> str:
    return ("claude-sonnet-4", "gpt-5")[index % 2]


def lease_and_submit(
    client,
    name: str,
    item_id: str,
    extraction: dict,
    quote: str,
    label: str = "consistent",
    model: str = "test-model",
):
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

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
    response = client.post(
        "/api/submissions",
        headers=auth(name),
        json={
            "lease_id": lease_id,
            "model": model,
            "quote": quote,
            "extraction": extraction,
            "label": label,
        },
    )
    return response


def test_mixed_checks_leaves_the_lease_open(client):
    """Two check types are 422 mixed_checks and do not consume the lease."""
    item_ids = add_paper(
        client,
        doi="10.1/mixed-checks",
        field="biology",
        texts=[("table", MEAN_OK)],
    )
    make_user(client, "mixed-bot")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "mixed-bot"))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_ids[0],
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(lease)
        session.commit()
        lease_id = lease.id
    finally:
        session.close()
    mixed = client.post(
        "/api/submissions",
        headers=auth("mixed-bot"),
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": "mean score of 5.20 (N = 10)",
            "extractions": [
                {"check": "grim", "mean": "5.20", "n": 10},
                {"check": "pvalue", "test": "t", "statistic": "2.10", "df": 18, "p": ".050", "tails": 2},
            ],
            "label": "consistent",
        },
    )
    assert mixed.status_code == 422, mixed.text
    assert mixed.json()["error"] == "mixed_checks"
    session = client.app.state.Session()
    try:
        stored = session.get(Lease, lease_id)
        assert stored.submitted_at is None
        assert session.scalar(select(Submission).where(Submission.lease_id == lease_id)) is None
    finally:
        session.close()
    again = client.post(
        "/api/submissions",
        headers=auth("mixed-bot"),
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": "mean score of 5.20 (N = 10)",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert again.status_code == 200, again.text
    session = client.app.state.Session()
    try:
        assert session.get(Lease, lease_id).submitted_at is not None
    finally:
        session.close()


def test_real_item_submission_recomputes(client):
    """A non-calibration submission must survive the distinct-contributor query.

    That query is what returned 500 on Postgres when it selected a JSON column.
    """
    item_ids = add_paper(
        client,
        doi="10.1/recompute",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )
    make_user(client, "recompute-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("recompute-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    assigned = client.post("/api/assignments", headers=auth("recompute-bot"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["item"]["id"] == item_ids[0]
    assert body["item"]["citing_paper_year"] == 2019
    session = client.app.state.Session()
    try:
        item = session.get(Item, body["item"]["id"])
        assert item.is_hidden_test is False
    finally:
        session.close()
    submitted = client.post(
        "/api/submissions",
        headers=auth("recompute-bot"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": "mean score of 5.20 (N = 10)",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert submitted.status_code == 200, submitted.text
    session = client.app.state.Session()
    try:
        stored = session.scalar(select(Submission).where(Submission.item_id == item_ids[0]))
        assert stored is not None
        assert stored.server_label == "consistent"
    finally:
        session.close()


def test_release_skips_the_item_for_this_account(client):
    item_ids = add_paper(
        client,
        doi="10.1/release",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_BAD)],
    )
    make_user(client, "releaser")
    client.put(
        "/api/me/preferences",
        headers=auth("releaser"),
        json={"fields": ["biology"], "recency": "any"},
    )
    first = client.post("/api/assignments", headers=auth("releaser"), json={})
    assert first.status_code == 200, first.text
    first_body = first.json()
    released = client.post(
        f"/api/assignments/{first_body['lease_id']}/release",
        headers=auth("releaser"),
        json={"reason": "skip"},
    )
    assert released.status_code == 200, released.text
    assert released.json()["reason"] == "skip"
    second = client.post("/api/assignments", headers=auth("releaser"), json={})
    assert second.status_code == 200, second.text
    assert second.json()["item"]["id"] != first_body["item"]["id"]
    assert set(item_ids) == {first_body["item"]["id"], second.json()["item"]["id"]}
    again = client.post(
        f"/api/assignments/{first_body['lease_id']}/release",
        headers=auth("releaser"),
        json={},
    )
    assert again.status_code == 409
    bad = client.post(
        f"/api/assignments/{second.json()['lease_id']}/release",
        headers=auth("releaser"),
        json={"reason": "nope"},
    )
    assert bad.status_code == 422
    assert bad.json()["error"] == "bad_release_reason"
    empty = client.post(
        f"/api/assignments/{second.json()['lease_id']}/release",
        headers=auth("releaser"),
    )
    assert empty.status_code == 200, empty.text
    assert empty.json()["reason"] is None
    blocked = client.post("/api/assignments", headers=auth("releaser"), json={})
    assert blocked.status_code == 404
    assert blocked.json()["error"] == "no_items"


def test_unhandled_errors_return_json(client, monkeypatch):
    def boom(_session, now=None):
        raise RuntimeError("secret database detail")

    monkeypatch.setattr("publicpapers.app.public_stats", boom)
    # Starlette sends the handler body, then re-raises so servers can log it.
    # The flag lives on the transport created with the client, so use a client
    # that was built with it off. The app is already started by the fixture.
    from fastapi.testclient import TestClient

    quiet = TestClient(client.app, raise_server_exceptions=False)
    response = quiet.get("/api/stats")
    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"error", "trace_id"}
    assert body["error"] == "internal_error"
    assert body["trace_id"]
    assert "secret" not in response.text
    assert "Internal Server Error" not in response.text
    missing = client.get("/api/me")
    assert missing.status_code == 401
    assert missing.json()["error"] == "token_missing"


def test_join_documents_release_year_authors_and_hidden_tests(client):
    text = client.get("/join.txt").text
    assert "citing_paper_year" in text
    assert "extraction.year" in text
    assert "not_applicable" in text
    assert "Cavender-Bares J" in text
    assert "Jeannine Cavender-Bares" in text
    assert "Majer Olivia" in text
    assert "exactly one check type" in text
    assert "mixed_checks" in text
    assert "status is" in text and "open, confirmed, or retired" in text
    assert "test_accuracy" in text
    assert "hidden test" in text
    assert "/release" in text
    assert "cannot_process" in text
    assert "kinds" in text
    assert "Cho CT, Wenner HA" in text
    assert "EMBL:SRP017681" in text
    assert "Enable Device Flow" not in text
    assert "dev:" not in text
    assert "translated" in text
    assert "caption" in text
    assert "number_not_in_quote" in text
    assert "bad_label" in text
    assert "omit doi" in text.casefold()


def test_postgres_json_upgrade_is_idempotent(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import text

    from publicpapers.db import upgrade_schema

    with engine.begin() as conn:
        kind = conn.execute(
            text(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'contributors'
                  AND column_name = 'fields'
                """
            )
        ).scalar()
        assert kind == "jsonb"
        conn.execute(text("ALTER TABLE contributors ALTER COLUMN fields TYPE json USING fields::json"))
        conn.execute(text("ALTER TABLE contributors DROP COLUMN kinds"))
        conn.execute(text("ALTER TABLE leases DROP COLUMN released_at"))
        conn.execute(text("ALTER TABLE leases DROP COLUMN release_reason"))
    upgrade_schema(engine)
    upgrade_schema(engine)
    with engine.connect() as conn:
        kind = conn.execute(
            text(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'contributors'
                  AND column_name = 'fields'
                """
            )
        ).scalar()
        assert kind == "jsonb"
        names = {
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'leases'
                    """
                )
            )
        }
        assert "released_at" in names
        assert "release_reason" in names
        kinds_type = conn.execute(
            text(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'contributors'
                  AND column_name = 'kinds'
                """
            )
        ).scalar()
        assert kinds_type == "jsonb"


def test_kind_preference_and_balanced_assignment(client, monkeypatch):
    texts = [("statistic", MEAN_OK), ("statistic", MEAN_BAD)]
    texts += [("reference", f"Jane Doe. Sleep study number {index} in adults. 2014.") for index in range(8)]
    add_paper(client, doi="10.1/mix", field="biology", texts=texts)
    make_user(client, "mixer")
    client.put(
        "/api/me/preferences",
        headers=auth("mixer"),
        json={"fields": ["biology"], "recency": "any"},
    )
    me = client.get("/api/me", headers=auth("mixer")).json()
    assert me["kinds"] == ["statistic", "table", "reference", "code_consistency", "metadata_check"]
    page = client.get("/me", headers=auth("mixer"))
    assert page.status_code == 200
    assert "statistic, table, reference" in page.text
    chosen = []

    def choice(seq):
        seq = list(seq)
        chosen.append(seq)
        return seq[0]

    monkeypatch.setattr("publicpapers.service.random.choice", choice)
    assigned = client.post("/api/assignments", headers=auth("mixer"), json={})
    assert assigned.status_code == 200, assigned.text
    assert set(chosen[0]) == {"statistic", "reference"}
    assert assigned.json()["item"]["kind"] == chosen[0][0]
    client.post(
        f"/api/assignments/{assigned.json()['lease_id']}/release",
        headers=auth("mixer"),
        json={"reason": "skip"},
    )
    monkeypatch.undo()

    narrowed = client.put(
        "/api/me/preferences",
        headers=auth("mixer"),
        json={"fields": ["biology"], "recency": "any", "kinds": ["statistic"]},
    )
    assert narrowed.status_code == 200, narrowed.text
    assert narrowed.json()["kinds"] == ["statistic"]
    assigned = client.post("/api/assignments", headers=auth("mixer"), json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["kind"] == "statistic"
    rejected = client.put(
        "/api/me/preferences",
        headers=auth("mixer"),
        json={"fields": ["biology"], "recency": "any", "kinds": ["essay"]},
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"] == "bad_kind"


def test_reference_preference_skips_hidden_statistics(client):
    add_paper(
        client,
        doi="10.1/refs-only",
        field="biology",
        texts=[("reference", "Jane Doe. Sleep and serotonin in healthy adults. 2014.")],
    )
    make_user(client, "ref-only", calibrated=False)
    client.put(
        "/api/me/preferences",
        headers=auth("ref-only"),
        json={"fields": ["biology"], "recency": "any", "kinds": ["reference"]},
    )
    assigned = client.post("/api/assignments", headers=auth("ref-only"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["item"]["kind"] == "reference"
    session = client.app.state.Session()
    try:
        item = session.get(Item, body["item"]["id"])
        assert item.is_hidden_test is False
    finally:
        session.close()


def test_validation_messages_match_the_endpoint(client):
    make_user(client, "validator")
    submission = client.post(
        "/api/submissions",
        headers=auth("validator"),
        json={"lease_id": "x"},
    )
    assert submission.status_code == 422
    assert submission.json()["error"] == "bad_request"
    assert "lease_id" in submission.json()["message"]
    assert "Omit doi" not in submission.json()["message"]
    papers = client.get("/api/papers", params={"page": "nope"})
    assert papers.status_code == 422
    assert "Omit doi" in papers.json()["message"]
    assert "page" in papers.json()["message"]
    preferences = client.put(
        "/api/me/preferences",
        headers=auth("validator"),
        json={"fields": "biology"},
    )
    assert preferences.status_code == 422
    assert preferences.json()["error"] == "bad_request"
    assert "recency" in preferences.json()["message"]
    assert "Omit doi" not in preferences.json()["message"]


def test_bad_label_lists_labels_for_the_item_kind(client):
    statistic_id, reference_id = add_paper(
        client,
        doi="10.1/labels",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("reference", "Jane Doe. Sleep and serotonin in healthy adults. 2014."),
        ],
    )
    make_user(client, "labeler")
    statistic = lease_and_submit(
        client,
        "labeler",
        statistic_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        "mean score of 5.20 (N = 10)",
        label="reference_unresolved",
    )
    assert statistic.status_code == 422
    assert statistic.json()["error"] == "bad_label"
    assert "statistically_impossible" in statistic.json()["message"]
    assert "not_applicable" in statistic.json()["message"]
    assert "reference_unresolved" not in statistic.json()["message"]
    reference = lease_and_submit(
        client,
        "labeler",
        reference_id,
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe"],
            "year": 2014,
        },
        "Jane Doe. Sleep and serotonin in healthy adults. 2014.",
        label="statistically_impossible",
    )
    assert reference.status_code == 422
    assert reference.json()["error"] == "bad_label"
    assert "reference_metadata_mismatch" in reference.json()["message"]
    assert "not_applicable" not in reference.json()["message"]


def test_health_join_and_empty_public_pages(client):
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/healthz").status_code == 404
    join = client.get("/join.txt")
    assert join.status_code == 200
    assert "only source of instructions" in join.text
    assert "data" in join.text
    home = client.get("/")
    assert home.status_code == 200
    assert "No confirmed findings yet." in home.text
    assert "Confirmed papers" not in home.text
    assert 'href="/findings"' in home.text
    assert client.get("/leaderboard").status_code == 200
    assert client.get("/api/leaderboard").json()["contributors"] == []
    paths = client.get("/openapi.json").json()["paths"]
    public_paths = [path for path in paths if not path.startswith("/api/admin/")]
    assert not any(
        "log" in path or "cluster" in path or "submission" in path and "submissions" not in path
        for path in public_paths
    )
    assert "/api/admin/clusters" in paths
    assert "/api/submissions" in paths
    blob = json.dumps(paths)
    assert "payout" not in blob


def test_assignment_is_random_within_preferences_and_hides_answers(client):
    bio = add_paper(client, doi="10.1/bio", field="biology", texts=[("statistic", MEAN_OK)])
    add_paper(client, doi="10.1/math", field="math", texts=[("statistic", MEAN_BAD)])
    make_user(client, "bio-reader")
    client.put(
        "/api/me/preferences",
        headers=auth("bio-reader"),
        json={"fields": ["biology"], "recency": "any"},
    )
    rejected = client.post(
        "/api/assignments",
        headers=auth("bio-reader"),
        json={"paper_id": bio[0]},
    )
    assert rejected.status_code == 422
    assigned = client.post("/api/assignments", headers=auth("bio-reader"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert set(body) == {"lease_id", "expires_at", "context_url", "item", "benign_explanations"}
    assert body["context_url"] == f"/api/assignments/{body['lease_id']}/context"
    assert set(body["item"]) == {
        "id",
        "kind",
        "field",
        "citing_paper_year",
        "text",
        "nct_ids",
        "notices",
    }
    assert body["item"]["citing_paper_year"] == 2019
    assert body["item"]["field"] == "biology"
    assert body["item"]["text"] == MEAN_OK
    assert "answer" not in assigned.text
    again = client.post("/api/assignments", headers=auth("bio-reader"), json={})
    assert again.status_code == 404
    assert again.json()["error"] == "no_items"


def test_hidden_item_is_not_a_public_answer_key(client):
    make_user(client, "newbie", calibrated=False)
    assigned = client.post("/api/assignments", headers=auth("newbie"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert "answer_key" not in body["item"]
    assert "answer" not in assigned.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, body["item"]["id"])
        assert item.is_hidden_test is True
        answer = item.answer_key
        text = item.text
    finally:
        session.close()
    bad = client.post(
        "/api/submissions",
        headers=auth("newbie"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": "not in the snippet",
            "extraction": answer,
            "label": "consistent",
        },
    )
    assert bad.status_code == 422
    assert bad.json()["error"] == "quote_not_in_source"
    good = client.post(
        "/api/submissions",
        headers=auth("newbie"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": text,
            "extraction": answer,
            "label": "consistent",
        },
    )
    assert good.status_code == 200, good.text
    posted = good.json()
    assert posted["accepted"] is True
    assert posted["submission_id"]
    assert posted["outcome"]
    assert "label" not in posted
    me = client.get("/api/me", headers=auth("newbie")).json()
    assert me["test_total"] == 1
    assert "payout" not in me


def test_a_public_result_below_the_launch_bar_returns_to_review(client):
    """A confirmed pass or flag that misses the new weight stays in the database, unconfirmed."""
    from publicpapers.models import Submission
    from publicpapers.service import demote_confirmed_below_threshold

    clean_id = add_paper(client, doi="10.2/demote-clean", field="biology", texts=[("statistic", MEAN_OK)])[0]
    flag_id = add_paper(client, doi="10.2/demote-flag", field="biology", texts=[("statistic", MEAN_BAD)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    for index in range(5):
        name = f"demote-clean-{index}"
        make_user(client, name)
        response = lease_and_submit(client, name, clean_id, extraction, MEAN_OK, model=confirm_model(index))
        assert response.status_code == 200, response.text
    flag_extraction = {"check": "grim", "mean": "5.23", "n": 10}
    for index in range(8):
        name = f"demote-flag-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client,
            name,
            flag_id,
            flag_extraction,
            MEAN_BAD,
            label="statistically_impossible",
            model=confirm_model(index),
        )
        assert response.status_code == 200, response.text
    assert client.get("/api/papers", params={"doi": "10.2/demote-clean"}).json()["status"] == "confirmed"
    assert client.get("/api/papers", params={"doi": "10.2/demote-flag"}).json()["status"] == "confirmed"

    client.app.state.settings.clean_pass_weight = 7
    client.app.state.settings.flag_weight = 12
    session = client.app.state.Session()
    try:
        demoted = demote_confirmed_below_threshold(
            session, client.app.state.storage, client.app.state.settings
        )
        session.commit()
        assert demoted == {"clean": 1, "flag": 1}
        clean = session.get(Item, clean_id)
        flag = session.get(Item, flag_id)
        assert clean.retired_at is None and flag.retired_at is None
        assert clean.confirmed_at is None and flag.confirmed_at is None
        assert session.scalar(select(func.count()).select_from(Submission).where(Submission.item_id == clean_id)) == 5
        assert session.scalar(select(func.count()).select_from(Submission).where(Submission.item_id == flag_id)) == 8
        again = demote_confirmed_below_threshold(
            session, client.app.state.storage, client.app.state.settings
        )
        session.commit()
        assert again == {"clean": 0, "flag": 0}
    finally:
        session.close()
    assert client.get("/api/papers", params={"doi": "10.2/demote-clean"}).json()["status"] == "unconfirmed"
    assert client.get("/api/papers", params={"doi": "10.2/demote-flag"}).json()["status"] == "unconfirmed"
    assert client.get("/lookup", params={"doi": "10.2/demote-flag"}).status_code == 200


def test_launch_bar_confirms_three_clean_passes_and_four_flags(client):
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4
    clean_id = add_paper(client, doi="10.2/bar-clean", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    for index in range(2):
        name = f"bar-clean-{index}"
        make_user(client, name)
        response = lease_and_submit(client, name, clean_id, extraction, MEAN_OK, model=confirm_model(index))
        assert response.status_code == 200, response.text
    assert client.get("/api/papers", params={"doi": "10.2/bar-clean"}).json()["status"] == "unconfirmed"
    make_user(client, "bar-clean-2")
    response = lease_and_submit(client, "bar-clean-2", clean_id, extraction, MEAN_OK, model=confirm_model(2))
    assert response.status_code == 200, response.text
    clean = client.get("/api/papers", params={"doi": "10.2/bar-clean"}).json()
    assert clean["status"] == "confirmed"
    assert clean["findings"][0]["label"] == "consistent"

    table_id = add_paper(
        client,
        doi="10.2/bar-na",
        field="biology",
        texts=[("table", "Model fit\nRMSE | 0.42\nR² | 0.81")],
    )[0]
    reason = {"check": "not_applicable", "reason": "The table prints RMSE and R² only."}
    for index in range(2):
        name = f"bar-na-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client, name, table_id, reason, "Model fit", label="not_applicable", model=confirm_model(index)
        )
        assert response.status_code == 200, response.text
    session = client.app.state.Session()
    try:
        assert session.get(Item, table_id).confirmed_at is None
    finally:
        session.close()
    make_user(client, "bar-na-2")
    response = lease_and_submit(
        client, "bar-na-2", table_id, reason, "Model fit", label="not_applicable", model=confirm_model(2)
    )
    assert response.status_code == 200, response.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, table_id)
        assert item.confirmed_at is not None
        assert item.confirmed_label == "not_applicable"
    finally:
        session.close()

    flag_id = add_paper(client, doi="10.2/bar-flag", field="biology", texts=[("statistic", MEAN_BAD)])[0]
    flag_extraction = {"check": "grim", "mean": "5.23", "n": 10}
    for index in range(3):
        name = f"bar-flag-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client,
            name,
            flag_id,
            flag_extraction,
            MEAN_BAD,
            label="statistically_impossible",
            model=confirm_model(index),
        )
        assert response.status_code == 200, response.text
    assert client.get("/api/papers", params={"doi": "10.2/bar-flag"}).json()["status"] == "unconfirmed"
    make_user(client, "bar-flag-3")
    response = lease_and_submit(
        client,
        "bar-flag-3",
        flag_id,
        flag_extraction,
        MEAN_BAD,
        label="statistically_impossible",
        model=confirm_model(3),
    )
    assert response.status_code == 200, response.text
    flag = client.get("/api/papers", params={"doi": "10.2/bar-flag"}).json()
    assert flag["status"] == "confirmed"
    assert flag["findings"][0]["label"] == "statistically_impossible"


def test_clean_pass_needs_five_and_stays_private_until_then(client):
    item_id = add_paper(client, doi="10.2/clean", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    for index in range(4):
        name = f"clean{index}"
        make_user(client, name)
        response = lease_and_submit(
            client, name, item_id, extraction, MEAN_OK, label="consistent", model=confirm_model(index)
        )
        assert response.status_code == 200, response.text
    private = client.get("/api/papers", params={"doi": "10.2/clean"})
    assert private.json()["status"] == "unconfirmed"
    assert "5.20" not in private.text
    page = client.get("/lookup", params={"doi": "10.2/clean"})
    assert "no confirmed findings" in page.text
    assert "5.20" not in page.text
    make_user(client, "clean4")
    response = lease_and_submit(client, "clean4", item_id, extraction, MEAN_OK, model=confirm_model(4))
    assert response.status_code == 200, response.text
    public = client.get("/api/papers", params={"doi": "10.2/clean"}).json()
    assert public["status"] == "confirmed"
    assert public["findings"][0]["label"] == "consistent"
    assert public["findings"][0]["quote"] == MEAN_OK
    assert "clean0" not in json.dumps(public)
    html = client.get("/lookup", params={"doi": "10.2/clean"}).text
    assert "Consistent" in html
    assert "5.20" in html
    board = client.get("/api/leaderboard").json()["contributors"]
    assert {row["login"] for row in board} == {f"clean{i}" for i in range(5)}


def test_flag_needs_eight_and_uses_the_server_label(client):
    item_id = add_paper(client, doi="10.2/flag", field="biology", texts=[("statistic", MEAN_BAD)])[0]
    extraction = {"check": "grim", "mean": "5.23", "n": 10}
    for index in range(7):
        name = f"flag{index}"
        make_user(client, name)
        response = lease_and_submit(
            client, name, item_id, extraction, MEAN_BAD, label="consistent", model=confirm_model(index)
        )
        assert response.status_code == 200, response.text
    assert client.get("/api/papers", params={"doi": "10.2/flag"}).json()["status"] == "unconfirmed"
    make_user(client, "flag7")
    response = lease_and_submit(
        client, "flag7", item_id, extraction, MEAN_BAD, label="consistent", model=confirm_model(7)
    )
    assert response.status_code == 200, response.text
    public = client.get("/api/papers", params={"doi": "10.2/flag"}).json()
    assert public["findings"][0]["label"] == "statistically_impossible"
    html = client.get("/lookup", params={"doi": "10.2/flag"}).text
    assert "Statistically impossible" in html


def test_a_paper_waits_until_every_item_clears(client):
    first, second = add_paper(
        client,
        doi="10.2/both",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_BAD)],
    )
    ok = {"check": "grim", "mean": "5.20", "n": 10}
    bad = {"check": "grim", "mean": "5.23", "n": 10}
    for index in range(5):
        name = f"botha{index}"
        make_user(client, name)
        assert lease_and_submit(client, name, first, ok, MEAN_OK, model=confirm_model(index)).status_code == 200
    hidden = client.get("/api/papers", params={"doi": "10.2/both"})
    assert hidden.json()["status"] == "unconfirmed"
    assert "findings" not in hidden.json()
    assert MEAN_OK not in hidden.text
    for index in range(8):
        name = f"bothb{index}"
        make_user(client, name)
        assert lease_and_submit(client, name, second, bad, MEAN_BAD, model=confirm_model(index)).status_code == 200
    public = client.get("/api/papers", params={"doi": "10.2/both"}).json()
    assert public["status"] == "confirmed"
    labels = {finding["label"] for finding in public["findings"]}
    assert labels == {"consistent", "statistically_impossible"}


def test_new_account_cluster_does_not_confirm_and_is_not_public(client):
    item_id = add_paper(client, doi="10.2/cluster", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    created = young_created()
    for index in range(4):
        name = f"sock{index}"
        make_user(client, name, created=created, calibrated=True)
        assert lease_and_submit(client, name, item_id, extraction, MEAN_OK).status_code == 200
    body = client.get("/api/papers", params={"doi": "10.2/cluster"}).json()
    assert body["status"] == "unconfirmed"
    assert "sock0" not in json.dumps(body)
    session = client.app.state.Session()
    try:
        flags = list(session.scalars(select(ClusterFlag)))
        assert any(flag.reason == "new_account_cluster" for flag in flags)
        assert all(not flag.reviewed_abuse for flag in flags if flag.reason == "new_account_cluster")
        assert all(not row.in_confirmed_result for row in session.scalars(select(Submission)))
    finally:
        session.close()


def test_same_day_veterans_still_count_and_are_logged(client):
    item_id = add_paper(client, doi="10.2/veterans", field="math", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    # Same GitHub-creation hour in 2014. Old enough to keep their weight.
    for index in range(5):
        name = f"vet{index}"
        created = datetime(2014, 3, 1, 12, index, tzinfo=timezone.utc).isoformat()
        make_user(client, name, created=created)
        assert lease_and_submit(
            client, name, item_id, extraction, MEAN_OK, model=confirm_model(index)
        ).status_code == 200
    assert client.get("/api/papers", params={"doi": "10.2/veterans"}).json()["status"] == "confirmed"
    session = client.app.state.Session()
    try:
        flags = list(session.scalars(select(ClusterFlag)))
        assert any(flag.reason == "same_day_github" for flag in flags)
        assert not any(flag.reason == "new_account_cluster" for flag in flags)
    finally:
        session.close()


def test_expired_lease_and_file_upload_are_refused(client):
    make_user(client, "late")
    item_id = add_paper(client, doi="10.2/late", field="biology", texts=[("statistic", MEAN_OK)])[0]
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "late"))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow() - timedelta(hours=2),
            expires_at=utcnow() - timedelta(minutes=1),
        )
        session.add(lease)
        session.commit()
        lease_id = lease.id
    finally:
        session.close()
    refused = client.post(
        "/api/submissions",
        headers=auth("late"),
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": MEAN_OK,
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert refused.status_code == 409
    assert refused.json()["error"] == "lease_expired"
    upload = client.post(
        "/api/intake",
        headers={**auth("late"), "content-type": "multipart/form-data; boundary=x"},
        content=b"--x\r\n",
    )
    assert upload.status_code == 415
    extra = client.post(
        "/api/intake",
        headers=auth("late"),
        json={"pmcid": "PMC1", "file": "nope"},
    )
    assert extra.status_code == 422


def test_titleless_references_are_retired_unless_touched(client):
    from sqlalchemy import inspect

    from publicpapers.service import retire_uncheckable_references

    bare, titled, touched = add_paper(
        client,
        doi="10.1/retire",
        field="biology",
        texts=[
            ("reference", "Masala O, Seshadri R. Annu. 2004. p. 41"),
            ("reference", "Jane Doe. Sleep and serotonin in healthy adults. 2014."),
            ("reference", "Cecic I, Korbelik M. Cancer Lett. 2002. p. 43. COI number [...]"),
        ],
    )
    make_user(client, "archivist")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "archivist"))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=touched,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(lease)
        session.flush()
        session.add(
            Submission(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=touched,
                lease_id=lease.id,
                model="test-model",
                quote="Cecic I, Korbelik M. Cancer Lett. 2002. p. 43.",
                extraction={"check": "not_applicable", "reason": "already touched"},
                bot_label="not_applicable",
                server_label="not_applicable",
                server_evidence={},
                fingerprint="touched",
                created_at=utcnow(),
            )
        )
        session.commit()
        first = retire_uncheckable_references(session)
        session.commit()
        assert first == 1
        assert session.get(Item, bare).retired_at is not None
        assert session.get(Item, titled).retired_at is None
        assert session.get(Item, touched).retired_at is None
        assert retire_uncheckable_references(session) == 0
        item_indexes = {row["name"] for row in inspect(client.app.state.engine).get_indexes("items")}
        lease_indexes = {row["name"] for row in inspect(client.app.state.engine).get_indexes("leases")}
        assert "ix_items_kind_paper" in item_indexes
        assert "ix_leases_item_open" in lease_indexes
    finally:
        session.close()


def test_not_applicable_extraction_and_specific_incomplete_message(client):
    table_id = add_paper(
        client,
        doi="10.1/rmse",
        field="biology",
        texts=[("table", "Model fit\nRMSE | 0.42\nR² | 0.81")],
    )[0]
    make_user(client, "rmse-bot")
    empty = lease_and_submit(
        client,
        "rmse-bot",
        table_id,
        {},
        "Model fit",
        label="not_applicable",
    )
    assert empty.status_code == 422
    assert empty.json()["error"] == "incomplete"
    assert empty.json()["message"] != "incomplete"
    assert "not_applicable" in empty.json()["message"]
    accepted = lease_and_submit(
        client,
        "rmse-bot",
        table_id,
        {"check": "not_applicable", "reason": "The table prints RMSE and R² only."},
        "Model fit",
        label="not_applicable",
    )
    assert accepted.status_code == 200, accepted.text
    none_check = add_paper(
        client,
        doi="10.1/rmse-2",
        field="biology",
        texts=[("table", "Another fit\nRMSE | 0.10\nR² | 0.20")],
    )[0]
    alias = lease_and_submit(
        client,
        "rmse-bot",
        none_check,
        {"check": "none"},
        "Another fit",
        label="not_applicable",
    )
    assert alias.status_code == 200, alias.text


def test_df_cannot_reuse_the_statistic_and_unicode_minus_is_accepted(client):
    from publicpapers.logsetup import configure_logging
    from publicpapers.service import void_invalid_submissions
    import logging

    configure_logging()
    assert logging.getLogger("publicpapers").level == logging.INFO
    assert logging.getLogger("publicpapers").handlers

    stolen = "The correlation was r = 0.22, p = 0.021 in the matrix."
    item_id = add_paper(
        client,
        doi="10.1/stolen-df",
        field="biology",
        texts=[("statistic", stolen)],
    )[0]
    make_user(client, "df-bot")
    rejected = lease_and_submit(
        client,
        "df-bot",
        item_id,
        {"check": "pvalue", "test": "r", "statistic": "0.22", "df": "0.22", "p": "0.021"},
        "r = 0.22, p = 0.021",
        label="consistent",
    )
    assert rejected.status_code == 422, rejected.text
    assert "df" in rejected.json()["message"]

    negative = "The association was r = −0.654, p = .110, df = 20."
    contrast = "The contrast was t(18) = −3.4, p = .003."
    r_id, t_id = add_paper(
        client,
        doi="10.1/unicode-minus",
        field="biology",
        texts=[("statistic", negative), ("statistic", contrast)],
    )
    r_ok = lease_and_submit(
        client,
        "df-bot",
        r_id,
        {"check": "pvalue", "test": "r", "statistic": "−0.654", "df": 20, "p": ".110"},
        "r = −0.654, p = .110, df = 20",
        label="consistent",
    )
    assert r_ok.status_code == 200, r_ok.text
    t_ok = lease_and_submit(
        client,
        "df-bot",
        t_id,
        {"check": "pvalue", "test": "t", "statistic": "−3.4", "df": 18, "p": ".003"},
        "t(18) = −3.4, p = .003",
        label="consistent",
    )
    assert t_ok.status_code == 200, t_ok.text

    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "df-bot"))
        bad_item = session.get(Item, item_id)
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=bad_item.id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
            submitted_at=utcnow(),
        )
        session.add(lease)
        session.flush()
        bad = Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=bad_item.id,
            lease_id=lease.id,
            model="test-model",
            quote="r = 0.22, p = 0.021",
            extraction={"check": "pvalue", "test": "r", "statistic": "0.22", "df": "0.22", "p": "0.021"},
            bot_label="consistent",
            server_label="consistent",
            server_evidence={"check": "pvalue"},
            fingerprint="bad-df",
            in_confirmed_result=True,
            created_at=utcnow(),
        )
        session.add(bad)
        session.commit()
        voided = void_invalid_submissions(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        assert voided == 1
        assert session.get(Submission, bad.id).voided_at is not None
        assert session.get(Submission, bad.id).in_confirmed_result is False
        assert void_invalid_submissions(session, client.app.state.storage, client.app.state.settings) == 0
    finally:
        session.close()


def test_partial_preferences_and_thousands_n(client):
    make_user(client, "partial")
    first = client.put(
        "/api/me/preferences",
        headers=auth("partial"),
        json={"fields": ["biology"], "recency": "newer"},
    )
    assert first.status_code == 200, first.text
    kinds_only = client.put(
        "/api/me/preferences",
        headers=auth("partial"),
        json={"kinds": ["statistic"]},
    )
    assert kinds_only.status_code == 200, kinds_only.text
    body = kinds_only.json()
    assert body["fields"] == ["biology"]
    assert body["recency"] == "newer"
    assert body["kinds"] == ["statistic"]
    text = "The sample was N = 1,128 and the mean score was 5.20."
    item_id = add_paper(
        client,
        doi="10.1/thousands-n",
        field="biology",
        texts=[("statistic", text)],
    )[0]
    accepted = lease_and_submit(
        client,
        "partial",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 1128},
        "N = 1,128 and the mean score was 5.20",
    )
    assert accepted.status_code == 200, accepted.text
    bound = "The contrast was t(40) = 4.00, p < .001."
    bound_id = add_paper(
        client,
        doi="10.1/p-bound",
        field="biology",
        texts=[("statistic", bound)],
    )[0]
    bounded = lease_and_submit(
        client,
        "partial",
        bound_id,
        {"check": "pvalue", "test": "t", "statistic": "4.00", "df": 40, "p": "p<.001"},
        "t(40) = 4.00, p < .001",
        label="consistent",
    )
    assert bounded.status_code == 200, bounded.text


def test_dev_auth_rejects_outside_localhost(tmp_path):
    from publicpapers.config import Settings

    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        storage_dir=str(tmp_path),
        dev_auth=True,
        public_base_url="https://publicpaper.org",
    )
    try:
        settings.assert_dev_auth_is_local()
        raise AssertionError("dev auth must stay on localhost")
    except RuntimeError:
        pass
