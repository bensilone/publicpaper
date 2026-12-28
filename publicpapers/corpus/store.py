"""Insert one draft. A second sighting of the same DOI, PMCID, or PMID merges ids."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.corpus.dedupe import clean_doi, clean_pmcid, clean_pmid
from publicpapers.corpus.records import CorpusDraft, cap_abstract
from publicpapers.models import CorpusPaper
from publicpapers.storage import Storage

_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def era_for_year(year: int | None, cutoff: int) -> str:
    if year is None:
        return "unknown"
    if year < cutoff:
        return "older"
    return "newer"


def accept_draft(
    session: Session,
    storage: Storage,
    draft: CorpusDraft,
    *,
    settings: Settings,
    require_checkable: bool,
) -> str:
    """Return stored, duplicate, retracted, or skipped."""
    draft.doi = clean_doi(draft.doi)
    draft.pmcid = clean_pmcid(draft.pmcid)
    draft.pmid = clean_pmid(draft.pmid)
    if not draft.identity_ok:
        return "skipped"
    if require_checkable and not draft.checkable and not draft.retracted:
        return "skipped"
    existing = find_existing(session, doi=draft.doi, pmcid=draft.pmcid, pmid=draft.pmid)
    if existing is not None:
        merge_ids(session, existing, draft)
        return "duplicate"
    now = datetime.now(timezone.utc)
    row_id = str(uuid.uuid4())
    name = storage_name(draft)
    xml_key = None
    content_hash = None
    if draft.redistributable and draft.xml:
        xml_key = f"corpus/xml/{name}.xml"
        content_hash = "sha256:" + hashlib.sha256(draft.xml).hexdigest()
        storage.put_bytes(xml_key, draft.xml, "application/xml")
        # Drop the bytes as soon as the object is stored. The batch must not
        # keep every article until the commit.
        draft.xml = None
    manifest_key = None
    if draft.manifest:
        manifest_key = f"corpus/manifest/{name}.json"
        body = {
            "source": draft.source,
            "pmcid": draft.pmcid,
            "doi": draft.doi,
            "files": draft.manifest,
        }
        storage.put_bytes(
            manifest_key,
            json.dumps(body, sort_keys=True).encode(),
            "application/json",
        )
    status = "retracted" if draft.retracted else "indexed"
    row = CorpusPaper(
        id=row_id,
        pmcid=draft.pmcid,
        pmid=draft.pmid,
        doi=draft.doi,
        title=draft.title or "",
        trans_title=draft.trans_title or None,
        journal=draft.journal,
        year=draft.year,
        field=draft.field or "other",
        subject=draft.subject,
        license=draft.license_raw,
        license_code=draft.license_code,
        redistributable=bool(draft.redistributable) and not draft.retracted,
        source=draft.source,
        source_url=draft.source_url,
        xml_url=draft.xml_url,
        xml_key=xml_key,
        manifest_key=manifest_key,
        has_tables=draft.has_tables,
        has_supplementary=draft.has_supplementary,
        has_statistics=draft.has_statistics,
        n_refs=draft.n_refs,
        checkable=draft.checkable,
        rich=draft.rich,
        priority=draft.priority,
        status=status,
        sample_key=_sample_key(),
        era=era_for_year(draft.year, settings.recency_cutoff_year),
        openalex_id=draft.openalex_id,
        topic_field_id=draft.topic_field_id,
        topic_subfield_id=draft.topic_subfield_id,
        topic_field=draft.topic_field,
        topic_subfield=draft.topic_subfield,
        cited_by_count=draft.cited_by_count,
        retracted=draft.retracted,
        abstract_text=cap_abstract(draft.abstract),
        enrichment_pending=bool(draft.enrichment_pending),
        content_hash=content_hash,
        created_at=now,
        updated_at=now,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        winner = find_existing(session, doi=draft.doi, pmcid=draft.pmcid, pmid=draft.pmid)
        if winner is not None:
            merge_ids(session, winner, draft)
        return "duplicate"
    if draft.retracted:
        return "retracted"
    return "stored"


def find_existing(
    session: Session,
    *,
    doi: str | None,
    pmcid: str | None,
    pmid: str | None,
) -> CorpusPaper | None:
    if doi:
        row = session.scalar(select(CorpusPaper).where(CorpusPaper.doi == doi))
        if row is not None:
            return row
    if pmcid:
        row = session.scalar(select(CorpusPaper).where(CorpusPaper.pmcid == pmcid))
        if row is not None:
            return row
    if pmid:
        return session.scalar(select(CorpusPaper).where(CorpusPaper.pmid == pmid))
    return None


def merge_ids(session: Session, row: CorpusPaper, draft: CorpusDraft) -> None:
    """Fill identifiers the first copy did not have. Do not steal an id another row owns."""
    try:
        with session.begin_nested():
            changed = False
            if row.doi is None and draft.doi and not _taken(session, CorpusPaper.doi, draft.doi, row.id):
                row.doi = draft.doi
                changed = True
            if row.pmcid is None and draft.pmcid and not _taken(session, CorpusPaper.pmcid, draft.pmcid, row.id):
                row.pmcid = draft.pmcid
                changed = True
            if row.pmid is None and draft.pmid and not _taken(session, CorpusPaper.pmid, draft.pmid, row.id):
                row.pmid = draft.pmid
                changed = True
            if draft.openalex_id and not row.openalex_id:
                row.openalex_id = draft.openalex_id
                changed = True
            for attr in ("topic_field_id", "topic_subfield_id", "topic_field", "topic_subfield"):
                incoming = getattr(draft, attr)
                if incoming and not getattr(row, attr):
                    setattr(row, attr, incoming)
                    changed = True
            if draft.cited_by_count is not None and row.cited_by_count is None:
                row.cited_by_count = int(draft.cited_by_count)
                changed = True
            if draft.retracted and not row.retracted:
                row.retracted = True
                row.status = "retracted"
                changed = True
            if draft.trans_title and not row.trans_title:
                row.trans_title = draft.trans_title
                changed = True
            if changed:
                row.updated_at = datetime.now(timezone.utc)
                session.flush()
    except IntegrityError:
        return


def storage_name(draft: CorpusDraft) -> str:
    raw = draft.pmcid or (draft.doi or "") or (f"PMID{draft.pmid}" if draft.pmid else "paper")
    cleaned = _NAME.sub("_", raw).strip("._")[:120]
    return cleaned or "paper"


def _taken(session: Session, column, value: str, row_id: str) -> bool:
    owner = session.scalar(select(CorpusPaper.id).where(column == value, CorpusPaper.id != row_id))
    return owner is not None


def _sample_key() -> int:
    from publicpapers.corpus.sample import new_sample_key

    return new_sample_key()
