"""Precomputed finish-first papers for assignment.

A scheduled job ranks open papers and writes ``assignment_frontier``.
Assignment only reads that table with a bounded indexed query. It does
not rank, count, or refresh on the request path.
"""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime

from sqlalchemy import and_, delete, exists, func, select, text
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.models import (
    AssignmentFrontier,
    AssignmentFrontierItem,
    AssignmentFrontierState,
    Item,
    Paper,
    Submission,
)
from publicpapers.model_family import normalize_model_family

logger = logging.getLogger("publicpapers")

FRONTIER_STATE_NAME = "current"
_DEFAULT_TABLE_SIZE = 2000
_TABLE_SIZE_MAX = 5000
_DEFAULT_MAX_AGE_SECONDS = 10800
_PAPER_PAGE = 400
_REFRESH_STATEMENT_TIMEOUT = "8s"
_REFRESH_LOCK_TIMEOUT = "2s"
_FINISH_BAND_A = 2.0
_FINISH_BAND_B = 10.0
_FINISH_BAND_C = 25.0
_CANDIDATES_PER_PAPER = 8
_REQUEST_CANDIDATE_CAP = 48
_FRONTIER_SKIP_KINDS = (
    "metadata_check",
    "question_extraction",
    "discovery",
    "reproduction",
)
PAPER_COUNTABLE_EXCLUDED_KINDS = (
    "metadata_check",
    "question_extraction",
    "discovery",
    "reproduction",
)


def _utcnow() -> datetime:
    from publicpapers.service import utcnow

    return utcnow()


def _as_utc(value: datetime) -> datetime:
    from publicpapers.service import as_utc

    return as_utc(value)


def frontier_enabled(settings: Settings) -> bool:
    return bool(getattr(settings, "frontier_assignment", True))


def frontier_table_size(settings: Settings) -> int:
    raw = getattr(settings, "frontier_table_size", _DEFAULT_TABLE_SIZE)
    try:
        size = int(raw)
    except (TypeError, ValueError):
        size = _DEFAULT_TABLE_SIZE
    return max(1, min(_TABLE_SIZE_MAX, size))


def frontier_max_age_seconds(settings: Settings) -> float:
    raw = getattr(settings, "frontier_max_age_seconds", _DEFAULT_MAX_AGE_SECONDS)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(_DEFAULT_MAX_AGE_SECONDS)


def open_paper_cap(settings: Settings) -> int:
    raw = getattr(settings, "open_paper_cap", 0)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def frontier_random_share(settings: Settings) -> float:
    raw = getattr(settings, "frontier_random_share", 0.20)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 0.20
    return min(1.0, max(0.0, value))


def _limit_refresh_statements(session: Session) -> None:
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(text(f"SET LOCAL statement_timeout = '{_REFRESH_STATEMENT_TIMEOUT}'"))
    session.execute(text(f"SET LOCAL lock_timeout = '{_REFRESH_LOCK_TIMEOUT}'"))


def _countable_live_item_filters():
    return (
        Item.is_hidden_test.is_(False),
        Item.retired_at.is_(None),
        Item.kind.not_in(PAPER_COUNTABLE_EXCLUDED_KINDS),
    )


def _in_progress_paper_ids(session: Session) -> list[str]:
    """Public unconfirmed papers that already have a live submission.

    Pages by paper id so each statement stays bounded. Hidden tests stay out.
    """
    found: list[str] = []
    after = ""
    while True:
        _limit_refresh_statements(session)
        touched = exists(
            select(Submission.id)
            .join(Item, Item.id == Submission.item_id)
            .where(
                Item.paper_id == Paper.id,
                Item.is_hidden_test.is_(False),
                Submission.voided_at.is_(None),
            )
        )
        rows = list(
            session.scalars(
                select(Paper.id)
                .where(
                    Paper.public.is_(True),
                    Paper.source != "calibration",
                    Paper.confirmed_at.is_(None),
                    Paper.id > after,
                    touched,
                )
                .order_by(Paper.id)
                .limit(_PAPER_PAGE)
            )
        )
        if not rows:
            break
        found.extend(rows)
        after = rows[-1]
        if len(rows) < _PAPER_PAGE:
            break
    return found


