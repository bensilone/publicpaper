"""Field mapping for the papers the reclassify passes got wrong."""

import httpx

from publicpapers.corpus.http import PoliteClient
from publicpapers.corpus.metadata import match_openalex_works, openalex_batch
from publicpapers.fields import _KEYWORD_WEIGHT, decide_field, explain_field, field_from_openalex, keyword_field


def _topic(domain, field, subfield, name, *, score=None, field_id="", topic_id=""):
    row = {
        "id": topic_id,
        "display_name": name,
        "domain": {"display_name": domain},
        "field": {"display_name": field, "id": field_id},
        "subfield": {"display_name": subfield},
    }
    if score is not None:
        row["score"] = score
    return row


def _work(*topics, title=""):
    return {"display_name": title, "topics": list(topics)}


def _propose(title: str, *topics, current: str = ""):
    work = {"topics": list(topics)}
    return field_from_openalex(work, title=title, current=current or None)


def test_domain_does_not_override_the_field():
    assert (
        field_from_openalex(
            _work(_topic("Health Sciences", "Engineering", "Electrical and Electronic Engineering", "Wind turbines"))
        )
        == "engineering"
    )
    assert (
        field_from_openalex(
            _work(_topic("Life Sciences", "Computer Science", "Artificial Intelligence", "Language models"))
        )
        == "computer_science"
    )
    assert (
        field_from_openalex(
            _work(_topic("Social Sciences", "Psychology", "Experimental Psychology", "Attention"))
        )
        == "psychology"
    )
    assert (
        field_from_openalex(_work(_topic("Health Sciences", "Health Professions", "Pharmacy", "Drug safety")))
        == "medicine"
    )
    assert (
        field_from_openalex(_work(_topic("Social Sciences", "Decision Sciences", "Statistics", "A method")))
        == "other"
    )


def test_high_score_topics_keep_their_field():
    """A 0.97–0.99 topic is not moved by a title phrase."""
    cs = _topic("Physical Sciences", "Computer Science", "Artificial Intelligence", "Transformers", score=0.98)
    medicine = _topic("Health Sciences", "Medicine", "Cardiology", "Hypertension", score=0.97)
    electrical = _topic(
        "Physical Sciences",
        "Engineering",
        "Electrical and Electronic Engineering",
        "Power systems",
        score=0.98,
    )
    earth = _topic("Physical Sciences", "Earth and Planetary Sciences", "Atmospheric Science", "Storms", score=0.98)
    engineering = _topic("Physical Sciences", "Engineering", "Mechanical Engineering", "Manipulation", score=0.99)
    cases = [
        ("Attention is all you need: a transformer for translation", cs, "computer_science"),
        ("Questionnaire-based study of hypertension", medicine, "medicine"),
        ("Load forecasting for power grids", electrical, "engineering"),
        ("A reading comprehension benchmark", cs, "computer_science"),
        ("tactile perception for dexterous manipulation", engineering, "engineering"),
        ("Station-specific thunderstorm forecasting", earth, "other"),
        ("reliability test of the questionnaire", medicine, "medicine"),
        ("Wind turbine blade study for patients", medicine, "medicine"),
        ("flexible printed UHF RFID review", cs, "computer_science"),
    ]
    for title, topic, expected in cases:
        assert _propose(title, topic, current=expected) == expected, title
        decision = explain_field({"topics": [topic]}, title=title, current=expected)
        assert set(decision["scores"]) == {expected}
        assert abs(decision["scores"][expected] - topic["score"]) < 1e-9


def test_keyword_breaks_a_near_tie_only_with_agreement():
    assert 0.1 <= _KEYWORD_WEIGHT <= 0.25
    engineering = _topic(
        "Physical Sciences", "Engineering", "Electrical and Electronic Engineering", "Circuits", score=0.55
    )
    medicine = _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.40)
    biology = _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Cell Biology", "Cells", score=0.40)
    moved = explain_field(
        {"topics": [engineering, medicine]},
        title="hardware reliability test of a circuit",
        current="medicine",
    )
    assert moved["field"] == "engineering"
    assert abs(moved["scores"]["engineering"] - (0.55 + _KEYWORD_WEIGHT)) < 1e-9
    stayed = explain_field(
        {"primary_topic": medicine, "topics": [biology, medicine]},
        title="hardware reliability test of a circuit",
        current="medicine",
    )
    assert stayed["field"] == "medicine"
    assert "engineering" not in stayed["scores"]


def test_keyword_table_is_explicit():
    assert keyword_field("UHF RFID review") == "engineering"
    assert keyword_field("wind-turbine yaw") == "engineering"
    assert keyword_field("yaw control of a motor") is None
    assert keyword_field("antenna layout") is None
    assert keyword_field("time-series forecasting evaluation") is None
    assert keyword_field("time-series forecasting with a neural benchmark") == "computer_science"
    assert keyword_field("Load forecasting for power grids") is None
    assert keyword_field("Station-specific thunderstorm forecasting") is None
    assert keyword_field("art-judgement study") == "psychology"
    assert keyword_field("bimekizumab FAERS counts") == "medicine"
    assert keyword_field("math-education data sheet") is None
    assert keyword_field("TIMSS classroom results") == "social_science"
    assert keyword_field("adverse events in the trial") is None
    assert keyword_field("rehab protocol") is None
    assert keyword_field("knee-rehab after surgery") == "medicine"
    assert keyword_field("questionnaire CFA of a personality inventory") is None
    assert keyword_field("reliability test of the questionnaire") is None
    assert keyword_field("hardware reliability test of a circuit") == "engineering"
    assert keyword_field("nlp pipeline") is None
    assert keyword_field("natural language processing for clinical notes") == "computer_science"
    assert keyword_field("On the homotopy of spheres") is None
    assert keyword_field("A reading of the meter") is None
    assert keyword_field("Attention is all you need") is None
    assert keyword_field("visual attention in a circuit") is None
    assert keyword_field("visual attention experiment with participants") == "psychology"
    assert keyword_field("a reading study of comprehension") == "psychology"


