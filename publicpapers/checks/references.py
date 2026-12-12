"""Compare an extracted citation with a resolved bibliographic record.

The DOI has to resolve. The printed title, family names, and year are then
compared with the Crossref or OpenAlex record. A retracted record is reported
as retracted_citation even when the metadata matches. Nothing here decides
why the citation looks the way it does; the label is only the match outcome.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import require_str
from publicpapers.labels import (
    CONSISTENT,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_UNRESOLVED,
    RETRACTED_CITATION,
)

_TITLE_RATIO = 0.82
_PARTICLES = {"van", "von", "de", "del", "da", "di", "la", "le", "der", "den"}


@dataclass
class ResolvedWork:
    found: bool
    doi: str | None = None
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    retracted: bool = False
    source: str = ""


def norm_doi(value: str | None) -> str:
    if not value:
        return ""
    text = value.strip().lower()
    text = re.sub(r"^https?://(dx\.)?doi\.org/", "", text)
    if text.startswith("doi:"):
        text = text[4:]
    return text.rstrip(" .)")


def norm_title(value: str) -> str:
    text = value.casefold().replace("&", " and ")
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _norm_name(value: str) -> str:
    text = value.casefold()
    text = text.replace("’", "'")
    text = re.sub(r"[^a-z\s'-]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(raw: str) -> list[str]:
    return [part for part in raw.replace(".", " ").split() if part]


def _is_initial(token: str) -> bool:
    return len(token) == 1 and token.isalpha()


def _initial_letters(raw: str) -> str:
    letters = []
    for token in _tokens(raw):
        if token.casefold() in _PARTICLES:
            continue
        if token[:1].isalpha():
            letters.append(token[0].casefold())
    return "".join(letters)


def _split_author(raw: str) -> tuple[str, str]:
    """Surname and initials from a name in any common printed form."""
    text = raw.strip()
    text = re.sub(r"\bet\s+al\.?$", "", text, flags=re.I).strip(" ,;")
    if not text or text.casefold() in {"et al", "etal"}:
        return "", ""
    if "," in text:
        left, right = text.split(",", 1)
        return _norm_name(left), _initial_letters(right)
    parts = _tokens(text)
    if not parts:
        return "", ""
    if all(_is_initial(part) for part in parts):
        return "", ""
    if _is_initial(parts[-1]):
        index = len(parts) - 1
        while index > 0 and _is_initial(parts[index]):
            index -= 1
        surname = _norm_name(" ".join(parts[: index + 1]))
        initials = "".join(part[0].casefold() for part in parts[index + 1 :])
        return surname, initials
    if _is_initial(parts[0]):
        index = 0
        while index < len(parts) - 1 and _is_initial(parts[index]):
            index += 1
        initials = "".join(part[0].casefold() for part in parts[:index])
        return _norm_name(" ".join(parts[index:])), initials
    surname_parts = [parts[-1]]
    given = parts[:-1]
    if len(parts) >= 2 and parts[-2].casefold() in _PARTICLES:
        surname_parts = [parts[-2], parts[-1]]
        given = parts[:-2]
    return _norm_name(" ".join(surname_parts)), _initial_letters(" ".join(given))


def family_name(raw: str) -> str:
    return _split_author(raw)[0]


def canonical_author(raw: str) -> str:
    """Surname plus the first initial, when one was printed.

    "Cavender-Bares J", "J. Cavender-Bares", and "Jeannine Cavender-Bares"
    all become "cavender-bares j".
    """
    surname, initials = _split_author(raw)
    if not surname:
        return ""
    if initials:
        return f"{surname} {initials[0]}"
    return surname


def family_set(names: list[str]) -> set[str]:
    found = set()
    for name in names:
        key = canonical_author(name)
        if key:
            found.add(key)
    return found


def _authors_compatible(left: str, right: str) -> bool:
    left_surname, _, left_initial = left.partition(" ")
    right_surname, _, right_initial = right.partition(" ")
    if left_surname != right_surname:
        return False
    if not left_initial or not right_initial:
        return True
    return left_initial[0] == right_initial[0]


def title_similarity(left: str, right: str) -> float:
    a = norm_title(left)
    b = norm_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) >= 24 and a in b:
        return 1.0
    if len(b) >= 24 and b in a:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def titles_match(left: str, right: str) -> bool:
    return title_similarity(left, right) >= _TITLE_RATIO


def authors_match(extracted: list[str], record: list[str], *, et_al: bool) -> tuple[bool, float]:
    left = [key for key in (canonical_author(name) for name in extracted) if key]
    right = [key for key in (canonical_author(name) for name in record) if key]
    if not left or not right:
        return False, 0.0
    used: set[int] = set()
    matched = 0
    for name in left:
        for index, other in enumerate(right):
            if index in used:
                continue
            if _authors_compatible(name, other):
                used.add(index)
                matched += 1
                break
    union = len(left) + len(right) - matched
    score = matched / union if union else 0.0
    if et_al:
        return matched == len(left), score
    return score >= 0.5, score


def coerce_year(value: object) -> int | None:
    """Accept an int or a digit string. Anything else is a client error, not a crash."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ExtractionError("bad_year", "year must be an integer or a digit string such as \"2006\".")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    raise ExtractionError(
        "bad_year",
        "year must be an integer or a digit string such as \"2006\".",
    )


