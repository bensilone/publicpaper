"""OpenAlex domain and subfield mapping, and item id prefixes."""

from publicpapers.fields import field_from_openalex, reclassify_field
from publicpapers.jobs.papers import reclassify_stored
from publicpapers.models import Item, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, auth, make_user


def _topic(domain: str, field: str, subfield: str, name: str) -> dict:
    return {
        "display_name": name,
        "domain": {"display_name": domain},
        "field": {"display_name": field},
        "subfield": {"display_name": subfield},
    }


def _work(*topics: dict) -> dict:
    return {"topics": list(topics)}


def test_method_topics_yield_to_the_discipline_topic():
    stats = ("Physical Sciences", "Mathematics", "Statistics and Probability")
    assert field_from_openalex(
        _work(
            _topic(*stats, "Statistical Methods and Bayesian Inference"),
            _topic("Health Sciences", "Medicine", "Surgery", "Orthopedic Surgery and Rehabilitation"),
        )
    ) == "medicine"
    assert field_from_openalex(
        _work(
            _topic("Physical Sciences", "Physics and Astronomy", "Atomic and Molecular Physics, and Optics", "Quantum algorithms"),
            _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Molecular Biology", "Enzyme Catalysis and Immobilization"),
        )
    ) == "biology"
    assert field_from_openalex(
        _work(
            _topic(*stats, "Advanced Causal Inference Techniques"),
            _topic("Health Sciences", "Medicine", "Psychiatry and Mental health", "Dementia and Cognitive Impairment Research"),
        )
    ) == "medicine"
    assert field_from_openalex(
        _work(
            _topic(*stats, "Advanced Causal Inference Techniques"),
            _topic("Health Sciences", "Medicine", "Public Health, Environmental and Occupational Health", "Physical Activity and Health"),
        )
    ) == "medicine"
    assert field_from_openalex(
        _work(
            _topic(*stats, "Markov Chains and Monte Carlo Methods"),
            _topic("Social Sciences", "Social Sciences", "Sociology and Political Science", "Urban neighborhood studies"),
        )
    ) == "social_science"
    assert field_from_openalex(
        _work(_topic(*stats, "Census and Population Estimation"))
    ) == "social_science"
    assert field_from_openalex(
        _work(
            _topic("Physical Sciences", "Physics and Astronomy", "Radiation", "Advanced X-ray Imaging Techniques"),
            _topic("Social Sciences", "Social Sciences", "Archeology", "Archaeology and ancient environmental studies"),
        )
    ) == "social_science"
    assert field_from_openalex(
        _work(
            _topic("Physical Sciences", "Mathematics", "Theoretical Computer Science", "Algorithms and Data Compression"),
            _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Molecular Biology", "Genomics and Phylogenetic Studies"),
        )
    ) == "biology"
    assert field_from_openalex(
        _work(_topic("Physical Sciences", "Computer Science", "Computer Science Applications", "Sequence index"))
    ) == "computer_science"
    assert field_from_openalex(
        _work(_topic("Physical Sciences", "Computer Science", "Bioinformatics", "BAM runtime"))
    ) == "biology"
    assert field_from_openalex(
        _work(
            _topic("Physical Sciences", "Mathematics", "Algebra and Number Theory", "Homotopy of spheres"),
            _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Molecular Biology", "Enzyme Catalysis and Immobilization"),
        )
    ) == "math"
    assert field_from_openalex(
        _work(
            _topic("Physical Sciences", "Physics and Astronomy", "Astronomy and Astrophysics", "Stars"),
            _topic("Physical Sciences", "Mathematics", "Algebra and Number Theory", "Group theory"),
        )
    ) == "physics"
    assert field_from_openalex(
        _work(_topic("Physical Sciences", "Mathematics", "Statistics and Probability", "A pure sampling method"))
    ) == "other"
    assert field_from_openalex(
        _work(
            _topic("Health Sciences", "Medicine", "Surgery", "Clinical trial"),
            _topic("Physical Sciences", "Mathematics", "Algebra and Number Theory", "Group theory"),
        )
    ) == "medicine"
    assert reclassify_field("math", subject="Census and Population Estimation", title="A regression note") == "social_science"
    assert reclassify_field("physics", subject="Archeology", title="Dentine isotopes") == "social_science"
    assert reclassify_field("math", subject="Theoretical Computer Science", title="BAM runtime") == "other"
    assert reclassify_field("math", title="On the homotopy of spheres") == "math"
    assert reclassify_field("social_science", subject="Census and Population Estimation") == "social_science"


def test_openalex_reclassify_is_idempotent(client):
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/wrist",
            title="A regression note",
            authors=[],
            year=2018,
            field="math",
            source="pmc_oa",
            public=True,
            content_hash="sha256:wrist",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.commit()
        works = {
            "10.9/wrist": _work(
                _topic("Physical Sciences", "Mathematics", "Statistics and Probability", "Statistical Methods and Bayesian Inference"),
                _topic("Health Sciences", "Medicine", "Surgery", "Orthopedic Surgery and Rehabilitation"),
            )
        }
        assert reclassify_stored(session, works) == 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "medicine"
        assert reclassify_stored(session, works) == 0
    finally:
        session.close()


def test_item_prefix_slash_and_head(client):
    item_id = add_paper(
        client,
        doi="10.9/prefix",
        field="medicine",
        texts=[("table", "Table 1. Clinical status before surgery.")],
    )[0]
    session = client.app.state.Session()
    try:
        first = session.get(Item, item_id)
        other = Item(
            id=item_id[:8] + "-ffff-4000-8000-000000000002",
            paper_id=first.paper_id,
            kind="statistic",
            position=1,
            text="Another row.",
            is_hidden_test=False,
        )
        session.add(other)
        session.commit()
    finally:
        session.close()
    make_user(client, "prefix26")
    headers = auth("prefix26")
    full = client.get(f"/api/items/{item_id}", headers=headers)
    assert full.status_code == 200, full.text
    assert full.json()["field"] == "medicine"
    assert full.json()["kind"] == "table"
    short = client.get(f"/api/items/{item_id[:8]}", headers=headers, follow_redirects=False)
    assert short.status_code == 409, short.text
    assert short.json()["error"] == "ambiguous_id"
    unique = client.get(f"/api/items/{item_id[:13]}", headers=headers, follow_redirects=False)
    assert unique.status_code == 200, unique.text
    assert unique.json()["item_id"] == item_id
    slashed = client.get(f"/api/items/{item_id}/", headers=headers, follow_redirects=False)
    assert slashed.status_code == 200, slashed.text
    assert slashed.json()["item_id"] == item_id
    head = client.head(f"/api/items/{item_id}", headers=headers, follow_redirects=False)
    assert head.status_code == 200, head.text
    missing = client.get(f"/api/items/{new_id()}", headers=headers)
    assert missing.status_code == 404
    too_short = client.get("/api/items/abc", headers=headers)
    assert too_short.status_code == 404
