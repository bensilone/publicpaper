"""Engineering, computer science, and psychology are their own fields."""

from sqlalchemy import select

from publicpapers.fields import field_from_openalex, field_from_text, reclassify_field
from publicpapers.jobs.papers import reclassify_stored
from publicpapers.models import Contributor, Item, MetadataSuggestion, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_OK, auth, make_user


def _topic(domain, field, subfield, name, *, field_id="", subfield_id=""):
    return {
        "display_name": name,
        "domain": {"display_name": domain},
        "field": {"display_name": field, "id": field_id},
        "subfield": {"display_name": subfield, "id": subfield_id},
    }


def test_openalex_and_keywords_for_the_new_fields():
    assert field_from_openalex(
        {"topics": [_topic("Physical Sciences", "Computer Science", "Artificial Intelligence", "Neural language models", field_id="https://openalex.org/fields/17", subfield_id="https://openalex.org/subfields/1702")]}
    ) == "computer_science"
    assert field_from_openalex(
        {"topics": [_topic("Physical Sciences", "Engineering", "Electrical and Electronic Engineering", "RFID antennas", field_id="https://openalex.org/fields/22", subfield_id="https://openalex.org/subfields/2208")]}
    ) == "engineering"
    assert field_from_openalex(
        {"topics": [_topic("Physical Sciences", "Energy", "Energy Engineering and Power Technology", "Grid storage", field_id="https://openalex.org/fields/21")]}
    ) == "engineering"
    assert field_from_openalex(
        {"topics": [_topic("Physical Sciences", "Materials Science", "Materials Chemistry", "Alloy", field_id="https://openalex.org/fields/25")]}
    ) == "chemistry"
    assert field_from_openalex(
        {"topics": [_topic("Physical Sciences", "Chemical Engineering", "Catalysis", "Catalyst")]}
    ) == "chemistry"
    assert field_from_openalex(
        {"topics": [_topic("Life Sciences", "Neuroscience", "Cognitive Neuroscience", "Visual cortex", field_id="https://openalex.org/fields/28")]}
    ) == "biology"
    assert field_from_openalex(
        {
            "topics": [
                _topic(
                    "Social Sciences",
                    "Psychology",
                    "Clinical Psychology",
                    "Depression scales",
                    field_id="https://openalex.org/fields/32",
                    subfield_id="https://openalex.org/subfields/3203",
                )
            ]
        }
    ) == "psychology"
    assert field_from_openalex(
        {
            "topics": [
                _topic("Physical Sciences", "Mathematics", "Algebra and Number Theory", "Homotopy of spheres"),
                _topic("Physical Sciences", "Computer Science", "Software", "A library"),
            ]
        }
    ) == "math"
    assert field_from_openalex(
        {"topics": [_topic("", "", "", "", field_id="https://openalex.org/fields/17", subfield_id="https://openalex.org/subfields/1702")]}
    ) == "computer_science"
    assert field_from_openalex(
        {"topics": [_topic("", "", "", "", field_id="https://openalex.org/fields/21", subfield_id="https://openalex.org/subfields/2105")]}
    ) == "engineering"
    assert field_from_openalex(
        {"topics": [_topic("", "", "", "", field_id="https://openalex.org/fields/32", subfield_id="https://openalex.org/subfields/3201")]}
    ) == "psychology"
    assert field_from_text("A machine learning dataset benchmark for NLP") == "computer_science"
    assert field_from_text("A software algorithm") == "computer_science"
    assert field_from_text("RFID antenna circuit for a sensor") == "engineering"
    assert field_from_text("Mechanical and electrical design") == "engineering"
    assert field_from_text("Personality and a cognitive behavioral experiment") == "psychology"
    assert field_from_text("A psychological study of participants' anxiety and depression scales") == "psychology"
    assert field_from_text("A clinical trial of patients in hospital with depression") == "medicine"
    assert field_from_text("TIMSS mathematics achievement of students") == "social_science"
    assert field_from_text("Cognitive neuroscience of the visual cortex") == "biology"
    assert reclassify_field("social_science", title="Deep learning and neural networks") == "computer_science"
    assert reclassify_field("social_science", title="Civil engineering of a structural beam") == "engineering"
    assert reclassify_field("social_science", title="Personality and participants' anxiety scales") == "psychology"
    assert reclassify_field("math", title="On the homotopy of spheres") == "math"
    assert reclassify_field("medicine", title="A clinical trial of patients with depression") == "medicine"


