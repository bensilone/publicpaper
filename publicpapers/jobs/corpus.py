"""Admin corpus backfill and daily sync. There is no HTTP route for this."""

from __future__ import annotations

import argparse

from publicpapers.config import get_settings
from publicpapers.corpus.checkpoint import clear_checkpoint
from publicpapers.corpus.http import PoliteClient
from publicpapers.corpus.materialize import corpus_storage
from publicpapers.corpus.metadata import backfill_cited_by_count, enrich_pending
from publicpapers.corpus.pipeline import enrich_with, run_source
from publicpapers.corpus.sources import DEFAULT_SOURCES, build_sources
from publicpapers.db import init_db, make_engine, make_session_factory

BUCKET = "publicpapers-517500-corpus"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Index open-access studies for later assignment")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_run(name: str, limit: int) -> None:
        command = sub.add_parser(name)
        command.add_argument("--limit", type=int, default=limit)
        command.add_argument("--source", action="append", choices=list(DEFAULT_SOURCES))
        command.add_argument("--batch-size", type=int, default=25)
        command.add_argument(
            "--include-sparse",
            action="store_true",
            help="Also store papers with no tables, statistics, supplementary files, or references",
        )

    add_run("backfill", 50_000)
    sub.choices["backfill"].add_argument(
        "--reset-checkpoint",
        action="store_true",
        help="Clear the backfill cursor for each selected source before this run",
    )
    add_run("sync", 5_000)
    reset = sub.add_parser("reset-checkpoint")
    reset.add_argument("--source", required=True, choices=list(DEFAULT_SOURCES))
    reset.add_argument("--mode", default="backfill", choices=("backfill", "sync"))
    enrich = sub.add_parser("enrich")
    enrich.add_argument("--budget", type=int, default=40, help="OpenAlex and Crossref requests this run")
    enrich.add_argument("--rate", type=float, default=1.0, help="Requests per second for OpenAlex and Crossref")
    explorer = sub.add_parser(
        "enrich-explorer",
        help="Fill explorer topics, institutions, countries, funders, and grant ids. Confirmed papers first.",
    )
    explorer.add_argument("--budget", type=int, default=40, help="OpenAlex and Crossref requests this run")
    explorer.add_argument("--rate", type=float, default=1.0, help="Requests per second for OpenAlex and Crossref")
    citations = sub.add_parser(
        "backfill-citations",
        help="Fill missing cited_by_count values in small batches. Not a web request.",
    )
    citations.add_argument("--limit", type=int, default=5_000)
    citations.add_argument("--batch-size", type=int, default=25)
    citations.add_argument("--rate", type=float, default=1.0)
    bucket = sub.add_parser("ensure-bucket")
    bucket.add_argument("--name", default=BUCKET)
    bucket.add_argument("--location", default="us-east1")
    sub.add_parser(
        "refresh-field-counts",
        help="Recount corpus_papers into corpus_field_counts. Not a web request.",
    )
    args = parser.parse_args(argv)
    if args.cmd == "refresh-field-counts":
        return _refresh_field_counts()
    if args.cmd == "ensure-bucket":
        ensure_corpus_bucket(args.name, args.location)
        return 0
    if args.cmd == "reset-checkpoint":
        return _reset(args.source, args.mode)
    if args.cmd == "enrich":
        if args.budget < 1:
            parser.error("--budget must be at least 1")
        if args.rate <= 0:
            parser.error("--rate must be positive")
        return _enrich(args.budget, args.rate)
    if args.cmd == "enrich-explorer":
        if args.budget < 1:
            parser.error("--budget must be at least 1")
        if args.rate <= 0:
            parser.error("--rate must be positive")
        return _enrich_explorer(args.budget, args.rate)
    if args.cmd == "backfill-citations":
        if args.limit < 1:
            parser.error("--limit must be at least 1")
        if args.batch_size < 1:
            parser.error("--batch-size must be at least 1")
        if args.rate <= 0:
            parser.error("--rate must be positive")
        return _backfill_citations(args.limit, args.batch_size, args.rate)
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    return _run(args)


