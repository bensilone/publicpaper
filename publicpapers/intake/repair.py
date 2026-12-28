"""Re-extract paper metadata from stored JATS without overwriting clean rows."""

from __future__ import annotations

import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from publicpapers.context import snapshot_bytes
from publicpapers.intake.jats import parse_jats
from publicpapers.models import CorpusPaper, Paper
from publicpapers.storage import Storage
from publicpapers.textrepair import repair_text, still_garbled

_MOJIBAKE = re.compile(r"[ÃÂæçåÉ]|[\u0080-\u009f]|\ufffd")


def metadata_looks_garbled(text: str | None) -> bool:
    value = text or ""
    if not value:
        return False
    if still_garbled(value) or _MOJIBAKE.search(value):
        return True
    return repair_text(value) != value


def authors_look_leaked(stored: list | None, parsed: list[str]) -> bool:
    names = [str(item).strip() for item in (stored or []) if str(item).strip()]
    if not parsed:
        return False
    if names == parsed:
        return False
    if not names:
        return True
    if len(names) > len(parsed):
        return True
    if len(names) != len(set(names)) and len(parsed) == len(set(parsed)):
        return True
    return False


def _clean_authors(raw: list | None) -> list[str]:
    names: list[str] = []
    for item in raw or []:
        if isinstance(item, str) and item.strip():
            names.append(repair_text(item).strip())
    return names


def repair_paper_metadata(
    session: Session,
    storage: Storage | None,
    paper: Paper,
    *,
    xml: bytes | None = None,
) -> dict:
    """Refresh title, authors, abstract, and trans-title from JATS when the stored values are damaged.

    Clean titles and author lists stay as they are. The snapshot hash is not rewritten.
    """
    raw = xml if xml is not None else snapshot_bytes(storage, paper)
    result = {
        "paper_id": paper.id,
        "doi": paper.doi,
        "pmcid": paper.pmcid,
        "changed": False,
        "fields": [],
    }
    if not raw:
        result["skipped"] = "no_xml"
        return result
    try:
        parsed = parse_jats(raw)
    except ValueError:
        result["skipped"] = "not_jats"
        return result

    stored_authors = _clean_authors(paper.authors if isinstance(paper.authors, list) else [])
    if parsed.title and (
        not (paper.title or "").strip()
        or (metadata_looks_garbled(paper.title) and not metadata_looks_garbled(parsed.title))
    ):
        if paper.title != parsed.title:
            paper.title = parsed.title
            result["fields"].append("title")
    if parsed.authors and authors_look_leaked(stored_authors, parsed.authors):
        paper.authors = list(parsed.authors)
        result["fields"].append("authors")
    if parsed.abstract and (
        not (paper.abstract_text or "").strip()
        or (
            metadata_looks_garbled(paper.abstract_text)
            and not metadata_looks_garbled(parsed.abstract)
        )
    ):
        from publicpapers.corpus.records import cap_abstract

        capped = cap_abstract(parsed.abstract)
        if capped and paper.abstract_text != capped:
            paper.abstract_text = capped
            result["fields"].append("abstract")
    if parsed.trans_title and (
        not (paper.trans_title or "").strip()
        or (
            metadata_looks_garbled(paper.trans_title)
            and not metadata_looks_garbled(parsed.trans_title)
        )
    ):
        if paper.trans_title != parsed.trans_title:
            paper.trans_title = parsed.trans_title
            result["fields"].append("trans_title")

    corpus = None
    clauses = []
    if paper.id:
        clauses.append(CorpusPaper.paper_id == paper.id)
    if paper.doi:
        clauses.append(CorpusPaper.doi == paper.doi)
    if paper.pmcid:
        clauses.append(CorpusPaper.pmcid == paper.pmcid)
    if clauses:
        corpus = session.scalar(select(CorpusPaper).where(or_(*clauses)).limit(1))
    if corpus is not None:
        if parsed.title and (
            not (corpus.title or "").strip()
            or (metadata_looks_garbled(corpus.title) and not metadata_looks_garbled(parsed.title))
        ):
            if corpus.title != parsed.title:
                corpus.title = parsed.title
                result["fields"].append("corpus_title")
        if parsed.trans_title and not (corpus.trans_title or "").strip():
            corpus.trans_title = parsed.trans_title
            result["fields"].append("corpus_trans_title")
        if parsed.abstract and (
            not (corpus.abstract_text or "").strip()
            or (
                metadata_looks_garbled(corpus.abstract_text)
                and not metadata_looks_garbled(parsed.abstract)
            )
        ):
            from publicpapers.corpus.records import cap_abstract

            capped = cap_abstract(parsed.abstract)
            if capped and corpus.abstract_text != capped:
                corpus.abstract_text = capped
                result["fields"].append("corpus_abstract")

    result["changed"] = bool(result["fields"])
    result["title"] = paper.title
    result["authors"] = list(paper.authors or [])
    result["trans_title"] = paper.trans_title or ""
    return result


def repair_jats_metadata(
    session: Session,
    storage: Storage | None,
    *,
    doi: str | None = None,
    pmcid: str | None = None,
    limit: int = 200,
    dry_run: bool = False,
) -> list[dict]:
    """Repair stored papers that have garbled titles or leaked authors."""
    query = select(Paper).where(Paper.source != "calibration")
    if doi:
        query = query.where(Paper.doi == doi)
    if pmcid:
        query = query.where(Paper.pmcid == pmcid.upper())
    rows = list(session.scalars(query.order_by(Paper.created_at.desc()).limit(max(1, limit))))
    reports: list[dict] = []
    for paper in rows:
        stored_authors = paper.authors if isinstance(paper.authors, list) else []
        needs = (
            metadata_looks_garbled(paper.title)
            or metadata_looks_garbled(paper.abstract_text)
            or metadata_looks_garbled(paper.trans_title)
            or len(stored_authors) != len({str(item) for item in stored_authors})
            or len(stored_authors) > 12
        )
        if doi or pmcid:
            needs = True
        if not needs:
            continue
        report = repair_paper_metadata(session, storage, paper)
        reports.append(report)
        if dry_run:
            session.expire(paper)
    return reports
