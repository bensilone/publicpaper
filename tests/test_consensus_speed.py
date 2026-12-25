"""Incremental consensus matches a full recompute, and a large pass stays short."""

import logging
import time

from sqlalchemy import select

from publicpapers.jobs.consensus import main, run_consensus
from publicpapers.models import Item, Paper, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_OK, add_paper, lease_and_submit, make_user


def _snapshot(session) -> dict:
    session.expire_all()
    items = {
        item.id: (
            item.confirmed_label,
            item.confirmed_fingerprint,
            item.supporter_count,
            item.confirmed_at is not None,
        )
        for item in session.scalars(select(Item).where(Item.is_hidden_test.is_(False)))
    }
    papers = {
        paper.id: paper.confirmed_at is not None
        for paper in session.scalars(select(Paper).where(Paper.public.is_(True)))
    }
    return {"items": items, "papers": papers}


def test_incremental_matches_full_and_logs_phases(client, caplog):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "ada")
    make_user(client, "bea")
    kept = add_paper(client, doi="10.9/cons-kept", field="medicine", texts=[("statistic", MEAN_OK)])[0]
    dropped = add_paper(client, doi="10.9/cons-drop", field="medicine", texts=[("statistic", MEAN_OK)])[0]
    quiet = add_paper(client, doi="10.9/cons-quiet", field="biology", texts=[("statistic", MEAN_OK)])[0]
    for name, item_id in (("ada", kept), ("bea", dropped), ("ada", quiet)):
        posted = lease_and_submit(
            client,
            name,
            item_id,
            {"check": "grim", "mean": "5.20", "n": 10},
            MEAN_OK,
        )
        assert posted.status_code == 200, posted.text

    session = client.app.state.Session()
    try:
        with caplog.at_level(logging.INFO, logger="publicpapers.consensus"):
            first = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert first["full"] is True
        assert first["papers"] >= 3
        assert "consensus phase=select" in caplog.text
        assert "consensus phase=recompute" in caplog.text
        assert "consensus phase=suggestions" in caplog.text
        assert "consensus phase=watermark saved" in caplog.text
        assert "consensus phase=abstracts" in caplog.text
        assert "consensus phase=garbled_units" in caplog.text
        assert "consensus phase=question_pool" in caplog.text
        assert caplog.text.index("consensus phase=watermark saved") < caplog.text.index(
            "consensus phase=question_pool"
        )
        idle = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        assert idle["papers"] == 0
        assert idle["items"] == 0
        assert idle["full"] is False

        session.expire_all()
        doomed = session.scalar(select(Submission).where(Submission.item_id == dropped))
        doomed.voided_at = utcnow()
        doomed.void_reason = "test"
        doomed.touched_at = utcnow()
        kept_row = session.scalar(select(Submission).where(Submission.item_id == kept))
        kept_row.label_amendments = [{"label": "inconsistent", "at": utcnow().isoformat(), "source": "contributor"}]
        kept_row.touched_at = utcnow()
        session.commit()

        changed = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        assert changed["papers"] == 2
        after = _snapshot(session)
        assert after["items"][dropped][0] is None
        assert after["items"][kept][0] == "consistent"
        assert after["items"][quiet][0] == "consistent"
        again = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert again["full"] is True
        assert _snapshot(session) == after
    finally:
        session.close()


def test_consensus_help_offers_full():
    try:
        main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("help should exit")


def test_full_recompute_of_thirty_thousand_items_is_bounded(client):
    session = client.app.state.Session()
    try:
        now = utcnow()
        papers = []
        items = []
        for index in range(3000):
            paper_id = new_id()
            papers.append(
                Paper(
                    id=paper_id,
                    doi=f"10.9/bench-{index}",
                    title="Bench",
                    authors=[],
                    year=2018,
                    field="medicine",
                    source="pmc_oa",
                    public=True,
                    content_hash="sha256:bench",
                    storage_key="",
                    byte_size=1,
                    created_at=now,
                )
            )
            for position in range(10):
                items.append(
                    Item(
                        id=new_id(),
                        paper_id=paper_id,
                        kind="statistic",
                        position=position,
                        text="The treated group had a mean score of 5.20 (N = 10).",
                        is_hidden_test=False,
                    )
                )
        session.add_all(papers)
        session.flush()
        session.add_all(items)
        session.commit()
        started = time.perf_counter()
        result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        elapsed = time.perf_counter() - started
        assert result["items"] == 30_000
        assert result["full"] is True
        assert elapsed < 45, f"full recompute of 30000 items took {elapsed:.1f}s"
        follow = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        assert follow["papers"] == 0
        assert follow["items"] == 0
    finally:
        session.close()


