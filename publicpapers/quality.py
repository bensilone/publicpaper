"""Contributor consensus agreement, skip rates, and farming signals.

These metrics are stored for admin review. They do not change weights unless
PUBLICPAPERS_AGREEMENT_WEIGHTING is on. Farming signals are monitoring only:
they never apply an automatic penalty.
"""

from __future__ import annotations

import logging
import statistics
from datetime import datetime

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.models import Contributor, ContributorQuality, Item, JobWatermark, Lease, Paper, Submission
from publicpapers.scoring import decide, touch_weight

logger = logging.getLogger("publicpapers")

QUALITY_VIEW_WATERMARK = "quality_view"
_STREAM = 50

AGREEMENT_MIN_ITEMS = 5
FAST_CADENCE_SECONDS = 8.0
FAST_CADENCE_MIN_SUBMISSIONS = 20
HIGH_VOLUME = 50
LOW_AGREEMENT = 0.5
HIGH_SKIP_RATE = 0.5
HIGH_SKIP_MIN_LEASES = 10
CALIBRATION_FAIL_RATE = 0.5
CALIBRATION_MIN_SCORED = 3


def agreement_factor(rate: float | None, items: int) -> float:
    """Prior of 1.0 until enough consensus items exist, then 0.25 + 0.75 * rate."""
    if rate is None or items < AGREEMENT_MIN_ITEMS:
        return 1.0
    clipped = min(1.0, max(0.0, float(rate)))
    return 0.25 + 0.75 * clipped


def apply_agreement_weight(weight: float, quality: ContributorQuality | None, settings: Settings) -> float:
    if not settings.agreement_weighting:
        return weight
    if quality is None:
        return weight
    return min(1.0, weight * agreement_factor(quality.consensus_agreement_rate, quality.consensus_items))


def _quality_map(session: Session) -> dict[str, ContributorQuality]:
    return {row.contributor_id: row for row in session.scalars(select(ContributorQuality))}


def quality_for(session: Session, contributor_id: str) -> ContributorQuality | None:
    return session.get(ContributorQuality, contributor_id)


def qualities_for(session: Session, contributor_ids) -> dict[str, ContributorQuality]:
    """Load stored quality rows for a batch. An empty table is a miss, not an error."""
    ids = [contributor_id for contributor_id in contributor_ids if contributor_id]
    if not ids:
        return {}
    return {
        row.contributor_id: row
        for row in session.scalars(select(ContributorQuality).where(ContributorQuality.contributor_id.in_(ids)))
    }


def quality_refresh_needed(session: Session, settings: Settings) -> bool:
    """True when stored quality is used for weights, ranking, or a requested view."""
    if settings.agreement_weighting or settings.leaderboard_quality_rank:
        return True
    return session.get(JobWatermark, QUALITY_VIEW_WATERMARK) is not None


def note_quality_view_requested(session: Session) -> None:
    """Remember that a quality ranking was requested. Consensus refreshes after this."""
    from publicpapers.service import utcnow

    row = session.get(JobWatermark, QUALITY_VIEW_WATERMARK)
    now = utcnow()
    if row is None:
        session.add(JobWatermark(name=QUALITY_VIEW_WATERMARK, completed_at=now, cursor=None))
        return
    row.completed_at = now


def _dirty_contributor_ids(since: datetime, now: datetime):
    """Contributors with a new touch, confirmation, lease close, or no stored row."""
    submitted = select(Submission.contributor_id).where(
        or_(Submission.touched_at >= since, Submission.created_at >= since)
    )
    confirmed = (
        select(Submission.contributor_id)
        .join(Item, Item.id == Submission.item_id)
        .where(Item.confirmed_at.is_not(None), Item.confirmed_at >= since)
    )
    leased = select(Lease.contributor_id).where(
        or_(
            Lease.submitted_at >= since,
            Lease.released_at >= since,
            and_(Lease.expires_at >= since, Lease.expires_at <= now),
        )
    )
    missing = select(Contributor.id).where(
        Contributor.merged_into_id.is_(None),
        ~exists(
            select(ContributorQuality.contributor_id).where(
                ContributorQuality.contributor_id == Contributor.id
            )
        ),
    )
    return submitted.union(confirmed, leased, missing)


def _lease_counts(session: Session, contributor_id: str, now: datetime) -> tuple[int, int]:
    closed = int(
        session.scalar(
            select(func.count()).where(
                Lease.contributor_id == contributor_id,
                or_(
                    Lease.submitted_at.is_not(None),
                    Lease.released_at.is_not(None),
                    and_(Lease.expires_at.is_not(None), Lease.expires_at <= now),
                ),
            )
        )
        or 0
    )
    skipped = int(
        session.scalar(
            select(func.count()).where(
                Lease.contributor_id == contributor_id,
                Lease.submitted_at.is_(None),
                or_(
                    Lease.released_at.is_not(None),
                    and_(Lease.expires_at.is_not(None), Lease.expires_at <= now),
                ),
            )
        )
        or 0
    )
    return skipped, closed


