"""Fetch open full text. Callers pass identifiers. This module never accepts a file."""

from __future__ import annotations

import re

import httpx

from publicpapers.checks.references import norm_doi

PMCID_RE = re.compile(r"^PMC(\d+)$", re.I)
DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$", re.I)
_ALLOWED_HOSTS = {
    "www.ebi.ac.uk",
    "ebi.ac.uk",
    "www.ncbi.nlm.nih.gov",
    "ncbi.nlm.nih.gov",
    "api.crossref.org",
    "api.openalex.org",
}
_MAX_BYTES = 20_000_000
# Per-request cap for Europe PMC and OpenAlex. The web idle-in-transaction
# limit is 60s, so each call stays well under that even if two run in series.
INTAKE_HTTP_TIMEOUT = 20.0


class NotOpenAccess(Exception):
    pass


class UpstreamError(Exception):
    pass


class DocumentTooLarge(Exception):
    pass


def normalize_pmcid(value: str) -> str:
    text = value.strip().upper()
    if text.isdigit():
        text = "PMC" + text
    if not PMCID_RE.match(text):
        raise ValueError("bad_pmcid")
    return text


def user_agent(contact: str) -> str:
    return f"PublicPaper/0.1 (mailto:{contact})"


def _get(client: httpx.Client, url: str, *, contact: str, params: dict | None = None) -> httpx.Response:
    host = httpx.URL(url).host or ""
    if host not in _ALLOWED_HOSTS:
        raise UpstreamError(f"host_not_allowed:{host}")
    try:
        response = client.get(
            url,
            params=params,
            headers={"User-Agent": user_agent(contact), "Accept": "application/xml, application/json"},
            follow_redirects=True,
            timeout=INTAKE_HTTP_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        from publicpapers.corpus.metadata import openalex_request_hides_key

        if host == "api.openalex.org" and openalex_request_hides_key(exc):
            raise UpstreamError("fetch_failed") from None
        raise UpstreamError("fetch_failed") from exc
    if (response.url.host or "") not in _ALLOWED_HOSTS:
        raise UpstreamError("host_not_allowed")
    if len(response.content) > _MAX_BYTES:
        raise DocumentTooLarge()
    return response


def fetch_pmc_xml(client: httpx.Client, pmcid: str, *, contact: str) -> bytes:
    pmcid = normalize_pmcid(pmcid)
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
    response = _get(client, url, contact=contact)
    if response.status_code != 200:
        raise NotOpenAccess()
    # Keep the raw body. application/xml often omits charset, and the bytes
    # are UTF-8. Decoding with a default Latin-1 charset corrupts CJK titles.
    body = response.content
    head = body[:4000].lower()
    if b"<article" not in head and b":article" not in head:
        raise NotOpenAccess()
    return body


def pmcid_for_doi(client: httpx.Client, doi: str, *, contact: str) -> str:
    doi = norm_doi(doi)
    if not DOI_RE.match(doi):
        raise ValueError("bad_doi")
    response = _get(
        client,
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        contact=contact,
        params={"query": f"DOI:{doi}", "format": "json", "resultType": "core", "pageSize": "1"},
    )
    if response.status_code != 200:
        raise UpstreamError("europepmc_search_failed")
    results = (response.json().get("resultList") or {}).get("result") or []
    if not results:
        raise NotOpenAccess()
    result = results[0]
    if str(result.get("isOpenAccess") or "").upper() != "Y" or not result.get("pmcid"):
        raise NotOpenAccess()
    return normalize_pmcid(str(result["pmcid"]))


def openalex_work(client: httpx.Client, doi: str, *, contact: str) -> dict | None:
    doi = norm_doi(doi)
    if not doi:
        return None
    from publicpapers.corpus.metadata import openalex_credentials

    _mailto, api_key = openalex_credentials(contact)
    params = {"api_key": api_key} if api_key else None
    response = _get(
        client,
        f"https://api.openalex.org/works/https://doi.org/{doi}",
        contact=contact,
        params=params,
    )
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise UpstreamError("openalex_failed")
    payload = response.json()
    return payload if isinstance(payload, dict) else None


def search_oa_pmcids(client: httpx.Client, *, limit: int, contact: str) -> list[str]:
    page_size = min(max(limit * 2, limit), 100)
    response = _get(
        client,
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        contact=contact,
        params={
            "query": "OPEN_ACCESS:y HAS_FT:y SRC:PMC",
            "format": "json",
            "resultType": "lite",
            "pageSize": str(page_size),
            "sort": "CITED desc",
        },
    )
    if response.status_code != 200:
        raise UpstreamError("europepmc_search_failed")
    results = (response.json().get("resultList") or {}).get("result") or []
    pmcids: list[str] = []
    for result in results:
        raw = result.get("pmcid")
        if not raw:
            continue
        try:
            pmcids.append(normalize_pmcid(str(raw)))
        except ValueError:
            continue
    return pmcids


def pmcid_from_allowed_url(url: str) -> str:
    parsed = httpx.URL(url)
    if parsed.scheme != "https" or (parsed.host or "") not in _ALLOWED_HOSTS:
        raise ValueError("url_not_allowed")
    match = re.search(r"PMC\d+", url, re.I)
    if not match:
        raise ValueError("url_has_no_pmcid")
    return normalize_pmcid(match.group(0))