def _year(value: object) -> int | None:
    return coerce_year(value)


def _authors(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ExtractionError(
            "bad_authors",
            "authors must be a list of name strings, or omit the field.",
        )
    return [item.strip() for item in value if item.strip()]


def reference_result(extraction: dict, work: ResolvedWork | None) -> tuple[str, dict]:
    if work is None:
        raise ExtractionError("incomplete")
    title = require_str(extraction.get("title"), "title")
    authors = _authors(extraction.get("authors"))
    year = _year(extraction.get("year"))
    raw_doi = extraction.get("doi")
    if raw_doi is not None and not isinstance(raw_doi, str):
        raise ExtractionError("bad_doi", "doi must be a string such as 10.1000/example, or omit it.")
    doi = norm_doi(raw_doi if isinstance(raw_doi, str) else None)
    et_al = any("et al" in author.casefold() for author in authors)
    # extraction.year is the year printed in the reference. work.year is the
    # cited record's own year. The citing paper's year is not compared here.
    cited_year = work.year
    evidence: dict = {
        "check": "reference",
        "resolved": work.found,
        "doi": doi or work.doi,
        "retracted": bool(work.retracted),
        "record_title": work.title,
        "printed_year": year,
        "cited_work_year": cited_year,
        "record_year": cited_year,
        "record_authors": list(work.authors),
        "source": work.source,
    }
    if not work.found:
        evidence["title_similarity"] = 0.0
        evidence["authors_jaccard"] = 0.0
        evidence["year_matches"] = False
        return REFERENCE_UNRESOLVED, evidence

    similarity = title_similarity(title, work.title or "")
    author_ok, jaccard = authors_match(authors, work.authors, et_al=et_al) if authors else (True, 1.0)
    if doi and work.doi and norm_doi(work.doi) != doi:
        # The resolver was asked for this DOI, so a disagreement means the
        # record we got is not that DOI.
        doi_ok = False
    else:
        doi_ok = True
    if year is None or cited_year is None:
        year_ok = True
        year_compared = False
    else:
        year_ok = int(year) == int(cited_year)
        year_compared = True
    title_ok = titles_match(title, work.title or "")
    evidence.update(
        {
            "title_similarity": round(similarity, 4),
            "authors_jaccard": round(jaccard, 4),
            "year_matches": year_ok if year_compared else None,
            "title_matches": title_ok,
            "authors_match": author_ok,
            "doi_matches": doi_ok,
        }
    )
    if work.retracted:
        return RETRACTED_CITATION, evidence
    if title_ok and author_ok and year_ok and doi_ok:
        return CONSISTENT, evidence
    return REFERENCE_METADATA_MISMATCH, evidence


def work_from_crossref(message: dict, retraction_dois: set[str] | None = None) -> ResolvedWork:
    retraction_dois = {norm_doi(item) for item in (retraction_dois or set())}
    doi = norm_doi(str(message.get("DOI") or ""))
    titles = message.get("title") or []
    title = titles[0] if titles else None
    authors: list[str] = []
    for author in message.get("author") or []:
        if not isinstance(author, dict):
            continue
        if author.get("family"):
            given = author.get("given") or ""
            authors.append(f"{given} {author['family']}".strip())
        elif author.get("name"):
            authors.append(str(author["name"]))
    year = None
    parts = (message.get("issued") or {}).get("date-parts") or []
    if parts and parts[0] and parts[0][0]:
        try:
            year = int(parts[0][0])
        except (TypeError, ValueError):
            year = None
    retracted = doi in retraction_dois or _crossref_retracted(message)
    return ResolvedWork(
        found=True,
        doi=doi or None,
        title=title,
        authors=authors,
        year=year,
        retracted=retracted,
        source="crossref",
    )


def _crossref_retracted(message: dict) -> bool:
    for update in message.get("update-to") or []:
        if not isinstance(update, dict):
            continue
        kind = str(update.get("type") or update.get("label") or "").casefold()
        if "retract" in kind:
            return True
    relation = message.get("relation") or {}
    if isinstance(relation, dict):
        for key in relation:
            if "retract" in str(key).casefold():
                return True
    for title in message.get("title") or []:
        folded = str(title).casefold().strip()
        if folded.startswith("retracted:") or folded.startswith("retracted "):
            return True
    return False


def work_from_openalex(work: dict, retraction_dois: set[str] | None = None) -> ResolvedWork:
    retraction_dois = {norm_doi(item) for item in (retraction_dois or set())}
    doi = norm_doi(str(work.get("doi") or ""))
    authors = []
    for authorship in work.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author") or {}
        name = author.get("display_name") if isinstance(author, dict) else None
        if name:
            authors.append(str(name))
    year = work.get("publication_year")
    try:
        year_i = int(year) if year is not None else None
    except (TypeError, ValueError):
        year_i = None
    retracted = bool(work.get("is_retracted")) or doi in retraction_dois
    title = work.get("display_name") or work.get("title")
    return ResolvedWork(
        found=True,
        doi=doi or None,
        title=str(title) if title else None,
        authors=authors,
        year=year_i,
        retracted=retracted,
        source="openalex",
    )
