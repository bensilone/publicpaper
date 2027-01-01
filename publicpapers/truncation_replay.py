"""Read-only replay of the truncation tolerance against confirmed flags.

Walks currently confirmed inconsistent items in keyset batches, recomputes
the affected comparisons at several tolerances, and reports which items
would become consistent. Nothing is written.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.orm import Session, load_only

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.checks.truncation import collect_truncation_matches, override_truncation_tolerance
from publicpapers.labels import CONSISTENT, FLAG_LABELS, INCONSISTENT, is_substantive_flag
from publicpapers.models import Item, Submission
from publicpapers.service import _bundle_extraction, _pack_rows

AFFECTED_CHECKS = frozenset(
    {
        "pct_count",
        "flow_count",
        "regression_row",
        "ratio_ci",
        "diagnostic",
        "f1",
        "segmentation",
    }
)
REPLAY_TOLERANCES = (Decimal("0.005"), Decimal("0.01"), Decimal("0.02"))
_DEFAULT_BATCH = 50
_EXAMPLE_LIMIT = 15
_EXAMPLE_TOLERANCE = Decimal("0.01")


def _read_only(session: Session) -> None:
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))


def _check_name(item: Item) -> str:
    evidence = item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else {}
    return str(evidence.get("check") or "")


def _affected(item: Item) -> bool:
    if item.is_hidden_test:
        return False
    if item.confirmed_label not in FLAG_LABELS and item.confirmed_label != INCONSISTENT:
        return False
    return _check_name(item) in AFFECTED_CHECKS or item.confirmed_label == INCONSISTENT


def load_confirmed_flag_batch(session: Session, *, after_id: str, batch_size: int) -> list[Item]:
    stmt = (
        select(Item)
        .options(
            load_only(
                Item.id,
                Item.paper_id,
                Item.kind,
                Item.text,
                Item.confirmed_label,
                Item.confirmed_fingerprint,
                Item.confirmed_evidence,
                Item.confirmed_quote,
                Item.is_hidden_test,
            )
        )
        .where(
            Item.id > after_id,
            Item.confirmed_label.in_(tuple(FLAG_LABELS)),
            Item.is_hidden_test.is_(False),
        )
        .order_by(Item.id)
        .limit(batch_size)
    )
    return list(session.scalars(stmt))


def _confirmed_submission(session: Session, item: Item) -> Submission | None:
    stmt = select(Submission).where(
        Submission.item_id == item.id,
        Submission.voided_at.is_(None),
    )
    if item.confirmed_fingerprint:
        stmt = stmt.where(Submission.fingerprint == item.confirmed_fingerprint)
    else:
        stmt = stmt.where(Submission.in_confirmed_result.is_(True))
    stmt = stmt.order_by(Submission.created_at).limit(1)
    return session.scalar(stmt)


def _recompute(submission: Submission, item: Item) -> tuple[str, dict] | None:
    payloads = _bundle_extraction(submission.extraction if isinstance(submission.extraction, dict) else {})
    if not payloads:
        return None
    evaluated = []
    try:
        for payload in payloads:
            normalized = normalize_extraction(payload, item.kind)
            label, evidence = run_check(
                normalized,
                item_kind=item.kind,
                quote=submission.quote,
                item_text=item.text,
            )
            evaluated.append(
                {
                    "check": str(normalized.get("check") or ""),
                    "label": label,
                    "evidence": evidence,
                    "fingerprint": "",
                    "normalized": normalized,
                }
            )
    except ExtractionError:
        return None
    if not evaluated:
        return None
    label, evidence, _digest, _stored = _pack_rows(evaluated)
    return label, evidence


def _format_decimal(value: object) -> str:
    if isinstance(value, Decimal):
        text = format(value, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text or "0"
    return str(value)


def replay_truncation(
    session: Session,
    *,
    batch_size: int = _DEFAULT_BATCH,
    tolerances: tuple[Decimal, ...] = REPLAY_TOLERANCES,
) -> dict:
    """Recompute confirmed flags. The session is not flushed or committed."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    _read_only(session)
    flips: dict[str, dict[str, int]] = {str(tol): {} for tol in tolerances}
    flipped_ids: dict[str, set[str]] = {str(tol): set() for tol in tolerances}
    flipped_papers: dict[str, set[str]] = {str(tol): set() for tol in tolerances}
    examples: list[dict] = []
    scanned = 0
    skipped = 0
    last_id = ""
    batches = 0
    while True:
        rows = load_confirmed_flag_batch(session, after_id=last_id, batch_size=batch_size)
        if not rows:
            break
        last_id = rows[-1].id
        batches += 1
        for item in rows:
            if not _affected(item):
                continue
            scanned += 1
            submission = _confirmed_submission(session, item)
            if submission is None:
                skipped += 1
                continue
            with override_truncation_tolerance(0):
                baseline = _recompute(submission, item)
            if baseline is None:
                skipped += 1
                continue
            if baseline[0] not in FLAG_LABELS:
                continue
            check = _check_name(item) or str((baseline[1] or {}).get("check") or "")
            for tol in tolerances:
                key = str(tol)
                with override_truncation_tolerance(tol), collect_truncation_matches() as matches:
                    outcome = _recompute(submission, item)
                if outcome is None or outcome[0] != CONSISTENT:
                    continue
                flipped_ids[key].add(item.id)
                flipped_papers[key].add(item.paper_id)
                flips[key][check] = flips[key].get(check, 0) + 1
                if tol == _EXAMPLE_TOLERANCE and len(examples) < _EXAMPLE_LIMIT:
                    match = matches[0] if matches else {}
                    examples.append(
                        {
                            "item_id_prefix": item.id[:8],
                            "check": check,
                            "printed": match.get("printed", ""),
                            "exact": _format_decimal(match.get("exact", "")),
                            "relative_gap": _format_decimal(match.get("relative_gap", "")),
                        }
                    )
        session.expire_all()
        if len(rows) < batch_size:
            break

    papers_cleared: dict[str, list[str]] = {str(tol): [] for tol in tolerances}
    candidate_papers = set().union(*flipped_papers.values()) if flipped_papers else set()
    if candidate_papers:
        paper_flags = _paper_substantive_flags(session, candidate_papers, batch_size=batch_size)
        for tol in tolerances:
            key = str(tol)
            cleared = []
            flipped = flipped_ids[key]
            for paper_id, flags in paper_flags.items():
                remaining = [item_id for item_id in flags if item_id not in flipped]
                if flags and not remaining:
                    cleared.append(paper_id)
            papers_cleared[key] = sorted(cleared)

    return {
        "scanned": scanned,
        "skipped": skipped,
        "batches": batches,
        "flips": {key: dict(sorted(counts.items())) for key, counts in flips.items()},
        "flip_totals": {key: len(ids) for key, ids in flipped_ids.items()},
        "papers_losing_substantive_flags": {key: papers for key, papers in papers_cleared.items()},
        "examples": examples,
    }


