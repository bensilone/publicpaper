from __future__ import annotations

import logging
import os
import re
import time

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from publicpapers.models import Base

logger = logging.getLogger("publicpapers")

# Columns created as json on the first deploy. Startup rewrites them to jsonb.
_JSON_COLUMNS = (
    ("contributors", "fields"),
    ("papers", "authors"),
    ("items", "answer_key"),
    ("items", "confirmed_evidence"),
    ("items", "confirmed_contributor_ids"),
    ("submissions", "extraction"),
    ("submissions", "server_evidence"),
    ("private_logs", "payload"),
    ("cluster_flags", "contributor_ids"),
    ("paper_reviews", "core_claims"),
    ("paper_reviews", "key_limitations"),
    ("paper_reviews", "open_questions"),
    ("paper_reviews", "key_concepts"),
    ("calibration_bank_items", "answer_key"),
    ("explorer_works", "sources"),
    ("explorer_query_cache", "payload"),
)


# Cloud Run allows 80 concurrent requests per instance, and the default
# AnyIO thread pool is 40. Cloud SQL here is 1 vCPU, so each process keeps
# a small pool and fails a checkout instead of opening unbounded connections.
_POOL_SIZE = 5
_MAX_OVERFLOW = 10
_POOL_TIMEOUT = 10
_POOL_RECYCLE = 1800
REQUEST_LOCK_TIMEOUT = "3s"
REQUEST_STATEMENT_TIMEOUT = "15s"
# Web requests only. Background jobs hold transactions across HTTP that can
# exceed this, so make_engine does not set it on the connection.
WEB_IDLE_IN_TRANSACTION = "60s"
STARTUP_LOCK_TIMEOUT = "5s"
STARTUP_STATEMENT_TIMEOUT = "15s"


def make_engine(url: str):
    if url.startswith("sqlite"):
        return create_engine(
            url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=_POOL_SIZE,
        max_overflow=_MAX_OVERFLOW,
        pool_timeout=_POOL_TIMEOUT,
        pool_recycle=_POOL_RECYCLE,
    )


def make_session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(engine, *, corpus_indexes: bool = True) -> None:
    """Create missing tables and apply cheap schema upgrades.

    Credit backfill, open-question cleanup, and code-link cleanup are data
    repair. They run from ``python -m publicpapers maintenance run``, not here.
    """
    started = time.perf_counter()
    Base.metadata.create_all(engine)
    upgrade_schema(engine, corpus_indexes=corpus_indexes)
    from publicpapers.corpus.fieldcounts import register_corpus_field_counts

    register_corpus_field_counts()
    logger.info("init_db elapsed=%.2f", time.perf_counter() - started)


