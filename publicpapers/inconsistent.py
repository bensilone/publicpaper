"""Public surfaces for confirmed inconsistent findings.

Queries stay on indexed columns. Impact scores are stored on the item and
refreshed with the homepage snapshot, so a page request does not aggregate
the corpus. Only confirmed flag labels on public, fully confirmed papers
are eligible.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import urlencode

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from publicpapers.fields import FIELD_LABELS
from publicpapers.finding_cards import (
    decorate_card,
    finding_permalink,
    has_concrete_values,
    has_structured_display_values,
)
from publicpapers.impact import discrepancy_size, impact_score
from publicpapers.labels import FLAG_LABELS, finding_tier, is_substantive_flag, label_text
from publicpapers.models import CorpusPaper, Item, Paper
from publicpapers.presentation import decorate_finding_display
from publicpapers.service import (
    _FINDING_KIND_VALUES,
    _clean_findings_text,
    _display_text,
    _like_escape,
    _paper_authors,
    as_utc,
    check_label,
    finding_category_clauses,
    paper_source_links,
    recomputed_text,
    sanitize_evidence,
    utcnow,
)
from publicpapers.topics import resolve_topic_name

CARD_PAGE_SIZE = 12
LIST_PAGE_SIZE = 25
FEATURED_EXTRA = 4
SCORE_REFRESH_LIMIT = 5000

SORTS = ("impact", "date", "citations", "discrepancy", "confirmations")
VIEWS = ("cards", "list")

_FLAG_TUPLE = tuple(sorted(FLAG_LABELS))
_SUBSTANTIVE_FLAG_TUPLE = tuple(sorted(label for label in FLAG_LABELS if is_substantive_flag(label)))


def _eligible_clauses() -> list:
    """Same public bar as a paper page, restricted to confirmed flag labels."""
    return [
        Paper.public.is_(True),
        Paper.source != "calibration",
        Paper.confirmed_at.is_not(None),
        Paper.doi.is_not(None),
        Item.is_hidden_test.is_(False),
        Item.confirmed_at.is_not(None),
        Item.confirmed_label.in_(_FLAG_TUPLE),
    ]


def _journal_map(session: Session, paper_ids: list[str]) -> dict[str, str]:
    journals: dict[str, str] = {}
    if not paper_ids:
        return journals
    for paper_id, journal in session.execute(
        select(CorpusPaper.paper_id, CorpusPaper.journal).where(
            CorpusPaper.paper_id.in_(paper_ids),
            CorpusPaper.journal.is_not(None),
        )
    ):
        if paper_id and journal and paper_id not in journals:
            cleaned = str(journal).strip()
            if cleaned:
                journals[paper_id] = cleaned
    return journals


def _scorecard_map(session: Session, paper_ids: list[str]) -> dict[str, dict]:
    """Consistent vs total confirmed items, for papers on the current page only."""
    cards: dict[str, dict] = {}
    if not paper_ids:
        return cards
    rows = session.execute(
        select(
            Item.paper_id,
            func.count().label("total"),
            func.sum(case((Item.confirmed_label.in_(_FLAG_TUPLE), 0), else_=1)).label("consistent"),
        )
        .where(
            Item.paper_id.in_(paper_ids),
            Item.is_hidden_test.is_(False),
            Item.confirmed_at.is_not(None),
        )
        .group_by(Item.paper_id)
    ).all()
    for paper_id, total, consistent in rows:
        total_n = int(total or 0)
        consistent_n = int(consistent or 0)
        cards[paper_id] = {
            "item_count": total_n,
            "consistent_count": consistent_n,
            "scorecard": f"{consistent_n} of {total_n} items consistent" if total_n else "",
        }
    return cards


def _write_impact_score(item: Item, paper: Paper, *, now: datetime) -> tuple[float, float]:
    evidence = item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else {}
    discrepancy = discrepancy_size(evidence, item.confirmed_label)
    score = impact_score(
        evidence=evidence,
        label=item.confirmed_label,
        cited_by_count=paper.cited_by_count,
        confirmed_at=as_utc(item.confirmed_at) if item.confirmed_at is not None else None,
        supporters=item.supporter_count,
        now=now,
    )
    return score, discrepancy


def refresh_impact_scores(session: Session, *, now: datetime | None = None, limit: int = SCORE_REFRESH_LIMIT) -> int:
    """Score unscored rows, then a bounded slice of rows whose stored score changed.

    A snapshot refresh never rewrites every eligible finding. Missing scores
    are filled first so older rows are not stranded behind the newest 5,000.
    """
    current = now or utcnow()
    budget = max(0, int(limit))
    updated = 0
    missing = session.execute(
        select(Item, Paper)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*_eligible_clauses(), Item.impact_score.is_(None))
        .order_by(Item.confirmed_at.asc(), Item.id)
        .limit(budget)
    ).all()
    for item, paper in missing:
        score, discrepancy = _write_impact_score(item, paper, now=current)
        item.impact_score = score
        item.discrepancy_rel = discrepancy
        updated += 1
    remaining = budget - updated
    if remaining > 0:
        scored_count = int(
            session.scalar(
                select(func.count())
                .select_from(Item)
                .join(Paper, Paper.id == Item.paper_id)
                .where(*_eligible_clauses(), Item.impact_score.is_not(None))
            )
            or 0
        )
        if scored_count:
            offset = (int(current.timestamp()) // 1800 * remaining) % scored_count
            changed = session.execute(
                select(Item, Paper)
                .join(Paper, Paper.id == Item.paper_id)
                .where(*_eligible_clauses(), Item.impact_score.is_not(None))
                .order_by(Item.id)
                .offset(offset)
                .limit(remaining)
            ).all()
            if len(changed) < remaining and offset:
                changed.extend(
                    session.execute(
                        select(Item, Paper)
                        .join(Paper, Paper.id == Item.paper_id)
                        .where(*_eligible_clauses(), Item.impact_score.is_not(None))
                        .order_by(Item.id)
                        .limit(remaining - len(changed))
                    ).all()
                )
            for item, paper in changed:
                score, discrepancy = _write_impact_score(item, paper, now=current)
                if item.impact_score != score or item.discrepancy_rel != discrepancy:
                    item.impact_score = score
                    item.discrepancy_rel = discrepancy
                    updated += 1
    if updated:
        session.flush()
    return updated


def _public_row(item: Item, paper: Paper, journal: str | None) -> dict:
    evidence = sanitize_evidence(item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else None)
    check = evidence.get("check")
    check_name = check if isinstance(check, str) else None
    confirmed = as_utc(item.confirmed_at)
    field = paper.field or "other"
    row = {
        "item_id": item.id,
        "doi": paper.doi,
        "paper_id": paper.id,
        "title": _display_text(paper.title) or paper.doi,
        "journal": journal,
        "year": paper.year,
        "authors": _paper_authors(paper),
        "field": field,
        "field_label": FIELD_LABELS.get(field, field),
        "topic_field": paper.topic_field,
        "topic_subfield": paper.topic_subfield,
        "pmcid": paper.pmcid,
        "cited_by_count": paper.cited_by_count or 0,
        "source_links": paper_source_links(paper),
        "kind": item.kind,
        "check": check_name or item.kind,
        "check_label": check_label(check_name, item.kind),
        "label": item.confirmed_label,
        "label_text": label_text(item.confirmed_label or ""),
        "tier": finding_tier(item.confirmed_label or ""),
        "quote": _display_text(item.confirmed_quote),
        "evidence": evidence,
        "recomputed": recomputed_text(evidence),
        "supporters": item.supporter_count,
        "impact_score": item.impact_score,
        "discrepancy_rel": item.discrepancy_rel,
        "confirmed_at": confirmed.isoformat(),
        "confirmed_on": confirmed.strftime("%d %b %Y").lstrip("0"),
        "permalink": finding_permalink(item.id),
    }
    decorate_finding_display(row)
    return decorate_card(row, paper=paper)


def _filter_clauses(
    *,
    kind: str | None,
    category: str | None,
    journal: str | None,
    year: int | None,
    q: str | None,
) -> list:
    clauses = _eligible_clauses()
    if kind:
        clauses.append(Item.confirmed_evidence["check"].as_string() == kind)
    clauses.extend(finding_category_clauses(category))
    if year is not None:
        clauses.append(Paper.year == year)
    if journal:
        pattern = f"%{_like_escape(journal)}%"
        clauses.append(
            Paper.id.in_(
                select(CorpusPaper.paper_id).where(
                    CorpusPaper.paper_id.is_not(None),
                    CorpusPaper.journal.ilike(pattern, escape="\\"),
                )
            )
        )
    if q:
        pattern = f"%{_like_escape(q)}%"
        journal_ids = select(CorpusPaper.paper_id).where(
            CorpusPaper.paper_id.is_not(None),
            CorpusPaper.journal.ilike(pattern, escape="\\"),
        )
        clauses.append(or_(Paper.title.ilike(pattern, escape="\\"), Paper.id.in_(journal_ids)))
    return clauses


def _order(sort: str):
    if sort == "date":
        return (Item.confirmed_at.desc(), Item.id)
    if sort == "citations":
        return (Paper.cited_by_count.desc().nullslast(), Item.impact_score.desc().nullslast(), Item.id)
    if sort == "discrepancy":
        return (Item.discrepancy_rel.desc().nullslast(), Item.id)
    if sort == "confirmations":
        return (Item.supporter_count.desc(), Item.impact_score.desc().nullslast(), Item.id)
    return (Item.impact_score.desc().nullslast(), Item.confirmed_at.desc(), Item.id)


def parse_year(value: str | None) -> int | None:
    text = " ".join((value or "").split())
    if not text:
        return None
    try:
        year = int(text)
    except ValueError:
        return None
    if year < 1800 or year > 2100:
        return None
    return year


def list_inconsistent_findings(
    session: Session,
    *,
    page: int = 1,
    view: str = "cards",
    sort: str = "impact",
    kind: str = "",
    category: str = "",
    journal: str = "",
    year: str = "",
    q: str = "",
) -> dict:
    view = view if view in VIEWS else "cards"
    sort = sort if sort in SORTS else "impact"
    kind = kind if kind in _FINDING_KIND_VALUES else ""
    category = _clean_findings_text(category, 80) or ""
    if category:
        try:
            category = resolve_topic_name(category) or category
        except ValueError:
            pass
    journal = _clean_findings_text(journal, 160) or ""
    q = _clean_findings_text(q, 160) or ""
    year_n = parse_year(year)
    if page < 1:
        page = 1
    limit = LIST_PAGE_SIZE if view == "list" else CARD_PAGE_SIZE
    clauses = _filter_clauses(
        kind=kind or None,
        category=category or None,
        journal=journal or None,
        year=year_n,
        q=q or None,
    )
    total = int(
        session.scalar(
            select(func.count())
            .select_from(Item)
            .join(Paper, Paper.id == Item.paper_id)
            .where(*clauses)
        )
        or 0
    )
    rows = session.execute(
        select(Item, Paper)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*clauses)
        .order_by(*_order(sort))
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    paper_ids = list({paper.id for _item, paper in rows})
    journals = _journal_map(session, paper_ids)
    scorecards = _scorecard_map(session, paper_ids)
    findings = []
    for item, paper in rows:
        card = _public_row(item, paper, journals.get(paper.id))
        card.update(scorecards.get(paper.id) or {})
        findings.append(card)
    page_count = max(1, (total + limit - 1) // limit) if total else 1
    if page > page_count:
        page = page_count
    return {
        "view": view,
        "sort": sort,
        "kind": kind,
        "category": category,
        "journal": journal,
        "year": str(year_n) if year_n else "",
        "q": q,
        "page": page,
        "limit": limit,
        "total": total,
        "page_count": page_count,
        "findings": findings,
        "filtered": bool(kind or category or journal or year_n or q),
    }


def findings_href(
    *,
    view: str = "cards",
    sort: str = "impact",
    kind: str = "",
    category: str = "",
    journal: str = "",
    year: str = "",
    q: str = "",
    page: int | None = None,
) -> str:
    params: list[tuple[str, str]] = []
    if view and view != "cards":
        params.append(("view", view))
    if sort and sort != "impact":
        params.append(("sort", sort))
    if kind:
        params.append(("kind", kind))
    if category:
        params.append(("category", category))
    if journal:
        params.append(("journal", journal))
    if year:
        params.append(("year", year))
    if q:
        params.append(("q", q))
    if page is not None and page > 1:
        params.append(("page", str(page)))
    if not params:
        return "/findings/items"
    return "/findings/items?" + urlencode(params)


def _item_has_concrete_values(item: Item) -> bool:
    evidence = item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else {}
    return has_concrete_values(evidence, item.confirmed_label)


def _item_has_structured_display(item: Item) -> bool:
    evidence = item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else {}
    return has_structured_display_values(evidence, item.confirmed_label)


def _featured_candidates(session: Session, *, since: datetime | None = None, limit: int = 250) -> list[tuple[Item, Paper]]:
    clauses = list(_eligible_clauses())
    if since is not None:
        clauses.append(Item.confirmed_at >= since)
    rows = list(
        session.execute(
            select(Item, Paper)
            .join(Paper, Paper.id == Item.paper_id)
            .where(*clauses)
            .order_by(Item.impact_score.desc().nullslast(), Item.confirmed_at.desc(), Item.id)
            .limit(limit)
        ).all()
    )
    return [pair for pair in rows if _item_has_structured_display(pair[0])]


def _unique_paper_rows(rows: list[tuple[Item, Paper]]) -> list[tuple[Item, Paper]]:
    """Keep one card per paper, preferring a card that shows printed numbers."""
    chosen: dict[str, tuple[Item, Paper]] = {}
    order: list[str] = []
    for item, paper in rows:
        current = chosen.get(paper.id)
        if current is None:
            chosen[paper.id] = (item, paper)
            order.append(paper.id)
            continue
        current_item, _current_paper = current
        if _item_has_concrete_values(item) and not _item_has_concrete_values(current_item):
            chosen[paper.id] = (item, paper)
    ranked = [chosen[paper_id] for paper_id in order]
    ranked.sort(
        key=lambda pair: (
            0 if _item_has_concrete_values(pair[0]) else 1,
            -(pair[0].impact_score or 0.0),
            -(as_utc(pair[0].confirmed_at).timestamp() if pair[0].confirmed_at is not None else 0.0),
            pair[0].id,
        )
    )
    return ranked


def featured_findings(session: Session, *, extra: int = FEATURED_EXTRA) -> dict:
    """Finding of the week plus the next highest-impact cards, one per paper."""
    now = utcnow()
    week_ago = now - timedelta(days=7)
    week_rows = _unique_paper_rows(_featured_candidates(session, since=week_ago))
    if not week_rows:
        week_rows = _unique_paper_rows(_featured_candidates(session))
    week_row = week_rows[0] if week_rows else None
    featured_paper_id = week_row[1].id if week_row is not None else None
    extra_rows = [
        row
        for row in _unique_paper_rows(_featured_candidates(session))
        if featured_paper_id is None or row[1].id != featured_paper_id
    ][:extra]
    paper_ids = []
    if week_row is not None:
        paper_ids.append(week_row[1].id)
    paper_ids.extend(paper.id for _item, paper in extra_rows)
    journals = _journal_map(session, list(set(paper_ids)))
    scorecards = _scorecard_map(session, list(set(paper_ids)))
    week_card = None
    if week_row is not None:
        item, paper = week_row
        week_card = _public_row(item, paper, journals.get(paper.id))
        week_card.update(scorecards.get(paper.id) or {})
    extras = []
    for item, paper in extra_rows:
        card = _public_row(item, paper, journals.get(paper.id))
        card.update(scorecards.get(paper.id) or {})
        extras.append(card)
    headline = inconsistency_headline(session)
    return {
        "finding_of_the_week": week_card,
        "featured_findings": extras,
        "inconsistency_headline": headline,
    }


def _flagged_paper_ids():
    """Confirmed public papers with at least one confirmed flag item."""
    return (
        select(Item.paper_id)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*_eligible_clauses())
        .distinct()
    )


def _substantive_flag_paper_ids():
    """Flagged papers that have at least one substantive confirmed flag."""
    return (
        select(Item.paper_id)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*_eligible_clauses(), Item.confirmed_label.in_(_SUBSTANTIVE_FLAG_TUPLE))
        .distinct()
    )


def format_papers_headline(
    *,
    papers: int,
    substantive: int,
    citation_notes: int,
    citations: int,
) -> str:
    """Paper-based homepage summary. Empty when no confirmed issue papers exist."""
    paper_n = max(0, int(papers or 0))
    if not paper_n:
        return ""
    substantive_n = max(0, int(substantive or 0))
    notes_n = max(0, int(citation_notes or 0))
    cited_n = max(0, int(citations or 0))
    paper_noun = "paper" if paper_n == 1 else "papers"
    note_noun = "citation note" if notes_n == 1 else "citation notes"
    subject = "This paper is" if paper_n == 1 else "These papers are"
    time_noun = "time" if cited_n == 1 else "times"
    return (
        f"{paper_n:,} {paper_noun} with confirmed issues: "
        f"{substantive_n:,} substantive, {notes_n:,} {note_noun}. "
        f"{subject} cited {cited_n:,} {time_noun}"
    )


def inconsistency_headline(session: Session) -> dict:
    """Confirmed-issue papers, split into substantive flags and citation notes.

    Uses the same public confirmed-flag bar as the findings pages. A paper
    counts once. Any substantive flag puts it in the substantive bucket;
    papers whose flags are only citation notes go in the citation-note
    bucket. Neutral notes such as a lookup miss stay off this line. Citation
    totals sum each included paper once.
    """
    papers = int(
        session.scalar(select(func.count()).select_from(_flagged_paper_ids().subquery())) or 0
    )
    substantive = int(
        session.scalar(select(func.count()).select_from(_substantive_flag_paper_ids().subquery()))
        or 0
    )
    citation_notes = max(0, papers - substantive)
    cited = int(
        session.scalar(
            select(func.coalesce(func.sum(func.coalesce(Paper.cited_by_count, 0)), 0)).where(
                Paper.id.in_(_flagged_paper_ids())
            )
        )
        or 0
    )
    text = format_papers_headline(
        papers=papers,
        substantive=substantive,
        citation_notes=citation_notes,
        citations=cited,
    )
    return {
        "count": papers,
        "papers": papers,
        "substantive": substantive,
        "citation_notes": citation_notes,
        "citations": cited,
        "text": text,
    }


def load_finding(session: Session, item_id: str) -> dict | None:
    """One confirmed inconsistent finding, or None when it is not public."""
    cleaned = (item_id or "").strip()
    if not cleaned or len(cleaned) > 36:
        return None
    row = session.execute(
        select(Item, Paper)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*_eligible_clauses(), Item.id == cleaned)
    ).first()
    if row is None:
        return None
    item, paper = row
    if item.impact_score is None:
        evidence = item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else {}
        item.discrepancy_rel = discrepancy_size(evidence, item.confirmed_label)
        item.impact_score = impact_score(
            evidence=evidence,
            label=item.confirmed_label,
            cited_by_count=paper.cited_by_count,
            confirmed_at=as_utc(item.confirmed_at) if item.confirmed_at is not None else None,
            supporters=item.supporter_count,
        )
        session.flush()
    journals = _journal_map(session, [paper.id])
    card = _public_row(item, paper, journals.get(paper.id))
    card.update(_scorecard_map(session, [paper.id]).get(paper.id) or {})
    return card


def year_choices(session: Session) -> list[int]:
    rows = session.scalars(
        select(Paper.year)
        .join(Item, Item.paper_id == Paper.id)
        .where(*_eligible_clauses(), Paper.year.is_not(None))
        .distinct()
        .order_by(Paper.year.desc())
        .limit(40)
    ).all()
    return [int(year) for year in rows if year]


def journal_choices(session: Session) -> list[str]:
    rows = session.scalars(
        select(CorpusPaper.journal)
        .join(Paper, Paper.id == CorpusPaper.paper_id)
        .join(Item, Item.paper_id == Paper.id)
        .where(*_eligible_clauses(), CorpusPaper.journal.is_not(None))
        .distinct()
        .order_by(CorpusPaper.journal)
        .limit(80)
    ).all()
    names = []
    seen = set()
    for journal in rows:
        cleaned = str(journal or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            names.append(cleaned)
    return names