def _chunks(values: list[str], size: int = _PAPER_PAGE):
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _paper_finish_stats(
    session: Session,
    paper_ids: list[str],
    settings: Settings,
) -> dict[str, dict]:
    """Remaining work, partial agreement, and second-family need per paper."""
    stats: dict[str, dict] = {
        paper_id: {
            "open_n": 0,
            "open_nonref": 0,
            "confirmed_n": 0,
            "total_n": 0,
            "partial_n": 0,
            "needs_second_family": False,
        }
        for paper_id in paper_ids
    }
    if not paper_ids:
        return stats
    min_families = max(1, int(getattr(settings, "min_model_families", 2) or 2))
    for chunk in _chunks(paper_ids):
        _limit_refresh_statements(session)
        item_rows = session.execute(
            select(
                Item.paper_id,
                func.count(),
                func.count().filter(Item.confirmed_at.is_not(None)),
                func.count().filter(Item.confirmed_at.is_(None)),
                func.count().filter(and_(Item.confirmed_at.is_(None), Item.kind != "reference")),
            )
            .where(Item.paper_id.in_(chunk), *_countable_live_item_filters())
            .group_by(Item.paper_id)
        ).all()
        for paper_id, total, confirmed, open_n, open_nonref in item_rows:
            row = stats[paper_id]
            row["total_n"] = int(total or 0)
            row["confirmed_n"] = int(confirmed or 0)
            row["open_n"] = int(open_n or 0)
            row["open_nonref"] = int(open_nonref or 0)
        partial_rows = session.execute(
            select(Item.paper_id, func.count(func.distinct(Item.id)))
            .join(Submission, Submission.item_id == Item.id)
            .where(
                Item.paper_id.in_(chunk),
                *_countable_live_item_filters(),
                Item.confirmed_at.is_(None),
                Submission.voided_at.is_(None),
            )
            .group_by(Item.paper_id)
        ).all()
        for paper_id, partial_n in partial_rows:
            stats[paper_id]["partial_n"] = int(partial_n or 0)
        family_rows = session.execute(
            select(Item.id, Item.paper_id, Submission.model)
            .join(Submission, Submission.item_id == Item.id)
            .where(
                Item.paper_id.in_(chunk),
                *_countable_live_item_filters(),
                Item.confirmed_at.is_(None),
                Submission.voided_at.is_(None),
            )
        ).all()
        families: dict[str, set[str]] = {}
        item_paper: dict[str, str] = {}
        for item_id, paper_id, model in family_rows:
            item_paper[item_id] = paper_id
            family, _label = normalize_model_family(model)
            if family == "unspecified":
                continue
            families.setdefault(item_id, set()).add(family)
        for item_id, paper_id in item_paper.items():
            seen = families.get(item_id, set())
            if 0 < len(seen) < min_families:
                stats[paper_id]["needs_second_family"] = True
    return stats


def _remaining(row: dict) -> float:
    return max(0.0, float(row["open_n"]) - 0.5 * float(row["partial_n"]))


def finish_band(remaining: float, needs_second_family: bool) -> int:
    if remaining <= _FINISH_BAND_A:
        band = 0
    elif remaining <= _FINISH_BAND_B:
        band = 1
    elif remaining <= _FINISH_BAND_C:
        band = 2
    else:
        band = 3
    if needs_second_family and band > 0:
        band -= 1
    return band


def _rank_papers(stats: dict[str, dict], table_size: int) -> list[dict]:
    ranked: list[dict] = []
    for paper_id, row in stats.items():
        if row["open_n"] <= 0:
            continue
        remaining = _remaining(row)
        share = (row["confirmed_n"] / row["total_n"]) if row["total_n"] else 0.0
        ranked.append(
            {
                "paper_id": paper_id,
                "remaining": remaining,
                "open_items": int(row["open_n"]),
                "open_nonref": int(row["open_nonref"]),
                "needs_second_family": bool(row["needs_second_family"]),
                "band": finish_band(remaining, bool(row["needs_second_family"])),
                "share": share,
            }
        )
    ranked.sort(
        key=lambda row: (
            row["remaining"],
            0 if row["needs_second_family"] else 1,
            -row["share"],
            row["paper_id"],
        )
    )
    chosen = ranked[:table_size]
    for index, row in enumerate(chosen):
        row["rank"] = index
        row["sample_key"] = random.randrange(1, 2_147_483_647)
    return chosen


