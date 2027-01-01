"""Admin CLI for the private calibration bank.

Import, rotate, generate, and status never print item texts or answer keys.
"""

from __future__ import annotations

import argparse

from publicpapers.calibration import (
    import_bank_specs,
    load_bank_file,
    retire_bank_slug,
    rotate_bank_specs,
)
from publicpapers.calibration_generate import generate_bank, write_bank
from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.models import CalibrationBankItem, Item
from publicpapers.service import ensure_hidden_tests, new_id, rescore_hidden_tests, utcnow
from publicpapers.storage import build_storage
from sqlalchemy import select


def _print_ids(label: str, ids: list[str]) -> None:
    if not ids:
        print(f"{label}=", flush=True)
        return
    print(f"{label}={','.join(ids)}", flush=True)


def _bank_file(args) -> str:
    return (getattr(args, "file", "") or getattr(args, "path", "") or "").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Private calibration bank")
    sub = parser.add_subparsers(dest="cmd", required=True)

    generate = sub.add_parser("generate", help="Write a private JSON bank from templates")
    generate.add_argument("--out", required=True, help="Private output path, not in the public repo")
    generate.add_argument("--count", type=int, default=24)
    generate.add_argument("--seed", type=int, default=None)
    generate.add_argument("--rotation-id", default="")

    ingest = sub.add_parser("import", help="Import a private JSON bank into the database")
    ingest.add_argument("--file", default="", help="JSON file with the private bank")
    ingest.add_argument("--path", default="", help="Alias for --file")

    rotate = sub.add_parser("rotate", help="Deactivate the live bank and insert a new set")
    rotate.add_argument("--file", required=True, help="JSON file with the new private bank")

    retire = sub.add_parser("retire", help="Retire one bank slug")
    retire.add_argument("slug")

    burned = sub.add_parser("retire-burned", help="Retire the old public hidden items")

    status = sub.add_parser("status", help="Print bank counts without texts or keys")

    rescore = sub.add_parser(
        "rescore",
        help="Recompute hidden-test scores from stored submissions",
    )
    rescore.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the before and after scores and write nothing",
    )

    args = parser.parse_args(argv)
    if args.cmd == "generate":
        bank = generate_bank(count=args.count, seed=args.seed, rotation_id=args.rotation_id)
        written = write_bank(args.out, bank)
        print(f"wrote {written} items to a private file", flush=True)
        return 0

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        now = utcnow()
        if args.cmd == "import":
            path = _bank_file(args) or (settings.calibration_bank_path or "").strip()
            if not path:
                print("pass --file", flush=True)
                return 1
            _rotation, specs = load_bank_file(path)
            counts = import_bank_specs(session, specs, now=now, new_id=new_id)
            ensure_hidden_tests(session, storage, settings)
            session.commit()
            print(
                f"imported inserted={counts['inserted']} updated={counts['updated']}",
                flush=True,
            )
            _print_ids("inserted_ids", counts["inserted_ids"])
            _print_ids("updated_ids", counts["updated_ids"])
            return 0
        if args.cmd == "rotate":
            path = (args.file or "").strip()
            if not path:
                print("pass --file", flush=True)
                return 1
            _rotation, specs = load_bank_file(path)
            if not specs:
                print("rotate needs at least one item", flush=True)
                return 1
            try:
                counts = rotate_bank_specs(session, specs, now=now, new_id=new_id)
            except ValueError as exc:
                session.rollback()
                print(str(exc), flush=True)
                return 1
            ensure_hidden_tests(session, storage, settings)
            session.commit()
            print(
                f"rotated deactivated={counts['deactivated']} inserted={counts['inserted']}",
                flush=True,
            )
            _print_ids("deactivated_ids", counts["deactivated_ids"])
            _print_ids("inserted_ids", counts["inserted_ids"])
            return 0
        if args.cmd == "retire":
            ok = retire_bank_slug(session, args.slug, now)
            if not ok:
                print("unknown slug", flush=True)
                return 1
            ensure_hidden_tests(session, storage, settings)
            session.commit()
            print("retired 1 bank item", flush=True)
            return 0
        if args.cmd == "retire-burned":
            from publicpapers.calibration import is_burned_public_item

            retired = 0
            for item in session.scalars(select(Item).where(Item.is_hidden_test.is_(True))):
                if is_burned_public_item(item.text) and item.retired_at is None:
                    item.retired_at = now
                    retired += 1
            session.commit()
            print(f"retired burned public items count={retired}", flush=True)
            return 0
        if args.cmd == "status":
            rows = list(session.scalars(select(CalibrationBankItem)))
            active = [row.id for row in rows if row.active and row.retired_at is None]
            hidden = list(session.scalars(select(Item).where(Item.is_hidden_test.is_(True))))
            live_hidden = sum(1 for item in hidden if item.retired_at is None)
            print(
                f"bank_rows={len(rows)} bank_active={len(active)} hidden_items={len(hidden)} hidden_live={live_hidden}",
                flush=True,
            )
            _print_ids("active_ids", active)
            return 0
        if args.cmd == "rescore":
            summaries = rescore_hidden_tests(session, dry_run=args.dry_run, now=now)
            changed = 0
            for row in summaries:
                print(
                    "contributor id={id} login={login} {before_correct}/{before_total} -> {after_correct}/{after_total}".format(
                        **row
                    ),
                    flush=True,
                )
                if row["changed"]:
                    changed += 1
            if not args.dry_run:
                session.commit()
            mode = "dry-run" if args.dry_run else "wrote"
            print(
                f"rescore {mode} contributors={len(summaries)} changed={changed}",
                flush=True,
            )
            return 0
    finally:
        session.close()
    return 1
