"""OpenAlex reference checker: POST /references/check, batched and cached.

Each call sends 1 to 100 printed references. Lists go out one after another.
A 429 waits for Retry-After. Results are cached by a hash of the normalized
reference text so a later run does not bill the same string again.
``not_found`` is not an inconsistency: OpenAlex does not hold every book,
report, or older paper.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session, sessionmaker

from publicpapers.checks.references import ResolvedWork, norm_doi
from publicpapers.corpus.metadata import (
    openalex_credentials,
    openalex_request_hides_key,
    scrub_openalex_secret,
)
from publicpapers.intake.fetch import UpstreamError, user_agent

logger = logging.getLogger("publicpapers")

CHECK_URL = "https://api.openalex.org/references/check"
MAX_BATCH = 100
MIN_CHARS = 3
MAX_CHARS = 1000
# Docs: a list of 100 can take a minute; set the client timeout to at least 90s.
CHECK_TIMEOUT = 90.0
_MAX_ATTEMPTS = 4
_MAX_RETRY_AFTER = 120.0
_RETRY_STATUSES = frozenset({429, 503})
_CREDIT_REASONS = frozenset({"insufficient_credits", "daily_budget"})

_LIST_LOCK = threading.Lock()


def normalize_reference_text(value: str) -> str:
    """Collapse whitespace. Leading list numbers stay; the checker docs keep them."""
    return re.sub(r"\s+", " ", (value or "").strip())


def reference_text_hash(value: str) -> str:
    return hashlib.sha256(normalize_reference_text(value).casefold().encode("utf-8")).hexdigest()


def prepare_reference_text(citation: str | None, extraction: dict | None = None) -> str:
    """Full printed reference, capped at the checker maximum.

    Prefer the stored item text. Fall back to the extracted title, authors,
    year, and DOI when the item text is missing. Never cut at 60 characters.
    """
    text = normalize_reference_text(citation or "")
    if len(text) < MIN_CHARS and isinstance(extraction, dict):
        text = normalize_reference_text(_text_from_extraction(extraction))
    if len(text) < MIN_CHARS:
        return ""
    return text[:MAX_CHARS]


def _text_from_extraction(extraction: dict) -> str:
    parts: list[str] = []
    authors = extraction.get("authors")
    if isinstance(authors, list):
        names = [name.strip() for name in authors if isinstance(name, str) and name.strip()]
        if names:
            parts.append(", ".join(names))
    title = extraction.get("title")
    if isinstance(title, str) and title.strip():
        parts.append(title.strip())
    year = extraction.get("year")
    if year not in (None, ""):
        parts.append(str(year).strip())
    doi = extraction.get("doi")
    if isinstance(doi, str) and doi.strip():
        parts.append(doi.strip())
    return ". ".join(parts)


def search_query_text(title: str, citation: str | None = None) -> str:
    """Query for a leftover OpenAlex search. Full text, at most 1000 characters.

    A 60-character title that is only the start of the printed reference is
    replaced with the full citation when that citation is available.
    """
    printed = normalize_reference_text(title)
    full = normalize_reference_text(citation or "")
    if full and (len(printed) == 60 or (printed and full.startswith(printed) and len(full) > len(printed))):
        printed = full
    elif not printed:
        printed = full
    return printed[:MAX_CHARS]


class MemoryReferenceCheckCache:
    def __init__(self):
        self._rows: dict[str, dict] = {}

    def get(self, key: str) -> dict | None:
        row = self._rows.get(key)
        return dict(row) if isinstance(row, dict) else None

    def put(self, key: str, payload: dict) -> None:
        self._rows[key] = dict(payload)


class SessionReferenceCheckCache:
    """Persist checker payloads in ``reference_check_cache``."""

    def __init__(self, session_factory: sessionmaker[Session]):
        self._session_factory = session_factory

    def get(self, key: str) -> dict | None:
        from publicpapers.models import ReferenceCheckCache

        session = self._session_factory()
        try:
            row = session.get(ReferenceCheckCache, key)
            if row is None or not isinstance(row.payload, dict):
                return None
            return dict(row.payload)
        finally:
            session.close()

    def put(self, key: str, payload: dict) -> None:
        from publicpapers.models import ReferenceCheckCache

        session = self._session_factory()
        try:
            row = session.get(ReferenceCheckCache, key)
            now = datetime.now(timezone.utc)
            if row is None:
                session.add(ReferenceCheckCache(text_hash=key, payload=dict(payload), checked_at=now))
            else:
                row.payload = dict(payload)
                row.checked_at = now
            session.commit()
        except Exception:
            session.rollback()
            logger.warning("reference_check_cache_write_failed")
        finally:
            session.close()


def doi_identifier_mismatch(result: dict) -> bool:
    for item in result.get("identifiers") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "").casefold() == "doi" and str(item.get("status") or "") == "mismatch":
            return True
    return False


def work_from_check_result(result: dict, retraction_dois: set[str] | None = None) -> ResolvedWork | None:
    work = result.get("work")
    if not isinstance(work, dict):
        return None
    retraction_dois = {norm_doi(item) for item in (retraction_dois or set())}
    doi = norm_doi(str(work.get("doi") or ""))
    authors = _authors_from_check_work(work)
    year = work.get("publication_year")
    try:
        year_i = int(year) if year is not None else None
    except (TypeError, ValueError):
        year_i = None
    title = work.get("title") or work.get("display_name")
    retracted = bool(work.get("is_retracted")) or (doi in retraction_dois if doi else False)
    return ResolvedWork(
        found=True,
        doi=doi or None,
        title=str(title).strip() if title else None,
        authors=authors,
        year=year_i,
        retracted=retracted,
        source="openalex",
        years=[year_i] if year_i is not None else [],
        kind=str(work.get("type") or ""),
        identifier_mismatch=doi_identifier_mismatch(result),
    )


def _authors_from_check_work(work: dict) -> list[str]:
    found: list[str] = []
    for item in work.get("authors") or []:
        if isinstance(item, str) and item.strip():
            found.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("display_name") or item.get("name")
            if isinstance(name, str) and name.strip():
                found.append(name.strip())
    if found:
        return found
    for authorship in work.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author") or {}
        name = author.get("display_name") if isinstance(author, dict) else None
        if name:
            found.append(str(name))
    return found


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = (response.headers.get("retry-after") or "").strip()
    try:
        asked = float(raw)
    except ValueError:
        return 1.0
    if asked <= 0:
        return 1.0
    return min(asked, _MAX_RETRY_AFTER)


def _reason(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    if isinstance(payload, dict):
        return str(payload.get("reason") or "")
    return ""


class ReferenceChecker:
    def __init__(
        self,
        contact: str,
        client: httpx.Client,
        *,
        cache: MemoryReferenceCheckCache | SessionReferenceCheckCache | None = None,
        retraction_dois: set[str] | None = None,
    ):
        self.contact = contact
        self.client = client
        self.cache = cache if cache is not None else MemoryReferenceCheckCache()
        self.retraction_dois = {norm_doi(doi) for doi in (retraction_dois or set())}
        self.sent_count = 0
        self.cached_count = 0

    def check_one(self, text: str) -> dict | None:
        results = self.check_references([text])
        return results[0] if results else None

    def check_references(self, references: list[str]) -> list[dict | None]:
        """Check references in order. Batches of 100, one list at a time."""
        prepared = [prepare_reference_text(item) for item in references]
        outcomes: list[dict | None] = [None] * len(prepared)
        pending: list[tuple[int, str, str]] = []
        for index, text in enumerate(prepared):
            if not text:
                continue
            key = reference_text_hash(text)
            cached = self.cache.get(key)
            if cached is not None:
                outcomes[index] = cached
                self.cached_count += 1
                continue
            pending.append((index, text, key))
        for start in range(0, len(pending), MAX_BATCH):
            chunk = pending[start : start + MAX_BATCH]
            fetched = self._post_batch([text for _index, text, _key in chunk])
            if fetched is None:
                continue
            for (index, _text, key), result in zip(chunk, fetched):
                if isinstance(result, dict):
                    status = str(result.get("status") or "")
                    if status and status != "error":
                        self.cache.put(key, result)
                    outcomes[index] = result
        logger.info(
            "openalex_reference_check sent=%s cached=%s",
            self.sent_count,
            self.cached_count,
        )
        return outcomes

    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": user_agent(self.contact),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        _mailto, api_key = openalex_credentials(self.contact)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _params(self) -> dict | None:
        _mailto, api_key = openalex_credentials(self.contact)
        if api_key:
            return {"api_key": api_key}
        return None

    def _post_batch(self, references: list[str]) -> list[dict] | None:
        if not references:
            return []
        with _LIST_LOCK:
            return self._post_batch_locked(references)

    def _post_batch_locked(self, references: list[str]) -> list[dict] | None:
        last_error = "openalex_failed"
        for attempt in range(_MAX_ATTEMPTS):
            try:
                response = self.client.post(
                    CHECK_URL,
                    headers=self._headers(),
                    params=self._params(),
                    json={"references": references},
                    timeout=CHECK_TIMEOUT,
                )
            except httpx.TimeoutException as exc:
                logger.warning("upstream_error source=openalex_reference_check reason=timeout")
                if openalex_request_hides_key(exc):
                    raise UpstreamError("openalex_failed") from None
                raise UpstreamError("openalex_failed") from exc
            except httpx.HTTPError as exc:
                logger.warning(
                    "upstream_error source=openalex_reference_check reason=%s",
                    scrub_openalex_secret(type(exc).__name__),
                )
                if attempt + 1 >= _MAX_ATTEMPTS:
                    if openalex_request_hides_key(exc):
                        raise UpstreamError("openalex_failed") from None
                    raise UpstreamError("openalex_failed") from exc
                time.sleep(0.4)
                continue
            if response.status_code in _RETRY_STATUSES:
                reason = _reason(response)
                if response.status_code == 429 and reason in _CREDIT_REASONS:
                    logger.warning(
                        "upstream_error source=openalex_reference_check status=429 reason=%s",
                        reason,
                    )
                    return None
                if attempt + 1 >= _MAX_ATTEMPTS:
                    logger.warning(
                        "upstream_error source=openalex_reference_check status=%s attempts=%s",
                        response.status_code,
                        _MAX_ATTEMPTS,
                    )
                    return None
                time.sleep(_retry_after_seconds(response))
                continue
            if response.status_code != 200:
                logger.warning(
                    "upstream_error source=openalex_reference_check status=%s",
                    response.status_code,
                )
                return None
            try:
                payload = response.json()
            except ValueError:
                return None
            if not isinstance(payload, dict):
                return None
            results = payload.get("results")
            if not isinstance(results, list) or len(results) != len(references):
                return None
            parsed: list[dict] = []
            for item in results:
                if not isinstance(item, dict) or "status" not in item:
                    return None
                parsed.append(item)
            self.sent_count += len(references)
            return parsed
        logger.warning("upstream_error source=openalex_reference_check reason=%s", last_error)
        return None
