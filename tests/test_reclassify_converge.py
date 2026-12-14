"""Journal names and title keywords must not take turns with an OpenAlex topic."""

from sqlalchemy import func, select

from publicpapers.checks.references import norm_doi
from publicpapers.fields import reclassify_field
from publicpapers.jobs.papers import _REFRESH_FIELDS, _needs_openalex, main, reclassify_stored
from publicpapers.models import CorpusPaper, MetadataChange, Paper
from publicpapers.service import new_id, utcnow


def _paper(session, *, doi, field, title, openalex_id=None):
    row = Paper(
        id=new_id(),
        doi=doi,
        title=title,
        authors=[],
        year=2020,
        field=field,
        source="pmc_oa",
        public=True,
        content_hash=f"sha256:{doi}",
        storage_key="",
        byte_size=1,
        openalex_id=openalex_id,
        created_at=utcnow(),
    )
    session.add(row)
    return row


def _topic(domain, field, subfield, name):
    return {
        "display_name": name,
        "domain": {"display_name": domain},
        "field": {"display_name": field},
        "subfield": {"display_name": subfield},
    }


def _refresh_only(session, works):
    """Works for the old refresh buckets, not for medicine, biology, or psychology."""
    refresh = set(_REFRESH_FIELDS)
    keep = set()
    for model in (CorpusPaper, Paper):
        for row in session.scalars(select(model)):
            if row.field in refresh and row.doi and getattr(row, "source", "") != "calibration":
                keep.add(norm_doi(row.doi))
    return {doi: work for doi, work in works.items() if norm_doi(doi) in keep}


def test_journal_names_do_not_assign_a_field():
    assert reclassify_field(
        "medicine",
        title="A methods note",
        journal="Sensors",
    ) == "medicine"
    assert reclassify_field(
        "psychology",
        title="A first description of Auslan handshapes used by young children",
        journal="Journal of Deaf Studies and Deaf Education",
        subject="Hearing Impairment and Communication",
    ) == "psychology"
    assert reclassify_field(
        "social_science",
        title="Deep learning and natural language processing",
        journal="Sensors",
    ) == "computer_science"
    assert reclassify_field(
        "computer_science",
        title="TyG-BMI AUC for hypertension using a neural network",
        journal="Sensors",
    ) == "medicine"
    assert reclassify_field(
        "computer_science",
        title="Online dance for Parkinson's disease",
        journal="Sensors",
    ) == "medicine"
    assert reclassify_field(
        "engineering",
        title="Diabetic retinopathy clinical characteristics",
        journal="Sensors",
    ) == "medicine"
    assert reclassify_field(
        "social_science",
        subject="Developmental and Educational Psychology",
        title="Hearing",
    ) == "psychology"