def _latest_submission_ids(session: Session, contributor_id: str) -> dict[str, str]:
    """Latest live submission id per item. Streams rows; does not load the table."""
    latest: dict[str, str] = {}
    rows = session.execute(
        select(Submission.item_id, Submission.id, Submission.created_at)
        .where(
            Submission.contributor_id == contributor_id,
            Submission.voided_at.is_(None),
        )
        .order_by(Submission.item_id, Submission.created_at, Submission.id)
        .execution_options(yield_per=_STREAM)
    )
    for item_id, submission_id, _created in rows:
        latest[item_id] = submission_id
    return latest


def _was_deciding_vote(
    session: Session,
    item: Item,
    contributor_id: str,
    settings: Settings,
    now: datetime,
) -> bool:
    supporters = item.confirmed_contributor_ids or []
    if contributor_id not in supporters:
        return False
    from publicpapers.service import (
        account_created_at,
        as_utc,
        consensus_fingerprint,
        consensus_label,
    )

    others = []
    for row in session.scalars(
        select(Submission)
        .where(
            Submission.item_id == item.id,
            Submission.voided_at.is_(None),
        )
        .execution_options(yield_per=_STREAM)
    ):
        if row.contributor_id != contributor_id:
            others.append(row)
    if not others:
        return True
    ids = {row.contributor_id for row in others}
    people = {
        row.id: row
        for row in session.scalars(select(Contributor).where(Contributor.id.in_(ids)))
    }
    from publicpapers.scoring import Touch
    from publicpapers.model_family import normalize_model_family
    from publicpapers.service import sanitize_evidence

    touches = []
    for submission in others:
        person = people.get(submission.contributor_id)
        if person is None:
            continue
        weight = touch_weight(
            github_created_at=account_created_at(person),
            now=now,
            test_correct=person.test_correct,
            test_total=person.test_total,
            clustered=False,
        )
        family, _label = normalize_model_family(submission.model)
        touches.append(
            Touch(
                contributor_id=person.id,
                fingerprint=consensus_fingerprint(submission),
                label=consensus_label(submission, item),
                weight=weight,
                quote=submission.quote,
                evidence=sanitize_evidence(submission.server_evidence),
                created_at=as_utc(submission.created_at),
                model_family=family,
            )
        )
    decision = decide(
        touches,
        clean_weight=settings.clean_pass_weight,
        flag_weight=settings.flag_weight,
        min_model_families=settings.min_model_families,
    )
    if decision is None:
        return True
    return decision.fingerprint != item.confirmed_fingerprint or decision.label != item.confirmed_label


def _refresh_one_contributor(
    session: Session,
    settings: Settings,
    now: datetime,
    contributor_id: str,
) -> None:
    from publicpapers.service import consensus_fingerprint, consensus_label

    skip_count, closed = _lease_counts(session, contributor_id, now)
    latest_ids = _latest_submission_ids(session, contributor_id)
    agreed = 0
    counted = 0
    na_count = 0
    public_submissions = 0
    for item_id, submission_id in latest_ids.items():
        submission = session.get(Submission, submission_id)
        item = session.get(Item, item_id)
        if submission is None or item is None or item.is_hidden_test:
            continue
        paper = session.get(Paper, item.paper_id)
        if paper is None or paper.source == "calibration":
            continue
        public_submissions += 1
        if consensus_label(submission, item) == "not_applicable":
            na_count += 1
        if item.confirmed_at is None:
            continue
        if _was_deciding_vote(session, item, contributor_id, settings, now):
            continue
        counted += 1
        same_print = consensus_fingerprint(submission) == item.confirmed_fingerprint
        same_label = consensus_label(submission, item) == item.confirmed_label
        if same_print and same_label:
            agreed += 1
    rate = (agreed / counted) if counted else None
    skip_rate = (skip_count / closed) if closed else None
    row = session.get(ContributorQuality, contributor_id)
    if row is None:
        row = ContributorQuality(contributor_id=contributor_id, updated_at=now)
        session.add(row)
    row.consensus_items = counted
    row.consensus_agreed = agreed
    row.consensus_agreement_rate = rate
    row.skip_count = skip_count
    row.lease_count = closed
    row.skip_rate = skip_rate
    row.not_applicable_count = na_count
    row.submission_count = public_submissions
    row.updated_at = now
    session.flush()
    session.expire_all()


