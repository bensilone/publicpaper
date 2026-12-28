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

# CJK UTF-8 bytes misread as Latin-1 leave lead bytes such as æ beside real
# CJK characters. Valid æ in Danish or French does not sit next to CJK.
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_LATIN1_UTF8_LEAD = re.compile(r"[\u00c0-\u00ef]")
_PROGRESS_EVERY = 500


def metadata_looks_garbled(text: str | None) -> bool:
    value = text or ""
    if not value:
        return False
    if still_garbled(value):
        return True
    if repair_text(value) != value:
        return True
    return bool(_CJK.search(value) and _LATIN1_UTF8_LEAD.search(value))


def authors_look_garbled(stored: list | None) -> bool:
    for item in stored or []:
        if isinstance(item, str) and metadata_looks_garbled(item):
            return True
    return False


def authors_have_duplicates(stored: list | None) -> bool:
    names = [str(item).strip() for item in (stored or []) if str(item).strip()]
    return len(names) != len(set(names))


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


def paper_needs_metadata_repair(paper: Paper) -> bool:
    stored_authors = paper.authors if isinstance(paper.authors, list) else []
    return (
        metadata_looks_garbled(paper.title)
        or metadata_looks_garbled(paper.abstract_text)
        or metadata_looks_garbled(paper.trans_title)
        or authors_look_garbled(stored_authors)
        or authors_have_duplicates(stored_authors)
    )


def _stored_author_names(raw: list | None) -> list[str]:
    names: list[str] = []
    for item in raw or []:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
    return names


def _clean_authors(raw: list | None) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        if isinstance(item, str) and item.strip():
            name = repair_text(item).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            names.append(name)
    return names


def _parsed_authors_clean(parsed: list[str]) -> bool:
    return bool(parsed) and not any(metadata_looks_garbled(name) for name in parsed)


def _apply_author_repair(paper: Paper, parsed_authors: list[str] | None) -> bool:
    raw_names = _stored_author_names(paper.authors if isinstance(paper.authors, list) else [])
    cleaned = _clean_authors(raw_names)
    parsed = list(parsed_authors or [])
    replacement: list[str] | None = None
    if parsed and _parsed_authors_clean(parsed) and (
        authors_look_garbled(raw_names)
        or authors_have_duplicates(raw_names)
        or authors_look_leaked(raw_names, parsed)
        or cleaned != raw_names
    ):
        replacement = parsed
    elif cleaned != raw_names:
        replacement = cleaned
    if replacement is None or replacement == raw_names:
        return False
    paper.authors = list(replacement)
    return True


def _repair_text_field(current: str | None, parsed: str | None) -> str | None:
    stored = current or ""
    if parsed and (
        not stored.strip()
        or (metadata_looks_garbled(stored) and not metadata_looks_garbled(parsed))
    ):
        return parsed
    if stored and metadata_looks_garbled(stored):
        fixed = repair_text(stored)
        if fixed != stored:
            return fixed
    return None


def repair_paper_metadata(
    session: Session,
    storage: Storage | None,
    paper: Paper,
    *,
    xml: bytes | None = None,
) -> dict:
    """Refresh title, authors, abstract, and trans-title from JATS when the stored values are damaged.

    Clean titles and author lists stay as they are. The snapshot hash is not rewritten.
    When XML is missing, garbled author names are still repaired with repair_text.
    """
    raw = xml if xml is not None else snapshot_bytes(storage, paper)
    result = {
        "paper_id": paper.id,
        "doi": paper.doi,
        "pmcid": paper.pmcid,
        "changed": False,
        "fields": [],
    }
    parsed = None
    if raw:
        try:
            parsed = parse_jats(raw)
        except ValueError:
            result["skipped"] = "not_jats"
            return result
    else:
        result["skipped"] = "no_xml"

    parsed_title = parsed.title if parsed is not None else ""
    parsed_abstract = parsed.abstract if parsed is not None else ""
    parsed_trans = parsed.trans_title if parsed is not None else ""
    parsed_authors = list(parsed.authors) if parsed is not None else []

    new_title = _repair_text_field(paper.title, parsed_title)
    if new_title and paper.title != new_title:
        paper.title = new_title
        result["fields"].append("title")
    if _apply_author_repair(paper, parsed_authors):
        result["fields"].append("authors")
    new_abstract = _repair_text_field(paper.abstract_text, parsed_abstract)
    if new_abstract:
        from publicpapers.corpus.records import cap_abstract

        capped = cap_abstract(new_abstract)
        if capped and paper.abstract_text != capped:
            paper.abstract_text = capped
            result["fields"].append("abstract")
    new_trans = _repair_text_field(paper.trans_title, parsed_trans)
    if new_trans and paper.trans_title != new_trans:
        paper.trans_title = new_trans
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
        new_corpus_title = _repair_text_field(corpus.title, parsed_title)
        if new_corpus_title and corpus.title != new_corpus_title:
            corpus.title = new_corpus_title
            result["fields"].append("corpus_title")
        if parsed_trans and not (corpus.trans_title or "").strip():
            corpus.trans_title = parsed_trans
            result["fields"].append("corpus_trans_title")
        new_corpus_abstract = _repair_text_field(corpus.abstract_text, parsed_abstract)
        if new_corpus_abstract:
            from publicpapers.corpus.records import cap_abstract

            capped = cap_abstract(new_corpus_abstract)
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
    progress_every: int = _PROGRESS_EVERY,
) -> list[dict]:
    """Repair stored papers that have garbled titles or leaked authors."""
    query = select(Paper).where(Paper.source != "calibration")
    if doi:
        query = query.where(Paper.doi == doi)
    if pmcid:
        query = query.where(Paper.pmcid == pmcid.upper())
    reports: list[dict] = []
    inspected = 0
    targeted = bool(doi or pmcid)
    print(
        f"repair_jats_metadata start limit={max(1, limit)} dry_run={dry_run}",
        flush=True,
    )
    for paper in session.scalars(query.order_by(Paper.created_at.desc()).limit(max(1, limit))):
        inspected += 1
        needs = targeted or paper_needs_metadata_repair(paper)
        if needs:
            report = repair_paper_metadata(session, storage, paper)
            reports.append(report)
            if dry_run:
                session.expire(paper)
        if progress_every and inspected % progress_every == 0:
            changed = sum(1 for row in reports if row.get("changed"))
            print(
                f"repair_jats_metadata progress scanned={inspected} "
                f"candidates={len(reports)} changed={changed} dry_run={dry_run}",
                flush=True,
            )
    changed = sum(1 for row in reports if row.get("changed"))
    print(
        f"repair_jats_metadata scanned={inspected} candidates={len(reports)} "
        f"changed={changed} dry_run={dry_run}",
        flush=True,
    )
    return reports
