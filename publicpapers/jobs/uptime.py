"""Hourly research-site uptime check. `python -m publicpapers uptime check`."""

from __future__ import annotations

import argparse
import json
import logging

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.uptime.check import run_check_round
from publicpapers.uptime.suggest import list_suggestions

log = logging.getLogger("publicpapers.uptime")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check research site uptime")
    parser.add_argument("action", nargs="?", default="check", choices=("check", "suggestions"))
    parser.add_argument(
        "--status",
        default="pending",
        choices=("pending", "added", "rejected", "all"),
        help="Suggestion status to list. Default: pending.",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    factory = make_session_factory(engine)
    with factory() as session:
        if args.action == "suggestions":
            status = None if args.status == "all" else args.status
            rows = list_suggestions(session, status=status)
            print(json.dumps({"suggestions": rows, "count": len(rows)}, sort_keys=True), flush=True)
            return 0
        result = run_check_round(session)
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0
