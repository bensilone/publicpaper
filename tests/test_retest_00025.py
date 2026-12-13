"""Math and physics come from the OpenAlex primary topic, and item lookup is read-only."""

from publicpapers.fields import field_from_openalex, field_from_text, reclassify_field
from publicpapers.jobs.papers import reclassify_stored
from publicpapers.models import Item, Lease, Paper
from publicpapers.service import ApiError, new_id, utcnow
from tests.test_api import add_paper, auth, make_user

TITLES = {
    "Clinical status before surgery of the cohort": "medicine",
    "Blood type distributions in Bulgaria": "medicine",
    "An fMRI study of math-anxiety": "psychology",
    "Exercise lactate and VO2 in trained adults": "biology",
    "A bioinformatics pipeline for variant calls": "biology",
    "Biochemistry of the kinase sample": "biology",
}


def test_these_titles_are_not_math_or_physics():
    assert field_from_text("An introduction to statistics") is None
    assert reclassify_field("math", title="An introduction to statistics") == "other"
    assert reclassify_field("other", title="An introduction to statistics") == "other"
    assert reclassify_field("math", title="On the homotopy of spheres") == "math"
    assert field_from_text("On the homotopy of spheres") is None
    for title, field in TITLES.items():
        assert field_from_text(title) == field, title
        assert reclassify_field("math", title=title) == field
        assert reclassify_field("physics", title=title) == field
        assert reclassify_field(field, title=title) == field
    assert field_from_openalex(
        {
            "topics": [
                {"display_name": "Math anxiety", "field": {"display_name": "Mathematics"}},
                {"display_name": "Elliptic curves", "field": {"display_name": "Mathematics"}},
            ]
        }
    ) == "psychology"
    assert field_from_openalex(
        {"topics": [{"display_name": "Biochemistry of enzymes", "field": {"display_name": "Physics and Astronomy"}}]}
    ) == "biology"
    assert field_from_openalex(
        {"topics": [{"display_name": "Elliptic curves", "field": {"display_name": "Mathematics"}}]}
    ) == "math"
    assert field_from_openalex(
        {
            "topics": [
                {"display_name": "Clinical trial", "field": {"display_name": "Medicine"}},
                {"display_name": "Group theory", "field": {"display_name": "Mathematics"}},
            ]
        }
    ) == "medicine"


def test_reclassify_moves_a_clinical_title_once(client):
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/clinical-math",
            title="Clinical status before surgery",
            authors=[],
            year=2020,
            field="math",
            source="pmc_oa",
            public=True,
            content_hash="sha256:clin",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.commit()
        assert reclassify_stored(session) == 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "medicine"
        assert reclassify_stored(session) == 0
    finally:
        session.close()


def test_item_lookup_is_read_only(client):
    item_id = add_paper(
        client,
        doi="10.9/lookup",
        field="biology",
        texts=[("statistic", "The mean was 5.20 (N = 10).")],
    )[0]
    session = client.app.state.Session()
    try:
        paper_id = session.get(Item, item_id).paper_id
    finally:
        session.close()
    denied = client.get(f"/api/items/{item_id}")
    assert denied.status_code == 401
    make_user(client, "lookup25")
    headers = auth("lookup25")
    before = client.get("/api/me/preferences", headers=headers)
    viewed = client.get(f"/api/items/{item_id}", headers=headers)
    assert viewed.status_code == 200, viewed.text
    body = viewed.json()
    assert body["item_id"] == item_id
    assert body["paper_id"] == paper_id
    assert body["kind"] == "statistic"
    assert body["field"] == "biology"
    assert "confirmed_label" not in body
    assert "text" not in body
    assert "quote" not in body
    assert "outcome" not in body
    missing = client.get(f"/api/items/{new_id()}", headers=headers)
    assert missing.status_code == 404
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        leases = session.scalars(select(Lease)).all()
        assert leases == []
    finally:
        session.close()
    assert before.status_code == 200


def test_assignment_retries_a_missed_probe_once(client, monkeypatch):
    add_paper(client, doi="10.9/retry", field="biology", texts=[("statistic", "The mean was 5.20 (N = 10).")])
    make_user(client, "retry25")
    headers = auth("retry25")
    client.put("/api/me/preferences", headers=headers, json={"fields": ["biology"], "recency": "any", "kinds": ["statistic"]})
    import publicpapers.service as service

    calls = {"n": 0}
    real = service._choose_public_item

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ApiError(404, "no_items", "miss")
        return real(*args, **kwargs)

    monkeypatch.setattr(service, "_choose_public_item", wrapped)
    assigned = client.post("/api/assignments", headers=headers, json={})
    assert assigned.status_code == 200, assigned.text
    assert calls["n"] == 2
    assert assigned.json()["item"]["field"] == "biology"