def _candidate_rows(session: Session, chosen: list[dict]) -> list[dict]:
    """Bounded open items for the ranked papers, with stored touch and family data."""
    if not chosen:
        return []
    by_paper = {row["paper_id"]: row for row in chosen}
    found: dict[str, list[dict]] = {paper_id: [] for paper_id in by_paper}
    item_ids: list[str] = []
    for chunk in _chunks(list(by_paper)):
        _limit_refresh_statements(session)
        rows = session.execute(
            select(Item.id, Item.paper_id, Item.kind, Item.sample_key).where(
                Item.paper_id.in_(chunk),
                Item.confirmed_at.is_(None),
                Item.retired_at.is_(None),
                Item.is_hidden_test.is_(False),
                Item.kind.not_in(_FRONTIER_SKIP_KINDS),
            )
        ).all()
        for item_id, paper_id, kind, sample_key in rows:
            found[paper_id].append(
                {
                    "item_id": item_id,
                    "paper_id": paper_id,
                    "kind": kind,
                    "sample_key": int(sample_key or 1),
                    "other_touches": 0,
                    "families": set(),
                }
            )
            item_ids.append(item_id)
    touches: dict[str, int] = {}
    families: dict[str, set[str]] = {}
    for chunk in _chunks(item_ids):
        _limit_refresh_statements(session)
        for item_id, count in session.execute(
            select(Submission.item_id, func.count())
            .where(Submission.item_id.in_(chunk), Submission.voided_at.is_(None))
            .group_by(Submission.item_id)
        ):
            touches[item_id] = int(count or 0)
        for item_id, model in session.execute(
            select(Submission.item_id, Submission.model).where(
                Submission.item_id.in_(chunk),
                Submission.voided_at.is_(None),
            )
        ):
            family, _label = normalize_model_family(model)
            if family != "unspecified":
                families.setdefault(item_id, set()).add(family)
    picked: list[dict] = []
    for paper_id, items in found.items():
        paper = by_paper[paper_id]
        for item in items:
            item["other_touches"] = touches.get(item["item_id"], 0)
            item["families"] = families.get(item["item_id"], set())
        items.sort(
            key=lambda item: (
                0 if 1 <= item["other_touches"] <= 6 else 1 if item["other_touches"] == 0 else 2,
                -item["other_touches"],
                item["sample_key"],
            )
        )
        # Keep one item of each open kind so a kind filter still has a row
        # after the finish-first slots fill with the other kinds.
        chosen_items: list[dict] = []
        seen_kinds: set[str] = set()
        seen_ids: set[str] = set()
        for item in items:
            if item["kind"] in seen_kinds:
                continue
            chosen_items.append(item)
            seen_kinds.add(item["kind"])
            seen_ids.add(item["item_id"])
        for item in items:
            if len(chosen_items) >= max(_CANDIDATES_PER_PAPER, len(seen_kinds)):
                break
            if item["item_id"] in seen_ids:
                continue
            chosen_items.append(item)
            seen_ids.add(item["item_id"])
        for item in chosen_items:
            picked.append(
                {
                    "item_id": item["item_id"],
                    "paper_id": paper_id,
                    "band": int(paper["band"]),
                    "paper_rank": int(paper["rank"]),
                    "kind": item["kind"],
                    "sample_key": item["sample_key"],
                    "other_touches": int(item["other_touches"]),
                    "families": ",".join(sorted(item["families"])),
                }
            )
    return picked