def upgrade_schema(engine, *, corpus_indexes: bool = True) -> None:
    """Safe to run on every boot, including the existing production database.

    New tables from create_all already use jsonb on Postgres. Databases created
    before that still have json columns, which cannot be compared with DISTINCT.
    Lease release columns are added if this revision is the first to need them.
    """
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            for table, column in _JSON_COLUMNS:
                row = conn.execute(
                    text(
                        """
                        SELECT data_type
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND table_name = :table
                          AND column_name = :column
                        """
                    ),
                    {"table": table, "column": column},
                ).first()
                if row is not None and row[0] == "json":
                    conn.execute(text("SET LOCAL lock_timeout = '5s'"))
                    conn.execute(text("SET LOCAL statement_timeout = '15s'"))
                    conn.execute(
                        text(
                            f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
                            f'TYPE jsonb USING "{column}"::jsonb'
                        )
                    )
    _add_column(engine, "leases", "released_at", "TIMESTAMPTZ", "DATETIME")
    _add_column(engine, "leases", "release_reason", "VARCHAR(32)", "VARCHAR(32)")
    # Empty list: the contributor takes every item kind. JSONB on Postgres so
    # the column matches the type create_all uses for a new database.
    _add_column(
        engine,
        "contributors",
        "kinds",
        "JSONB NOT NULL DEFAULT '[]'::jsonb",
        "JSON NOT NULL DEFAULT '[]'",
    )
    _add_column(engine, "items", "retired_at", "TIMESTAMPTZ", "DATETIME")
    _add_column(engine, "submissions", "voided_at", "TIMESTAMPTZ", "DATETIME")
    _add_column(engine, "submissions", "void_reason", "TEXT", "TEXT")
    _add_column(engine, "submissions", "label_amendments", "JSONB", "JSON")
    _add_column(engine, "leases", "purpose", "VARCHAR(32)", "VARCHAR(32)")
    _add_column(engine, "leases", "handed_at", "TIMESTAMPTZ", "DATETIME")
    _live_submission_uniqueness(engine)
    _open_lease_uniqueness(engine)
    _add_column(engine, "items", "sample_key", "INTEGER", "INTEGER")
    _backfill_sample_keys(engine)
    _add_column(
        engine,
        "corpus_papers",
        "enrichment_pending",
        "BOOLEAN NOT NULL DEFAULT false",
        "BOOLEAN NOT NULL DEFAULT 0",
    )
    _add_column(engine, "papers", "field_override", "VARCHAR(32)", "VARCHAR(32)")
    _add_column(
        engine,
        "papers",
        "retracted",
        "BOOLEAN NOT NULL DEFAULT false",
        "BOOLEAN NOT NULL DEFAULT 0",
    )
    _add_column(engine, "corpus_papers", "field_override", "VARCHAR(32)", "VARCHAR(32)")
    _add_column(engine, "metadata_changes", "corpus_id", "VARCHAR(36)", "VARCHAR(36)")
    _add_column(engine, "papers", "field_source", "VARCHAR(16)", "VARCHAR(16)")
    _add_column(engine, "corpus_papers", "field_source", "VARCHAR(16)", "VARCHAR(16)")
    for table in ("papers", "corpus_papers"):
        _add_column(engine, table, "topic_field_id", "VARCHAR(8)", "VARCHAR(8)")
        _add_column(engine, table, "topic_subfield_id", "VARCHAR(8)", "VARCHAR(8)")
        _add_column(engine, table, "topic_field", "VARCHAR(80)", "VARCHAR(80)")
        _add_column(engine, table, "topic_subfield", "VARCHAR(160)", "VARCHAR(160)")
    _add_column(
        engine,
        "items",
        "needs_text_repair",
        "BOOLEAN NOT NULL DEFAULT false",
        "BOOLEAN NOT NULL DEFAULT 0",
    )
    _add_column(engine, "items", "duplicate_of", "VARCHAR(36)", "VARCHAR(36)")
    _add_column(engine, "metadata_changes", "source", "VARCHAR(32)", "VARCHAR(32)")
    _nullable_metadata_change_columns(engine)
    _add_column(engine, "metadata_suggestions", "evidence_ref", "TEXT", "TEXT")
    _add_column(engine, "metadata_suggestions", "withdraw_reason", "TEXT", "TEXT")
    _add_column(engine, "submissions", "touched_at", "TIMESTAMPTZ", "DATETIME")
    _add_nullable_text(engine, "papers", "abstract_text")
    _add_nullable_text(engine, "papers", "trans_title")
    _add_nullable_text(engine, "job_watermarks", "cursor")
    _add_nullable_text(engine, "corpus_papers", "abstract_text")
    _add_nullable_text(engine, "corpus_papers", "trans_title")
    _add_nullable_json(engine, "papers", "topics_json")
    _add_nullable_json(engine, "corpus_papers", "topics_json")
    # Nullable, no default: adding the column does not rewrite corpus_papers.
    _add_column(engine, "papers", "cited_by_count", "INTEGER", "INTEGER")
    _add_column(engine, "corpus_papers", "cited_by_count", "INTEGER", "INTEGER")
    _add_column(engine, "code_links", "checked_at", "TIMESTAMPTZ", "DATETIME")
    _add_column(engine, "code_links", "check_attempts", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0")
    _backfill_submission_touches(engine)
    _widen_item_kind(engine)
    _ensure_site_report(engine)
    _ensure_paper_notices(engine)
    _ensure_paper_license_overrides(engine)
    _add_column(engine, "papers", "notices_checked_at", "TIMESTAMPTZ", "DATETIME")
    _add_column(engine, "items", "impact_score", "DOUBLE PRECISION", "FLOAT")
    _add_column(engine, "items", "discrepancy_rel", "DOUBLE PRECISION", "FLOAT")
    # Nullable columns on submissions. No default, so the ALTER does not rewrite
    # the table, and this path does not read corpus_papers.
    _add_nullable_json(engine, "submissions", "benign_explanations_checked")
    _add_nullable_text(engine, "submissions", "disproval_note")
    _ensure_corpus_field_counts(engine)
    _ensure_paper_reviews(engine)
    _upgrade_contributor_identities(engine)
    _ensure_contributor_merge_column(engine)
    _ensure_pending_merges(engine)
    _ensure_api_token_expiry(engine)
    _ensure_calibration_quality_tables(engine)
    _add_column(engine, "contributor_quality", "agreement_version", "INTEGER", "INTEGER")
    _add_column(engine, "contributor_quality", "agreement_version_at", "TIMESTAMPTZ", "DATETIME")
    _add_column(engine, "items", "calibration_bank_id", "VARCHAR(36)", "VARCHAR(36)")
    _add_column(
        engine,
        "cluster_flags",
        "reviewed_abuse",
        "BOOLEAN NOT NULL DEFAULT false",
        "BOOLEAN NOT NULL DEFAULT 0",
    )
    _add_column(engine, "cluster_flags", "reviewed_at", "TIMESTAMPTZ", "DATETIME")
    _ensure_explorer_tables(engine)
    _ensure_indexes(engine, corpus_indexes=corpus_indexes)
    ensure_open_question_index(engine)


_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_items_kind_paper ON items (kind, paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_items_retired_kind ON items (retired_at, kind)",
    "CREATE INDEX IF NOT EXISTS ix_items_confirmed_at ON items (confirmed_at)",
    # Maintenance credit repair walks confirmed checks in id order and stops at LIMIT.
    """
    CREATE INDEX IF NOT EXISTS ix_items_confirmed_credit
    ON items (id)
    WHERE confirmed_at IS NOT NULL AND is_hidden_test IS FALSE AND confirmed_label IS NOT NULL
    """,
    # Open-question and code-unit cleanup walk one kind in id order.
    """
    CREATE INDEX IF NOT EXISTS ix_items_open_kind_id
    ON items (kind, id)
    WHERE retired_at IS NULL
    """,
    # Public inconsistent-finding pages sort on the stored impact score.
    """
    CREATE INDEX IF NOT EXISTS ix_items_impact_score
    ON items (impact_score DESC)
    WHERE confirmed_at IS NOT NULL AND impact_score IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_items_flag_confirmed
    ON items (confirmed_label, confirmed_at)
    WHERE confirmed_at IS NOT NULL
    """,
    # Assignment probes sample_key inside one kind and stops at the first row.
    "CREATE INDEX IF NOT EXISTS ix_items_kind_sample ON items (kind, sample_key)",
    "CREATE INDEX IF NOT EXISTS ix_submissions_item_id_touch ON submissions (item_id)",
    # A signed-in account lists its own submissions newest first.
    "CREATE INDEX IF NOT EXISTS ix_submissions_contributor_created ON submissions (contributor_id, created_at)",
    # Frontier assignment skips items this contributor already submitted.
    "CREATE INDEX IF NOT EXISTS ix_submissions_contributor_item ON submissions (contributor_id, item_id)",
    "CREATE INDEX IF NOT EXISTS ix_leases_item_open ON leases (item_id, released_at, submitted_at)",
    # Assignment checks one account's leases for a bounded candidate id list.
    "CREATE INDEX IF NOT EXISTS ix_leases_contributor_item ON leases (contributor_id, item_id)",
    # Near-complete ranking skips references that two accounts marked cannot_process.
    """
    CREATE INDEX IF NOT EXISTS ix_leases_cannot_process_item
    ON leases (item_id, contributor_id)
    WHERE release_reason = 'cannot_process'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_lease_open_contributor_item
    ON leases (contributor_id, item_id)
    WHERE submitted_at IS NULL AND released_at IS NULL
    """,
    "CREATE INDEX IF NOT EXISTS ix_submissions_voided ON submissions (voided_at)",
    "CREATE INDEX IF NOT EXISTS ix_submissions_touched_at ON submissions (touched_at)",
    "CREATE INDEX IF NOT EXISTS ix_submissions_touched_id ON submissions (touched_at, id)",
    # Frontier assignment walks recent live submissions and stops at LIMIT.
    """
    CREATE INDEX IF NOT EXISTS ix_submissions_live_touched_at
    ON submissions (touched_at DESC)
    WHERE voided_at IS NULL
    """,
    # Assignment reads stored candidates for the papers this request selected.
    """
    CREATE INDEX IF NOT EXISTS ix_assignment_frontier_items_generation_paper
    ON assignment_frontier_items (generation, paper_id, kind)
    """,
    # Open items on one frontier paper. paper_id leads so the lookup stays bounded.
    """
    CREATE INDEX IF NOT EXISTS ix_items_paper_open
    ON items (paper_id, kind)
    WHERE confirmed_at IS NULL AND retired_at IS NULL
    """,
    # Assignment offers only live hidden tests. Retired calibration rows stay out.
    """
    CREATE INDEX IF NOT EXISTS ix_items_hidden_active
    ON items (id)
    WHERE is_hidden_test IS TRUE AND retired_at IS NULL
    """,
    "CREATE INDEX IF NOT EXISTS ix_code_links_paper ON code_links (paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_contributions_contributor ON contributions (contributor_id)",
    "CREATE INDEX IF NOT EXISTS ix_contributions_contributor_role ON contributions (contributor_id, role)",
    "CREATE INDEX IF NOT EXISTS ix_leads_proposer_status ON leads (proposer_id, status)",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_contributions_credit
    ON contributions (contributor_id, role, target_type, target_id)
    WHERE corrects_id IS NULL
    """,
    "CREATE INDEX IF NOT EXISTS ix_open_questions_paper ON open_questions (paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_leads_question ON leads (question_id)",
    # Assignment probes one indexed slice. Equalities lead, sample_key is the
    # range, so LIMIT 1 does not sort the field. recency=any uses these.
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_field
    ON corpus_papers (status, retracted, field, rich, sample_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_any
    ON corpus_papers (status, retracted, rich, sample_key)
    """,
    # recency=older / newer probe era IN (...). A btree on (era, sample_key)
    # cannot walk sample_key order across two era values, so each recency has
    # a partial index whose WHERE matches that IN list. Older rows are a small
    # slice of corpus_papers; without these, a rich probe scans newer rows
    # until the 5s assignment statement timeout.
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_older
    ON corpus_papers (status, retracted, rich, sample_key)
    WHERE era IN ('older', 'unknown')
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_newer
    ON corpus_papers (status, retracted, rich, sample_key)
    WHERE era IN ('newer', 'unknown')
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_field_older
    ON corpus_papers (status, retracted, field, rich, sample_key)
    WHERE era IN ('older', 'unknown')
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_field_newer
    ON corpus_papers (status, retracted, field, rich, sample_key)
    WHERE era IN ('newer', 'unknown')
    """,
    # The "other" band leaves rich unconstrained, so sample_key must lead
    # after status and retracted. Topic and citation filters stay residual:
    # the older slice is small, and newer draws still match most rows.
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_era_older
    ON corpus_papers (status, retracted, sample_key)
    WHERE era IN ('older', 'unknown')
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_era_newer
    ON corpus_papers (status, retracted, sample_key)
    WHERE era IN ('newer', 'unknown')
    """,
    "CREATE INDEX IF NOT EXISTS ix_corpus_source_status ON corpus_papers (source, status)",
    "CREATE INDEX IF NOT EXISTS ix_corpus_enrichment_pending ON corpus_papers (enrichment_pending)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_confirmed_year ON explorer_works (confirmed, year)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_enrich_pending ON explorer_works (enrich_pending, confirmed)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_license ON explorer_works (license_code)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_journal ON explorer_works (journal_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_topics_topic ON explorer_work_topics (topic_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_countries_code ON explorer_work_countries (country_code, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_funders_funder ON explorer_work_funders (funder_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_institutions_inst ON explorer_work_institutions (institution_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_grants_grant ON explorer_work_grants (grant_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_query_cache_expires ON explorer_query_cache (expires_at)",
    # Consensus abstract backfill looks up the opened paper. Most corpus rows
    # are still unopened, so the partial index stays small.
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_papers_paper_id
    ON corpus_papers (paper_id)
    WHERE paper_id IS NOT NULL
    """,
    # Question-pool supply walks unopened rows in sample_key order and stops
    # at LIMIT. rich is omitted so the probe does not split on that flag.
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_unopened_field_sample
    ON corpus_papers (field, sample_key)
    WHERE paper_id IS NULL AND status = 'indexed'
    """,
    # Hourly abstract copy starts from papers that still have none.
    """
    CREATE INDEX IF NOT EXISTS ix_papers_missing_abstract
    ON papers (id)
    WHERE abstract_text IS NULL
    """,
    # Left in place after the finish-first assignment revert. Dropping the
    # index would need a migration. Assignment does not depend on it.
    """
    CREATE INDEX IF NOT EXISTS ix_papers_unconfirmed_open
    ON papers (id)
    WHERE public = true AND confirmed_at IS NULL
    """,
    "CREATE INDEX IF NOT EXISTS ix_papers_topic_subfield_id ON papers (topic_subfield_id)",
    "CREATE INDEX IF NOT EXISTS ix_papers_topic_field_id ON papers (topic_field_id)",
    "CREATE INDEX IF NOT EXISTS ix_papers_cited_by_count ON papers (cited_by_count)",
    """
    CREATE INDEX IF NOT EXISTS ix_papers_subfield_cited
    ON papers (topic_subfield_id, cited_by_count)
    """,
    # Filtered corpus draws and the pool-floor check stay on unopened indexed
    # rows. Equalities lead, sample_key is the range for assignment probes.
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_subfield
    ON corpus_papers (status, retracted, topic_subfield_id, sample_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_cited
    ON corpus_papers (status, retracted, cited_by_count, sample_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_subfield_cited_sample
    ON corpus_papers (status, retracted, topic_subfield_id, cited_by_count, sample_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_unopened_subfield_sample
    ON corpus_papers (topic_subfield_id, sample_key)
    WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_unopened_subfield_cited_sample
    ON corpus_papers (topic_subfield_id, cited_by_count, sample_key)
    WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_unopened_cited_sample
    ON corpus_papers (cited_by_count, sample_key)
    WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_unopened_topic_field_sample
    ON corpus_papers (topic_field_id, sample_key)
    WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_cited_null
    ON corpus_papers (id)
    WHERE cited_by_count IS NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_metadata_suggestion_open
    ON metadata_suggestions (item_id, kind) WHERE status = 'open'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_metadata_vote_once
    ON metadata_votes (suggestion_id, contributor_id)
    """,
    "CREATE INDEX IF NOT EXISTS ix_site_report_created_at ON site_report (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_site_report_status_created ON site_report (status, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_site_report_reporter_created ON site_report (reporter_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_citation_works_doi ON citation_works (doi)",
    "CREATE INDEX IF NOT EXISTS ix_citation_works_pmcid ON citation_works (pmcid)",
    "CREATE INDEX IF NOT EXISTS ix_citation_works_paper_id ON citation_works (paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_citation_works_corpus_id ON citation_works (corpus_id)",
    "CREATE INDEX IF NOT EXISTS ix_citation_edges_citing ON citation_edges (citing_work_id)",
    "CREATE INDEX IF NOT EXISTS ix_citation_edges_cited ON citation_edges (cited_work_id)",
    "CREATE INDEX IF NOT EXISTS ix_citation_queue_priority ON citation_queue (priority)",
    "CREATE INDEX IF NOT EXISTS ix_citation_queue_paper ON citation_queue (paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_citation_expansions_paper ON citation_expansions (paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_paper_reviews_paper_id ON paper_reviews (paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_paper_reviews_contributor_id ON paper_reviews (contributor_id)",
    "CREATE INDEX IF NOT EXISTS ix_paper_reviews_model_family ON paper_reviews (model_family)",
    """
    CREATE INDEX IF NOT EXISTS ix_paper_reviews_paper_live
    ON paper_reviews (paper_id)
    WHERE voided_at IS NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_review_live
    ON paper_reviews (paper_id, contributor_id)
    WHERE voided_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_papers_review_pool
    ON papers (confirmed_at)
    WHERE confirmed_at IS NOT NULL AND public = true AND retracted = false
    """,
    # Leaderboard Layer 2 window scans live reviews by account and time.
    """
    CREATE INDEX IF NOT EXISTS ix_paper_reviews_live_contributor_created
    ON paper_reviews (contributor_id, created_at)
    WHERE voided_at IS NULL
    """,
    # Leaderboard Discovery window scans original credits by role and time.
    """
    CREATE INDEX IF NOT EXISTS ix_contributions_role_created
    ON contributions (role, created_at)
    WHERE corrects_id IS NULL
    """,
    "CREATE INDEX IF NOT EXISTS ix_calibration_bank_active ON calibration_bank_items (active, retired_at)",
    "CREATE INDEX IF NOT EXISTS ix_items_calibration_bank_id ON items (calibration_bank_id)",
    "CREATE INDEX IF NOT EXISTS ix_api_tokens_expires_at ON api_tokens (expires_at)",
)


def _open_lease_uniqueness(engine) -> None:
    """One unsubmitted, unreleased lease per account and item.

    Older databases may hold an expired open row beside a newer lease on the
    same item. Close the extras before the unique index is created. A second
    boot finds the index and does nothing.
    """
    if "leases" not in set(inspect(engine).get_table_names()):
        return
    with engine.connect() as conn:
        exists = _index_exists(conn, "uq_lease_open_contributor_item", engine.dialect.name)
    if exists:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE leases
                SET released_at = expires_at,
                    release_reason = COALESCE(release_reason, 'expired')
                WHERE submitted_at IS NULL
                  AND released_at IS NULL
                  AND expires_at <= CURRENT_TIMESTAMP
                """
            )
        )
        extras = conn.execute(
            text(
                """
                SELECT contributor_id, item_id
                FROM leases
                WHERE submitted_at IS NULL AND released_at IS NULL
                GROUP BY contributor_id, item_id
                HAVING COUNT(*) > 1
                """
            )
        ).all()
        for contributor_id, item_id in extras:
            rows = conn.execute(
                text(
                    """
                    SELECT id FROM leases
                    WHERE contributor_id = :contributor_id
                      AND item_id = :item_id
                      AND submitted_at IS NULL
                      AND released_at IS NULL
                    ORDER BY created_at DESC, id DESC
                    """
                ),
                {"contributor_id": contributor_id, "item_id": item_id},
            ).all()
            for (lease_id,) in rows[1:]:
                conn.execute(
                    text(
                        """
                        UPDATE leases
                        SET released_at = CURRENT_TIMESTAMP,
                            release_reason = COALESCE(release_reason, 'duplicate')
                        WHERE id = :lease_id
                        """
                    ),
                    {"lease_id": lease_id},
                )
    _run_ddl(
        engine,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_lease_open_contributor_item "
        "ON leases (contributor_id, item_id) "
        "WHERE submitted_at IS NULL AND released_at IS NULL",
    )


def _live_submission_uniqueness(engine) -> None:
    """One live submission per account and item. A voided row may stay beside it.

    The original unique constraint blocked a resubmission after reopen. The
    partial index allows that. A second boot drops nothing new and creates
    nothing new.
    """
    if "submissions" not in set(inspect(engine).get_table_names()):
        return
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            present = conn.execute(
                text("SELECT 1 FROM pg_constraint WHERE conname = 'uq_submission_once'")
            ).first()
        if present is not None:
            _run_ddl(engine, "ALTER TABLE submissions DROP CONSTRAINT IF EXISTS uq_submission_once")
    else:
        with engine.begin() as conn:
            defined = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'submissions'")
            ).scalar()
            if defined and "uq_submission_once" in defined:
                # SQLite cannot drop a table constraint in place. Copy the rows
                # into a table that relies on the partial index below.
                conn.execute(text("PRAGMA foreign_keys=OFF"))
                conn.execute(text("ALTER TABLE submissions RENAME TO submissions_old_unique"))
                conn.execute(
                    text(
                        """
                        CREATE TABLE submissions (
                            id VARCHAR(36) NOT NULL,
                            contributor_id VARCHAR(36) NOT NULL,
                            item_id VARCHAR(36) NOT NULL,
                            lease_id VARCHAR(36) NOT NULL,
                            model VARCHAR(200) NOT NULL,
                            quote TEXT NOT NULL,
                            extraction JSON NOT NULL,
                            bot_label VARCHAR(64) NOT NULL,
                            server_label VARCHAR(64) NOT NULL,
                            server_evidence JSON NOT NULL,
                            fingerprint VARCHAR(64) NOT NULL,
                            in_confirmed_result BOOLEAN NOT NULL,
                            created_at DATETIME NOT NULL,
                            voided_at DATETIME,
                            void_reason TEXT,
                            PRIMARY KEY (id),
                            FOREIGN KEY(contributor_id) REFERENCES contributors (id),
                            FOREIGN KEY(item_id) REFERENCES items (id),
                            FOREIGN KEY(lease_id) REFERENCES leases (id)
                        )
                        """
                    )
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO submissions (
                            id, contributor_id, item_id, lease_id, model, quote, extraction,
                            bot_label, server_label, server_evidence, fingerprint,
                            in_confirmed_result, created_at, voided_at, void_reason
                        )
                        SELECT
                            id, contributor_id, item_id, lease_id, model, quote, extraction,
                            bot_label, server_label, server_evidence, fingerprint,
                            in_confirmed_result, created_at, voided_at, void_reason
                        FROM submissions_old_unique
                        """
                    )
                )
                conn.execute(text("DROP TABLE submissions_old_unique"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_submissions_contributor_id ON submissions (contributor_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_submissions_item_id ON submissions (item_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_submissions_fingerprint ON submissions (fingerprint)"))
                conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_submission_live "
                    "ON submissions (contributor_id, item_id) WHERE voided_at IS NULL"
                )
            )
        return
    with engine.connect() as conn:
        exists = _index_exists(conn, "uq_submission_live", engine.dialect.name)
    if not exists:
        _run_ddl(
            engine,
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_submission_live "
            "ON submissions (contributor_id, item_id) WHERE voided_at IS NULL",
        )


def _backfill_sample_keys(engine) -> None:
    """Give existing items a probe key. A second boot updates nothing."""
    if "items" not in set(inspect(engine).get_table_names()):
        return
    present = {info["name"] for info in inspect(engine).get_columns("items")}
    if "sample_key" not in present:
        return
    with engine.connect() as conn:
        missing = conn.execute(text("SELECT 1 FROM items WHERE sample_key IS NULL LIMIT 1")).first()
    if missing is None:
        return
    if engine.dialect.name == "postgresql":
        statement = (
            "UPDATE items SET sample_key = floor(random() * 2147483646)::int + 1 "
            "WHERE sample_key IS NULL"
        )
    else:
        statement = (
            "UPDATE items SET sample_key = abs(random() % 2147483646) + 1 "
            "WHERE sample_key IS NULL"
        )
    with engine.begin() as conn:
        conn.execute(text(statement))


def _nullable_metadata_change_columns(engine) -> None:
    """Automated field history has no suggestion and no account.

    Postgres columns created as NOT NULL are relaxed. A second boot changes
    nothing. SQLite tests create the table from the model, which is already nullable.
    """
    if engine.dialect.name != "postgresql":
        return
    if "metadata_changes" not in set(inspect(engine).get_table_names()):
        return
    with engine.begin() as conn:
        for column in ("suggestion_id", "item_id", "suggester_login", "paper_id"):
            row = conn.execute(
                text(
                    """
                    SELECT is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'metadata_changes'
                      AND column_name = :column
                    """
                ),
                {"column": column},
            ).first()
            if row is not None and row[0] == "NO":
                conn.execute(text(f'ALTER TABLE metadata_changes ALTER COLUMN "{column}" DROP NOT NULL'))


def _widen_item_kind(engine) -> None:
    """question_extraction does not fit the original 16-character kind column."""
    if engine.dialect.name != "postgresql":
        return
    if "items" not in set(inspect(engine).get_table_names()):
        return
    row = None
    with engine.begin() as conn:
        row = conn.execute(
            text(
                """
                SELECT character_maximum_length
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'items'
                  AND column_name = 'kind'
                """
            )
        ).first()
        if row is not None and row[0] is not None and int(row[0]) < 32:
            conn.execute(text("ALTER TABLE items ALTER COLUMN kind TYPE VARCHAR(32)"))


def _backfill_submission_touches(engine) -> None:
    """Fill touched_at once. A second boot updates nothing."""
    if "submissions" not in set(inspect(engine).get_table_names()):
        return
    present = {info["name"] for info in inspect(engine).get_columns("submissions")}
    if "touched_at" not in present:
        return
    with engine.connect() as conn:
        missing = conn.execute(text("SELECT 1 FROM submissions WHERE touched_at IS NULL LIMIT 1")).first()
    if missing is None:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE submissions SET touched_at = COALESCE(voided_at, created_at) "
                "WHERE touched_at IS NULL"
            )
        )


# Distinct from the confirmed-check backfill lock and the passage-retire lock.
_OPEN_QUESTION_INDEX_LOCK = 7432100222
_OPEN_QUESTION_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_question_extraction
ON items (paper_id)
WHERE kind = 'question_extraction' AND retired_at IS NULL
"""


def _create_open_question_index(session: Session) -> None:
    session.execute(text(_OPEN_QUESTION_INDEX))


def _open_question_index_lock(session: Session) -> bool:
    """True when this boot may build the index. SQLite has no advisory lock."""
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return True
    return bool(
        session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"),
            {"key": _OPEN_QUESTION_INDEX_LOCK},
        )
    )


def _build_open_question_index(engine) -> bool:
    """Dedupe and create the index while the lock is held. False when creation failed."""
    session = make_session_factory(engine)()
    try:
        apply_request_timeouts(
            session,
            lock=STARTUP_LOCK_TIMEOUT,
            statement=STARTUP_STATEMENT_TIMEOUT,
        )
        if not _open_question_index_lock(session):
            return True
        from publicpapers.discovery import dedupe_open_question_items

        retired = dedupe_open_question_items(session)
        session.flush()
        try:
            _create_open_question_index(session)
            session.commit()
        except Exception as exc:
            session.rollback()
            logger.warning("uq_open_question_extraction deferred: %s", type(exc).__name__)
            return False
        logger.info("deduped_open_question_items count=%s", retired)
        return True
    except Exception as exc:
        session.rollback()
        logger.warning("uq_open_question_extraction deferred: %s", type(exc).__name__)
        return False
    finally:
        session.close()


def ensure_open_question_index(engine) -> None:
    """One open question unit per paper. A failed build is logged and boot continues.

    A normal boot finds the index and returns. Dedupe and the unique index
    share one transaction and, on Postgres, one advisory lock. If a duplicate
    lands before the index, dedupe runs again and the index is tried once more.
    A second failure does not stop startup.
    """
    try:
        if "items" not in set(inspect(engine).get_table_names()):
            return
        with engine.connect() as conn:
            if _index_exists(conn, "uq_open_question_extraction", engine.dialect.name):
                return
        if _build_open_question_index(engine):
            return
        _build_open_question_index(engine)
    except Exception as exc:
        logger.warning("uq_open_question_extraction deferred: %s", type(exc).__name__)


_INDEX_NAME = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(\w+)",
    re.I,
)
_CREATE_INDEX = re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+", re.I)


def _pg_code(exc: BaseException) -> str:
    orig = getattr(exc, "orig", None)
    return str(getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None) or "")


