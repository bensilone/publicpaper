"""Operator commands for API keys."""

from __future__ import annotations

import argparse
import json

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.service import ApiError, rotate_api_token_by_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="API key maintenance")
    sub = parser.add_subparsers(dest="cmd", required=True)
    rotate = sub.add_parser("rotate", help="Issue a new key and revoke the named key")
    rotate.add_argument("--token-id", required=True)
    args = parser.parse_args(argv)
    if args.cmd != "rotate":
        parser.error(f"unknown command {args.cmd}")
    return rotate_by_admin(args.token_id)


def rotate_by_admin(token_id: str) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    try:
        payload = rotate_api_token_by_id(
            session, token_id, ttl_days=settings.token_ttl_days
        )
        session.commit()
    except ApiError as exc:
        session.rollback()
        print(f"{exc.code}: {exc.message}", flush=True)
        return 1
    finally:
        session.close()
    print(json.dumps(payload), flush=True)
    return 0
