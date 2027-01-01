"""Metadata suggestions. A suggestion does not edit an item.

Other contributors see it as a metadata check in ordinary assignment and
vote agree, disagree, or unsure. The suggester does not vote and is not
assigned that check, or the flagged item, again. A change is stored only
after enough agreement. It does not alter check verdicts. The word fraud
is not used.
"""

from __future__ import annotations

import re
import secrets
from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.fields import FIELDS
from publicpapers.models import (
    ClusterFlag,
    Contributor,
    CorpusPaper,
    Item,
    Lease,
    MetadataChange,
    MetadataSuggestion,
    MetadataVote,
    Paper,
)
from publicpapers.identity import account_created_at
from publicpapers.scoring import (
    Person,
    Touch,
    cap_young_account_weights,
    touch_weight,
    young_account_ids,
)

METADATA_CHECK_KIND = "metadata_check"
SUGGESTION_KINDS = ("wrong_field", "wrong_kind", "garbled_text", "duplicate", "retracted")
VOTES = ("agree", "disagree", "unsure")
# Kinds a wrong_kind suggestion may propose. metadata_check is an assignment
# kind, not a kind an item can be changed into.
PROPOSABLE_KINDS = ("statistic", "table", "reference", "code_consistency")
_VALUE_KINDS = {"wrong_field", "wrong_kind", "duplicate"}
_PLACEHOLDERS = {"probe", "test", "n/a", "na", "none", "x"}
_DOI = re.compile(r"\b10\.\d{4,9}/\S+", re.I)
_URL = re.compile(r"https?://\S+", re.I)
_OPENALEX = re.compile(r"https?://openalex\.org/[A-Za-z]\d+|\b[WACS]\d{6,}\b", re.I)
_MIN_TEXT = 20


def _service():
    from publicpapers import service

    return service


def suggester_blocked_item_ids(session: Session, contributor_id: str) -> set[str]:
    """Items this account suggested, and the checks those suggestions opened.

    The block stays after the suggestion is applied or rejected, including
    after a field change.
    """
    rows = session.scalars(
        select(MetadataSuggestion).where(MetadataSuggestion.suggester_id == contributor_id)
    )
    blocked: set[str] = set()
    for row in rows:
        blocked.add(row.item_id)
        if row.check_item_id:
            blocked.add(row.check_item_id)
    return blocked


def voted_check_item_ids(session: Session, contributor_id: str) -> set[str]:
    """Metadata checks this account already voted on."""
    rows = session.scalars(
        select(MetadataSuggestion.check_item_id)
        .join(MetadataVote, MetadataVote.suggestion_id == MetadataSuggestion.id)
        .where(
            MetadataVote.contributor_id == contributor_id,
            MetadataSuggestion.check_item_id.is_not(None),
        )
    )
    return {row for row in rows if row}


def assignment_metadata(session: Session, item: Item) -> dict | None:
    """What the assigned checker needs. The suggester is not named."""
    if item.kind != METADATA_CHECK_KIND:
        return None
    suggestion = session.scalar(
        select(MetadataSuggestion).where(MetadataSuggestion.check_item_id == item.id)
    )
    if suggestion is None:
        return None
    paper = session.get(Paper, suggestion.paper_id)
    target = session.get(Item, suggestion.item_id)
    return {
        "suggestion_id": suggestion.id,
        "kind": suggestion.kind,
        "proposed_value": suggestion.proposed_value,
        "reason": suggestion.reason,
        "evidence": suggestion.evidence,
        "current_field": None if paper is None else paper.field,
        "current_kind": None if target is None else target.kind,
        "vote_with": "POST /api/metadata-votes",
    }


def metadata_history(session: Session, item_id: str) -> dict:
    """Applied changes only. Open suggestions and votes are not included."""
    service = _service()
    token = item_id.strip().lower().rstrip("/")
    if len(token) != 36 and len(token) < 8:
        raise service.ApiError(404, "item_not_found", "No item has that id.")
    try:
        item = service.resolve_by_prefix(session, Item, token, "item")
    except service.ApiError as exc:
        if exc.code == "ambiguous_id":
            raise service.ApiError(409, "ambiguous_id", f"Prefix {item_id} matches more than one item.") from exc
        raise service.ApiError(404, "item_not_found", "No item has that id.") from exc
    rows = session.scalars(
        select(MetadataChange)
        .where(
            or_(
                MetadataChange.item_id == item.id,
                and_(MetadataChange.item_id.is_(None), MetadataChange.paper_id == item.paper_id),
            )
        )
        .order_by(MetadataChange.applied_at)
    )
    return {
        "item_id": item.id,
        "changes": [_change_public(row) for row in rows],
    }


