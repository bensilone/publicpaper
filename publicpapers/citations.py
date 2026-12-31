"""Two-hop citation webs from OpenAlex.

A seed paper's citing literature is stored as directed edges (citing -> cited).
The crawl is capped so a mega-cited work cannot explode API calls or rows.
Re-running an expansion upserts works and edges. Confirmation thresholds,
trust weights, and hidden tests are not changed here.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from publicpapers.checks.references import norm_doi
from publicpapers.corpus.dedupe import clean_pmcid, clean_pmid
from publicpapers.corpus.metadata import openalex_credentials
from publicpapers.intake.fetch import UpstreamError, normalize_pmcid
from publicpapers.labels import CLEAN_LABELS, FLAG_LABELS
from publicpapers.models import (
    CitationEdge,
    CitationExpansion,
    CitationQueue,
    CitationWork,
    CorpusPaper,
    Item,
    Paper,
    Submission,
)
from publicpapers.service import ApiError, new_id, utcnow

logger = logging.getLogger("publicpapers")

_OPENALEX = "https://api.openalex.org/works"
_OPENALEX_HOST = "api.openalex.org"
_SELECT = (
    "id,doi,display_name,publication_year,cited_by_count,type,ids,"
    "primary_location,authorships,concepts,topics"
)
_META_RE = re.compile(
    r"\b(meta[- ]analys[ie]s|systematic review|scoping review|umbrella review)\b",
    re.I,
)
_OPENALEX_ID_RE = re.compile(r"(?:https?://openalex\.org/)?(W\d+)\b", re.I)

HOP1_FETCH = 50
HOP1_KEEP = 40
HOP2_FETCH = 25
HOP2_KEEP = 12
HOP2_EXPAND = 20
HOP2_TOTAL = 160
QUEUE_PROBE = 40
CORPUS_OPENALEX_INDEX = "ix_corpus_papers_openalex_id"
CORPUS_PAPER_ID_INDEX = "ix_corpus_papers_paper_id"

STATUS_CONFIRMED_INCONSISTENT = "confirmed_inconsistent"
STATUS_PRELIMINARY = "preliminary_inconsistent"
STATUS_CONSISTENT = "consistent"
STATUS_UNCHECKED = "unchecked"
STATUS_EXTERNAL = "external"

PRELIMINARY_BANNER = (
    "Preliminary — unconfirmed. These checks have not met the multi-account "
    "confirmation bar. They are not public findings."
)


class WorksClient(Protocol):
    def get(self, url: str, *, params: dict | None = None) -> Any: ...


def short_openalex_id(value: str | None) -> str | None:
    if not value:
        return None
    match = _OPENALEX_ID_RE.search(str(value).strip())
    if not match:
        return None
    return match.group(1).upper()


def openalex_url(value: str | None) -> str | None:
    short = short_openalex_id(value)
    if not short:
        return None
    return f"https://openalex.org/{short}"


def looks_like_meta_analysis(
    title: str | None,
    work_type: str | None = None,
    concepts: list | None = None,
    topics: list | None = None,
) -> bool:
    blob = title or ""
    if _META_RE.search(blob):
        return True
    names: list[str] = []
    for item in concepts or []:
        if isinstance(item, dict):
            names.append(str(item.get("display_name") or ""))
        elif isinstance(item, str):
            names.append(item)
    for item in topics or []:
        if isinstance(item, dict):
            names.append(str(item.get("display_name") or ""))
        elif isinstance(item, str):
            names.append(item)
    joined = " ".join(names)
    if _META_RE.search(joined):
        return True
    kind = (work_type or "").strip().lower()
    if kind in {"review", "meta-analysis"} and _META_RE.search(blob + " " + joined):
        return True
    return kind == "meta-analysis"


def work_from_openalex(payload: dict) -> dict:
    """Lightweight citing-work metadata from one OpenAlex record."""
    ids = payload.get("ids") if isinstance(payload.get("ids"), dict) else {}
    doi = norm_doi(str(payload.get("doi") or ids.get("doi") or ""))
    if doi and not doi.startswith("10."):
        doi = ""
    pmcid = clean_pmcid(str(ids.get("pmcid") or payload.get("pmcid") or ""))
    pmid = clean_pmid(str(ids.get("pmid") or ""))
    authors: list[str] = []
    for row in payload.get("authorships") or []:
        if not isinstance(row, dict):
            continue
        author = row.get("author") if isinstance(row.get("author"), dict) else {}
        name = str(author.get("display_name") or "").strip()
        if name:
            authors.append(name)
        if len(authors) >= 12:
            break
    venue = None
    location = payload.get("primary_location")
    if isinstance(location, dict):
        source = location.get("source")
        if isinstance(source, dict):
            venue = str(source.get("display_name") or "").strip() or None
    year = None
    if payload.get("publication_year") is not None:
        try:
            year = int(payload["publication_year"])
        except (TypeError, ValueError):
            year = None
    cited = 0
    try:
        cited = int(payload.get("cited_by_count") or 0)
    except (TypeError, ValueError):
        cited = 0
    title = str(payload.get("display_name") or payload.get("title") or "").strip()
    work_type = str(payload.get("type") or "").strip() or None
    openalex_id = openalex_url(str(payload.get("id") or ""))
    return {
        "openalex_id": openalex_id,
        "doi": doi or None,
        "pmcid": pmcid,
        "pmid": pmid,
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "cited_by_count": cited,
        "work_type": work_type,
        "is_meta_analysis": looks_like_meta_analysis(
            title,
            work_type,
            payload.get("concepts") if isinstance(payload.get("concepts"), list) else None,
            payload.get("topics") if isinstance(payload.get("topics"), list) else None,
        ),
    }


def _params(contact: str, extra: dict | None = None) -> dict:
    mailto, api_key = openalex_credentials(contact)
    params = {"mailto": mailto, "select": _SELECT}
    if api_key:
        params["api_key"] = api_key
    if extra:
        params.update(extra)
    return params


def _read_json(response) -> dict | list | None:
    if getattr(response, "status_code", 0) == 404:
        return None
    if getattr(response, "status_code", 0) != 200:
        raise UpstreamError(f"status_{getattr(response, 'status_code', 'unknown')}")
    payload = response.json()
    return payload


def fetch_openalex_work(http: WorksClient, ident: str, *, contact: str) -> dict | None:
    """Look up one work by OpenAlex id, DOI, or PMCID."""
    ident = (ident or "").strip()
    if not ident:
        return None
    short = short_openalex_id(ident)
    if short:
        url = f"{_OPENALEX}/{short}"
        payload = _read_json(http.get(url, params=_params(contact)))
        return payload if isinstance(payload, dict) else None
    doi = norm_doi(ident)
    if doi.startswith("10."):
        url = f"{_OPENALEX}/https://doi.org/{doi}"
        payload = _read_json(http.get(url, params=_params(contact)))
        return payload if isinstance(payload, dict) else None
    try:
        pmcid = normalize_pmcid(ident)
    except ValueError:
        pmcid = None
    if pmcid:
        payload = _read_json(
            http.get(
                _OPENALEX,
                params=_params(contact, {"filter": f"ids.pmcid:{pmcid}", "per-page": "1"}),
            )
        )
        if isinstance(payload, dict):
            results = payload.get("results") or []
            if results and isinstance(results[0], dict):
                return results[0]
        return None
    return None


def fetch_citing_works(
    http: WorksClient,
    openalex_id: str,
    *,
    contact: str,
    per_page: int,
) -> list[dict]:
    short = short_openalex_id(openalex_id)
    if not short:
        return []
    payload = _read_json(
        http.get(
            _OPENALEX,
            params=_params(
                contact,
                {
                    "filter": f"cites:{short}",
                    "sort": "cited_by_count:desc",
                    "per-page": str(max(1, min(per_page, 50))),
                },
            ),
        )
    )
    if not isinstance(payload, dict):
        return []
    results = payload.get("results") or []
    return [row for row in results if isinstance(row, dict)]


def resolve_seed(
    session: Session,
    *,
    paper_id: str | None = None,
    pmcid: str | None = None,
    doi: str | None = None,
) -> tuple[Paper | None, CorpusPaper | None, str | None, str | None, str | None]:
    """Find a seed in papers or the corpus index. Returns identifiers for OpenAlex."""
    paper = None
    corpus = None
    if paper_id:
        paper = session.get(Paper, paper_id.strip())
        if paper is None:
            corpus = session.get(CorpusPaper, paper_id.strip())
    if paper is None and pmcid:
        try:
            key = normalize_pmcid(pmcid)
        except ValueError as exc:
            raise ApiError(422, "bad_pmcid", "Pass a PMCID such as PMC1234567.") from exc
        paper = session.scalar(select(Paper).where(Paper.pmcid == key))
        if paper is None:
            corpus = session.scalar(select(CorpusPaper).where(CorpusPaper.pmcid == key))
        pmcid = key
    if paper is None and doi:
        needle = norm_doi(doi)
        if not needle.startswith("10."):
            raise ApiError(422, "bad_doi", "Pass a DOI such as 10.1000/example.")
        paper = session.scalar(select(Paper).where(Paper.doi == needle))
        if paper is None:
            corpus = session.scalar(select(CorpusPaper).where(CorpusPaper.doi == needle))
        doi = needle
    if paper is None and corpus is None and not (paper_id or pmcid or doi):
        raise ApiError(422, "seed_required", "Pass paper_id, pmcid, or doi.")
    openalex_id = None
    seed_doi = doi
    seed_pmcid = pmcid
    if paper is not None:
        openalex_id = paper.openalex_id
        seed_doi = paper.doi or seed_doi
        seed_pmcid = paper.pmcid or seed_pmcid
        if corpus is None and paper.id:
            corpus = session.scalar(select(CorpusPaper).where(CorpusPaper.paper_id == paper.id))
    elif corpus is not None:
        openalex_id = corpus.openalex_id
        seed_doi = corpus.doi or seed_doi
        seed_pmcid = corpus.pmcid or seed_pmcid
    return paper, corpus, openalex_id, seed_doi, seed_pmcid


def _openalex_keys(value: str | None) -> list[str]:
    """URL and short forms stored on papers, corpus rows, and OpenAlex payloads."""
    if not value:
        return []
    keys: list[str] = []
    for item in (value, short_openalex_id(value), openalex_url(value)):
        if item and item not in keys:
            keys.append(item)
    return keys


def _index_ready(session: Session, name: str) -> bool:
    cached = session.info.get(f"index:{name}")
    if cached is None:
        from publicpapers.db import index_is_ready

        cached = index_is_ready(session, name)
        session.info[f"index:{name}"] = cached
    return bool(cached)


def _corpus_openalex_indexed(session: Session) -> bool:
    """True when corpus_papers.openalex_id can be queried without a table scan."""
    return _index_ready(session, CORPUS_OPENALEX_INDEX)


def _corpus_paper_id_indexed(session: Session) -> bool:
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return True
    return _index_ready(session, CORPUS_PAPER_ID_INDEX)


def _unique(values: list[str | None]) -> list[str]:
    seen: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
    return seen


def _match_corpus_many(
    session: Session, metas: list[dict]
) -> list[tuple[Paper | None, CorpusPaper | None]]:
    """Match citing works to papers and corpus rows with indexed lookups.

    corpus_papers.openalex_id is unindexed until the concurrent migration
    finishes. An OR that includes that column sequential-scans the corpus
    table, so PMCID, DOI, and PMID are queried first on their unique indexes.
    OpenAlex id is used on corpus_papers only when that index is present.
    """
    if not metas:
        return []
    pmcids = _unique([meta.get("pmcid") for meta in metas])
    dois = _unique([meta.get("doi") for meta in metas])
    pmids = _unique([meta.get("pmid") for meta in metas])

    papers_by_pmcid: dict[str, Paper] = {}
    papers_by_doi: dict[str, Paper] = {}
    corpus_by_pmcid: dict[str, CorpusPaper] = {}
    corpus_by_doi: dict[str, CorpusPaper] = {}
    corpus_by_pmid: dict[str, CorpusPaper] = {}
    if pmcids:
        for paper in session.scalars(select(Paper).where(Paper.pmcid.in_(pmcids))):
            if paper.pmcid:
                papers_by_pmcid[paper.pmcid] = paper
        for row in session.scalars(select(CorpusPaper).where(CorpusPaper.pmcid.in_(pmcids))):
            if row.pmcid:
                corpus_by_pmcid[row.pmcid] = row
    if dois:
        for paper in session.scalars(select(Paper).where(Paper.doi.in_(dois))):
            if paper.doi:
                papers_by_doi[paper.doi] = paper
        for row in session.scalars(select(CorpusPaper).where(CorpusPaper.doi.in_(dois))):
            if row.doi:
                corpus_by_doi[row.doi] = row
    if pmids:
        for row in session.scalars(select(CorpusPaper).where(CorpusPaper.pmid.in_(pmids))):
            if row.pmid:
                corpus_by_pmid[row.pmid] = row

    matched: list[list[Paper | None | CorpusPaper | None]] = []
    missing_paper_keys: list[str] = []
    missing_corpus_keys: list[str] = []
    for meta in metas:
        pmcid = meta.get("pmcid")
        doi = meta.get("doi")
        pmid = meta.get("pmid")
        paper = (papers_by_pmcid.get(pmcid) if pmcid else None) or (
            papers_by_doi.get(doi) if doi else None
        )
        corpus = (
            (corpus_by_pmcid.get(pmcid) if pmcid else None)
            or (corpus_by_doi.get(doi) if doi else None)
            or (corpus_by_pmid.get(pmid) if pmid else None)
        )
        matched.append([paper, corpus])
        keys = _openalex_keys(meta.get("openalex_id"))
        if paper is None:
            missing_paper_keys.extend(keys)
        if corpus is None:
            missing_corpus_keys.extend(keys)

    papers_by_openalex: dict[str, Paper] = {}
    paper_keys = _unique(missing_paper_keys)
    if paper_keys:
        for paper in session.scalars(select(Paper).where(Paper.openalex_id.in_(paper_keys))):
            if paper.openalex_id:
                papers_by_openalex[paper.openalex_id] = paper
                short = short_openalex_id(paper.openalex_id)
                url = openalex_url(paper.openalex_id)
                if short:
                    papers_by_openalex.setdefault(short, paper)
                if url:
                    papers_by_openalex.setdefault(url, paper)

    corpus_by_openalex: dict[str, CorpusPaper] = {}
    corpus_keys = _unique(missing_corpus_keys)
    if corpus_keys and _corpus_openalex_indexed(session):
        for row in session.scalars(
            select(CorpusPaper).where(CorpusPaper.openalex_id.in_(corpus_keys))
        ):
            if row.openalex_id:
                corpus_by_openalex[row.openalex_id] = row
                short = short_openalex_id(row.openalex_id)
                url = openalex_url(row.openalex_id)
                if short:
                    corpus_by_openalex.setdefault(short, row)
                if url:
                    corpus_by_openalex.setdefault(url, row)

    for index, meta in enumerate(metas):
        paper, corpus = matched[index]
        keys = _openalex_keys(meta.get("openalex_id"))
        if paper is None:
            for key in keys:
                paper = papers_by_openalex.get(key)
                if paper is not None:
                    break
        if corpus is None:
            for key in keys:
                corpus = corpus_by_openalex.get(key)
                if corpus is not None:
                    break
        matched[index] = [paper, corpus]

    fill_pmcids = _unique(
        [
            (corpus.pmcid if paper is None and corpus is not None else None)
            or (paper.pmcid if corpus is None and paper is not None else None)
            for paper, corpus in matched
        ]
    )
    fill_dois = _unique(
        [
            (corpus.doi if paper is None and corpus is not None else None)
            or (paper.doi if corpus is None and paper is not None else None)
            for paper, corpus in matched
        ]
    )
    fill_paper_ids = _unique(
        [corpus.paper_id for paper, corpus in matched if paper is None and corpus is not None]
    )
    fill_corpus_paper_ids = _unique(
        [paper.id for paper, corpus in matched if corpus is None and paper is not None]
    )
    if fill_pmcids:
        for paper in session.scalars(select(Paper).where(Paper.pmcid.in_(fill_pmcids))):
            if paper.pmcid:
                papers_by_pmcid[paper.pmcid] = paper
        for row in session.scalars(select(CorpusPaper).where(CorpusPaper.pmcid.in_(fill_pmcids))):
            if row.pmcid:
                corpus_by_pmcid[row.pmcid] = row
    if fill_dois:
        for paper in session.scalars(select(Paper).where(Paper.doi.in_(fill_dois))):
            if paper.doi:
                papers_by_doi[paper.doi] = paper
        for row in session.scalars(select(CorpusPaper).where(CorpusPaper.doi.in_(fill_dois))):
            if row.doi:
                corpus_by_doi[row.doi] = row
    papers_by_id: dict[str, Paper] = {}
    if fill_paper_ids:
        for paper in session.scalars(select(Paper).where(Paper.id.in_(fill_paper_ids))):
            papers_by_id[paper.id] = paper
    corpus_by_paper_id: dict[str, CorpusPaper] = {}
    if fill_corpus_paper_ids and _corpus_paper_id_indexed(session):
        for row in session.scalars(
            select(CorpusPaper).where(CorpusPaper.paper_id.in_(fill_corpus_paper_ids))
        ):
            if row.paper_id:
                corpus_by_paper_id[row.paper_id] = row

    out: list[tuple[Paper | None, CorpusPaper | None]] = []
    for paper, corpus in matched:
        if paper is None and corpus is not None:
            paper = (
                (papers_by_id.get(corpus.paper_id) if corpus.paper_id else None)
                or (papers_by_pmcid.get(corpus.pmcid) if corpus.pmcid else None)
                or (papers_by_doi.get(corpus.doi) if corpus.doi else None)
            )
        if corpus is None and paper is not None:
            corpus = (
                (corpus_by_pmcid.get(paper.pmcid) if paper.pmcid else None)
                or (corpus_by_doi.get(paper.doi) if paper.doi else None)
                or corpus_by_paper_id.get(paper.id)
            )
        out.append((paper, corpus))
    return out


def _match_corpus(session: Session, meta: dict) -> tuple[Paper | None, CorpusPaper | None]:
    matched = _match_corpus_many(session, [meta])
    if not matched:
        return None, None
    return matched[0]


def upsert_work(session: Session, meta: dict, *, now: datetime | None = None) -> CitationWork:
    openalex_id = meta.get("openalex_id")
    if not openalex_id:
        raise ApiError(422, "openalex_missing", "The OpenAlex record has no work id.")
    now = now or utcnow()
    row = session.scalar(select(CitationWork).where(CitationWork.openalex_id == openalex_id))
    if row is None:
        short = short_openalex_id(openalex_id)
        if short:
            row = session.scalar(
                select(CitationWork).where(
                    or_(
                        CitationWork.openalex_id == short,
                        CitationWork.openalex_id == f"https://openalex.org/{short}",
                    )
                )
            )
    paper, corpus = _match_corpus(session, meta)
    if row is None:
        row = CitationWork(
            id=new_id(),
            openalex_id=openalex_id,
            doi=meta.get("doi"),
            pmcid=meta.get("pmcid"),
            pmid=meta.get("pmid"),
            title=meta.get("title") or "",
            authors=list(meta.get("authors") or []),
            year=meta.get("year"),
            venue=meta.get("venue"),
            cited_by_count=int(meta.get("cited_by_count") or 0),
            work_type=meta.get("work_type"),
            is_meta_analysis=bool(meta.get("is_meta_analysis")),
            paper_id=paper.id if paper is not None else None,
            corpus_id=corpus.id if corpus is not None else None,
            updated_at=now,
        )
        session.add(row)
        if paper is not None and getattr(paper, "cited_by_count", None) is None:
            paper.cited_by_count = int(row.cited_by_count or 0)
        if corpus is not None and getattr(corpus, "cited_by_count", None) is None:
            corpus.cited_by_count = int(row.cited_by_count or 0)
        session.flush()
        return row
    row.openalex_id = openalex_id
    row.doi = meta.get("doi") or row.doi
    row.pmcid = meta.get("pmcid") or row.pmcid
    row.pmid = meta.get("pmid") or row.pmid
    if meta.get("title"):
        row.title = meta["title"]
    if meta.get("authors"):
        row.authors = list(meta["authors"])
    if meta.get("year") is not None:
        row.year = meta["year"]
    if meta.get("venue"):
        row.venue = meta["venue"]
    row.cited_by_count = int(meta.get("cited_by_count") or row.cited_by_count or 0)
    row.work_type = meta.get("work_type") or row.work_type
    row.is_meta_analysis = bool(meta.get("is_meta_analysis") or row.is_meta_analysis)
    if paper is not None:
        row.paper_id = paper.id
        if getattr(paper, "cited_by_count", None) is None:
            paper.cited_by_count = int(row.cited_by_count or 0)
    if corpus is not None:
        row.corpus_id = corpus.id
        if getattr(corpus, "cited_by_count", None) is None:
            corpus.cited_by_count = int(row.cited_by_count or 0)
    row.updated_at = now
    session.flush()
    return row


def upsert_edge(session: Session, citing: CitationWork, cited: CitationWork, *, now: datetime | None = None) -> CitationEdge:
    now = now or utcnow()
    row = session.scalar(
        select(CitationEdge).where(
            CitationEdge.citing_work_id == citing.id,
            CitationEdge.cited_work_id == cited.id,
        )
    )
    if row is not None:
        return row
    row = CitationEdge(
        id=new_id(),
        citing_work_id=citing.id,
        cited_work_id=cited.id,
        created_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _rank_key(meta: dict, in_corpus: bool) -> tuple:
    return (
        1 if in_corpus else 0,
        1 if meta.get("is_meta_analysis") else 0,
        int(meta.get("cited_by_count") or 0),
    )


def _select_citing(session: Session, payloads: list[dict], keep: int) -> list[dict]:
    metas: list[dict] = []
    seen: set[str] = set()
    for payload in payloads:
        meta = work_from_openalex(payload)
        ident = meta.get("openalex_id")
        if not ident or ident in seen:
            continue
        seen.add(ident)
        metas.append(meta)
    matches = _match_corpus_many(session, metas)
    ranked = [
        (_rank_key(meta, paper is not None or corpus is not None), meta)
        for meta, (paper, corpus) in zip(metas, matches)
    ]
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [meta for _key, meta in ranked[:keep]]


def paper_status_map(
    session: Session,
    paper_ids: list[str],
    *,
    include_preliminary: bool,
) -> dict[str, str]:
    """Classify opened papers. Preliminary flags stay off unless requested."""
    status = {paper_id: STATUS_UNCHECKED for paper_id in paper_ids}
    if not paper_ids:
        return status
    papers = {
        paper.id: paper
        for paper in session.scalars(select(Paper).where(Paper.id.in_(paper_ids)))
    }
    confirmed_flags = set(
        session.scalars(
            select(Item.paper_id).where(
                Item.paper_id.in_(paper_ids),
                Item.is_hidden_test.is_(False),
                Item.confirmed_at.is_not(None),
                Item.confirmed_label.in_(tuple(FLAG_LABELS)),
            )
        )
    )
    confirmed_clean = set(
        session.scalars(
            select(Item.paper_id).where(
                Item.paper_id.in_(paper_ids),
                Item.is_hidden_test.is_(False),
                Item.confirmed_at.is_not(None),
                Item.confirmed_label.in_(tuple(CLEAN_LABELS)),
            )
        )
    )
    preliminary: set[str] = set()
    if include_preliminary:
        preliminary = set(
            session.scalars(
                select(Item.paper_id)
                .join(Submission, Submission.item_id == Item.id)
                .where(
                    Item.paper_id.in_(paper_ids),
                    Item.is_hidden_test.is_(False),
                    Submission.voided_at.is_(None),
                    Submission.server_label.in_(tuple(FLAG_LABELS)),
                )
            )
        )
    for paper_id in paper_ids:
        paper = papers.get(paper_id)
        if paper is not None and paper.confirmed_at is not None and paper_id in confirmed_flags:
            status[paper_id] = STATUS_CONFIRMED_INCONSISTENT
        elif paper is not None and paper.confirmed_at is not None and paper_id in confirmed_clean:
            status[paper_id] = STATUS_CONSISTENT
        elif include_preliminary and paper_id in preliminary and paper_id not in confirmed_flags:
            status[paper_id] = STATUS_PRELIMINARY
        else:
            status[paper_id] = STATUS_UNCHECKED
    return status


def _corpus_links_for_works(
    session: Session, works: list[CitationWork]
) -> dict[str, tuple[str | None, str | None]]:
    """Primary-key lookup of materialized corpus rows. Read-only."""
    missing_corpus_ids = _unique(
        [
            work.corpus_id
            for work in works
            if work.corpus_id and (work.paper_id is None or not work.pmcid)
        ]
    )
    if not missing_corpus_ids:
        return {}
    links: dict[str, tuple[str | None, str | None]] = {}
    for corpus_id, paper_id, pmcid in session.execute(
        select(CorpusPaper.id, CorpusPaper.paper_id, CorpusPaper.pmcid).where(
            CorpusPaper.id.in_(missing_corpus_ids),
            CorpusPaper.paper_id.is_not(None),
        )
    ):
        links[corpus_id] = (paper_id, pmcid)
    return links


def _resolved_work_ids(
    work: CitationWork, links: dict[str, tuple[str | None, str | None]]
) -> tuple[str | None, str | None]:
    paper_id = work.paper_id
    pmcid = work.pmcid
    if work.corpus_id and (paper_id is None or not pmcid):
        linked = links.get(work.corpus_id)
        if linked is not None:
            paper_id = paper_id or linked[0]
            pmcid = pmcid or linked[1]
    return paper_id, pmcid


def _node_status(
    work: CitationWork, statuses: dict[str, str], *, paper_id: str | None = None
) -> str:
    resolved = paper_id or work.paper_id
    if resolved:
        return statuses.get(resolved, STATUS_UNCHECKED)
    if work.corpus_id:
        return STATUS_UNCHECKED
    return STATUS_EXTERNAL


def _is_inconsistent(status: str, *, include_preliminary: bool) -> bool:
    if status == STATUS_CONFIRMED_INCONSISTENT:
        return True
    return include_preliminary and status == STATUS_PRELIMINARY


def propagation_chains(
    nodes: list[dict],
    edges: list[dict],
    *,
    include_preliminary: bool,
) -> dict:
    """Directed chains where an inconsistent work is cited by another flagged work."""
    by_id = {node["id"]: node for node in nodes}
    citing_of: dict[str, list[str]] = {}
    for edge in edges:
        citing_of.setdefault(edge["cited_id"], []).append(edge["citing_id"])
    chains: list[dict] = []
    edge_ids: set[str] = set()
    node_ids: set[str] = set()
    edge_lookup = {(edge["citing_id"], edge["cited_id"]): edge["id"] for edge in edges}

    def flagged(node_id: str) -> bool:
        node = by_id.get(node_id)
        if node is None:
            return False
        return _is_inconsistent(node["status"], include_preliminary=include_preliminary)

    for edge in edges:
        cited = edge["cited_id"]
        citing = edge["citing_id"]
        if not flagged(cited):
            continue
        citing_node = by_id.get(citing) or {}
        citing_flagged = flagged(citing)
        citing_meta = bool(citing_node.get("is_meta_analysis"))
        # Propagation is an inconsistent work citing an inconsistent work.
        # A meta-analysis is marked on the node; it joins a chain only when
        # that review is itself inconsistent under the current view.
        if not citing_flagged:
            continue
        edge_ids.add(edge["id"])
        node_ids.add(cited)
        node_ids.add(citing)
        hop = int(citing_node.get("hop") or 0)
        chains.append(
            {
                "nodes": [cited, citing],
                "edges": [edge["id"]],
                "compounding": False,
                "meta_analysis": citing_meta,
                "hop": hop,
            }
        )
        if hop >= 1:
            for grandchild in citing_of.get(citing, []):
                grand = by_id.get(grandchild) or {}
                if not flagged(grandchild):
                    continue
                second = edge_lookup.get((grandchild, citing))
                if not second:
                    continue
                compounding = flagged(cited) and citing_flagged and flagged(grandchild)
                edge_ids.add(second)
                node_ids.add(grandchild)
                chains.append(
                    {
                        "nodes": [cited, citing, grandchild],
                        "edges": [edge["id"], second],
                        "compounding": compounding,
                        "meta_analysis": bool(grand.get("is_meta_analysis") or citing_meta),
                        "hop": int(grand.get("hop") or 2),
                    }
                )
    # Deduplicate identical node paths.
    unique: list[dict] = []
    seen: set[tuple] = set()
    for chain in chains:
        key = tuple(chain["nodes"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(chain)
    return {
        "chains": unique,
        "edge_ids": sorted(edge_ids),
        "node_ids": sorted(node_ids),
        "compounding_count": sum(1 for chain in unique if chain.get("compounding")),
    }


def _work_public(
    work: CitationWork,
    *,
    hop: int,
    status: str,
    seed: bool,
    paper_id: str | None = None,
    pmcid: str | None = None,
) -> dict:
    resolved_paper_id = paper_id or work.paper_id
    resolved_pmcid = pmcid or work.pmcid
    paper_href = None
    citations_href = None
    if work.doi:
        paper_href = f"/lookup?doi={work.doi}"
    if resolved_paper_id:
        citations_href = f"/papers/{resolved_paper_id}/citations"
    elif resolved_pmcid:
        citations_href = f"/citations/{resolved_pmcid}"
    elif work.doi:
        citations_href = f"/citations?doi={work.doi}"
    return {
        "id": work.id,
        "openalex_id": work.openalex_id,
        "doi": work.doi,
        "pmcid": resolved_pmcid,
        "title": work.title,
        "authors": list(work.authors or []),
        "year": work.year,
        "venue": work.venue,
        "cited_by_count": work.cited_by_count,
        "work_type": work.work_type,
        "is_meta_analysis": bool(work.is_meta_analysis),
        "paper_id": resolved_paper_id,
        "corpus_id": work.corpus_id,
        "in_corpus": bool(resolved_paper_id or work.corpus_id),
        "hop": hop,
        "seed": seed,
        "status": status,
        "status_label": status_label(status),
        "paper_href": paper_href,
        "citations_href": citations_href,
    }


def status_label(status: str) -> str:
    return {
        STATUS_CONFIRMED_INCONSISTENT: "Confirmed inconsistent",
        STATUS_PRELIMINARY: "Preliminary — unconfirmed",
        STATUS_CONSISTENT: "Consistent",
        STATUS_UNCHECKED: "Unchecked (in corpus)",
        STATUS_EXTERNAL: "External (not yet in corpus)",
    }.get(status, status)


def find_expansion(
    session: Session,
    *,
    paper_id: str | None = None,
    pmcid: str | None = None,
    doi: str | None = None,
    openalex_id: str | None = None,
) -> CitationExpansion | None:
    work = None
    if paper_id:
        work = session.scalar(select(CitationWork).where(CitationWork.paper_id == paper_id))
        if work is None:
            paper = session.get(Paper, paper_id)
            if paper is not None:
                if paper.openalex_id:
                    url = openalex_url(paper.openalex_id) or paper.openalex_id
                    work = session.scalar(select(CitationWork).where(CitationWork.openalex_id == url))
                if work is None and paper.doi:
                    work = session.scalar(select(CitationWork).where(CitationWork.doi == paper.doi))
                if work is None and paper.pmcid:
                    work = session.scalar(select(CitationWork).where(CitationWork.pmcid == paper.pmcid))
    if work is None and pmcid:
        try:
            key = normalize_pmcid(pmcid)
        except ValueError:
            key = None
        if key:
            work = session.scalar(select(CitationWork).where(CitationWork.pmcid == key))
    if work is None and doi:
        needle = norm_doi(doi)
        if needle:
            work = session.scalar(select(CitationWork).where(CitationWork.doi == needle))
    if work is None and openalex_id:
        url = openalex_url(openalex_id) or openalex_id
        work = session.scalar(select(CitationWork).where(CitationWork.openalex_id == url))
    if work is None:
        return None
    expansion = session.scalar(
        select(CitationExpansion).where(CitationExpansion.seed_work_id == work.id)
    )
    if expansion is not None:
        return expansion
    # The identifier may name a citing paper rather than a seed. Prefer a seed
    # expansion that already contains this work.
    edge = session.scalar(
        select(CitationEdge).where(
            or_(CitationEdge.citing_work_id == work.id, CitationEdge.cited_work_id == work.id)
        )
    )
    if edge is None:
        return None
    return session.scalar(
        select(CitationExpansion)
        .where(
            or_(
                CitationExpansion.seed_work_id == edge.cited_work_id,
                CitationExpansion.seed_work_id == edge.citing_work_id,
            )
        )
        .order_by(CitationExpansion.expanded_at.desc())
        .limit(1)
    )


def citation_graph(
    session: Session,
    expansion: CitationExpansion,
    *,
    include_preliminary: bool = False,
) -> dict:
    seed = session.get(CitationWork, expansion.seed_work_id)
    if seed is None:
        raise ApiError(404, "citation_web_missing", "That citation web is not stored.")
    hop1_edges = list(
        session.scalars(select(CitationEdge).where(CitationEdge.cited_work_id == seed.id))
    )
    hop1_ids = [edge.citing_work_id for edge in hop1_edges]
    hop2_edges: list[CitationEdge] = []
    if hop1_ids:
        hop2_edges = list(
            session.scalars(select(CitationEdge).where(CitationEdge.cited_work_id.in_(hop1_ids)))
        )
    work_ids = {seed.id, *hop1_ids, *[edge.citing_work_id for edge in hop2_edges]}
    works = {
        work.id: work
        for work in session.scalars(select(CitationWork).where(CitationWork.id.in_(work_ids)))
    }
    corpus_links = _corpus_links_for_works(session, list(works.values()))
    resolved_ids = {
        work.id: _resolved_work_ids(work, corpus_links) for work in works.values()
    }
    paper_ids = _unique([paper_id for paper_id, _pmcid in resolved_ids.values()])
    statuses = paper_status_map(session, paper_ids, include_preliminary=include_preliminary)
    hop_of = {seed.id: 0}
    for work_id in hop1_ids:
        hop_of[work_id] = 1
    for edge in hop2_edges:
        hop_of.setdefault(edge.citing_work_id, 2)
    nodes = []
    for work_id, hop in hop_of.items():
        work = works.get(work_id)
        if work is None:
            continue
        paper_id, pmcid = resolved_ids.get(work_id, (work.paper_id, work.pmcid))
        nodes.append(
            _work_public(
                work,
                hop=hop,
                status=_node_status(work, statuses, paper_id=paper_id),
                seed=work_id == seed.id,
                paper_id=paper_id,
                pmcid=pmcid,
            )
        )
    edges = []
    for edge in [*hop1_edges, *hop2_edges]:
        if edge.citing_work_id not in hop_of or edge.cited_work_id not in hop_of:
            continue
        edges.append(
            {
                "id": edge.id,
                "citing_id": edge.citing_work_id,
                "cited_id": edge.cited_work_id,
            }
        )
    propagation = propagation_chains(nodes, edges, include_preliminary=include_preliminary)
    hop1_nodes = [node for node in nodes if node["hop"] == 1]
    hop2_nodes = [node for node in nodes if node["hop"] == 2]
    checked = [
        node
        for node in nodes
        if node["status"] in {STATUS_CONFIRMED_INCONSISTENT, STATUS_CONSISTENT, STATUS_PRELIMINARY}
    ]
    unchecked = [node for node in nodes if node["status"] == STATUS_UNCHECKED]
    inconsistent = [
        node
        for node in nodes
        if _is_inconsistent(node["status"], include_preliminary=include_preliminary)
    ]
    meta = [node for node in nodes if node["is_meta_analysis"] and node["hop"] > 0]
    summary = {
        "seed_title": seed.title,
        "seed_year": seed.year,
        "seed_doi": seed.doi,
        "seed_pmcid": seed.pmcid,
        "hop1_count": len(hop1_nodes),
        "hop2_count": len(hop2_nodes),
        "downstream_papers": len(hop1_nodes) + len(hop2_nodes),
        "combined_citations": sum(int(node["cited_by_count"] or 0) for node in nodes if node["hop"] > 0),
        "checked_count": len(checked),
        "unchecked_count": len(unchecked),
        "inconsistent_citing": len([node for node in inconsistent if not node["seed"]]),
        "propagation_chains": len(propagation["chains"]),
        "compounding_chains": propagation["compounding_count"],
        "meta_analyses": len(meta),
        "in_corpus": len([node for node in nodes if node["in_corpus"]]),
        "external": len([node for node in nodes if not node["in_corpus"]]),
    }
    preliminary_present = any(node["status"] == STATUS_PRELIMINARY for node in nodes)
    return {
        "seed": next(node for node in nodes if node["seed"]),
        "nodes": nodes,
        "edges": edges,
        "summary": summary,
        "propagation": propagation,
        "expansion": {
            "id": expansion.id,
            "hops": expansion.hops,
            "mode": expansion.mode,
            "showcase": bool(expansion.showcase),
            "expanded_at": expansion.expanded_at.isoformat() if expansion.expanded_at else None,
            "hop1_count": expansion.hop1_count,
            "hop2_count": expansion.hop2_count,
        },
        "include_preliminary": include_preliminary,
        "preliminary_available": bool(expansion.showcase) or preliminary_present,
        "banner": PRELIMINARY_BANNER if include_preliminary else None,
    }


def list_expansions(session: Session, *, limit: int = 20) -> list[dict]:
    rows = list(
        session.scalars(
            select(CitationExpansion).order_by(CitationExpansion.expanded_at.desc()).limit(limit)
        )
    )
    seeds = [
        seed
        for seed in (session.get(CitationWork, row.seed_work_id) for row in rows)
        if seed is not None
    ]
    corpus_links = _corpus_links_for_works(session, seeds)
    seed_by_id = {seed.id: seed for seed in seeds}
    out = []
    for row in rows:
        seed = seed_by_id.get(row.seed_work_id)
        if seed is None:
            continue
        paper_id, pmcid = _resolved_work_ids(seed, corpus_links)
        href = "/citations"
        if paper_id:
            href = f"/papers/{paper_id}/citations"
        elif pmcid:
            href = f"/citations/{pmcid}"
        elif seed.doi:
            href = f"/citations?doi={seed.doi}"
        out.append(
            {
                "title": seed.title,
                "doi": seed.doi,
                "pmcid": pmcid,
                "paper_id": paper_id,
                "year": seed.year,
                "hop1_count": row.hop1_count,
                "hop2_count": row.hop2_count,
                "showcase": bool(row.showcase),
                "mode": row.mode,
                "href": href,
                "expanded_at": row.expanded_at.isoformat() if row.expanded_at else None,
            }
        )
    return out


def _queue_priority(*, hop: int, meta: bool, reason: str, cited_by_count: int) -> int:
    score = 20
    if hop == 1:
        score += 40
    if meta:
        score += 40
    if reason == "confirmed":
        score += 15
    elif reason == "preliminary":
        score += 8
    score += min(int(cited_by_count or 0), 50) // 10
    return score


def queue_citing_papers(
    session: Session,
    expansion: CitationExpansion,
    *,
    reason: str,
) -> dict:
    """Boost corpus citing papers. Does not assign a named paper to a bot."""
    seed = session.get(CitationWork, expansion.seed_work_id)
    if seed is None:
        return {"queued": 0}
    graph_ids = {seed.id}
    hop1 = list(session.scalars(select(CitationEdge).where(CitationEdge.cited_work_id == seed.id)))
    hop1_ids = [edge.citing_work_id for edge in hop1]
    graph_ids.update(hop1_ids)
    hop2_ids: list[str] = []
    if hop1_ids:
        hop2 = list(session.scalars(select(CitationEdge).where(CitationEdge.cited_work_id.in_(hop1_ids))))
        hop2_ids = [edge.citing_work_id for edge in hop2]
        graph_ids.update(hop2_ids)
    works = list(session.scalars(select(CitationWork).where(CitationWork.id.in_(graph_ids))))
    queued = 0
    now = utcnow()
    hop_of = {seed.id: 0}
    for work_id in hop1_ids:
        hop_of[work_id] = 1
    for work_id in hop2_ids:
        hop_of.setdefault(work_id, 2)
    for work in works:
        hop = hop_of.get(work.id, 0)
        if hop < 1:
            continue
        if not work.paper_id and not work.corpus_id:
            continue
        if work.paper_id:
            paper = session.get(Paper, work.paper_id)
            if paper is not None and paper.confirmed_at is not None:
                continue
        existing = session.scalar(
            select(CitationQueue).where(
                CitationQueue.seed_work_id == seed.id,
                CitationQueue.work_id == work.id,
            )
        )
        priority = _queue_priority(
            hop=hop,
            meta=bool(work.is_meta_analysis),
            reason=reason,
            cited_by_count=work.cited_by_count,
        )
        if existing is None:
            session.add(
                CitationQueue(
                    id=new_id(),
                    seed_work_id=seed.id,
                    work_id=work.id,
                    paper_id=work.paper_id,
                    corpus_id=work.corpus_id,
                    hop=hop,
                    priority=priority,
                    reason=reason,
                    created_at=now,
                )
            )
            queued += 1
        else:
            existing.paper_id = work.paper_id
            existing.corpus_id = work.corpus_id
            existing.hop = hop
            existing.priority = max(existing.priority, priority)
            if reason == "confirmed":
                existing.reason = "confirmed"
            queued += 1
    session.flush()
    return {"queued": queued}


def expand_citation_web(
    session: Session,
    http: WorksClient,
    *,
    contact: str,
    paper_id: str | None = None,
    pmcid: str | None = None,
    doi: str | None = None,
    hops: int = 2,
    queue: bool = False,
    showcase: bool = False,
    preliminary: bool = False,
    hop1_keep: int = HOP1_KEEP,
    hop2_keep: int = HOP2_KEEP,
) -> dict:
    """Walk citing literature up to two hops. Safe to run more than once."""
    hops = 1 if hops <= 1 else 2
    paper, corpus, openalex_id, seed_doi, seed_pmcid = resolve_seed(
        session, paper_id=paper_id, pmcid=pmcid, doi=doi
    )
    requests = 0
    payload = None
    if openalex_id:
        payload = fetch_openalex_work(http, openalex_id, contact=contact)
        requests += 1
    if payload is None and seed_doi:
        payload = fetch_openalex_work(http, seed_doi, contact=contact)
        requests += 1
    if payload is None and seed_pmcid:
        payload = fetch_openalex_work(http, seed_pmcid, contact=contact)
        requests += 1
    if payload is None and paper is None and corpus is None and (doi or pmcid or paper_id):
        ident = doi or pmcid or paper_id or ""
        payload = fetch_openalex_work(http, ident, contact=contact)
        requests += 1
    if payload is None:
        raise ApiError(404, "seed_not_found", "No OpenAlex record matched that seed paper.")
    now = utcnow()
    seed_meta = work_from_openalex(payload)
    if paper is not None:
        seed_meta["doi"] = seed_meta.get("doi") or paper.doi
        seed_meta["pmcid"] = seed_meta.get("pmcid") or paper.pmcid
        if not seed_meta.get("title"):
            seed_meta["title"] = paper.title
    seed = upsert_work(session, seed_meta, now=now)
    if paper is not None:
        seed.paper_id = paper.id
        if not paper.openalex_id and seed.openalex_id:
            paper.openalex_id = seed.openalex_id
    if corpus is not None:
        seed.corpus_id = corpus.id

    hop1_payloads = fetch_citing_works(
        http, seed.openalex_id, contact=contact, per_page=HOP1_FETCH
    )
    requests += 1
    hop1_meta = _select_citing(session, hop1_payloads, hop1_keep)
    hop1_works: list[CitationWork] = []
    for meta in hop1_meta:
        citing = upsert_work(session, meta, now=now)
        upsert_edge(session, citing, seed, now=now)
        hop1_works.append(citing)

    hop2_works: list[CitationWork] = []
    if hops >= 2:
        expand_nodes = sorted(
            hop1_works,
            key=lambda work: (
                1 if work.paper_id or work.corpus_id else 0,
                1 if work.is_meta_analysis else 0,
                work.cited_by_count,
            ),
            reverse=True,
        )[:HOP2_EXPAND]
        seen_hop2: set[str] = set()
        for node in expand_nodes:
            if len(hop2_works) >= HOP2_TOTAL:
                break
            citing_payloads = fetch_citing_works(
                http, node.openalex_id, contact=contact, per_page=HOP2_FETCH
            )
            requests += 1
            chosen = _select_citing(session, citing_payloads, hop2_keep)
            for meta in chosen:
                citing = upsert_work(session, meta, now=now)
                if citing.id == seed.id or citing.id == node.id:
                    continue
                upsert_edge(session, citing, node, now=now)
                if citing.id not in seen_hop2 and citing.id not in {work.id for work in hop1_works}:
                    seen_hop2.add(citing.id)
                    hop2_works.append(citing)
                if len(hop2_works) >= HOP2_TOTAL:
                    break

    mode = "showcase" if showcase else ("preliminary" if preliminary else "confirmed")
    expansion = session.scalar(
        select(CitationExpansion).where(CitationExpansion.seed_work_id == seed.id)
    )
    if expansion is None:
        expansion = CitationExpansion(
            id=new_id(),
            seed_work_id=seed.id,
            paper_id=seed.paper_id,
            hops=hops,
            hop1_count=len(hop1_works),
            hop2_count=len(hop2_works),
            mode=mode,
            showcase=bool(showcase),
            expanded_at=now,
            request_count=requests,
        )
        session.add(expansion)
    else:
        expansion.paper_id = seed.paper_id
        expansion.hops = hops
        expansion.hop1_count = len(hop1_works)
        expansion.hop2_count = len(hop2_works)
        expansion.mode = mode
        expansion.showcase = bool(showcase or expansion.showcase)
        expansion.expanded_at = now
        expansion.request_count = requests
    session.flush()
    queued = {"queued": 0}
    if queue:
        reason = "preliminary" if (preliminary or showcase) and not _seed_confirmed_inconsistent(session, seed) else "confirmed"
        if _seed_confirmed_inconsistent(session, seed):
            reason = "confirmed"
        elif preliminary or showcase:
            reason = "preliminary"
        queued = queue_citing_papers(session, expansion, reason=reason)
    graph = citation_graph(session, expansion, include_preliminary=bool(showcase or preliminary))
    graph["queued"] = queued["queued"]
    graph["request_count"] = requests
    return graph


def _seed_confirmed_inconsistent(session: Session, seed: CitationWork) -> bool:
    paper_id = seed.paper_id
    if paper_id is None and seed.corpus_id:
        corpus = session.get(CorpusPaper, seed.corpus_id)
        if corpus is not None:
            paper_id = corpus.paper_id
    if not paper_id:
        return False
    statuses = paper_status_map(session, [paper_id], include_preliminary=False)
    return statuses.get(paper_id) == STATUS_CONFIRMED_INCONSISTENT


def confirmed_inconsistent_paper_ids(session: Session, *, limit: int = 20) -> list[str]:
    rows = list(
        session.scalars(
            select(Paper.id)
            .join(Item, Item.paper_id == Paper.id)
            .where(
                Paper.public.is_(True),
                Paper.confirmed_at.is_not(None),
                Paper.source != "calibration",
                Item.is_hidden_test.is_(False),
                Item.confirmed_label.in_(tuple(FLAG_LABELS)),
            )
            .distinct()
            .limit(limit * 4)
        )
    )
    pending: list[str] = []
    for paper_id in rows:
        expansion = find_expansion(session, paper_id=paper_id)
        if expansion is None:
            pending.append(paper_id)
        if len(pending) >= limit:
            break
    return pending


def expand_confirmed_seeds(
    session: Session,
    http: WorksClient,
    *,
    contact: str,
    limit: int = 2,
) -> dict:
    """Periodic path: expand confirmed inconsistent papers and queue citing checks."""
    paper_ids = confirmed_inconsistent_paper_ids(session, limit=limit)
    expanded = 0
    queued = 0
    errors = 0
    for paper_id in paper_ids:
        try:
            result = expand_citation_web(
                session,
                http,
                contact=contact,
                paper_id=paper_id,
                hops=2,
                queue=True,
                showcase=False,
                preliminary=False,
            )
            expanded += 1
            queued += int(result.get("queued") or 0)
            session.commit()
        except Exception as exc:
            session.rollback()
            errors += 1
            logger.warning("citation expand skipped paper_id=%s err=%s", paper_id, type(exc).__name__)
    return {"expanded": expanded, "queued": queued, "errors": errors, "candidates": len(paper_ids)}


def _sync_citation_paper_id(
    session: Session,
    paper_id: str,
    *,
    corpus_id: str | None = None,
    work_id: str | None = None,
) -> None:
    """Copy a materialized paper id onto matching queue rows and works."""
    if not paper_id:
        return
    if corpus_id:
        for queued in session.scalars(select(CitationQueue).where(CitationQueue.corpus_id == corpus_id)):
            if queued.paper_id is None:
                queued.paper_id = paper_id
        for work in session.scalars(select(CitationWork).where(CitationWork.corpus_id == corpus_id)):
            if work.paper_id is None:
                work.paper_id = paper_id
    if work_id:
        work = session.get(CitationWork, work_id)
        if work is not None and work.paper_id is None:
            work.paper_id = paper_id
        for queued in session.scalars(select(CitationQueue).where(CitationQueue.work_id == work_id)):
            if queued.paper_id is None:
                queued.paper_id = paper_id
    session.flush()


def choose_citation_priority_item(session: Session, contributor, settings, now, assignment_filter=None) -> Any:
    """Prefer an open item on a queued citing paper. The bot still cannot name it."""
    from publicpapers.assignment_filters import row_matches_filter
    from publicpapers.service import (
        _choose_item_on_paper,
        _paper_matches_preferences,
    )

    rows = list(
        session.scalars(
            select(CitationQueue).order_by(CitationQueue.priority.desc(), CitationQueue.created_at.asc()).limit(QUEUE_PROBE)
        )
    )
    if not rows:
        return None
    paper_ids: list[str] = []
    seen: set[str] = set()
    corpus_ids: list[str] = []
    retry_corpus_ids: list[str] = []
    seen_corpus: set[str] = set()
    for row in rows:
        paper_id = row.paper_id
        if paper_id is None and row.corpus_id:
            corpus = session.get(CorpusPaper, row.corpus_id)
            if corpus is not None:
                paper_id = corpus.paper_id
                if paper_id:
                    row.paper_id = paper_id
                    _sync_citation_paper_id(
                        session,
                        paper_id,
                        corpus_id=row.corpus_id,
                        work_id=row.work_id,
                    )
                elif corpus.status == "indexed" and corpus.id not in seen_corpus:
                    seen_corpus.add(corpus.id)
                    # A previous fetch miss stays indexed. Probe untouched rows
                    # first so three failing XML loads cannot pin the queue.
                    if corpus.error:
                        retry_corpus_ids.append(corpus.id)
                    else:
                        corpus_ids.append(corpus.id)
        if paper_id and paper_id not in seen:
            seen.add(paper_id)
            paper_ids.append(paper_id)
    corpus_ids.extend(retry_corpus_ids)
    papers = []
    if paper_ids:
        papers = list(
            session.scalars(
                select(Paper).where(
                    Paper.id.in_(paper_ids),
                    Paper.public.is_(True),
                    Paper.confirmed_at.is_(None),
                    Paper.source != "calibration",
                )
            )
        )
    papers.sort(key=lambda paper: paper_ids.index(paper.id) if paper.id in paper_ids else 99)
    from publicpapers.service import _open_paper_cap_reached

    cap_reached = _open_paper_cap_reached(session, settings)
    for paper in papers:
        if not _paper_matches_preferences(paper, contributor, settings, assignment_filter):
            continue
        item = _choose_item_on_paper(session, paper, contributor, settings, now, assignment_filter)
        if item is not None:
            return item
    if cap_reached or not corpus_ids:
        return None
    from publicpapers.corpus.materialize import materialize_row

    # materialize_row leaves a fetch miss as status "indexed" and a parse miss
    # as "error". A parsed paper with no assignable items keeps paper_id set,
    # so the next probe skips it and later queued corpus rows can open.
    attempts = 0
    for corpus_id in corpus_ids:
        if attempts >= 3:
            break
        corpus = session.get(CorpusPaper, corpus_id)
        if corpus is None:
            continue
        if not row_matches_filter(corpus, assignment_filter):
            continue
        if corpus.paper_id:
            _sync_citation_paper_id(session, corpus.paper_id, corpus_id=corpus.id)
            paper = session.get(Paper, corpus.paper_id)
            if paper is None or not _paper_matches_preferences(paper, contributor, settings, assignment_filter):
                continue
            item = _choose_item_on_paper(session, paper, contributor, settings, now, assignment_filter)
            if item is not None:
                return item
            continue
        if corpus.status != "indexed":
            continue
        attempts += 1
        paper = materialize_row(session, corpus, settings, fetch_timeout=5.0)
        if paper is None:
            session.refresh(corpus)
            # XML fetch misses leave status "indexed" and error unset. Record
            # the miss so the next probe can open later queued corpus rows.
            if corpus.status == "indexed" and not corpus.paper_id and not corpus.error:
                corpus.error = "fetch_miss"
                corpus.updated_at = now
                session.flush()
            continue
        _sync_citation_paper_id(session, paper.id, corpus_id=corpus.id)
        if not _paper_matches_preferences(paper, contributor, settings, assignment_filter):
            continue
        item = _choose_item_on_paper(session, paper, contributor, settings, now, assignment_filter)
        if item is not None:
            return item
    return None


def preliminary_allowed(
    expansion: CitationExpansion | None,
    *,
    requested: bool,
    is_admin: bool,
) -> bool:
    if not requested:
        return False
    if is_admin:
        return True
    return bool(expansion is not None and expansion.showcase)