def refresh_contributor_quality(
    session: Session,
    settings: Settings,
    now: datetime,
    *,
    after_id: str = "",
    limit: int | None = None,
    progress: dict | None = None,
    since: datetime | None = None,
) -> int:
    """Recompute stored agreement and skip rates.

    ``after_id`` and ``limit`` make the walk incremental so the consensus job
    can commit small batches. ``since`` limits the walk to contributors with a
    new touch, confirmation, or lease close. Rows stream with ``yield_per``;
    this never loads every submission or item into Python. Request handlers
    must not call this.
    """
    statement = (
        select(Contributor.id)
        .where(Contributor.merged_into_id.is_(None), Contributor.id > (after_id or ""))
        .order_by(Contributor.id)
    )
    if since is not None:
        statement = statement.where(Contributor.id.in_(_dirty_contributor_ids(since, now)))
    if limit is not None:
        statement = statement.limit(max(0, int(limit)))
    written = 0
    last_id = after_id or ""
    for contributor_id in session.scalars(statement.execution_options(yield_per=_STREAM)):
        _refresh_one_contributor(session, settings, now, contributor_id)
        last_id = contributor_id
        written += 1
    finished = limit is None or written < int(limit)
    if progress is not None:
        progress["last_id"] = last_id
        progress["finished"] = finished
        progress["written"] = written
    return written


def _median_gap_seconds(times: list[datetime]) -> float | None:
    if len(times) < 2:
        return None
    ordered = sorted(times)
    gaps = [(later - earlier).total_seconds() for earlier, later in zip(ordered, ordered[1:])]
    if not gaps:
        return None
    return float(statistics.median(gaps))


def farming_signals(session: Session, settings: Settings, now: datetime) -> list[dict]:
    """Accounts whose cadence, agreement, skips, or calibration look unusual.

    Monitoring only. Callers log the result. Nothing here changes weight,
    eligibility, or assignment.
    """
    del settings
    qualities = _quality_map(session)
    flagged: list[dict] = []
    people = session.scalars(
        select(Contributor)
        .where(Contributor.merged_into_id.is_(None))
        .order_by(Contributor.id)
        .execution_options(yield_per=_STREAM)
    )
    for person in people:
        contributor_id = person.id
        quality = qualities.get(contributor_id)
        public_times = []
        rows = session.execute(
            select(Submission.created_at, Item.is_hidden_test)
            .join(Item, Item.id == Submission.item_id)
            .where(
                Submission.contributor_id == contributor_id,
                Submission.voided_at.is_(None),
            )
            .order_by(Submission.created_at)
            .execution_options(yield_per=_STREAM)
        )
        for created_at, hidden in rows:
            if hidden:
                continue
            public_times.append(created_at)
        signals: list[str] = []
        median_gap = _median_gap_seconds(public_times)
        if (
            median_gap is not None
            and len(public_times) >= FAST_CADENCE_MIN_SUBMISSIONS
            and median_gap < FAST_CADENCE_SECONDS
        ):
            signals.append("fast_cadence")
        volume = quality.submission_count if quality is not None else len(public_times)
        agreement = quality.consensus_agreement_rate if quality is not None else None
        agreed_items = quality.consensus_items if quality is not None else 0
        if volume >= HIGH_VOLUME and agreement is not None and agreed_items >= AGREEMENT_MIN_ITEMS and agreement < LOW_AGREEMENT:
            signals.append("high_volume_low_agreement")
        skip_rate = quality.skip_rate if quality is not None else None
        lease_count = quality.lease_count if quality is not None else 0
        if skip_rate is not None and lease_count >= HIGH_SKIP_MIN_LEASES and skip_rate >= HIGH_SKIP_RATE:
            signals.append("high_skip_rate")
        test_total = int(person.test_total or 0)
        test_correct = int(person.test_correct or 0)
        if test_total >= CALIBRATION_MIN_SCORED and (test_correct / test_total) < CALIBRATION_FAIL_RATE:
            signals.append("calibration_failure")
        if not signals:
            session.expire(person)
            continue
        login = person.github_login or person.x_username or person.id
        row = {
            "contributor_id": contributor_id,
            "login": login,
            "signals": signals,
            "median_gap_seconds": median_gap,
            "submission_count": volume,
            "consensus_agreement_rate": agreement,
            "skip_rate": skip_rate,
            "test_correct": test_correct,
            "test_total": test_total,
        }
        flagged.append(row)
        logger.warning(
            "farming_signal contributor_id=%s login=%s signals=%s",
            contributor_id,
            login,
            ",".join(signals),
        )
        session.expire(person)
    flagged.sort(key=lambda row: (-len(row["signals"]), row["login"] or ""))
    return flagged


def agreed_confirmed_checks(session: Session, contributor_id: str) -> int:
    """Confirmed checks whose fingerprint and label match the stored consensus."""
    return agreed_confirmed_checks_map(session, [contributor_id]).get(contributor_id, 0)


