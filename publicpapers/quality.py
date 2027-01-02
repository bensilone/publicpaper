"""Contributor consensus agreement, skip rates, and farming signals.

Stored agreement feeds the combined reliability factor used in touch
weights. PUBLICPAPERS_AGREEMENT_WEIGHTING is unused. Farming signals are
monitoring only: they never apply an automatic penalty.
"""

from __future__ import annotations

import logging
import statistics
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.labels import grimmer_inconclusive_note
from publicpapers.models import Contributor, ContributorQuality, Item, JobWatermark, Lease, Paper, Submission
from publicpapers.scoring import agreement_factor

logger = logging.getLogger("publicpapers")

QUALITY_VIEW_WATERMARK = "quality_view"
# Version 2 counts decisive agreeing votes. Scoring applies agreement only
# after AGREEMENT_FACTOR_MIN_ITEMS (20) counted items.
AGREEMENT_STATS_VERSION = 2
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


def apply_agreement_weight(weight: float, quality: ContributorQuality | None, settings: Settings) -> float:
    """Unused. Combined reliability is applied in touch_weight."""
    del quality, settings
    return weight


def _stamp(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def agreement_is_current(quality: ContributorQuality | None) -> bool:
    if quality is None or quality.agreement_version != AGREEMENT_STATS_VERSION:
        return False
    # An older revision rewrites updated_at without updating the version marker.
    return (
        quality.agreement_version_at is not None
        and _stamp(quality.agreement_version_at) == _stamp(quality.updated_at)
    )


def agreement_from_quality(quality: ContributorQuality | None) -> tuple[float | None, int]:
    """Current agreement only. Missing or old statistics use neutral agreement."""
    if not agreement_is_current(quality):
        return None, 0
    return quality.consensus_agreement_rate, int(quality.consensus_items or 0)


def agreement_weight_inputs(quality: ContributorQuality | None) -> dict:
    """Shared guard for consensus, submissions, and other contribution weights."""
    if not agreement_is_current(quality):
        return {"agreement_rate": None, "agreement_items": 0, "agreement_unavailable": True}
    return {
        "agreement_rate": quality.consensus_agreement_rate,
        "agreement_items": int(quality.consensus_items or 0),
        "agreement_unavailable": False,
    }


def _outdated_quality():
    return or_(
        ContributorQuality.agreement_version.is_(None),
        ContributorQuality.agreement_version != AGREEMENT_STATS_VERSION,
        ContributorQuality.agreement_version_at.is_(None),
        ContributorQuality.agreement_version_at != ContributorQuality.updated_at,
    )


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
    """True: confirmation weights always use stored agreement."""
    del session, settings
    return True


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
    outdated = select(ContributorQuality.contributor_id).where(_outdated_quality())
    return submitted.union(confirmed, leased, missing, outdated)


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


def _refresh_one_contributor(
    session: Session,
    settings: Settings,
    now: datetime,
    contributor_id: str,
) -> None:
    from publicpapers.service import consensus_fingerprint, consensus_label

    session.flush()
    skip_count, closed = _lease_counts(session, contributor_id, now)
    latest_ids = _latest_submission_ids(session, contributor_id)
    agreed = 0
    counted = 0
    na_count = 0
    public_submissions = 0
    submission_ids = list(latest_ids.values())
    # Load bounded batches instead of querying submission, item, and paper
    # separately for every item. Only selected columns are read.
    for offset in range(0, len(submission_ids), 500):
        rows = session.execute(
            select(
                Submission.extraction,
                Submission.server_label,
                Submission.server_evidence,
                Submission.fingerprint,
                Submission.bot_label,
                Submission.label_amendments,
                Item.kind,
                Item.confirmed_at,
                Item.confirmed_fingerprint,
                Item.confirmed_label,
            )
            .join(Item, Item.id == Submission.item_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(
                Submission.contributor_id == contributor_id,
                Submission.id.in_(submission_ids[offset : offset + 500]),
                Item.is_hidden_test.is_(False),
                or_(Paper.source.is_(None), Paper.source != "calibration"),
            )
        )
        for row in rows:
            item = SimpleNamespace(kind=row.kind)
            label = consensus_label(row, item)
            public_submissions += 1
            evidence = row.server_evidence if isinstance(row.server_evidence, dict) else None
            if label == "not_applicable" and grimmer_inconclusive_note(evidence):
                continue
            if label == "not_applicable":
                na_count += 1
            if row.confirmed_at is None:
                continue
            counted += 1
            same_print = consensus_fingerprint(row) == row.confirmed_fingerprint
            same_label = label == row.confirmed_label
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
    row.agreement_version = AGREEMENT_STATS_VERSION
    row.agreement_version_at = now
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
    skip_ids: set[str] | None = None,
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
    selected = 0
    for contributor_id in session.scalars(statement.execution_options(yield_per=_STREAM)):
        selected += 1
        if not skip_ids or contributor_id not in skip_ids:
            _refresh_one_contributor(session, settings, now, contributor_id)
        else:
            last_id = contributor_id
            continue
        last_id = contributor_id
        written += 1
    finished = limit is None or selected < int(limit)
    if progress is not None:
        progress["last_id"] = last_id
        progress["finished"] = finished
        progress["written"] = written
    return written


def refresh_all_agreement(session: Session, settings: Settings, now: datetime) -> int:
    """Recompute every contributor, committing each one. Safe to rerun."""
    contributor_ids = list(session.scalars(select(Contributor.id).order_by(Contributor.id)))
    written = 0
    for contributor_id in contributor_ids:
        _refresh_one_contributor(session, settings, now, contributor_id)
        session.commit()
        written += 1
    return written


def outdated_agreement_contributors(session: Session) -> list[str]:
    """Contributors with no quality row or with statistics from older rules."""
    return list(
        session.scalars(
            select(Contributor.id)
            .outerjoin(ContributorQuality, ContributorQuality.contributor_id == Contributor.id)
            .where(
                Contributor.merged_into_id.is_(None),
                or_(ContributorQuality.contributor_id.is_(None), _outdated_quality()),
            )
            .order_by(Contributor.id)
        )
    )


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

    Score = agreed confirmed items * 10 * agreement factor
          + papers helped * 25
          + Layer 2 consensus reviews * 45
          + accepted questions * 20
          + discovery findings * 40
          + public leads * 75
    Agreement factor is 1.0 until 20 items, 1.0 at 70% agreement or higher,
    and below 70% is 0.25 + 0.75 * rate.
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
