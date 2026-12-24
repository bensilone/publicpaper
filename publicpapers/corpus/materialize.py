"""Turn one indexed corpus row into papers and items on first assignment."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.intake.fetch import user_agent
from publicpapers.intake.pipeline import VersionFixed, ingest_xml
from publicpapers.models import CorpusPaper, Paper
from publicpapers.storage import Storage, build_storage

_XML_HOSTS = {
    "ftp.ebi.ac.uk",
    "www.ebi.ac.uk",
    "ebi.ac.uk",
    "europepmc.org",
    "www.europepmc.org",
    "pmc-oa-opendata.s3.amazonaws.com",
    "pmc-oa-opendata.s3.us-east-1.amazonaws.com",
    "www.ncbi.nlm.nih.gov",
    "ncbi.nlm.nih.gov",
    "ftp.ncbi.nlm.nih.gov",
    "www.biorxiv.org",
    "biorxiv.org",
    "www.medrxiv.org",
    "medrxiv.org",
    "journals.plos.org",
}
_MAX_XML = 20_000_000
# The corpus job's bucket. Prod does not set PUBLICPAPERS_CORPUS_BUCKET.
DEFAULT_CORPUS_BUCKET = "publicpapers-517500-corpus"


def corpus_bucket_name(settings: Settings) -> str:
    """Bucket for stored corpus XML.

    An explicit corpus bucket wins. On the gcs backend, an empty setting uses
    the corpus job's bucket rather than the papers bucket.
    """
    chosen = (settings.corpus_bucket or "").strip()
    if chosen:
        return chosen
    if settings.storage_backend == "gcs":
        return DEFAULT_CORPUS_BUCKET
    return settings.gcs_bucket


def corpus_storage(settings: Settings) -> Storage:
    directory = str(Path(settings.storage_dir) / "corpus")
    return build_storage(settings.storage_backend, directory, corpus_bucket_name(settings))


def snapshot_storage(settings: Settings) -> Storage:
    return build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)


def materialize_one(
    session: Session,
    settings: Settings,
    *,
    fields: list[str] | None,
    eras: list[str] | None,
    fetch_timeout: float = 60.0,
    assignment_filter=None,
) -> Paper | None:
    """Sample one indexed row and parse it. Failures leave the row for a later try or mark it."""
    from publicpapers.corpus.sample import sample_indexed

    row = sample_indexed(session, fields=fields, eras=eras, assignment_filter=assignment_filter)
    if row is None:
        return None
    return materialize_row(session, row, settings, fetch_timeout=fetch_timeout)


def materialize_row(
    session: Session,
    row: CorpusPaper,
    settings: Settings,
    *,
    fetch_timeout: float = 60.0,
) -> Paper | None:
    if row.status == "parsed" and row.paper_id:
        return session.get(Paper, row.paper_id)
    try:
        xml = _load_xml(row, settings, fetch_timeout=fetch_timeout)
    except Exception:
        return None
    snapshots = snapshot_storage(settings)
    openalex = {"id": row.openalex_id} if row.openalex_id else None
    try:
        with session.begin_nested():
            paper = ingest_xml(
                session,
                snapshots,
                pmcid=row.pmcid,
                xml=xml,
                openalex=openalex,
                source=row.source or "pmc_oa",
                retain_bytes=bool(row.redistributable),
            )
            if row.field:
                paper.field = row.field
            _copy_topic(paper, row)
            row.status = "parsed"
            row.paper_id = paper.id
            row.updated_at = _now()
            row.error = None
            session.flush()
    except VersionFixed:
        paper = _existing_paper(session, row)
        _link(session, row, paper, error=None if paper else "version_fixed")
        return paper
    except IntegrityError:
        paper = _existing_paper(session, row)
        _link(session, row, paper, error=None if paper else "duplicate_paper")
        return paper
    except Exception as exc:
        _link(session, row, None, error=type(exc).__name__)
        return None
    return paper


def _load_xml(row: CorpusPaper, settings: Settings, *, fetch_timeout: float = 60.0) -> bytes:
    if row.xml_key:
        return corpus_storage(settings).get_bytes(row.xml_key)
    if not row.xml_url or not _host_allowed(row.xml_url):
        raise FileNotFoundError("no_xml")
    with httpx.Client(timeout=fetch_timeout, follow_redirects=True) as client:
        response = client.get(row.xml_url, headers={"User-Agent": user_agent(settings.contact_email)})
    if response.status_code != 200 or not _host_allowed(str(response.url)):
        raise FileNotFoundError("xml_fetch_failed")
    if len(response.content) > _MAX_XML:
        raise FileNotFoundError("xml_too_large")
    return response.content


def _host_allowed(url: str) -> bool:
    host = (httpx.URL(url).host or "").lower()
    return host in _XML_HOSTS


def _existing_paper(session: Session, row: CorpusPaper) -> Paper | None:
    if row.pmcid:
        found = session.scalar(select(Paper).where(Paper.pmcid == row.pmcid))
        if found is not None:
            return found
    if row.doi:
        return session.scalar(select(Paper).where(Paper.doi == row.doi))
    return None


def _copy_topic(paper: Paper, row: CorpusPaper) -> None:
    for attr in ("topic_field_id", "topic_subfield_id", "topic_field", "topic_subfield"):
        incoming = getattr(row, attr, None)
        if incoming and not getattr(paper, attr, None):
            setattr(paper, attr, incoming)
    incoming_cited = getattr(row, "cited_by_count", None)
    if incoming_cited is not None and getattr(paper, "cited_by_count", None) is None:
        paper.cited_by_count = int(incoming_cited)
    if row.field_source and not paper.field_source:
        paper.field_source = row.field_source


def _link(session: Session, row: CorpusPaper, paper: Paper | None, *, error: str | None) -> None:
    if paper is not None:
        _copy_topic(paper, row)
        row.status = "parsed"
        row.paper_id = paper.id
        row.error = None
    else:
        row.status = "error"
        row.error = (error or "error")[:200]
    row.updated_at = _now()
    session.flush()


def _now() -> datetime:
    return datetime.now(timezone.utc)
