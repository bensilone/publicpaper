"""A cut-short OpenAlex refresh must not relabel rows that have a DOI."""

import httpx

from publicpapers.corpus.http import PoliteClient
from publicpapers.corpus.metadata import openalex_batch
from publicpapers.fields import field_from_stored_topic, reclassify_field
from publicpapers.jobs.papers import _fetch_openalex_for_reclassify, reclassify_stored
from publicpapers.models import CorpusPaper, MetadataChange, Paper
from publicpapers.service import new_id, utcnow


def _paper(session, **kwargs):
    row = Paper(
        id=new_id(),
        authors=[],
        year=2024,
        source="pmc_oa",
        public=True,
        content_hash="sha256:" + new_id(),
        storage_key="",
        byte_size=1,
        created_at=utcnow(),
        **kwargs,
    )
    session.add(row)
    return row


def test_bmj_style_title_stays_medicine():
    title = "Community survey of quality of life among adolescents: a cohort of health care workers"
    assert reclassify_field("medicine", title=title, journal="BMJ Open") == "medicine"
    assert reclassify_field("social_science", title=title) == "medicine"


def test_refresh_cut_short_leaves_doi_rows(client):
    session = client.app.state.Session()
    try:
        kept = _paper(
            session,
            doi="10.1136/bmjopen-2026-119994",
            title="Community survey of quality of life among adolescents: a cohort study",
            field="medicine",
            openalex_id="https://openalex.org/W-bmj",
        )
        also = _paper(
            session,
            doi="10.9/ml-doi",
            title="Deep learning for classroom students",
            field="medicine",
        )
        free = _paper(
            session,
            doi=None,
            title="Deep learning and natural language processing",
            field="social_science",
        )
        session.commit()
        assert reclassify_stored(session, {}) == 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, kept.id).field == "medicine"
        assert session.get(Paper, also.id).field == "medicine"
        assert session.get(Paper, free.id).field == "computer_science"
        assert reclassify_stored(session, {}) == 0
    finally:
        session.close()


def test_stored_topic_id_needs_no_network(client):
    session = client.app.state.Session()
    try:
        paper = _paper(
            session,
            doi="10.9/stored-med",
            title="Community survey of adolescents",
            field="social_science",
            topic_field_id="27",
            topic_subfield_id="2739",
            topic_field="Medicine",
            topic_subfield="Public Health, Environmental and Occupational Health",
        )
        session.commit()
        assert field_from_stored_topic(field_id="27", field_name="Medicine") == "medicine"
        assert reclassify_stored(session, {}) == 1
        session.commit()
        session.expire_all()
        stored = session.get(Paper, paper.id)
        assert stored.field == "medicine"
        assert stored.field_source == "openalex"
        assert reclassify_stored(session, {}) == 0
    finally:
        session.close()


def test_keyword_medicine_moves_revert_once(client):
    session = client.app.state.Session()
    try:
        paper = _paper(
            session,
            doi="10.9/was-medicine",
            title="A community survey",
            field="social_science",
        )
        session.flush()
        session.add(
            MetadataChange(
                id=new_id(),
                item_id=None,
                paper_id=paper.id,
                suggestion_id=None,
                kind="wrong_field",
                old_value="medicine",
                new_value="social_science",
                suggester_login=None,
                confirmer_count=0,
                suggested_at=utcnow(),
                applied_at=utcnow(),
                source="reclassify",
            )
        )
        confirmed = _paper(
            session,
            doi="10.9/really-social",
            title="A community survey",
            field="social_science",
            field_source="openalex",
        )
        session.commit()
        assert reclassify_stored(session, {}) >= 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "medicine"
        assert session.get(Paper, confirmed.id).field == "social_science"
        assert reclassify_stored(session, {}) == 0
    finally:
        session.close()


def test_openalex_batch_is_one_list_call_and_stops_at_the_floor(client):
    calls = {"n": 0, "pages": []}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        calls["pages"].append(request.url.params.get("per-page"))
        calls["filter"] = request.url.params.get("filter")
        return httpx.Response(
            200,
            json={"results": []},
            headers={"x-ratelimit-remaining": "500"},
        )

    http = PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=False,
    )
    found, remaining = openalex_batch(http, ["10.1/a", "10.1/b"], "agents@publicpapers.io", "")
    assert found == {}
    assert remaining == 500
    assert calls["n"] == 1
    assert calls["pages"] == ["100"]
    assert calls["filter"] == "doi:10.1/a|10.1/b"
    session = client.app.state.Session()
    try:
        session.add(
            CorpusPaper(
                id=new_id(),
                doi="10.9/need-topic",
                title="Needs a topic",
                year=2020,
                field="medicine",
                source="europepmc",
                source_url="https://example.test/need",
                sample_key=1,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        session.add(
            CorpusPaper(
                id=new_id(),
                doi="10.9/have-topic",
                title="Already stored",
                year=2020,
                field="medicine",
                topic_field_id="27",
                source="europepmc",
                source_url="https://example.test/have",
                sample_key=2,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        session.commit()

        def fetch_handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(
                200,
                json={"results": []},
                headers={"x-ratelimit-remaining": "500"},
            )

        calls["n"] = 0
        import publicpapers.jobs.papers as papers

        original = papers.PoliteClient

        class _Fixed(PoliteClient):
            def __init__(self, contact, *, client=None, pace=True):
                super().__init__(
                    contact,
                    client=httpx.Client(transport=httpx.MockTransport(fetch_handler)),
                    pace=False,
                )

        papers.PoliteClient = _Fixed
        try:
            works = _fetch_openalex_for_reclassify(
                session, "agents@publicpapers.io", cap=2000, floor=1000
            )
        finally:
            papers.PoliteClient = original
        assert works == {}
        assert calls["n"] == 1
    finally:
        session.close()