def test_openalex_rows_survive_three_partial_refreshes(client):
    session = client.app.state.Session()
    try:
        psych = _paper(
            session,
            doi="10.9/auslan",
            field="psychology",
            title="A first description of Auslan handshapes used by young children",
            openalex_id="https://openalex.org/W-auslan",
        )
        med = _paper(
            session,
            doi="10.9/parkinson",
            field="medicine",
            title="Online dance for Parkinson's disease using heart rate",
            openalex_id="https://openalex.org/W-parkinson",
        )
        bio = _paper(
            session,
            doi="10.9/trial",
            field="biology",
            title="A clinical trial of patients",
            openalex_id="https://openalex.org/W-trial",
        )
        med_gene = _paper(
            session,
            doi="10.9/gene",
            field="medicine",
            title="Molecular biology of the genome",
            openalex_id="https://openalex.org/W-gene",
        )
        footwear = _paper(
            session,
            doi="10.9/footwear",
            field="engineering",
            title="Cognitive footwear joint kinetics",
            openalex_id="https://openalex.org/W-footwear",
        )
        moved = _paper(
            session,
            doi="10.9/edu-psych",
            field="social_science",
            title="A methods note",
            openalex_id="https://openalex.org/W-edu",
        )
        text_ml = _paper(
            session,
            doi=None,
            field="social_science",
            title="Deep learning and natural language processing",
        )
        text_hyper = _paper(
            session,
            doi=None,
            field="computer_science",
            title="TyG-BMI AUC for hypertension using a neural network",
        )
        session.flush()
        corpus = CorpusPaper(
            id=new_id(),
            doi=moved.doi,
            title=moved.title,
            journal="Journal of Deaf Studies and Deaf Education",
            year=2020,
            field="social_science",
            subject="Developmental and Educational Psychology",
            source="europepmc",
            source_url="https://example.test/edu",
            paper_id=moved.id,
            openalex_id=moved.openalex_id,
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        sensors = CorpusPaper(
            id=new_id(),
            doi=med.doi,
            title=med.title,
            journal="Sensors",
            year=2020,
            field="medicine",
            subject="Physical Activity and Health",
            source="europepmc",
            source_url="https://example.test/sensors",
            paper_id=med.id,
            openalex_id=med.openalex_id,
            sample_key=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add_all([corpus, sensors])
        session.commit()
        works = {
            "10.9/auslan": {
                "topics": [
                    _topic(
                        "Social Sciences",
                        "Psychology",
                        "Developmental and Educational Psychology",
                        "Hearing Impairment and Communication",
                    )
                ]
            },
            "10.9/parkinson": {
                "topics": [
                    _topic(
                        "Health Sciences",
                        "Medicine",
                        "Public Health, Environmental and Occupational Health",
                        "Physical Activity and Health",
                    )
                ]
            },
            "10.9/edu-psych": {
                "topics": [
                    _topic(
                        "Social Sciences",
                        "Psychology",
                        "Developmental and Educational Psychology",
                        "Hearing Impairment and Communication",
                    )
                ]
            },
        }
        assert reclassify_stored(session, _refresh_only(session, works)) == 3
        session.commit()
        session.expire_all()
        assert session.get(Paper, psych.id).field == "psychology"
        assert session.get(Paper, med.id).field == "medicine"
        assert session.get(CorpusPaper, sensors.id).field == "medicine"
        assert session.get(Paper, bio.id).field == "biology"
        assert session.get(Paper, med_gene.id).field == "medicine"
        assert session.get(Paper, footwear.id).field == "engineering"
        assert session.get(Paper, moved.id).field == "psychology"
        assert session.get(Paper, moved.id).field_source == "openalex"
        assert session.get(CorpusPaper, corpus.id).field == "psychology"
        assert session.get(CorpusPaper, corpus.id).field_source == "openalex"
        assert session.get(Paper, text_ml.id).field == "computer_science"
        assert session.get(Paper, text_ml.id).field_source is None
        assert session.get(Paper, text_hyper.id).field == "medicine"
        assert session.scalar(
            select(func.count()).select_from(MetadataChange).where(MetadataChange.paper_id == moved.id)
        ) == 1
        assert reclassify_stored(session, _refresh_only(session, works)) == 0
        assert reclassify_stored(session, {}) == 0
        session.expire_all()
        assert session.get(Paper, moved.id).field == "psychology"
        assert session.get(Paper, med.id).field == "medicine"
        assert session.get(Paper, psych.id).field == "psychology"
        # The live topic stamps the medicine row once it is loaded.
        assert reclassify_stored(session, {"10.9/parkinson": works["10.9/parkinson"]}) == 0
        session.commit()
        session.expire_all()
        assert session.get(Paper, med.id).field == "medicine"
        assert session.get(Paper, med.id).field_source == "openalex"
        assert session.get(CorpusPaper, sensors.id).field_source == "openalex"
        assert reclassify_stored(session, {}) == 0
    finally:
        session.close()


def test_needs_openalex_skips_a_stored_topic():
    class Row:
        def __init__(self, doi, field_source, topic_field_id, field_override=None):
            self.doi = doi
            self.field_source = field_source
            self.topic_field_id = topic_field_id
            self.field_override = field_override

    assert _needs_openalex(Row("10.1/a", None, None))
    assert not _needs_openalex(Row("10.1/a", "openalex", None))
    assert not _needs_openalex(Row("10.1/a", None, "27"))
    assert not _needs_openalex(Row(None, None, None))


def test_dry_run_flag(monkeypatch):
    seen = {}

    def fake(*, dry_run=False, doi_cap=None):
        seen["dry_run"] = dry_run
        seen["doi_cap"] = doi_cap
        return 0

    monkeypatch.setattr("publicpapers.jobs.papers.reclassify", fake)
    assert main(["reclassify", "--dry-run"]) == 0
    assert seen["dry_run"] is True
    assert main(["reclassify"]) == 0
    assert seen["dry_run"] is False
