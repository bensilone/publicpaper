"""Item maintenance. `repair-encoding` is safe to run more than once.

`pvalue-flags` lists confirmed p-value mismatches. `--reopen --dry-run`
prints the same list and writes nothing. `--reopen` voids those items'
live submissions so they can be checked again. A DOI, PMCID, paper id,
or item id is required to reopen.

`restore-etal --dry-run` reports reference items and metadata-mismatch
results affected by a dropped et-al marker. `restore-etal` writes those
corrections. A second run changes nothing.

`normalize-fingerprints --dry-run` reports fingerprint rewrites after
not_applicable and statistical test-name normalization, and lists every
currently confirmed item that would lose confirmation. The apply path
writes those fingerprints and recomputes consensus in small batches.

`repair-incomplete` defaults to a dry run. It rebuilds untouched incomplete
items from the stored source, or retires ones that cannot be rebuilt.
`--apply` writes those changes in small batches. Items that already have
submissions are left unchanged.
"""

from __future__ import annotations

import argparse

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.etal_restore import restore_dropped_etal, restore_dropped_etal_batched
from publicpapers.fingerprint_recompute import (
    apply_fingerprint_normalization_batched,
    preview_fingerprint_normalization,
)
from publicpapers.pvalue_reopen import confirmed_pvalue_flags, reopen_confirmed_pvalue_flags
from publicpapers.service import ApiError, repair_item_texts
from publicpapers.storage import build_storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain stored items")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("repair-encoding")
    restore = sub.add_parser(
        "restore-etal",
        help="Restore dropped et-al markers and re-check affected reference mismatches.",
    )
    restore.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the counts that would change and write nothing.",
    )
    restore.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Papers per committed batch when writing corrections (default 50).",
    )
    restore.add_argument(
        "--sleep",
        type=float,
        default=1.0,
        help="Seconds to pause between committed batches (default 1).",
    )
    fingerprints = sub.add_parser(
        "normalize-fingerprints",
        help="Rewrite fingerprints after not_applicable and test-name normalization.",
    )
    fingerprints.add_argument(
        "--dry-run",
        action="store_true",
        help="Print confirmation changes, including items that would lose confirmation, and write nothing.",
    )
    fingerprints.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Items per committed batch when writing corrections (default 50).",
    )
    fingerprints.add_argument(
        "--sleep",
        type=float,
        default=1.0,
        help="Seconds to pause between committed batches (default 1).",
    )
    flags = sub.add_parser(
        "pvalue-flags",
        help="List confirmed p-value flags, or reopen them for another review.",
    )
    flags.add_argument("--doi", default="", help="Limit to one DOI.")
    flags.add_argument("--pmcid", default="", help="Limit to one PMCID.")
    flags.add_argument("--paper-id", default="", help="Limit to one paper id.")
    flags.add_argument(
        "--item-id",
        action="append",
        default=[],
        help="Limit to one item id. Repeat for several items.",
    )
    flags.add_argument(
        "--reopen",
        action="store_true",
        help="Void live submissions on the matched confirmed p-value flags.",
    )
    flags.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the items that would be reopened and write nothing.",
    )
    incomplete = sub.add_parser(
        "repair-incomplete",
        help="Rebuild or retire stored items whose text is incomplete. Dry-run by default.",
    )
    incomplete.add_argument(
        "--apply",
        action="store_true",
        help="Write rebuilds and retirements. Without this flag the command writes nothing.",
    )
    incomplete.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the counts that would change and write nothing. This is the default.",
    )
    incomplete.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Items per committed batch when writing corrections (default 50).",
    )
    incomplete.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Scan at most this many items. 0 means no limit.",
    )
    args = parser.parse_args(argv)
    if args.cmd == "repair-encoding":
        return repair_encoding()
    if args.cmd == "restore-etal":
        return restore_etal(
            dry_run=bool(args.dry_run),
            batch_size=int(args.batch_size),
            sleep_seconds=float(args.sleep),
        )
    if args.cmd == "normalize-fingerprints":
        return normalize_fingerprints(
            dry_run=bool(args.dry_run),
            batch_size=int(args.batch_size),
            sleep_seconds=float(args.sleep),
        )
    if args.cmd == "pvalue-flags":
        return pvalue_flags(args)
    if args.cmd == "repair-incomplete":
        return repair_incomplete(
            apply=bool(args.apply) and not bool(args.dry_run),
            batch_size=int(args.batch_size),
            limit=int(args.limit) or None,
        )
    parser.error(f"unknown command {args.cmd}")
    return 2


