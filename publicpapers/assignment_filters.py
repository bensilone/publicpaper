"""Optional assignment filters: broad topic, sub-category, and citation tier.

A narrow bucket is used only when the indexed corpus and open pool together
hold at least ``min_filter_pool_size`` matching papers. The floor check reads
at most that many ids. It never returns a live count.

Sub-category predicates use exact OpenAlex field and subfield ids. Citation
tiers use ``cited_by_count >= N``. Neither path uses LIKE or COALESCE.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace

from sqlalchemy import Select, or_, select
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
_FLOOR_CACHE_TTL_SECONDS = 300
_floor_cache_lock = threading.Lock()
_floor_cache: dict[tuple, tuple[float, "AssignmentFilter"]] = {}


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


def reset_filter_pool_cache() -> None:
    """Drop cached floor decisions. Tests call this between cases."""
    with _floor_cache_lock:
        _floor_cache.clear()


def _cache_key(assignment_filter: AssignmentFilter, floor: int) -> tuple:
    return (
        assignment_filter.requested_topic or assignment_filter.topic,
        assignment_filter.requested_citation_tier or assignment_filter.citation_tier,
        floor,
    )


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
        if subfield_ids:
            choices.append(model.topic_subfield_id.in_(subfield_ids))
        if field_ids:
            choices.append(model.topic_field_id.in_(field_ids))
        if choices:
            clauses.append(or_(*choices) if len(choices) > 1 else choices[0])
        else:
            parent = spec.get("parent")
            if parent in FIELDS:
                clauses.append(model.field == parent)
    if assignment_filter.min_citations > 0:
        clauses.append(model.cited_by_count >= assignment_filter.min_citations)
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
        sub_id = str(getattr(row, "topic_subfield_id", None) or "")
        field_id = str(getattr(row, "topic_field_id", None) or "")
        if subfield_ids or field_ids:
            if not ((sub_id and sub_id in subfield_ids) or (field_id and field_id in field_ids)):
                return False
        else:
            parent = spec.get("parent")
            if parent in FIELDS and getattr(row, "field", None) != parent:
                return False
    cited = getattr(row, "cited_by_count", None)
    if assignment_filter.min_citations > 0 and (cited is None or int(cited) < assignment_filter.min_citations):
        return False
    return True


def _limit_ids(session: Session, statement: Select, limit: int) -> int:
    if limit <= 0:
        return 0
    rows = session.scalars(statement.limit(limit)).all()
    return len(rows)


def pool_floor_statements(assignment_filter: AssignmentFilter) -> tuple[Select, Select]:
    """The two LIMIT probes used by the floor check. Exposed for SQL tests."""
    paper_stmt = select(Paper.id).where(
        Paper.public.is_(True),
        Paper.source != "calibration",
        *paper_filter_clauses(Paper, assignment_filter),
    )
    corpus_stmt = select(CorpusPaper.id).where(
        CorpusPaper.status == "indexed",
        CorpusPaper.retracted == False,  # noqa: E712
        CorpusPaper.paper_id.is_(None),
        *paper_filter_clauses(CorpusPaper, assignment_filter),
    )
    return paper_stmt, corpus_stmt


def pool_meets_floor(session: Session, assignment_filter: AssignmentFilter, floor: int) -> bool:
    """True when at least ``floor`` matching papers exist. Stops at ``floor`` ids."""
    if not assignment_filter.active:
        return True
    paper_stmt, corpus_stmt = pool_floor_statements(assignment_filter)
    seen = _limit_ids(session, paper_stmt, floor)
    if seen >= floor:
        return True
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
    Repeated calls with the same request reuse a short in-process cache.
    """
    if not assignment_filter.active:
        return assignment_filter
    floor = min_filter_pool_size(settings)
    key = _cache_key(assignment_filter, floor)
    now = time.monotonic()
    with _floor_cache_lock:
        cached = _floor_cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
    current = assignment_filter
    if pool_meets_floor(session, current, floor):
        result = current
    else:
        result = _widen_uncached(session, current, floor)
    with _floor_cache_lock:
        _floor_cache[key] = (now + _FLOOR_CACHE_TTL_SECONDS, result)
    return result


def _widen_uncached(session: Session, assignment_filter: AssignmentFilter, floor: int) -> AssignmentFilter:
    current = assignment_filter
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