def list_metadata_suggestions(session: Session, item_id: str) -> dict:
    """Suggestions on one item. Logins only where history already publishes them."""
    service = _service()
    item = _load_item(session, item_id)
    rows = list(
        session.scalars(
            select(MetadataSuggestion)
            .where(MetadataSuggestion.item_id == item.id)
            .order_by(MetadataSuggestion.created_at)
        )
    )
    suggestion_ids = [row.id for row in rows]
    counts: dict[str, dict[str, int]] = {}
    if suggestion_ids:
        grouped = session.execute(
            select(MetadataVote.suggestion_id, MetadataVote.vote, func.count())
            .where(MetadataVote.suggestion_id.in_(suggestion_ids))
            .group_by(MetadataVote.suggestion_id, MetadataVote.vote)
        ).all()
        for suggestion_id, vote, count in grouped:
            counts.setdefault(suggestion_id, {})[vote] = int(count)
    body = []
    for row in rows:
        tally = counts.get(row.id, {})
        entry = {
            "suggestion_id": row.id,
            "kind": row.kind,
            "status": row.status,
            "proposed_value": row.proposed_value,
            "agree": tally.get("agree", 0),
            "disagree": tally.get("disagree", 0),
            "unsure": tally.get("unsure", 0),
            "created_at": service.as_utc(row.created_at).isoformat(),
            "closed_at": None if row.resolved_at is None else service.as_utc(row.resolved_at).isoformat(),
        }
        if row.status == "applied":
            suggester = session.get(Contributor, row.suggester_id)
            from publicpapers.identity import display_login

            entry["suggester"] = None if suggester is None else display_login(suggester)
        body.append(entry)
    return {"item_id": item.id, "suggestions": body}


def _change_public(row: MetadataChange) -> dict:
    service = _service()
    source = row.source or ("reclassify" if row.suggestion_id is None else "consensus")
    body = {
        "source": source,
        "kind": row.kind,
        "old_value": row.old_value,
        "new_value": row.new_value,
        "suggester": row.suggester_login,
        "confirmers": row.confirmer_count,
        "applied_at": service.as_utc(row.applied_at).isoformat(),
    }
    if row.suggestion_id:
        body["suggestion_id"] = row.suggestion_id
        body["suggested_at"] = service.as_utc(row.suggested_at).isoformat()
    return body


def note_reclassified_field(session: Session, paper: Paper | None, old: str, new: str, *, corpus=None) -> None:
    """Record one automated field move and close a matching open suggestion.

    A no-op (old == new) writes nothing. A corpus row with no opened paper is
    recorded too, with paper_id empty and corpus_id set. A consensus override
    is not passed here.
    """
    if old == new or (paper is None and corpus is None):
        return
    service = _service()
    now = service.utcnow()
    session.add(
        MetadataChange(
            id=service.new_id(),
            item_id=None,
            paper_id=None if paper is None else paper.id,
            corpus_id=None if corpus is None else corpus.id,
            suggestion_id=None,
            kind="wrong_field",
            old_value=old,
            new_value=new,
            suggester_login=None,
            confirmer_count=0,
            suggested_at=now,
            applied_at=now,
            source="reclassify",
        )
    )
    if paper is not None:
        _close_open_field_suggestions(session, paper.id, new, now)


def close_satisfied_field_suggestions(session: Session) -> int:
    """Close open wrong_field suggestions whose proposed value is already the paper field.

    A previous reclassify may have moved the field before this check existed.
    A second call closes nothing.
    """
    service = _service()
    now = service.utcnow()
    rows = list(
        session.scalars(
            select(MetadataSuggestion).where(
                MetadataSuggestion.kind == "wrong_field",
                MetadataSuggestion.status == "open",
            )
        )
    )
    closed = 0
    for row in rows:
        # The session does not autoflush. A suggestion closed earlier in this
        # run is still "open" in the database, but the loaded object is not.
        if row.status != "open":
            continue
        paper = session.get(Paper, row.paper_id)
        if paper is None or paper.field != (row.proposed_value or ""):
            continue
        _mark_reclassified(session, row, now)
        closed += 1
    return closed


