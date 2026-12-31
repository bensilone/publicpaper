"""Cohort ranking stays inside the assignment statement timeout on Postgres."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select, text

from publicpapers.models import Contributor
from publicpapers.fingerprint_recompute import preview_fingerprint_normalization
from publicpapers.service import (
    _choose_frontier_item,
    _compute_active_cohort_paper_ids,
    _paper_open_counts,
    reset_frontier_cache,
    utcnow,
)
from tests.test_api import make_user

# Production-scale working set from the Dec 28 assignment review.
_PAPERS = 10800
_ITEMS_PER_PAPER = 20
_SUBMISSIONS = 110000
_COHORT_BUDGET_SECONDS = 3.0
_FRONTIER_BUDGET_SECONDS = 0.10


def _seed_production_scale(engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO contributors (
                  id, github_id, github_login, github_created_at, created_at,
                  fields, kinds, recency, test_correct, test_total
                ) VALUES (
                  '00000000-0000-0000-0000-000000000001',
                  'rank-speed',
                  'rank-speed',
                  TIMESTAMPTZ '2018-01-01',
                  NOW(),
                  '[]'::jsonb,
                  '[]'::jsonb,
                  'any',
                  3,
                  3
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, doi, title, authors, year, field, source, public,
                  content_hash, storage_key, byte_size, retracted, created_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  '10.9/rank-' || i,
                  'Rank paper ' || i,
                  '[]'::jsonb,
                  2019,
                  'biology',
                  'pmc_oa',
                  true,
                  'sha256:rank',
                  '',
                  1,
                  false,
                  NOW()
                FROM generate_series(1, :papers) AS s(i)
                """
            ),
            {"papers": _PAPERS},
        )
        conn.execute(
            text(
                """
                INSERT INTO items (
                  id, paper_id, kind, position, text, is_hidden_test,
                  supporter_count, needs_text_repair, sample_key, confirmed_at
                )
                SELECT
                  lpad(((p.i - 1) * :items + k.n)::text, 36, '0'),
                  lpad(p.i::text, 36, '0'),
                  CASE WHEN k.n <= 2 THEN 'statistic' ELSE 'reference' END,
                  k.n,
                  'Item ' || p.i || '-' || k.n,
                  false,
                  0,
                  false,
                  ((p.i * 20 + k.n) % 2147483646) + 1,
                  CASE
                    WHEN k.n = 1 THEN NOW()
                    WHEN p.i % 60 = 0 AND k.n = 2 THEN NOW()
                    ELSE NULL
                  END
                FROM generate_series(1, :papers) AS p(i)
                CROSS JOIN generate_series(1, :items) AS k(n)
                """
            ),
            {"papers": _PAPERS, "items": _ITEMS_PER_PAPER},
        )
        conn.execute(
            text(
                """
                INSERT INTO leases (
                  id, contributor_id, item_id, created_at, expires_at, submitted_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  '00000000-0000-0000-0000-000000000001',
                  lpad(i::text, 36, '0'),
                  NOW(),
                  NOW() + INTERVAL '30 minutes',
                  NOW()
                FROM generate_series(1, :submissions) AS s(i)
                """
            ),
            {"submissions": _SUBMISSIONS},
        )
        conn.execute(
            text(
                """
                INSERT INTO submissions (
                  id, contributor_id, item_id, lease_id, model, quote, extraction,
                  bot_label, server_label, server_evidence, fingerprint,
                  in_confirmed_result, created_at, touched_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  '00000000-0000-0000-0000-000000000001',
                  lpad(i::text, 36, '0'),
                  lpad(i::text, 36, '0'),
                  'grok-3',
                  'quote',
                  '{"check":"grim"}'::jsonb,
                  'consistent',
                  'consistent',
                  '{}'::jsonb,
                  lpad(i::text, 64, 'a'),
                  false,
                  NOW(),
                  NOW()
                FROM generate_series(1, :submissions) AS s(i)
                """
            ),
            {"submissions": _SUBMISSIONS},
        )
        conn.execute(
            text(
                """
                INSERT INTO contributors (
                  id, github_id, github_login, github_created_at, created_at,
                  fields, kinds, recency, test_correct, test_total
                ) VALUES
                  ('00000000-0000-0000-0000-000000000002', 'rank-block-a', 'rank-block-a', TIMESTAMPTZ '2018-01-01', NOW(), '[]'::jsonb, '[]'::jsonb, 'any', 3, 3),
                  ('00000000-0000-0000-0000-000000000003', 'rank-block-b', 'rank-block-b', TIMESTAMPTZ '2018-01-01', NOW(), '[]'::jsonb, '[]'::jsonb, 'any', 3, 3)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO leases (
                  id, contributor_id, item_id, created_at, expires_at, released_at, release_reason
                )
                SELECT
                  lpad((1000000 + i * 2 + c.n)::text, 36, '0'),
                  CASE WHEN c.n = 1 THEN '00000000-0000-0000-0000-000000000002' ELSE '00000000-0000-0000-0000-000000000003' END,
                  lpad(i::text, 36, '0'),
                  NOW(),
                  NOW(),
                  NOW(),
                  'cannot_process'
                FROM generate_series(3, :items, 20) AS s(i)
                CROSS JOIN generate_series(1, 2) AS c(n)
                WHERE i % 40 = 3
                """
            ),
            {"items": _PAPERS * _ITEMS_PER_PAPER},
        )
        conn.execute(text("ANALYZE papers"))
        conn.execute(text("ANALYZE items"))
        conn.execute(text("ANALYZE submissions"))
        conn.execute(text("ANALYZE leases"))


