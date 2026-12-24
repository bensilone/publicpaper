"""Optional assignment filters: broad topic, sub-category, and citation tier.

A narrow bucket is used only when the indexed corpus and open pool together
hold at least ``min_filter_pool_size`` matching papers. The floor check reads
at most that many ids. It never returns a live count.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from sqlalchemy import Select, String, and_, cast, func, or_, select
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.fields import FIELDS
from publicpapers.models import CorpusPaper, Paper
from publicpapers.topics import (
    CITATION_TIERS,
    parent_topic,
    resolve_citation_tier,
    resolve_topic_name,
    subcategory_spec,
    topic_is_broad,
    topic_is_subcategory,
)

_WIDEN_NOTE = (
    "The requested topic or citation tier matched too few papers, "
    "so the draw was widened. Assignment is still random."
)


@dataclass(frozen=True)
class AssignmentFilter:
    """Resolved draw constraints after the pool-size floor."""

    topic: str | None = None
    citation_tier: str = "any"
    requested_topic: str | None = None
    requested_citation_tier: str = "any"
    widened: bool = False
    note: str | None = None

    @property
    def min_citations(self) -> int:
        return int(CITATION_TIERS.get(self.citation_tier, 0))

    @property
    def active(self) -> bool:
        return bool(self.topic) or self.min_citations > 0


def parse_assignment_filter(topic: str | None, citation_tier: str | None) -> AssignmentFilter:
    """Validate query values. Unknown names raise ValueError with a stable code."""
    try:
        resolved_topic = resolve_topic_name(topic)
    except ValueError as exc:
        raise ValueError("bad_topic") from exc
    try:
        resolved_tier = resolve_citation_tier(citation_tier)
    except ValueError as exc:
        raise ValueError("bad_citation_tier") from exc
    return AssignmentFilter(
        topic=resolved_topic,
        citation_tier=resolved_tier,
        requested_topic=resolved_topic,
        requested_citation_tier=resolved_tier,
    )


def min_filter_pool_size(settings: Settings) -> int:
    return max(1, int(getattr(settings, "min_filter_pool_size", 200) or 200))


def _like_term(column, term: str):
    return func.lower(func.coalesce(cast(column, String), "")).like(f"%{term.casefold()}%")


def _name_match_clause(model, terms: tuple[str, ...]):
    if not terms:
        return None
    columns = [model.title]
    if hasattr(model, "subject"):
        columns.append(model.subject)
    if hasattr(model, "topic_subfield"):
        columns.append(model.topic_subfield)
    if hasattr(model, "topics_json"):
        columns.append(model.topics_json)
    parts = []
    for term in terms:
        cleaned = term.strip().casefold()
        if not cleaned:
            continue
        parts.extend(_like_term(column, cleaned) for column in columns)
    if not parts:
        return None
    return or_(*parts)


def paper_filter_clauses(model, assignment_filter: AssignmentFilter | None) -> list:
    """SQL clauses for Paper or CorpusPaper. Empty when no filter is active."""
    if assignment_filter is None or not assignment_filter.active:
        return []
    clauses: list = []
    topic = assignment_filter.topic
    if topic_is_broad(topic):
        clauses.append(model.field == topic)
    elif topic_is_subcategory(topic):
        spec = subcategory_spec(topic)
        choices = []
        subfield_ids = tuple(spec.get("subfield_ids") or ())
        field_ids = tuple(spec.get("field_ids") or ())
        subfield_names = tuple(spec.get("subfield_names") or ())
        if subfield_ids:
            choices.append(model.topic_subfield_id.in_(subfield_ids))
        if field_ids:
            choices.append(model.topic_field_id.in_(field_ids))
        for name in subfield_names:
            choices.append(_like_term(model.topic_subfield, name))
        name_clause = _name_match_clause(model, tuple(spec.get("name_terms") or ()))
        if name_clause is not None and choices:
            clauses.append(and_(or_(*choices), name_clause))
        elif name_clause is not None:
            clauses.append(name_clause)
        elif choices:
            clauses.append(or_(*choices))
        parent = spec.get("parent")
        if parent in FIELDS and not choices and name_clause is None:
            clauses.append(model.field == parent)
    if assignment_filter.min_citations > 0:
        clauses.append(func.coalesce(model.cited_by_count, 0) >= assignment_filter.min_citations)
    return clauses


def row_matches_filter(row, assignment_filter: AssignmentFilter | None) -> bool:
    """Python match for a Paper or CorpusPaper already loaded."""
    if assignment_filter is None or not assignment_filter.active or row is None:
        return True
    topic = assignment_filter.topic
    if topic_is_broad(topic) and getattr(row, "field", None) != topic:
        return False
    if topic_is_subcategory(topic):
        spec = subcategory_spec(topic)
        subfield_ids = set(spec.get("subfield_ids") or ())
        field_ids = set(spec.get("field_ids") or ())
        subfield_names = tuple(name.casefold() for name in (spec.get("subfield_names") or ()))
        sub_id = str(getattr(row, "topic_subfield_id", None) or "")
        field_id = str(getattr(row, "topic_field_id", None) or "")
        sub_name = str(getattr(row, "topic_subfield", None) or "").casefold()
        structured = False
        if subfield_ids or field_ids or subfield_names:
            structured = (
                (sub_id and sub_id in subfield_ids)
                or (field_id and field_id in field_ids)
                or any(name and name in sub_name for name in subfield_names)
            )
            if not structured:
                return False
        terms = tuple(spec.get("name_terms") or ())
        if terms:
            blob = " ".join(
                part
                for part in (
                    getattr(row, "title", None) or "",
                    getattr(row, "subject", None) or "",
                    getattr(row, "topic_subfield", None) or "",
                    _topics_blob(row),
                )
                if part
            ).casefold()
            if not any(term.casefold() in blob for term in terms):
                return False
    cited = int(getattr(row, "cited_by_count", 0) or 0)
    if cited < assignment_filter.min_citations:
        return False
    return True


def _topics_blob(row) -> str:
    stored = getattr(row, "topics_json", None)
    if not isinstance(stored, list):
        return ""
    names = []
    for topic in stored:
        if isinstance(topic, dict):
            names.append(str(topic.get("display_name") or ""))
            sub = topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}
            names.append(str(sub.get("display_name") or ""))
    return " ".join(names)


def _limit_ids(session: Session, statement: Select, limit: int) -> int:
    if limit <= 0:
        return 0
    rows = session.scalars(statement.limit(limit)).all()
    return len(rows)


def pool_meets_floor(session: Session, assignment_filter: AssignmentFilter, floor: int) -> bool:
    """True when at least ``floor`` matching papers exist. Stops at ``floor`` ids."""
    if not assignment_filter.active:
        return True
    seen = 0
    paper_stmt = select(Paper.id).where(
        Paper.public.is_(True),
        Paper.source != "calibration",
        *paper_filter_clauses(Paper, assignment_filter),
    )
    seen += _limit_ids(session, paper_stmt, floor)
    if seen >= floor:
        return True
    corpus_stmt = select(CorpusPaper.id).where(
        CorpusPaper.status == "indexed",
        CorpusPaper.retracted == False,  # noqa: E712
        CorpusPaper.paper_id.is_(None),
        *paper_filter_clauses(CorpusPaper, assignment_filter),
    )
    seen += _limit_ids(session, corpus_stmt, floor - seen)
    return seen >= floor


def widen_assignment_filter(
    session: Session,
    settings: Settings,
    assignment_filter: AssignmentFilter,
) -> AssignmentFilter:
    """Drop the citation tier, then widen the topic, until the floor is met.

    The returned filter never describes a pool smaller than the floor unless
    even the unfiltered corpus is that small. Live counts are not attached.
    """
    if not assignment_filter.active:
        return assignment_filter
    floor = min_filter_pool_size(settings)
    current = assignment_filter
    if pool_meets_floor(session, current, floor):
        return current
    if current.citation_tier != "any":
        current = replace(current, citation_tier="any", widened=True, note=_WIDEN_NOTE)
        if pool_meets_floor(session, current, floor) or not current.topic:
            return current
    topic = current.topic
    seen: set[str] = set()
    while topic and topic not in seen:
        seen.add(topic)
        parent = parent_topic(topic)
        current = replace(current, topic=parent, citation_tier="any", widened=True, note=_WIDEN_NOTE)
        if not current.active or pool_meets_floor(session, current, floor):
            return current
        topic = parent
    if current.active:
        return replace(
            current,
            topic=None,
            citation_tier="any",
            widened=True,
            note=_WIDEN_NOTE,
        )
    return current