def _close_open_field_suggestions(session: Session, paper_id: str, new: str, now) -> None:
    rows = session.scalars(
        select(MetadataSuggestion).where(
            MetadataSuggestion.paper_id == paper_id,
            MetadataSuggestion.kind == "wrong_field",
            MetadataSuggestion.status == "open",
            MetadataSuggestion.proposed_value == new,
        )
    )
    for row in rows:
        _mark_reclassified(session, row, now)


def _mark_reclassified(session: Session, row: MetadataSuggestion, now) -> None:
    row.status = "reclassified"
    row.resolved_at = now
    row.reject_reason = "reclassify"
    _retire_check(session, row, now)


def suggest_metadata(
    session: Session,
    settings: Settings,
    contributor: Contributor,
    item_id: str,
    *,
    kind: str,
    proposed_value: str | None,
    reason: str,
    evidence: str,
) -> dict:
    """Record a suggestion, or turn a duplicate open suggestion into an agree vote.

    The item's field, kind, text, and verdict are left as they are.
    """
    service = _service()
    item = _load_item(session, item_id)
    if item.kind == METADATA_CHECK_KIND or item.is_hidden_test:
        raise service.ApiError(404, "item_not_found", "No item has that id.")
    _require_lease(session, contributor, item)
    kind_name = _clean_kind(kind)
    proposed = _clean_proposed(session, item, kind_name, proposed_value)
    reason_text = _clean_reason(reason)
    evidence_text = _clean_evidence(evidence)
    _require_track_record(session, settings, contributor)
    now = service.utcnow()
    existing = session.scalar(
        select(MetadataSuggestion).where(
            MetadataSuggestion.item_id == item.id,
            MetadataSuggestion.kind == kind_name,
            MetadataSuggestion.status == "open",
        )
    )
    if existing is not None:
        if existing.suggester_id == contributor.id or existing.proposed_value != proposed:
            raise service.ApiError(
                409,
                "suggestion_open",
                "This account already has an open suggestion of that kind on this item."
                if existing.suggester_id == contributor.id
                else "An open suggestion of that kind on this item proposes a different value.",
            )
        vote = _add_vote(session, existing, contributor, "agree", now)
        status = resolve_suggestion(session, settings, existing, now)
        return {
            "suggestion_id": existing.id,
            "merged_into": existing.id,
            "status": status,
            "kind": existing.kind,
            "recorded": "agree",
            "vote_id": vote.id,
            "applied": status == "applied",
        }
    _require_daily_cap(session, settings, contributor, now)
    suggestion = MetadataSuggestion(
        id=service.new_id(),
        item_id=item.id,
        paper_id=item.paper_id,
        suggester_id=contributor.id,
        check_item_id=None,
        kind=kind_name,
        proposed_value=proposed,
        reason=reason_text,
        evidence=evidence_text,
        evidence_ref=parse_evidence_ref(evidence_text),
        status="open",
        created_at=now,
        resolved_at=None,
    )
    session.add(suggestion)
    session.flush()
    suggestion.check_item_id = _open_check_item(session, suggestion, item)
    session.flush()
    return {
        "suggestion_id": suggestion.id,
        "status": "open",
        "kind": suggestion.kind,
        "recorded": "suggestion",
        "evidence_ref": suggestion.evidence_ref,
        "applied": False,
    }


