"""Item maintenance. `repair-encoding` is safe to run more than once."""

from __future__ import annotations

import argparse

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.service import repair_item_texts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain stored items")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("repair-encoding")
    args = parser.parse_args(argv)
    if args.cmd == "repair-encoding":
        return repair_encoding()
    parser.error(f"unknown command {args.cmd}")
    return 2


def repair_encoding() -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    try:
        changed = repair_item_texts(session)
        session.commit()
    finally:
        session.close()
    print(f"repaired {len(changed)} items", flush=True)
    for item_id in changed:
        print(f"repaired item {item_id}", flush=True)
    return 0