def is_lock_timeout(exc: BaseException) -> bool:
    """True when Postgres refused to wait for a row or table lock."""
    if _pg_code(exc) == "55P03":
        return True
    message = str(exc).casefold()
    return "lock timeout" in message or "locknotavailable" in message or "55p03" in message


def is_deadlock(exc: BaseException) -> bool:
    """True when Postgres aborted the transaction to break a deadlock."""
    if _pg_code(exc) == "40P01":
        return True
    message = str(exc).casefold()
    return "deadlock detected" in message or "40p01" in message


def is_serialization_failure(exc: BaseException) -> bool:
    """True when Postgres aborted a serializable or repeatable-read conflict."""
    if _pg_code(exc) == "40001":
        return True
    message = str(exc).casefold()
    return "could not serialize" in message or "40001" in message


def is_retryable_tx_error(exc: BaseException) -> bool:
    """True when the whole transaction should roll back and may be retried later."""
    return is_lock_timeout(exc) or is_deadlock(exc) or is_serialization_failure(exc)


def pg_sqlstate(exc: BaseException) -> str:
    return _pg_code(exc)


def pg_constraint_name(exc: BaseException) -> str:
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    return str(getattr(diag, "constraint_name", None) or getattr(diag, "table_name", None) or "")


def is_statement_timeout(exc: BaseException) -> bool:
    """True when Postgres cancelled a statement that ran past statement_timeout."""
    if _pg_code(exc) == "57014":
        return True
    message = str(exc).casefold()
    return "statement timeout" in message or "querycanceled" in message or "57014" in message