def withdraw_suggestion(
    session: Session,
    contributor: Contributor | None,
    item_id: str,
    suggestion_id: str,
    *,
    reason: str | None = None,
    admin: bool = False,
) -> dict:
    """Close an open suggestion without deleting it. Its check leaves the pool.

    The suggester may withdraw their own open suggestion. An admin withdraw
    passes ``admin`` and a reason. Votes on a withdrawn suggestion are not
    counted. Withdrawn rows do not use the daily cap and are not history.
    """
    service = _service()
    item = _load_item(session, item_id) if item_id else None
    try:
        suggestion = service.resolve_by_prefix(session, MetadataSuggestion, suggestion_id.strip().lower(), "suggestion")
    except service.ApiError as exc:
        if exc.code == "ambiguous_id":
            raise service.ApiError(409, "ambiguous_id", f"Prefix {suggestion_id} matches more than one suggestion.") from exc
        raise service.ApiError(404, "suggestion_not_found", "No suggestion has that id.") from exc
    if item is not None and suggestion.item_id != item.id:
        raise service.ApiError(404, "suggestion_not_found", "No suggestion has that id.")
    if not admin and (contributor is None or suggestion.suggester_id != contributor.id):
        raise service.ApiError(403, "not_suggester", "Only the account that suggested this can withdraw it.")
    if suggestion.status != "open":
        raise service.ApiError(409, "suggestion_closed", "That suggestion is no longer open.")
    if not admin:
        note = None
        code = "withdrawn"
    else:
        note = (reason or "").strip()
        if not note:
            raise service.ApiError(422, "bad_reason", "A withdraw reason is required.")
        code = "admin"
    now = service.utcnow()
    suggestion.status = "withdrawn"
    suggestion.resolved_at = now
    suggestion.reject_reason = code
    suggestion.withdraw_reason = note
    _retire_check(session, suggestion, now)
    return {"suggestion_id": suggestion.id, "status": "withdrawn"}


def cast_metadata_vote(
    session: Session,
    settings: Settings,
    contributor: Contributor,
    *,
    lease_id: str,
    vote: str,
) -> dict:
    """Record one vote on the metadata check this lease assigned. Not a submission."""
    service = _service()
    choice = (vote or "").strip().lower()
    if choice not in VOTES:
        raise service.ApiError(422, "bad_vote", "vote must be agree, disagree, or unsure.")
    now = service.utcnow()
    lease = session.get(Lease, lease_id)
    if lease is None or lease.contributor_id != contributor.id:
        raise service.ApiError(404, "lease_not_found", "That lease is not open for this account.")
    if lease.submitted_at is not None:
        raise service.ApiError(409, "lease_already_submitted", "This lease was already submitted.")
    if lease.released_at is not None:
        raise service.ApiError(409, "lease_already_released", "This lease was already released.")
    if service.as_utc(lease.expires_at) <= now:
        raise service.ApiError(409, "lease_expired", "This lease has expired.")
    item = session.get(Item, lease.item_id)
    if item is None or item.kind != METADATA_CHECK_KIND:
        raise service.ApiError(
            422,
            "not_a_metadata_check",
            "This lease is not a metadata check. Send the check to POST /api/submissions.",
        )
    suggestion = session.scalar(
        select(MetadataSuggestion).where(MetadataSuggestion.check_item_id == item.id)
    )
    if suggestion is None or suggestion.status != "open":
        raise service.ApiError(409, "suggestion_closed", "That metadata check is no longer open.")
    if suggestion.suggester_id == contributor.id:
        raise service.ApiError(403, "suggester_cannot_vote", "The suggesting account does not vote on its own suggestion.")
    stored = _add_vote(session, suggestion, contributor, choice, now)
    lease.submitted_at = now
    status = resolve_suggestion(session, settings, suggestion, now)
    return {
        "suggestion_id": suggestion.id,
        "vote": stored.vote,
        "status": status,
        "applied": status == "applied",
    }


def resolve_open_suggestions(
    session: Session,
    settings: Settings,
    *,
    limit: int | None = None,
    after_id: str | None = None,
    deadline: float | None = None,
    progress: dict | None = None,
) -> int:
    """Apply or reject open suggestions. A second call changes nothing."""
    import time

    query = select(MetadataSuggestion.id).where(MetadataSuggestion.status == "open").order_by(MetadataSuggestion.id)
    if after_id:
        query = query.where(MetadataSuggestion.id > after_id)
    if limit is not None:
        query = query.limit(max(0, int(limit)))
    rows = list(session.scalars(query))
    resolved = 0
    last_id = after_id or ""
    finished = True
    batch: list[str] = []
    for suggestion_id in rows:
        if deadline is not None and time.perf_counter() >= deadline:
            finished = False
            break
        batch.append(suggestion_id)
        last_id = suggestion_id
    if batch:
        resolved = resolve_suggestions(session, settings, batch)
    if progress is not None:
        if not rows:
            progress["last_id"] = ""
            progress["finished"] = True
        else:
            progress["finished"] = bool(finished and (limit is None or len(rows) < limit))
            progress["last_id"] = "" if progress["finished"] else last_id
    return resolved


