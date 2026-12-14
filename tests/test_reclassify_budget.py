"""A cut-short OpenAlex refresh must not relabel rows that have a DOI."""

import httpx
from sqlalchemy import select

from publicpapers.corpus.http import PoliteClient
from publicpapers.corpus.metadata import openalex_batch
from datetime import datetime, timedelta, timezone

from publicpapers.fields import field_from_stored_topic, reclassify_field
from publicpapers.jobs.papers import (
    _PR35_START,
    _fetch_openalex_for_reclassify,
    _print_field_changes,
    _restore_decision,
    diagnose_restore,
    reclassify_stored,
)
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


def test_topic_display_names_map_only_when_exact():
    assert field_from_stored_topic(subject="Hearing Impairment and Communication") == "psychology"
    assert field_from_stored_topic(subject="Cardiovascular Health and Disease Prevention") == "medicine"
    assert field_from_stored_topic(subject="Parkinson's Disease Mechanisms and Treatments") == "medicine"
    # "communication" is inside the topic title. That is not a reason to call it social science.
    assert field_from_stored_topic(subject="Community Communication Workshop") is None
    assert field_from_stored_topic(subject="Neuroscience") == "biology"


def test_subject_topic_name_sets_the_field_and_an_unknown_name_does_not(client):
    session = client.app.state.Session()
    try:
        hearing = _paper(
            session,
            doi="10.9/hearing",
            title="A first description of Auslan handshapes",
            field="medicine",
        )
        heart = _paper(
            session,
            doi="10.9/heart",
            title="A note",
            field="social_science",
        )
        park = _paper(
            session,
            doi="10.9/park-topic",
            title="A note",
            field="social_science",
        )
        unknown = _paper(
            session,
            doi="10.9/unknown-topic",
            title="Deep learning for classroom students",
            field="medicine",
        )
        session.flush()
        for paper, subject in (
            (hearing, "Hearing Impairment and Communication"),
            (heart, "Cardiovascular Health and Disease Prevention"),
            (park, "Parkinson's Disease Mechanisms and Treatments"),
            (unknown, "Community Communication Workshop"),
        ):
            session.add(
                CorpusPaper(
                    id=new_id(),
                    doi=paper.doi,
                    title=paper.title,
                    year=2020,
                    field=paper.field,
                    subject=subject,
                    source="europepmc",
                    source_url="https://example.test/" + paper.doi,
                    paper_id=paper.id,
                    sample_key=1,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
        session.commit()
        assert reclassify_stored(session, {}) == 3
        session.commit()
        session.expire_all()
        assert session.get(Paper, hearing.id).field == "psychology"
        assert session.get(Paper, hearing.id).field_source == "openalex"
        assert session.get(Paper, heart.id).field == "medicine"
        assert session.get(Paper, park.id).field == "medicine"
        assert session.get(Paper, unknown.id).field == "medicine"
        assert session.get(Paper, unknown.id).field_source is None
    finally:
        session.close()


def test_pr35_window_restores_the_last_medicine_move(client, capsys):
    session = client.app.state.Session()
    try:
        paper = _paper(
            session,
            doi="10.9/window",
            title="A methods note",
            field="biology",
        )
        outside = _paper(
            session,
            doi="10.9/outside",
            title="A methods note",
            field="engineering",
        )
        session.flush()
        inside = _PR35_START + timedelta(minutes=10)
        later = _PR35_START + timedelta(minutes=20)
        for old, new, when, target in (
            ("medicine", "social_science", inside, paper.id),
            ("medicine", "biology", later, paper.id),
            ("medicine", "engineering", datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc), outside.id),
        ):
            session.add(
                MetadataChange(
                    id=new_id(),
                    item_id=None,
                    paper_id=target,
                    suggestion_id=None,
                    kind="wrong_field",
                    old_value=old,
                    new_value=new,
                    suggester_login=None,
                    confirmer_count=0,
                    suggested_at=when,
                    applied_at=when,
                    source="reclassify",
                )
            )
        session.commit()
        moves: list[tuple[str, str, str]] = []
        assert reclassify_stored(session, {}, moves) == 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "medicine"
        assert session.get(Paper, outside.id).field == "engineering"
        _print_field_changes(moves)
        printed = capsys.readouterr().out
        assert "medicine summary: away 0 back 1" in printed
    finally:
        session.close()


def test_unreliable_openalex_stamp_still_restores(client):
    session = client.app.state.Session()
    try:
        guessed = _paper(
            session,
            doi="10.9/stamped-guess",
            title="A methods note",
            field="social_science",
            field_source="openalex",
        )
        trusted = _paper(
            session,
            doi="10.9/stamped-topic",
            title="A methods note",
            field="social_science",
            field_source="openalex",
        )
        session.flush()
        when = datetime(2026, 12, 14, 5, 55, tzinfo=timezone.utc)
        for paper, subject in (
            (guessed, "Community Communication Workshop"),
            (trusted, "Hearing Impairment and Communication"),
        ):
            session.add(
                CorpusPaper(
                    id=new_id(),
                    doi=paper.doi,
                    title=paper.title,
                    year=2024,
                    field="social_science",
                    subject=subject,
                    field_source="openalex",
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
                    new_value="social_science",
                    suggester_login=None,
                    confirmer_count=0,
                    suggested_at=when,
                    applied_at=when,
                    source="reclassify",
                )
            )
        session.commit()
        assert reclassify_stored(session, {}) >= 1
        session.commit()
        session.expire_all()
        # No exact topic: the stamp is ignored and medicine comes back.
        assert session.get(Paper, guessed.id).field == "medicine"
        assert session.get(Paper, guessed.id).field_source is None
        # Exact topic: the lookup wins (psychology), not a forced return to medicine.
        assert session.get(Paper, trusted.id).field == "psychology"
        assert session.get(Paper, trusted.id).field_source == "openalex"
    finally:
        session.close()


def test_diagnose_restore_groups_reasons(client, capsys):
    session = client.app.state.Session()
    try:
        assert _restore_decision(None, [], "social_science") == "no_paper"
        paper = _paper(
            session,
            doi="10.1136/bmjopen-2026-119994",
            title="A community survey",
            field="biology",
            field_source="openalex",
        )
        session.flush()
        when = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
        session.add(
            CorpusPaper(
                id=new_id(),
                doi=paper.doi,
                title=paper.title,
                year=2024,
                field="biology",
                subject="Community Communication Workshop",
                field_source="openalex",
                source="europepmc",
                source_url="https://example.test/bmj",
                paper_id=paper.id,
                sample_key=3,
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
                new_value="social_science",
                suggester_login=None,
                confirmer_count=0,
                suggested_at=when,
                applied_at=when,
                source="reclassify",
            )
        )
        session.commit()
        assert diagnose_restore(session) == 0
        printed = capsys.readouterr().out
        assert "current_field_differs 1" in printed
        assert "10.1136/bmjopen-2026-119994" in printed
        assert "history=social_science current=biology" in printed
        assert "later on 2026-12-14 UTC: 1" in printed
    finally:
        session.close()


def test_topic_id_overrides_a_keyword_field_and_records_corpus_history(client):
    session = client.app.state.Session()
    try:
        row = CorpusPaper(
            id=new_id(),
            doi="10.9/corpus-only",
            title="A methods note",
            year=2020,
            field="social_science",
            field_source="openalex",
            topic_field_id="32",
            subject="Not used when the id is stored",
            source="europepmc",
            source_url="https://example.test/corpus-only",
            sample_key=4,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(row)
        session.commit()
        assert reclassify_stored(session, {}) == 1
        session.commit()
        session.expire_all()
        assert session.get(CorpusPaper, row.id).field == "psychology"
        change = session.scalar(select(MetadataChange).where(MetadataChange.corpus_id == row.id))
        assert change is not None
        assert change.paper_id is None
        assert change.old_value == "social_science"
        assert change.new_value == "psychology"
        assert change.source == "reclassify"
    finally:
        session.close()


def test_keyword_corpus_row_is_marked_for_fetch(client, capsys):
    session = client.app.state.Session()
    try:
        row = CorpusPaper(
            id=new_id(),
            doi="10.9/needs-topic",
            title="A methods note",
            year=2020,
            field="engineering",
            subject="Community Communication Workshop",
            source="europepmc",
            source_url="https://example.test/needs-topic",
            sample_key=5,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(row)
        session.commit()
        assert reclassify_stored(session, {}) == 0
        session.commit()
        session.expire_all()
        stored = session.get(CorpusPaper, row.id)
        assert stored.field == "engineering"
        assert stored.field_source == "needs_topic"
        assert diagnose_restore(session) == 0
        printed = capsys.readouterr().out
        assert "needs_fetch 1" in printed
        assert "10.9/needs-topic" in printed
    finally:
        session.close()


def test_medrxiv_intake_field_can_be_replayed(client):
    session = client.app.state.Session()
    try:
        row = CorpusPaper(
            id=new_id(),
            doi="10.9/medrxiv-note",
            title="A note",
            year=2020,
            field="engineering",
            subject="Custom Category",
            source="medrxiv",
            source_url="https://example.test/medrxiv-note",
            sample_key=6,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(row)
        session.commit()
        assert reclassify_stored(session, {}) == 1
        session.commit()
        session.expire_all()
        assert session.get(CorpusPaper, row.id).field == "medicine"
    finally:
        session.close()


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
                suggested_at=_PR35_START + timedelta(minutes=15),
                applied_at=_PR35_START + timedelta(minutes=15),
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
