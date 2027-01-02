"""Recompute stored submissions with the current check code.

`python -m publicpapers submissions reevaluate --check ratio_ci` is safe to
run more than once. A second run changes nothing when the code is unchanged.
`python -m publicpapers submissions recheck` re-grounds stored submissions
and runs the related maintenance scans. Web startup does not run that pass.
`python -m publicpapers submissions recheck-references --dry-run` counts
stored reference titles cut at 60 characters. `--apply` re-checks them.
`python -m publicpapers submissions recheck-reference-notes --dry-run` lists
confirmed reference flags that would change under the note and false-flag
rules. `--apply` re-evaluates only those items.
`python -m publicpapers submissions recompute-sig-stars --dry-run` finds
sig_stars submissions with non-ASCII asterisk markers or stored legend
thresholds of at least 1, and reports how many server labels would change.
Default is --dry-run, which writes nothing. `--apply` rewrites those stored
server labels in small batches and queues the affected items for consensus
recompute.
`python -m publicpapers submissions truncation-replay --database-url URL`
recomputes confirmed flags at truncation tolerances 0.005, 0.01, and 0.02.
It streams in batches and writes nothing.
`python -m publicpapers submissions withdraw-replay --database-url URL`
estimates how many confirmations or flags would change for operator voids
and recent self-reported withdrawal requests. It streams and writes nothing.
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
    references = sub.add_parser(
        "recheck-references",
        help=(
            "Re-check stored references with the OpenAlex reference checker. "
            "Default is --dry-run, which writes nothing. Do not run the apply "
            "path until an operator asks for it."
        ),
    )
    references.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print counts, including titles cut at 60 characters, and write nothing.",
    )
    references.add_argument(
        "--apply",
        action="store_true",
        help="Re-check stored reference submissions and rewrite outcomes.",
    )
    references.add_argument(
        "--item-id",
        action="append",
        default=[],
        help="Limit the recheck to these item ids or unique prefixes. Repeatable.",
    )
    notes = sub.add_parser(
        "recheck-reference-notes",
        help=(
            "List confirmed reference flags that would change under the note "
            "and false-flag rules. Default is --dry-run, which writes nothing. "
            "Do not run the apply path until an operator asks for it."
        ),
    )
    notes.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print confirmed reference flags that would change, and write nothing.",
    )
    notes.add_argument(
        "--apply",
        action="store_true",
        help="Re-evaluate only the confirmed reference flags that would change.",
    )
    notes.add_argument(
        "--item-id",
        action="append",
        default=[],
        help="Limit the recheck to these item ids or unique prefixes. Repeatable.",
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
    stars = sub.add_parser(
        "recompute-sig-stars",
        help=(
            "Find sig_stars submissions with non-ASCII asterisk markers or "
            "stored legend thresholds of at least 1, and recompute their "
            "server labels. Default is --dry-run."
        ),
    )
    stars.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print label changes and confirmed flags, and write nothing.",
    )
    stars.add_argument(
        "--apply",
        action="store_true",
        help="Rewrite stored server labels and queue affected items for consensus.",
    )
    stars.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="sig_stars submissions per scan or apply batch (default 50).",
    )
    stars.add_argument(
        "--sleep",
        type=float,
        default=0.2,
        help="Seconds to pause between committed batches (default 0.2).",
    )
    replay = sub.add_parser(
        "truncation-replay",
        help=(
            "Recompute confirmed inconsistent items at truncation tolerances "
            "0.005, 0.01, and 0.02. Read-only: writes nothing."
        ),
    )
    replay.add_argument(
        "--database-url",
        default="",
        help="Database URL. Defaults to PUBLICPAPERS_DATABASE_URL.",
    )
    replay.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Confirmed items per scan batch (default 50).",
    )
    withdraw_replay = sub.add_parser(
        "withdraw-replay",
        help=(
            "Estimate confirmation and flag changes for operator voids and "
            "recent self-reported withdrawal requests. Read-only: writes nothing."
        ),
    )
    withdraw_replay.add_argument(
        "--database-url",
        default="",
        help="Database URL. Defaults to PUBLICPAPERS_DATABASE_URL.",
    )
    withdraw_replay.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Rows per scan batch (default 50).",
    )
    withdraw_replay.add_argument(
        "--days",
        type=int,
        default=30,
        help="How far back to scan reports for withdrawal requests (default 30).",
    )
    args = parser.parse_args(argv)
    if args.cmd == "recompute-sig-stars":
        return recompute_sig_stars(
            dry_run=not bool(args.apply),
            batch_size=int(args.batch_size),
            sleep_seconds=float(args.sleep),
        )
    if args.cmd == "truncation-replay":
        return truncation_replay_command(
            database_url=str(args.database_url or ""),
            batch_size=int(args.batch_size),
        )
    if args.cmd == "withdraw-replay":
        return withdraw_replay_command(
            database_url=str(args.database_url or ""),
            batch_size=int(args.batch_size),
            recent_days=int(args.days),
        )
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
        if args.cmd == "recheck-references":
            from publicpapers.reference_check import SessionReferenceCheckCache
            from publicpapers.reference_recheck import recheck_references
            from publicpapers.resolver import CrossrefResolver, load_retraction_dois

            dry_run = not bool(args.apply)
            resolver = CrossrefResolver(
                settings.contact_email,
                load_retraction_dois(settings.retraction_watch_csv),
            )
            resolver.check_cache = SessionReferenceCheckCache(make_session_factory(engine))
            result = recheck_references(
                session,
                storage,
                settings,
                resolver,
                dry_run=dry_run,
                item_ids=list(args.item_id or []),
            )
            if not dry_run:
                session.commit()
            mode = "dry-run" if dry_run else "wrote"
            print(
                f"recheck-references {mode} "
                f"reference_items={result['reference_items']} "
                f"reference_submissions={result['reference_submissions']} "
                f"titles_cut_at_60={result['titles_cut_at_60']} "
                f"items_with_title_cut_at_60={result['items_with_title_cut_at_60']} "
                f"checked={result['checked']} changed={result['changed']}"
                + (f" item_ids={','.join(args.item_id)}" if args.item_id else ""),
                flush=True,
            )
            if dry_run:
                print(
                    "Apply later with: python -m publicpapers submissions recheck-references --apply",
                    flush=True,
                )
            return 0
        if args.cmd == "recheck-reference-notes":
            from publicpapers.reference_check import SessionReferenceCheckCache
            from publicpapers.reference_note_recheck import recheck_reference_notes
            from publicpapers.resolver import CrossrefResolver, load_retraction_dois

            dry_run = not bool(args.apply)
            resolver = CrossrefResolver(
                settings.contact_email,
                load_retraction_dois(settings.retraction_watch_csv),
            )
            resolver.check_cache = SessionReferenceCheckCache(make_session_factory(engine))
            result = recheck_reference_notes(
                session,
                storage,
                settings,
                resolver,
                dry_run=dry_run,
                item_ids=list(args.item_id or []),
            )
            if not dry_run:
                session.commit()
            mode = "dry-run" if dry_run else "wrote"
            print(
                f"recheck-reference-notes {mode} "
                f"confirmed_reference_flags={result['confirmed_reference_flags']} "
                f"would_change={result['would_change']} "
                f"checked={result['checked']} changed={result['changed']}"
                + (f" item_ids={','.join(args.item_id)}" if args.item_id else ""),
                flush=True,
            )
            for row in result["changes"]:
                print(
                    f"change item={row['item_id']} from={row['from']} to={row['to']}",
                    flush=True,
                )
            if dry_run:
                print("dry-run wrote nothing", flush=True)
                print(
                    "Apply later with: python -m publicpapers submissions recheck-reference-notes --apply",
                    flush=True,
                )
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
                amend_submission_label(session, storage, row, args.label, source="admin", settings=settings)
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


def withdraw_replay_command(
    *,
    database_url: str = "",
    batch_size: int = 50,
    recent_days: int = 30,
) -> int:
    """Read-only withdrawal replay. Does not create tables or write rows."""
    from publicpapers.withdraw_replay import format_withdraw_replay, replay_withdrawals

    settings = get_settings()
    url = (database_url or "").strip() or settings.database_url
    if batch_size < 1:
        print("--batch-size must be at least 1", flush=True)
        return 2
    if recent_days < 1:
        print("--days must be at least 1", flush=True)
        return 2
    engine = make_engine(url)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        result = replay_withdrawals(
            session,
            storage,
            settings,
            batch_size=batch_size,
            recent_days=recent_days,
        )
        session.rollback()
    finally:
        session.close()
        engine.dispose()
    print(format_withdraw_replay(result), end="", flush=True)
    print("withdraw-replay wrote nothing", flush=True)
    return 0


def truncation_replay_command(*, database_url: str = "", batch_size: int = 50) -> int:
    """Read-only truncation replay. Does not create tables or write rows."""
    from publicpapers.truncation_replay import format_replay_report, replay_truncation

    settings = get_settings()
    url = (database_url or "").strip() or settings.database_url
    if batch_size < 1:
        print("--batch-size must be at least 1", flush=True)
        return 2
    engine = make_engine(url)
    session = make_session_factory(engine)()
    try:
        result = replay_truncation(session, batch_size=batch_size)
        session.rollback()
    finally:
        session.close()
        engine.dispose()
    print(format_replay_report(result), end="", flush=True)
    print("truncation-replay wrote nothing", flush=True)
    return 0


def recompute_sig_stars(
    *,
    dry_run: bool = True,
    batch_size: int = 50,
    sleep_seconds: float = 0.2,
) -> int:
    """Report or rewrite sig_stars labels after marker and legend repairs."""
    from publicpapers.sig_stars_recompute import apply_sig_stars_recompute, preview_sig_stars_recompute

    settings = get_settings()
    engine = make_engine(settings.database_url)
    session = make_session_factory(engine)()
    try:
        if dry_run:
            if engine.dialect.name == "postgresql":
                from sqlalchemy import text

                session.execute(text("SET TRANSACTION READ ONLY"))
            if batch_size < 1:
                print("--batch-size must be at least 1", flush=True)
                return 2
            result = preview_sig_stars_recompute(session, batch_size=batch_size)
            session.rollback()
        else:
            if batch_size < 1:
                print("--batch-size must be at least 1", flush=True)
                return 2

            def progress(batches, done, total, changed):
                print(
                    f"recompute-sig-stars batch={batches} submissions={done}/{total} changed={changed}",
                    flush=True,
                )

            result = apply_sig_stars_recompute(
                session,
                batch_size=batch_size,
                sleep_seconds=sleep_seconds,
                progress=progress,
            )
    finally:
        session.close()
    mode = "dry-run" if dry_run else "wrote"
    extra = "" if dry_run else (
        f" rewritten={result.get('rewritten', 0)}"
        f" queued_items={result.get('queued_items', 0)}"
        f" batches={result.get('batches', 0)}"
    )
    print(
        f"recompute-sig-stars {mode} "
        f"matched={result['matched']} "
        f"changed={result['changed']} "
        f"skipped={result['skipped']} "
        f"affected_items={result['affected_items']} "
        f"confirmed_flag_items={len(result['confirmed_flag_items'])}"
        f"{extra}",
        flush=True,
    )
    for row in result["changes"]:
        print(
            f"changed submission={row['submission_id']} item={row['item_id']} "
            f"from={row['from']} to={row['to']}",
            flush=True,
        )
    if result["confirmed_flag_items"]:
        print("affected items currently confirmed as a flag:", flush=True)
        for row in result["confirmed_flag_items"]:
            print(f"confirmed_flag item={row['item_id']} label={row['label']}", flush=True)
    else:
        print("no affected item is currently confirmed as a flag", flush=True)
    if dry_run:
        print("dry-run wrote nothing", flush=True)
        print(
            "Apply later with: python -m publicpapers submissions recompute-sig-stars --apply",
            flush=True,
        )
    return 0
