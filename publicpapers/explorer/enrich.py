"""Backfill explorer metadata. Confirmed papers first, then the rest.

Each OpenAlex list call carries up to 25 DOIs and costs one request. Crossref
is asked only when funders are still missing. The OpenAlex API key is read
from OPENALEX_API_KEY and is never printed.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.checks.references import norm_doi
from publicpapers.corpus.http import PoliteClient, RateLimited
from publicpapers.corpus.metadata import (
    _crossref,
    match_openalex_works,
    openalex_credentials,
    openalex_request_hides_key,
    scrub_openalex_secret,
)
from publicpapers.explorer import EXPLORER_ENRICH_VERSION
from publicpapers.explorer.extract import extract_crossref_funding, extract_jats_funding, extract_openalex
from publicpapers.explorer.store import (
    apply_funding,
    apply_openalex,
    catch_up_confirmed,
    mark_enriched,
    upsert_confirmed_paper,
)
from publicpapers.explorer.summaries import rebuild_summaries
from publicpapers.intake.fetch import UpstreamError
from publicpapers.models import CorpusPaper, ExplorerWork, Paper
from publicpapers.service import new_id, utcnow

_OPENALEX = "https://api.openalex.org/works"
_OPENALEX_HOST = "api.openalex.org"
_CROSSREF_HOST = "api.crossref.org"
_SELECT = (
    "id,doi,display_name,publication_year,is_retracted,ids,primary_topic,topics,"
    "cited_by_count,authorships,funders,awards,primary_location,open_access"
)
_BATCH = 25


def _jats_xml(session: Session, work: ExplorerWork, storage) -> bytes:
    if storage is None:
        return b""
    paper = session.get(Paper, work.paper_id) if work.paper_id else None
    if paper is not None and paper.storage_key:
        try:
            return storage.get_bytes(paper.storage_key) or b""
        except Exception:
            return b""
    return b""


def _ensure_corpus_work(session: Session, row: CorpusPaper) -> ExplorerWork | None:
    doi = norm_doi(row.doi or "")
    if not doi:
        return None
    work = session.scalar(select(ExplorerWork).where(ExplorerWork.doi == doi))
    if work is None:
        work = ExplorerWork(
            id=new_id(),
            doi=doi,
            corpus_id=row.id,
            title=row.title or "",
            abstract_text=row.abstract_text,
            year=row.year,
            journal_name=(row.journal or None),
            cited_by_count=row.cited_by_count,
            retracted=bool(row.retracted),
            confirmed=False,
            enrich_pending=True,
            license=row.license,
            license_code=row.license_code,
        )
        session.add(work)
        session.flush()
    else:
        work.corpus_id = work.corpus_id or row.id
        if row.paper_id and not work.paper_id:
            paper = session.get(Paper, row.paper_id)
            if paper is not None and paper.confirmed_at is not None:
                upsert_confirmed_paper(session, paper)
    return work


def _pending_confirmed(session: Session, limit: int) -> list[ExplorerWork]:
    catch_up_confirmed(session, limit=max(limit, 250))
    return list(
        session.scalars(
            select(ExplorerWork)
            .where(
                ExplorerWork.confirmed.is_(True),
                ExplorerWork.enrich_pending.is_(True),
            )
            .order_by(ExplorerWork.confirmed_at.desc(), ExplorerWork.id)
            .limit(limit)
        )
    )


def _pending_rest(session: Session, limit: int) -> list[ExplorerWork]:
    """Corpus DOIs that still need this enrich version. Confirmed rows are skipped."""
    done = (
        select(ExplorerWork.doi)
        .where(
            ExplorerWork.enrich_pending.is_(False),
            ExplorerWork.enrich_version >= EXPLORER_ENRICH_VERSION,
        )
    )
    rows = list(
        session.scalars(
            select(CorpusPaper)
            .where(
                CorpusPaper.doi.is_not(None),
                CorpusPaper.doi.not_in(done),
            )
            .order_by(CorpusPaper.id)
            .limit(limit)
        )
    )
    works = []
    for row in rows:
        work = _ensure_corpus_work(session, row)
        if work is None:
            continue
        if work.confirmed:
            continue
        if work.enrich_version >= EXPLORER_ENRICH_VERSION and not work.enrich_pending:
            continue
        works.append(work)
    return works


def _openalex_explorer(http: PoliteClient, dois: list[str], mailto: str, api_key: str) -> dict[str, dict]:
    params = {
        "filter": "doi:" + "|".join(dois),
        "per-page": "100",
        "select": _SELECT,
        "mailto": mailto,
    }
    if api_key:
        params["api_key"] = api_key
    response = http.get(_OPENALEX, params=params)
    if response.status_code != 200:
        raise UpstreamError(f"status_{response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise UpstreamError("not_json_object")
    return match_openalex_works(dois, payload.get("results") or [])


def enrich_explorer(
    session: Session,
    http: PoliteClient,
    *,
    budget: int,
    contact: str,
    storage=None,
) -> dict:
    """Fill explorer tables. Safe to re-run. Stops when the budget is spent."""
    if budget < 1:
        return {"requests": 0, "enriched": 0, "confirmed": 0, "rest": 0}
    mailto, api_key = openalex_credentials(contact)
    used = 0
    enriched = 0
    confirmed_n = 0
    rest_n = 0
    while used < budget:
        if not http.breaker_allow(_OPENALEX_HOST):
            break
        chunk = _pending_confirmed(session, _BATCH)
        phase = "confirmed"
        if not chunk:
            chunk = _pending_rest(session, _BATCH)
            phase = "rest"
        if not chunk:
            break
        dois = [work.doi for work in chunk if work.doi]
        used += 1
        try:
            found = _openalex_explorer(http, dois, mailto, api_key)
        except RateLimited:
            break
        except Exception as exc:
            if openalex_request_hides_key(exc):
                print("explorer enrich openalex request failed", flush=True)
            else:
                print(f"explorer enrich openalex failed: {scrub_openalex_secret(exc)}", flush=True)
            break
        missing_funders: list[ExplorerWork] = []
        for work in chunk:
            payload = found.get(work.doi)
            if payload:
                apply_openalex(session, work, extract_openalex(payload))
            xml = _jats_xml(session, work, storage)
            if xml:
                jats = extract_jats_funding(xml)
                if jats["funders"] or jats["grants"]:
                    apply_funding(session, work, jats["funders"], jats["grants"], source="jats")
                    sources = dict(work.sources or {})
                    sources["jats"] = True
                    work.sources = sources
            has_funder = bool((work.sources or {}).get("openalex")) and bool(payload and (payload.get("funders") or payload.get("awards")))
            if not has_funder:
                missing_funders.append(work)
            else:
                mark_enriched(work, EXPLORER_ENRICH_VERSION)
                enriched += 1
                if phase == "confirmed":
                    confirmed_n += 1
                else:
                    rest_n += 1
        for work in missing_funders:
            if used >= budget or not http.breaker_allow(_CROSSREF_HOST):
                # Leave pending so a later run can fill Crossref funders.
                if work.enrich_version < EXPLORER_ENRICH_VERSION:
                    work.enrich_pending = True
                continue
            used += 1
            try:
                message = _crossref(http, work.doi, mailto)
            except RateLimited:
                work.enrich_pending = True
                break
            except (UpstreamError, ValueError):
                message = None
            if message:
                extracted = extract_crossref_funding(message)
                if extracted["funders"] or extracted["grants"]:
                    apply_funding(
                        session,
                        work,
                        extracted["funders"],
                        extracted["grants"],
                        source="crossref",
                    )
                    sources = dict(work.sources or {})
                    sources["crossref"] = True
                    work.sources = sources
            mark_enriched(work, EXPLORER_ENRICH_VERSION)
            enriched += 1
            if phase == "confirmed":
                confirmed_n += 1
            else:
                rest_n += 1
        session.commit()
    rebuild_summaries(session)
    session.commit()
    print(
        f"explorer enrich requests={used} enriched={enriched} "
        f"confirmed={confirmed_n} rest={rest_n} budget={budget}",
        flush=True,
    )
    return {
        "requests": used,
        "enriched": enriched,
        "confirmed": confirmed_n,
        "rest": rest_n,
    }
