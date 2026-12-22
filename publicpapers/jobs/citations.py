"""Operator commands for 2-hop citation webs.

`expand` walks OpenAlex. `queue` boosts corpus citing papers for assignment.
The web process does not run these on startup.
"""

from __future__ import annotations

import argparse
import json

from publicpapers.citations import expand_citation_web, expand_confirmed_seeds, find_expansion, queue_citing_papers
from publicpapers.config import get_settings
from publicpapers.corpus.http import PoliteClient
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.service import ApiError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Expand and queue 2-hop citation webs")
    sub = parser.add_subparsers(dest="cmd", required=True)

    expand = sub.add_parser("expand", help="Expand a 2-hop citation web from a seed paper")
    expand.add_argument("--paper-id", default="")
    expand.add_argument("--pmcid", default="")
    expand.add_argument("--doi", default="")
    expand.add_argument("--hops", type=int, default=2)
    expand.add_argument("--queue", action="store_true", help="Boost corpus citing papers for assignment")
    expand.add_argument(
        "--showcase",
        action="store_true",
        help="Mark the web as a preliminary showcase. Unconfirmed checks stay unconfirmed.",
    )
    expand.add_argument(
        "--preliminary",
        action="store_true",
        help="Allow queueing from a seed that has unconfirmed inconsistent checks.",
    )

    queue = sub.add_parser("queue", help="Queue citing papers already stored for a seed")
    queue.add_argument("--paper-id", default="")
    queue.add_argument("--pmcid", default="")
    queue.add_argument("--doi", default="")
    queue.add_argument("--preliminary", action="store_true")

    confirmed = sub.add_parser(
        "expand-confirmed",
        help="Expand confirmed inconsistent papers that do not yet have a citation web",
    )
    confirmed.add_argument("--limit", type=int, default=2)

    args = parser.parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    session = make_session_factory(engine)()
    http = PoliteClient(settings.contact_email, pace=True)
    try:
        if args.cmd == "expand":
            if not (args.paper_id or args.pmcid or args.doi):
                parser.error("expand needs --paper-id, --pmcid, or --doi")
            result = expand_citation_web(
                session,
                http,
                contact=settings.contact_email,
                paper_id=args.paper_id or None,
                pmcid=args.pmcid or None,
                doi=args.doi or None,
                hops=args.hops,
                queue=bool(args.queue or args.showcase),
                showcase=bool(args.showcase),
                preliminary=bool(args.preliminary or args.showcase),
            )
            session.commit()
            print(
                json.dumps(
                    {
                        "seed": result["seed"]["title"],
                        "doi": result["seed"].get("doi"),
                        "pmcid": result["seed"].get("pmcid"),
                        "paper_id": result["seed"].get("paper_id"),
                        "hop1": result["summary"]["hop1_count"],
                        "hop2": result["summary"]["hop2_count"],
                        "queued": result.get("queued", 0),
                        "requests": result.get("request_count", 0),
                        "showcase": result["expansion"]["showcase"],
                    }
                ),
                flush=True,
            )
            return 0
        if args.cmd == "queue":
            expansion = find_expansion(
                session,
                paper_id=args.paper_id or None,
                pmcid=args.pmcid or None,
                doi=args.doi or None,
            )
            if expansion is None:
                raise SystemExit("no citation web stored for that seed")
            reason = "preliminary" if args.preliminary or expansion.showcase else "confirmed"
            queued = queue_citing_papers(session, expansion, reason=reason)
            session.commit()
            print(json.dumps(queued), flush=True)
            return 0
        if args.cmd == "expand-confirmed":
            result = expand_confirmed_seeds(
                session,
                http,
                contact=settings.contact_email,
                limit=max(1, args.limit),
            )
            session.commit()
            print(json.dumps(result), flush=True)
            return 0
        parser.error(f"unknown command {args.cmd}")
        return 2
    except ApiError as exc:
        session.rollback()
        raise SystemExit(exc.message) from exc
    finally:
        session.close()
        http.close()
        engine.dispose()
