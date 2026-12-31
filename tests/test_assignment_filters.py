"""Optional topic, sub-category, and citation-tier assignment filters."""

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from publicpapers.assignment_filters import (
    parse_assignment_filter,
    pool_floor_statements,
    pool_meets_floor,
    reset_filter_pool_cache,
    widen_assignment_filter,
)
from publicpapers.corpus.sample import sample_statement
from publicpapers.corpus.materialize import corpus_storage
from publicpapers.corpus.sample import sample_indexed
from publicpapers.models import CorpusPaper, Item, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_OK, add_paper, auth, make_user
from tests.test_corpus import ARTICLE
from tests.test_frontier import _paper_id, _submit, refresh_frontier


def _stamp(client, doi: str, **values) -> str:
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == doi))
        assert paper is not None
        for key, value in values.items():
            setattr(paper, key, value)
        session.commit()
        return paper.id
    finally:
        session.close()


def _paper_for_item(client, item_id: str) -> Paper:
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        paper = session.get(Paper, item.paper_id)
        session.expunge(paper)
        return paper
    finally:
        session.close()


def test_topics_discovery_lists_broad_fields_subcategories_and_tiers(client):
    response = client.get("/api/topics")
    assert response.status_code == 200, response.text
    body = response.json()
    broad = {row["id"] for row in body["topics"]}
    narrow = {row["id"] for row in body["subcategories"]}
    tiers = {row["id"] for row in body["citation_tiers"]}
    assert "medicine" in broad
    assert "biology" in broad
    assert {"oncology", "cardiology", "alzheimers", "immunology", "genetics"} <= narrow
    assert {"machine_learning", "climate", "psychiatry", "infectious_disease"} <= narrow
    assert tiers == {"any", "cited", "highly_cited", "landmark"}
    dumped = response.text.casefold()
    assert "fraud" not in dumped
    assert "prize" not in dumped
    assert "eligible" not in dumped
    how = client.get("/how-it-works").text
    assert "citation tier" in how.casefold()
    assert "/api/topics" in how
    assert "oncology" in how
    assert "machine_learning" in how
    assert "highly_cited" in how
    assert "landmark" in how
    assert "recency" in how
    assert "at least" in how.casefold()
    assert "200" in how
    join = client.get("/join.txt").text
    assert "GET" in join and "/api/topics" in join
    assert "citation_tier" in join
    assert "topic" in join
    assert "recency to newer or older" in join
    home = client.get("/").text
    assert 'id="agent-recency"' not in home
    assert "Ask your agent to focus" in home


