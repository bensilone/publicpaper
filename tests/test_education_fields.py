"""Education research is social science, and reclassify closes a matching suggestion."""

from sqlalchemy import func, select

from publicpapers.fields import field_from_openalex, field_from_text, reclassify_field
from publicpapers.jobs.papers import reclassify_stored
from publicpapers.models import Contributor, Item, MetadataChange, MetadataSuggestion, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import auth, make_user


def _education_topic(*, display: str, field: str, subfield: str, domain: str, field_id: str = "", subfield_id: str = "") -> dict:
    return {
        "display_name": display,
        "field": {"display_name": field, "id": field_id},
        "subfield": {"display_name": subfield, "id": subfield_id},
        "domain": {"display_name": domain},
    }


def test_education_and_arts_are_not_medicine_or_biology():
    assert field_from_text("A math-education data sheet for classroom students") == "social_science"
    assert field_from_text("Art education and the visual arts curriculum") == "social_science"
    assert field_from_text("Clinical patients in hospital with diabetes") == "medicine"
    assert (
        field_from_openalex(
            {
                "primary_topic": _education_topic(
                    display="Art education",
                    field="Agricultural and Biological Sciences",
                    subfield="Ecology",
                    domain="Life Sciences",
                )
            }
        )
        == "social_science"
    )


def test_education_openalex_and_titles_are_not_math():
    timss = {
        "primary_topic": _education_topic(
            display="TIMSS mathematics achievement",
            field="Education",
            subfield="Education",
            domain="Social Sciences",
            field_id="https://openalex.org/fields/33",
            subfield_id="https://openalex.org/subfields/3304",
        ),
        "topics": [
            _education_topic(
                display="Group theory",
                field="Mathematics",
                subfield="Algebra and Number Theory",
                domain="Physical Sciences",
            )
        ],
    }
    assert field_from_openalex(timss) == "social_science"
    assert field_from_openalex(
        {
            "topics": [
                _education_topic(
                    display="Mathematics achievement",
                    field="",
                    subfield="",
                    domain="Social Sciences",
                    field_id="https://openalex.org/fields/33",
                    subfield_id="https://openalex.org/subfields/3304",
                )
            ]
        }
    ) == "social_science"
    assert field_from_openalex(
        {
            "topics": [
                _education_topic(
                    display="Homotopy of spheres",
                    field="Mathematics",
                    subfield="Algebra and Number Theory",
                    domain="Physical Sciences",
                ),
                _education_topic(
                    display="Mathematics education",
                    field="Education",
                    subfield="Education",
                    domain="Social Sciences",
                ),
            ]
        }
    ) == "math"
    assert field_from_text("TIMSS 2023 mathematics achievement of students") == "social_science"
    assert field_from_text("TIMSS 2023 mathematics achievement of students") != "math"
    assert reclassify_field("math", title="TIMSS 2023 mathematics achievement of students in school") == "social_science"
    assert reclassify_field("math", title="PISA curriculum and classroom teachers") == "social_science"
    assert reclassify_field("math", title="School questionnaire versus math correct-rate") == "social_science"
    assert reclassify_field("math", title="On the homotopy of spheres") == "math"
    assert reclassify_field("math", title="An introduction to statistics") == "other"


def _paper(session, *, doi: str, field: str, title: str, override: str | None = None) -> tuple[Paper, Item]:
    paper = Paper(
        id=new_id(),
        doi=doi,
        title=title,
        authors=[],
        year=2023,
        field=field,
        field_override=override,
        source="pmc_oa",
        public=True,
        content_hash="sha256:" + (doi or "none"),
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
        text="Table 1. Scores.",
        is_hidden_test=False,
    )
    session.add(item)
    session.flush()
    return paper, item


