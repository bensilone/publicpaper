"""OpenAlex and Crossref enrichment: field, missing ids, retraction.

OpenAlex is asked in batches. A 429 or an exhausted credit header opens a
circuit breaker and the ingest stores the row without waiting. Crossref is
asked only for DOIs OpenAlex did not return.
"""

from __future__ import annotations

import os

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.checks.references import _crossref_retracted, norm_doi
from publicpapers.corpus.dedupe import clean_pmcid, clean_pmid
from publicpapers.corpus.http import PoliteClient, RateLimited
from publicpapers.corpus.records import CorpusDraft
from publicpapers.fields import field_from_openalex, topic_ids_from_work
from publicpapers.intake.fetch import UpstreamError
from publicpapers.models import CorpusPaper

_OPENALEX = "https://api.openalex.org/works"
_CROSSREF = "https://api.crossref.org/works/"
_OPENALEX_HOST = "api.openalex.org"
_CROSSREF_HOST = "api.crossref.org"


def openalex_credentials(contact: str) -> tuple[str, str]:
    """Mailto and optional API key. The key is never included in a log line."""
    mailto = os.environ.get("OPENALEX_MAILTO", "").strip() or contact
    api_key = os.environ.get("OPENALEX_API_KEY", "").strip()
    return mailto, api_key


def enrich_drafts(http: PoliteClient, drafts: list[CorpusDraft], *, contact: str) -> None:
    """Best-effort. A closed breaker or a 429 marks the row pending and returns."""
    targets = [draft for draft in drafts if draft.doi]
    if not targets:
        return
    mailto, api_key = openalex_credentials(contact)
    for start in range(0, len(targets), 25):
        chunk = targets[start : start + 25]
        if not http.breaker_allow(_OPENALEX_HOST):
            _mark_pending(chunk)
            continue
        try:
            works = _openalex(http, [draft.doi for draft in chunk if draft.doi], mailto, api_key)
        except RateLimited:
            _mark_pending(chunk)
            continue
        except (UpstreamError, ValueError):
            _mark_pending(chunk)
            continue
        missing: list[CorpusDraft] = []
        for draft in chunk:
            work = works.get(draft.doi or "")
            if work is None:
                missing.append(draft)
                continue
            _apply_openalex(draft, work)
            draft.enrichment_pending = False
        _crossref_missing(http, missing, mailto, limit=5)


def enrich_pending(session: Session, http: PoliteClient, *, budget: int, contact: str) -> dict:
    """Clear enrichment_pending rows. Each OpenAlex batch or Crossref DOI costs one request."""
    if budget < 1:
        return {"requests": 0, "cleared": 0}
    rows = list(
        session.scalars(
            select(CorpusPaper)
            .where(CorpusPaper.enrichment_pending.is_(True))
            .order_by(CorpusPaper.id)
            .limit(budget * 25)
        )
    )
    mailto, api_key = openalex_credentials(contact)
    used = 0
    cleared = 0
    index = 0
    while index < len(rows) and used < budget:
        if not http.breaker_allow(_OPENALEX_HOST):
            break
        chunk = rows[index : index + 25]
        index += len(chunk)
        used += 1
        try:
            works = _openalex(http, [row.doi for row in chunk if row.doi], mailto, api_key)
        except (RateLimited, UpstreamError, ValueError):
            break
        missing: list[CorpusPaper] = []
        for row in chunk:
            work = works.get(row.doi or "")
            if work is None:
                missing.append(row)
                continue
            _apply_openalex(row, work)
            _note_code_links(session, row, work)
            row.enrichment_pending = False
            cleared += 1
        for row in missing:
            if used >= budget or not http.breaker_allow(_CROSSREF_HOST):
                break
            if not row.doi:
                row.enrichment_pending = False
                cleared += 1
                continue
            used += 1
            try:
                message = _crossref(http, row.doi, mailto)
            except RateLimited:
                break
            except (UpstreamError, ValueError):
                continue
            if message and _crossref_retracted(message):
                row.retracted = True
            row.enrichment_pending = False
            cleared += 1
        session.commit()
    print(f"corpus enrich requests={used} cleared={cleared} budget={budget}", flush=True)
    return {"requests": used, "cleared": cleared}


def _mark_pending(drafts: list[CorpusDraft]) -> None:
    for draft in drafts:
        draft.enrichment_pending = True


def _crossref_missing(http: PoliteClient, missing: list[CorpusDraft], mailto: str, *, limit: int) -> None:
    if not missing:
        return
    if not http.breaker_allow(_CROSSREF_HOST):
        _mark_pending(missing)
        return
    for draft in missing[:limit]:
        if not draft.doi or not http.breaker_allow(_CROSSREF_HOST):
            draft.enrichment_pending = True
            continue
        try:
            message = _crossref(http, draft.doi, mailto)
        except RateLimited:
            draft.enrichment_pending = True
            continue
        except (UpstreamError, ValueError):
            draft.enrichment_pending = True
            continue
        if message and _crossref_retracted(message):
            draft.retracted = True
        draft.enrichment_pending = False
    for draft in missing[limit:]:
        draft.enrichment_pending = True