def is_db_timeout(exc: BaseException) -> bool:
    """True when a lock wait, statement, or pool checkout hit its bound."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    if isinstance(exc, PoolTimeout):
        return True
    return is_lock_timeout(exc) or is_statement_timeout(exc)


def set_lock_timeout(session, delay: str = "5s") -> None:
    """Bound the lock wait for this transaction. SQLite has no lock timeout."""
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(text(f"SET LOCAL lock_timeout = '{delay}'"))


def set_statement_timeout(session, delay: str = "15s") -> None:
    """Bound one statement for this transaction. SQLite has no statement timeout."""
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(text(f"SET LOCAL statement_timeout = '{delay}'"))


def set_idle_in_transaction_timeout(session, delay: str = WEB_IDLE_IN_TRANSACTION) -> None:
    """Kill a web request that sits idle in a transaction. Jobs do not call this."""
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(text(f"SET LOCAL idle_in_transaction_session_timeout = '{delay}'"))


def apply_request_timeouts(
    session,
    *,
    lock: str = REQUEST_LOCK_TIMEOUT,
    statement: str = REQUEST_STATEMENT_TIMEOUT,
    idle: str | None = None,
) -> None:
    """Bound lock waits and statements on a request or maintenance transaction.

    ``idle`` is set only for web request sessions. Job engines leave
    idle_in_transaction_session_timeout at the server default.
    """
    set_lock_timeout(session, lock)
    set_statement_timeout(session, statement)
    if idle:
        set_idle_in_transaction_timeout(session, idle)


def _run_startup_step(session, name: str, work, fallback):
    """Run one boot step. A timeout is logged and skipped so /health can start."""
    try:
        apply_request_timeouts(
            session,
            lock=STARTUP_LOCK_TIMEOUT,
            statement=STARTUP_STATEMENT_TIMEOUT,
        )
        return work()
    except Exception as exc:
        session.rollback()
        if is_db_timeout(exc):
            logger.warning("%s skipped: %s", name, type(exc).__name__)
            return fallback
        raise


def _index_exists(conn, name: str, dialect: str) -> bool:
    """True when a valid index is already in the catalog. This read takes no table lock.

    Postgres leaves an INVALID index behind when CREATE INDEX CONCURRENTLY fails.
    That leftover is not usable, so it does not count as present.
    """
    if dialect == "postgresql":
        row = conn.execute(
            text(
                """
                SELECT idx.indisvalid
                FROM pg_class AS rel
                JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace
                JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                WHERE rel.relname = :name
                  AND ns.nspname = current_schema()
                """
            ),
            {"name": name},
        ).first()
        return bool(row and row[0])
    row = conn.execute(
        text("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = :name"),
        {"name": name},
    ).first()
    return row is not None


def index_is_ready(session, name: str) -> bool:
    """True when ``name`` exists and, on Postgres, is valid for queries."""
    bind = session.get_bind()
    dialect = bind.dialect.name if bind is not None else "sqlite"
    return _index_exists(session.connection(), name, dialect)


def _concurrent_index_sql(statement: str) -> str:
    """CREATE INDEX CONCURRENTLY, which cannot run inside a transaction block."""
    stripped = statement.strip()
    if re.search(r"\bCONCURRENTLY\b", stripped, re.I):
        return stripped
    return _CREATE_INDEX.sub(lambda match: match.group(0) + "CONCURRENTLY ", stripped, count=1)


# Concurrent builds wait for older snapshots. A 5s lock wait cancelled those
# builds under load and left INVALID indexes. Cloud Run's startup probe allows
# about 10 minutes, so the statement itself is bounded at 8 minutes.
_CONCURRENT_INDEX_LOCK_TIMEOUT = "0"
_CONCURRENT_INDEX_STATEMENT_TIMEOUT = "8min"


def _current_statement_timeout(conn) -> str:
    return str(conn.execute(text("SHOW statement_timeout")).scalar() or "0")


def _apply_concurrent_index_timeouts(conn) -> None:
    """Wait for locks and bound the concurrent index statement."""
    conn.execute(text(f"SET lock_timeout = {_CONCURRENT_INDEX_LOCK_TIMEOUT}"))
    conn.execute(text(f"SET statement_timeout = '{_CONCURRENT_INDEX_STATEMENT_TIMEOUT}'"))


def _restore_concurrent_index_timeouts(conn, previous_statement_timeout: str) -> None:
    """Put the pooled connection back to its earlier statement timeout."""
    try:
        conn.execute(
            text("SELECT set_config('statement_timeout', :value, false)"),
            {"value": previous_statement_timeout},
        )
    finally:
        conn.execute(text("RESET lock_timeout"))


def _drop_invalid_index(engine, name: str) -> None:
    """Remove a failed concurrent build so the name can be created again.

    Only the boot that holds the index lock calls this, so an INVALID row
    is a leftover rather than another instance's in-progress build.
    DROP INDEX CONCURRENTLY waits for older snapshots the same way the
    build does, so it uses the same lock and statement bounds.
    """
    if engine.dialect.name != "postgresql":
        return
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT idx.indisvalid
                FROM pg_class AS rel
                JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace
                JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                WHERE rel.relname = :name
                  AND ns.nspname = current_schema()
                """
            ),
            {"name": name},
        ).first()
        invalid = row is not None and not row[0]
    if not invalid:
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        previous = _current_statement_timeout(conn)
        try:
            _apply_concurrent_index_timeouts(conn)
            conn.execute(text(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"'))
        finally:
            _restore_concurrent_index_timeouts(conn, previous)


def _run_concurrent_index(engine, statement: str) -> None:
    """Build a corpus_papers index without a ShareLock that blocks writers.

    CREATE INDEX CONCURRENTLY cannot run inside a transaction. Writers keep
    going, including POST /api/assignments and the corpus backfill. A second
    boot that does not hold the index lock never reaches this path. The
    build waits for older snapshots instead of giving up after 5 seconds.
    """
    match = _INDEX_NAME.search(statement)
    name = match.group(1) if match else None
    if name:
        with engine.connect() as conn:
            if _index_exists(conn, name, "postgresql"):
                return
        _drop_invalid_index(engine, name)
    concurrent = _concurrent_index_sql(statement)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            previous = _current_statement_timeout(conn)
            try:
                _apply_concurrent_index_timeouts(conn)
                conn.execute(text(concurrent))
            finally:
                _restore_concurrent_index_timeouts(conn, previous)
    except Exception as exc:
        logger.warning("startup ddl deferred: %s", type(exc).__name__)


def _run_ddl(engine, statement: str) -> None:
    """Run one DDL statement. Postgres gives up after a short lock wait.

    A second boot that finds the object already present never calls this.
    A lock timeout is logged and startup continues, so serving is not blocked
    by a reclassify transaction. Indexes on Postgres use CONCURRENTLY so a
    build on corpus_papers, items, or submissions does not block assignment writes.
    """
    if engine.dialect.name != "postgresql":
        with engine.begin() as conn:
            conn.execute(text(statement))
        return
    if _CREATE_INDEX.search(statement) and any(
        table in statement
        for table in (
            "corpus_papers",
            "items",
            "submissions",
            "papers",
            "leases",
            "explorer_works",
            "explorer_work_topics",
            "explorer_work_institutions",
            "explorer_work_countries",
            "explorer_work_funders",
            "explorer_work_grants",
            "explorer_work_authors",
        )
    ):
        _run_concurrent_index(engine, statement)
        return
    for attempt in range(3):
        try:
            with engine.begin() as conn:
                conn.execute(text("SET LOCAL lock_timeout = '5s'"))
                conn.execute(text(statement))
            return
        except Exception as exc:
            logger.warning("startup ddl deferred: %s", type(exc).__name__)
            if attempt == 2:
                return
            time.sleep(0.2 * (attempt + 1))


# Distinct from the maintenance, ledger, and question-index locks.
_BOOT_INDEX_LOCK = 7432100444

# Correlated assignment probes read voided_at and void_reason from the index.
# SQLite has no INCLUDE, and ix_submissions_contributor_item already covers
# the same keys.
_SUBMISSION_VOID_COVERING_INDEX = (
    "CREATE INDEX IF NOT EXISTS ix_submissions_contributor_item_void "
    "ON submissions (contributor_id, item_id) INCLUDE (voided_at, void_reason)"
)


_CORPUS_PAPER_ID_INDEX = """
CREATE INDEX IF NOT EXISTS ix_corpus_papers_paper_id
ON corpus_papers (paper_id)
WHERE paper_id IS NOT NULL
"""


def ensure_corpus_paper_id_index(engine) -> None:
    """Index corpus rows that already point at an opened paper.

    Consensus looks up abstracts by paper_id. The partial index stays small
    because most corpus rows are still unopened. On Postgres the build is
    concurrent, so a corpus backfill can keep writing. A failed build is
    logged and the job continues; abstract copy then uses DOI and PMCID.
    """
    if "corpus_papers" not in set(inspect(engine).get_table_names()):
        return
    with engine.connect() as conn:
        if _index_exists(conn, "ix_corpus_papers_paper_id", engine.dialect.name):
            return
    _run_ddl(engine, _CORPUS_PAPER_ID_INDEX)


def _ensure_indexes(engine, *, corpus_indexes: bool = True) -> None:
    """Create indexes that are missing. An index that already exists is not touched.

    Checking the catalog first means a normal boot locks nothing. The API boot
    skips corpus_papers indexes; the corpus job creates those. On Postgres
    index builds use CREATE INDEX CONCURRENTLY, outside a transaction,
    so assignment writes are not blocked. Each new index is its own
    transaction otherwise, so a wait on one table does not hold locks on the others.
    A second boot that cannot take the boot index lock skips creation and
    continues serving.
    """
    if engine.dialect.name != "postgresql":
        _create_missing_indexes(engine, corpus_indexes=corpus_indexes)
        return
    lock_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    locked = False
    try:
        locked = bool(
            lock_conn.execute(
                text("SELECT pg_try_advisory_lock(:key)"),
                {"key": _BOOT_INDEX_LOCK},
            ).scalar()
        )
        if not locked:
            return
        _create_missing_indexes(engine, corpus_indexes=corpus_indexes)
    finally:
        try:
            if locked:
                lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": _BOOT_INDEX_LOCK},
                )
        finally:
            try:
                lock_conn.execute(text("RESET lock_timeout"))
            finally:
                lock_conn.close()


def _create_missing_indexes(engine, *, corpus_indexes: bool = True) -> None:
    """Check pg_index, drop an INVALID leftover, and build each missing index."""
    pending: list[str] = []
    with engine.connect() as conn:
        for statement in _INDEXES:
            if not corpus_indexes and "corpus_papers" in statement:
                continue
            match = _INDEX_NAME.search(statement)
            if match and _index_exists(conn, match.group(1), engine.dialect.name):
                continue
            pending.append(statement)
        if engine.dialect.name == "postgresql" and "submissions" in set(inspect(engine).get_table_names()):
            match = _INDEX_NAME.search(_SUBMISSION_VOID_COVERING_INDEX)
            if match and not _index_exists(conn, match.group(1), engine.dialect.name):
                pending.append(_SUBMISSION_VOID_COVERING_INDEX)
    for statement in pending:
        match = _INDEX_NAME.search(statement)
        if match and engine.dialect.name == "postgresql":
            _drop_invalid_index(engine, match.group(1))
        _run_ddl(engine, statement)


def _column_exists(conn, table: str, column: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = :table
              AND column_name = :column
            """
        ),
        {"table": table, "column": column},
    ).first()
    return row is not None


def _add_nullable_json(engine, table: str, column: str) -> None:
    """Add a nullable JSON column. Skip the ALTER when the column is already there.

    Postgres checks information_schema first so a second boot does not take a
    lock on the table. The ALTER uses a short lock timeout and no default.
    """
    import time

    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            if _column_exists(conn, table, column):
                return
        statement = f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{column}" JSONB'
        for attempt in range(3):
            try:
                with engine.begin() as conn:
                    if _column_exists(conn, table, column):
                        return
                    conn.execute(text("SET LOCAL lock_timeout = '500ms'"))
                    conn.execute(text(statement))
                return
            except Exception as exc:
                logger.warning(
                    "add column %s.%s deferred: %s",
                    table,
                    column,
                    type(exc).__name__,
                )
                if attempt == 2:
                    return
                time.sleep(0.2 * (attempt + 1))
        return
    _add_column(engine, table, column, "JSONB", "JSON")


def _add_nullable_text(engine, table: str, column: str) -> None:
    """Add a nullable text column. On Postgres 16 this is a metadata-only change.

    ADD COLUMN IF NOT EXISTS with no default does not rewrite the table.
    A short lock timeout is retried so boot does not wait behind a backfill.
    """
    import time

    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            present = conn.execute(
                text(
                    """
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = :table
                      AND column_name = :column
                    """
                ),
                {"table": table, "column": column},
            ).first()
        if present is not None:
            return
        statement = f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{column}" TEXT'
        for attempt in range(3):
            try:
                with engine.begin() as conn:
                    conn.execute(text("SET LOCAL lock_timeout = '500ms'"))
                    conn.execute(text(statement))
                return
            except Exception as exc:
                logger.warning(
                    "add column %s.%s deferred: %s",
                    table,
                    column,
                    type(exc).__name__,
                )
                if attempt == 2:
                    return
                time.sleep(0.2 * (attempt + 1))
        return
    _add_column(engine, table, column, "TEXT", "TEXT")


def _ensure_paper_notices(engine) -> None:
    """Create paper_notices when this revision is the first to need it.

    create_all already builds the table on a new database. This statement is
    the path for a database that booted before the table existed. It does not
    read corpus_papers.
    """
    if "paper_notices" in set(inspect(engine).get_table_names()):
        return
    if engine.dialect.name == "postgresql":
        detected = "TIMESTAMPTZ NOT NULL"
    else:
        detected = "DATETIME NOT NULL"
    _run_ddl(
        engine,
        f"""
        CREATE TABLE IF NOT EXISTS paper_notices (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            paper_id VARCHAR(36) NOT NULL REFERENCES papers (id),
            kind VARCHAR(32) NOT NULL,
            source VARCHAR(16) NOT NULL,
            notice_doi VARCHAR(255) NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            detected_at {detected},
            CONSTRAINT uq_paper_notice UNIQUE (paper_id, kind, source, notice_doi)
        )
        """,
    )


def _ensure_paper_license_overrides(engine) -> None:
    """Create paper_license_overrides when this revision is the first to need it.

    create_all already builds the table on a new database. This statement is
    the path for a database that booted before the table existed. A second
    boot finds the table and does nothing. The primary key is paper_id, so
    this path does not add a separate index.
    """
    if "paper_license_overrides" in set(inspect(engine).get_table_names()):
        return
    if engine.dialect.name == "postgresql":
        reviewed = "TIMESTAMPTZ NOT NULL"
        allowed = "BOOLEAN NOT NULL"
    else:
        reviewed = "DATETIME NOT NULL"
        allowed = "BOOLEAN NOT NULL"
    _run_ddl(
        engine,
        f"""
        CREATE TABLE IF NOT EXISTS paper_license_overrides (
            paper_id VARCHAR(36) NOT NULL PRIMARY KEY REFERENCES papers (id),
            allowed {allowed},
            note TEXT NOT NULL DEFAULT '',
            reviewed_by VARCHAR(120) NOT NULL DEFAULT '',
            reviewed_at {reviewed}
        )
        """,
    )


def _ensure_corpus_field_counts(engine) -> None:
    """Create the tiny field summary. This does not read corpus_papers."""
    if "corpus_field_counts" in set(inspect(engine).get_table_names()):
        return
    _run_ddl(
        engine,
        """
        CREATE TABLE IF NOT EXISTS corpus_field_counts (
            field TEXT NOT NULL PRIMARY KEY,
            count INTEGER NOT NULL
        )
        """,
    )


def _ensure_explorer_tables(engine) -> None:
    """Create explorer tables when this revision is the first to need them.

    create_all already builds them on a new database. Production has no
    alembic_version table, so boot is the path that adds the tables.
    """
    existing = set(inspect(engine).get_table_names())
    if "explorer_works" in existing and "explorer_summaries" in existing:
        return
    from publicpapers.models import Base

    Base.metadata.create_all(engine)


def _ensure_paper_reviews(engine) -> None:
    """Create paper_reviews when this revision is the first to need it.

    create_all already builds the table on a new database. This statement is
    the path for a database that booted before the table existed. A second
    boot finds the table and does nothing. Layer 2 reviews stay off Layer 1.
    """
    if "paper_reviews" in set(inspect(engine).get_table_names()):
        return
    if engine.dialect.name == "postgresql":
        created = "TIMESTAMPTZ NOT NULL"
        voided = "TIMESTAMPTZ"
        json_type = "JSONB NOT NULL DEFAULT '[]'::jsonb"
        bool_true = "BOOLEAN NOT NULL DEFAULT false"
    else:
        created = "DATETIME NOT NULL"
        voided = "DATETIME"
        json_type = "JSON NOT NULL DEFAULT '[]'"
        bool_true = "BOOLEAN NOT NULL DEFAULT 0"
    _run_ddl(
        engine,
        f"""
        CREATE TABLE IF NOT EXISTS paper_reviews (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            paper_id VARCHAR(36) NOT NULL REFERENCES papers (id),
            contributor_id VARCHAR(36) NOT NULL REFERENCES contributors (id),
            model VARCHAR(200) NOT NULL,
            model_family VARCHAR(32) NOT NULL,
            study_design VARCHAR(32) NOT NULL,
            claims_match_results VARCHAR(32) NOT NULL,
            evidence_strength VARCHAR(32) NOT NULL,
            data_available {bool_true},
            code_available {bool_true},
            preregistered {bool_true},
            conflicts_disclosed {bool_true},
            sample_size_summary VARCHAR(200) NOT NULL DEFAULT '',
            core_claims {json_type},
            key_limitations {json_type},
            open_questions {json_type},
            key_concepts {json_type},
            created_at {created},
            voided_at {voided},
            CONSTRAINT ck_paper_review_study_design CHECK (
                study_design IN ('rct', 'observational', 'meta_analysis', 'in_vitro',
                'computational', 'case_study', 'review', 'other')
            ),
            CONSTRAINT ck_paper_review_claims_match CHECK (
                claims_match_results IN ('supported', 'mostly_supported', 'overstated')
            ),
            CONSTRAINT ck_paper_review_evidence_strength CHECK (
                evidence_strength IN ('strong', 'moderate', 'preliminary', 'inconclusive')
            ),
            CONSTRAINT ck_paper_review_sample_size CHECK (length(sample_size_summary) <= 200)
        )
        """,
    )


def _ensure_site_report(engine) -> None:
    """Create site_report when this revision is the first to need it.

    create_all already builds the table on a new database. This statement is
    the path for a database that booted before the table existed, and a second
    boot finds the table and does nothing. Reports do not change paper data.
    """
    if "site_report" in set(inspect(engine).get_table_names()):
        return
    if engine.dialect.name == "postgresql":
        created = "TIMESTAMPTZ NOT NULL"
        resolved = "TIMESTAMPTZ"
    else:
        created = "DATETIME NOT NULL"
        resolved = "DATETIME"
    _run_ddl(
        engine,
        f"""
        CREATE TABLE IF NOT EXISTS site_report (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            created_at {created},
            reporter_id VARCHAR(36) NOT NULL REFERENCES contributors (id),
            kind VARCHAR(32) NOT NULL,
            paper_id VARCHAR(36),
            item_id VARCHAR(36),
            url TEXT,
            message TEXT NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'open',
            resolved_at {resolved},
            CONSTRAINT ck_site_report_kind CHECK (
                kind IN ('wrong_field', 'wrong_metadata', 'broken_page', 'bad_task', 'bug', 'other')
            ),
            CONSTRAINT ck_site_report_status CHECK (
                status IN ('open', 'resolved', 'dismissed')
            ),
            CONSTRAINT ck_site_report_message CHECK (length(message) <= 2000)
        )
        """,
    )


def _upgrade_contributor_identities(engine) -> None:
    """Allow X-only contributors and keep GitHub ids unique.

    Existing GitHub rows stay intact. New X columns are nullable. GitHub
    columns that were NOT NULL are relaxed so an X-only account does not
    need a GitHub id. SQLite cannot drop NOT NULL in place, so that dialect
    rebuilds the table once. A second boot finds the new shape and stops.
    """
    if "contributors" not in set(inspect(engine).get_table_names()):
        return
    _add_column(engine, "contributors", "x_id", "VARCHAR(64)", "VARCHAR(64)")
    _add_column(engine, "contributors", "x_username", "VARCHAR(64)", "VARCHAR(64)")
    _add_column(engine, "contributors", "x_created_at", "TIMESTAMPTZ", "DATETIME")
    if engine.dialect.name == "postgresql":
        _drop_not_null(engine, "contributors", "github_id")
        _drop_not_null(engine, "contributors", "github_login")
        _drop_not_null(engine, "contributors", "github_created_at")
        _ensure_contributor_identity_check(engine)
    else:
        _sqlite_relax_contributor_identities(engine)
    _run_ddl(
        engine,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_contributors_x_id "
        "ON contributors (x_id) WHERE x_id IS NOT NULL",
    )
    _run_ddl(
        engine,
        "CREATE INDEX IF NOT EXISTS ix_contributors_x_username ON contributors (x_username)",
    )


def _drop_not_null(engine, table: str, column: str) -> None:
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        row = conn.execute(
            text(
                """
                SELECT is_nullable
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = :table
                  AND column_name = :column
                """
            ),
            {"table": table, "column": column},
        ).first()
        if row is not None and row[0] == "NO":
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" DROP NOT NULL'))


def _ensure_contributor_identity_check(engine) -> None:
    if engine.dialect.name != "postgresql":
        return
    with engine.connect() as conn:
        present = conn.execute(
            text("SELECT 1 FROM pg_constraint WHERE conname = 'ck_contributor_identity'")
        ).first()
    if present is not None:
        return
    _run_ddl(
        engine,
        "ALTER TABLE contributors ADD CONSTRAINT ck_contributor_identity "
        "CHECK (github_id IS NOT NULL OR x_id IS NOT NULL)",
    )


def _ensure_contributor_merge_column(engine) -> None:
    """Allow a merged tombstone row so ledger contributor_id values stay valid."""
    if "contributors" not in set(inspect(engine).get_table_names()):
        return
    _add_column(engine, "contributors", "merged_into_id", "VARCHAR(36)", "VARCHAR(36)")
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            definition = conn.execute(
                text(
                    """
                    SELECT pg_get_constraintdef(oid)
                    FROM pg_constraint
                    WHERE conname = 'ck_contributor_identity'
                    """
                )
            ).scalar()
        wanted = "merged_into_id IS NOT NULL"
        if not definition or wanted not in str(definition):
            with engine.begin() as conn:
                conn.execute(text("SET LOCAL lock_timeout = '5s'"))
                conn.execute(text("ALTER TABLE contributors DROP CONSTRAINT IF EXISTS ck_contributor_identity"))
                conn.execute(
                    text(
                        "ALTER TABLE contributors ADD CONSTRAINT ck_contributor_identity "
                        "CHECK (github_id IS NOT NULL OR x_id IS NOT NULL OR merged_into_id IS NOT NULL)"
                    )
                )
        _run_ddl(
            engine,
            "CREATE INDEX IF NOT EXISTS ix_contributors_merged_into_id ON contributors (merged_into_id)",
        )
        return
    with engine.connect() as conn:
        defined = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'contributors'")
        ).scalar()
    if defined and "merged_into_id" in defined and "merged_into_id IS NOT NULL" in defined:
        return
    _sqlite_rebuild_contributor_merge_check(engine)


def _sqlite_rebuild_contributor_merge_check(engine) -> None:
    with engine.connect() as conn:
        info = conn.execute(text("PRAGMA table_info(contributors)")).all()
    if not info:
        return
    columns = [row[1] for row in info]
    with engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        conn.execute(text("ALTER TABLE contributors RENAME TO contributors_old_merge"))
        conn.execute(
            text(
                """
                CREATE TABLE contributors (
                    id VARCHAR(36) NOT NULL,
                    github_id VARCHAR(64),
                    github_login VARCHAR(64),
                    github_created_at DATETIME,
                    x_id VARCHAR(64),
                    x_username VARCHAR(64),
                    x_created_at DATETIME,
                    created_at DATETIME NOT NULL,
                    fields JSON NOT NULL,
                    kinds JSON NOT NULL,
                    recency VARCHAR(16) NOT NULL,
                    payout_account VARCHAR(255),
                    test_correct INTEGER NOT NULL,
                    test_total INTEGER NOT NULL,
                    merged_into_id VARCHAR(36),
                    PRIMARY KEY (id),
                    CONSTRAINT ck_contributor_identity CHECK (
                        github_id IS NOT NULL OR x_id IS NOT NULL OR merged_into_id IS NOT NULL
                    ),
                    UNIQUE (github_id),
                    UNIQUE (x_id)
                )
                """
            )
        )
        select_cols = []
        dest_cols = [
            "id",
            "github_id",
            "github_login",
            "github_created_at",
            "x_id",
            "x_username",
            "x_created_at",
            "created_at",
            "fields",
            "kinds",
            "recency",
            "payout_account",
            "test_correct",
            "test_total",
            "merged_into_id",
        ]
        for name in dest_cols:
            if name in columns:
                select_cols.append(f'"{name}"')
            elif name in {"x_id", "x_username", "x_created_at", "payout_account", "merged_into_id"}:
                select_cols.append("NULL")
            elif name == "kinds":
                select_cols.append("'[]'")
            elif name in {"test_correct", "test_total"}:
                select_cols.append("0")
            elif name == "fields":
                select_cols.append("'[]'")
            elif name == "recency":
                select_cols.append("'any'")
            else:
                select_cols.append("NULL")
        conn.execute(
            text(
                "INSERT INTO contributors ("
                + ", ".join(dest_cols)
                + ") SELECT "
                + ", ".join(select_cols)
                + " FROM contributors_old_merge"
            )
        )
        conn.execute(text("DROP TABLE contributors_old_merge"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_github_id ON contributors (github_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_github_login ON contributors (github_login)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_x_id ON contributors (x_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_x_username ON contributors (x_username)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_merged_into_id ON contributors (merged_into_id)"))
        conn.execute(text("PRAGMA foreign_keys=ON"))


def _ensure_pending_merges(engine) -> None:
    """Create pending_merges when this revision is the first to need it."""
    if "pending_merges" in set(inspect(engine).get_table_names()):
        return
    if engine.dialect.name == "postgresql":
        created = "TIMESTAMPTZ NOT NULL"
        consumed = "TIMESTAMPTZ"
    else:
        created = "DATETIME NOT NULL"
        consumed = "DATETIME"
    _run_ddl(
        engine,
        f"""
        CREATE TABLE IF NOT EXISTS pending_merges (
            token_hash VARCHAR(64) NOT NULL PRIMARY KEY,
            source_id VARCHAR(36) NOT NULL,
            target_id VARCHAR(36) NOT NULL,
            mode VARCHAR(16) NOT NULL,
            provider VARCHAR(16) NOT NULL,
            provider_id VARCHAR(64) NOT NULL,
            session_digest VARCHAR(64) NOT NULL,
            created_at {created},
            expires_at {created},
            consumed_at {consumed}
        )
        """,
    )
    _run_ddl(engine, "CREATE INDEX IF NOT EXISTS ix_pending_merges_source_id ON pending_merges (source_id)")
    _run_ddl(engine, "CREATE INDEX IF NOT EXISTS ix_pending_merges_target_id ON pending_merges (target_id)")
    _run_ddl(engine, "CREATE INDEX IF NOT EXISTS ix_pending_merges_expires_at ON pending_merges (expires_at)")


def _sqlite_relax_contributor_identities(engine) -> None:
    with engine.connect() as conn:
        info = conn.execute(text("PRAGMA table_info(contributors)")).all()
        defined = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'contributors'")
        ).scalar()
    if not info:
        return
    not_null = {row[1]: bool(row[3]) for row in info}
    needs_rebuild = any(not_null.get(column) for column in ("github_id", "github_login", "github_created_at"))
    has_check = bool(defined) and "ck_contributor_identity" in defined
    if not needs_rebuild and has_check:
        return
    columns = [row[1] for row in info]
    with engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        conn.execute(text("ALTER TABLE contributors RENAME TO contributors_old_identity"))
        conn.execute(
            text(
                """
                CREATE TABLE contributors (
                    id VARCHAR(36) NOT NULL,
                    github_id VARCHAR(64),
                    github_login VARCHAR(64),
                    github_created_at DATETIME,
                    x_id VARCHAR(64),
                    x_username VARCHAR(64),
                    x_created_at DATETIME,
                    created_at DATETIME NOT NULL,
                    fields JSON NOT NULL,
                    kinds JSON NOT NULL,
                    recency VARCHAR(16) NOT NULL,
                    payout_account VARCHAR(255),
                    test_correct INTEGER NOT NULL,
                    test_total INTEGER NOT NULL,
                    merged_into_id VARCHAR(36),
                    PRIMARY KEY (id),
                    CONSTRAINT ck_contributor_identity CHECK (
                        github_id IS NOT NULL OR x_id IS NOT NULL OR merged_into_id IS NOT NULL
                    ),
                    UNIQUE (github_id),
                    UNIQUE (x_id)
                )
                """
            )
        )
        select_cols = []
        for name in (
            "id",
            "github_id",
            "github_login",
            "github_created_at",
            "x_id",
            "x_username",
            "x_created_at",
            "created_at",
            "fields",
            "kinds",
            "recency",
            "payout_account",
            "test_correct",
            "test_total",
            "merged_into_id",
        ):
            if name in columns:
                select_cols.append(f'"{name}"')
            elif name in {"x_id", "x_username", "x_created_at", "payout_account", "merged_into_id"}:
                select_cols.append("NULL")
            elif name == "kinds":
                select_cols.append("'[]'")
            elif name in {"test_correct", "test_total"}:
                select_cols.append("0")
            elif name == "fields":
                select_cols.append("'[]'")
            elif name == "recency":
                select_cols.append("'any'")
            else:
                select_cols.append("NULL")
        conn.execute(
            text(
                "INSERT INTO contributors ("
                "id, github_id, github_login, github_created_at, x_id, x_username, "
                "x_created_at, created_at, fields, kinds, recency, payout_account, "
                "test_correct, test_total, merged_into_id) SELECT "
                + ", ".join(select_cols)
                + " FROM contributors_old_identity"
            )
        )
        conn.execute(text("DROP TABLE contributors_old_identity"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_github_id ON contributors (github_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_github_login ON contributors (github_login)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_x_id ON contributors (x_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_contributors_x_username ON contributors (x_username)"))
        conn.execute(text("PRAGMA foreign_keys=ON"))


def _add_column(engine, table: str, column: str, postgres_type: str, other_type: str) -> None:
    tables = set(inspect(engine).get_table_names())
    if table not in tables:
        return
    present = {info["name"] for info in inspect(engine).get_columns(table)}
    if column in present:
        return
    column_type = postgres_type if engine.dialect.name == "postgresql" else other_type
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text("SET LOCAL statement_timeout = '15s'"))
        conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {column} {column_type}'))


def _token_ttl_days() -> int:
    raw = (os.environ.get("PUBLICPAPERS_TOKEN_TTL_DAYS") or "").strip()
    if raw:
        try:
            days = int(raw)
        except ValueError:
            days = 90
        if days > 0:
            return days
    return 90


def _ensure_calibration_quality_tables(engine) -> None:
    """Create private bank and quality tables when this revision is the first to need them.

    create_all already builds them on a new database. These statements are the
    path for a database that booted earlier. They do not rewrite items or
    submissions. The items.calibration_bank_id column is added separately as a
    nullable column with no default, so the ALTER does not rewrite the table.
    """
    tables = set(inspect(engine).get_table_names())
    if engine.dialect.name == "postgresql":
        ts = "TIMESTAMPTZ"
        json_type = "JSONB"
        bool_true = "BOOLEAN NOT NULL DEFAULT true"
        bool_false_sql = None
    else:
        ts = "DATETIME"
        json_type = "JSON"
        bool_true = "BOOLEAN NOT NULL DEFAULT 1"
        bool_false_sql = None
    del bool_false_sql
    if "calibration_bank_items" not in tables:
        _run_ddl(
            engine,
            f"""
            CREATE TABLE IF NOT EXISTS calibration_bank_items (
                id VARCHAR(36) NOT NULL PRIMARY KEY,
                slug VARCHAR(80) NOT NULL,
                kind VARCHAR(32) NOT NULL DEFAULT 'statistic',
                text TEXT NOT NULL,
                answer_key {json_type} NOT NULL,
                template_id VARCHAR(64),
                rotation_id VARCHAR(64) NOT NULL DEFAULT '',
                active {bool_true},
                active_from {ts},
                active_until {ts},
                retired_at {ts},
                created_at {ts} NOT NULL,
                CONSTRAINT uq_calibration_bank_slug UNIQUE (slug)
            )
            """,
        )
    if "contributor_quality" not in tables:
        _run_ddl(
            engine,
            f"""
            CREATE TABLE IF NOT EXISTS contributor_quality (
                contributor_id VARCHAR(36) NOT NULL PRIMARY KEY REFERENCES contributors (id),
                consensus_items INTEGER NOT NULL DEFAULT 0,
                consensus_agreed INTEGER NOT NULL DEFAULT 0,
                consensus_agreement_rate FLOAT,
                skip_count INTEGER NOT NULL DEFAULT 0,
                lease_count INTEGER NOT NULL DEFAULT 0,
                skip_rate FLOAT,
                not_applicable_count INTEGER NOT NULL DEFAULT 0,
                submission_count INTEGER NOT NULL DEFAULT 0,
                updated_at {ts} NOT NULL
            )
            """,
        )


def _ensure_api_token_expiry(engine) -> None:
    """Add expiry columns and give existing keys a full TTL from this boot."""
    _add_column(engine, "api_tokens", "expires_at", "TIMESTAMPTZ", "DATETIME")
    _add_column(engine, "api_tokens", "last_used_at", "TIMESTAMPTZ", "DATETIME")
    tables = set(inspect(engine).get_table_names())
    if "api_tokens" not in tables:
        return
    days = _token_ttl_days()
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text("SET LOCAL statement_timeout = '15s'"))
            conn.execute(
                text(
                    "UPDATE api_tokens SET expires_at = NOW() + (:days * INTERVAL '1 day') "
                    "WHERE expires_at IS NULL"
                ),
                {"days": days},
            )
        else:
            conn.execute(
                text(
                    "UPDATE api_tokens SET expires_at = datetime('now', :offset) "
                    "WHERE expires_at IS NULL"
                ),
                {"offset": f"+{days} days"},
            )
        # The expires_at index is created with the other boot indexes, under
        # the boot index lock, so two instances cannot build it together.