def test_empty_interests_can_draw_a_new_field_and_checks_follow_the_proposal(client):
    make_user(client, "cs-suggester")
    make_user(client, "cs-reader")
    make_user(client, "physics-reader")
    make_user(client, "anyone")
    client.app.state.settings.corpus_open_rate = 0
    client.put("/api/me/preferences", headers=auth("cs-reader"), json={"fields": ["computer_science"]})
    client.put("/api/me/preferences", headers=auth("physics-reader"), json={"fields": ["physics"]})
    client.put("/api/me/preferences", headers=auth("anyone"), json={"fields": []})
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/ml-paper",
            title="Deep learning",
            authors=[],
            year=2020,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:ml",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        item = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="table",
            position=0,
            text=MEAN_OK,
            is_hidden_test=False,
        )
        session.add(item)
        physics = Paper(
            id=new_id(),
            doi="10.9/stars",
            title="Stars",
            authors=[],
            year=2020,
            field="physics",
            source="pmc_oa",
            public=True,
            content_hash="sha256:stars",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(physics)
        session.flush()
        session.add(
            Item(
                id=new_id(),
                paper_id=physics.id,
                kind="statistic",
                position=0,
                text=MEAN_OK,
                is_hidden_test=False,
            )
        )
        suggester = session.scalar(select(Contributor).where(Contributor.github_login == "cs-suggester"))
        check = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="metadata_check",
            position=3,
            text="Metadata check.",
            is_hidden_test=False,
            sample_key=4,
        )
        session.add(check)
        session.flush()
        suggestion = MetadataSuggestion(
            id=new_id(),
            item_id=item.id,
            paper_id=paper.id,
            suggester_id=suggester.id,
            check_item_id=check.id,
            kind="wrong_field",
            proposed_value="computer_science",
            reason="The OpenAlex field is Computer Science, not social science.",
            evidence="OpenAlex field Computer Science, id 17, subfield Artificial Intelligence.",
            status="open",
            created_at=utcnow(),
        )
        session.add(suggestion)
        session.commit()
        suggester.fields = ["computer_science"]
        session.commit()
        suggestion_id = suggestion.id
        item_id = item.id
    finally:
        session.close()
    missed = client.post("/api/assignments", headers=auth("cs-suggester"), json={})
    assert missed.status_code == 404
    drawn = client.post("/api/assignments", headers=auth("cs-reader"), json={})
    assert drawn.status_code == 200, drawn.text
    assert drawn.json()["item"]["kind"] == "metadata_check"
    physics = client.post("/api/assignments", headers=auth("physics-reader"), json={})
    assert physics.status_code == 200, physics.text
    assert physics.json()["item"]["kind"] != "metadata_check"
    client.post(
        f"/api/assignments/{physics.json()['lease_id']}/release",
        headers=auth("physics-reader"),
        json={"reason": "skip"},
    )
    # The only physics item was just released. The open check is not in this field.
    assert client.post("/api/assignments", headers=auth("physics-reader"), json={}).status_code == 404
    listed = client.get(f"/api/items/{item_id}/metadata-suggestions", headers=auth("cs-reader"))
    assert listed.status_code == 200, listed.text
    row = listed.json()["suggestions"][0]
    assert row["suggestion_id"] == suggestion_id
    assert row["status"] == "open"
    assert row["proposed_value"] == "computer_science"
    assert row["agree"] == 0
    assert "suggester" not in row
    assert "evidence" not in row
    page = client.get("/")
    assert 'value="computer_science"' in page.text
    assert "Computer Science" in page.text
    account = client.get("/me", headers=auth("cs-reader"))
    assert account.status_code == 200
    assert "Computer Science" in account.text
    prefs = client.get("/api/me/preferences", headers=auth("anyone")).json()
    assert prefs["fields"] == []
    assert prefs["field_labels"]["computer_science"] == "Computer Science"
    assert prefs["field_labels"]["engineering"] == "Engineering"
    assert prefs["field_labels"]["psychology"] == "Psychology"


def test_reclassify_moves_social_science_and_respects_override(client):
    session = client.app.state.Session()
    try:
        moved = Paper(
            id=new_id(),
            doi="10.9/nlp",
            title="Deep learning and natural language processing",
            authors=[],
            year=2021,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:nlp",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        locked = Paper(
            id=new_id(),
            doi="10.9/locked-cs",
            title="Deep learning and natural language processing",
            authors=[],
            year=2021,
            field="social_science",
            field_override="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:locked",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add_all([moved, locked])
        session.commit()
        assert reclassify_stored(session) >= 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, moved.id).field == "computer_science"
        assert session.get(Paper, locked.id).field == "social_science"
        assert reclassify_stored(session) == 0
    finally:
        session.close()


def test_openalex_work_moves_social_science_when_the_topic_is_psychology(client):
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/scales",
            title="A study",
            authors=[],
            year=2018,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:scales",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        locked = Paper(
            id=new_id(),
            doi="10.9/scales-locked",
            title="A study",
            authors=[],
            year=2018,
            field="social_science",
            field_override="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:scales-locked",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add_all([paper, locked])
        session.commit()
        work = {
            "topics": [
                _topic(
                    "Social Sciences",
                    "Psychology",
                    "Clinical Psychology",
                    "Scale development",
                    field_id="https://openalex.org/fields/32",
                    subfield_id="https://openalex.org/subfields/3203",
                )
            ]
        }
        works = {"10.9/scales": work, "10.9/scales-locked": work}
        assert reclassify_stored(session, works) >= 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "psychology"
        assert session.get(Paper, locked.id).field == "social_science"
        assert session.get(Paper, locked.id).field_override == "social_science"
        assert reclassify_stored(session, works) == 0
    finally:
        session.close()


def test_empty_and_any_draw_engineering(client):
    make_user(client, "blank")
    make_user(client, "every")
    make_user(client, "biologist")
    client.app.state.settings.corpus_open_rate = 0
    client.put("/api/me/preferences", headers=auth("blank"), json={"fields": []})
    client.put("/api/me/preferences", headers=auth("every"), json={"fields": ["any"]})
    client.put("/api/me/preferences", headers=auth("biologist"), json={"fields": ["biology"]})
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/beam",
            title="A beam",
            authors=[],
            year=2016,
            field="engineering",
            source="pmc_oa",
            public=True,
            content_hash="sha256:beam",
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
                kind="statistic",
                position=0,
                text=MEAN_OK,
                is_hidden_test=False,
            )
        )
        session.commit()
    finally:
        session.close()
    for login in ("blank", "every"):
        drawn = client.post("/api/assignments", headers=auth(login), json={})
        assert drawn.status_code == 200, drawn.text
        assert drawn.json()["item"]["field"] == "engineering"
        client.post(
            f"/api/assignments/{drawn.json()['lease_id']}/release",
            headers=auth(login),
            json={"reason": "skip"},
        )
    assert client.post("/api/assignments", headers=auth("biologist"), json={}).status_code == 404