def agreed_confirmed_checks_map(session: Session, contributor_ids) -> dict[str, int]:
    """Batch version of ``agreed_confirmed_checks`` for the quality leaderboard."""
    from publicpapers.service import consensus_fingerprint, consensus_label

    ids = [contributor_id for contributor_id in contributor_ids if contributor_id]
    counts = {contributor_id: 0 for contributor_id in ids}
    if not ids:
        return counts
    rows = list(
        session.scalars(
            select(Submission).where(
                Submission.contributor_id.in_(ids),
                Submission.voided_at.is_(None),
                Submission.in_confirmed_result.is_(True),
            )
        )
    )
    item_ids = {row.item_id for row in rows}
    items = {
        row.id: row
        for row in session.scalars(select(Item).where(Item.id.in_(item_ids)))
    } if item_ids else {}
    paper_ids = {item.paper_id for item in items.values()}
    papers = {
        row.id: row
        for row in session.scalars(select(Paper).where(Paper.id.in_(paper_ids)))
    } if paper_ids else {}
    for submission in rows:
        item = items.get(submission.item_id)
        if item is None or item.is_hidden_test or item.confirmed_at is None:
            continue
        paper = papers.get(item.paper_id)
        if paper is None or paper.source == "calibration" or not paper.public:
            continue
        if (
            consensus_fingerprint(submission) == item.confirmed_fingerprint
            and consensus_label(submission, item) == item.confirmed_label
        ):
            counts[submission.contributor_id] = counts.get(submission.contributor_id, 0) + 1
    return counts


def apply_quality_leaderboard(session: Session, rows: list[dict], settings: Settings) -> list[dict]:
    """Re-rank confirmed, agreed work. Raw submission volume earns 0 points.

    Score = agreed confirmed checks * 10 * agreement factor
          + papers helped * 25
          + Layer 2 consensus reviews * 45
          + accepted questions * 20
          + discovery findings * 40
          + public leads * 75
    Agreement factor is 1.0 until 5 consensus items, then 0.25 + 0.75 * rate.
    """
    qualities = _quality_map(session)
    people = {
        (row.github_login or row.x_username): row
        for row in session.scalars(select(Contributor).where(Contributor.merged_into_id.is_(None)))
    }
    agreed_map = agreed_confirmed_checks_map(
        session,
        [person.id for person in people.values()],
    )
    rescored = []
    for row in rows:
        person = people.get(row.get("login"))
        quality = qualities.get(person.id) if person is not None else None
        agreed = agreed_map.get(person.id, 0) if person is not None else 0
        factor = agreement_factor(
            quality.consensus_agreement_rate if quality is not None else None,
            quality.consensus_items if quality is not None else 0,
        )
        score = (
            int(round(agreed * 10 * factor))
            + int(row.get("papers_helped") or 0) * int(settings.leaderboard_paper_helped_points)
            + int(row.get("layer2_consensus_reviews") or 0)
            * (
                int(settings.leaderboard_layer2_review_points)
                + int(settings.leaderboard_layer2_consensus_points)
            )
            + int(row.get("raised_questions") or 0) * int(settings.leaderboard_raised_question_points)
            + int(row.get("discovery_findings") or 0) * int(settings.leaderboard_discovery_finding_points)
            + int(row.get("public_leads") or 0) * int(settings.leaderboard_public_lead_points)
        )
        updated = dict(row)
        updated["agreed_confirmed_checks"] = agreed
        updated["agreement_rate"] = quality.consensus_agreement_rate if quality is not None else None
        updated["score"] = score
        updated["rank_view"] = "quality"
        rescored.append(updated)
    rescored.sort(
        key=lambda row: (
            -int(row["score"]),
            -int(row.get("agreed_confirmed_checks") or 0),
            row.get("login") or "",
        )
    )
    return rescored


def quality_report_rows(session: Session) -> list[dict]:
    rows = []
    qualities = list(session.scalars(select(ContributorQuality)))
    people = {
        row.id: row
        for row in session.scalars(select(Contributor).where(Contributor.id.in_([q.contributor_id for q in qualities])))
    } if qualities else {}
    for quality in qualities:
        person = people.get(quality.contributor_id)
        rows.append(
            {
                "contributor_id": quality.contributor_id,
                "login": (person.github_login or person.x_username) if person is not None else None,
                "consensus_items": quality.consensus_items,
                "consensus_agreed": quality.consensus_agreed,
                "consensus_agreement_rate": quality.consensus_agreement_rate,
                "skip_count": quality.skip_count,
                "lease_count": quality.lease_count,
                "skip_rate": quality.skip_rate,
                "not_applicable_count": quality.not_applicable_count,
                "submission_count": quality.submission_count,
                "updated_at": quality.updated_at.isoformat() if quality.updated_at else None,
            }
        )
    rows.sort(key=lambda row: row["login"] or row["contributor_id"])
    return rows