def refresh_assignment_frontier(session: Session, settings: Settings) -> dict:
    """Recompute the frontier table. A failure leaves the previous rows in place."""
    started = time.perf_counter()
    _limit_refresh_statements(session)
    paper_ids = _in_progress_paper_ids(session)
    stats = _paper_finish_stats(session, paper_ids, settings)
    chosen = _rank_papers(stats, frontier_table_size(settings))
    candidates = _candidate_rows(session, chosen)
    now = _utcnow()
    state = session.get(AssignmentFrontierState, FRONTIER_STATE_NAME)
    next_generation = 1 if state is None else int(state.generation or 0) + 1
    for row in chosen:
        session.add(
            AssignmentFrontier(
                paper_id=row["paper_id"],
                generation=next_generation,
                band=int(row["band"]),
                rank=int(row["rank"]),
                remaining=float(row["remaining"]),
                open_items=int(row["open_items"]),
                open_nonref=int(row["open_nonref"]),
                needs_second_family=bool(row["needs_second_family"]),
                sample_key=int(row["sample_key"]),
                captured_at=now,
            )
        )
    session.flush()
    for row in candidates:
        session.add(
            AssignmentFrontierItem(
                item_id=row["item_id"],
                generation=next_generation,
                paper_id=row["paper_id"],
                band=row["band"],
                paper_rank=row["paper_rank"],
                kind=row["kind"],
                sample_key=row["sample_key"],
                other_touches=row["other_touches"],
                families=row["families"],
                captured_at=now,
            )
        )
    session.flush()
    if state is None:
        state = AssignmentFrontierState(
            name=FRONTIER_STATE_NAME,
            generation=next_generation,
            in_progress_count=len(paper_ids),
            paper_count=len(chosen),
            captured_at=now,
        )
        session.add(state)
    else:
        state.generation = next_generation
        state.in_progress_count = len(paper_ids)
        state.paper_count = len(chosen)
        state.captured_at = now
    session.flush()
    session.execute(
        delete(AssignmentFrontier).where(AssignmentFrontier.generation != next_generation)
    )
    session.execute(
        delete(AssignmentFrontierItem).where(AssignmentFrontierItem.generation != next_generation)
    )
    session.flush()
    elapsed = time.perf_counter() - started
    logger.info(
        "assignment frontier refreshed papers=%s in_progress=%s elapsed=%.3f",
        len(chosen),
        len(paper_ids),
        elapsed,
    )
    return {
        "papers": len(chosen),
        "items": len(candidates),
        "in_progress_count": len(paper_ids),
        "generation": next_generation,
        "elapsed": elapsed,
    }


def refresh_assignment_frontier_safe(session: Session, settings: Settings) -> dict | None:
    """Refresh without raising. The previous table stays if this fails."""
    try:
        return refresh_assignment_frontier(session, settings)
    except Exception as exc:
        session.rollback()
        logger.warning("assignment frontier refresh skipped: %s", type(exc).__name__)
        return None


def load_frontier_state(session: Session) -> AssignmentFrontierState | None:
    return session.get(AssignmentFrontierState, FRONTIER_STATE_NAME)


def stored_in_progress_count(session: Session) -> int | None:
    state = load_frontier_state(session)
    if state is None:
        return None
    return int(state.in_progress_count or 0)


def open_paper_cap_reached(session: Session, settings: Settings) -> bool:
    """True when the stored in-progress count is at the cap. Missing count does not cap."""
    cap = open_paper_cap(settings)
    if cap <= 0:
        return False
    counted = stored_in_progress_count(session)
    if counted is None:
        return False
    return counted >= cap


def frontier_table_ready(session: Session, settings: Settings) -> bool:
    if not frontier_enabled(settings):
        return False
    state = load_frontier_state(session)
    if state is None or int(state.paper_count or 0) <= 0 or state.captured_at is None:
        return False
    max_age = frontier_max_age_seconds(settings)
    if max_age > 0:
        age = (_utcnow() - _as_utc(state.captured_at)).total_seconds()
        if age > max_age:
            return False
    return True


def read_frontier_paper_ids(
    session: Session,
    settings: Settings,
    *,
    limit: int | None = None,
) -> list[str]:
    """Paper ids from the stored frontier, closest band first. Bounded read."""
    if not frontier_table_ready(session, settings):
        return []
    state = load_frontier_state(session)
    if state is None:
        return []
    cap = frontier_table_size(settings) if limit is None else max(1, int(limit))
    rows = session.execute(
        select(AssignmentFrontier.paper_id, AssignmentFrontier.band, AssignmentFrontier.remaining)
        .where(AssignmentFrontier.generation == state.generation)
        .order_by(AssignmentFrontier.band, AssignmentFrontier.rank)
        .limit(cap)
    ).all()
    return [paper_id for paper_id, _band, _remaining in rows]


def read_frontier_bands(
    session: Session,
    settings: Settings,
    *,
    limit: int | None = None,
) -> list[list[str]]:
    """Frontier papers grouped by stored band. Closest band first."""
    if not frontier_table_ready(session, settings):
        return []
    state = load_frontier_state(session)
    if state is None:
        return []
    cap = frontier_table_size(settings) if limit is None else max(1, int(limit))
    rows = session.execute(
        select(AssignmentFrontier.paper_id, AssignmentFrontier.band)
        .where(AssignmentFrontier.generation == state.generation)
        .order_by(AssignmentFrontier.band, AssignmentFrontier.rank)
        .limit(cap)
    ).all()
    bands: dict[int, list[str]] = {}
    for paper_id, band in rows:
        bands.setdefault(int(band), []).append(paper_id)
    return [bands[key] for key in sorted(bands)]