def _suggestion(session, paper: Paper, item: Item, proposed: str, suggester_id: str) -> MetadataSuggestion:
    check = Item(
        id=new_id(),
        paper_id=paper.id,
        kind="metadata_check",
        position=9,
        text="Metadata check.",
        is_hidden_test=False,
        sample_key=10,
    )
    session.add(check)
    session.flush()
    row = MetadataSuggestion(
        id=new_id(),
        item_id=item.id,
        paper_id=paper.id,
        suggester_id=suggester_id,
        check_item_id=check.id,
        kind="wrong_field",
        proposed_value=proposed,
        reason="The OpenAlex field is not mathematics at all.",
        evidence="OpenAlex field Education, domain Social Sciences, topic TIMSS.",
        status="open",
        created_at=utcnow(),
    )
    session.add(row)
    session.flush()
    return row


def test_reclassify_closes_a_matching_suggestion_and_records_history(client):
    make_user(client, "edu")
    session = client.app.state.Session()
    try:
        paper, item = _paper(
            session,
            doi=None,
            field="math",
            title="TIMSS 2023 mathematics achievement of students in school",
        )
        suggester = session.scalar(select(Contributor).where(Contributor.github_login == "edu"))
        suggestion = _suggestion(session, paper, item, "social_science", suggester.id)
        session.commit()
        suggestion_id = suggestion.id
        item_id = item.id
        check_id = suggestion.check_item_id
        assert reclassify_stored(session) == 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "social_science"
        assert session.get(Paper, paper.id).field_override is None
        closed = session.get(MetadataSuggestion, suggestion_id)
        assert closed.status == "reclassified"
        assert session.get(Item, check_id).retired_at is not None
        assert reclassify_stored(session) == 0
        session.commit()
    finally:
        session.close()
    history = client.get(f"/api/items/{item_id}/metadata-history", headers=auth("edu"))
    assert history.status_code == 200, history.text
    change = history.json()["changes"][0]
    assert change["source"] == "reclassify"
    assert change["old_value"] == "math"
    assert change["new_value"] == "social_science"
    assert change["suggester"] is None
    assert "suggestion_id" not in change
    session = client.app.state.Session()
    try:
        assert session.scalar(select(func.count()).select_from(MetadataChange)) == 1
    finally:
        session.close()


def test_field_override_blocks_reclassify_and_leaves_the_suggestion(client):
    make_user(client, "locked")
    session = client.app.state.Session()
    try:
        suggester = session.scalar(select(Contributor).where(Contributor.github_login == "locked"))
        paper, item = _paper(
            session,
            doi="10.9/locked-math",
            field="math",
            title="TIMSS 2023 mathematics achievement of students in school",
            override="math",
        )
        suggestion = _suggestion(session, paper, item, "social_science", suggester.id)
        session.commit()
        assert reclassify_stored(session) == 0
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "math"
        assert session.get(MetadataSuggestion, suggestion.id).status == "open"
        assert session.get(Item, suggestion.check_item_id).retired_at is None
        assert session.scalar(select(func.count()).select_from(MetadataChange)) == 0
    finally:
        session.close()


def test_reclassify_from_openalex_closes_the_suggestion(client):
    make_user(client, "enzyme")
    session = client.app.state.Session()
    try:
        suggester = session.scalar(select(Contributor).where(Contributor.github_login == "enzyme"))
        paper, item = _paper(session, doi="10.9/enzyme-edu", field="math", title="A methods note")
        suggestion = _suggestion(session, paper, item, "biology", suggester.id)
        session.commit()
        works = {
            "10.9/enzyme-edu": {
                "topics": [
                    {
                        "display_name": "Enzyme catalysis",
                        "field": {"display_name": "Biochemistry, Genetics and Molecular Biology"},
                        "subfield": {"display_name": "Molecular Biology"},
                        "domain": {"display_name": "Life Sciences"},
                    }
                ]
            }
        }
        assert reclassify_stored(session, works) >= 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "biology"
        assert session.get(MetadataSuggestion, suggestion.id).status == "reclassified"
        assert reclassify_stored(session, works) == 0
    finally:
        session.close()
