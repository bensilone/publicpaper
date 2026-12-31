"""Operator commands for contributor accounts."""

from __future__ import annotations

import argparse

from sqlalchemy import text

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.merge import format_merge_plan, merge_contributors
from publicpapers.service import ApiError
from publicpapers.storage import build_storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Contributor account maintenance")
    sub = parser.add_subparsers(dest="cmd", required=True)
    merge = sub.add_parser("merge", help="Merge one contributor into another")
    merge.add_argument("--from", dest="source_id", required=True)
    merge.add_argument("--into", dest="target_id", required=True)
    merge.add_argument("--dry-run", action="store_true")
    sub.add_parser(
        "refresh-agreement",
        help="Recompute agreement statistics for every contributor using the current rules",
    )
    args = parser.parse_args(argv)
    if args.cmd == "refresh-agreement":
        return refresh_agreement()
    if args.cmd != "merge":
        parser.error(f"unknown command {args.cmd}")
    return merge_by_admin(args.source_id, args.target_id, dry_run=args.dry_run)


def merge_by_admin(source_id: str, target_id: str, *, dry_run: bool) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    if not dry_run:
        init_db(engine)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        if dry_run:
            _begin_read_only(session)
        plan = merge_contributors(
            session,
            storage,
            settings,
            source_id=source_id,
            target_id=target_id,
            dry_run=dry_run,
            actor_id="cli",
        )
        if dry_run:
            session.rollback()
        else:
            session.commit()
    except ApiError as exc:
        session.rollback()
        print(f"{exc.code}: {exc.message}", flush=True)
        return 1
    finally:
        session.close()
    print(format_merge_plan(plan), end="", flush=True)
    return 0


def _begin_read_only(session) -> None:
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        session.execute(text("SET TRANSACTION READ ONLY"))
        return
    session.execute(text("PRAGMA query_only = ON"))


def refresh_agreement() -> int:
    """Idempotently recompute all agreement statistics without recomputing confirmations."""
    from publicpapers.quality import refresh_all_agreement
    from publicpapers.service import utcnow

    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        init_db(engine, corpus_indexes=False)
        with make_session_factory(engine)() as session:
            written = refresh_all_agreement(session, settings, utcnow())
        print(f"agreement refreshed contributors={written}", flush=True)
        return 0
    finally:
        engine.dispose()
