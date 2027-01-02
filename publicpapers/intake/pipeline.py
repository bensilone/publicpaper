"""Store one fetched document and its atomic items. The first hash is the version."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from publicpapers.corpus.records import cap_abstract
from publicpapers.fields import field_from_openalex, field_from_text, topic_ids_from_work, topics_payload
from publicpapers.intake.fetch import NotOpenAccess
from publicpapers.intake.jats import parse_jats
from publicpapers.models import Item, Paper
from publicpapers.storage import Storage


class VersionFixed(Exception):
    """A different byte string arrived for a document that is already fixed."""


def _cited_by_count(openalex: dict | None) -> int | None:
    if not isinstance(openalex, dict) or openalex.get("cited_by_count") is None:
        return None
    try:
        return int(openalex.get("cited_by_count") or 0)
    except (TypeError, ValueError):
        return None


def _new_id() -> str:
    import uuid

    return str(uuid.uuid4())


def ingest_xml(
    session: Session,
    storage: Storage,
    *,
    pmcid: str | None,
    xml: bytes,
    openalex: dict | None = None,
    source: str = "pmc_oa",
    retain_bytes: bool = True,
    record_code: bool = True,
) -> Paper:
    from publicpapers.textrepair import decode_xml_bytes

    xml = decode_xml_bytes(xml)
    parsed = parse_jats(xml)
    if parsed.closed:
        raise NotOpenAccess()
    digest = "sha256:" + hashlib.sha256(xml).hexdigest()
    pmcid = (pmcid or parsed.pmcid or "").upper() or None
    doi = (parsed.doi or "").strip() or None
    existing = None
    if pmcid:
        existing = session.scalar(select(Paper).where(Paper.pmcid == pmcid))
    if existing is None and doi:
        existing = session.scalar(select(Paper).where(Paper.doi == doi))
    if existing is not None:
        if existing.content_hash == digest:
            if record_code:
                _record_code_links(session, existing, xml)
            return existing
        raise VersionFixed()
    topic = topic_ids_from_work(openalex if isinstance(openalex, dict) else None)
    field = field_from_openalex(openalex) or field_from_text(" ".join(parsed.subjects)) or "medicine"
    year = parsed.year
    if year is None and openalex and openalex.get("publication_year"):
        try:
            year = int(openalex["publication_year"])
        except (TypeError, ValueError):
            year = None
    paper = Paper(
        id=_new_id(),
        pmcid=pmcid,
        doi=doi,
        title=parsed.title,
        trans_title=parsed.trans_title or None,
        authors=parsed.authors,
        year=year,
        field=field,
        license=parsed.license,
        source=source,
        public=True,
        content_hash=digest,
        storage_key="",
        openalex_id=(openalex or {}).get("id") if isinstance(openalex, dict) else None,
        topic_field_id=topic["topic_field_id"],
        topic_subfield_id=topic["topic_subfield_id"],
        topic_field=topic["topic_field"],
        topic_subfield=topic["topic_subfield"],
        topics_json=topics_payload(openalex if isinstance(openalex, dict) else None),
        cited_by_count=_cited_by_count(openalex),
        byte_size=len(xml),
        abstract_text=cap_abstract(parsed.abstract),
        created_at=datetime.now(timezone.utc),
    )
    try:
        with session.begin_nested():
            session.add(paper)
            session.flush()
    except IntegrityError:
        winner = None
        if pmcid:
            winner = session.scalar(select(Paper).where(Paper.pmcid == pmcid))
        if winner is None and doi:
            winner = session.scalar(select(Paper).where(Paper.doi == doi))
        if winner is None:
            raise
        if winner.content_hash == digest:
            if record_code:
                _record_code_links(session, winner, xml)
            return winner
        raise VersionFixed()
    # NC/ND full text is not written. The hash still fixes the version, and
    # the items below are the short quotes the site is allowed to show.
    if retain_bytes:
        key = f"snapshots/{paper.id}/{digest.removeprefix('sha256:')}.xml"
        paper.storage_key = storage.put_bytes(key, xml, "application/xml")
    for position, item in enumerate(parsed.items):
        session.add(
            Item(
                id=_new_id(),
                paper_id=paper.id,
                kind=item.kind,
                position=position,
                text=item.text,
                is_hidden_test=False,
            )
        )
    session.flush()
    if record_code:
        _record_code_links(session, paper, xml)
    return paper


def _record_code_links(session: Session, paper: Paper, xml: bytes) -> None:
    """Best-effort. A metadata host that does not answer leaves the link unresolved."""
    from publicpapers.checks.code_links import attach_code_links

    try:
        attach_code_links(session, paper, xml.decode("utf-8", "replace")[:1_000_000])
    except Exception:
        return
