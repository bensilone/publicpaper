"""Refresh the stored assignment frontier. Assignment does not call this."""

from __future__ import annotations

import argparse
import json

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.frontier import refresh_assignment_frontier_safe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh the assignment frontier table")
    parser.parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    factory = make_session_factory(engine)
    with factory() as session:
        result = refresh_assignment_frontier_safe(session, settings)
        if result is None:
            print(json.dumps({"ok": False}))
            return 1
        session.commit()
    print(json.dumps({"ok": True, **{key: result[key] for key in ("papers", "in_progress_count", "generation")}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