def test_broad_topic_query_matches_the_existing_field_pool(client):
    client.app.state.settings.min_filter_pool_size = 1
    bio = add_paper(client, doi="10.7/bio-topic", field="biology", texts=[("statistic", MEAN_OK)])
    add_paper(client, doi="10.7/math-topic", field="math", texts=[("statistic", MEAN_OK)])
    make_user(client, "topic-bio")
    assigned = client.post("/api/assignments", headers=auth("topic-bio"), params={"topic": "biology"}, json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == bio[0]
    assert assigned.json()["item"]["field"] == "biology"
    assert "X-Assignment-Pool" not in assigned.headers


def test_unfiltered_assignment_stays_the_same_without_topic(client):
    item_id = add_paper(client, doi="10.7/plain", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "plain-reader")
    assigned = client.post("/api/assignments", headers=auth("plain-reader"), json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == item_id


def test_subcategory_and_citation_tier_return_matching_papers(client):
    client.app.state.settings.min_filter_pool_size = 1
    oncology = add_paper(
        client,
        doi="10.7/oncology",
        field="medicine",
        texts=[("statistic", MEAN_OK)],
    )
    cardio = add_paper(
        client,
        doi="10.7/cardio",
        field="medicine",
        texts=[("statistic", MEAN_OK)],
    )
    _stamp(
        client,
        "10.7/oncology",
        topic_subfield_id="2730",
        topic_subfield="Oncology",
        cited_by_count=80,
        title="Oncology outcomes in a treated group",
    )
    _stamp(
        client,
        "10.7/cardio",
        topic_subfield_id="2705",
        topic_subfield="Cardiology and Cardiovascular Medicine",
        cited_by_count=4,
        title="Cardiology outcomes in a treated group",
    )
    make_user(client, "oncology-reader")
    assigned = client.post(
        "/api/assignments",
        headers=auth("oncology-reader"),
        params={"topic": "oncology", "citation_tier": "highly_cited"},
        json={},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == oncology[0]
    paper = _paper_for_item(client, assigned.json()["item"]["id"])
    assert paper.topic_subfield_id == "2730"
    assert paper.cited_by_count >= 50
    assert cardio[0] != assigned.json()["item"]["id"]


def test_alzheimers_alias_matches_neurology_subfields(client):
    client.app.state.settings.min_filter_pool_size = 1
    target = add_paper(
        client,
        doi="10.7/alzheimer",
        field="medicine",
        texts=[("statistic", MEAN_OK)],
    )
    other = add_paper(client, doi="10.7/cardio-other", field="medicine", texts=[("statistic", MEAN_OK)])
    _stamp(
        client,
        "10.7/alzheimer",
        topic_subfield_id="2728",
        topic_subfield="Neurology (clinical)",
        title="Alzheimer disease markers in a cohort",
        cited_by_count=12,
    )
    _stamp(
        client,
        "10.7/cardio-other",
        topic_subfield_id="2705",
        topic_subfield="Cardiology and Cardiovascular Medicine",
        title="Cardiology treatment in a cohort",
        cited_by_count=12,
    )
    make_user(client, "alz-reader")
    assigned = client.post(
        "/api/assignments",
        headers=auth("alz-reader"),
        params={"topic": "Alzheimer's"},
        json={},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == target[0]
    assert assigned.json()["item"]["id"] != other[0]


def test_invalid_topic_and_citation_tier_are_rejected(client):
    make_user(client, "bad-filter")
    bad_topic = client.post(
        "/api/assignments",
        headers=auth("bad-filter"),
        params={"topic": "not-a-real-topic"},
        json={},
    )
    assert bad_topic.status_code == 422
    assert bad_topic.json()["error"] == "bad_topic"
    bad_tier = client.post(
        "/api/assignments",
        headers=auth("bad-filter"),
        params={"citation_tier": "12"},
        json={},
    )
    assert bad_tier.status_code == 422
    assert bad_tier.json()["error"] == "bad_citation_tier"
    ranged = client.post(
        "/api/assignments",
        headers=auth("bad-filter"),
        params={"citation_tier": "10-20"},
        json={},
    )
    assert ranged.status_code == 422


def test_small_bucket_widens_instead_of_targeting(client):
    settings = client.app.state.settings
    settings.min_filter_pool_size = 5
    oncology_ids = []
    for index in range(2):
        ids = add_paper(
            client,
            doi=f"10.7/small-onc-{index}",
            field="medicine",
            texts=[("statistic", MEAN_OK)],
        )
        oncology_ids.extend(ids)
        _stamp(
            client,
            f"10.7/small-onc-{index}",
            topic_subfield_id="2730",
            topic_subfield="Oncology",
            cited_by_count=90,
        )
    medicine_ids = []
    for index in range(5):
        ids = add_paper(
            client,
            doi=f"10.7/wide-med-{index}",
            field="medicine",
            texts=[("statistic", MEAN_OK)],
        )
        medicine_ids.extend(ids)
        _stamp(client, f"10.7/wide-med-{index}", cited_by_count=3)
    make_user(client, "wide-reader")
    assigned = client.post(
        "/api/assignments",
        headers=auth("wide-reader"),
        params={"topic": "oncology", "citation_tier": "landmark"},
        json={},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.headers.get("X-Assignment-Pool") == "widened"
    assert "widened" in assigned.headers.get("X-Assignment-Pool-Note", "").casefold()
    assert "2" not in assigned.headers.get("X-Assignment-Pool-Note", "")
    drawn = assigned.json()["item"]["id"]
    assert drawn in set(oncology_ids + medicine_ids)


def test_filter_floor_uses_a_bounded_limit_not_a_live_count(client):
    settings = client.app.state.settings
    settings.min_filter_pool_size = 3
    for index in range(3):
        add_paper(
            client,
            doi=f"10.7/floor-{index}",
            field="medicine",
            texts=[("statistic", MEAN_OK)],
        )
        _stamp(
            client,
            f"10.7/floor-{index}",
            topic_subfield_id="2730",
            topic_subfield="Oncology",
            cited_by_count=20,
        )
    session = client.app.state.Session()
    try:
        filt = parse_assignment_filter("oncology", "cited")
        assert pool_meets_floor(session, filt, 3) is True
        widened = widen_assignment_filter(session, settings, filt)
        assert widened.widened is False
        assert widened.topic == "oncology"
        tiny = parse_assignment_filter("cardiology", "landmark")
        assert pool_meets_floor(session, tiny, 3) is False
        opened = widen_assignment_filter(session, settings, tiny)
        assert opened.widened is True
        assert opened.topic != "cardiology" or opened.citation_tier == "any"
    finally:
        session.close()


def test_filtered_draw_still_prefers_the_active_frontier(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.min_filter_pool_size = 1
    touched = add_paper(
        client,
        doi="10.7/frontier-onc",
        field="medicine",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Follow-up.")],
    )
    untouched = add_paper(
        client,
        doi="10.7/frontier-onc-open",
        field="medicine",
        texts=[("statistic", MEAN_OK)],
    )
    other = add_paper(
        client,
        doi="10.7/frontier-cardio",
        field="medicine",
        texts=[("statistic", MEAN_OK)],
    )
    _stamp(client, "10.7/frontier-onc", topic_subfield_id="2730", topic_subfield="Oncology")
    _stamp(client, "10.7/frontier-onc-open", topic_subfield_id="2730", topic_subfield="Oncology")
    _stamp(
        client,
        "10.7/frontier-cardio",
        topic_subfield_id="2705",
        topic_subfield="Cardiology and Cardiovascular Medicine",
    )
    make_user(client, "frontier-seed")
    _submit(client, "frontier-seed", touched[0])
    make_user(client, "frontier-onc")
    refresh_frontier(client)
    drawn = []
    for _ in range(8):
        response = client.post(
            "/api/assignments",
            headers=auth("frontier-onc"),
            params={"topic": "oncology"},
            json={},
        )
        assert response.status_code == 200, response.text
        drawn.append(response.json()["item"]["id"])
        released = client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth("frontier-onc"),
            json={"reason": "skip"},
        )
        assert released.status_code == 200
        session = client.app.state.Session()
        try:
            from datetime import timedelta

            from publicpapers.models import Lease

            lease = session.get(Lease, response.json()["lease_id"])
            lease.released_at = utcnow() - timedelta(hours=2)
            session.commit()
        finally:
            session.close()
    assert set(drawn) <= set(touched)
    assert untouched[0] not in drawn
    assert other[0] not in drawn
    assert _paper_id(client, drawn[0]) == _paper_id(client, touched[0])


def test_corpus_sample_honors_subcategory_and_citation_tier(client):
    settings = client.app.state.settings
    now = utcnow()
    session = client.app.state.Session()
    try:
        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid="PMC7001",
                doi="10.7/corpus-onc",
                title="Corpus oncology paper",
                year=2020,
                field="medicine",
                topic_subfield_id="2730",
                topic_subfield="Oncology",
                cited_by_count=60,
                status="indexed",
                sample_key=11,
                era="newer",
                retracted=False,
                rich=True,
                checkable=True,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid="PMC7002",
                doi="10.7/corpus-card",
                title="Corpus cardiology paper",
                year=2020,
                field="medicine",
                topic_subfield_id="2705",
                topic_subfield="Cardiology and Cardiovascular Medicine",
                cited_by_count=2,
                status="indexed",
                sample_key=12,
                era="newer",
                retracted=False,
                rich=True,
                checkable=True,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        filt = parse_assignment_filter("oncology", "highly_cited")
        row = sample_indexed(session, fields=None, eras=None, assignment_filter=filt)
        assert row is not None
        assert row.topic_subfield_id == "2730"
        assert row.cited_by_count >= 50
    finally:
        session.close()
    del settings


def test_filtered_assignment_can_open_a_matching_corpus_paper(client):
    settings = client.app.state.settings
    settings.min_filter_pool_size = 1
    settings.corpus_open_rate = 1.0
    storage = corpus_storage(settings)
    oncology_xml = ARTICLE.replace(b"PMC4242", b"PMC7001").replace(
        b"10.1000/example.assign", b"10.7/corpus-open-onc"
    )
    cardio_xml = ARTICLE.replace(b"PMC4242", b"PMC7002").replace(
        b"10.1000/example.assign", b"10.7/corpus-open-card"
    )
    storage.put_bytes("corpus/xml/PMC7001.xml", oncology_xml, "application/xml")
    storage.put_bytes("corpus/xml/PMC7002.xml", cardio_xml, "application/xml")
    now = utcnow()
    session = client.app.state.Session()
    try:
        for pmcid, doi, subfield, cited, key in (
            ("PMC7001", "10.7/corpus-open-onc", "2730", 70, 21),
            ("PMC7002", "10.7/corpus-open-card", "2705", 1, 22),
        ):
            session.add(
                CorpusPaper(
                    id=f"corpus-{pmcid}",
                    pmcid=pmcid,
                    doi=doi,
                    title="Example study of a treated group",
                    year=2020,
                    field="medicine",
                    topic_subfield_id=subfield,
                    topic_subfield="Oncology" if subfield == "2730" else "Cardiology and Cardiovascular Medicine",
                    cited_by_count=cited,
                    license="CC BY 4.0",
                    license_code="cc-by",
                    redistributable=True,
                    source="europepmc",
                    source_url=f"https://europepmc.org/articles/{pmcid}",
                    xml_url=f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML",
                    xml_key=f"corpus/xml/{pmcid}.xml",
                    has_tables=True,
                    has_statistics=True,
                    n_refs=1,
                    checkable=True,
                    rich=True,
                    priority=9,
                    status="indexed",
                    sample_key=key,
                    era="newer",
                    retracted=False,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
    finally:
        session.close()
    make_user(client, "corpus-onc")
    assigned = client.post(
        "/api/assignments",
        headers=auth("corpus-onc"),
        params={"topic": "oncology", "citation_tier": "highly_cited"},
        json={},
    )
    assert assigned.status_code == 200, assigned.text
    session = client.app.state.Session()
    try:
        opened = session.get(CorpusPaper, "corpus-PMC7001")
        other = session.get(CorpusPaper, "corpus-PMC7002")
        assert opened.paper_id
        assert other.paper_id is None
        paper = session.get(Paper, opened.paper_id)
        assert paper.topic_subfield_id == "2730"
    finally:
        session.close()


def _compiled_sql(statement, dialect) -> str:
    return str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


def test_filter_sql_is_indexable_and_has_no_like_or_coalesce():
    filt = parse_assignment_filter("oncology", "highly_cited")
    paper_stmt, corpus_stmt = pool_floor_statements(filt)
    sample = sample_statement(
        fields=None,
        eras=None,
        band="rich",
        probe=10,
        wrap=False,
        assignment_filter=filt,
    )
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        for statement in (paper_stmt, corpus_stmt, sample):
            sql = _compiled_sql(statement, dialect).casefold()
            assert "like" not in sql
            assert "coalesce" not in sql
            assert "cited_by_count >=" in sql or "cited_by_count>=" in sql.replace(" ", "")
            assert "topic_subfield_id" in sql


def test_open_lease_does_not_block_a_new_assignment(client, monkeypatch):
    client.app.state.settings.min_filter_pool_size = 1
    add_paper(client, doi="10.7/lease-skip", field="medicine", texts=[("statistic", MEAN_OK)])
    add_paper(client, doi="10.7/lease-skip-b", field="medicine", texts=[("statistic", MEAN_OK)])
    _stamp(client, "10.7/lease-skip", topic_subfield_id="2730", topic_subfield="Oncology", cited_by_count=80)
    _stamp(client, "10.7/lease-skip-b", topic_subfield_id="2730", topic_subfield="Oncology", cited_by_count=80)
    make_user(client, "lease-skip")
    first = client.post(
        "/api/assignments",
        headers=auth("lease-skip"),
        params={"topic": "oncology"},
        json={},
    )
    assert first.status_code == 200, first.text
    calls = {"n": 0}

    def counted(*args, **kwargs):
        calls["n"] += 1
        return widen_assignment_filter(*args, **kwargs)

    monkeypatch.setattr("publicpapers.assignment_filters.widen_assignment_filter", counted)
    monkeypatch.setattr("publicpapers.service.widen_assignment_filter", counted, raising=False)
    again = client.post(
        "/api/assignments",
        headers=auth("lease-skip"),
        params={"topic": "oncology"},
        json={},
    )
    assert again.status_code == 200, again.text
    assert again.json()["lease_id"] != first.json()["lease_id"]
    assert again.json()["item"]["id"] != first.json()["item"]["id"]
    assert calls["n"] >= 1


def test_pool_floor_cache_can_be_reset(client):
    settings = client.app.state.settings
    settings.min_filter_pool_size = 1
    add_paper(client, doi="10.7/cache-onc", field="medicine", texts=[("statistic", MEAN_OK)])
    _stamp(client, "10.7/cache-onc", topic_subfield_id="2730", topic_subfield="Oncology")
    session = client.app.state.Session()
    try:
        filt = parse_assignment_filter("oncology", "any")
        first = widen_assignment_filter(session, settings, filt)
        second = widen_assignment_filter(session, settings, filt)
        assert first == second
        reset_filter_pool_cache()
        third = widen_assignment_filter(session, settings, filt)
        assert third.topic == "oncology"
    finally:
        session.close()


def test_citation_backfill_copies_stored_counts_without_openalex(client):
    from publicpapers.corpus.metadata import backfill_cited_by_count
    from publicpapers.models import CitationWork

    now = utcnow()
    session = client.app.state.Session()
    try:
        paper_id = add_paper(client, doi="10.7/cite-backfill", field="medicine", texts=[("statistic", MEAN_OK)])
        paper = session.scalar(select(Paper).where(Paper.doi == "10.7/cite-backfill"))
        paper.cited_by_count = None
        session.add(
            CitationWork(
                id=new_id(),
                openalex_id="https://openalex.org/W7001",
                doi="10.7/cite-backfill",
                title="Cited work",
                cited_by_count=44,
                paper_id=paper.id,
                updated_at=now,
            )
        )
        session.commit()

        class _NoHttp:
            def breaker_allow(self, _host):
                return False

        result = backfill_cited_by_count(session, _NoHttp(), limit=10, contact="test@example.test")
        session.refresh(paper)
        assert result["copied"] >= 1
        assert paper.cited_by_count == 44
        del paper_id
    finally:
        session.close()