def resolve_suggestions(session: Session, settings: Settings, suggestion_ids: list[str]) -> int:
    """Resolve only the named suggestions. Other open rows stay untouched."""
    if not suggestion_ids:
        return 0
    service = _service()
    now = service.utcnow()
    changed = 0
    rows = list(
        session.scalars(
            select(MetadataSuggestion).where(
                MetadataSuggestion.id.in_(suggestion_ids),
                MetadataSuggestion.status == "open",
            )
        )
    )
    for suggestion in rows:
        before = suggestion.status
        resolve_suggestion(session, settings, suggestion, now)
        if suggestion.status != before:
            changed += 1
    return changed


def resolve_suggestion(session: Session, settings: Settings, suggestion: MetadataSuggestion, now) -> str:
    """Agree when 5 accounts agree and agreement is at least 0.8.

    Unsure does not enter the ratio. A disagreeing share that is already
    past that bar, once five accounts have taken a side, rejects the
    suggestion. An open suggestion also rejects when it times out.
    Weights follow the same touch weight as findings. The suggester is omitted.
    """
    if suggestion.status != "open":
        return suggestion.status
    service = _service()
    if service.as_utc(suggestion.created_at) + timedelta(days=settings.metadata_timeout_days) <= now:
        return _reject(session, suggestion, "timeout", now)
    agrees, disagrees = _weighted_sides(session, settings, suggestion, now)
    agree_n = len(agrees)
    disagree_n = len(disagrees)
    decisive = agree_n + disagree_n
    agree_weight = sum(agrees)
    ratio = (agree_n / decisive) if decisive else 0.0
    if (
        agree_n >= settings.metadata_agree_touches
        and ratio + 1e-9 >= settings.metadata_agree_ratio
        and agree_weight + 1e-9 >= settings.clean_pass_weight
    ):
        return _apply(session, suggestion, agree_n, now)
    if decisive >= settings.metadata_agree_touches and ratio + 1e-9 < settings.metadata_agree_ratio:
        return _reject(session, suggestion, "disagreement", now)
    return "open"


def suggestion_counts(session: Session, contributor_id: str) -> tuple[int, int]:
    rows = list(
        session.scalars(
            select(MetadataSuggestion).where(
                MetadataSuggestion.suggester_id == contributor_id,
                MetadataSuggestion.status.in_(("applied", "rejected")),
            )
        )
    )
    accepted = sum(1 for row in rows if row.status == "applied")
    rejected = sum(1 for row in rows if row.status == "rejected")
    return accepted, rejected


def metadata_vote_weight(session: Session, settings: Settings, contributor: Contributor, now) -> float:
    """Finding touch weight, or 0.5 after a weak suggestion record.

    Below the acceptance floor the account cannot suggest. That check is
    separate. A reviewed-abuse account still has weight 0 from touch_weight;
    this function does not zero clusters itself. Callers pass the finding
    weight in, then cap it.
    """
    from publicpapers.quality import agreement_weight_inputs, quality_for

    base = touch_weight(
        github_created_at=account_created_at(contributor),
        now=now,
        test_correct=contributor.test_correct,
        test_total=contributor.test_total,
        clustered=False,
        **agreement_weight_inputs(quality_for(session, contributor.id)),
    )
    accepted, rejected = suggestion_counts(session, contributor.id)
    resolved = accepted + rejected
    if resolved < settings.metadata_history_min:
        return base
    rate = accepted / resolved
    if rate < settings.metadata_weight_rate:
        return min(base, 0.5)
    return base


