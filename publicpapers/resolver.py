"""Resolve a citation to one bibliographic record. Network failures are not 'unresolved'."""

from __future__ import annotations

import csv
import logging
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from publicpapers.checks.references import (
    ResolvedWork,
    authors_match,
    best_title_match,
    norm_doi,
    norm_title,
    work_from_crossref,
    work_from_openalex,
)
from publicpapers.corpus.metadata import (
    openalex_credentials,
    openalex_request_hides_key,
    scrub_openalex_secret,
)


def _looks_like_review(printed: str, work: ResolvedWork) -> bool:
    title = work.title or ""
    folded = title.casefold()
    if "review" in folded:
        return True
    printed_n = norm_title(printed)
    shown = norm_title(title)
    return bool(printed_n) and printed_n in shown and len(shown) > len(printed_n) + 12


def _candidate_rank(
    title: str,
    authors: list[str],
    year: int | None,
    work: ResolvedWork,
) -> tuple | None:
    """Rank a title hit. Author agreement beats a bare title match."""
    if not work.found:
        return None
    _matched, score = best_title_match(title, work)
    if score < 0.82:
        return None
    overlap = 0
    if authors and work.authors:
        _ok, _jaccard, overlap, _printed = authors_match(authors, work.authors, et_al=False)
    known = list(work.years) or ([work.year] if work.year is not None else [])
    year_ok = year is None or not known or int(year) in known
    review = _looks_like_review(title, work)
    return (overlap, int(year_ok), int(not review), score)
from publicpapers.intake.fetch import UpstreamError, user_agent

logger = logging.getLogger("publicpapers")

# Crossref and OpenAlex answer a short burst with 429, and a reused connection
# can be closed by the far side. Both usually clear within a second, so one
# lookup retries a couple of times before the submission is refused.
_RETRY_DELAYS = (0.4, 1.2)
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER = 2.0



def _retry_delay(response: httpx.Response, default: float) -> float:
    """Wait the server's Retry-After when it is short, otherwise the default."""
    raw = response.headers.get("retry-after", "").strip()
    try:
        asked = float(raw)
    except ValueError:
        return default
    if asked <= 0:
        return default
    return min(asked, _MAX_RETRY_AFTER)


class WorkResolver:
    def resolve(self, extraction: dict, citation: str | None = None) -> ResolvedWork:
        raise NotImplementedError


