"""Precompute unfiltered explorer groupings for confirmed papers."""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from publicpapers.models import (
    ExplorerFunder,
    ExplorerInstitution,
    ExplorerJournal,
    ExplorerSummary,
    ExplorerTopic,
    ExplorerWork,
    ExplorerWorkCountry,
    ExplorerWorkFunder,
    ExplorerWorkInstitution,
    ExplorerWorkTopic,
)
from publicpapers.service import utcnow

SUMMARY_DIMENSIONS = (
    "country",
    "institution",
    "journal",
    "publisher",
    "funder",
    "topic",
    "field",
    "subfield",
    "year",
    "license",
    "oa_status",
)

_GROUP_CAP = 400


def rebuild_summaries(session: Session) -> int:
    """Replace summary rows from confirmed explorer works. Not a web request path."""
    works = list(session.scalars(select(ExplorerWork).where(ExplorerWork.confirmed.is_(True))))
    by_id = {work.id: work for work in works}
    buckets: dict[tuple[str, str], dict] = {}

    def add(dimension: str, key: str, label: str, work: ExplorerWork) -> None:
        if not key:
            return
        slot = buckets.setdefault(
            (dimension, key[:80]),
            {
                "label": (label or key)[:300],
                "papers": 0,
                "substantive_papers": 0,
                "citation_note_papers": 0,
                "items": 0,
                "substantive_items": 0,
                "citation_note_items": 0,
                "seen": set(),
            },
        )
        if work.id in slot["seen"]:
            return
        slot["seen"].add(work.id)
        slot["papers"] += 1
        slot["substantive_papers"] += int(work.has_substantive)
        slot["citation_note_papers"] += int(work.has_citation_note)
        slot["items"] += int(work.item_count or 0)
        slot["substantive_items"] += int(work.substantive_count or 0)
        slot["citation_note_items"] += int(work.citation_note_count or 0)

    for work in works:
        add("year", str(work.year or ""), str(work.year or "Unknown"), work)
        add("license", work.license_code or "unknown", work.license_code or "unknown", work)
        add("oa_status", work.oa_status or "unknown", work.oa_status or "unknown", work)
        add("journal", work.journal_id or "", work.journal_name or work.journal_id or "", work)
        add("publisher", (work.publisher or "").casefold(), work.publisher or "", work)
        add("all", "all", "All confirmed papers", work)

    if by_id:
        ids = list(by_id)
        for work_id, code in session.execute(
            select(ExplorerWorkCountry.work_id, ExplorerWorkCountry.country_code).where(
                ExplorerWorkCountry.work_id.in_(ids)
            )
        ):
            add("country", code, code, by_id[work_id])
        inst_names = {
            row.id: row.display_name
            for row in session.scalars(select(ExplorerInstitution))
        }
        for work_id, inst_id in session.execute(
            select(ExplorerWorkInstitution.work_id, ExplorerWorkInstitution.institution_id).where(
                ExplorerWorkInstitution.work_id.in_(ids)
            )
        ):
            add("institution", inst_id, inst_names.get(inst_id) or inst_id, by_id[work_id])
        funder_names = {row.id: row.display_name for row in session.scalars(select(ExplorerFunder))}
        seen_funder: set[tuple[str, str]] = set()
        for work_id, funder_id in session.execute(
            select(ExplorerWorkFunder.work_id, ExplorerWorkFunder.funder_id).where(
                ExplorerWorkFunder.work_id.in_(ids)
            )
        ):
            pair = (work_id, funder_id)
            if pair in seen_funder:
                continue
            seen_funder.add(pair)
            add("funder", funder_id, funder_names.get(funder_id) or funder_id, by_id[work_id])
        topics = {row.id: row for row in session.scalars(select(ExplorerTopic))}
        for work_id, topic_id in session.execute(
            select(ExplorerWorkTopic.work_id, ExplorerWorkTopic.topic_id).where(
                ExplorerWorkTopic.work_id.in_(ids)
            )
        ):
            topic = topics.get(topic_id)
            add("topic", topic_id, topic.display_name if topic else topic_id, by_id[work_id])
            if topic and topic.field_name:
                add("field", topic.field_name.casefold(), topic.field_name, by_id[work_id])
            if topic and topic.subfield_name:
                add("subfield", topic.subfield_name.casefold(), topic.subfield_name, by_id[work_id])

    session.execute(delete(ExplorerSummary))
    now = utcnow()
    written = 0
    grouped: dict[str, list] = defaultdict(list)
    for (dimension, key), slot in buckets.items():
        grouped[dimension].append((key, slot))
    for dimension, rows in grouped.items():
        rows.sort(key=lambda item: (-item[1]["papers"], item[0]))
        for key, slot in rows[:_GROUP_CAP]:
            session.add(
                ExplorerSummary(
                    dimension=dimension,
                    dim_key=key,
                    dim_label=slot["label"],
                    papers=slot["papers"],
                    substantive_papers=slot["substantive_papers"],
                    citation_note_papers=slot["citation_note_papers"],
                    items=slot["items"],
                    substantive_items=slot["substantive_items"],
                    citation_note_items=slot["citation_note_items"],
                    computed_at=now,
                )
            )
            written += 1
    session.flush()
    return written