def repair_incomplete(*, apply: bool, batch_size: int = 50, limit: int | None = None) -> int:
    from publicpapers.incomplete_repair import repair_incomplete_items

    settings = get_settings()
    engine = make_engine(settings.database_url)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    dry_run = not apply
    try:
        if dry_run and engine.dialect.name == "postgresql":
            from sqlalchemy import text

            session.execute(text("SET TRANSACTION READ ONLY"))
        result = repair_incomplete_items(
            session,
            storage,
            dry_run=dry_run,
            batch_size=batch_size,
            limit=limit,
        )
        if dry_run:
            session.rollback()
    finally:
        session.close()
    mode = "dry-run" if dry_run else "wrote"
    reasons = ",".join(f"{key}={value}" for key, value in sorted(result.reasons.items())) or "-"
    print(
        f"repair-incomplete {mode} scanned={result.scanned} incomplete={result.incomplete} "
        f"rebuilt={result.rebuilt} retired={result.retired} "
        f"skipped_submitted={result.skipped_submitted} "
        f"skipped_unmatched={result.skipped_unmatched} "
        f"leases_released={result.leases_released} "
        f"papers_recomputed={result.papers_recomputed} reasons={reasons}",
        flush=True,
    )
    for preview in result.rebuilds:
        print(f"repair-incomplete rebuild item={preview.item_id} kind={preview.kind}", flush=True)
        print(f"  old: {preview.old_text}", flush=True)
        print(f"  new: {preview.new_text}", flush=True)
    return 0


def restore_etal(*, dry_run: bool, batch_size: int = 50, sleep_seconds: float = 1.0) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    # No init_db here: startup schema checks and backfills can write.
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        if dry_run:
            if engine.dialect.name == "postgresql":
                from sqlalchemy import text

                # The database itself refuses any write in this transaction.
                session.execute(text("SET TRANSACTION READ ONLY"))
                session.execute(text("SET LOCAL statement_timeout = '120s'"))
            result = restore_dropped_etal(session, storage, settings, dry_run=True)
            session.rollback()
        else:
            if batch_size < 1:
                print("--batch-size must be at least 1", flush=True)
                return 2

            def progress(batches, done, total, counts):
                print(
                    f"restore-etal batch={batches} papers={done}/{total} "
                    f"items_updated={counts.items_updated} "
                    f"submissions_corrected={counts.submissions_corrected} "
                    f"items_recomputed={counts.items_recomputed}",
                    flush=True,
                )

            result = restore_dropped_etal_batched(
                session,
                storage,
                settings,
                batch_size=batch_size,
                sleep_seconds=sleep_seconds,
                progress=progress,
            )
    finally:
        session.close()
    mode = "dry-run" if dry_run else "wrote"
    extra = "" if dry_run else (
        f" items_recomputed={result['items_recomputed']} batches={result['batches']}"
    )
    print(
        f"restore-etal {mode} "
        f"papers_scanned={result['papers_scanned']} "
        f"papers_without_snapshot={result['papers_without_snapshot']} "
        f"items_updated={result['items_updated']} "
        f"submissions_corrected={result['submissions_corrected']} "
        f"skipped_unpaired={result['skipped_unpaired']}"
        f"{extra}",
        flush=True,
    )
    return 0