def _paper_substantive_flags(
    session: Session,
    paper_ids: set[str],
    *,
    batch_size: int,
) -> dict[str, list[str]]:
    """Confirmed substantive-flag item ids for the candidate papers, in batches."""
    found: dict[str, list[str]] = {paper_id: [] for paper_id in paper_ids}
    ordered = sorted(paper_ids)
    for start in range(0, len(ordered), batch_size):
        chunk = ordered[start : start + batch_size]
        last_id = ""
        while True:
            rows = list(
                session.scalars(
                    select(Item)
                    .options(load_only(Item.id, Item.paper_id, Item.confirmed_label))
                    .where(
                        Item.paper_id.in_(chunk),
                        Item.id > last_id,
                        Item.confirmed_label.in_(tuple(FLAG_LABELS)),
                        Item.is_hidden_test.is_(False),
                    )
                    .order_by(Item.id)
                    .limit(batch_size)
                )
            )
            if not rows:
                break
            last_id = rows[-1].id
            for item in rows:
                if is_substantive_flag(item.confirmed_label or ""):
                    found[item.paper_id].append(item.id)
            session.expire_all()
            if len(rows) < batch_size:
                break
    return found


def format_replay_report(result: dict) -> str:
    lines = [
        "truncation replay (read-only)",
        f"scanned={result['scanned']} skipped={result['skipped']} batches={result['batches']}",
    ]
    for tol, counts in result["flips"].items():
        total = result["flip_totals"].get(tol, 0)
        lines.append(f"T={tol} items_flipped={total}")
        if counts:
            for check, count in counts.items():
                lines.append(f"  {check}: {count}")
        else:
            lines.append("  none")
        papers = result["papers_losing_substantive_flags"].get(tol, [])
        lines.append(f"T={tol} papers_losing_all_substantive_flags={len(papers)}")
        for paper_id in papers:
            lines.append(f"  paper {paper_id}")
    lines.append("examples:")
    if not result["examples"]:
        lines.append("  none")
    for row in result["examples"]:
        lines.append(
            "  {item_id_prefix} {check} printed={printed} exact={exact} relative_gap={relative_gap}".format(
                **row
            )
        )
    return "\n".join(lines) + "\n"
