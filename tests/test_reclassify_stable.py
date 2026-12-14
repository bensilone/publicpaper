"""OpenAlex and title keywords must not take turns relabeling the same paper."""

from sqlalchemy import func, select

from publicpapers.checks.references import norm_doi
from publicpapers.jobs.papers import _REFRESH_FIELDS, _print_field_changes, reclassify_stored
from publicpapers.models import CorpusPaper, MetadataChange, Paper
from publicpapers.service import new_id, utcnow


def _paper(session, *, doi, field, title, override=None):
    row = Paper(
        id=new_id(),
        doi=doi,
        title=title,
        authors=[],
        year=2019,
        field=field,
        field_override=override,
        source="pmc_oa",
        public=True,
        content_hash=f"sha256:{doi}",
        storage_key="",
        byte_size=1,
        created_at=utcnow(),
    )
    session.add(row)
    return row


def _topic(domain, field, subfield, name, *, field_id="", subfield_id=""):
    return {
        "display_name": name,
        "domain": {"display_name": domain},
        "field": {"display_name": field, "id": field_id},
        "subfield": {"display_name": subfield, "id": subfield_id},
    }


def _refreshed_works(session, works):
    """Works production would fetch: rows still labeled math, physics, social science, or other."""
    refresh = set(_REFRESH_FIELDS)
    keep = set()
    for row in session.scalars(select(CorpusPaper)):
        if row.field in refresh and row.doi:
            keep.add(norm_doi(row.doi))
    for row in session.scalars(select(Paper)):
        if row.field in refresh and row.doi and row.source != "calibration":
            keep.add(norm_doi(row.doi))
    return {doi: work for doi, work in works.items() if norm_doi(doi) in keep}


def test_reclassify_second_pass_changes_nothing(client, capsys):
    session = client.app.state.Session()
    try:
        cs = _paper(
            session,
            doi="10.9/cs-topic",
            field="social_science",
            title="Deep learning for classroom students",
        )
        psych = _paper(
            session,
            doi="10.9/psych-topic",
            field="social_science",
            title="Personality scales for students in school",
        )
        edu = _paper(
            session,
            doi="10.9/edu-topic",
            field="math",
            title="On the homotopy of spheres",
        )
        math_row = _paper(
            session,
            doi="10.9/math-topic",
            field="social_science",
            title="A mathematical introduction to statistics",
        )
        physics = _paper(
            session,
            doi="10.9/physics-topic",
            field="other",
            title="Physical properties of a lattice",
        )
        text_cs = _paper(
            session,
            doi="10.9/text-cs",
            field="social_science",
            title="Deep learning and natural language processing",
        )
        text_edu = _paper(
            session,
            doi="10.9/text-edu",
            field="math",
            title="TIMSS mathematics achievement of students in school",
        )
        text_math = _paper(
            session,
            doi="10.9/text-math",
            field="math",
            title="On the homotopy of spheres",
        )
        locked = _paper(
            session,
            doi="10.9/locked-topic",
            field="social_science",
            title="Deep learning and neural networks",
            override="social_science",
        )
        engineering = _paper(
            session,
            doi="10.9/eng-topic",
            field="social_science",
            title="School students and an RFID sensor",
        )
        session.flush()
        corpus = CorpusPaper(
            id=new_id(),
            doi=engineering.doi,
            title=engineering.title,
            journal="Sensors",
            year=2019,
            field="social_science",
            subject="Electrical and Electronic Engineering",
            source="europepmc",
            source_url="https://example.test/eng",
            paper_id=engineering.id,
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(corpus)
        session.commit()
        works = {
            "10.9/cs-topic": {
                "topics": [
                    _topic(
                        "Physical Sciences",
                        "Computer Science",
                        "Artificial Intelligence",
                        "Language models",
                        field_id="https://openalex.org/fields/17",
                        subfield_id="https://openalex.org/subfields/1702",
                    )
                ]
            },
            "10.9/eng-topic": {
                "topics": [
                    _topic(
                        "Physical Sciences",
                        "Engineering",
                        "Electrical and Electronic Engineering",
                        "RFID antennas",
                        field_id="https://openalex.org/fields/22",
                        subfield_id="https://openalex.org/subfields/2208",
                    )
                ]
            },
            "10.9/psych-topic": {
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
            },
            "10.9/edu-topic": {
                "topics": [
                    _topic(
                        "Social Sciences",
                        "Education",
                        "Education",
                        "Mathematics education",
                        field_id="https://openalex.org/fields/33",
                        subfield_id="https://openalex.org/subfields/3304",
                    )
                ]
            },
            "10.9/math-topic": {
                "topics": [
                    _topic(
                        "Physical Sciences",
                        "Mathematics",
                        "Algebra and Number Theory",
                        "Homotopy",
                    )
                ]
            },
            "10.9/physics-topic": {
                "topics": [
                    _topic(
                        "Physical Sciences",
                        "Physics and Astronomy",
                        "Astronomy and Astrophysics",
                        "Stars",
                    )
                ]
            },
            "10.9/locked-topic": {
                "topics": [
                    _topic(
                        "Physical Sciences",
                        "Computer Science",
                        "Artificial Intelligence",
                        "Language models",
                        field_id="https://openalex.org/fields/17",
                    )
                ]
            },
        }
        moves: list[tuple[str, str, str]] = []
        assert reclassify_stored(session, works, moves) == 8
        session.commit()
        session.expire_all()
        assert session.get(Paper, cs.id).field == "computer_science"
        assert session.get(Paper, cs.id).field_source == "openalex"
        assert session.get(Paper, engineering.id).field == "engineering"
        assert session.get(CorpusPaper, corpus.id).field == "engineering"
        assert session.get(CorpusPaper, corpus.id).field_source == "openalex"
        assert session.get(Paper, psych.id).field == "psychology"
        assert session.get(Paper, edu.id).field == "social_science"
        assert session.get(Paper, math_row.id).field == "math"
        assert session.get(Paper, physics.id).field == "physics"
        assert session.get(Paper, text_cs.id).field == "computer_science"
        assert session.get(Paper, text_cs.id).field_source is None
        assert session.get(Paper, text_edu.id).field == "social_science"
        assert session.get(Paper, text_math.id).field == "math"
        assert session.get(Paper, locked.id).field == "social_science"
        assert session.get(Paper, locked.id).field_override == "social_science"
        assert session.get(Paper, locked.id).field_source is None
        change = session.scalar(select(MetadataChange).where(MetadataChange.paper_id == cs.id))
        assert change is not None and change.source == "reclassify"
        assert session.scalar(
            select(func.count()).select_from(MetadataChange).where(MetadataChange.paper_id == cs.id)
        ) == 1
        _print_field_changes(moves)
        printed = capsys.readouterr().out
        assert "social_science -> computer_science" in printed
        assert "10.9/cs-topic" in printed

        # Pass 2 refetches only rows still in the refresh set. Pass 3 has no OpenAlex payload.
        assert reclassify_stored(session, _refreshed_works(session, works), []) == 0
        assert reclassify_stored(session, {}, []) == 0
        session.expire_all()
        assert session.get(Paper, cs.id).field == "computer_science"
        assert session.get(Paper, engineering.id).field == "engineering"
        assert session.get(CorpusPaper, corpus.id).field == "engineering"
        assert session.get(Paper, math_row.id).field == "math"
        assert session.get(Paper, physics.id).field == "physics"
        assert session.get(Paper, edu.id).field == "social_science"
        assert session.scalar(
            select(func.count()).select_from(MetadataChange).where(MetadataChange.paper_id == cs.id)
        ) == 1
    finally:
        session.close()
