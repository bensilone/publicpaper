from __future__ import annotations

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from publicpapers.models import Base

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
)


def make_engine(url: str):
    if url.startswith("sqlite"):
        return create_engine(
            url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    return create_engine(url, pool_pre_ping=True)


def make_session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(engine) -> None:
    Base.metadata.create_all(engine)
    upgrade_schema(engine)


def upgrade_schema(engine) -> None:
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
    _add_column(engine, "items", "sample_key", "INTEGER", "INTEGER")
    _backfill_sample_keys(engine)
    _add_column(
        engine,
        "corpus_papers",
        "enrichment_pending",
        "BOOLEAN NOT NULL DEFAULT false",
        "BOOLEAN NOT NULL DEFAULT 0",
    )
    _ensure_indexes(engine)


_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_items_kind_paper ON items (kind, paper_id)",
    "CREATE INDEX IF NOT EXISTS ix_items_retired_kind ON items (retired_at, kind)",
    "CREATE INDEX IF NOT EXISTS ix_items_confirmed_at ON items (confirmed_at)",
    # Assignment probes sample_key inside one kind and stops at the first row.
    "CREATE INDEX IF NOT EXISTS ix_items_kind_sample ON items (kind, sample_key)",
    "CREATE INDEX IF NOT EXISTS ix_submissions_item_id_touch ON submissions (item_id)",
    "CREATE INDEX IF NOT EXISTS ix_leases_item_open ON leases (item_id, released_at, submitted_at)",
    "CREATE INDEX IF NOT EXISTS ix_submissions_voided ON submissions (voided_at)",
    # Assignment probes one indexed slice. Equalities lead, sample_key is the
    # range, so LIMIT 1 does not sort the field. Era is a residual filter.
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_field
    ON corpus_papers (status, retracted, field, rich, sample_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_corpus_sample_any
    ON corpus_papers (status, retracted, rich, sample_key)
    """,
    "CREATE INDEX IF NOT EXISTS ix_corpus_source_status ON corpus_papers (source, status)",
    "CREATE INDEX IF NOT EXISTS ix_corpus_enrichment_pending ON corpus_papers (enrichment_pending)",
)


def _backfill_sample_keys(engine) -> None:
    """Give existing items a probe key. A second boot updates nothing."""
    if "items" not in set(inspect(engine).get_table_names()):
        return
    present = {info["name"] for info in inspect(engine).get_columns("items")}
    if "sample_key" not in present:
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


def _ensure_indexes(engine) -> None:
    """Idempotent. CREATE INDEX IF NOT EXISTS is safe on the existing production database."""
    with engine.begin() as conn:
        for statement in _INDEXES:
            conn.execute(text(statement))


def _add_column(engine, table: str, column: str, postgres_type: str, other_type: str) -> None:
    tables = set(inspect(engine).get_table_names())
    if table not in tables:
        return
    present = {info["name"] for info in inspect(engine).get_columns(table)}
    if column in present:
        return
    column_type = postgres_type if engine.dialect.name == "postgresql" else other_type
    with engine.begin() as conn:
        conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {column} {column_type}'))