def ensure_corpus_bucket(name: str, location: str) -> str:
    """Create the corpus bucket when it is missing.

    Uniform access, public access prevention, regional. Does not change IAM.
    """
    from google.cloud import storage

    client = storage.Client()
    existing = client.lookup_bucket(name)
    if existing is not None:
        print(f"gs://{name} already exists", flush=True)
        return f"gs://{name}"
    bucket = client.bucket(name)
    bucket.iam_configuration.uniform_bucket_level_access_enabled = True
    bucket.iam_configuration.public_access_prevention = "enforced"
    client.create_bucket(bucket, location=location)
    print(f"created gs://{name} in {location}", flush=True)
    return f"gs://{name}"


def _reset(source: str, mode: str) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        cleared = clear_checkpoint(session, source, mode)
        session.commit()
    if cleared:
        print(f"cleared corpus checkpoint {source}/{mode}", flush=True)
    else:
        print(f"no corpus checkpoint for {source}/{mode}", flush=True)
    return 0


def _refresh_field_counts() -> int:
    """One group of the corpus, outside the web server."""
    from publicpapers.corpus.fieldcounts import refresh_corpus_field_counts

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    factory = make_session_factory(engine)
    with factory() as session:
        total = refresh_corpus_field_counts(session)
        session.commit()
    print(f"corpus field counts studies={total}", flush=True)
    return 0


def _backfill_citations(limit: int, batch_size: int, rate: float) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    http = PoliteClient(settings.contact_email)
    http.set_rate("api.openalex.org", rate)
    try:
        with factory() as session:
            result = backfill_cited_by_count(
                session,
                http,
                limit=limit,
                contact=settings.contact_email,
                batch_size=batch_size,
            )
    finally:
        http.close()
    print(
        "corpus citation backfill "
        f"copied={result['copied']} fetched={result['fetched']} updated={result['updated']}",
        flush=True,
    )
    return 0


def _enrich(budget: int, rate: float) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    http = PoliteClient(settings.contact_email)
    http.set_rate("api.openalex.org", rate)
    http.set_rate("api.crossref.org", rate)
    try:
        with factory() as session:
            enrich_pending(session, http, budget=budget, contact=settings.contact_email)
    finally:
        http.close()
    return 0


def _enrich_explorer(budget: int, rate: float) -> int:
    from publicpapers.explorer.enrich import enrich_explorer
    from publicpapers.storage import build_storage

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    http = PoliteClient(settings.contact_email)
    http.set_rate("api.openalex.org", rate)
    http.set_rate("api.crossref.org", rate)
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        with factory() as session:
            enrich_explorer(
                session,
                http,
                budget=budget,
                contact=settings.contact_email,
                storage=storage,
            )
    finally:
        http.close()
    return 0


def _run(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    storage = corpus_storage(settings)
    http = PoliteClient(settings.contact_email)
    sources = build_sources(
        http,
        list(args.source or []),
        mode="sync" if args.cmd == "sync" else "backfill",
        batch_size=args.batch_size,
        require_checkable=not args.include_sparse,
    )
    mode = "sync" if args.cmd == "sync" else "backfill"
    print(f"corpus {mode} limit={args.limit} contact={settings.contact_email}", flush=True)
    remaining = args.limit
    try:
        with factory() as session:
            if getattr(args, "reset_checkpoint", False):
                for source in sources:
                    cleared = clear_checkpoint(session, source.name, mode)
                    if cleared:
                        print(f"cleared corpus checkpoint {source.name}/{mode}", flush=True)
                    else:
                        print(f"no corpus checkpoint for {source.name}/{mode}", flush=True)
                session.commit()
            for source in sources:
                if mode == "backfill" and remaining <= 0:
                    break
                limit = remaining if mode == "backfill" else args.limit
                result = run_source(
                    session,
                    storage,
                    source,
                    settings=settings,
                    mode=mode,
                    limit=limit,
                    require_checkable=not args.include_sparse,
                    enrich=enrich_with(http, settings.contact_email),
                )
                if mode == "backfill":
                    remaining -= result["stored"]
                print(
                    f"corpus {mode} {result['source']} stored={result['stored']} "
                    f"cumulative={result['cumulative']}",
                    flush=True,
                )
    finally:
        http.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
