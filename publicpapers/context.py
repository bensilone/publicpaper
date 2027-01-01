"""Scrubbed same-paper context for an active lease.

The assignment snippet stays blind: no paper id, title, DOI, or authors.
This module returns sibling item text and methods excerpts from the same
paper after a deterministic scrub of identifying strings.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.intake.jats import local, norm_ws
from publicpapers.models import CorpusPaper, Item, Paper
from publicpapers.storage import Storage
from publicpapers.textrepair import decode_xml_bytes, repair_text

REDACTED = "[redacted]"

# Check kinds whose stored text is paper content. Discovery and metadata
# rows can carry other accounts' work and are left out.
SIBLING_KINDS = ("table", "statistic", "reference", "code_consistency")

MAX_SIBLINGS = 16
MAX_SIBLING_CHARS = 2500
MAX_EXCERPTS = 6
MAX_EXCERPT_CHARS = 2000
MAX_TOTAL_CHARS = 20000

_DOI = re.compile(r"\b(?:doi:\s*)?10\.\d{4,9}/[^\s\]>\"']+", re.I)
_URL = re.compile(r"https?://[^\s\]>\"']+|www\.[^\s\]>\"']+", re.I)
_EMAIL = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.I)
_PMC = re.compile(r"\bPMC(?:ID)?[:\s]*\d+\b", re.I)
_PMID = re.compile(r"\bPMID[:\s]*\d+\b", re.I)
_GRANT = re.compile(
    r"\b(?:grant|award|fellowship)\s+(?:no\.?|number|#)?\s*[A-Z0-9][A-Z0-9./\-]{3,}\b",
    re.I,
)
_NIH_GRANT = re.compile(r"\b[RPKUF]\d{2}[A-Z]{2}\d{6}\b")

_METHODS_HEADING = re.compile(
    r"\b(?:materials?\s+and\s+methods|patients?\s+and\s+methods|"
    r"experimental\s+procedures|statistical\s+analys[ie]s|statistical\s+methods|"
    r"data\s+analys[ie]s|study\s+design|experimental\s+design|methods|statistics)\b",
    re.I,
)
_YEAR_OR_NUMBER = re.compile(r"^\d+(?:\.\d+)?$")
_SKIP_HEADING = re.compile(
    r"\b(?:acknowledgements?|acknowledgments?|funding|author\s+contributions?|"
    r"competing\s+interests?|conflicts?\s+of\s+interest|correspondence|"
    r"supplementary|supporting\s+information|references?|bibliography)\b",
    re.I,
)
_SKIP_SEC_TYPES = {
    "ack",
    "acknowledgments",
    "acknowledgements",
    "funding",
    "author-contributions",
    "conflict",
    "coi-statement",
    "supplementary-material",
}


def context_url_for(lease_id: str) -> str:
    return f"/api/assignments/{lease_id}/context"


def empty_context(lease_id: str) -> dict:
    """Same keys for every lease, including hidden tests with no paper context."""
    return {"lease_id": lease_id, "siblings": [], "excerpts": [], "item": None}


def identity_needles(
    paper: Paper | None,
    corpus: CorpusPaper | None = None,
    affiliations: list[str] | None = None,
) -> list[str]:
    """Known identifiers and names to strip from returned text."""
    needles: list[str] = []
    if paper is not None:
        for value in (paper.title, paper.doi, paper.pmcid, paper.openalex_id):
            if value and str(value).strip():
                needles.append(str(value).strip())
        for author in paper.authors or []:
            if isinstance(author, dict):
                name = str(author.get("name") or "").strip()
                for key in ("affiliation", "affiliations", "institution"):
                    raw = author.get(key)
                    if isinstance(raw, list):
                        affiliations = list(affiliations or []) + [str(item) for item in raw]
                    elif raw:
                        affiliations = list(affiliations or []) + [str(raw)]
            else:
                name = str(author).strip()
            if not name:
                continue
            needles.append(name)
            parts = [part for part in re.split(r"[\s,]+", name) if part]
            if parts:
                surname = parts[-1].strip(".")
                if len(surname) >= 2 and not _YEAR_OR_NUMBER.match(surname):
                    needles.append(surname)
    if corpus is not None:
        for value in (corpus.title, corpus.doi, corpus.pmcid, corpus.pmid, corpus.journal, corpus.source_url):
            if value and str(value).strip():
                needles.append(str(value).strip())
    for affiliation in affiliations or []:
        text = norm_ws(str(affiliation))
        if len(text) < 6 or _YEAR_OR_NUMBER.match(text):
            continue
        needles.append(text)
    # Longest first so a full title is removed before a surname inside it.
    unique: list[str] = []
    seen: set[str] = set()
    for needle in sorted(needles, key=len, reverse=True):
        key = needle.casefold()
        if key in seen:
            continue
        seen.add(key)
        unique.append(needle)
    return unique


def scrub_text(text: str, needles: list[str] | None = None) -> str:
    """Redact identifiers, contact details, grants, and known paper identity."""
    cleaned = text or ""
    cleaned = _URL.sub(REDACTED, cleaned)
    cleaned = _EMAIL.sub(REDACTED, cleaned)
    cleaned = _DOI.sub(REDACTED, cleaned)
    cleaned = _PMC.sub(REDACTED, cleaned)
    cleaned = _PMID.sub(REDACTED, cleaned)
    cleaned = _GRANT.sub(REDACTED, cleaned)
    cleaned = _NIH_GRANT.sub(REDACTED, cleaned)
    for needle in needles or []:
        cleaned = _redact_needle(cleaned, needle)
    return norm_ws(cleaned) if "\n" not in (text or "") else _norm_keep_lines(cleaned)


def _norm_keep_lines(text: str) -> str:
    lines = [norm_ws(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _redact_needle(text: str, needle: str) -> str:
    value = (needle or "").strip()
    if len(value) < 2:
        return text
    if " " in value or len(value) >= 12 or any(ch in value for ch in "/:."):
        pattern = re.compile(re.escape(value), re.I)
    else:
        pattern = re.compile(rf"\b{re.escape(value)}\b", re.I)
    return pattern.sub(REDACTED, text)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    clipped = text[:limit].rsplit(" ", 1)[0].rstrip()
    return clipped or text[:limit]


def _snapshot_keys(paper: Paper) -> list[str]:
    keys: list[str] = []
    stored = (paper.storage_key or "").strip()
    if stored.startswith("snapshots/"):
        keys.append(stored)
    marker = "/snapshots/"
    if marker in stored:
        keys.append("snapshots/" + stored.split(marker, 1)[1])
    digest = (paper.content_hash or "").removeprefix("sha256:")
    if paper.id and digest:
        keys.append(f"snapshots/{paper.id}/{digest}.xml")
    # Preserve order, drop duplicates.
    ordered: list[str] = []
    seen: set[str] = set()
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            ordered.append(key)
    return ordered


def snapshot_bytes(storage: Storage | None, paper: Paper | None) -> bytes:
    if storage is None or paper is None or paper.source == "calibration":
        return b""
    for key in _snapshot_keys(paper):
        try:
            raw = storage.get_bytes(key)
        except Exception:
            continue
        if raw:
            return raw
    return b""


def _element_prose(element: ET.Element) -> str:
    skip = {"caption", "table-wrap", "table", "fig", "label", "graphic", "inline-graphic", "ref-list", "ack"}
    if local(element.tag) in skip:
        return ""
    parts: list[str] = []
    if element.text and element.text.strip():
        parts.append(element.text.strip())
    for child in list(element):
        if local(child.tag) not in skip:
            nested = _element_prose(child)
            if nested:
                parts.append(nested)
        if child.tail and child.tail.strip():
            parts.append(child.tail.strip())
    return norm_ws(" ".join(parts))


def _xml_root(raw: bytes) -> ET.Element | None:
    """Parse a stored snapshot as UTF-8 even when the declaration says Latin-1."""
    payload = decode_xml_bytes(raw)
    try:
        return ET.fromstring(payload)
    except ET.ParseError:
        return None


def affiliations_from_xml(raw: bytes) -> list[str]:
    """Author affiliation strings stored in a JATS snapshot."""
    head = raw[:4000].lstrip().lower()
    if not (head.startswith(b"<") or b"<article" in head or b"<aff" in head):
        return []
    root = _xml_root(raw)
    if root is None:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for element in root.iter():
        tag = local(element.tag)
        if tag not in {"aff", "aff-alternatives", "institution"}:
            continue
        text = repair_text(_element_prose(element) or norm_ws("".join(element.itertext())))
        if len(text) < 6 or _YEAR_OR_NUMBER.match(text):
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(text)
    return found


def methods_excerpts_from_xml(raw: bytes) -> list[dict]:
    """Methods and statistical-analysis prose from a stored JATS snapshot."""
    head = raw[:4000].lstrip().lower()
    if not (head.startswith(b"<") or b"<article" in head or b"<sec" in head):
        return []
    root = _xml_root(raw)
    if root is None:
        return []
    excerpts: list[dict] = []
    seen: set[str] = set()
    for element in root.iter():
        if local(element.tag) not in {"sec", "section"}:
            continue
        sec_type = str(element.attrib.get("sec-type") or "").casefold()
        if sec_type in _SKIP_SEC_TYPES:
            continue
        title = ""
        chunks: list[str] = []
        for child in list(element):
            if local(child.tag) == "title" and not title:
                title = repair_text(_element_prose(child))
                continue
            if local(child.tag) in {"p", "sec", "section"}:
                piece = repair_text(_element_prose(child))
                if piece:
                    chunks.append(piece)
        heading = title or sec_type.replace("-", " ")
        if not heading or _SKIP_HEADING.search(heading):
            continue
        if not (_METHODS_HEADING.search(heading) or sec_type in {"methods", "materials|methods", "materials-and-methods"}):
            continue
        body = repair_text(norm_ws(" ".join(chunks)))
        if len(body) < 20:
            continue
        key = body.casefold()
        if key in seen:
            continue
        seen.add(key)
        excerpts.append({"heading": heading, "text": body})
        if len(excerpts) >= MAX_EXCERPTS:
            break
    return excerpts


def _corpus_for_paper(session: Session, paper: Paper) -> CorpusPaper | None:
    return session.scalar(select(CorpusPaper).where(CorpusPaper.paper_id == paper.id))


def _sibling_rows(session: Session, item: Item) -> list[Item]:
    rows = list(
        session.scalars(
            select(Item)
            .where(
                Item.paper_id == item.paper_id,
                Item.id != item.id,
                Item.is_hidden_test.is_(False),
                Item.retired_at.is_(None),
                Item.kind.in_(SIBLING_KINDS),
            )
            .order_by(Item.position, Item.id)
        )
    )
    rank = {kind: index for index, kind in enumerate(SIBLING_KINDS)}
    rows.sort(key=lambda row: (rank.get(row.kind, 99), row.position, row.id))
    return rows


def _displayed_text(item: Item) -> str:
    from publicpapers.service import _displayed_item_text

    return _displayed_item_text(item)


def paper_context_for_lease(
    session: Session,
    storage: Storage | None,
    lease_id: str,
    item: Item,
    paper: Paper | None,
) -> dict:
    """Build the scrubbed context payload. Hidden tests get the empty shape."""
    payload = empty_context(lease_id)
    payload["item"] = {
        "id": item.id,
        "kind": item.kind,
        "text": _displayed_text(item),
    }
    if item.is_hidden_test or paper is None or paper.source == "calibration" or not paper.public:
        return payload

    corpus = _corpus_for_paper(session, paper)
    raw = snapshot_bytes(storage, paper)
    needles = identity_needles(paper, corpus, affiliations_from_xml(raw) if raw else None)
    total = 0

    siblings: list[dict] = []
    for sibling in _sibling_rows(session, item):
        text = scrub_text(_displayed_text(sibling), needles)
        if not text:
            continue
        text = _clip(text, MAX_SIBLING_CHARS)
        if total + len(text) > MAX_TOTAL_CHARS:
            break
        siblings.append({"kind": sibling.kind, "text": text})
        total += len(text)
        if len(siblings) >= MAX_SIBLINGS:
            break

    excerpts: list[dict] = []
    if raw:
        for excerpt in methods_excerpts_from_xml(raw):
            heading = repair_text(scrub_text(excerpt["heading"], needles))
            text = repair_text(scrub_text(excerpt["text"], needles))
            if not text:
                continue
            text = _clip(text, MAX_EXCERPT_CHARS)
            if total + len(text) > MAX_TOTAL_CHARS:
                break
            excerpts.append({"heading": heading or "Methods", "text": text})
            total += len(text)
            if len(excerpts) >= MAX_EXCERPTS:
                break

    payload["siblings"] = siblings
    payload["excerpts"] = excerpts
    return payload
