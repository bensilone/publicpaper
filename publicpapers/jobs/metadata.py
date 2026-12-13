"""Operator commands for metadata suggestions."""

from __future__ import annotations

import argparse

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.suggestions import withdraw_suggestion


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Metadata suggestion maintenance")
    sub = parser.add_subparsers(dest="cmd", required=True)
    withdraw = sub.add_parser("withdraw")
    withdraw.add_argument("suggestion_id")
    withdraw.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    if args.cmd != "withdraw":
        parser.error(f"unknown command {args.cmd}")
    return withdraw_by_admin(args.suggestion_id, args.reason)


def withdraw_by_admin(suggestion_id: str, reason: str) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    try:
        body = withdraw_suggestion(
            session,
            None,
            "",
            suggestion_id,
            reason=reason,
            admin=True,
        )
        session.commit()
    finally:
        session.close()
    print(f"withdrew {body['suggestion_id']}", flush=True)
    return 0