class CrossrefResolver(WorkResolver):
    def __init__(
        self,
        contact: str,
        retraction_dois: set[str] | None = None,
        client: httpx.Client | None = None,
        check_cache=None,
    ):
        self.contact = contact
        self.retraction_dois = {norm_doi(doi) for doi in (retraction_dois or set())}
        self.client = client or httpx.Client(timeout=20.0)
        self._cache: dict[str, ResolvedWork] = {}
        self.check_cache = check_cache

    def resolve(self, extraction: dict, citation: str | None = None) -> ResolvedWork:
        if citation and citation.strip():
            checked = self._from_reference_check(extraction, citation)
            if checked is not None:
                return checked
        return self._resolve_legacy(extraction, citation)

    def check_references(self, references: list[str]) -> list[dict | None]:
        """Prefetch checker results for one paper, in lists of at most 100."""
        from publicpapers.reference_check import ReferenceChecker

        checker = ReferenceChecker(
            self.contact,
            self.client,
            cache=self.check_cache,
            retraction_dois=self.retraction_dois,
        )
        return checker.check_references(references)

    def _from_reference_check(self, extraction: dict, citation: str | None) -> ResolvedWork | None:
        """Use OpenAlex /references/check when a printed reference is available.

        ``not_found`` falls through to the existing lookup. It is not a mismatch.
        A DOI that belongs to a different paper, and a retracted work, are kept.
        """
        from publicpapers.reference_check import (
            ReferenceChecker,
            doi_identifier_mismatch,
            prepare_reference_text,
            work_from_check_result,
        )

        text = prepare_reference_text(citation, extraction)
        if not text:
            return None
        checker = ReferenceChecker(
            self.contact,
            self.client,
            cache=self.check_cache,
            retraction_dois=self.retraction_dois,
        )
        try:
            result = checker.check_one(text)
        except UpstreamError:
            logger.info("upstream_fallback reference_check_to_legacy")
            return None
        if not isinstance(result, dict):
            return None
        status = str(result.get("status") or "")
        mismatch = doi_identifier_mismatch(result)
        if status == "found":
            work = work_from_check_result(result, self.retraction_dois)
            if work is None:
                return None
            doi = work.doi or norm_doi(extraction.get("doi") if isinstance(extraction.get("doi"), str) else "")
            if doi:
                try:
                    full = self._by_doi(doi)
                except UpstreamError:
                    full = None
                if full is not None and full.found:
                    full.retracted = bool(full.retracted or work.retracted)
                    full.identifier_mismatch = mismatch
                    return full
            work.identifier_mismatch = mismatch
            return work
        if mismatch:
            work = work_from_check_result(result, self.retraction_dois) or ResolvedWork(found=False)
            work.identifier_mismatch = True
            if not work.found:
                # Keep the mismatch even when the citation text itself was not found.
                work.found = True
                ident_work = None
                for item in result.get("identifiers") or []:
                    if isinstance(item, dict) and str(item.get("status") or "") == "mismatch":
                        ident_work = item.get("work") if isinstance(item.get("work"), dict) else None
                        break
                if ident_work:
                    parsed = work_from_check_result({"work": ident_work, "identifiers": []}, self.retraction_dois)
                    if parsed is not None:
                        parsed.identifier_mismatch = True
                        return parsed
            return work
        # not_found, uncertain, and error stay unresolved here so the existing
        # Crossref / OpenAlex / Europe PMC lookup can still find the record.
        return None

    def _resolve_legacy(self, extraction: dict, citation: str | None = None) -> ResolvedWork:
        doi = norm_doi(extraction.get("doi") if isinstance(extraction.get("doi"), str) else "")
        if doi:
            cached = self._cache.get(doi)
            if cached is not None:
                return cached
            work = self._by_doi(doi)
            self._cache[doi] = work
            return work
        title = extraction.get("title") if isinstance(extraction.get("title"), str) else ""
        if title.strip() or (citation and citation.strip()):
            return self._search_without_doi(extraction, title.strip(), citation)
        return ResolvedWork(found=False)

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": user_agent(self.contact), "Accept": "application/json"}

    def _openalex_params(self, params: dict | None) -> dict | None:
        """Attach the OpenAlex API key when it is configured. Mailto stays as today."""
        merged = dict(params or {})
        _mailto, api_key = openalex_credentials(self.contact)
        if api_key:
            merged["api_key"] = api_key
        return merged or None

    def _raise_upstream(self, code: str, exc: BaseException | None = None) -> None:
        if exc is not None and openalex_request_hides_key(exc):
            raise UpstreamError(code) from None
        if exc is not None:
            raise UpstreamError(code) from exc
        raise UpstreamError(code)

    def _get_with_retry(
        self, url: str, code: str, *, follow_redirects: bool = False, **kwargs
    ) -> httpx.Response:
        """GET, retrying a 429, a 5xx, or a network error a couple of times.

        A timeout is not retried: the caller has already waited the full
        client timeout, and waiting again would hold the request open.
        """
        host = httpx.URL(url).host or ""
        if host == "api.openalex.org":
            merged = self._openalex_params(kwargs.get("params"))
            if merged is None:
                kwargs.pop("params", None)
            else:
                kwargs["params"] = merged
        attempts = len(_RETRY_DELAYS) + 1
        for attempt in range(attempts):
            delay = _RETRY_DELAYS[attempt] if attempt < len(_RETRY_DELAYS) else None
            try:
                response = self.client.get(
                    url, headers=self._headers(), follow_redirects=follow_redirects, **kwargs
                )
            except httpx.TimeoutException as exc:
                logger.warning("upstream_error source=%s reason=timeout", code)
                self._raise_upstream(code, exc)
            except httpx.HTTPError as exc:
                if delay is None:
                    logger.warning(
                        "upstream_error source=%s reason=%s attempts=%s",
                        code,
                        scrub_openalex_secret(type(exc).__name__),
                        attempts,
                    )
                    self._raise_upstream(code, exc)
                time.sleep(delay)
                continue
            if response.status_code in _RETRY_STATUSES and delay is not None:
                time.sleep(_retry_delay(response, delay))
                continue
            if response.status_code in _RETRY_STATUSES:
                logger.warning("upstream_error source=%s status=%s attempts=%s", code, response.status_code, attempts)
            return response
        raise UpstreamError(code)

    def _by_doi(self, doi: str) -> ResolvedWork:
        url = f"https://api.crossref.org/works/{quote(doi, safe='')}"
        crossref_error: UpstreamError | None = None
        response = None
        try:
            response = self._get_with_retry(url, "crossref_failed")
        except UpstreamError as exc:
            crossref_error = exc
        if response is not None and response.status_code == 404:
            return self._openalex(doi) or ResolvedWork(found=False, doi=doi)
        if response is not None and response.status_code == 200:
            message = self._json_object(response, "crossref_failed").get("message") or {}
            if not isinstance(message, dict):
                raise UpstreamError("crossref_failed")
            return work_from_crossref(message, self.retraction_dois)
        # Crossref did not answer, even after retries. OpenAlex often has the
        # same DOI. Use it only when it finds the record: a miss there does not
        # show the DOI is unknown, so that case stays an outage.
        try:
            found = self._openalex(doi)
        except UpstreamError:
            found = None
        if found is not None:
            logger.info("upstream_fallback crossref_to_openalex")
            return found
        if crossref_error is not None:
            raise crossref_error
        raise UpstreamError("crossref_failed")

    def _openalex(self, doi: str) -> ResolvedWork | None:
        url = f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='/')}"
        response = self._get_with_retry(url, "openalex_failed")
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

    def _search_without_doi(self, extraction: dict, title: str, citation: str | None = None) -> ResolvedWork:
        """Match a citation that has no DOI on title.

        The query is the title, not the title plus every author. A source that
        has no record, or that rejects the query, is a miss. A timeout or a
        5xx is an outage for that source only. The search is an outage when
        every source fails that way. The query is the full title, or the full
        printed reference when the title was cut at 60 characters, capped at
        1000 characters.
        """
        from publicpapers.reference_check import search_query_text

        short = search_query_text(title, citation)
        if not short:
            return ResolvedWork(found=False)
        year = extraction.get("year")
        if isinstance(year, str) and year.strip().isdigit():
            year = int(year.strip())
        year_i = year if isinstance(year, int) else None
        authors = extraction.get("authors") if isinstance(extraction.get("authors"), list) else []
        printed = [name for name in authors if isinstance(name, str) and name.strip()]
        fetchers = (
            lambda: self._crossref_candidates(short, title),
            lambda: self._openalex_candidates(short, year_i),
            lambda: self._europepmc_candidates(short),
        )
        ranked: list[tuple[tuple, ResolvedWork]] = []
        failures = 0
        for fetch in fetchers:
            try:
                found = fetch()
            except UpstreamError:
                failures += 1
                continue
            for candidate in found:
                rank = _candidate_rank(title, printed, year_i, candidate)
                if rank is not None:
                    ranked.append((rank, candidate))
            # A title hit whose authors agree is enough. Keep looking when the
            # only hit is a review or shares no author with the citation.
            if any(rank[0] > 0 for rank, _work in ranked):
                break
        if not ranked:
            if failures == len(fetchers):
                raise UpstreamError("title_search_failed")
            return ResolvedWork(found=False)
        ranked.sort(key=lambda item: item[0], reverse=True)
        best_rank, best = ranked[0]
        if printed and best_rank[0] == 0:
            # No DOI, and the title hit shares no author. That is not enough
            # to say the citation's authors or year are wrong.
            return ResolvedWork(found=False)
        return best

    def _request_json(self, url: str, params: dict, code: str) -> dict | None:
        """JSON object, or None when this source has nothing to compare.

        404 and other 4xx responses are empty results. 429, 5xx, and network
        errors are outages.
        """
        response = self._get_with_retry(
            url,
            code,
            params=params,
            follow_redirects=True,
            timeout=20.0,
        )
        if response.status_code in {400, 404, 410, 414, 422}:
            return None
        if response.status_code == 429 or response.status_code >= 500:
            raise UpstreamError(code)
        if response.status_code != 200:
            raise UpstreamError(code)
        return self._json_object(response, code)

    def _crossref_candidates(self, query: str, title: str) -> list[ResolvedWork]:
        del title
        payload = self._request_json(
            "https://api.crossref.org/works",
            {"query.bibliographic": query, "rows": "5"},
            "crossref_failed",
        )
        if not payload:
            return []
        items = (payload.get("message") or {}).get("items") or []
        found: list[ResolvedWork] = []
        for item in items:
            if isinstance(item, dict):
                found.append(work_from_crossref(item, self.retraction_dois))
        return found

    def _openalex_candidates(self, title: str, year: int | None) -> list[ResolvedWork]:
        params = {"search": title, "per-page": "5"}
        if year is not None:
            params["filter"] = f"publication_year:{year}"
        payload = self._request_json("https://api.openalex.org/works", params, "openalex_failed")
        if not payload:
            return []
        found: list[ResolvedWork] = []
        for item in payload.get("results") or []:
            if isinstance(item, dict):
                found.append(work_from_openalex(item, self.retraction_dois))
        return found

    def _europepmc_candidates(self, title: str) -> list[ResolvedWork]:
        quoted = title.replace('"', " ")
        payload = self._request_json(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            {"query": f'TITLE:"{quoted}"', "format": "json", "pageSize": "5", "resultType": "lite"},
            "europepmc_search_failed",
        )
        if not payload:
            return []
        results = ((payload.get("resultList") or {}).get("result") or []) if isinstance(payload.get("resultList"), dict) else []
        found: list[ResolvedWork] = []
        for item in results:
            if isinstance(item, dict):
                found.append(_work_from_europepmc(item))
        return found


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

    def resolve(self, extraction: dict, citation: str | None = None) -> ResolvedWork:
        del extraction, citation
        if self.error is not None:
            raise self.error
        return self.work