def read_frontier_band(
    session: Session,
    settings: Settings,
    band: int,
    *,
    limit: int,
    offset: int = 0,
) -> list[str]:
    """One stored band, closest rank first. Bounded indexed read."""
    if not frontier_table_ready(session, settings):
        return []
    state = load_frontier_state(session)
    if state is None:
        return []
    rows = session.scalars(
        select(AssignmentFrontier.paper_id)
        .where(
            AssignmentFrontier.generation == state.generation,
            AssignmentFrontier.band == int(band),
        )
        .order_by(AssignmentFrontier.rank)
        .offset(max(0, int(offset)))
        .limit(max(1, int(limit)))
    )
    return list(rows)


def read_frontier_remaining(session: Session, paper_ids: list[str]) -> dict[str, tuple[float, int, int]]:
    if not paper_ids:
        return {}
    state = load_frontier_state(session)
    if state is None:
        return {}
    found: dict[str, tuple[float, int, int]] = {}
    for chunk in _chunks(paper_ids):
        rows = session.execute(
            select(
                AssignmentFrontier.paper_id,
                AssignmentFrontier.remaining,
                AssignmentFrontier.open_items,
                AssignmentFrontier.open_nonref,
            ).where(
                AssignmentFrontier.generation == state.generation,
                AssignmentFrontier.paper_id.in_(chunk),
            )
        ).all()
        for paper_id, remaining, open_items, open_nonref in rows:
            found[paper_id] = (float(remaining or 0.0), int(open_items or 0), int(open_nonref or 0))
    return found


def read_frontier_candidates(
    session: Session,
    settings: Settings,
    band: int,
    *,
    limit: int = _REQUEST_CANDIDATE_CAP,
) -> list[AssignmentFrontierItem]:
    """Candidate items for one band. Bounded indexed read."""
    if not frontier_table_ready(session, settings):
        return []
    state = load_frontier_state(session)
    if state is None:
        return []
    return list(
        session.scalars(
            select(AssignmentFrontierItem)
            .where(
                AssignmentFrontierItem.generation == state.generation,
                AssignmentFrontierItem.band == int(band),
            )
            .order_by(AssignmentFrontierItem.paper_rank, AssignmentFrontierItem.sample_key)
            .limit(max(1, int(limit)))
        )
    )


def read_frontier_candidates_for_papers(
    session: Session,
    settings: Settings,
    paper_ids: list[str],
    *,
    kinds: list[str] | None = None,
    contributor_id: str | None = None,
) -> list[AssignmentFrontierItem]:
    """Candidate items for the papers this assignment already selected.

    The read stays on the frontier item index and stops at the stored
    candidates for those papers. It does not scan the rest of the band.
    Items this contributor already submitted are left out in the same query.
    """
    if not paper_ids or not frontier_table_ready(session, settings):
        return []
    state = load_frontier_state(session)
    if state is None:
        return []
    statement = select(AssignmentFrontierItem).where(
        AssignmentFrontierItem.generation == state.generation,
        AssignmentFrontierItem.paper_id.in_(paper_ids),
    )
    if kinds:
        statement = statement.where(AssignmentFrontierItem.kind.in_(kinds))
    if contributor_id:
        from publicpapers.service import blocking_submitted_item_ids

        # Load this contributor's blocking item ids with an indexed lookup,
        # then keep the void test off the frontier anti-join. Self-withdrawn
        # rows are dropped from that small result in Python.
        blocked = blocking_submitted_item_ids(session, contributor_id)
        if blocked:
            statement = statement.where(AssignmentFrontierItem.item_id.not_in(blocked))
    statement = statement.order_by(
        AssignmentFrontierItem.paper_rank,
        AssignmentFrontierItem.sample_key,
    ).limit(max(1, len(paper_ids) * _CANDIDATES_PER_PAPER))
    return list(session.scalars(statement))


def should_try_frontier(settings: Settings) -> bool:
    """Whether this assignment should read the frontier table before the random pool."""
    if not frontier_enabled(settings):
        return False
    rate = min(1.0, max(0.0, float(getattr(settings, "frontier_assignment_rate", 1.0) or 0.0)))
    if rate <= 0:
        return False
    if rate < 1.0:
        return random.random() < rate
    return random.random() >= frontier_random_share(settings)
