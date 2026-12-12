"""Recompute stored submissions with the current check code.

`python -m publicpapers submissions reevaluate --check ratio_ci` is safe to
run more than once. A second run changes nothing when the code is unchanged.
"""

from __future__ import annotations

import argparse

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.service import reevaluate_submissions
from publicpapers.storage import build_storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute stored submissions")
    sub = parser.add_subparsers(dest="cmd", required=True)
    command = sub.add_parser("reevaluate")
    command.add_argument("--check", default="all", help="ratio_ci, or all")
    args = parser.parse_args(argv)
    if args.cmd != "reevaluate":
        parser.error(f"unknown command {args.cmd}")
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        changed = reevaluate_submissions(session, storage, settings, check=args.check)
        session.commit()
    finally:
        session.close()
    print(f"changed {changed} outcomes", flush=True)
    return 0