def normalize_fingerprints(*, dry_run: bool, batch_size: int = 50, sleep_seconds: float = 1.0) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    # No init_db here: startup schema checks and backfills can write.
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        if dry_run:
            if engine.dialect.name == "postgresql":
                from sqlalchemy import text

                # The database itself refuses any write in this transaction.
                session.execute(text("SET TRANSACTION READ ONLY"))
                session.execute(text("SET LOCAL statement_timeout = '600s'"))
            result = preview_fingerprint_normalization(session, storage, settings)
            session.rollback()
        else:
            if batch_size < 1:
                print("--batch-size must be at least 1", flush=True)
                return 2

            def progress(batches, done, total, counts):
                print(
                    f"normalize-fingerprints batch={batches} items={done}/{total} "
                    f"submissions_rewritten={counts.submissions_rewritten} "
                    f"items_recomputed={counts.items_recomputed} "
                    f"lost_confirmation={counts.items_unconfirmed}",
                    flush=True,
                )

            result = apply_fingerprint_normalization_batched(
                session,
                storage,
                settings,
                batch_size=batch_size,
                sleep_seconds=sleep_seconds,
                progress=progress,
            )
    finally:
        session.close()
    mode = "dry-run" if dry_run else "wrote"
    extra = "" if dry_run else f" batches={result['batches']}"
    print(
        f"normalize-fingerprints {mode} "
        f"submissions_rewritten={result['submissions_rewritten']} "
        f"items_recomputed={result['items_recomputed']} "
        f"items_confirmed={result['items_confirmed']} "
        f"items_unconfirmed={result['items_unconfirmed']}"
        f"{extra}",
        flush=True,
    )
    for item_id in result["lost_confirmation_ids"]:
        print(f"would lose confirmation item={item_id}" if dry_run else f"lost confirmation item={item_id}", flush=True)
    return 0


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


def _print_flag(row: dict) -> None:
    quote = " ".join(str(row.get("quote") or "").split())
    if len(quote) > 120:
        quote = quote[:117] + "..."
    print(
        " ".join(
            [
                f"item={row['item_id']}",
                f"paper={row['paper_id']}",
                f"pmcid={row.get('pmcid') or '-'}",
                f"doi={row.get('doi') or '-'}",
                f"label={row.get('confirmed_label') or '-'}",
                f"p_reported={row.get('p_reported') if row.get('p_reported') is not None else '-'}",
                f"p_recomputed={row.get('p_recomputed') if row.get('p_recomputed') is not None else '-'}",
                f"quote={quote}",
            ]
        ),
        flush=True,
    )


def pvalue_flags(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        try:
            if args.reopen:
                result = reopen_confirmed_pvalue_flags(
                    session,
                    storage,
                    settings,
                    doi=args.doi or None,
                    pmcid=args.pmcid or None,
                    paper_id=args.paper_id or None,
                    item_ids=args.item_id,
                    dry_run=args.dry_run,
                )
            else:
                if args.dry_run:
                    print("--dry-run applies to --reopen. Listing writes nothing.", flush=True)
                rows = confirmed_pvalue_flags(
                    session,
                    doi=args.doi or None,
                    pmcid=args.pmcid or None,
                    paper_id=args.paper_id or None,
                    item_ids=args.item_id,
                    require_selector=False,
                )
                result = {"dry_run": True, "reopened": 0, "items": rows}
        except ApiError as exc:
            print(exc.message, flush=True)
            return 1
        if args.reopen and not args.dry_run:
            session.commit()
        else:
            session.rollback()
    finally:
        session.close()
    action = "would reopen" if args.reopen and args.dry_run else ("reopened" if args.reopen else "listed")
    print(f"{action} {len(result['items'])} confirmed p-value flags", flush=True)
    for row in result["items"]:
        _print_flag(row)
        if args.reopen and not args.dry_run:
            pool = "yes" if row.get("in_pool") else f"no ({row.get('block')})"
            print(
                f"  voided {len(row.get('voided_submissions') or [])} submissions in_pool={pool}",
                flush=True,
            )
    return 0