def _weighted_sides(session: Session, settings: Settings, suggestion: MetadataSuggestion, now):
    votes = list(
        session.scalars(select(MetadataVote).where(MetadataVote.suggestion_id == suggestion.id))
    )
    latest: dict[str, MetadataVote] = {}
    for vote in votes:
        if vote.contributor_id == suggestion.suggester_id:
            continue
        previous = latest.get(vote.contributor_id)
        if previous is None or vote.created_at >= previous.created_at:
            latest[vote.contributor_id] = vote
    agrees: list[float] = []
    disagrees: list[float] = []
    voters: list[Contributor] = []
    for vote in latest.values():
        contributor = session.get(Contributor, vote.contributor_id)
        if contributor is not None:
            voters.append(contributor)
    service = _service()
    reviewed = set()
    for flag in session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id == suggestion.paper_id)):
        if flag.reason == "new_account_cluster" and flag.reviewed_abuse:
            reviewed.update(flag.contributor_ids or [])
    by_id = {contributor.id: contributor for contributor in voters}
    pending: list[tuple[str, str, float]] = []
    people: list[Person] = []
    for vote in latest.values():
        contributor = by_id.get(vote.contributor_id)
        if contributor is None or contributor.id in reviewed:
            continue
        weight = metadata_vote_weight(session, settings, contributor, now)
        if weight <= 0:
            continue
        pending.append((contributor.id, vote.vote, weight))
        people.append(
            Person(
                contributor.id,
                account_created_at(contributor),
                service.as_utc(contributor.created_at),
            )
        )
    young_ids = young_account_ids(
        people,
        now=now,
        new_account_age=timedelta(days=settings.new_account_days),
    )
    capped = cap_young_account_weights(
        [
            Touch(
                contributor_id=contributor_id,
                fingerprint="metadata",
                label=vote,
                weight=weight,
                quote="",
                evidence={},
                created_at=now,
            )
            for contributor_id, vote, weight in pending
        ],
        young_ids,
        settings.young_account_item_weight_cap,
    )
    for touch in capped:
        if touch.label == "agree":
            agrees.append(touch.weight)
        elif touch.label == "disagree":
            disagrees.append(touch.weight)
    return agrees, disagrees


def _apply(session: Session, suggestion: MetadataSuggestion, confirmers: int, now) -> str:
    service = _service()
    item = session.get(Item, suggestion.item_id)
    paper = session.get(Paper, suggestion.paper_id)
    suggester = session.get(Contributor, suggestion.suggester_id)
    old_value, new_value = _effect(session, suggestion, item, paper)
    suggestion.status = "applied"
    suggestion.resolved_at = now
    suggestion.reject_reason = None
    from publicpapers.identity import display_login

    login = display_login(suggester) if suggester is not None else ""
    session.add(
        MetadataChange(
            id=service.new_id(),
            item_id=suggestion.item_id,
            paper_id=suggestion.paper_id,
            suggestion_id=suggestion.id,
            kind=suggestion.kind,
            old_value=old_value,
            new_value=new_value,
            suggester_login=login,
            confirmer_count=confirmers,
            suggested_at=suggestion.created_at,
            applied_at=now,
            source="consensus",
        )
    )
    _retire_check(session, suggestion, now)
    return "applied"


def _effect(session: Session, suggestion: MetadataSuggestion, item: Item | None, paper: Paper | None) -> tuple[str | None, str | None]:
    """Apply the metadata change. Check verdicts and submissions stay."""
    if suggestion.kind == "wrong_field" and paper is not None:
        old = paper.field
        new = suggestion.proposed_value or old
        paper.field = new
        paper.field_override = new
        for row in session.scalars(select(CorpusPaper).where(CorpusPaper.paper_id == paper.id)):
            row.field = new
            row.field_override = new
        return old, new
    if suggestion.kind == "wrong_kind" and item is not None:
        old = item.kind
        new = suggestion.proposed_value or old
        # Unconfirmed items are assigned later under the new kind.
        # A confirmed verdict, and every submission, stays.
        if new in PROPOSABLE_KINDS:
            item.kind = new
        return old, item.kind
    if suggestion.kind == "garbled_text" and item is not None:
        item.needs_text_repair = True
        return None, "text_repair"
    if suggestion.kind == "duplicate" and item is not None:
        old = item.id
        new = suggestion.proposed_value
        item.duplicate_of = new
        return old, new
    if suggestion.kind == "retracted" and paper is not None:
        old = "true" if paper.retracted else "false"
        paper.retracted = True
        for row in session.scalars(select(CorpusPaper).where(CorpusPaper.paper_id == paper.id)):
            row.retracted = True
        return old, "true"
    return None, suggestion.proposed_value


def _reject(session: Session, suggestion: MetadataSuggestion, reason: str, now) -> str:
    suggestion.status = "rejected"
    suggestion.reject_reason = reason
    suggestion.resolved_at = now
    _retire_check(session, suggestion, now)
    return "rejected"


def _retire_check(session: Session, suggestion: MetadataSuggestion, now) -> None:
    if not suggestion.check_item_id:
        return
    check = session.get(Item, suggestion.check_item_id)
    if check is not None and check.retired_at is None:
        check.retired_at = now


