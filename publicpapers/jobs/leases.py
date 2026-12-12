"""Lease maintenance. reopen-item lets one item be submitted again."""

from __future__ import annotations

import argparse

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.service import ApiError, reopen_for_resubmission
from publicpapers.storage import build_storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain leases")
    sub = parser.add_subparsers(dest="cmd", required=True)
    command = sub.add_parser("reopen-item")
    command.add_argument("ident", help="A submission id, a lease id, or an item id. A unique prefix is enough.")
    command.add_argument(
        "--for-original",
        action="store_true",
        help="Open a lease the original submitter receives on their next assignment.",
    )
    args = parser.parse_args(argv)
    if args.cmd != "reopen-item":
        parser.error(f"unknown command {args.cmd}")
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        try:
            result = reopen_for_resubmission(
                session,
                storage,
                settings,
                args.ident,
                for_original=args.for_original,
            )
        except ApiError as exc:
            print(exc.message, flush=True)
            return 1
        session.commit()
    finally:
        session.close()
    pool = "yes" if result["in_pool"] else f"no ({result['block']})"
    print(f"reopened item {result['item_id']} in_pool={pool}", flush=True)
    if result["submission_id"]:
        print(f"voided submission {result['submission_id']}", flush=True)
    if result["lease_id"]:
        print(f"lease {result['lease_id']} for the original account", flush=True)
    return 0