def test_abstract_backfill_copies_by_doi_pmcid_and_paper_id(client):
    from datetime import datetime, timezone

    from publicpapers.db import ensure_corpus_paper_id_index
    from publicpapers.discovery import backfill_paper_abstracts
    from publicpapers.models import CorpusPaper, Paper

    abstract = (
        "We study whether the treated group keeps its gain after the trial ends. "
        "The estimate is uncertain once age and site are both in the model."
    )
    now = datetime.now(timezone.utc)
    ensure_corpus_paper_id_index(client.app.state.engine)
    session = client.app.state.Session()
    try:
        papers = []
        for doi, pmcid, key in (
            ("10.9/abs-doi", None, "doi"),
            (None, "PMCABS1", "pmcid"),
            ("10.9/abs-pid", None, "pid"),
        ):
            paper = Paper(
                id=new_id(),
                doi=doi,
                pmcid=pmcid,
                title=f"Paper {key}",
                authors=[],
                year=2020,
                field="biology",
                source="pmc_oa",
                public=True,
                content_hash=f"sha256:{key}",
                storage_key="",
                abstract_text=None,
                byte_size=1,
                created_at=now,
            )
            session.add(paper)
            papers.append((key, paper))
        session.flush()
        session.add_all(
            [
                CorpusPaper(
                    id=new_id(),
                    doi="10.9/abs-doi",
                    title="DOI match",
                    abstract_text=abstract,
                    field="biology",
                    source="europepmc",
                    source_url="https://doi.org/10.9/abs-doi",
                    status="indexed",
                    sample_key=1,
                    created_at=now,
                    updated_at=now,
                ),
                CorpusPaper(
                    id=new_id(),
                    pmcid="PMCABS1",
                    title="PMCID match",
                    abstract_text=abstract,
                    field="biology",
                    source="europepmc",
                    source_url="https://europepmc.org/PMCABS1",
                    status="indexed",
                    sample_key=2,
                    created_at=now,
                    updated_at=now,
                ),
                CorpusPaper(
                    id=new_id(),
                    doi="10.9/abs-other",
                    title="paper_id match",
                    abstract_text=abstract,
                    field="biology",
                    source="europepmc",
                    source_url="https://doi.org/10.9/abs-other",
                    status="indexed",
                    sample_key=3,
                    paper_id=papers[2][1].id,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        session.commit()
        assert backfill_paper_abstracts(session) == 3
        session.commit()
        for _key, paper in papers:
            session.refresh(paper)
            assert paper.abstract_text.startswith("We study")
        assert backfill_paper_abstracts(session) == 0
    finally:
        session.close()


def test_abstract_backfill_does_not_or_join_the_corpus(client):
    from sqlalchemy import event

    from publicpapers.discovery import backfill_paper_abstracts

    engine = client.app.state.engine
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    session = client.app.state.Session()
    event.listen(engine, "before_cursor_execute", before)
    try:
        backfill_paper_abstracts(session)
    finally:
        event.remove(engine, "before_cursor_execute", before)
        session.close()
    joined = [
        statement
        for statement in seen
        if "corpus_papers" in statement.lower() and " or " in statement.lower() and "join" in statement.lower()
    ]
    assert joined == []


def test_corpus_supply_walks_unopened_rows_in_sample_order(client):
    from datetime import datetime, timezone

    from publicpapers.discovery import _corpus_supply_rows
    from publicpapers.models import CorpusPaper

    now = datetime.now(timezone.utc)
    abstract = (
        "We study whether the treated group keeps its gain after the trial ends. "
        "The estimate is uncertain once age and site are both in the model."
    )
    session = client.app.state.Session()
    try:
        for key, rich, doi in ((10, False, "10.9/sup-a"), (20, True, "10.9/sup-b"), (30, False, "10.9/sup-c")):
            session.add(
                CorpusPaper(
                    id=new_id(),
                    doi=doi,
                    title=doi,
                    abstract_text=abstract,
                    field="physics",
                    source="europepmc",
                    source_url=f"https://doi.org/{doi}",
                    status="indexed",
                    sample_key=key,
                    rich=rich,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.add(
            CorpusPaper(
                id=new_id(),
                doi="10.9/sup-short",
                title="short",
                abstract_text="Too short.",
                field="physics",
                source="europepmc",
                source_url="https://doi.org/10.9/sup-short",
                status="indexed",
                sample_key=15,
                rich=False,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        rows = _corpus_supply_rows(session, "physics", 1, 2)
        assert [row.doi for row in rows] == ["10.9/sup-a", "10.9/sup-b"]
    finally:
        session.close()


def test_consensus_maintenance_indexes_exist_after_schema_upgrade(client):
    from publicpapers.db import init_db

    engine = client.app.state.engine
    init_db(engine)
    if engine.dialect.name == "postgresql":
        from sqlalchemy import text

        with engine.connect() as conn:
            names = {
                row[0]
                for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"))
            }
        assert "ix_corpus_papers_paper_id" in names
        assert "ix_corpus_unopened_field_sample" in names
        assert "ix_papers_missing_abstract" in names
    else:
        from sqlalchemy import text

        with engine.connect() as conn:
            names = {row[0] for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))}
        assert "ix_corpus_papers_paper_id" in names
        assert "ix_corpus_unopened_field_sample" in names
        assert "ix_papers_missing_abstract" in names


def test_postgres_supply_probe_uses_sample_index(client):
    import pytest
    from sqlalchemy import text
    from sqlalchemy.dialects import postgresql

    from publicpapers.db import init_db
    from publicpapers.models import CorpusPaper
    from sqlalchemy import select

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("sample-index plan is a postgres check")
    init_db(engine)
    statement = (
        select(CorpusPaper.id)
        .where(
            CorpusPaper.status == "indexed",
            CorpusPaper.retracted.is_(False),
            CorpusPaper.field == "medicine",
            CorpusPaper.rich.is_(False),
            CorpusPaper.paper_id.is_(None),
            CorpusPaper.sample_key >= 100,
        )
        .order_by(CorpusPaper.sample_key)
        .limit(20)
    )
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO corpus_papers (
                  id, title, year, field, redistributable, source, source_url,
                  has_tables, has_supplementary, has_statistics, n_refs, checkable,
                  rich, priority, status, sample_key, era, retracted, enrichment_pending,
                  created_at, updated_at, abstract_text
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  'Paper ' || i,
                  2020,
                  'medicine',
                  false,
                  'europepmc',
                  'https://example.test/' || i,
                  false, false, false, 0, false,
                  (i % 2 = 0),
                  0,
                  'indexed',
                  i,
                  'newer',
                  false,
                  false,
                  NOW(),
                  NOW(),
                  'We study whether the treated group keeps its gain after the trial ends. The estimate is uncertain once age and site are both in the model.'
                FROM generate_series(1, 50000) AS s(i)
                """
            )
        )
        conn.execute(text("ANALYZE corpus_papers"))
        plan = "\n".join(row[0] for row in conn.execute(text("EXPLAIN " + sql)))
    assert "Seq Scan on corpus_papers" not in plan, plan
    assert any(
        name in plan
        for name in (
            "ix_corpus_sample_field",
            "ix_corpus_sample_any",
            "ix_corpus_unopened_field_sample",
        )
    ), plan


def _add_open_paper(session, *, paper_id, doi, pmcid, abstract=None):
    from datetime import datetime, timezone

    from publicpapers.models import Paper

    session.add(
        Paper(
            id=paper_id,
            doi=doi,
            pmcid=pmcid,
            title=paper_id,
            authors=[],
            year=2020,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash=f"sha256:{paper_id}",
            storage_key="",
            abstract_text=abstract,
            byte_size=1,
            created_at=datetime.now(timezone.utc),
        )
    )


def test_abstract_backfill_walks_past_unmatched_papers(client):
    from datetime import datetime, timezone

    from publicpapers.discovery import backfill_paper_abstracts
    from publicpapers.models import CorpusPaper, Paper

    abstract = (
        "We study whether the treated group keeps its gain after the trial ends. "
        "The estimate is uncertain once age and site are both in the model."
    )
    now = datetime.now(timezone.utc)
    session = client.app.state.Session()
    try:
        _add_open_paper(session, paper_id="paper-a", doi="10.9/miss-a", pmcid="PMC-MISS-A")
        _add_open_paper(session, paper_id="paper-b", doi="10.9/miss-b", pmcid="PMC-MISS-B")
        _add_open_paper(session, paper_id="paper-c", doi="10.9/hit-c", pmcid="PMC-HIT-C")
        session.flush()
        session.add(
            CorpusPaper(
                id=new_id(),
                doi="10.9/hit-c",
                pmcid="PMC-HIT-C",
                title="Hit",
                abstract_text=abstract,
                field="biology",
                source="europepmc",
                source_url="https://doi.org/10.9/hit-c",
                status="indexed",
                sample_key=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        assert backfill_paper_abstracts(session, limit=2) == 0
        session.commit()
        assert session.get(Paper, "paper-c").abstract_text is None
        assert backfill_paper_abstracts(session, limit=2) == 1
        session.commit()
        session.refresh(session.get(Paper, "paper-c"))
        assert session.get(Paper, "paper-c").abstract_text.startswith("We study")
        assert backfill_paper_abstracts(session, limit=2) == 0
    finally:
        session.close()


def test_abstract_backfill_copies_doi_when_paper_id_index_is_missing(client):
    from datetime import datetime, timezone

    from sqlalchemy import event, text

    from publicpapers.discovery import backfill_paper_abstracts
    from publicpapers.models import CorpusPaper, Paper

    abstract = (
        "We study whether the treated group keeps its gain after the trial ends. "
        "The estimate is uncertain once age and site are both in the model."
    )
    now = datetime.now(timezone.utc)
    engine = client.app.state.engine
    session = client.app.state.Session()
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    try:
        _add_open_paper(session, paper_id="paper-doi", doi="10.9/only-doi", pmcid=None)
        session.flush()
        session.add(
            CorpusPaper(
                id=new_id(),
                doi="10.9/only-doi",
                title="DOI only",
                abstract_text=abstract,
                field="biology",
                source="europepmc",
                source_url="https://doi.org/10.9/only-doi",
                status="indexed",
                sample_key=4,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_paper_id"))
        event.listen(engine, "before_cursor_execute", before)
        try:
            assert backfill_paper_abstracts(session) == 1
        finally:
            event.remove(engine, "before_cursor_execute", before)
        session.commit()
        session.refresh(session.get(Paper, "paper-doi"))
        assert session.get(Paper, "paper-doi").abstract_text.startswith("We study")
        if engine.dialect.name == "postgresql":
            paper_id_lookups = [
                statement
                for statement in seen
                if "corpus_papers" in statement.lower()
                and "paper_id" in statement.lower()
                and " in " in statement.lower()
            ]
            assert paper_id_lookups == []
    finally:
        session.close()
        from publicpapers.db import ensure_corpus_paper_id_index

        ensure_corpus_paper_id_index(engine)


def test_postgres_abstract_lookups_do_not_seq_scan_corpus(client):
    import pytest
    from sqlalchemy import event, text

    from publicpapers.db import init_db
    from publicpapers.discovery import backfill_paper_abstracts

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("abstract lookup plans are a postgres check")
    init_db(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, doi, pmcid, title, authors, year, field, source, public,
                  content_hash, storage_key, byte_size, created_at, abstract_text, retracted
                )
                SELECT
                  'p' || lpad(i::text, 35, '0'),
                  '10.9/abs-plan-' || i,
                  'PMCPLAN' || i,
                  'Plan ' || i,
                  '[]'::jsonb,
                  2020,
                  'biology',
                  'pmc_oa',
                  true,
                  'sha256:plan' || i,
                  '',
                  1,
                  NOW(),
                  NULL,
                  false
                FROM generate_series(1, 20) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO corpus_papers (
                  id, doi, pmcid, title, year, field, redistributable, source, source_url,
                  has_tables, has_supplementary, has_statistics, n_refs, checkable,
                  rich, priority, status, sample_key, era, retracted, enrichment_pending,
                  created_at, updated_at, abstract_text, paper_id
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  '10.9/corpus-plan-' || i,
                  'PMCCORP' || i,
                  'Corpus ' || i,
                  2020,
                  'biology',
                  false,
                  'europepmc',
                  'https://example.test/' || i,
                  false, false, false, 0, false,
                  false,
                  0,
                  'indexed',
                  i,
                  'newer',
                  false,
                  false,
                  NOW(),
                  NOW(),
                  'We study whether the treated group keeps its gain after the trial ends. The estimate is uncertain once age and site are both in the model.',
                  CASE WHEN i <= 10 THEN 'p' || lpad(i::text, 35, '0') ELSE NULL END
                FROM generate_series(1, 50000) AS s(i)
                """
            )
        )
        conn.execute(text("ANALYZE papers"))
        conn.execute(text("ANALYZE corpus_papers"))

    seen: list[tuple[str, object]] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append((statement, parameters))

    session = client.app.state.Session()
    event.listen(engine, "before_cursor_execute", before)
    try:
        backfill_paper_abstracts(session, limit=20)
        session.rollback()
    finally:
        event.remove(engine, "before_cursor_execute", before)
        session.close()

    lookups = [
        (statement, parameters)
        for statement, parameters in seen
        if "FROM corpus_papers" in statement and " IN " in statement.upper()
    ]
    assert lookups, seen
    with engine.connect() as conn:
        for statement, parameters in lookups:
            plan = "\n".join(
                row[0]
                for row in conn.exec_driver_sql("EXPLAIN " + statement, parameters)
            )
            assert "Seq Scan on corpus_papers" not in plan, plan


def test_postgres_unmatched_abstract_backfill_stays_short(client):
    import time

    import pytest
    from sqlalchemy import text

    from publicpapers.db import init_db
    from publicpapers.discovery import backfill_paper_abstracts

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("large unmatched abstract timing is a postgres check")
    init_db(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, doi, pmcid, title, authors, year, field, source, public,
                  content_hash, storage_key, byte_size, created_at, abstract_text, retracted
                )
                SELECT
                  'u' || lpad(i::text, 35, '0'),
                  '10.9/unmatched-' || i,
                  'PMCUNM' || i,
                  'Unmatched ' || i,
                  '[]'::jsonb,
                  2020,
                  'biology',
                  'pmc_oa',
                  true,
                  'sha256:unm' || i,
                  '',
                  1,
                  NOW(),
                  NULL,
                  false
                FROM generate_series(1, 200) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO corpus_papers (
                  id, doi, title, year, field, redistributable, source, source_url,
                  has_tables, has_supplementary, has_statistics, n_refs, checkable,
                  rich, priority, status, sample_key, era, retracted, enrichment_pending,
                  created_at, updated_at, abstract_text
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  '10.9/corpus-unmatched-' || i,
                  'Corpus ' || i,
                  2020,
                  'biology',
                  false,
                  'europepmc',
                  'https://example.test/' || i,
                  false, false, false, 0, false,
                  false,
                  0,
                  'indexed',
                  i,
                  'newer',
                  false,
                  false,
                  NOW(),
                  NOW(),
                  'We study whether the treated group keeps its gain after the trial ends. The estimate is uncertain once age and site are both in the model.'
                FROM generate_series(1, 50000) AS s(i)
                """
            )
        )
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_paper_id"))
        conn.execute(text("ANALYZE corpus_papers"))
    session = client.app.state.Session()
    try:
        started = time.perf_counter()
        copied = backfill_paper_abstracts(session, limit=200)
        elapsed = time.perf_counter() - started
        session.rollback()
    finally:
        session.close()
        from publicpapers.db import ensure_corpus_paper_id_index

        ensure_corpus_paper_id_index(engine)
    assert copied == 0
    assert elapsed < 2, f"unmatched abstract backfill took {elapsed:.2f}s"