def test_arts_humanities_yields_when_psychology_or_neuroscience_is_present():
    arts = _topic("Social Sciences", "Arts and Humanities", "Visual Arts", "Painting", score=0.8)
    psychology = _topic("Social Sciences", "Psychology", "Experimental Psychology", "Cognition", score=0.4)
    neuroscience = _topic("Life Sciences", "Neuroscience", "Cognitive Neuroscience", "Visual cortex", score=0.7)
    alone = field_from_openalex(_work(arts), title="A history of oil painting")
    assert alone == "social_science"
    with_psychology = field_from_openalex(
        _work(arts, psychology),
        title="Art-judgement experiment with participants",
        current="social_science",
    )
    assert with_psychology == "psychology"
    with_neuroscience = field_from_openalex(
        _work(arts, neuroscience),
        title="A catalogue of drawings",
    )
    assert with_neuroscience == "biology"
    experiment = field_from_openalex(
        _work(_topic("Social Sciences", "Social Sciences", "Sociology", "Culture", score=0.9)),
        title="Aesthetic-perception experiment with participants",
        current="social_science",
    )
    assert experiment == "psychology"
    study = field_from_openalex(
        _work(_topic("Social Sciences", "Social Sciences", "Sociology", "Culture", score=0.9)),
        title="art-judgement study of aesthetic preference",
        current="social_science",
    )
    assert study == "social_science"


def test_close_biology_and_medicine_scores_do_not_flap():
    biology = _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Cell Biology", "Cells", score=0.55)
    medicine = _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.50)
    work = {"topics": [biology, medicine]}
    assert field_from_openalex(work, current="biology") == "biology"
    assert field_from_openalex(work, current="medicine") == "medicine"
    strong = {
        "topics": [
            _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.9),
            _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Cell Biology", "Cells", score=0.2),
        ]
    }
    assert field_from_openalex(strong, current="biology") == "medicine"
    decision = explain_field(strong, current="biology")
    assert decision["scores"]["medicine"] > decision["scores"]["biology"]


def test_openalex_results_match_by_doi_not_by_position():
    medicine = {"doi": "https://doi.org/10.9/medicine", "display_name": "A drug trial", "topics": []}
    preprint = {
        "doi": "https://doi.org/10.9/published",
        "ids": {"doi": "https://doi.org/10.1101/preprint"},
        "display_name": "The preprint",
        "topics": [],
    }
    # Returned in the opposite order from the request. The medicine DOI was not requested.
    found = match_openalex_works(["10.9/turbine", "10.1101/preprint"], [medicine, preprint])
    assert "10.9/medicine" not in found
    assert "10.9/turbine" not in found
    assert found["10.1101/preprint"]["display_name"] == "The preprint"
    single = match_openalex_works(
        ["10.1101/preprint"],
        [
            {
                "doi": "https://doi.org/10.9/published",
                "ids": {"doi": "https://doi.org/10.1101/preprint"},
                "display_name": "Published record",
            }
        ],
        single=True,
    )
    assert single["10.1101/preprint"]["display_name"] == "Published record"
    unrelated = match_openalex_works(
        ["10.1101/preprint"],
        [{"doi": "https://doi.org/10.9/someone-else", "display_name": "Wrong paper"}],
        single=True,
    )
    assert unrelated == {}


def test_a_missed_batch_doi_gets_one_lookup():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        filt = request.url.params.get("filter") or ""
        calls.append(filt)
        if filt == "doi:10.9/turbine|10.9/kept":
            return httpx.Response(
                200,
                json={"results": [{"doi": "https://doi.org/10.9/kept", "display_name": "Kept"}]},
                headers={"x-ratelimit-remaining": "5000"},
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "doi": "https://doi.org/10.9/published",
                        "ids": {"doi": "https://doi.org/10.9/turbine"},
                        "display_name": "Turbine record",
                    }
                ]
            },
            headers={"x-ratelimit-remaining": "4999"},
        )

    http = PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=False,
    )
    found, remaining = openalex_batch(http, ["10.9/turbine", "10.9/kept"], "agents@publicpapers.io", "")
    assert set(found) == {"10.9/kept"}
    assert remaining == 5000
    missed, remaining = openalex_batch(http, ["10.9/turbine"], "agents@publicpapers.io", "", single=True)
    assert missed["10.9/turbine"]["display_name"] == "Turbine record"
    assert calls[0] == "doi:10.9/turbine|10.9/kept"
    assert calls[1] == "doi:10.9/turbine"
    assert "10.9/kept" not in missed


def test_diagnose_uses_the_reclassify_decision():
    from types import SimpleNamespace

    from publicpapers.jobs.papers import decision_for_stored

    paper = SimpleNamespace(
        title="Questionnaire-based study of hypertension",
        abstract_text="",
        field="medicine",
        topics_json=None,
        topic_field_id="27",
        topic_subfield_id="2705",
        topic_field="Medicine",
        topic_subfield="Cardiology",
    )
    decision = decision_for_stored(paper)
    assert decision["field"] == "medicine"
    assert decision["scores"]["medicine"] >= 0.97 or decision["scores"]["medicine"] == 1.0


