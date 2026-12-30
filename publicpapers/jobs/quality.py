"""Admin CLI for contributor quality metrics and farming signals."""

from __future__ import annotations

import argparse
import json

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.quality import farming_signals, quality_report_rows, refresh_contributor_quality
from publicpapers.service import utcnow


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Contributor quality and farming signals")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("refresh", help="Recompute stored agreement and skip rates")
    sub.add_parser("report", help="Print stored quality rows")
    farming = sub.add_parser("farming", help="Print farming signals. Monitoring only.")
    farming.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    try:
        now = utcnow()
        if args.cmd == "refresh":
            written = refresh_contributor_quality(session, settings, now)
            session.commit()
            print(f"refreshed quality rows={written}", flush=True)
            return 0
        if args.cmd == "report":
            refresh_contributor_quality(session, settings, now)
            session.commit()
            for row in quality_report_rows(session):
                print(
                    "login={login} agreement={consensus_agreement_rate} "
                    "items={consensus_items} skip_rate={skip_rate} submissions={submission_count}".format(
                        **row
                    ),
                    flush=True,
                )
            return 0
        if args.cmd == "farming":
            refresh_contributor_quality(session, settings, now)
            session.commit()
            rows = farming_signals(session, settings, now)
            if args.json:
                print(json.dumps({"accounts": rows}, default=str), flush=True)
            else:
                print(f"farming_signals count={len(rows)}", flush=True)
                for row in rows:
                    print(
                        f"login={row['login']} signals={','.join(row['signals'])}",
                        flush=True,
                    )
            return 0
    finally:
        session.close()
    return 1
