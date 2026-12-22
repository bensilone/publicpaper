"""Recompute stored submissions with the current check code.

`python -m publicpapers submissions reevaluate --check ratio_ci` is safe to
run more than once. A second run changes nothing when the code is unchanged.
`python -m publicpapers submissions recheck` re-grounds stored submissions
and runs the related maintenance scans. Web startup does not run that pass.
"""

from __future__ import annotations

import argparse

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.models import Submission
from publicpapers.service import (
    ApiError,
    amend_submission_label,
    recheck_stored_submissions,
    reevaluate_submissions,
    resolve_by_prefix,
    restore_voided_submissions,
    void_submission,
)
from publicpapers.storage import build_storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute or void stored submissions")
    sub = parser.add_subparsers(dest="cmd", required=True)
    command = sub.add_parser("reevaluate")
    command.add_argument("--check", default="all", help="ratio_ci, or all")
    sub.add_parser(
        "recheck",
        help="Re-ground stored submissions and run related maintenance. Safe to repeat.",
    )
    void = sub.add_parser("void")
    void.add_argument("submission_id")
    void.add_argument("--reason", required=True)
    amend = sub.add_parser("amend")
    amend.add_argument("submission_id")
    amend.add_argument("--label", required=True)
    restore = sub.add_parser("restore")
    restore.add_argument(
        "submission_id",
        nargs="?",
        help="Full id or unique prefix. Omit to restore every void that now grounds.",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        if args.cmd == "reevaluate":
            changed = reevaluate_submissions(session, storage, settings, check=args.check)
            session.commit()
            print(f"changed {changed} outcomes", flush=True)
            return 0
        if args.cmd == "recheck":
            result = recheck_stored_submissions(session, storage, settings)
            session.commit()
            print(
                "rechecked "
                f"voided={result['voided']} restored={result['restored']} "
                f"released_leases={result['voided_released_leases']} "
                f"reopened={result['reopened']} "
                f"retired_references={result['retired_references']} "
                f"repaired_items={result['repaired_items']} "
                f"repaired_authors={result['repaired_authors']} "
                f"backfilled_void_reasons={result['backfilled_void_reasons']}",
                flush=True,
            )
            return 0
        if args.cmd == "void":
            try:
                full_id = void_submission(session, storage, settings, args.submission_id, args.reason)
            except ApiError as exc:
                print(exc.message, flush=True)
                return 1
            session.commit()
            print(f"voided {full_id}", flush=True)
            return 0
        if args.cmd == "amend":
            try:
                row = resolve_by_prefix(session, Submission, args.submission_id, "submission")
                amend_submission_label(session, storage, row, args.label, source="admin")
            except ApiError as exc:
                print(exc.message, flush=True)
                return 1
            session.commit()
            print(f"amended {row.id} label={args.label} server={row.server_label}", flush=True)
            return 0
        if args.cmd == "restore":
            only_id = None
            if args.submission_id:
                try:
                    row = resolve_by_prefix(session, Submission, args.submission_id, "submission")
                except ApiError as exc:
                    print(exc.message, flush=True)
                    return 1
                if row.voided_at is None:
                    print(f"submission {row.id} is not voided", flush=True)
                    return 0
                only_id = row.id
            changed = restore_voided_submissions(session, storage, settings, only_id=only_id)
            session.commit()
            if only_id:
                row = session.get(Submission, only_id)
                if row is None or row.voided_at is not None:
                    reason = "" if row is None else (row.void_reason or "")
                    print(f"left void {only_id} reason={reason}", flush=True)
                    return 1
                print(f"restored {only_id}", flush=True)
                return 0
            print(f"restored {changed} submissions", flush=True)
            return 0
    finally:
        session.close()
    parser.error(f"unknown command {args.cmd}")
    return 2