def test_rfid_apply_and_stored_loop_agree(client):
    from publicpapers.jobs.papers import reclassify_stored
    from publicpapers.models import CorpusPaper, Paper
    from publicpapers.service import new_id, utcnow

    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/rfid-review",
            title="flexible printed UHF RFID review",
            authors=[],
            year=2020,
            field="engineering",
            source="pmc_oa",
            public=True,
            content_hash="sha256:rfid",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        row = CorpusPaper(
            id=new_id(),
            doi=paper.doi,
            title=paper.title,
            year=2020,
            field="engineering",
            source="europepmc",
            source_url="https://example.test/rfid",
            paper_id=paper.id,
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        session.add(row)
        session.commit()
        work = {
            "display_name": paper.title,
            "topics": [
                _topic(
                    "Physical Sciences",
                    "Computer Science",
                    "Computer Networks and Communications",
                    "Printed electronics",
                    score=0.98,
                    field_id="https://openalex.org/fields/17",
                )
            ],
        }
        assert reclassify_stored(session, {paper.doi: work}) == 1
        session.commit()
        session.expire_all()
        stored_paper = session.get(Paper, paper.id)
        stored_row = session.get(CorpusPaper, row.id)
        assert stored_paper.field == "computer_science"
        assert stored_row.field == "computer_science"
        assert stored_row.topics_json
        assert stored_row.topics_json[0]["display_name"] == "Printed electronics"
        assert reclassify_stored(session, {paper.doi: work}) == 0
    finally:
        session.close()


def test_refresh_asks_for_misfiles_and_skips_stored_top3(client):
    from datetime import datetime, timezone

    from sqlalchemy import inspect

    from publicpapers.db import upgrade_schema
    from publicpapers.jobs.papers import _refresh_dois
    from publicpapers.models import CorpusPaper, MetadataChange
    from publicpapers.service import new_id, utcnow

    session = client.app.state.Session()
    try:
        names = {column["name"] for column in inspect(session.get_bind()).get_columns("corpus_papers")}
        assert "topics_json" in names
        upgrade_schema(session.get_bind())
        evening = CorpusPaper(
            id=new_id(),
            doi="10.9/evening-misfile",
            title="A stamped methods note",
            year=2020,
            field="medicine",
            topic_field_id="27",
            topic_field="Medicine",
            source="europepmc",
            source_url="https://example.test/evening",
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        keyword = CorpusPaper(
            id=new_id(),
            doi="10.9/keyword-disagree",
            title="UHF RFID review",
            year=2020,
            field="medicine",
            topic_field_id="27",
            topic_field="Medicine",
            source="europepmc",
            source_url="https://example.test/keyword",
            sample_key=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        mapping = CorpusPaper(
            id=new_id(),
            doi="10.9/mapping-disagree",
            title="A methods note",
            year=2020,
            field="medicine",
            topic_field_id="17",
            topic_field="Computer Science",
            source="europepmc",
            source_url="https://example.test/mapping",
            sample_key=3,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        stored = CorpusPaper(
            id=new_id(),
            doi="10.9/already-top3",
            title="UHF RFID review",
            year=2020,
            field="medicine",
            topic_field_id="17",
            topic_field="Computer Science",
            topics_json=[
                {
                    "display_name": "Printed electronics",
                    "score": 0.98,
                    "field": {"display_name": "Computer Science", "id": "https://openalex.org/fields/17"},
                    "subfield": {"display_name": "Computer Networks and Communications"},
                }
            ],
            source="europepmc",
            source_url="https://example.test/top3",
            sample_key=4,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        missing = CorpusPaper(
            id=new_id(),
            doi="10.9/still-missing",
            title="Needs a topic",
            year=2020,
            field="medicine",
            field_source="needs_fetch",
            source="europepmc",
            source_url="https://example.test/missing",
            sample_key=5,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add_all([evening, keyword, mapping, stored, missing])
        when = datetime(2026, 12, 15, 0, 41, tzinfo=timezone.utc)
        session.add(
            MetadataChange(
                id=new_id(),
                item_id=None,
                paper_id=None,
                corpus_id=evening.id,
                suggestion_id=None,
                kind="wrong_field",
                old_value="engineering",
                new_value="medicine",
                suggester_login=None,
                confirmer_count=0,
                suggested_at=when,
                applied_at=when,
                source="reclassify",
            )
        )
        session.commit()
        seen: set[str] = set()
        first = _refresh_dois(session, 1, seen)
        assert first == ["10.9/evening-misfile"]
        seen.clear()
        dois = _refresh_dois(session, 2000, seen)
        assert "10.9/evening-misfile" in dois
        assert "10.9/keyword-disagree" in dois
        assert "10.9/mapping-disagree" in dois
        assert "10.9/still-missing" in dois
        assert "10.9/already-top3" not in dois
        assert len(dois) <= 2000
    finally:
        session.close()


def test_public_papers_are_requested_before_corpus_rows(client):
    from publicpapers.jobs.papers import _refresh_dois
    from publicpapers.models import CorpusPaper, Paper
    from publicpapers.service import new_id, utcnow

    session = client.app.state.Session()
    try:
        stamped = Paper(
            id=new_id(),
            doi="10.9/paper-stamped",
            title="Judging AI-generated paintings",
            authors=[],
            year=2024,
            field="biology",
            field_source="openalex",
            source="pmc_oa",
            public=True,
            content_hash="sha256:stamped",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        plain = Paper(
            id=new_id(),
            doi="10.9/paper-plain",
            title="An embedded lamp",
            authors=[],
            year=2024,
            field="medicine",
            source="pmc_oa",
            public=True,
            content_hash="sha256:plain",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add_all([stamped, plain])
        for index in range(4):
            session.add(
                CorpusPaper(
                    id=new_id(),
                    doi=f"10.9/corpus-missing-{index}",
                    title="Needs a topic",
                    year=2020,
                    field="biology",
                    source="europepmc",
                    source_url=f"https://example.test/c{index}",
                    sample_key=index + 1,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
        session.commit()
        first = _refresh_dois(session, 1, set())
        assert first == ["10.9/paper-stamped"]
        both = _refresh_dois(session, 2, set())
        assert both == ["10.9/paper-stamped", "10.9/paper-plain"]
        assert all(not doi.startswith("10.9/corpus-missing") for doi in both)
    finally:
        session.close()


def test_a_public_paper_is_requested_before_a_corpus_misfile_backlog(client):
    from datetime import datetime, timezone

    from publicpapers.jobs.papers import _refresh_dois
    from publicpapers.models import CorpusPaper, MetadataChange, Paper
    from publicpapers.service import new_id, utcnow

    when = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    session = client.app.state.Session()
    try:
        public = Paper(
            id=new_id(),
            doi="10.9/public-no-topic",
            title="A topic-less public paper",
            authors=[],
            year=2024,
            field="medicine",
            field_source="openalex",
            source="pmc_oa",
            public=True,
            content_hash="sha256:public-no-topic",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(public)
        corpus_ids = []
        for index in range(5):
            row = CorpusPaper(
                id=new_id(),
                doi=f"10.9/corpus-misfile-{index}",
                title="A corpus row from the evening misfile set",
                year=2020,
                field="medicine",
                source="europepmc",
                source_url=f"https://example.test/misfile-{index}",
                sample_key=index + 1,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            corpus_ids.append(row.id)
            session.add(row)
        session.flush()
        for corpus_id in corpus_ids:
            session.add(
                MetadataChange(
                    id=new_id(),
                    item_id=None,
                    paper_id=None,
                    corpus_id=corpus_id,
                    suggestion_id=None,
                    kind="wrong_field",
                    old_value="biology",
                    new_value="medicine",
                    suggester_login=None,
                    confirmer_count=0,
                    suggested_at=when,
                    applied_at=when,
                    source="reclassify",
                )
            )
        session.commit()
        # Five corpus misfiles and a cap of two. The public paper still fits.
        dois = _refresh_dois(session, 2, set())
        assert "10.9/public-no-topic" in dois
        assert len(dois) == 2
    finally:
        session.close()


def test_a_later_pass_does_not_restore_a_field_it_just_corrected(client):
    from datetime import datetime, timezone

    from publicpapers.jobs.papers import reclassify_stored
    from publicpapers.models import CorpusPaper, MetadataChange, Paper
    from publicpapers.service import new_id, utcnow

    when = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
    session = client.app.state.Session()
    try:
        chemistry = Paper(
            id=new_id(),
            doi="10.1039/d6ra07734j",
            title="A copper catalyst for the coupling",
            authors=[],
            year=2024,
            field="medicine",
            source="pmc_oa",
            public=True,
            content_hash="sha256:rsc",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        choice = Paper(
            id=new_id(),
            doi="10.1371/journal.pone.0342733",
            title="A neural network classifier for the images",
            authors=[],
            year=2024,
            field="social_science",
            source="pmc_oa",
            public=True,
            content_hash="sha256:pone",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add_all([chemistry, choice])
        session.flush()
        for paper, new_value in ((chemistry, "chemistry"), (choice, "computer_science")):
            session.add(
                CorpusPaper(
                    id=new_id(),
                    doi=paper.doi,
                    title=paper.title,
                    year=2024,
                    field=paper.field,
                    source="europepmc",
                    source_url="https://example.test/" + paper.doi,
                    paper_id=paper.id,
                    sample_key=1,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
            session.add(
                MetadataChange(
                    id=new_id(),
                    item_id=None,
                    paper_id=paper.id,
                    suggestion_id=None,
                    kind="wrong_field",
                    old_value="medicine",
                    new_value=new_value,
                    suggester_login=None,
                    confirmer_count=0,
                    suggested_at=when,
                    applied_at=when,
                    source="reclassify",
                )
            )
        session.commit()
        chemistry_work = {
            "topics": [
                _topic("Physical Sciences", "Chemistry", "Organic Chemistry", "Catalysis", score=0.95)
            ]
        }
        cs_work = {
            "topics": [
                _topic(
                    "Physical Sciences",
                    "Computer Science",
                    "Artificial Intelligence",
                    "Neural networks",
                    score=0.95,
                )
            ]
        }
        works = {chemistry.doi: chemistry_work, choice.doi: cs_work}
        assert reclassify_stored(session, works) == 2
        session.commit()
        session.expire_all()
        assert session.get(Paper, chemistry.id).field == "chemistry"
        assert session.get(Paper, choice.id).field == "computer_science"
        assert reclassify_stored(session, works) == 0
    finally:
        session.close()


def test_ergonomics_is_not_social_science():
    """OpenAlex filed these under Social Sciences. Engineering or medicine fits."""
    ergonomics = _topic(
        "Social Sciences",
        "Social Sciences",
        "Human Factors and Ergonomics",
        "Ergonomics and Human Factors",
        score=0.82,
        field_id="https://openalex.org/fields/33",
    )
    activity = _topic(
        "Physical Sciences",
        "Computer Science",
        "Computer Vision and Pattern Recognition",
        "Context-aware activity recognition systems",
        score=0.41,
        field_id="https://openalex.org/fields/17",
    )
    assert _propose("", ergonomics, activity, current="social_science") == "engineering"
    musculoskeletal = _topic(
        "Social Sciences",
        "Social Sciences",
        "Human Factors and Ergonomics",
        "Ergonomics and Musculoskeletal Disorders",
        score=0.9,
        field_id="https://openalex.org/fields/33",
    )
    assert _propose("", musculoskeletal, current="medicine") == "medicine"
    assert (
        _propose(
            "",
            _topic("Social Sciences", "Social Sciences", "Sociology and Political Science", "Social theory", score=0.9),
            current="social_science",
        )
        == "social_science"
    )


def test_parent_field_beats_a_biological_subfield_name():
    cases = [
        (
            "Depressive symptoms and risk for malnutrition among hospitalized elderly people",
            "Medicine",
            "Physiology",
            "medicine",
        ),
        (
            "Mediterranean Diet, In-Hospital Exercise, and the Incidence of Hospital-Acquired Disability in Old Patients",
            "Medicine",
            "Physiology",
            "medicine",
        ),
        (
            "Protocol for assessment of pain biomarkers in orthopaedic patients undergoing total knee arthroplasty",
            "Medicine",
            "Surgery",
            "medicine",
        ),
        (
            "MRI-based volumetric measurement of salivary glands in type 2 diabetes",
            "Medicine",
            "Radiology",
            "medicine",
        ),
        (
            "Case Report: Spinal muscular atrophy with IgA nephropathy",
            "Medicine",
            "Genetics (clinical)",
            "medicine",
        ),
        (
            "Investigation into the Mechanical Properties of Swimming-Goggle Gaskets",
            "Engineering",
            "Biomedical Engineering",
            "engineering",
        ),
        (
            "An Upper Limb Muscle Fatigue Detection Approach Based on Interface Pressure",
            "Engineering",
            "Biomedical Engineering",
            "engineering",
        ),
        (
            "Impact of ball weight on elbow kinetics and kinematics in team handball",
            "Engineering",
            "Biomedical Engineering",
            "engineering",
        ),
        (
            "Toward continuous monitoring systems: on-chip sensors in organ-on-a-chip",
            "Engineering",
            "Biomedical Engineering",
            "engineering",
        ),
        (
            "Transient X-ray Absorption Signatures of Photodissociation Pathways",
            "Physics and Astronomy",
            "Radiation",
            "physics",
        ),
        (
            "AI-EXAFS: Physics-Informed Prediction of EXAFS",
            "Physics and Astronomy",
            "Instrumentation",
            "physics",
        ),
        (
            "Big five personality, anxiety sensitivity, and Turkish L2 speaking anxiety",
            "Arts and Humanities",
            "Language and Linguistics",
            "psychology",
        ),
    ]
    for title, field, subfield, expected in cases:
        topic = _topic("Life Sciences", field, subfield, subfield, score=0.98)
        assert _propose(title, topic, current=expected if expected != "psychology" else "other") == expected, title
    assert (
        field_from_openalex(
            _work(_topic("Physical Sciences", "Mathematics", "Statistics and Probability", "Sampling", score=0.9))
        )
        == "math"
    )
    modeling = _topic(
        "Physical Sciences", "Mathematics", "Modeling and Simulation", "A simulation method", score=0.9
    )
    assert field_from_openalex(_work(modeling)) == "math"
    assert (
        field_from_openalex(
            _work(modeling, _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.4))
        )
        == "medicine"
    )
    assert (
        field_from_openalex(
            _work(modeling),
            title="Beyond death counts: how COVID-19 affected excess mortality",
            current="math",
        )
        == "medicine"
    )
    assert (
        field_from_openalex(
            _work(_topic("Physical Sciences", "Mathematics", "Algebra and Number Theory", "Homotopy", score=0.9)),
            title="Beyond death counts: how COVID-19 affected excess mortality",
            current="math",
        )
        == "math"
    )
    assert (
        field_from_openalex(
            _work(
                _topic(
                    "Physical Sciences",
                    "Energy",
                    "Renewable Energy, Sustainability and the Environment",
                    "Co-flocculation",
                    score=0.9,
                )
            ),
            title="Cyanobacterium-Penicillium co-flocculation under erythromycin treatment",
            current="engineering",
        )
        == "engineering"
    )
    class _Stored:
        def __init__(self, **values):
            self.topics_json = None
            self.topic_subfield_id = ""
            self.abstract_text = ""
            self.__dict__.update(values)

    covid = _Stored(
        title="Beyond death counts: how COVID-19 affected excess mortality",
        field="math",
        topic_field_id="26",
        topic_field="Mathematics",
        topic_subfield="Modeling and Simulation",
    )
    assert decide_field(row=covid, current="math")["field"] == "medicine"
    culture = _Stored(
        title="Cyanobacterium-Penicillium co-flocculation under erythromycin treatment",
        field="engineering",
        topic_field_id="21",
        topic_field="Energy",
        topic_subfield="Renewable Energy, Sustainability and the Environment",
    )
    assert decide_field(row=culture, current="engineering")["field"] == "engineering"
    assert (
        field_from_openalex(
            _work(
                _topic("Physical Sciences", "Mathematics", "Statistics and Probability", "Sampling", score=0.9),
                _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.4),
            )
        )
        == "medicine"
    )
    assert (
        field_from_openalex(
            _work(
                _topic(
                    "Life Sciences",
                    "Biochemistry, Genetics and Molecular Biology",
                    "Biomedical Engineering",
                    "Scaffolds",
                    score=0.8,
                )
            )
        )
        == "biology"
    )


def test_a_primary_topic_does_not_leave_its_parent_field(client):
    from publicpapers.jobs.papers import _refresh_dois, reclassify_stored
    from publicpapers.models import CorpusPaper
    from publicpapers.service import new_id, utcnow

    session = client.app.state.Session()
    try:
        physiology = CorpusPaper(
            id=new_id(),
            doi="10.9/physiology",
            title="Depressive symptoms and risk for malnutrition among hospitalized elderly people",
            year=2020,
            field="medicine",
            field_source="openalex",
            topic_field_id="27",
            topic_field="Medicine",
            topic_subfield="Physiology",
            source="europepmc",
            source_url="https://example.test/physiology",
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        gasket = CorpusPaper(
            id=new_id(),
            doi="10.9/gasket",
            title="Investigation into the Mechanical Properties of Swimming-Goggle Gaskets",
            year=2020,
            field="engineering",
            field_source="openalex",
            topic_field_id="22",
            topic_field="Engineering",
            topic_subfield="Biomedical Engineering",
            source="europepmc",
            source_url="https://example.test/gasket",
            sample_key=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        anxiety = CorpusPaper(
            id=new_id(),
            doi="10.9/l2-anxiety",
            title="Big five personality, anxiety sensitivity, and Turkish L2 speaking anxiety",
            year=2020,
            field="other",
            field_source="openalex",
            topic_field_id="12",
            topic_field="Arts and Humanities",
            topic_subfield="Language and Linguistics",
            source="europepmc",
            source_url="https://example.test/anxiety",
            sample_key=3,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add_all([physiology, gasket, anxiety])
        session.commit()
        assert reclassify_stored(session, {}) == 0
        session.commit()
        session.expire_all()
        assert session.get(CorpusPaper, physiology.id).field == "medicine"
        assert session.get(CorpusPaper, gasket.id).field == "engineering"
        assert session.get(CorpusPaper, anxiety.id).field == "other"
        assert reclassify_stored(session, {}) == 0
        seen: set[str] = set()
        dois = _refresh_dois(session, 2000, seen)
        assert "10.9/physiology" not in dois
        assert "10.9/gasket" not in dois
        assert "10.9/l2-anxiety" in dois
    finally:
        session.close()


def _corpus(doi, title, field, field_id, topic_field, subfield, *, journal=""):
    from publicpapers.models import CorpusPaper
    from publicpapers.service import new_id, utcnow

    return CorpusPaper(
        id=new_id(),
        doi=doi,
        title=title,
        journal=journal,
        year=2020,
        field=field,
        field_source="openalex",
        topic_field_id=field_id,
        topic_field=topic_field,
        topic_subfield=subfield,
        source="europepmc",
        source_url=f"https://example.test/{doi}",
        sample_key=1,
        created_at=utcnow(),
        updated_at=utcnow(),
    )


def test_a_primary_does_not_move_into_other_math_or_physics(client):
    from publicpapers.jobs.papers import _refresh_dois, reclassify_stored
    from publicpapers.models import CorpusPaper

    session = client.app.state.Session()
    try:
        held = [
            _corpus(
                "10.1128/aem.01960-25",
                "microbial biogeography in the Kuroshio-Oyashio",
                "biology",
                "23",
                "Environmental Science",
                "Ecology",
            ),
            _corpus(
                "10.3389/fmicb.2025.1735708",
                "intestinal and environmental microbiota of the snapping shrimp",
                "biology",
                "23",
                "Environmental Science",
                "Pollution",
            ),
            _corpus(
                "10.3390/ani16020203",
                "Skin Coloration Changes and Thermoregulation in Anolis carolinensis",
                "biology",
                "19",
                "Earth and Planetary Sciences",
                "Oceanography",
            ),
            _corpus(
                "10.3390/insects17010003",
                "Fermentation and Immobilization of Insect-Derived Deltamethrin-Degrading Strain, Microbacterium sp.",
                "chemistry",
                "23",
                "Environmental Science",
                "Pollution",
            ),
            _corpus(
                "10.3390/biom16010157",
                "Scavenging for Hydroxybenzoic Acids in Cupriavidus necator",
                "biology",
                "23",
                "Environmental Science",
                "Pollution",
            ),
            _corpus(
                "10.1038/s44271-025-00374-8",
                "Misspecified models create the appearance of adaptive control during value-based choice",
                "biology",
                "18",
                "Decision Sciences",
                "Statistics, Probability and Uncertainty",
            ),
            _corpus(
                "10.1038/s41698-025-01241-9",
                "cold atmospheric plasma in a 3D tumor-stroma-endothelial model",
                "biology",
                "31",
                "Physics and Astronomy",
                "Atomic and Molecular Physics, and Optics",
            ),
            _corpus(
                "10.9/stats-medicine",
                "A clinical cohort of hospitalized patients",
                "medicine",
                "26",
                "Mathematics",
                "Statistics and Probability",
            ),
            _corpus(
                "10.9/radiation-medicine",
                "Radiotherapy dose in hospitalized patients",
                "medicine",
                "31",
                "Physics and Astronomy",
                "Radiation",
            ),
            _corpus(
                "10.9/optics-biology",
                "Atomic spectroscopy of a bacterial pigment",
                "biology",
                "31",
                "Physics and Astronomy",
                "Atomic and Molecular Physics, and Optics",
            ),
            _corpus(
                "10.1038/s41467-025-67515-9",
                "Multi-layered transcriptional control of glycogen metabolism coordinates thermogenic remodeling",
                "biology",
                "27",
                "Medicine",
                "Physiology (medical)",
                journal="Nature Communications",
            ),
            _corpus(
                "10.3390/ijms27020982",
                "Urinary Volatilomic Signatures for Non-Invasive Detection of Lung Cancer: HS-SPME/GC-MS",
                "biology",
                "22",
                "Engineering",
                "Biomedical Engineering",
                journal="International Journal of Molecular Sciences",
            ),
            _corpus(
                "10.3390/metabo16010057",
                "Urinary profiling by GC\u2013MS after a drug exposure",
                "biology",
                "22",
                "Engineering",
                "Biomedical Engineering",
            ),
            _corpus(
                "10.9/ranula",
                "Plunging ranula in a hospitalized patient",
                "biology",
                "27",
                "Medicine",
                "Surgery",
            ),
            _corpus(
                "10.9/scaffold",
                "A 3D-printed hydroxyapatite scaffold",
                "biology",
                "22",
                "Engineering",
                "Biomedical Engineering",
            ),
        ]
        session.add_all(held)
        session.commit()
        assert reclassify_stored(session, {}) == 0
        session.commit()
        session.expire_all()
        for row in held:
            assert session.get(CorpusPaper, row.id).field == row.field, row.doi
        assert reclassify_stored(session, {}) == 0
        dois = _refresh_dois(session, 2000, set())
        for doi in (
            "10.1128/aem.01960-25",
            "10.9/stats-medicine",
            "10.9/radiation-medicine",
            "10.9/optics-biology",
            "10.1038/s41467-025-67515-9",
            "10.3390/ijms27020982",
            "10.3390/metabo16010057",
            "10.9/ranula",
            "10.9/scaffold",
        ):
            assert doi in dois, doi
    finally:
        session.close()


def test_topic_names_correct_a_wrong_parent():
    """The topic name wins over a parent field. A title does not move an unrelated topic."""
    rfid = _topic(
        "Physical Sciences",
        "Computer Science",
        "Computer Networks and Communications",
        "RFID technology advancements",
        score=0.92,
        field_id="https://openalex.org/fields/17",
    )
    assert _propose("A review of printed RFID antennas", rfid, current="computer_science") == "engineering"
    transformers = _topic(
        "Physical Sciences", "Computer Science", "Artificial Intelligence", "Transformers", score=0.98
    )
    assert _propose("flexible printed UHF RFID review", transformers, current="computer_science") == "computer_science"
    aesthetic = _topic(
        "Life Sciences",
        "Neuroscience",
        "Cognitive Neuroscience",
        "Aesthetic perception and analysis",
        score=0.9,
        field_id="https://openalex.org/fields/28",
    )
    assert (
        _propose("An art-judgement study with participants", aesthetic, current="biology") == "psychology"
    )
    hardware = _topic("Health Sciences", "Medicine", "Public Health", "Reliability engineering", score=0.8)
    assert _propose("Hardware reliability test of a circuit", hardware, current="medicine") == "engineering"
    clinical = _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.9)
    assert _propose("Hardware reliability of a surgical implant", clinical, current="medicine") == "medicine"
    signal = _topic(
        "Physical Sciences", "Engineering", "Electrical and Electronic Engineering", "Signal processing", score=0.9
    )
    assert (
        _propose("Natural language processing for notes", signal, current="engineering") == "computer_science"
    )
    assert _propose("Time-series classification of a sensor", signal, current="engineering") == "computer_science"
    assert _propose("Knee rehab after the procedure", signal, current="engineering") == "medicine"
    forecast = _topic(
        "Social Sciences",
        "Decision Sciences",
        "Management Science and Operations Research",
        "Forecasting techniques and applications",
        score=0.9,
        field_id="https://openalex.org/fields/18",
    )
    assert _propose("Forecasting evaluation on a public series", forecast, current="other") == "computer_science"
    reading = _topic("Social Sciences", "Education", "Education", "Classroom reading", score=0.9)
    assert _propose("A reading study of comprehension", reading, current="social_science") == "psychology"
    gas = _topic(
        "Physical Sciences", "Mathematics", "Mathematical Physics", "Rarefied gas flow", score=0.9
    )
    assert _propose("Rarefied gas flow in a narrow channel", gas, current="math") == "physics"
    trial = _topic(
        "Physical Sciences", "Mathematics", "Statistics and Probability", "Trial methods", score=0.9
    )
    assert _propose("Target trial emulation of a vaccine program", trial, current="math") == "medicine"
    face = _topic(
        "Physical Sciences",
        "Physics and Astronomy",
        "Atomic and Molecular Physics, and Optics",
        "Face recognition and analysis",
        score=0.9,
    )
    assert _propose("Face recognition and analysis", face, current="physics") == "computer_science"
    perception = _topic(
        "Life Sciences",
        "Neuroscience",
        "Cognitive Neuroscience",
        "Face Recognition and Perception",
        score=0.9,
        field_id="https://openalex.org/fields/28",
    )
    assert (
        _propose(
            "Dynamic facial movements shape how confident speakers appear",
            perception,
            current="biology",
        )
        == "biology"
    )
    social_perception = _topic(
        "Social Sciences",
        "Psychology",
        "Social Psychology",
        "Face Recognition and Perception",
        score=0.9,
        field_id="https://openalex.org/fields/32",
    )
    assert (
        _propose("Social learning of emotion: an ERP study", social_perception, current="psychology")
        == "psychology"
    )
    quantum = _topic(
        "Physical Sciences",
        "Physics and Astronomy",
        "Atomic and Molecular Physics, and Optics",
        "Quantum circuits",
        score=0.9,
    )
    assert _propose("Quantum circuits for a small register", quantum, current="physics") == "physics"
    quantum_cs = _topic(
        "Physical Sciences",
        "Computer Science",
        "Computational Theory and Mathematics",
        "Quantum circuits",
        score=0.9,
    )
    assert (
        _propose("Quantum circuits for a small register", quantum_cs, current="computer_science")
        == "computer_science"
    )
    wmsd = _topic(
        "Social Sciences",
        "Social Sciences",
        "Human Factors and Ergonomics",
        "Ergonomics and Musculoskeletal Disorders",
        score=0.9,
        field_id="https://openalex.org/fields/33",
    )
    assert (
        _propose("WMSDs risk factors among shift workers with chronic low back pain", wmsd, current="medicine")
        == "medicine"
    )
    activity = _topic(
        "Physical Sciences",
        "Computer Science",
        "Computer Vision and Pattern Recognition",
        "Context-aware activity recognition systems",
        score=0.45,
        field_id="https://openalex.org/fields/17",
    )
    pose = _topic(
        "Physical Sciences",
        "Computer Science",
        "Computer Vision and Pattern Recognition",
        "Human Pose and Action Recognition",
        score=0.4,
        field_id="https://openalex.org/fields/17",
    )
    assert (
        _propose(
            "Current Trends in Artificial Intelligence for Recognizing Work Postures to Prevent injury",
            wmsd,
            activity,
            pose,
            current="medicine",
        )
        == "medicine"
    )
    emg = _topic(
        "Life Sciences",
        "Engineering",
        "Biomedical Engineering",
        "Muscle activation and electromyography studies",
        score=0.4,
        field_id="https://openalex.org/fields/22",
    )
    assert (
        _propose("Seat-Height Effects During Seated Shoe Donning in Older Adults", wmsd, emg, current="medicine")
        == "medicine"
    )
    vibration = _topic(
        "Physical Sciences",
        "Engineering",
        "Mechanical Engineering",
        "Vehicle Noise and Vibration Control",
        score=0.4,
        field_id="https://openalex.org/fields/22",
    )
    assert (
        _propose(
            "Visual-Inertial Fusion Framework for Isolating Seated Human-Body Vibration",
            wmsd,
            vibration,
            current="medicine",
        )
        == "medicine"
    )
    lamp = _topic(
        "Social Sciences",
        "Social Sciences",
        "Human Factors and Ergonomics",
        "Ergonomics and Musculoskeletal Disorders",
        score=0.7,
    )
    arduino = _topic(
        "Physical Sciences",
        "Engineering",
        "Electrical and Electronic Engineering",
        "Arduino and IoT Applications",
        score=0.3,
        field_id="https://openalex.org/fields/22",
    )
    assert (
        _propose("A smart desk lamp", lamp, activity, arduino, current="medicine") == "engineering"
    )
    clinical_nlp = _topic(
        "Health Sciences",
        "Medicine",
        "Health Informatics",
        "Electronic health records",
        score=0.92,
        field_id="https://openalex.org/fields/27",
    )
    assert (
        _propose("Natural language processing of clinical notes", clinical_nlp, current="medicine")
        == "medicine"
    )
    clinical_knee = _topic("Health Sciences", "Medicine", "Surgery", "Knee surgery", score=0.9)
    assert _propose("Knee rehab after arthroplasty", clinical_knee, current="medicine") == "medicine"


def test_a_reclassified_paper_updates_its_question_field(client):
    from publicpapers.jobs.papers import reclassify_stored
    from publicpapers.models import CorpusPaper, OpenQuestion, Paper
    from publicpapers.service import new_id, utcnow

    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/question-field",
            title="A clinical cohort",
            authors=[],
            year=2020,
            field="math",
            source="pmc_oa",
            public=True,
            content_hash="sha256:question-field",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        row = CorpusPaper(
            id=new_id(),
            doi=paper.doi,
            title=paper.title,
            year=2020,
            field="math",
            source="europepmc",
            source_url="https://example.test/question-field",
            paper_id=paper.id,
            sample_key=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        question = OpenQuestion(
            id=new_id(),
            paper_id=paper.id,
            quote="The cohort was followed.",
            question="Does the cohort result hold?",
            kind="future_work",
            field="math",
            status="pending",
            support_ids=[],
            created_at=utcnow(),
        )
        session.add_all([row, question])
        session.commit()
        work = {
            "topics": [
                _topic("Health Sciences", "Medicine", "Cardiology", "Hypertension", score=0.95),
            ]
        }
        assert reclassify_stored(session, {paper.doi: work}) == 1
        session.commit()
        assert session.get(Paper, paper.id).field == "medicine"
        assert session.get(OpenQuestion, question.id).field == "medicine"
    finally:
        session.close()
