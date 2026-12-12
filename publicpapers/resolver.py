"""Resolve a citation to one bibliographic record. Network failures are not 'unresolved'."""

from __future__ import annotations

import csv
from pathlib import Path
from urllib.parse import quote

import httpx

from publicpapers.checks.references import (
    ResolvedWork,
    norm_doi,
    title_similarity,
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
        """Match a citation that has no DOI on title, and on authors and year when printed."""
        authors = extraction.get("authors") if isinstance(extraction.get("authors"), list) else []
        year = extraction.get("year")
        query_parts = [title, *[str(name) for name in authors if isinstance(name, str)]]
        if isinstance(year, int):
            query_parts.append(str(year))
        query = " ".join(part for part in query_parts if part.strip())
        best_score = 0.0
        best: ResolvedWork | None = None
        for candidate in (
            self._crossref_bibliographic(query, title),
            self._openalex_search(title, year if isinstance(year, int) else None),
        ):
            if candidate is None or not candidate.found:
                continue
            score = title_similarity(title, candidate.title or "")
            if score > best_score:
                best_score = score
                best = candidate
        if best is None or best_score < 0.82:
            return ResolvedWork(found=False)
        return best

    def _crossref_bibliographic(self, query: str, title: str) -> ResolvedWork | None:
        try:
            response = self.client.get(
                "https://api.crossref.org/works",
                params={"query.bibliographic": query, "rows": "5"},
                headers=self._headers(),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise UpstreamError("crossref_failed") from exc
        if response.status_code != 200:
            raise UpstreamError("crossref_failed")
        items = (self._json_object(response, "crossref_failed").get("message") or {}).get("items") or []
        best: tuple[float, ResolvedWork] | None = None
        for item in items:
            if not isinstance(item, dict):
                continue
            work = work_from_crossref(item, self.retraction_dois)
            score = title_similarity(title, work.title or "")
            if best is None or score > best[0]:
                best = (score, work)
        return best[1] if best else None

    def _openalex_search(self, title: str, year: int | None) -> ResolvedWork | None:
        params = {"search": title, "per-page": "5"}
        if year is not None:
            params["filter"] = f"publication_year:{year}"
        try:
            response = self.client.get(
                "https://api.openalex.org/works",
                params=params,
                headers=self._headers(),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise UpstreamError("openalex_failed") from exc
        if response.status_code != 200:
            raise UpstreamError("openalex_failed")
        results = self._json_object(response, "openalex_failed").get("results") or []
        best: tuple[float, ResolvedWork] | None = None
        for item in results:
            if not isinstance(item, dict):
                continue
            work = work_from_openalex(item, self.retraction_dois)
            score = title_similarity(title, work.title or "")
            if best is None or score > best[0]:
                best = (score, work)
        return best[1] if best else None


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
