"""Write explorer rows from papers and from enrichment payloads."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from publicpapers.checks.references import norm_doi
from publicpapers.corpus.license import classify_license, paper_may_show_full_text
from publicpapers.explorer.ids import funder_id_for, name_key, normalize_grant_id
from publicpapers.labels import is_citation_note, is_substantive_flag
from publicpapers.models import (
    CorpusPaper,
    ExplorerAuthor,
    ExplorerFunder,
    ExplorerGrant,
    ExplorerInstitution,
    ExplorerJournal,
    ExplorerTopic,
    ExplorerWork,
    ExplorerWorkAuthor,
    ExplorerWorkCountry,
    ExplorerWorkFunder,
    ExplorerWorkGrant,
    ExplorerWorkInstitution,
    ExplorerWorkTopic,
    Item,
    Paper,
)
from publicpapers.service import new_id, utcnow

_PUBLIC_LABELS_SKIP = {"not_applicable", ""}


def _doi(value: str | None) -> str:
    return norm_doi(value or "")


def search_blob(work: ExplorerWork, topic_names: list[str] | None = None) -> str:
    parts = [work.title or "", work.abstract_text or "", work.journal_name or "", work.publisher or ""]
    parts.extend(topic_names or [])
    return " ".join(part for part in parts if part).casefold()[:8000]


def outcome_counts(session: Session, paper_id: str) -> dict:
    rows = session.execute(
        select(Item.confirmed_label).where(
            Item.paper_id == paper_id,
            Item.is_hidden_test.is_(False),
            Item.retired_at.is_(None),
            Item.confirmed_at.is_not(None),
        )
    ).all()
    substantive = citation = consistent = 0
    items = 0
    for (label,) in rows:
        name = label or ""
        if name in _PUBLIC_LABELS_SKIP:
            continue
        items += 1
        if is_substantive_flag(name):
            substantive += 1
        elif is_citation_note(name):
            citation += 1
        else:
            consistent += 1
    return {
        "item_count": items,
        "substantive_count": substantive,
        "citation_note_count": citation,
        "consistent_count": consistent,
        "has_substantive": substantive > 0,
        "has_citation_note": citation > 0,
    }


def _corpus_for(session: Session, paper: Paper) -> CorpusPaper | None:
    clauses = []
    if paper.id:
        clauses.append(CorpusPaper.paper_id == paper.id)
    if paper.doi:
        clauses.append(CorpusPaper.doi == paper.doi)
    if not clauses:
        return None
    from sqlalchemy import or_

    return session.scalar(select(CorpusPaper).where(or_(*clauses)).limit(1))


def upsert_confirmed_paper(session: Session, paper: Paper) -> ExplorerWork | None:
    """Copy a confirmed public paper into explorer_works. No network."""
    doi = _doi(paper.doi)
    if not doi or not paper.public or paper.source == "calibration" or paper.confirmed_at is None:
        return None
    work = session.scalar(select(ExplorerWork).where(ExplorerWork.doi == doi))
    if work is None and paper.id:
        work = session.scalar(select(ExplorerWork).where(ExplorerWork.paper_id == paper.id))
    if work is None:
        work = ExplorerWork(id=new_id(), doi=doi, enrich_pending=True, enrich_version=0)
        session.add(work)
        session.flush()
    corpus = _corpus_for(session, paper)
    work.paper_id = paper.id
    work.corpus_id = corpus.id if corpus is not None else work.corpus_id
    work.title = paper.title or work.title or ""
    work.abstract_text = paper.abstract_text or (corpus.abstract_text if corpus is not None else None)
    work.year = paper.year or (corpus.year if corpus is not None else None) or work.year
    work.openalex_id = paper.openalex_id or work.openalex_id
    work.cited_by_count = paper.cited_by_count if paper.cited_by_count is not None else work.cited_by_count
    work.retracted = bool(paper.retracted)
    work.confirmed = True
    work.confirmed_at = paper.confirmed_at
    license_raw = paper.license or (corpus.license if corpus is not None else None)
    if license_raw:
        work.license = license_raw
        work.license_code = classify_license(license_raw, source_open=False).code
    elif corpus is not None and corpus.license_code:
        work.license_code = corpus.license_code
    if corpus is not None and corpus.journal and not work.journal_name:
        work.journal_name = corpus.journal[:300]
        journal_id = work.journal_id or ("name:" + name_key(corpus.journal).replace(" ", "-"))[:64]
        _ensure_journal(session, journal_id, corpus.journal, None)
        work.journal_id = journal_id
    work.full_text_ok = bool(paper_may_show_full_text(session, paper))
    counts = outcome_counts(session, paper.id)
    for key, value in counts.items():
        setattr(work, key, value)
    topic_names = _copy_stored_topics(session, work, paper, corpus)
    work.search_text = search_blob(work, topic_names)
    return work


def _copy_stored_topics(session: Session, work: ExplorerWork, paper: Paper, corpus: CorpusPaper | None) -> list[str]:
    names: list[str] = []
    payload = paper.topics_json or (corpus.topics_json if corpus is not None else None) or []
    if not isinstance(payload, list):
        payload = []
    field_name = paper.topic_field or (corpus.topic_field if corpus is not None else None)
    subfield_name = paper.topic_subfield or (corpus.topic_subfield if corpus is not None else None)
    if field_name:
        names.append(field_name)
    if subfield_name:
        names.append(subfield_name)
    for index, topic in enumerate(payload[:8]):
        if not isinstance(topic, dict):
            continue
        topic_id = str(topic.get("id") or "").rsplit("/", 1)[-1][:32]
        name = str(topic.get("display_name") or topic.get("name") or "")[:200]
        if not topic_id or not name:
            continue
        _ensure_topic(
            session,
            topic_id,
            name,
            field_name=field_name,
            subfield_name=subfield_name,
        )
        _link_topic(session, work.id, topic_id, topic.get("score"), index == 0)
        names.append(name)
    return names


def _ensure_topic(session: Session, topic_id: str, name: str, *, field_name=None, subfield_name=None, **extra) -> None:
    row = session.get(ExplorerTopic, topic_id)
    if row is None:
        row = ExplorerTopic(id=topic_id, display_name=name)
        session.add(row)
    if name:
        row.display_name = name
    if field_name:
        row.field_name = str(field_name)[:80]
    if subfield_name:
        row.subfield_name = str(subfield_name)[:160]
    for key in ("field_id", "subfield_id", "domain_id", "domain_name"):
        if extra.get(key):
            setattr(row, key, extra[key])


def _link_topic(session: Session, work_id: str, topic_id: str, score, primary: bool) -> None:
    row = session.get(ExplorerWorkTopic, (work_id, topic_id))
    if row is None:
        session.add(
            ExplorerWorkTopic(
                work_id=work_id,
                topic_id=topic_id,
                score=float(score) if score is not None else None,
                is_primary=primary,
            )
        )
    elif primary:
        row.is_primary = True


def _ensure_journal(session: Session, journal_id: str, name: str, publisher: str | None) -> None:
    if not journal_id:
        return
    row = session.get(ExplorerJournal, journal_id)
    if row is None:
        session.add(
            ExplorerJournal(
                id=journal_id,
                display_name=(name or "")[:300],
                publisher=(publisher or None),
            )
        )
    else:
        if name:
            row.display_name = name[:300]
        if publisher:
            row.publisher = publisher[:300]


def _ensure_funder(session: Session, payload: dict) -> str:
    funder_id = payload.get("id") or funder_id_for(
        openalex_id=payload.get("openalex_id") or "",
        crossref_doi=payload.get("crossref_doi") or "",
        name=payload.get("display_name") or "",
    )
    if not funder_id:
        return ""
    row = session.get(ExplorerFunder, funder_id)
    if row is None and payload.get("display_name"):
        key = name_key(payload.get("display_name"))
        row = session.scalar(select(ExplorerFunder).where(ExplorerFunder.name_key == key).limit(1))
        if row is not None:
            funder_id = row.id
    if row is None:
        row = ExplorerFunder(
            id=funder_id,
            display_name=(payload.get("display_name") or funder_id)[:300],
            name_key=name_key(payload.get("display_name") or funder_id),
        )
        session.add(row)
        session.flush()
    if payload.get("display_name"):
        row.display_name = payload["display_name"][:300]
        row.name_key = name_key(payload["display_name"])
    if payload.get("openalex_id"):
        row.openalex_id = payload["openalex_id"][:32]
    if payload.get("ror"):
        row.ror = payload["ror"][:64]
    if payload.get("crossref_doi"):
        row.crossref_doi = payload["crossref_doi"][:255]
    return funder_id


def apply_openalex(session: Session, work: ExplorerWork, extracted: dict) -> None:
    if extracted.get("openalex_id"):
        work.openalex_id = extracted["openalex_id"]
    if extracted.get("title") and not work.title:
        work.title = extracted["title"]
    if extracted.get("year") and work.year is None:
        work.year = extracted["year"]
    if extracted.get("cited_by_count") is not None:
        work.cited_by_count = extracted["cited_by_count"]
    if extracted.get("retracted"):
        work.retracted = True
    journal = extracted.get("journal") or {}
    if journal.get("id"):
        _ensure_journal(session, journal["id"], journal.get("display_name") or "", journal.get("publisher"))
        work.journal_id = journal["id"]
        work.journal_name = (journal.get("display_name") or work.journal_name or "")[:300]
        work.publisher = (journal.get("publisher") or extracted.get("publisher") or work.publisher)
    if extracted.get("oa_status"):
        work.oa_status = extracted["oa_status"]
    work.is_oa = bool(extracted.get("is_oa"))
    if extracted.get("license"):
        work.license = extracted["license"]
        work.license_code = extracted.get("license_code") or work.license_code
    topic_names = []
    for topic in extracted.get("topics") or []:
        _ensure_topic(
            session,
            topic["id"],
            topic.get("display_name") or topic["id"],
            field_name=topic.get("field_name"),
            subfield_name=topic.get("subfield_name"),
            field_id=topic.get("field_id"),
            subfield_id=topic.get("subfield_id"),
            domain_id=topic.get("domain_id"),
            domain_name=topic.get("domain_name"),
        )
        _link_topic(session, work.id, topic["id"], topic.get("score"), bool(topic.get("is_primary")))
        if topic.get("display_name"):
            topic_names.append(topic["display_name"])
        if topic.get("field_name"):
            topic_names.append(topic["field_name"])
        if topic.get("subfield_name"):
            topic_names.append(topic["subfield_name"])
    session.execute(delete(ExplorerWorkInstitution).where(ExplorerWorkInstitution.work_id == work.id))
    session.execute(delete(ExplorerWorkCountry).where(ExplorerWorkCountry.work_id == work.id))
    session.execute(delete(ExplorerWorkAuthor).where(ExplorerWorkAuthor.work_id == work.id))
    for inst in extracted.get("institutions") or []:
        row = session.get(ExplorerInstitution, inst["id"])
        if row is None:
            session.add(
                ExplorerInstitution(
                    id=inst["id"],
                    ror=inst.get("ror") or None,
                    display_name=inst.get("display_name") or inst["id"],
                    country_code=inst.get("country_code") or None,
                )
            )
        session.add(ExplorerWorkInstitution(work_id=work.id, institution_id=inst["id"]))
    for code in extracted.get("countries") or []:
        session.add(ExplorerWorkCountry(work_id=work.id, country_code=code))
    for author in extracted.get("authors") or []:
        row = session.get(ExplorerAuthor, author["id"])
        if row is None:
            session.add(
                ExplorerAuthor(
                    id=author["id"],
                    orcid=author.get("orcid") or None,
                    display_name=author.get("display_name") or author["id"],
                )
            )
        session.add(
            ExplorerWorkAuthor(
                work_id=work.id,
                author_id=author["id"],
                position=int(author.get("position") or 0),
            )
        )
    apply_funding(session, work, extracted.get("funders") or [], extracted.get("grants") or [], source="openalex")
    work.search_text = search_blob(work, topic_names)
    sources = dict(work.sources or {})
    sources["openalex"] = True
    work.sources = sources


def apply_funding(session: Session, work: ExplorerWork, funders: list, grants: list, *, source: str) -> None:
    name_to_id: dict[str, str] = {}
    for funder in funders:
        funder_id = _ensure_funder(session, funder)
        if not funder_id:
            continue
        name_to_id[name_key(funder.get("display_name"))] = funder_id
        exists = session.get(ExplorerWorkFunder, (work.id, funder_id, source))
        if exists is None:
            session.add(ExplorerWorkFunder(work_id=work.id, funder_id=funder_id, source=source))
    session.flush()
    for grant in grants:
        raw = str(grant.get("raw") or "").strip()
        if not raw:
            continue
        funder_id = grant.get("funder_id") or ""
        if funder_id:
            funder_id = _ensure_funder(
                session,
                {
                    "id": funder_id,
                    "openalex_id": funder_id,
                    "display_name": grant.get("funder_name") or funder_id,
                },
            )
        if not funder_id:
            funder_id = name_to_id.get(name_key(grant.get("funder_name"))) or _ensure_funder(
                session,
                {
                    "display_name": grant.get("funder_name") or "unknown funder",
                    "crossref_doi": grant.get("funder_doi") or "",
                },
            )
        if not funder_id:
            continue
        key = normalize_grant_id(raw, funder_name=grant.get("funder_name") or "")
        if not key:
            continue
        row = session.scalar(
            select(ExplorerGrant).where(
                ExplorerGrant.funder_id == funder_id,
                ExplorerGrant.grant_key == key,
            )
        )
        if row is None:
            row = ExplorerGrant(id=new_id(), funder_id=funder_id, grant_key=key, grant_raw=raw[:160])
            session.add(row)
            session.flush()
        exists = session.get(ExplorerWorkGrant, (work.id, row.id, source))
        if exists is None:
            session.add(ExplorerWorkGrant(work_id=work.id, grant_id=row.id, source=source))
        link = session.get(ExplorerWorkFunder, (work.id, funder_id, source))
        if link is None:
            session.add(ExplorerWorkFunder(work_id=work.id, funder_id=funder_id, source=source))


def catch_up_confirmed(session: Session, *, limit: int = 250) -> int:
    """Insert confirmed papers that are not yet in explorer_works. Bounded."""
    from publicpapers.service import _public_confirmed_paper_filter

    existing = select(ExplorerWork.paper_id).where(ExplorerWork.paper_id.is_not(None))
    papers = list(
        session.scalars(
            select(Paper)
            .where(*_public_confirmed_paper_filter(), Paper.id.not_in(existing))
            .order_by(Paper.confirmed_at.desc())
            .limit(max(1, min(int(limit), 500)))
        )
    )
    for paper in papers:
        upsert_confirmed_paper(session, paper)
    if papers:
        session.flush()
    return len(papers)


def mark_enriched(work: ExplorerWork, version: int) -> None:
    work.enrich_version = version
    work.enrich_pending = False
    work.enriched_at = utcnow()
