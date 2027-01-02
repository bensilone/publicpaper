"""Explorer queries. Summaries first, then a cached row-limited fallback."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from publicpapers.explorer.queryparse import Node, Term, parse_query
from publicpapers.explorer.stats import rate_payload
from publicpapers.explorer.store import catch_up_confirmed
from publicpapers.explorer.summaries import SUMMARY_DIMENSIONS, rebuild_summaries
from publicpapers.models import (
    ExplorerFunder,
    ExplorerGrant,
    ExplorerInstitution,
    ExplorerQueryCache,
    ExplorerSummary,
    ExplorerTopic,
    ExplorerWork,
    ExplorerWorkCountry,
    ExplorerWorkFunder,
    ExplorerAuthor,
    ExplorerWorkAuthor,
    ExplorerWorkGrant,
    ExplorerWorkInstitution,
    ExplorerWorkTopic,
)
from publicpapers.presentation import paper_lookup_href
from publicpapers.service import as_utc, utcnow

MEASURES = {
    "share_substantive": {
        "label": "Share of confirmed papers with a substantive flag",
        "kind": "paper_share",
        "scale": 100.0,
    },
    "share_citation_note": {
        "label": "Share of confirmed papers with a citation note",
        "kind": "paper_share_notes",
        "scale": 100.0,
    },
    "substantive_per_100_items": {
        "label": "Substantive flags per 100 items",
        "kind": "item_rate",
        "scale": 100.0,
    },
    "citation_notes_per_100_items": {
        "label": "Citation notes per 100 items",
        "kind": "note_rate",
        "scale": 100.0,
    },
}

DIMENSIONS = {
    "country": "Country",
    "institution": "Institution",
    "journal": "Journal",
    "publisher": "Publisher",
    "funder": "Funder",
    "topic": "Topic",
    "field": "Field",
    "subfield": "Subfield",
    "year": "Year",
    "license": "License",
    "oa_status": "Open-access status",
    "grant": "Grant",
}

PRESETS = (
    {
        "id": "country",
        "label": "Substantive-flag share by country",
        "measure": "share_substantive",
        "dimension": "country",
    },
    {
        "id": "funder",
        "label": "Substantive-flag share by funder",
        "measure": "share_substantive",
        "dimension": "funder",
    },
    {
        "id": "journal",
        "label": "Substantive flags per 100 items by journal",
        "measure": "substantive_per_100_items",
        "dimension": "journal",
    },
)

CAVEAT = (
    "These rates describe papers that have been confirmed on Public Paper so far. "
    "The corpus is not a random sample of the literature: it leans toward open-access "
    "and PMC-heavy biomedicine. A flag is a confirmed mismatch with the public record. "
    "Groups smaller than the minimum sample size are hidden. Multi-country and "
    "multi-institution papers count fully in each group."
)

PAGE_SIZE = 25
GROUP_LIMIT = 40
FACET_LIMIT = 24
SUGGEST_LIMIT = 12
CATCH_UP_LIMIT = 250


def _clean(value: str | None, limit: int = 160) -> str:
    return (value or "").strip()[:limit]


def parse_state(params: dict) -> dict:
    measure = _clean(params.get("measure"), 40) or "share_substantive"
    if measure not in MEASURES:
        measure = "share_substantive"
    dimension = _clean(params.get("dimension"), 32) or "country"
    if dimension not in DIMENSIONS:
        dimension = "country"
    chart = _clean(params.get("chart"), 16) or "bar"
    if chart not in {"bar", "table"}:
        chart = "bar"
    page = params.get("page") or 1
    try:
        page_n = max(1, int(page))
    except (TypeError, ValueError):
        page_n = 1
    page_n = min(page_n, 40)
    return {
        "q": _clean(params.get("q")),
        "aq": _clean(params.get("aq"), 400),
        "measure": measure,
        "dimension": dimension,
        "chart": chart,
        "topic": _clean(params.get("topic")),
        "country": _clean(params.get("country"), 80),
        "funder": _clean(params.get("funder")),
        "year": _clean(params.get("year"), 32),
        "journal": _clean(params.get("journal")),
        "license": _clean(params.get("license"), 32),
        "institution": _clean(params.get("institution")),
        "grant": _clean(params.get("grant"), 80),
        "preset": _clean(params.get("preset"), 32),
        "page": page_n,
        "drill": _clean(params.get("drill"), 80),
    }


def state_query(state: dict, **overrides) -> str:
    merged = {**state, **overrides}
    parts = []
    for key in (
        "q",
        "aq",
        "measure",
        "dimension",
        "chart",
        "topic",
        "country",
        "funder",
        "year",
        "journal",
        "license",
        "institution",
        "grant",
        "preset",
        "drill",
    ):
        value = merged.get(key) or ""
        default = {"measure": "share_substantive", "dimension": "country", "chart": "bar"}.get(key)
        if not value or value == default:
            continue
        parts.append(f"{key}={value}")
    page = int(merged.get("page") or 1)
    if page > 1:
        parts.append(f"page={page}")
    return "/findings" + (("?" + "&".join(parts)) if parts else "")


def _has_filters(state: dict) -> bool:
    return any(
        state.get(key)
        for key in ("q", "aq", "topic", "country", "funder", "year", "journal", "license", "institution", "grant", "drill")
    )


def explore(session: Session, params: dict, *, min_n: int, cache_seconds: int, row_limit: int) -> dict:
    state = parse_state(params)
    added = catch_up_confirmed(session, limit=CATCH_UP_LIMIT)
    if added or session.scalar(select(func.count()).select_from(ExplorerSummary)) == 0:
        rebuild_summaries(session)
        session.flush()
    cache_key = _cache_key(state, min_n, row_limit)
    cached = _read_cache(session, cache_key, cache_seconds)
    if cached is not None:
        return cached
    if not _has_filters(state) and state["dimension"] in SUMMARY_DIMENSIONS:
        payload = _from_summaries(session, state, min_n)
        payload["path"] = "summary"
    else:
        payload = _from_fallback(session, state, min_n, row_limit)
        payload["path"] = "fallback"
    payload["state"] = state
    payload["share_href"] = state_query(state)
    payload["caveat"] = CAVEAT
    payload["measures"] = MEASURES
    payload["dimensions"] = DIMENSIONS
    payload["presets"] = PRESETS
    payload["min_n"] = min_n
    _write_cache(session, cache_key, payload, cache_seconds)
    session.commit()
    return payload


def _cache_key(state: dict, min_n: int, row_limit: int) -> str:
    blob = json.dumps({"state": state, "min_n": min_n, "row_limit": row_limit}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def _read_cache(session: Session, key: str, cache_seconds: int) -> dict | None:
    if cache_seconds <= 0:
        return None
    row = session.get(ExplorerQueryCache, key)
    if row is None:
        return None
    if as_utc(row.expires_at) <= utcnow():
        return None
    payload = dict(row.payload or {})
    payload["cached"] = True
    return payload


def _write_cache(session: Session, key: str, payload: dict, cache_seconds: int) -> None:
    if cache_seconds <= 0:
        return
    now = utcnow()
    stale = [
        row.cache_key
        for row in session.scalars(select(ExplorerQueryCache).limit(250))
        if as_utc(row.expires_at) < now
    ]
    if stale:
        session.execute(delete(ExplorerQueryCache).where(ExplorerQueryCache.cache_key.in_(stale)))
    stored = dict(payload)
    stored.pop("cached", None)
    row = session.get(ExplorerQueryCache, key)
    expires = now + timedelta(seconds=int(cache_seconds))
    if row is None:
        session.add(ExplorerQueryCache(cache_key=key, payload=stored, created_at=now, expires_at=expires))
    else:
        row.payload = stored
        row.created_at = now
        row.expires_at = expires
    extra = session.scalar(select(func.count()).select_from(ExplorerQueryCache)) or 0
    if extra > 200:
        oldest = list(
            session.scalars(select(ExplorerQueryCache.cache_key).order_by(ExplorerQueryCache.created_at).limit(extra - 200))
        )
        if oldest:
            session.execute(delete(ExplorerQueryCache).where(ExplorerQueryCache.cache_key.in_(oldest)))


def _measure_from_counts(measure: str, slot: dict, min_n: int) -> dict:
    spec = MEASURES[measure]
    if spec["kind"] == "paper_share":
        return rate_payload(numerator=slot["substantive_papers"], denominator=slot["papers"], min_n=min_n, scale=spec["scale"])
    if spec["kind"] == "paper_share_notes":
        return rate_payload(numerator=slot["citation_note_papers"], denominator=slot["papers"], min_n=min_n, scale=spec["scale"])
    if spec["kind"] == "item_rate":
        return rate_payload(numerator=slot["substantive_items"], denominator=slot["items"], min_n=min_n, scale=spec["scale"])
    return rate_payload(numerator=slot["citation_note_items"], denominator=slot["items"], min_n=min_n, scale=spec["scale"])


def _from_summaries(session: Session, state: dict, min_n: int) -> dict:
    rows = list(
        session.scalars(
            select(ExplorerSummary)
            .where(ExplorerSummary.dimension == state["dimension"])
            .order_by(ExplorerSummary.papers.desc(), ExplorerSummary.dim_key)
            .limit(GROUP_LIMIT)
        )
    )
    groups = []
    for row in rows:
        slot = {
            "papers": row.papers,
            "substantive_papers": row.substantive_papers,
            "citation_note_papers": row.citation_note_papers,
            "items": row.items,
            "substantive_items": row.substantive_items,
            "citation_note_items": row.citation_note_items,
        }
        rate = _measure_from_counts(state["measure"], slot, min_n)
        groups.append(
            {
                "key": row.dim_key,
                "label": row.dim_label or row.dim_key,
                "papers": row.papers,
                "items": row.items,
                "substantive_papers": row.substantive_papers,
                "citation_note_papers": row.citation_note_papers,
                "citation_notes": row.citation_note_items,
                **rate,
            }
        )
    totals = session.get(ExplorerSummary, ("all", "all"))
    papers = _paper_page(session, state, None)
    return {
        "groups": groups,
        "papers": papers["rows"],
        "paper_total": papers["total"],
        "page": papers["page"],
        "page_count": papers["page_count"],
        "facets": _facets_from_summaries(session),
        "totals": {
            "papers": totals.papers if totals else papers["total"],
            "items": totals.items if totals else 0,
            "substantive_papers": totals.substantive_papers if totals else 0,
            "citation_note_papers": totals.citation_note_papers if totals else 0,
        },
        "truncated": False,
        "citation_notes_shown_separately": True,
    }


def _facets_from_summaries(session: Session) -> dict:
    facets = {}
    for dimension in ("topic", "country", "funder", "year", "journal", "license"):
        rows = list(
            session.scalars(
                select(ExplorerSummary)
                .where(ExplorerSummary.dimension == dimension)
                .order_by(ExplorerSummary.papers.desc())
                .limit(FACET_LIMIT)
            )
        )
        facets[dimension] = [{"key": row.dim_key, "label": row.dim_label, "n": row.papers} for row in rows]
    return facets


def _from_fallback(session: Session, state: dict, min_n: int, row_limit: int) -> dict:
    limit = max(50, min(int(row_limit), 8000))
    works = _matching_works(session, state, limit + 1)
    truncated = len(works) > limit
    works = works[:limit]
    groups = _group_works(session, works, state["dimension"], state["measure"], min_n)
    if state.get("drill"):
        works_for_list = [work for work in works if _work_in_group(session, work, state["dimension"], state["drill"])]
    else:
        works_for_list = works
    page = _paginate_works(works_for_list, state["page"])
    totals = _slot_for(works)
    return {
        "groups": groups,
        "papers": page["rows"],
        "paper_total": page["total"],
        "page": page["page"],
        "page_count": page["page_count"],
        "facets": _facets_from_works(session, works),
        "totals": totals,
        "truncated": truncated,
        "citation_notes_shown_separately": True,
    }


def _matching_works(session: Session, state: dict, limit: int) -> list[ExplorerWork]:
    query = select(ExplorerWork).where(ExplorerWork.confirmed.is_(True))
    if state.get("q"):
        needle = f"%{state['q'].casefold()}%"
        query = query.where(ExplorerWork.search_text.like(needle))
    if state.get("year"):
        year = state["year"]
        if ".." in year:
            low, _, high = year.partition("..")
            if low.isdigit():
                query = query.where(ExplorerWork.year >= int(low))
            if high.isdigit():
                query = query.where(ExplorerWork.year <= int(high))
        elif year.isdigit():
            query = query.where(ExplorerWork.year == int(year))
    if state.get("journal"):
        query = query.where(ExplorerWork.journal_name.ilike(f"%{state['journal']}%"))
    if state.get("license"):
        query = query.where(ExplorerWork.license_code == state["license"])
    works = list(session.scalars(query.order_by(ExplorerWork.confirmed_at.desc(), ExplorerWork.doi).limit(limit)))
    if state.get("topic"):
        works = [work for work in works if _has_topic(session, work.id, state["topic"])]
    if state.get("country"):
        wanted = {part.strip().upper() for part in state["country"].split(",") if part.strip()}
        works = [work for work in works if _countries(session, work.id) & wanted]
    if state.get("funder"):
        works = [work for work in works if _has_funder(session, work.id, state["funder"])]
    if state.get("institution"):
        works = [work for work in works if _has_institution(session, work.id, state["institution"])]
    if state.get("grant"):
        works = [work for work in works if _has_grant(session, work.id, state["grant"])]
    tree = parse_query(state.get("aq") or "")
    if tree is not None:
        works = [work for work in works if _eval(session, work, tree)]
    return works


def _has_topic(session: Session, work_id: str, topic: str) -> bool:
    needle = topic.casefold()
    rows = session.execute(
        select(ExplorerTopic.id, ExplorerTopic.display_name, ExplorerTopic.field_name, ExplorerTopic.subfield_name)
        .join(ExplorerWorkTopic, ExplorerWorkTopic.topic_id == ExplorerTopic.id)
        .where(ExplorerWorkTopic.work_id == work_id)
    ).all()
    for topic_id, name, field, subfield in rows:
        blob = " ".join(part or "" for part in (topic_id, name, field, subfield)).casefold()
        if needle in blob:
            return True
    return False


def _countries(session: Session, work_id: str) -> set[str]:
    return {
        code
        for (code,) in session.execute(
            select(ExplorerWorkCountry.country_code).where(ExplorerWorkCountry.work_id == work_id)
        )
    }


def _has_funder(session: Session, work_id: str, funder: str) -> bool:
    needle = funder.casefold()
    rows = session.execute(
        select(ExplorerFunder.id, ExplorerFunder.display_name)
        .join(ExplorerWorkFunder, ExplorerWorkFunder.funder_id == ExplorerFunder.id)
        .where(ExplorerWorkFunder.work_id == work_id)
    ).all()
    return any(needle in (fid or "").casefold() or needle in (name or "").casefold() for fid, name in rows)


def _has_institution(session: Session, work_id: str, institution: str) -> bool:
    needle = institution.casefold()
    rows = session.execute(
        select(ExplorerInstitution.id, ExplorerInstitution.display_name)
        .join(ExplorerWorkInstitution, ExplorerWorkInstitution.institution_id == ExplorerInstitution.id)
        .where(ExplorerWorkInstitution.work_id == work_id)
    ).all()
    return any(needle in (iid or "").casefold() or needle in (name or "").casefold() for iid, name in rows)


def _has_grant(session: Session, work_id: str, grant: str) -> bool:
    needle = grant.replace(" ", "").upper()
    rows = session.execute(
        select(ExplorerGrant.grant_key, ExplorerGrant.grant_raw)
        .join(ExplorerWorkGrant, ExplorerWorkGrant.grant_id == ExplorerGrant.id)
        .where(ExplorerWorkGrant.work_id == work_id)
    ).all()
    return any(needle in (key or "").upper() or needle in (raw or "").replace(" ", "").upper() for key, raw in rows)


def _eval(session: Session, work: ExplorerWork, node: Node) -> bool:
    if node.op == "and":
        return all(_eval(session, work, child) for child in node.children)
    if node.op == "or":
        return any(_eval(session, work, child) for child in node.children)
    if node.op == "not":
        return not _eval(session, work, node.children[0])
    term = node.term
    if term is None:
        return True
    hit = _term_hit(session, work, term)
    return (not hit) if term.exclude else hit


def _term_hit(session: Session, work: ExplorerWork, term: Term) -> bool:
    field = term.field
    if field in {"year", "citations", "items", "flags", "notes"}:
        value = {
            "year": work.year,
            "citations": work.cited_by_count,
            "items": work.item_count,
            "flags": work.substantive_count,
            "notes": work.citation_note_count,
        }[field]
        if value is None:
            return False
        if term.low is not None and value < term.low:
            return False
        if term.high is not None and value > term.high:
            return False
        if term.values:
            return str(int(value)) in term.values or any(str(value) == item for item in term.values)
        return term.low is not None or term.high is not None or not term.values
    values = term.values or [""]
    if field == "title":
        blob = (work.title or "").casefold()
        return any(item.casefold() in blob for item in values)
    if field == "abstract":
        blob = (work.abstract_text or "").casefold()
        return any(item.casefold() in blob for item in values)
    if field == "text":
        blob = work.search_text or ""
        return any(item.casefold() in blob for item in values)
    if field == "topic":
        return any(_has_topic(session, work.id, item) for item in values)
    if field == "country":
        wanted = {item.strip().upper() for item in values}
        return bool(_countries(session, work.id) & wanted)
    if field == "funder":
        return any(_has_funder(session, work.id, item) for item in values)
    if field == "institution":
        return any(_has_institution(session, work.id, item) for item in values)
    if field == "journal":
        blob = (work.journal_name or "").casefold()
        return any(item.casefold() in blob for item in values)
    if field == "publisher":
        blob = (work.publisher or "").casefold()
        return any(item.casefold() in blob for item in values)
    if field == "license":
        code = (work.license_code or "").casefold()
        return any(item.casefold() == code or item.casefold() in code for item in values)
    if field == "oa":
        status = (work.oa_status or "").casefold()
        return any(item.casefold() == status or (item.casefold() in {"1", "true", "yes"} and work.is_oa) for item in values)
    if field == "grant":
        return any(_has_grant(session, work.id, item) for item in values)
    if field == "author":
        rows = session.execute(
            select(ExplorerAuthor.display_name)
            .join(ExplorerWorkAuthor, ExplorerWorkAuthor.author_id == ExplorerAuthor.id)
            .where(ExplorerWorkAuthor.work_id == work.id)
        ).all()
        names = " ".join((name or "") for (name,) in rows).casefold()
        return any(item.casefold() in names for item in values)
    return False


def _slot_for(works: list[ExplorerWork]) -> dict:
    return {
        "papers": len(works),
        "substantive_papers": sum(int(work.has_substantive) for work in works),
        "citation_note_papers": sum(int(work.has_citation_note) for work in works),
        "items": sum(int(work.item_count or 0) for work in works),
        "substantive_items": sum(int(work.substantive_count or 0) for work in works),
        "citation_note_items": sum(int(work.citation_note_count or 0) for work in works),
    }


def _group_works(session: Session, works: list[ExplorerWork], dimension: str, measure: str, min_n: int) -> list[dict]:
    buckets: dict[str, dict] = {}
    labels: dict[str, str] = {}
    for work in works:
        for key, label in _dimension_values(session, work, dimension):
            slot = buckets.setdefault(
                key,
                {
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
                continue
            slot["seen"].add(work.id)
            slot["papers"] += 1
            slot["substantive_papers"] += int(work.has_substantive)
            slot["citation_note_papers"] += int(work.has_citation_note)
            slot["items"] += int(work.item_count or 0)
            slot["substantive_items"] += int(work.substantive_count or 0)
            slot["citation_note_items"] += int(work.citation_note_count or 0)
            labels[key] = label
    rows = []
    for key, slot in buckets.items():
        rate = _measure_from_counts(measure, slot, min_n)
        rows.append(
            {
                "key": key,
                "label": labels.get(key) or key,
                "papers": slot["papers"],
                "items": slot["items"],
                "substantive_papers": slot["substantive_papers"],
                "citation_note_papers": slot["citation_note_papers"],
                "citation_notes": slot["citation_note_items"],
                **rate,
            }
        )
    rows.sort(key=lambda row: (-(row["rate"] or -1), -row["n"], row["label"]))
    return rows[:GROUP_LIMIT]


def _dimension_values(session: Session, work: ExplorerWork, dimension: str) -> list[tuple[str, str]]:
    if dimension == "year":
        key = str(work.year or "")
        return [(key, key or "Unknown")] if key else []
    if dimension == "license":
        key = work.license_code or "unknown"
        return [(key, key)]
    if dimension == "oa_status":
        key = work.oa_status or "unknown"
        return [(key, key)]
    if dimension == "journal":
        key = work.journal_id or (work.journal_name or "")
        return [(key, work.journal_name or key)] if key else []
    if dimension == "publisher":
        key = (work.publisher or "").casefold()
        return [(key, work.publisher or key)] if key else []
    if dimension == "country":
        return [(code, code) for code in sorted(_countries(session, work.id))]
    if dimension == "institution":
        rows = session.execute(
            select(ExplorerInstitution.id, ExplorerInstitution.display_name)
            .join(ExplorerWorkInstitution, ExplorerWorkInstitution.institution_id == ExplorerInstitution.id)
            .where(ExplorerWorkInstitution.work_id == work.id)
        ).all()
        return [(iid, name or iid) for iid, name in rows]
    if dimension == "funder":
        rows = session.execute(
            select(ExplorerFunder.id, ExplorerFunder.display_name)
            .join(ExplorerWorkFunder, ExplorerWorkFunder.funder_id == ExplorerFunder.id)
            .where(ExplorerWorkFunder.work_id == work.id)
        ).all()
        seen = {}
        for fid, name in rows:
            seen[fid] = name or fid
        return list(seen.items())
    if dimension == "grant":
        rows = session.execute(
            select(ExplorerGrant.grant_key, ExplorerGrant.grant_raw)
            .join(ExplorerWorkGrant, ExplorerWorkGrant.grant_id == ExplorerGrant.id)
            .where(ExplorerWorkGrant.work_id == work.id)
        ).all()
        return [(key, raw or key) for key, raw in rows]
    if dimension in {"topic", "field", "subfield"}:
        rows = session.execute(
            select(ExplorerTopic)
            .join(ExplorerWorkTopic, ExplorerWorkTopic.topic_id == ExplorerTopic.id)
            .where(ExplorerWorkTopic.work_id == work.id)
        ).scalars()
        values = []
        for topic in rows:
            if dimension == "topic":
                values.append((topic.id, topic.display_name or topic.id))
            elif dimension == "field" and topic.field_name:
                values.append((topic.field_name.casefold(), topic.field_name))
            elif dimension == "subfield" and topic.subfield_name:
                values.append((topic.subfield_name.casefold(), topic.subfield_name))
        return values
    return []


def _work_in_group(session: Session, work: ExplorerWork, dimension: str, key: str) -> bool:
    return any(item_key == key for item_key, _label in _dimension_values(session, work, dimension))


def _paper_row(work: ExplorerWork) -> dict:
    return {
        "doi": work.doi,
        "title": work.title,
        "year": work.year,
        "journal": work.journal_name,
        "href": paper_lookup_href(doi=work.doi),
        "item_count": work.item_count,
        "substantive_count": work.substantive_count,
        "citation_note_count": work.citation_note_count,
        "consistent_count": work.consistent_count,
        "license_code": work.license_code,
        "full_text_ok": bool(work.full_text_ok),
        "cited_by_count": work.cited_by_count,
    }


def _paginate_works(works: list[ExplorerWork], page: int) -> dict:
    total = len(works)
    page_count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), page_count)
    start = (page - 1) * PAGE_SIZE
    rows = [_paper_row(work) for work in works[start : start + PAGE_SIZE]]
    return {"rows": rows, "total": total, "page": page, "page_count": page_count}


def _paper_page(session: Session, state: dict, works: list[ExplorerWork] | None) -> dict:
    if works is None:
        query = select(ExplorerWork).where(ExplorerWork.confirmed.is_(True))
        total = int(session.scalar(select(func.count()).select_from(ExplorerWork).where(ExplorerWork.confirmed.is_(True))) or 0)
        page_count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(max(1, state["page"]), page_count)
        rows = list(
            session.scalars(
                query.order_by(ExplorerWork.confirmed_at.desc(), ExplorerWork.doi)
                .offset((page - 1) * PAGE_SIZE)
                .limit(PAGE_SIZE)
            )
        )
        return {"rows": [_paper_row(work) for work in rows], "total": total, "page": page, "page_count": page_count}
    return _paginate_works(works, state["page"])


def _facets_from_works(session: Session, works: list[ExplorerWork]) -> dict:
    counts: dict[str, dict[str, dict]] = {name: {} for name in ("topic", "country", "funder", "year", "journal", "license")}
    for work in works:
        if work.year:
            slot = counts["year"].setdefault(str(work.year), {"key": str(work.year), "label": str(work.year), "n": 0})
            slot["n"] += 1
        if work.license_code:
            slot = counts["license"].setdefault(work.license_code, {"key": work.license_code, "label": work.license_code, "n": 0})
            slot["n"] += 1
        if work.journal_id or work.journal_name:
            key = work.journal_id or work.journal_name or ""
            slot = counts["journal"].setdefault(key, {"key": key, "label": work.journal_name or key, "n": 0})
            slot["n"] += 1
        for code in _countries(session, work.id):
            slot = counts["country"].setdefault(code, {"key": code, "label": code, "n": 0})
            slot["n"] += 1
        for key, label in _dimension_values(session, work, "topic"):
            slot = counts["topic"].setdefault(key, {"key": key, "label": label, "n": 0})
            slot["n"] += 1
        for key, label in _dimension_values(session, work, "funder"):
            slot = counts["funder"].setdefault(key, {"key": key, "label": label, "n": 0})
            slot["n"] += 1
    facets = {}
    for name, bucket in counts.items():
        rows = sorted(bucket.values(), key=lambda row: (-row["n"], row["label"]))[:FACET_LIMIT]
        facets[name] = rows
    return facets


def suggest(session: Session, q: str) -> list[dict]:
    needle = _clean(q, 80)
    if len(needle) < 2:
        return []
    like = f"%{needle}%"
    rows = []
    for topic in session.scalars(
        select(ExplorerTopic).where(ExplorerTopic.display_name.ilike(like)).order_by(ExplorerTopic.display_name).limit(SUGGEST_LIMIT)
    ):
        rows.append({"kind": "topic", "key": topic.id, "label": topic.display_name})
    if len(rows) < SUGGEST_LIMIT:
        for funder in session.scalars(
            select(ExplorerFunder).where(ExplorerFunder.display_name.ilike(like)).limit(SUGGEST_LIMIT - len(rows))
        ):
            rows.append({"kind": "funder", "key": funder.id, "label": funder.display_name})
    return rows[:SUGGEST_LIMIT]
