"""OpenAlex and Crossref enrichment: field, missing ids, retraction.

OpenAlex is asked in batches. Crossref is asked only for DOIs OpenAlex did
not return, and only a few per batch, so a 1M run does not double the traffic.
"""

from __future__ import annotations

from publicpapers.checks.references import _crossref_retracted, norm_doi
from publicpapers.corpus.dedupe import clean_pmcid, clean_pmid
from publicpapers.corpus.http import PoliteClient
from publicpapers.corpus.records import CorpusDraft
from publicpapers.fields import field_from_openalex
from publicpapers.intake.fetch import UpstreamError

_OPENALEX = "https://api.openalex.org/works"
_CROSSREF = "https://api.crossref.org/works/"


def enrich_drafts(http: PoliteClient, drafts: list[CorpusDraft], *, contact: str) -> None:
    pending = [draft for draft in drafts if draft.doi]
    for start in range(0, len(pending), 25):
        chunk = pending[start : start + 25]
        try:
            works = _openalex(http, [draft.doi for draft in chunk if draft.doi], contact)
        except (UpstreamError, ValueError):
            works = {}
        missing: list[CorpusDraft] = []
        for draft in chunk:
            work = works.get(draft.doi or "")
            if work is None:
                missing.append(draft)
                continue
            _apply_openalex(draft, work)
        for draft in missing[:5]:
            if not draft.doi:
                continue
            try:
                message = _crossref(http, draft.doi, contact)
            except (UpstreamError, ValueError):
                continue
            if message and _crossref_retracted(message):
                draft.retracted = True


def _openalex(http: PoliteClient, dois: list[str], contact: str) -> dict[str, dict]:
    if not dois:
        return {}
    filt = "|".join(dois)
    payload = http.get_json(
        _OPENALEX,
        params={
            "filter": f"doi:{filt}",
            "per-page": str(len(dois)),
            "mailto": contact,
            "select": "id,doi,display_name,publication_year,is_retracted,ids,topics,concepts",
        },
    )
    found: dict[str, dict] = {}
    for work in payload.get("results") or []:
        if not isinstance(work, dict):
            continue
        doi = norm_doi(str(work.get("doi") or ""))
        if doi:
            found[doi] = work
    return found


def _crossref(http: PoliteClient, doi: str, contact: str) -> dict | None:
    response = http.get(
        _CROSSREF + doi,
        params={"mailto": contact},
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


def _apply_openalex(draft: CorpusDraft, work: dict) -> None:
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
    topics = work.get("topics") or []
    if draft.subject is None and topics and isinstance(topics[0], dict):
        name = topics[0].get("display_name")
        if name:
            draft.subject = str(name)[:200]
