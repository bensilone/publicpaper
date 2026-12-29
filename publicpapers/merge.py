"""Safe merge of duplicate GitHub and X contributor accounts.

Empty duplicates can transfer their unused identity onto the signed-in
account. Accounts with activity use a confirmed full merge. The contribution
ledger stays append-only: existing rows are never rewritten.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import String, cast, delete, func, select, update
from sqlalchemy.orm import Session

from publicpapers.identity import display_login
from publicpapers.ledger import append_contribution, append_correction
from publicpapers.models import (
    ApiToken,
    ClusterFlag,
    Contribution,
    Contributor,
    Item,
    Lead,
    Lease,
    MetadataSuggestion,
    MetadataVote,
    OpenQuestion,
    Paper,
    PaperReview,
    PendingMerge,
    PrivateLog,
    SiteReport,
    Submission,
)
from publicpapers.service import (
    TOKEN_CAP,
    ApiError,
    _lock_contributor,
    as_utc,
    new_id,
    private_log,
    recompute_papers,
    utcnow,
)
from publicpapers.storage import Storage

MERGE_VOID_REASON = "account merge: later live submission on the same item"
MERGE_REVIEW_VOID_REASON = "account merge: later live review on the same paper"
PENDING_MERGE_MINUTES = 10
JSON_REWRITE_BATCH = 100
EMPTY_ACTIVITY_KEYS = (
    "submissions",
    "leases",
    "paper_reviews",
    "contributions",
    "metadata_votes",
    "metadata_suggestions",
    "leads",
    "site_reports",
    "payout_account",
    "cluster_flags",
)


def contributor_activity(session: Session, contributor: Contributor) -> dict:
    """Counts used on the merge page and for the empty-duplicate check."""
    contributor_id = contributor.id
    cluster_flags = _count_json_refs(session, ClusterFlag, ClusterFlag.contributor_ids, contributor_id)
    return {
        "id": contributor.id,
        "login": display_login(contributor),
        "github_login": contributor.github_login,
        "x_username": contributor.x_username,
        "created_at": as_utc(contributor.created_at).isoformat(),
        "submissions": _count(session, Submission, Submission.contributor_id == contributor_id),
        "live_submissions": _count(
            session,
            Submission,
            Submission.contributor_id == contributor_id,
            Submission.voided_at.is_(None),
        ),
        "leases": _count(session, Lease, Lease.contributor_id == contributor_id),
        "paper_reviews": _count(session, PaperReview, PaperReview.contributor_id == contributor_id),
        "contributions": _count(session, Contribution, Contribution.contributor_id == contributor_id),
        "metadata_votes": _count(session, MetadataVote, MetadataVote.contributor_id == contributor_id),
        "metadata_suggestions": _count(
            session, MetadataSuggestion, MetadataSuggestion.suggester_id == contributor_id
        ),
        "leads": _count(session, Lead, Lead.proposer_id == contributor_id),
        "site_reports": _count(session, SiteReport, SiteReport.reporter_id == contributor_id),
        "api_tokens": _count(session, ApiToken, ApiToken.contributor_id == contributor_id),
        "private_logs": _count(session, PrivateLog, PrivateLog.contributor_id == contributor_id),
        "payout_account": 1 if contributor.payout_account else 0,
        "cluster_flags": cluster_flags,
        "test_correct": int(contributor.test_correct or 0),
        "test_total": int(contributor.test_total or 0),
        "fields": list(contributor.fields or []),
        "kinds": list(contributor.kinds or []),
        "recency": contributor.recency,
    }


def contributor_is_empty(session: Session, contributor: Contributor) -> bool:
    activity = contributor_activity(session, contributor)
    return all(int(activity[key] or 0) == 0 for key in EMPTY_ACTIVITY_KEYS)


def find_identity_owner(session: Session, provider: str, profile: dict) -> Contributor | None:
    if provider == "github":
        github_id = str(profile["id"])
        return session.scalar(select(Contributor).where(Contributor.github_id == github_id))
    if provider == "x":
        x_id = str(profile["id"])
        return session.scalar(select(Contributor).where(Contributor.x_id == x_id))
    raise ApiError(422, "bad_provider", "provider must be github or x.")


def merge_preview(session: Session, source_id: str, target_id: str) -> dict:
    source, target = _load_pair(session, source_id, target_id)
    plan = _build_plan(session, source, target)
    plan["source"] = contributor_activity(session, source)
    plan["target"] = contributor_activity(session, target)
    plan["empty_source"] = contributor_is_empty(session, source)
    return plan


def transfer_empty_identity(
    session: Session,
    storage: Storage,
    *,
    source_id: str,
    target_id: str,
    actor_id: str | None = None,
) -> dict:
    """Move an unused identity onto the signed-in contributor and delete the empty row."""
    source, target = _lock_pair(session, source_id, target_id)
    _assert_mergeable(source, target)
    if not contributor_is_empty(session, source):
        raise ApiError(
            409,
            "duplicate_not_empty",
            "That other account now has activity. Open the merge page again.",
        )
    identities = _identity_snapshot(source)
    _assert_identities_fit(source, target)
    revoked = _revoke_tokens(session, source.id)
    session.delete(source)
    session.flush()
    _attach_identities(target, identities)
    session.flush()
    payload = {
        "mode": "empty_transfer",
        "from": source_id,
        "into": target_id,
        "actor_id": actor_id or target_id,
        "identities": identities,
        "revoked_tokens": revoked,
    }
    private_log(
        session,
        storage,
        kind="contributor_merge",
        contributor_id=target.id,
        payload=payload,
    )
    return payload


def merge_contributors(
    session: Session,
    storage: Storage,
    settings,
    *,
    source_id: str,
    target_id: str,
    dry_run: bool = False,
    actor_id: str | None = None,
    require_empty: bool = False,
) -> dict:
    """Reassign activity from source onto target. dry_run writes nothing."""
    if dry_run:
        source, target = _load_pair(session, source_id, target_id)
        _assert_mergeable(source, target)
        if require_empty and not contributor_is_empty(session, source):
            raise ApiError(409, "duplicate_not_empty", "That other account is not empty.")
        plan = merge_preview(session, source_id, target_id)
        plan["dry_run"] = True
        plan["applied"] = False
        return plan

    source, target = _lock_pair(session, source_id, target_id)
    _assert_mergeable(source, target)
    if require_empty:
        if not contributor_is_empty(session, source):
            raise ApiError(
                409,
                "duplicate_not_empty",
                "That other account now has activity. Open the merge page again.",
            )
        return transfer_empty_identity(
            session,
            storage,
            source_id=source.id,
            target_id=target.id,
            actor_id=actor_id,
        )

    plan = _build_plan(session, source, target)
    affected_papers = set(plan["paper_ids"])
    _void_overlapping_submissions(session, source, target)
    _void_overlapping_reviews(session, source, target)
    _release_overlapping_leases(session, source, target)
    _drop_duplicate_votes(session, source, target)
    touched_suggestions = _touched_suggestion_ids(session, source.id)
    _reassign_rows(session, source.id, target.id)
    _rewrite_json_references(session, source.id, target.id)
    _drop_self_votes(session, target.id)
    revoked = _cap_tokens(session, target.id)
    appended = _append_ledger_credits(session, source.id, target.id)
    _combine_account_fields(source, target)
    identities = _identity_snapshot(source)
    _assert_identities_fit(source, target)
    source.github_id = None
    source.github_login = None
    source.github_created_at = None
    source.x_id = None
    source.x_username = None
    source.x_created_at = None
    source.merged_into_id = target.id
    session.flush()
    _attach_identities(target, identities)
    session.flush()
    now = utcnow()
    if affected_papers:
        recompute_papers(session, storage, settings, sorted(affected_papers), now)
    from publicpapers.suggestions import resolve_suggestions

    resolve_suggestions(session, settings, touched_suggestions)
    payload = {
        "mode": "full_merge",
        "from": source.id,
        "into": target.id,
        "actor_id": actor_id or target.id,
        "identities": identities,
        "revoked_tokens": revoked,
        "ledger_appended": appended,
        "voided_submissions": plan["voided_submissions"],
        "voided_reviews": plan["voided_reviews"],
        "released_leases": plan["released_leases"],
        "dropped_votes": plan["dropped_votes"],
        "paper_ids": sorted(affected_papers),
        "dry_run": False,
        "applied": True,
    }
    private_log(
        session,
        storage,
        kind="contributor_merge",
        contributor_id=target.id,
        payload=payload,
    )
    plan.update(payload)
    plan["source"] = contributor_activity(session, source)
    plan["target"] = contributor_activity(session, target)
    return plan


def format_merge_plan(plan: dict) -> str:
    """CLI text for a dry run or an applied merge."""
    lines = [
        f"{'dry-run ' if plan.get('dry_run') else ''}merge {plan.get('from') or plan['source']['id']} -> {plan.get('into') or plan['target']['id']}",
        f"empty source: {plan.get('empty_source')}",
        f"source login: {plan['source']['login']}  submissions={plan['source']['submissions']} reviews={plan['source']['paper_reviews']} ledger={plan['source']['contributions']}",
        f"target login: {plan['target']['login']}  submissions={plan['target']['submissions']} reviews={plan['target']['paper_reviews']} ledger={plan['target']['contributions']}",
        f"reassign submissions: {plan['reassign']['submissions']}",
        f"reassign leases: {plan['reassign']['leases']}",
        f"reassign paper_reviews: {plan['reassign']['paper_reviews']}",
        f"reassign metadata_votes: {plan['reassign']['metadata_votes']}",
        f"reassign metadata_suggestions: {plan['reassign']['metadata_suggestions']}",
        f"reassign leads: {plan['reassign']['leads']}",
        f"reassign site_reports: {plan['reassign']['site_reports']}",
        f"reassign api_tokens: {plan['reassign']['api_tokens']}",
        f"reassign private_logs: {plan['reassign']['private_logs']}",
        f"void overlapping submissions: {len(plan['voided_submissions'])}",
        f"void overlapping reviews: {len(plan['voided_reviews'])}",
        f"release overlapping leases: {len(plan['released_leases'])}",
        f"drop duplicate votes: {len(plan['dropped_votes'])}",
        f"append ledger credits: {plan['ledger_append']}",
        f"revoke extra tokens: {plan['revoke_tokens']}",
        f"papers to recompute: {len(plan['paper_ids'])}",
        f"combined hidden tests: {plan['combined_tests']['test_correct']}/{plan['combined_tests']['test_total']}",
    ]
    for row in plan["voided_submissions"]:
        lines.append(
            f"  void submission {row['id']} on item {row['item_id']} (kept {row['kept_id']})"
        )
    if plan.get("applied"):
        lines.append("applied")
    elif plan.get("dry_run"):
        lines.append("no changes written")
    return "\n".join(lines) + "\n"


def _count(session: Session, model, *clauses) -> int:
    return int(session.scalar(select(func.count()).select_from(model).where(*clauses)) or 0)


def _load_pair(session: Session, source_id: str, target_id: str) -> tuple[Contributor, Contributor]:
    if not source_id or not target_id or source_id == target_id:
        raise ApiError(422, "bad_merge", "Choose two different contributor ids.")
    source = session.get(Contributor, source_id)
    target = session.get(Contributor, target_id)
    if source is None or target is None:
        raise ApiError(404, "contributor_not_found", "One of those contributor ids does not exist.")
    return source, target


def _lock_pair(session: Session, source_id: str, target_id: str) -> tuple[Contributor, Contributor]:
    source, target = _load_pair(session, source_id, target_id)
    first, second = (source, target) if source.id < target.id else (target, source)
    _lock_contributor(session, first)
    _lock_contributor(session, second)
    source = session.get(Contributor, source_id, populate_existing=True)
    target = session.get(Contributor, target_id, populate_existing=True)
    if source is None or target is None:
        raise ApiError(404, "contributor_not_found", "One of those contributor ids does not exist.")
    session.refresh(source)
    session.refresh(target)
    return source, target


def _assert_mergeable(source: Contributor, target: Contributor) -> None:
    if source.merged_into_id:
        raise ApiError(409, "already_merged", "That contributor was already merged.")
    if target.merged_into_id:
        raise ApiError(409, "already_merged", "The surviving contributor was already merged.")
    _assert_identities_fit(source, target)


def _assert_identities_fit(source: Contributor, target: Contributor) -> None:
    if source.github_id and target.github_id and source.github_id != target.github_id:
        raise ApiError(
            409,
            "identity_conflict",
            "Those accounts have different GitHub identities.",
        )
    if source.x_id and target.x_id and source.x_id != target.x_id:
        raise ApiError(
            409,
            "identity_conflict",
            "Those accounts have different X identities.",
        )


def _identity_snapshot(contributor: Contributor) -> dict:
    return {
        "github_id": contributor.github_id,
        "github_login": contributor.github_login,
        "github_created_at": None
        if contributor.github_created_at is None
        else as_utc(contributor.github_created_at).isoformat(),
        "x_id": contributor.x_id,
        "x_username": contributor.x_username,
        "x_created_at": None
        if contributor.x_created_at is None
        else as_utc(contributor.x_created_at).isoformat(),
    }


def _attach_identities(target: Contributor, identities: dict) -> None:
    if identities.get("github_id") and not target.github_id:
        target.github_id = identities["github_id"]
        target.github_login = identities["github_login"]
        target.github_created_at = _parse_stamp(identities.get("github_created_at"))
    elif identities.get("github_id") and target.github_id == identities["github_id"]:
        target.github_login = identities["github_login"] or target.github_login
        stamp = _parse_stamp(identities.get("github_created_at"))
        if stamp is not None:
            target.github_created_at = stamp
    if identities.get("x_id") and not target.x_id:
        target.x_id = identities["x_id"]
        target.x_username = identities["x_username"]
        target.x_created_at = _parse_stamp(identities.get("x_created_at"))
    elif identities.get("x_id") and target.x_id == identities["x_id"]:
        target.x_username = identities["x_username"] or target.x_username
        stamp = _parse_stamp(identities.get("x_created_at"))
        if stamp is not None:
            target.x_created_at = stamp


def _parse_stamp(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return as_utc(parsed)


def _revoke_tokens(session: Session, contributor_id: str) -> int:
    rows = list(session.scalars(select(ApiToken).where(ApiToken.contributor_id == contributor_id)))
    for row in rows:
        session.delete(row)
    session.flush()
    return len(rows)


def _cap_tokens(session: Session, contributor_id: str) -> int:
    rows = list(
        session.scalars(
            select(ApiToken)
            .where(ApiToken.contributor_id == contributor_id)
            .order_by(ApiToken.created_at.asc(), ApiToken.id.asc())
        )
    )
    extra = len(rows) - TOKEN_CAP
    if extra <= 0:
        return 0
    for row in rows[:extra]:
        session.delete(row)
    session.flush()
    return extra


def _build_plan(session: Session, source: Contributor, target: Contributor) -> dict:
    source_live = {
        row.item_id: row
        for row in session.scalars(
            select(Submission).where(
                Submission.contributor_id == source.id,
                Submission.voided_at.is_(None),
            )
        )
    }
    target_live = {
        row.item_id: row
        for row in session.scalars(
            select(Submission).where(
                Submission.contributor_id == target.id,
                Submission.voided_at.is_(None),
            )
        )
    }
    voided_submissions = []
    for item_id, source_row in source_live.items():
        target_row = target_live.get(item_id)
        if target_row is None:
            continue
        keep, drop = _earlier_submission(source_row, target_row)
        voided_submissions.append(
            {"id": drop.id, "kept_id": keep.id, "item_id": item_id, "reason": MERGE_VOID_REASON}
        )
    source_reviews = {
        row.paper_id: row
        for row in session.scalars(
            select(PaperReview).where(
                PaperReview.contributor_id == source.id,
                PaperReview.voided_at.is_(None),
            )
        )
    }
    target_reviews = {
        row.paper_id: row
        for row in session.scalars(
            select(PaperReview).where(
                PaperReview.contributor_id == target.id,
                PaperReview.voided_at.is_(None),
            )
        )
    }
    voided_reviews = []
    for paper_id, source_row in source_reviews.items():
        target_row = target_reviews.get(paper_id)
        if target_row is None:
            continue
        keep, drop = _earlier_review(source_row, target_row)
        voided_reviews.append(
            {"id": drop.id, "kept_id": keep.id, "paper_id": paper_id, "reason": MERGE_REVIEW_VOID_REASON}
        )
    source_leases = {
        row.item_id: row
        for row in session.scalars(
            select(Lease).where(
                Lease.contributor_id == source.id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
            )
        )
    }
    target_open_items = {
        row.item_id
        for row in session.scalars(
            select(Lease).where(
                Lease.contributor_id == target.id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
            )
        )
    }
    released_leases = [
        {"id": row.id, "item_id": item_id}
        for item_id, row in source_leases.items()
        if item_id in target_open_items
    ]
    target_votes = {
        row.suggestion_id: row
        for row in session.scalars(select(MetadataVote).where(MetadataVote.contributor_id == target.id))
    }
    dropped_votes = []
    for row in session.scalars(select(MetadataVote).where(MetadataVote.contributor_id == source.id)):
        other = target_votes.get(row.suggestion_id)
        if other is None:
            continue
        keep, drop = _earlier_vote(row, other)
        dropped_votes.append({"id": drop.id, "kept_id": keep.id, "suggestion_id": row.suggestion_id})
    paper_ids = _affected_paper_ids(session, source.id, target.id)
    token_count = _count(session, ApiToken, ApiToken.contributor_id == source.id) + _count(
        session, ApiToken, ApiToken.contributor_id == target.id
    )
    return {
        "from": source.id,
        "into": target.id,
        "reassign": {
            "submissions": _count(session, Submission, Submission.contributor_id == source.id),
            "leases": _count(session, Lease, Lease.contributor_id == source.id),
            "paper_reviews": _count(session, PaperReview, PaperReview.contributor_id == source.id),
            "contributions": _count(session, Contribution, Contribution.contributor_id == source.id),
            "metadata_votes": _count(session, MetadataVote, MetadataVote.contributor_id == source.id),
            "metadata_suggestions": _count(
                session, MetadataSuggestion, MetadataSuggestion.suggester_id == source.id
            ),
            "leads": _count(session, Lead, Lead.proposer_id == source.id),
            "site_reports": _count(session, SiteReport, SiteReport.reporter_id == source.id),
            "api_tokens": _count(session, ApiToken, ApiToken.contributor_id == source.id),
            "private_logs": _count(session, PrivateLog, PrivateLog.contributor_id == source.id),
        },
        "voided_submissions": voided_submissions,
        "voided_reviews": voided_reviews,
        "released_leases": released_leases,
        "dropped_votes": dropped_votes,
        "ledger_append": _ledger_append_count(session, source.id, target.id),
        "revoke_tokens": max(0, token_count - TOKEN_CAP),
        "paper_ids": sorted(paper_ids),
        "combined_tests": {
            "test_correct": int(source.test_correct or 0) + int(target.test_correct or 0),
            "test_total": int(source.test_total or 0) + int(target.test_total or 0),
        },
        "identities": _identity_snapshot(source),
    }


def _earlier_submission(left: Submission, right: Submission) -> tuple[Submission, Submission]:
    left_key = (as_utc(left.created_at), left.id)
    right_key = (as_utc(right.created_at), right.id)
    return (left, right) if left_key <= right_key else (right, left)


def _earlier_review(left: PaperReview, right: PaperReview) -> tuple[PaperReview, PaperReview]:
    left_key = (as_utc(left.created_at), left.id)
    right_key = (as_utc(right.created_at), right.id)
    return (left, right) if left_key <= right_key else (right, left)


def _earlier_vote(left: MetadataVote, right: MetadataVote) -> tuple[MetadataVote, MetadataVote]:
    left_key = (as_utc(left.created_at), left.id)
    right_key = (as_utc(right.created_at), right.id)
    return (left, right) if left_key <= right_key else (right, left)


def _affected_paper_ids(session: Session, source_id: str, target_id: str) -> set[str]:
    paper_ids: set[str] = set()
    item_ids = set(
        session.scalars(
            select(Submission.item_id).where(Submission.contributor_id.in_((source_id, target_id)))
        )
    )
    item_ids.update(
        session.scalars(select(Lease.item_id).where(Lease.contributor_id.in_((source_id, target_id))))
    )
    if item_ids:
        paper_ids.update(session.scalars(select(Item.paper_id).where(Item.id.in_(item_ids))))
    paper_ids.update(
        session.scalars(
            select(PaperReview.paper_id).where(PaperReview.contributor_id.in_((source_id, target_id)))
        )
    )
    return {paper_id for paper_id in paper_ids if paper_id}


def _void_overlapping_submissions(session: Session, source: Contributor, target: Contributor) -> None:
    source_live = {
        row.item_id: row
        for row in session.scalars(
            select(Submission).where(
                Submission.contributor_id == source.id,
                Submission.voided_at.is_(None),
            )
        )
    }
    target_live = {
        row.item_id: row
        for row in session.scalars(
            select(Submission).where(
                Submission.contributor_id == target.id,
                Submission.voided_at.is_(None),
            )
        )
    }
    now = utcnow()
    for item_id, source_row in source_live.items():
        target_row = target_live.get(item_id)
        if target_row is None:
            continue
        _keep, drop = _earlier_submission(source_row, target_row)
        drop.voided_at = now
        drop.void_reason = MERGE_VOID_REASON
        drop.in_confirmed_result = False
        drop.touched_at = now
    session.flush()


def _void_overlapping_reviews(session: Session, source: Contributor, target: Contributor) -> None:
    source_live = {
        row.paper_id: row
        for row in session.scalars(
            select(PaperReview).where(
                PaperReview.contributor_id == source.id,
                PaperReview.voided_at.is_(None),
            )
        )
    }
    target_live = {
        row.paper_id: row
        for row in session.scalars(
            select(PaperReview).where(
                PaperReview.contributor_id == target.id,
                PaperReview.voided_at.is_(None),
            )
        )
    }
    now = utcnow()
    for paper_id, source_row in source_live.items():
        target_row = target_live.get(paper_id)
        if target_row is None:
            continue
        _keep, drop = _earlier_review(source_row, target_row)
        drop.voided_at = now
    session.flush()


def _release_overlapping_leases(session: Session, source: Contributor, target: Contributor) -> None:
    target_open = {
        row.item_id
        for row in session.scalars(
            select(Lease).where(
                Lease.contributor_id == target.id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
            )
        )
    }
    now = utcnow()
    for row in session.scalars(
        select(Lease).where(
            Lease.contributor_id == source.id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
        )
    ):
        if row.item_id in target_open:
            row.released_at = now
            row.release_reason = "account_merge"
    session.flush()


def _drop_duplicate_votes(session: Session, source: Contributor, target: Contributor) -> None:
    target_votes = {
        row.suggestion_id: row
        for row in session.scalars(select(MetadataVote).where(MetadataVote.contributor_id == target.id))
    }
    for row in list(session.scalars(select(MetadataVote).where(MetadataVote.contributor_id == source.id))):
        other = target_votes.get(row.suggestion_id)
        if other is None:
            continue
        _keep, drop = _earlier_vote(row, other)
        session.delete(drop)
    session.flush()


def _reassign_rows(session: Session, source_id: str, target_id: str) -> None:
    for row in session.scalars(select(Submission).where(Submission.contributor_id == source_id)):
        row.contributor_id = target_id
    for row in session.scalars(select(Lease).where(Lease.contributor_id == source_id)):
        row.contributor_id = target_id
    for row in session.scalars(select(PaperReview).where(PaperReview.contributor_id == source_id)):
        row.contributor_id = target_id
    for row in session.scalars(select(MetadataVote).where(MetadataVote.contributor_id == source_id)):
        row.contributor_id = target_id
    for row in session.scalars(select(MetadataSuggestion).where(MetadataSuggestion.suggester_id == source_id)):
        row.suggester_id = target_id
    for row in session.scalars(select(Lead).where(Lead.proposer_id == source_id)):
        row.proposer_id = target_id
    for row in session.scalars(select(SiteReport).where(SiteReport.reporter_id == source_id)):
        row.reporter_id = target_id
    for row in session.scalars(select(ApiToken).where(ApiToken.contributor_id == source_id)):
        row.contributor_id = target_id
    for row in session.scalars(select(PrivateLog).where(PrivateLog.contributor_id == source_id)):
        row.contributor_id = target_id
    session.flush()


def _json_text_mentions(column, contributor_id: str):
    return cast(column, String).like(f"%{contributor_id}%")


def _count_json_refs(session: Session, model, column, contributor_id: str) -> int:
    count = 0
    last_id = ""
    while True:
        rows = list(
            session.scalars(
                select(model)
                .where(model.id > last_id, _json_text_mentions(column, contributor_id))
                .order_by(model.id)
                .limit(JSON_REWRITE_BATCH)
            )
        )
        if not rows:
            return count
        for row in rows:
            values = getattr(row, column.key) or []
            if contributor_id in values:
                count += 1
            last_id = row.id
    return count


def _rewrite_json_references(session: Session, source_id: str, target_id: str) -> None:
    _rewrite_json_column(session, Item, Item.confirmed_contributor_ids, source_id, target_id)
    _rewrite_json_column(session, ClusterFlag, ClusterFlag.contributor_ids, source_id, target_id)
    _rewrite_json_column(session, OpenQuestion, OpenQuestion.support_ids, source_id, target_id)
    session.flush()


def _rewrite_json_column(session: Session, model, column, source_id: str, target_id: str) -> None:
    last_id = ""
    while True:
        rows = list(
            session.scalars(
                select(model)
                .where(model.id > last_id, column.is_not(None), _json_text_mentions(column, source_id))
                .order_by(model.id)
                .limit(JSON_REWRITE_BATCH)
            )
        )
        if not rows:
            return
        for row in rows:
            current = list(getattr(row, column.key) or [])
            rewritten = _replace_id(current, source_id, target_id)
            if rewritten != current:
                setattr(row, column.key, rewritten)
            last_id = row.id
        session.flush()


def _touched_suggestion_ids(session: Session, source_id: str) -> list[str]:
    ids = set(
        session.scalars(select(MetadataSuggestion.id).where(MetadataSuggestion.suggester_id == source_id))
    )
    ids.update(
        session.scalars(select(MetadataVote.suggestion_id).where(MetadataVote.contributor_id == source_id))
    )
    return sorted(ids)


def _replace_id(values, source_id: str, target_id: str) -> list:
    rewritten: list = []
    for value in values or []:
        mapped = target_id if value == source_id else value
        if mapped not in rewritten:
            rewritten.append(mapped)
    return rewritten


def _drop_self_votes(session: Session, contributor_id: str) -> None:
    suggestion_ids = list(
        session.scalars(
            select(MetadataSuggestion.id).where(MetadataSuggestion.suggester_id == contributor_id)
        )
    )
    if not suggestion_ids:
        return
    for row in list(
        session.scalars(
            select(MetadataVote).where(
                MetadataVote.contributor_id == contributor_id,
                MetadataVote.suggestion_id.in_(suggestion_ids),
            )
        )
    ):
        session.delete(row)
    session.flush()


def _ledger_append_count(session: Session, source_id: str, target_id: str) -> int:
    existing = {
        (row.role, row.target_id)
        for row in session.scalars(
            select(Contribution).where(
                Contribution.contributor_id == target_id,
                Contribution.corrects_id.is_(None),
            )
        )
    }
    added = 0
    for row in session.scalars(
        select(Contribution)
        .where(Contribution.contributor_id == source_id)
        .order_by(Contribution.seq)
    ):
        if row.corrects_id:
            added += 1
            continue
        key = (row.role, row.target_id)
        if key not in existing:
            existing.add(key)
            added += 1
    return added


def _append_ledger_credits(session: Session, source_id: str, target_id: str) -> int:
    """Copy credits onto the survivor without editing earlier ledger rows."""
    originals = list(
        session.scalars(
            select(Contribution)
            .where(Contribution.contributor_id == source_id)
            .order_by(Contribution.seq)
        )
    )
    copied: dict[str, str] = {}
    added = 0
    target_credits = {
        (row.role, row.target_id): row
        for row in session.scalars(
            select(Contribution).where(
                Contribution.contributor_id == target_id,
                Contribution.corrects_id.is_(None),
            )
        )
    }
    for row in originals:
        if row.corrects_id:
            continue
        existing = target_credits.get((row.role, row.target_id))
        if existing is not None:
            copied[row.id] = existing.id
            continue
        created = append_contribution(
            session,
            contributor_id=target_id,
            role=row.role,
            target_type=row.target_type,
            target_id=row.target_id,
            summary=row.summary,
        )
        copied[row.id] = created.id
        target_credits[(row.role, row.target_id)] = created
        added += 1
    for row in originals:
        if not row.corrects_id:
            continue
        original_id = copied.get(row.corrects_id) or row.corrects_id
        append_correction(
            session,
            original_id,
            contributor_id=target_id,
            role=row.role,
            target_type=row.target_type,
            target_id=row.target_id,
            summary=row.summary,
        )
        added += 1
    return added


def _combine_account_fields(source: Contributor, target: Contributor) -> None:
    target.test_correct = int(target.test_correct or 0) + int(source.test_correct or 0)
    target.test_total = int(target.test_total or 0) + int(source.test_total or 0)
    if as_utc(source.created_at) < as_utc(target.created_at):
        target.created_at = source.created_at
    if not target.payout_account and source.payout_account:
        target.payout_account = source.payout_account
    if not (target.fields or []) and (source.fields or []):
        target.fields = list(source.fields)
    if not (target.kinds or []) and (source.kinds or []):
        target.kinds = list(source.kinds)
    if (target.recency or "any") == "any" and source.recency and source.recency != "any":
        target.recency = source.recency


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def create_pending_merge(
    session: Session,
    *,
    source_id: str,
    target_id: str,
    mode: str,
    provider: str,
    provider_id: str,
    session_token: str,
) -> str:
    """Store a pending merge and return the raw token for the browser cookie."""
    if not session_token:
        raise ApiError(401, "token_missing", "Sign in before merging accounts.")
    raw = secrets.token_urlsafe(32)
    now = utcnow()
    expired = (
        select(PendingMerge.token_hash)
        .where(PendingMerge.expires_at <= now)
        .order_by(PendingMerge.expires_at)
        .limit(100)
    )
    if session.get_bind().dialect.name == "postgresql":
        expired = expired.with_for_update(skip_locked=True)
    expired_hashes = list(session.scalars(expired))
    if expired_hashes:
        session.execute(
            delete(PendingMerge)
            .where(PendingMerge.token_hash.in_(expired_hashes))
            .execution_options(synchronize_session=False)
        )
    session.add(
        PendingMerge(
            token_hash=_digest(raw),
            source_id=source_id,
            target_id=target_id,
            mode=mode,
            provider=provider,
            provider_id=str(provider_id),
            session_digest=_digest(session_token),
            created_at=now,
            expires_at=now + timedelta(minutes=PENDING_MERGE_MINUTES),
            consumed_at=None,
        )
    )
    session.flush()
    return raw


def load_pending_merge(session: Session, raw_token: str) -> PendingMerge | None:
    if not raw_token:
        return None
    return session.get(PendingMerge, _digest(raw_token))


def consume_pending_merge(
    session: Session,
    raw_token: str,
    *,
    target_id: str,
    session_token: str,
) -> PendingMerge:
    """Validate and consume a pending merge. Replay, expiry, and session mismatch fail."""
    pending = load_pending_merge(session, raw_token)
    if pending is None:
        raise ApiError(400, "merge_expired", "That merge confirmation expired. Start the sign-in again.")
    now = utcnow()
    if pending.consumed_at is not None:
        raise ApiError(409, "merge_consumed", "That merge confirmation was already used.")
    if as_utc(pending.expires_at) <= now:
        raise ApiError(400, "merge_expired", "That merge confirmation expired. Start the sign-in again.")
    if pending.target_id != target_id or pending.session_digest != _digest(session_token or ""):
        raise ApiError(403, "merge_session", "The merge confirmation did not match this browser session.")
    owner = find_identity_owner(session, pending.provider, {"id": pending.provider_id})
    if owner is None or owner.id != pending.source_id:
        raise ApiError(
            409,
            "identity_moved",
            "That provider identity is no longer on the account that started this merge.",
        )
    result = session.execute(
        update(PendingMerge)
        .where(
            PendingMerge.token_hash == pending.token_hash,
            PendingMerge.consumed_at.is_(None),
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise ApiError(409, "merge_consumed", "That merge confirmation was already used.")
    session.flush()
    session.refresh(pending)
    return pending


def cancel_pending_merge(session: Session, raw_token: str, *, target_id: str, session_token: str) -> None:
    pending = consume_pending_merge(
        session,
        raw_token,
        target_id=target_id,
        session_token=session_token,
    )
    session.delete(pending)
    session.flush()
