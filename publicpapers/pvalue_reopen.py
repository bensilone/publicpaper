"""List and reopen confirmed p-value flags for a later review.

The uncorrected p-value check stays unchanged. This command only finds
confirmed p-value mismatches and, when asked, voids their live submissions
so the items can be checked again under the current instructions.
Consensus thresholds and trust weights are not changed.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.checks.references import norm_doi
from publicpapers.config import Settings
from publicpapers.labels import P_VALUE_MISMATCH, SIGNIFICANCE_THRESHOLD_MISMATCH
from publicpapers.models import Item, Lease, Paper, Submission
from publicpapers.service import (
    REOPEN_VOID_REASON,
    ApiError,
    _mark_void,
    pool_block_reason,
    recompute_item,
    resolve_by_prefix,
    utcnow,
)
from publicpapers.storage import Storage

PVALUE_FLAG_LABELS = frozenset({P_VALUE_MISMATCH, SIGNIFICANCE_THRESHOLD_MISMATCH})


def normalize_pmcid(value: str | None) -> str:
    text = (value or "").strip().upper()
    if not text:
        return ""
    if text.startswith("PMC"):
        return text
    if text.isdigit():
        return f"PMC{text}"
    return text


def _paper_by_ids(
    session: Session,
    *,
    doi: str | None,
    pmcid: str | None,
    paper_id: str | None,
) -> Paper | None:
    clauses = []
    if paper_id:
        paper = session.get(Paper, paper_id.strip())
        if paper is None:
            try:
                paper = resolve_by_prefix(session, Paper, paper_id.strip(), "paper")
            except ApiError as exc:
                if exc.status == 404:
                    raise ApiError(404, "paper_not_found", f"No paper {paper_id}.") from exc
                raise
        clauses.append(paper)
    if doi:
        wanted = norm_doi(doi)
        paper = session.scalar(select(Paper).where(Paper.doi == doi.strip()))
        if paper is None and wanted:
            for row in session.scalars(select(Paper).where(Paper.doi.is_not(None))):
                if norm_doi(row.doi) == wanted:
                    paper = row
                    break
        if paper is None:
            raise ApiError(404, "paper_not_found", f"No paper with DOI {doi}.")
        clauses.append(paper)
    if pmcid:
        wanted = normalize_pmcid(pmcid)
        paper = session.scalar(select(Paper).where(Paper.pmcid == wanted))
        if paper is None:
            raise ApiError(404, "paper_not_found", f"No paper with PMCID {wanted}.")
        clauses.append(paper)
    if not clauses:
        return None
    first = clauses[0]
    if any(row.id != first.id for row in clauses[1:]):
        raise ApiError(409, "paper_mismatch", "The DOI, PMCID, and paper id do not name the same paper.")
    return first


def _item_ids(session: Session, raw_ids: list[str]) -> list[str]:
    found: list[str] = []
    for raw in raw_ids:
        ident = raw.strip()
        if not ident:
            continue
        item = session.get(Item, ident)
        if item is None:
            item = resolve_by_prefix(session, Item, ident, "item")
        if item.id not in found:
            found.append(item.id)
    return found


def confirmed_pvalue_flags(
    session: Session,
    *,
    doi: str | None = None,
    pmcid: str | None = None,
    paper_id: str | None = None,
    item_ids: list[str] | None = None,
    require_selector: bool = False,
) -> list[dict]:
    """Confirmed p-value mismatch items. A selector is required when asked."""
    selected_items = _item_ids(session, item_ids or [])
    paper = _paper_by_ids(session, doi=doi, pmcid=pmcid, paper_id=paper_id)
    if require_selector and paper is None and not selected_items:
        raise ApiError(
            422,
            "selector_required",
            "Name a DOI, PMCID, paper id, or item id.",
        )
    query = (
        select(Item, Paper)
        .join(Paper, Paper.id == Item.paper_id)
        .where(
            Item.confirmed_at.is_not(None),
            Item.confirmed_label.in_(tuple(PVALUE_FLAG_LABELS)),
            Item.is_hidden_test.is_(False),
            Item.retired_at.is_(None),
        )
        .order_by(Paper.pmcid, Paper.doi, Item.position, Item.id)
    )
    if paper is not None:
        query = query.where(Item.paper_id == paper.id)
    if selected_items:
        query = query.where(Item.id.in_(selected_items))
    rows = []
    for item, owner in session.execute(query):
        evidence = item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else {}
        rows.append(
            {
                "item_id": item.id,
                "paper_id": owner.id,
                "doi": owner.doi,
                "pmcid": owner.pmcid,
                "kind": item.kind,
                "confirmed_label": item.confirmed_label,
                "quote": item.confirmed_quote or item.text,
                "p_reported": evidence.get("p_reported"),
                "p_recomputed": evidence.get("p_recomputed"),
                "check": evidence.get("check"),
            }
        )
    if selected_items:
        found = {row["item_id"] for row in rows}
        missing = [item_id for item_id in selected_items if item_id not in found]
        if missing:
            raise ApiError(
                404,
                "item_not_flagged",
                "These items are not confirmed p-value flags: " + ", ".join(missing),
            )
    return rows


def reopen_confirmed_pvalue_flags(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    doi: str | None = None,
    pmcid: str | None = None,
    paper_id: str | None = None,
    item_ids: list[str] | None = None,
    dry_run: bool = False,
) -> dict:
    """Void live submissions on selected confirmed p-value flags.

    ``dry_run`` lists the items and writes nothing. Reopening needs a DOI,
    PMCID, paper id, or item id. Thresholds and weights stay as they are.
    """
    rows = confirmed_pvalue_flags(
        session,
        doi=doi,
        pmcid=pmcid,
        paper_id=paper_id,
        item_ids=item_ids,
        require_selector=True,
    )
    if dry_run:
        return {"dry_run": True, "reopened": 0, "items": rows}
    now = utcnow()
    reopened = []
    for row in rows:
        item = session.get(Item, row["item_id"])
        if item is None:
            continue
        live = list(
            session.scalars(
                select(Submission).where(
                    Submission.item_id == item.id,
                    Submission.voided_at.is_(None),
                )
            )
        )
        for submission in live:
            _mark_void(submission, now, REOPEN_VOID_REASON)
            lease = session.get(Lease, submission.lease_id)
            if lease is not None:
                lease.submitted_at = None
                lease.released_at = now
                lease.release_reason = "reopened"
                lease.purpose = None
        open_leases = list(
            session.scalars(
                select(Lease).where(
                    Lease.item_id == item.id,
                    Lease.submitted_at.is_(None),
                    Lease.released_at.is_(None),
                )
            )
        )
        for lease in open_leases:
            lease.released_at = now
            lease.release_reason = "reopened"
        session.flush()
        if item.retired_at is not None:
            item.retired_at = None
        recompute_item(session, storage, item, settings, now)
        block = pool_block_reason(session, item)
        reopened.append(
            {
                **row,
                "voided_submissions": [submission.id for submission in live],
                "in_pool": block is None,
                "block": block,
                "confirmed_label_after": item.confirmed_label,
            }
        )
    return {"dry_run": False, "reopened": len(reopened), "items": reopened}
