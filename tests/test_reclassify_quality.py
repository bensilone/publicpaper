"""Clinical medicine stays medicine. The bad parent-id moves do not."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select

from publicpapers.fields import clinical_medicine_text, field_from_openalex, medicine_may_leave, reclassify_field
from publicpapers.jobs.papers import _parse_since, _primary_destination, reclassify_stored, revert_reclassify
from publicpapers.models import CorpusPaper, MetadataChange, Paper
from publicpapers.service import new_id, utcnow


def _row(**kwargs):
    base = dict(
        topics_json=None,
        field_override=None,
        field_source=None,
        topic_field_id=None,
        topic_subfield_id=None,
        topic_field="",
        topic_subfield="",
        subject="",
        title="",
        abstract_text="",
        field="medicine",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_clinical_and_veterinary_medicine_are_not_rewritten():
    """Fixture counts for the pairs the live run moved.

    A biochemistry or cell parent does not override a clinical title.
    Veterinary field id 34 is medicine. A non-clinical cell-culture row can
    still move medicine to biology.
    """
    cases = [
        ("breast cancer response", "13", "medicine", None),
        ("sterile lymphadenitis in a cat", "13", "medicine", None),
        ("serum creatinine in dogs", "34", "medicine", None),
        ("A rare cause of partial small bowel obstruction", "13", "medicine", None),
        ("Stroke Mimicking Thalamotomy in Primary Familial Brain Calcification", "13", "medicine", None),
        ("Synergistic application of antibiotics and hyperbaric oxygen therapy", "13", "medicine", None),
        ("Adverse maternal and fetal outcomes in mouse models of prenatal infections", "13", "medicine", None),
        ("Electrode position, size, and orientation determine efficacy of cervical epidural stimulation", "13", "medicine", None),
        ("Decreased Antimicrobial Resistance Gene Richness Following Fecal Microbiota, live-jslm", "13", "medicine", None),
        ("yeast cell culture assay", "13", "medicine", "biology"),
        ("mosquito bionomics in the dry season", "13", "medicine", "biology"),
        ("Leishmania transcriptome of the promastigote", "13", "medicine", "biology"),
        (
            "Synaptic effects of interleukin-6 on human iPSC-derived dopaminergic neurons",
            "13",
            "medicine",
            "biology",
        ),
        (
            "Circadian tryptophan metabolism contributes to systemic aryl hydrocarbon receptor activity",
            "13",
            "medicine",
            "biology",
        ),
        (
            "The WHO Enhanced Gonococcal Antimicrobial Surveillance Programme identifies ceftriaxone resistance",
            "13",
            "medicine",
            None,
        ),
        ("Pseudomonas aeruginosa infection in patients in the ICU", "13", "medicine", None),
        ("Virtual reality commentary on intermittent exotropia", "13", "medicine", None),
        ("Venous thromboembolism and cerebrospinal fluid biomarkers", "13", "medicine", None),
        ("classroom achievement and schools", "27", "social_science", "medicine"),
        ("breast cancer cohort in hospital", "27", "social_science", "medicine"),
        ("breast cancer cohort in hospital", "33", "medicine", None),
        ("polymer synthesis", "16", "medicine", "chemistry"),
        ("breast cancer drug serum", "16", "medicine", None),
        ("plant hydraulics of leaves", "22", "other", None),
        ("crop physiology and food security", "11", "other", "biology"),
    ]
    counts: dict[tuple[str, str], int] = {}
    for title, field_id, stored, expected in cases:
        row = _row(title=title, field=stored, topic_field_id=field_id)
        got = _primary_destination(row, None, title, "biology")
        assert got == expected, (title, got)
        if expected and expected != stored:
            counts[(stored, expected)] = counts.get((stored, expected), 0) + 1
    assert counts[("medicine", "biology")] == 5
    assert medicine_may_leave("A rare cause of partial small bowel obstruction") is False
    assert reclassify_field(
        "medicine",
        title="Surface acoustic wave hemolysis assay for evaluating stored red blood cells",
        subject="Chemistry",
    ) == "medicine"
    assert reclassify_field(
        "medicine",
        title="Glycogen for Smyd3-antisense oligonucleotide delivery and enhanced liver cancer",
        subject="Chemistry",
    ) == "medicine"
    assert counts[("social_science", "medicine")] == 2
    assert counts[("medicine", "chemistry")] == 1
    assert counts[("other", "biology")] == 1
    assert ("medicine", "engineering") not in counts
    assert ("other", "engineering") not in counts
    dental = reclassify_field(
        "math",
        title="A dental registry trial of serum creatinine",
    )
    assert dental == "medicine"
    assert clinical_medicine_text("plant hydraulics of leaves") is False


def test_revert_since_is_idempotent_and_dry_run_prints_counts(client, capsys):
    now = utcnow()
    session = client.app.state.Session()
    try:
        corpus = CorpusPaper(
            id=new_id(),
            doi="10.9/revert-med",
            title="Breast cancer response",
            field="biology",
            source_url="https://doi.org/10.9/revert-med",
            created_at=now,
            updated_at=now,
        )
        session.add(corpus)
        session.flush()
        session.add(
            MetadataChange(
                id=new_id(),
                paper_id=None,
                corpus_id=corpus.id,
                suggestion_id=None,
                kind="wrong_field",
                old_value="medicine",
                new_value="biology",
                suggester_login=None,
                confirmer_count=0,
                suggested_at=now - timedelta(hours=1),
                applied_at=now - timedelta(minutes=5),
                source="reclassify",
            )
        )
        session.commit()
        corpus_id = corpus.id
    finally:
        session.close()
    since = datetime.now(timezone.utc) - timedelta(hours=2)
    session = client.app.state.Session()
    try:
        assert revert_reclassify(
            since=since,
            from_field="medicine",
            to_field="biology",
            dry_run=True,
            session=session,
        ) == 0
        dry = capsys.readouterr().out
        assert "dry_run=True" in dry
        assert "revert=1" in dry
        assert session.get(CorpusPaper, corpus_id).field == "biology"
        assert revert_reclassify(
            since=since,
            from_field="medicine",
            to_field="biology",
            dry_run=False,
            session=session,
        ) == 0
        session.commit()
        assert session.get(CorpusPaper, corpus_id).field == "medicine"
        assert revert_reclassify(
            since=since,
            from_field="medicine",
            to_field="biology",
            dry_run=True,
            session=session,
        ) == 0
        again = capsys.readouterr().out
        assert "already=1" in again
        assert "revert=0" in again
    finally:
        session.close()
    assert _parse_since("2026-12-16T16:20:00Z").tzinfo is not None


def _topic(domain, field, subfield, name, *, score=0.9, field_id=""):
    return {
        "display_name": name,
        "score": score,
        "domain": {"display_name": domain},
        "field": {"display_name": field, "id": field_id},
        "subfield": {"display_name": subfield},
    }


def _propose(title, topic, current):
    return field_from_openalex({"topics": [topic]}, title=title, current=current)


def test_tester_papers_follow_the_topic_rules():
    """Each tester paper, with the topic the production row stores."""
    rfid = _topic(
        "Physical Sciences",
        "Computer Science",
        "Computer Networks and Communications",
        "Computer Networks",
        field_id="https://openalex.org/fields/17",
    )
    assert (
        _propose(
            "Flexible Printed RFID Tag Antennas for Scalable and Sustainable IoT",
            rfid,
            "computer_science",
        )
        == "engineering"
    )
    art = _topic(
        "Life Sciences",
        "Neuroscience",
        "Cognitive Neuroscience",
        "Cognitive Neuroscience",
        field_id="https://openalex.org/fields/28",
    )
    assert (
        _propose(
            "Judging AI-generated paintings: art-education differences in source classification",
            art,
            "biology",
        )
        == "psychology"
    )
    lamp = _topic(
        "Social Sciences",
        "Social Sciences",
        "Human Factors and Ergonomics",
        "Human Factors and Ergonomics",
        field_id="https://openalex.org/fields/33",
    )
    assert (
        _propose("An Embedded Smart Desk Lamp with Dynamic Following", lamp, "medicine") == "engineering"
    )
    beam = _topic(
        "Physical Sciences",
        "Engineering",
        "Nuclear and High Energy Physics",
        "Particle accelerator instrumentation",
        field_id="https://openalex.org/fields/22",
    )
    assert (
        _propose(
            "Virtual commissioning of the Korea Light Source Hard X-ray Nanoprobe beamline "
            "with multilingual natural language control",
            beam,
            "engineering",
        )
        == "computer_science"
    )
    infrared = _topic(
        "Physical Sciences",
        "Engineering",
        "Aerospace Engineering",
        "Aerospace Engineering",
        field_id="https://openalex.org/fields/22",
    )
    assert (
        _propose(
            "Physics-Informed Simulation and Time-Series Classification of Ground-Based Infrared Radiance",
            infrared,
            "engineering",
        )
        == "computer_science"
    )
    stim = _topic(
        "Physical Sciences",
        "Engineering",
        "Biomedical Engineering",
        "Biomedical Engineering",
        field_id="https://openalex.org/fields/22",
    )
    assert (
        _propose(
            "Effects of electrical stimulation combined with strength training on pain, muscle strength",
            stim,
            "engineering",
        )
        == "medicine"
    )
    storm = _topic(
        "Physical Sciences",
        "Earth and Planetary Sciences",
        "Atmospheric Science",
        "Atmospheric Science",
        field_id="https://openalex.org/fields/19",
    )
    assert (
        _propose(
            "Station-specific thunderstorm forecasting using climate predictors",
            storm,
            "other",
        )
        == "other"
    )
    prose = _topic(
        "Social Sciences",
        "Arts and Humanities",
        "Literature and Literary Theory",
        "Literature",
        field_id="https://openalex.org/fields/12",
    )
    assert (
        _propose(
            "Hierarchical effects of three stream-of-consciousness structural features on real-time empathy",
            prose,
            "social_science",
        )
        == "psychology"
    )
    gas = _topic(
        "Physical Sciences",
        "Mathematics",
        "Applied Mathematics",
        "Applied Mathematics",
        field_id="https://openalex.org/fields/26",
    )
    assert _propose("Raman Thermometry of Confined Gas Milli-Flows", gas, "math") == "physics"
    heart = _topic(
        "Physical Sciences",
        "Mathematics",
        "Statistics and Probability",
        "Statistics",
        field_id="https://openalex.org/fields/26",
    )
    assert (
        _propose("Evaluating bias in target trial emulation for heart failure", heart, "math") == "medicine"
    )
    covid = _topic(
        "Physical Sciences",
        "Mathematics",
        "Modeling and Simulation",
        "Modeling and Simulation",
        field_id="https://openalex.org/fields/26",
    )
    assert (
        _propose("Beyond death counts: how COVID-19 affected excess mortality", covid, "math") == "medicine"
    )
    quantum = _topic(
        "Physical Sciences",
        "Physics and Astronomy",
        "Atomic and Molecular Physics, and Optics",
        "Quantum information",
        field_id="https://openalex.org/fields/31",
    )
    assert (
        _propose(
            "Symmetry-constrained hybrid quantum-classical convolutional neural networks "
            "for rotation-robust face recognition",
            quantum,
            "physics",
        )
        == "computer_science"
    )
    assert (
        _propose("Training-Free Quantum Architecture Search Under Realistic Noise", quantum, "physics")
        == "computer_science"
    )
    assert _propose("Quantum optics of a trapped ion", quantum, "physics") == "physics"


def test_paper_phase_resume_skips_papers_owned_by_a_corpus_row(client):
    session = client.app.state.Session()
    try:
        owned = Paper(
            id=new_id(),
            doi=None,
            title="Deep learning and natural language processing",
            authors=[],
            year=2024,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:owned",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        free = Paper(
            id=new_id(),
            doi=None,
            title="Deep learning and natural language processing",
            authors=[],
            year=2024,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:free",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add_all([owned, free])
        session.flush()
        session.add(
            CorpusPaper(
                id=new_id(),
                doi=None,
                title="Deep learning and natural language processing",
                field="social_science",
                paper_id=owned.id,
                source_url="https://example.test/owned",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        session.commit()
        assert reclassify_stored(session, {}, resume=("paper", "")) >= 1
        session.commit()
        assert session.get(Paper, owned.id).field == "social_science"
        assert session.get(Paper, free.id).field == "computer_science"
    finally:
        session.close()


def test_corpus_phase_resume_keeps_papers_owned_before_the_cursor(client):
    """Papers owned by corpus rows before the cursor stay with that row."""
    session = client.app.state.Session()
    try:
        early = Paper(
            id=new_id(),
            doi=None,
            title="Deep learning and natural language processing",
            authors=[],
            year=2024,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:early",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        free = Paper(
            id=new_id(),
            doi=None,
            title="Deep learning and natural language processing",
            authors=[],
            year=2024,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:free-corpus",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add_all([early, free])
        session.flush()
        session.add(
            CorpusPaper(
                id="aaa-before-cursor",
                doi=None,
                title="Deep learning and natural language processing",
                field="social_science",
                paper_id=early.id,
                source_url="https://example.test/early",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        session.add(
            CorpusPaper(
                id="zzz-after-cursor",
                doi=None,
                title="A short unrelated note",
                field="other",
                source_url="https://example.test/late",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        session.commit()
        assert reclassify_stored(session, {}, resume=("corpus", "mmm-cursor")) >= 1
        session.commit()
        assert session.get(Paper, early.id).field == "social_science"
        assert session.get(CorpusPaper, "aaa-before-cursor").field == "social_science"
        assert session.get(Paper, free.id).field == "computer_science"
    finally:
        session.close()


def test_revert_records_an_audit_row_and_updates_the_linked_paper(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/linked-revert",
            title="Bowel obstruction case",
            authors=[],
            year=2024,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:linked",
            storage_key="",
            byte_size=1,
            created_at=now,
        )
        session.add(paper)
        session.flush()
        corpus = CorpusPaper(
            id=new_id(),
            doi="10.9/linked-revert",
            title="Bowel obstruction case",
            field="biology",
            paper_id=paper.id,
            source_url="https://doi.org/10.9/linked-revert",
            created_at=now,
            updated_at=now,
        )
        session.add(corpus)
        session.flush()
        session.add(
            MetadataChange(
                id=new_id(),
                paper_id=None,
                corpus_id=corpus.id,
                suggestion_id=None,
                kind="wrong_field",
                old_value="medicine",
                new_value="biology",
                suggester_login=None,
                confirmer_count=0,
                suggested_at=now,
                applied_at=now,
                source="reclassify",
            )
        )
        session.commit()
        paper_id, corpus_id = paper.id, corpus.id
        revert_reclassify(
            since=now - timedelta(hours=1),
            from_field="medicine",
            to_field="biology",
            session=session,
        )
        session.commit()
        assert session.get(CorpusPaper, corpus_id).field == "medicine"
        assert session.get(Paper, paper_id).field == "medicine"
        audit = session.scalar(
            select(MetadataChange).where(MetadataChange.source == "reclassify_revert")
        )
        assert audit is not None
        assert audit.old_value == "biology"
        assert audit.new_value == "medicine"
        assert audit.paper_id == paper_id
    finally:
        session.close()
