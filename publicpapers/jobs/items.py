"""Item maintenance. `repair-encoding` is safe to run more than once."""

from __future__ import annotations

import argparse

from sqlalchemy import select

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.models import Item
from publicpapers.textrepair import repair_latin1_utf8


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
    changed = 0
    try:
        rows = session.scalars(select(Item).where(Item.is_hidden_test.is_(False)))
        for item in rows:
            fixed = repair_latin1_utf8(item.text or "")
            if fixed is None:
                continue
            item.text = fixed
            changed += 1
        session.commit()
    finally:
        session.close()
    print(f"repaired {changed} items", flush=True)
    return 0