def _explain(conn, sql: str) -> str:
    return "\n".join(row[0] for row in conn.execute(text("EXPLAIN " + sql)))


def test_cohort_ranking_stays_cheap_on_production_scale_postgres(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("production-scale ranking timings are a postgres check")
    _seed_production_scale(engine)
    reset_frontier_cache()
    settings = client.app.state.settings
    settings.active_frontier_size = 25
    session = client.app.state.Session()
    try:
        started = time.perf_counter()
        cohort = _compute_active_cohort_paper_ids(session, settings)
        cohort_seconds = time.perf_counter() - started
        assert len(cohort) == 25
        started = time.perf_counter()
        counts = _paper_open_counts(session, cohort)
        counts_seconds = time.perf_counter() - started
        assert len(counts) == 25
        make_user(client, "rank-reader")
        person = session.scalar(select(Contributor).where(Contributor.github_login == "rank-reader"))
        settings.frontier_cache_ttl_seconds = 60.0
        from publicpapers.service import refresh_assignment_cohort_cache

        refresh_assignment_cohort_cache(session, settings)
        session.commit()
        reset_frontier_cache()
        started = time.perf_counter()
        chosen = _choose_frontier_item(session, person, settings, utcnow())
        frontier_seconds = time.perf_counter() - started
        print(
            "rank_speed "
            f"papers={_PAPERS} items={_PAPERS * _ITEMS_PER_PAPER} submissions={_SUBMISSIONS} "
            f"cohort_s={cohort_seconds:.3f} open_counts_s={counts_seconds:.3f} "
            f"frontier_s={frontier_seconds:.3f} chosen={None if chosen is None else chosen.id}",
            flush=True,
        )
        assert cohort_seconds < _COHORT_BUDGET_SECONDS, cohort_seconds
        assert counts_seconds < _FRONTIER_BUDGET_SECONDS, counts_seconds
        # Ranking counts stay under 100 ms. The full frontier pick also loads
        # eligible items and touch counts, and CI runners vary, so that pick
        # only has to stay well inside the 5 s assignment statement timeout.
        assert frontier_seconds < 1.0, frontier_seconds
        assert chosen is not None
        started = time.perf_counter()
        preview = preview_fingerprint_normalization(
            session, client.app.state.storage, settings
        )
        dry_run_seconds = time.perf_counter() - started
        print(f"fingerprint_dry_run_s={dry_run_seconds:.3f} rewritten={preview['submissions_rewritten']}", flush=True)
        assert dry_run_seconds < 60.0, dry_run_seconds
        session.rollback()
    finally:
        session.close()

    with engine.connect() as conn:
        progress_plan = _explain(
            conn,
            """
            SELECT items.paper_id,
                   count(*) AS total,
                   count(*) FILTER (WHERE items.confirmed_at IS NOT NULL) AS confirmed,
                   count(*) FILTER (WHERE items.confirmed_at IS NULL) AS open_n,
                   count(*) FILTER (
                     WHERE items.confirmed_at IS NULL AND items.kind <> 'reference'
                   ) AS open_nonref
            FROM items
            JOIN papers ON papers.id = items.paper_id
            WHERE papers.public IS TRUE
              AND papers.confirmed_at IS NULL
              AND papers.source <> 'calibration'
              AND items.is_hidden_test IS FALSE
              AND items.retired_at IS NULL
            GROUP BY items.paper_id
            """,
        )
        candidate_plan = _explain(
            conn,
            """
            SELECT items.paper_id,
                   count(*) FILTER (WHERE items.confirmed_at IS NULL) AS open_n,
                   count(*) FILTER (
                     WHERE items.confirmed_at IS NULL AND items.kind <> 'reference'
                   ) AS open_nonref
            FROM items
            WHERE items.paper_id IN (
              '00000000-0000-0000-0000-000000000001',
              '000000000000000000000000000000000002'
            )
              AND items.is_hidden_test IS FALSE
              AND items.retired_at IS NULL
            GROUP BY items.paper_id
            """,
        )
    assert "corpus_papers" not in progress_plan
    assert "corpus_papers" not in candidate_plan
    assert "Seq Scan on corpus_papers" not in progress_plan
    assert "Seq Scan on corpus_papers" not in candidate_plan
