"""Publisher notices for the paper itself.

Crossref, Europe PMC, and PubMed are read-only. A timeout stores nothing
and does not raise. Notices are descriptions of the publisher record.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from publicpapers.checks.references import norm_doi
from publicpapers.models import Paper, PaperNotice

logger = logging.getLogger(__name__)

_TIMEOUT = 8.0
_CROSSREF = "https://api.crossref.org/works/{doi}"
_EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_PUBMED_SEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
_PUBMED_SUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"

_RELATION = {
    "is-retracted-by": "retraction",
    "has-retraction": "retraction",
    "retraction": "retraction",
    "is-corrected-by": "correction",
    "has-correction": "correction",
    "correction": "correction",
    "is-erratum-by": "erratum",
    "has-erratum": "erratum",
    "erratum": "erratum",
    "has-expression-of-concern": "expression_of_concern",
    "is-expression-of-concern": "expression_of_concern",
    "expression-of-concern": "expression_of_concern",
}
_ORDER = {"retraction": 0, "expression_of_concern": 1, "erratum": 2, "correction": 3}
_LABEL = {
    "retraction": "publisher_retraction",
    "expression_of_concern": "publisher_expression_of_concern",
    "erratum": "publisher_correction",
    "correction": "publisher_correction",
}


def _notice(kind: str, source: str, summary: str, notice_doi: str = "") -> dict:
    return {
        "kind": kind,
        "source": source,
        "summary": summary,
        "notice_doi": norm_doi(notice_doi) if notice_doi else "",
    }


def _doi_of(value: object) -> str:
    if isinstance(value, dict):
        raw = value.get("id") or value.get("DOI") or value.get("doi") or ""
        return norm_doi(str(raw))
    return norm_doi(str(value or ""))


def parse_crossref_notices(message: dict) -> list[dict]:
    found: list[dict] = []
    for update in message.get("update-to") or []:
        if not isinstance(update, dict):
            continue
        kind = _update_kind(str(update.get("type") or update.get("label") or ""))
        if kind is None:
            continue
        doi = _doi_of(update.get("DOI") or "")
        found.append(_notice(kind, "crossref", _summary(kind, "Crossref", doi), doi))
    relation = message.get("relation") or {}
    if isinstance(relation, dict):
        for key, rows in relation.items():
            kind = _RELATION.get(str(key).casefold())
            if kind is None or not isinstance(rows, list):
                continue
            for row in rows:
                doi = _doi_of(row)
                found.append(_notice(kind, "crossref", _summary(kind, "Crossref", doi), doi))
    for title in message.get("title") or []:
        folded = str(title).casefold().strip()
        if folded.startswith("retracted:") or folded.startswith("retracted "):
            found.append(_notice("retraction", "crossref", _summary("retraction", "Crossref", "")))
            break
    return _unique(found)


def _update_kind(raw: str) -> str | None:
    folded = raw.casefold().replace("_", " ").replace("-", " ")
    if "retract" in folded:
        return "retraction"
    if "concern" in folded:
        return "expression_of_concern"
    if "errat" in folded:
        return "erratum"
    if "correct" in folded:
        return "correction"
    return None


def parse_europepmc_notices(record: dict) -> list[dict]:
    found: list[dict] = []
    if str(record.get("isRetracted") or "").upper() == "Y":
        found.append(_notice("retraction", "europepmc", _summary("retraction", "Europe PMC", "")))
    comments = record.get("commentCorrectionList") or {}
    rows = comments.get("commentCorrection") if isinstance(comments, dict) else None
    if isinstance(rows, dict):
        rows = [rows]
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            kind = _comment_kind(str(row.get("type") or ""))
            if kind is None:
                continue
            doi = _doi_of(row.get("doi") or row.get("id") or "")
            found.append(_notice(kind, "europepmc", _summary(kind, "Europe PMC", doi), doi))
    return _unique(found)


def _comment_kind(raw: str) -> str | None:
    folded = raw.casefold()
    if "retract" in folded:
        return "retraction"
    if "concern" in folded:
        return "expression_of_concern"
    if "errat" in folded:
        return "erratum"
    if "correct" in folded:
        return "correction"
    return None


def parse_pubmed_notices(summary: dict) -> list[dict]:
    types = [str(item).casefold() for item in summary.get("pubtype") or []]
    found: list[dict] = []
    if any(item == "retracted publication" for item in types):
        found.append(_notice("retraction", "pubmed", _summary("retraction", "PubMed", "")))
    if any("expression of concern" in item for item in types):
        found.append(
            _notice("expression_of_concern", "pubmed", _summary("expression_of_concern", "PubMed", ""))
        )
    return found


def _summary(kind: str, source: str, notice_doi: str) -> str:
    noun = {
        "retraction": "a retraction",
        "expression_of_concern": "an expression of concern",
        "erratum": "an erratum",
        "correction": "a correction",
    }[kind]
    tail = f" ({notice_doi})" if notice_doi else ""
    return f"{source} records {noun} for this paper{tail}."


def _unique(rows: list[dict]) -> list[dict]:
    seen: set[tuple[str, str, str]] = set()
    out: list[dict] = []
    for row in rows:
        key = (row["kind"], row["source"], row.get("notice_doi") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    out.sort(key=lambda row: (_ORDER.get(row["kind"], 9), row["source"], row.get("notice_doi") or ""))
    return out


def lookup_notices(doi: str, client: httpx.Client | None = None) -> dict:
    """Look up publisher notices. Never raises.

    ``ok`` is true when at least one source answered, including an empty record.
    """
    needle = norm_doi(doi)
    if not needle:
        return {"ok": False, "notices": []}
    owns = client is None
    http = client or httpx.Client(timeout=_TIMEOUT)
    notices: list[dict] = []
    answered = False
    try:
        answered |= _crossref(http, needle, notices)
        pmid, epmc_ok = _europepmc(http, needle, notices)
        answered |= epmc_ok
        if not pmid:
            pmid, search_ok = _pubmed_id(http, needle)
            answered |= search_ok
        if pmid:
            answered |= _pubmed(http, pmid, notices)
    except Exception:
        logger.warning("notice lookup failed")
        return {"ok": False, "notices": []}
    finally:
        if owns:
            http.close()
    return {"ok": answered, "notices": _unique(notices)}


def _get(http: httpx.Client, url: str, params: dict | None = None) -> httpx.Response | None:
    try:
        response = http.get(
            url,
            params=params,
            headers={"User-Agent": "PublicPaper/0.1 (mailto:contact@publicpaper.org)", "Accept": "application/json"},
            timeout=_TIMEOUT,
        )
    except httpx.HTTPError:
        return None
    if response.status_code >= 500:
        return None
    return response


def _json(response: httpx.Response | None) -> dict | None:
    if response is None or response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _crossref(http: httpx.Client, doi: str, notices: list[dict]) -> bool:
    response = _get(http, _CROSSREF.format(doi=quote(doi, safe="")))
    if response is None:
        return False
    if response.status_code == 404:
        return True
    payload = _json(response)
    if payload is None:
        return False
    message = payload.get("message")
    if isinstance(message, dict):
        notices.extend(parse_crossref_notices(message))
    return True


def _europepmc(http: httpx.Client, doi: str, notices: list[dict]) -> tuple[str, bool]:
    response = _get(
        http,
        _EUROPEPMC,
        {"query": f"DOI:{doi}", "format": "json", "resultType": "core", "pageSize": "1"},
    )
    payload = _json(response)
    if payload is None:
        return "", False
    results = ((payload.get("resultList") or {}).get("result") or []) if isinstance(payload.get("resultList"), dict) else []
    if not results or not isinstance(results[0], dict):
        return "", True
    record = results[0]
    notices.extend(parse_europepmc_notices(record))
    return str(record.get("pmid") or "").strip(), True


def _pubmed_id(http: httpx.Client, doi: str) -> tuple[str, bool]:
    payload = _json(
        _get(http, _PUBMED_SEARCH, {"db": "pubmed", "term": f"{doi}[doi]", "retmode": "json"})
    )
    if payload is None:
        return "", False
    ids = ((payload.get("esearchresult") or {}).get("idlist") or []) if isinstance(payload.get("esearchresult"), dict) else []
    if ids and isinstance(ids[0], str):
        return ids[0], True
    return "", True


def _pubmed(http: httpx.Client, pmid: str, notices: list[dict]) -> bool:
    payload = _json(_get(http, _PUBMED_SUMMARY, {"db": "pubmed", "id": pmid, "retmode": "json"}))
    if payload is None:
        return False
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    summary = result.get(pmid) if isinstance(result.get(pmid), dict) else {}
    notices.extend(parse_pubmed_notices(summary))
    return True


def notice_result(doi: str | None, found: dict | None) -> tuple[str, dict]:
    from publicpapers.labels import CONSISTENT, NOT_APPLICABLE

    if not doi:
        return NOT_APPLICABLE, {
            "check": "editorial_notice",
            "reason": "no_doi",
            "summary": "This paper has no DOI to look up.",
        }
    if not found or not found.get("ok"):
        return NOT_APPLICABLE, {
            "check": "editorial_notice",
            "reason": "notice_unavailable",
            "summary": "The public publisher records did not answer.",
        }
    notices = list(found.get("notices") or [])
    if not notices:
        return CONSISTENT, {
            "check": "editorial_notice",
            "consistent": True,
            "lookup": "ok",
            "notices": [],
            "summary": "No publisher correction, erratum, expression of concern, or retraction was found.",
        }
    kind = min(notices, key=lambda row: _ORDER.get(row["kind"], 9))["kind"]
    label = _LABEL[kind]
    return label, {
        "check": "editorial_notice",
        "consistent": False,
        "lookup": "ok",
        "notices": [_public_notice(row) for row in notices],
        "summary": " ".join(row["summary"] for row in notices),
    }


def notice_outcome(doi: str | None, client: httpx.Client | None = None) -> tuple[str, dict]:
    if not doi:
        return notice_result(None, None)
    try:
        found = lookup_notices(doi, client)
    except Exception:
        logger.warning("notice lookup failed")
        found = {"ok": False, "notices": []}
    return notice_result(doi, found)


def _public_notice(row: dict) -> dict:
    public = {"kind": row["kind"], "source": row["source"], "summary": row["summary"]}
    if row.get("notice_doi"):
        public["notice_doi"] = row["notice_doi"]
    return public


def stored_notices(session: Session, paper_id: str) -> list[dict]:
    rows = session.scalars(
        select(PaperNotice).where(PaperNotice.paper_id == paper_id).order_by(PaperNotice.kind, PaperNotice.source)
    ).all()
    return [_public_notice(
        {"kind": row.kind, "source": row.source, "summary": row.summary, "notice_doi": row.notice_doi or ""}
    ) for row in rows]


def replace_paper_notices(session: Session, paper: Paper, notices: list[dict]) -> None:
    """Replace the stored notices after a lookup that answered."""
    session.execute(delete(PaperNotice).where(PaperNotice.paper_id == paper.id))
    session.flush()
    for row in _unique(notices):
        session.add(
            PaperNotice(
                id=_new_id(),
                paper_id=paper.id,
                kind=row["kind"],
                source=row["source"],
                notice_doi=row.get("notice_doi") or "",
                summary=row["summary"],
                detected_at=datetime.now(timezone.utc),
            )
        )
    paper.notices_checked_at = datetime.now(timezone.utc)
    paper.retracted = any(row["kind"] == "retraction" for row in notices)
    session.flush()


def ensure_paper_notices(session: Session, paper: Paper | None, client: httpx.Client | None) -> None:
    """Fill notices once. A failed lookup leaves the paper unchecked so a later request can retry."""
    if paper is None or not paper.doi or paper.notices_checked_at is not None:
        return
    found = lookup_notices(paper.doi, client)
    if not found.get("ok"):
        return
    replace_paper_notices(session, paper, list(found.get("notices") or []))


def _new_id() -> str:
    return str(uuid.uuid4())