def _open_check_item(session: Session, suggestion: MetadataSuggestion, item: Item) -> str:
    service = _service()
    paper = session.get(Paper, item.paper_id)
    field = paper.field if paper is not None else ""
    text = (
        "Metadata check. This is not a statistic, table, or reference. "
        "Vote agree, disagree, or unsure with POST /api/metadata-votes. "
        "Do not send this lease to POST /api/submissions. "
        f"Kind: {suggestion.kind}. "
        f"Proposed value: {suggestion.proposed_value or ''}. "
        f"Current field: {field}. Current kind: {item.kind}. "
        f"Reason: {suggestion.reason} "
        f"Evidence: {suggestion.evidence}"
    )
    check = Item(
        id=service.new_id(),
        paper_id=item.paper_id,
        kind=METADATA_CHECK_KIND,
        position=10_000,
        text=text,
        is_hidden_test=False,
        sample_key=secrets.randbelow(2_147_483_646) + 1,
    )
    session.add(check)
    session.flush()
    return check.id


def _add_vote(session: Session, suggestion: MetadataSuggestion, contributor: Contributor, vote: str, now) -> MetadataVote:
    service = _service()
    if contributor.id == suggestion.suggester_id:
        raise service.ApiError(403, "suggester_cannot_vote", "The suggesting account does not vote on its own suggestion.")
    existing = session.scalar(
        select(MetadataVote).where(
            MetadataVote.suggestion_id == suggestion.id,
            MetadataVote.contributor_id == contributor.id,
        )
    )
    if existing is not None:
        raise service.ApiError(409, "already_voted", "This account already voted on that suggestion.")
    row = MetadataVote(
        id=service.new_id(),
        suggestion_id=suggestion.id,
        contributor_id=contributor.id,
        vote=vote,
        created_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _load_item(session: Session, item_id: str) -> Item:
    service = _service()
    token = item_id.strip().lower().rstrip("/")
    if len(token) != 36 and len(token) < 8:
        raise service.ApiError(404, "item_not_found", "No item has that id.")
    try:
        return service.resolve_by_prefix(session, Item, token, "item")
    except service.ApiError as exc:
        if exc.code == "ambiguous_id":
            raise service.ApiError(409, "ambiguous_id", f"Prefix {item_id} matches more than one item.") from exc
        raise service.ApiError(404, "item_not_found", "No item has that id.") from exc


def _require_lease(session: Session, contributor: Contributor, item: Item) -> None:
    service = _service()
    now = service.utcnow()
    lease = session.scalar(
        select(Lease)
        .where(
            Lease.contributor_id == contributor.id,
            Lease.item_id == item.id,
            or_(
                Lease.submitted_at.is_not(None),
                and_(
                    Lease.released_at.is_(None),
                    Lease.submitted_at.is_(None),
                    Lease.expires_at > now,
                ),
            ),
        )
        .limit(1)
    )
    if lease is None:
        raise service.ApiError(
            403,
            "lease_required",
            "Suggest metadata only while you hold a lease for this item, or after you have submitted on that lease.",
        )


def _clean_kind(kind: str) -> str:
    service = _service()
    name = (kind or "").strip().lower()
    if name not in SUGGESTION_KINDS:
        names = ", ".join(SUGGESTION_KINDS)
        raise service.ApiError(422, "bad_suggestion_kind", f"kind must be one of: {names}.")
    return name


def _non_space_len(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _is_placeholder(text: str) -> bool:
    folded = re.sub(r"\s+", " ", text.strip().casefold())
    compact = re.sub(r"\s+", "", folded)
    if not compact:
        return True
    if len(set(compact)) == 1:
        return True
    words = folded.split(" ")
    return all(word in _PLACEHOLDERS for word in words)


def _clean_reason(reason: str) -> str:
    service = _service()
    text = (reason or "").strip()
    if not text:
        raise service.ApiError(422, "bad_reason", "A reason is required.")
    if len(text) > 500:
        raise service.ApiError(422, "bad_reason", "reason must be at most 500 characters.")
    if _non_space_len(text) < _MIN_TEXT:
        raise service.ApiError(422, "bad_reason", "reason must contain at least 20 characters that are not whitespace.")
    return text


def _clean_evidence(evidence: str) -> str:
    service = _service()
    text = (evidence or "").strip()
    if not text:
        raise service.ApiError(
            422,
            "evidence_required",
            "Evidence is required, such as an OpenAlex topic or a quote from the title or abstract.",
        )
    if len(text) > 2000:
        raise service.ApiError(422, "bad_evidence", "evidence must be at most 2000 characters.")
    if _non_space_len(text) < _MIN_TEXT or _is_placeholder(text):
        raise service.ApiError(
            422,
            "weak_evidence",
            "Evidence must be at least 20 non-whitespace characters and not a placeholder such as probe, test, n/a, none, or x. "
            "A DOI, URL, or OpenAlex id is useful and is stored when you include one.",
        )
    return text


def parse_evidence_ref(evidence: str) -> str | None:
    """First OpenAlex id, DOI, or URL in the evidence. None when absent."""
    openalex = _OPENALEX.search(evidence or "")
    if openalex:
        return openalex.group(0).rstrip(").,;")
    doi = _DOI.search(evidence or "")
    if doi:
        return doi.group(0).rstrip(").,;")
    url = _URL.search(evidence or "")
    if url:
        return url.group(0).rstrip(").,;")
    return None


def _clean_proposed(session: Session, item: Item, kind: str, proposed_value: str | None) -> str | None:
    service = _service()
    raw = "" if proposed_value is None else str(proposed_value).strip()
    if kind not in _VALUE_KINDS:
        if raw:
            raise service.ApiError(422, "bad_proposed_value", "proposed_value is only used for wrong_field, wrong_kind, and duplicate.")
        return None
    if not raw:
        raise service.ApiError(422, "bad_proposed_value", "proposed_value is required for this kind.")
    paper = session.get(Paper, item.paper_id)
    if kind == "wrong_field":
        field = raw.casefold()
        if field not in FIELDS:
            names = ", ".join(FIELDS)
            raise service.ApiError(422, "bad_field", f"proposed_value must be one of: {names}.")
        if paper is not None and paper.field == field:
            raise service.ApiError(422, "no_change", "That is already the paper field.")
        return field
    if kind == "wrong_kind":
        name = raw.casefold()
        if name not in PROPOSABLE_KINDS:
            names = ", ".join(PROPOSABLE_KINDS)
            raise service.ApiError(422, "bad_kind", f"proposed_value must be one of: {names}.")
        if item.kind == name:
            raise service.ApiError(422, "no_change", "That is already the item kind.")
        return name
    return _resolve_duplicate_target(session, item, raw)


def _resolve_duplicate_target(session: Session, item: Item, raw: str) -> str:
    service = _service()
    found = None
    errors = []
    for model, label in ((Item, "item"), (Paper, "paper")):
        try:
            row = service.resolve_by_prefix(session, model, raw.strip().lower(), label)
        except service.ApiError as exc:
            errors.append(exc)
            continue
        if found is not None:
            raise service.ApiError(409, "ambiguous_id", "That id matches both an item and a paper.")
        found = row
    if found is None:
        raise service.ApiError(404, "not_found", "proposed_value must be an item id or a paper id.")
    if isinstance(found, Item):
        if found.id == item.id or found.kind == METADATA_CHECK_KIND:
            raise service.ApiError(422, "bad_proposed_value", "Name a different item or paper.")
        return found.id
    if found.id == item.paper_id:
        raise service.ApiError(422, "bad_proposed_value", "Name a different item or paper.")
    return found.id


def _require_daily_cap(session: Session, settings: Settings, contributor: Contributor, now) -> None:
    service = _service()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    count = int(
        session.scalar(
            select(func.count())
            .select_from(MetadataSuggestion)
            .where(
                MetadataSuggestion.suggester_id == contributor.id,
                MetadataSuggestion.created_at >= start,
                MetadataSuggestion.status != "withdrawn",
            )
        )
        or 0
    )
    if count >= settings.metadata_suggestions_per_day:
        raise service.ApiError(
            429,
            "suggestion_limit",
            f"This account has used its {settings.metadata_suggestions_per_day} metadata suggestions for this UTC day.",
        )


def _require_track_record(session: Session, settings: Settings, contributor: Contributor) -> None:
    service = _service()
    accepted, rejected = suggestion_counts(session, contributor.id)
    resolved = accepted + rejected
    if resolved < settings.metadata_history_min:
        return
    rate = accepted / resolved
    if rate < settings.metadata_block_rate:
        raise service.ApiError(
            403,
            "suggestion_blocked",
            "This account's accepted metadata suggestions are below the floor, so it cannot suggest.",
        )
