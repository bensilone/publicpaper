"""Resolve a citation to one bibliographic record. Network failures are not 'unresolved'."""

from __future__ import annotations

import csv
from pathlib import Path
from urllib.parse import quote

import httpx

from publicpapers.checks.references import (
    ResolvedWork,
    best_title_match,
    norm_doi,
    work_from_crossref,
    work_from_openalex,
)
from publicpapers.intake.fetch import UpstreamError, user_agent


class WorkResolver:
    def resolve(self, extraction: dict) -> ResolvedWork:
        raise NotImplementedError


class CrossrefResolver(WorkResolver):
    def __init__(self, contact: str, retraction_dois: set[str] | None = None, client: httpx.Client | None = None):
        self.contact = contact
        self.retraction_dois = {norm_doi(doi) for doi in (retraction_dois or set())}
        self.client = client or httpx.Client(timeout=20.0)
        self._cache: dict[str, ResolvedWork] = {}

    def resolve(self, extraction: dict) -> ResolvedWork:
        doi = norm_doi(extraction.get("doi") if isinstance(extraction.get("doi"), str) else "")
        if doi:
            cached = self._cache.get(doi)
            if cached is not None:
                return cached
            work = self._by_doi(doi)
            self._cache[doi] = work
            return work
        title = extraction.get("title") if isinstance(extraction.get("title"), str) else ""
        if title.strip():
            return self._search_without_doi(extraction, title.strip())
        return ResolvedWork(found=False)

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": user_agent(self.contact), "Accept": "application/json"}

    def _by_doi(self, doi: str) -> ResolvedWork:
        url = f"https://api.crossref.org/works/{quote(doi, safe='')}"
        try:
            response = self.client.get(url, headers=self._headers(), follow_redirects=False)
        except httpx.HTTPError as exc:
            raise UpstreamError("crossref_failed") from exc
        if response.status_code == 404:
            return self._openalex(doi) or ResolvedWork(found=False, doi=doi)
        if response.status_code != 200:
            raise UpstreamError("crossref_failed")
        message = self._json_object(response, "crossref_failed").get("message") or {}
        if not isinstance(message, dict):
            raise UpstreamError("crossref_failed")
        return work_from_crossref(message, self.retraction_dois)

    def _openalex(self, doi: str) -> ResolvedWork | None:
        url = f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='/')}"
        try:
            response = self.client.get(url, headers=self._headers(), follow_redirects=False)
        except httpx.HTTPError as exc:
            raise UpstreamError("openalex_failed") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise UpstreamError("openalex_failed")
        payload = self._json_object(response, "openalex_failed")
        if not payload.get("id"):
            return None
        return work_from_openalex(payload, self.retraction_dois)

    def _json_object(self, response: httpx.Response, code: str) -> dict:
        try:
            payload = response.json()
        except ValueError as exc:
            raise UpstreamError(code) from exc
        if not isinstance(payload, dict):
            raise UpstreamError(code)
        return payload

    def _search_without_doi(self, extraction: dict, title: str) -> ResolvedWork:
        """Match a citation that has no DOI on title.

        The query is the title, not the title plus every author. A source that
        has no record, or that rejects the query, is a miss. A timeout or a
        5xx is an outage for that source only. The search is an outage when
        every source fails that way.
        """
        short = " ".join(title.split())[:240]
        year = extraction.get("year")
        if isinstance(year, str) and year.strip().isdigit():
            year = int(year.strip())
        year_i = year if isinstance(year, int) else None
        fetchers = (
            lambda: self._crossref_bibliographic(short, title),
            lambda: self._openalex_search(short, year_i),
            lambda: self._europepmc_title(short),
        )
        best_score = 0.0
        best: ResolvedWork | None = None
        failures = 0
        for fetch in fetchers:
            try:
                candidate = fetch()
            except UpstreamError:
                failures += 1
                continue
            if candidate is None or not candidate.found:
                continue
            _matched, score = best_title_match(title, candidate)
            if score > best_score:
                best_score = score
                best = candidate
            if best_score >= 0.82:
                return best
        if best is not None and best_score >= 0.82:
            return best
        if failures == len(fetchers):
            raise UpstreamError("title_search_failed")
        return ResolvedWork(found=False)

    def _request_json(self, url: str, params: dict, code: str) -> dict | None:
        """JSON object, or None when this source has nothing to compare.

        404 and other 4xx responses are empty results. 429, 5xx, and network
        errors are outages.
        """
        try:
            response = self.client.get(
                url,
                params=params,
                headers=self._headers(),
                follow_redirects=True,
                timeout=20.0,
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(code) from exc
        if response.status_code in {400, 404, 410, 414, 422}:
            return None
        if response.status_code == 429 or response.status_code >= 500:
            raise UpstreamError(code)
        if response.status_code != 200:
            raise UpstreamError(code)
        return self._json_object(response, code)

    def _crossref_bibliographic(self, query: str, title: str) -> ResolvedWork | None:
        payload = self._request_json(
            "https://api.crossref.org/works",
            {"query.bibliographic": query, "rows": "5"},
            "crossref_failed",
        )
        if not payload:
            return None
        items = (payload.get("message") or {}).get("items") or []
        best: tuple[float, ResolvedWork] | None = None
        for item in items:
            if not isinstance(item, dict):
                continue
            work = work_from_crossref(item, self.retraction_dois)
            _matched, score = best_title_match(title, work)
            if best is None or score > best[0]:
                best = (score, work)
        return best[1] if best else None

    def _openalex_search(self, title: str, year: int | None) -> ResolvedWork | None:
        params = {"search": title, "per-page": "5"}
        if year is not None:
            params["filter"] = f"publication_year:{year}"
        payload = self._request_json("https://api.openalex.org/works", params, "openalex_failed")
        if not payload:
            return None
        results = payload.get("results") or []
        best: tuple[float, ResolvedWork] | None = None
        for item in results:
            if not isinstance(item, dict):
                continue
            work = work_from_openalex(item, self.retraction_dois)
            _matched, score = best_title_match(title, work)
            if best is None or score > best[0]:
                best = (score, work)
        return best[1] if best else None

    def _europepmc_title(self, title: str) -> ResolvedWork | None:
        quoted = title.replace('"', " ")
        payload = self._request_json(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            {"query": f'TITLE:"{quoted}"', "format": "json", "pageSize": "5", "resultType": "lite"},
            "europepmc_search_failed",
        )
        if not payload:
            return None
        results = ((payload.get("resultList") or {}).get("result") or []) if isinstance(payload.get("resultList"), dict) else []
        best: tuple[float, ResolvedWork] | None = None
        for item in results:
            if not isinstance(item, dict):
                continue
            work = _work_from_europepmc(item)
            _matched, score = best_title_match(title, work)
            if best is None or score > best[0]:
                best = (score, work)
        return best[1] if best else None


def _work_from_europepmc(item: dict) -> ResolvedWork:
    title = item.get("title")
    shown = title.strip() if isinstance(title, str) else ""
    raw_year = item.get("pubYear")
    year = None
    if isinstance(raw_year, int) and not isinstance(raw_year, bool):
        year = raw_year
    elif isinstance(raw_year, str) and raw_year.strip().isdigit():
        year = int(raw_year.strip())
    doi = norm_doi(item.get("doi") if isinstance(item.get("doi"), str) else "")
    return ResolvedWork(
        found=bool(shown),
        doi=doi or None,
        title=shown or None,
        authors=_europepmc_authors(str(item.get("authorString") or "")),
        year=year,
        retracted=str(item.get("isRetracted") or "").upper() == "Y",
        source="europepmc",
    )


def _europepmc_authors(raw: str) -> list[str]:
    text = " ".join(raw.split())
    if not text:
        return []
    pieces = [part.strip() for part in text.split(";") if part.strip()]
    if len(pieces) == 1 and ", " in pieces[0]:
        pieces = [part.strip() for part in pieces[0].split(", ") if part.strip()]
    return pieces


def load_retraction_dois(path: str | None) -> set[str]:
    if not path:
        return set()
    file_path = Path(path)
    if not file_path.is_file():
        return set()
    dois: set[str] = set()
    with file_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            raw = ""
            for key, value in row.items():
                if key and key.casefold().replace(" ", "") in {"originalpaperdoi", "doi"}:
                    raw = value or ""
                    break
            doi = norm_doi(raw)
            if doi:
                dois.add(doi)
    return dois


class FixedResolver(WorkResolver):
    """Test double. Returns one record, or raises UpstreamError when asked."""

    def __init__(self, work: ResolvedWork | None = None, error: Exception | None = None):
        self.work = work or ResolvedWork(found=False)
        self.error = error

    def resolve(self, extraction: dict) -> ResolvedWork:
        del extraction
        if self.error is not None:
            raise self.error
        return self.work