def work_alias_dois(work: dict) -> set[str]:
    """Normalized DOIs on a work: its doi field and any DOI aliases in ids."""
    found: set[str] = set()
    primary = norm_doi(str(work.get("doi") or ""))
    if primary.startswith("10."):
        found.add(primary)
    ids = work.get("ids")
    values = []
    if isinstance(ids, dict):
        values.extend(ids.values())
    elif isinstance(ids, list):
        values.extend(ids)
    for value in values:
        items = value if isinstance(value, list) else [value]
        for item in items:
            doi = norm_doi(str(item or ""))
            if doi.startswith("10."):
                found.add(doi)
    return found


def match_openalex_works(
    requested: list[str],
    results: list,
    *,
    single: bool = False,
) -> dict[str, dict]:
    """Attach each work to requested DOIs that appear on that work.

    List position is ignored. A work whose DOI is not one of the requested
    DOIs, and is not an alias of one, is dropped. A single-DOI lookup may
    keep its one result when the canonical DOI differs from the preprint
    that was asked for.
    """
    wanted = [norm_doi(doi) for doi in requested if norm_doi(doi)]
    wanted_set = set(wanted)
    found: dict[str, dict] = {}
    for work in results:
        if not isinstance(work, dict):
            continue
        hits = work_alias_dois(work) & wanted_set
        for doi in hits:
            found[doi] = work
    if single and len(requested) == 1 and wanted and wanted[0] not in found:
        only = [work for work in results if isinstance(work, dict)]
        if len(only) == 1:
            found[wanted[0]] = only[0]
    return found


def openalex_batch(
    http: PoliteClient,
    dois: list[str],
    mailto: str,
    api_key: str,
    *,
    single: bool = False,
) -> tuple[dict[str, dict], float | None]:
    """One works list call for many DOIs. The filter is one credit, not one per DOI.

    The second value is x-ratelimit-remaining when the response includes it.
    Results are matched to the requested DOIs, never by position.
    """
    if not dois:
        return {}, None
    from publicpapers.corpus.http import credit_remaining

    params = {
        "filter": "doi:" + "|".join(dois),
        "per-page": "100",
        "select": "id,doi,display_name,publication_year,is_retracted,ids,primary_topic,topics",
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
    results = payload.get("results") if isinstance(payload, dict) else None
    found = match_openalex_works(dois, results or [], single=single or len(dois) == 1)
    return found, credit_remaining(response.headers)


def _openalex(http: PoliteClient, dois: list[str], mailto: str, api_key: str) -> dict[str, dict]:
    found, _remaining = openalex_batch(http, dois, mailto, api_key)
    return found


def _crossref(http: PoliteClient, doi: str, mailto: str) -> dict | None:
    response = http.get(
        _CROSSREF + doi,
        params={"mailto": mailto},
    )
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise UpstreamError(f"status_{response.status_code}")
    payload = response.json()
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, dict):
        return None
    return message


def _apply_openalex(draft, work: dict) -> None:
    mapped = field_from_openalex(work)
    if mapped:
        draft.field = mapped
    work_id = work.get("id")
    if isinstance(work_id, str) and work_id:
        draft.openalex_id = work_id
    if work.get("is_retracted"):
        draft.retracted = True
    ids = work.get("ids") or {}
    if isinstance(ids, dict):
        if draft.pmcid is None:
            draft.pmcid = clean_pmcid(str(ids.get("pmcid") or ""))
        if draft.pmid is None:
            draft.pmid = clean_pmid(str(ids.get("pmid") or ""))
    if draft.year is None and work.get("publication_year"):
        try:
            draft.year = int(work["publication_year"])
        except (TypeError, ValueError):
            pass
    for key, value in topic_ids_from_work(work).items():
        if value:
            setattr(draft, key, value)
    primary = work.get("primary_topic") if isinstance(work.get("primary_topic"), dict) else None
    topics = work.get("topics") or []
    named = primary or (topics[0] if topics and isinstance(topics[0], dict) else None)
    if draft.subject is None and isinstance(named, dict):
        name = named.get("display_name")
        if name:
            draft.subject = str(name)[:200]


def _note_code_links(session, row, work: dict) -> None:
    """Pin repository links already present in metadata. Never downloads the repository."""
    if not getattr(row, "paper_id", None):
        return
    from publicpapers.checks.code_links import attach_code_links
    from publicpapers.models import Paper

    paper = session.get(Paper, row.paper_id)
    if paper is None:
        return
    blob = " ".join(
        part
        for part in (
            getattr(row, "title", None),
            getattr(row, "source_url", None),
            getattr(row, "subject", None),
            str(work)[:20_000],
        )
        if part
    )
    try:
        attach_code_links(session, paper, blob)
    except Exception:
        return
