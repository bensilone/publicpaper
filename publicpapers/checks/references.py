"""Compare an extracted citation with a resolved bibliographic record.

The DOI has to resolve. The printed title, family names, and year are then
compared with the Crossref or OpenAlex record. A retracted record is reported
as retracted_citation even when the metadata matches. Nothing here decides
why the citation looks the way it does; the label is only the match outcome.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import require_str
from publicpapers.labels import (
    CONSISTENT,
    NOT_APPLICABLE,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_NOT_FOUND_NOTE,
    REFERENCE_UNRESOLVED,
    RETRACTED_CITATION,
)

_TITLE_RATIO = 0.82
_PARTICLES = {"van", "von", "de", "del", "da", "di", "la", "le", "der", "den", "dos", "das", "do", "du"}
# Letters that do not decompose to a base letter plus a combining mark.
_LETTER_FOLDS = {
    "ø": "o",
    "ł": "l",
    "đ": "d",
    "ð": "d",
    "þ": "th",
    "æ": "ae",
    "œ": "oe",
    "ı": "i",
    "ħ": "h",
    "ŧ": "t",
    "ß": "ss",
}
# "et al.", "et al", "et. al.", "etal", "and others", "and colleagues", "y col."
# Unicode spaces are folded before this pattern runs. A line break between
# "et" and "al" is ordinary whitespace.
_ET_AL = re.compile(
    r"(?<![A-Za-z])(?:et\.?\s*al\.?|and\s+others|and\s+colleagues|y\s+cols?\.?)(?![A-Za-z])",
    re.I,
)
_ET_AL_LEFTOVER = {
    "et al",
    "et. al",
    "etal",
    "and others",
    "and colleagues",
    "y col",
    "y cols",
}
# ASCII "...", spaced ". . .", and Unicode ellipsis marks.
_ELLIPSIS = r"(?:\.\s*\.\s*\.|…|⋯|‥)"
_ELLIPSIS_TOKEN = re.compile(rf"^{_ELLIPSIS}$")
# Ellipsis inside an author list: "Zhai X. ... Katona J." or "Marappan, G., ..., Katona, J."
_AUTHOR_ELLIPSIS = re.compile(
    rf"(?:[A-Za-z]\.|\,)\s*{_ELLIPSIS}(?:\s*[,.]?\s*[A-Z]|\s*$)",
)


@dataclass
class ResolvedWork:
    found: bool
    doi: str | None = None
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    retracted: bool = False
    source: str = ""
    alternate_titles: list[str] = field(default_factory=list)
    years: list[int] = field(default_factory=list)
    kind: str = ""
    # Book or proceedings title that contains a cited chapter.
    container_title: str = ""
    # Other DOIs for the same work, such as a preprint and its journal version.
    related_dois: list[str] = field(default_factory=list)
    # Printed DOI belongs to a different work than the citation text.
    identifier_mismatch: bool = False
    # Why a lookup missed, kept on the evidence when the record is not found.
    miss_reason: str = ""


def norm_doi(value: str | None) -> str:
    if not value:
        return ""
    text = value.strip().lower()
    text = re.sub(r"^https?://(dx\.)?doi\.org/", "", text)
    if text.startswith("doi:"):
        text = text[4:]
    return text.rstrip(" .)")


def fold_text(value: str) -> str:
    """Casefold, drop accents, and turn compatibility digits and dashes into ASCII.

    "Lévesque" and "Levesque" fold together. Letters outside Latin are kept,
    so a Cyrillic or CJK surname is not deleted before it is compared.
    """
    for space in ("\u00a0", "\u202f", "\u2007", "\u2009", "\u200a"):
        value = value.replace(space, " ")
    text = unicodedata.normalize("NFKC", value)
    digits = []
    for char in text:
        if char.isdecimal():
            digits.append(str(unicodedata.decimal(char)))
        else:
            digits.append(char)
    text = unicodedata.normalize("NFKD", "".join(digits))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    text = text.casefold()
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    text = "".join(_LETTER_FOLDS.get(char, char) for char in text)
    for dash in ("\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2212"):
        text = text.replace(dash, "-")
    for mark in ("’", "‘", "`", "ʼ", "ʻ", "´"):
        text = text.replace(mark, "'")
    return text


def norm_title(value: str) -> str:
    text = fold_text(value).replace("&", " and ")
    kept = []
    for char in text:
        if char.isalnum() or char.isspace():
            kept.append(char)
        else:
            kept.append(" ")
    return re.sub(r"\s+", " ", "".join(kept)).strip()


def _norm_name(value: str) -> str:
    text = fold_text(value)
    kept = []
    for char in text:
        if char.isalpha() or char in " '-":
            kept.append(char)
        elif char.isspace():
            kept.append(" ")
    return re.sub(r"\s+", " ", "".join(kept)).strip()


def _space_after_period(raw: str) -> str:
    """J.Keith and J.Keith Ord become J. Keith and J. Keith Ord."""
    return re.sub(r"\.(?=[^\W\d_])", ". ", raw or "")


def _tokens(raw: str) -> list[str]:
    return [part for part in _space_after_period(raw).replace(".", " ").split() if part]


def _initial_chars(token: str) -> str:
    """Letters in one initial or a hyphenated initial group, else empty.

    "-C", "M-C", and "S" are initials. "Hong" and a bare "SH" are words.
    """
    folded = fold_text(token).strip(" .")
    if not folded:
        return ""
    pieces = [part for part in re.split(r"-+", folded) if part]
    if pieces and all(len(part) == 1 and part.isalpha() for part in pieces):
        return "".join(pieces)
    return ""


def _glued_initials(token: str) -> bool:
    """A 2-4 letter all-caps cluster, which may be initials or a short surname."""
    letters = token.strip(" .")
    return 2 <= len(letters) <= 4 and letters.isalpha() and letters.isupper()


def _is_initial(token: str) -> bool:
    return bool(_initial_chars(token))


def _initial_at(parts: list[str], index: int) -> bool:
    """Initials in context. ALL-CAPS family names such as LI and CUI stay surnames.

    "JB" and "JCB" have no vowel, so they are initials. "JA" is initials only
    after a particle surname, as in "De Oliveira JA". "LI" and "NG" are surnames.
    """
    token = parts[index]
    if _is_initial(token):
        return True
    if not _glued_initials(token):
        return False
    letters = token.strip(" .")
    if letters == "NG":
        return False
    if not any(char in "AEIOUY" for char in letters):
        return True
    if index == len(parts) - 1 and any(_token_key(part) in _PARTICLES for part in parts[:index]):
        return True
    return False


def _token_key(token: str) -> str:
    return fold_text(token)


def _surname_continues(token: str) -> bool:
    """True when a token belongs on the left of a surname already being read.

    Particles such as "van" and "der" stay on the surname. A hyphenated piece
    that itself contains a particle, such as "Nijhuis‐van", does too.
    """
    key = _token_key(token)
    if key in _PARTICLES:
        return True
    pieces = [part for part in key.split("-") if part]
    return len(pieces) > 1 and any(part in _PARTICLES for part in pieces)


def _first_letter(token: str) -> str:
    chars = _initial_chars(token)
    if chars:
        return chars
    for char in _token_key(token):
        if char.isalpha():
            return char
    return ""


def squash_initials(value: str) -> str:
    """Drop dots, hyphens, and spaces that only separate initials.

    "M.-C.", "M. -C.", "M-C", and "M C" all become "mc". Words stay words,
    so a hyphen inside a surname is left in place.
    """
    text = fold_text(value)
    out: list[str] = []
    index = 0
    while index < len(text):
        if text[index].isalpha() and _isolated_letter(text, index):
            letters = [text[index]]
            cursor = index + 1
            while True:
                probe = cursor
                separated = False
                while probe < len(text) and text[probe] in " .-":
                    separated = True
                    probe += 1
                if separated and probe < len(text) and text[probe].isalpha() and _isolated_letter(text, probe):
                    letters.append(text[probe])
                    cursor = probe + 1
                    continue
                break
            out.append("".join(letters))
            if cursor < len(text) and text[cursor] == ".":
                cursor += 1
            index = cursor
            continue
        out.append(text[index])
        index += 1
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _isolated_letter(text: str, index: int) -> bool:
    before = index == 0 or not text[index - 1].isalpha()
    after = index + 1 == len(text) or not text[index + 1].isalpha()
    return before and after


def _initial_letters(raw: str) -> str:
    letters = []
    for token in _tokens(raw):
        if _token_key(token) in _PARTICLES:
            continue
        chars = _initial_chars(token)
        if chars:
            letters.append(chars)
            continue
        letter = _first_letter(token)
        if letter:
            letters.append(letter)
    return "".join(letters)


def _citation_chunks(*parts: object) -> list[str]:
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, str) and part.strip():
            chunks.append(part)
        elif isinstance(part, list):
            chunks.extend(item for item in part if isinstance(item, str) and item.strip())
    return chunks


def _et_al_haystack(value: str) -> str:
    """Fold accents and compatibility characters before looking for et al."""
    return fold_text(value)


def citation_has_et_al(*parts: object) -> bool:
    """True when the citation abbreviates the author list with et al."""
    haystack = "\n".join(_et_al_haystack(chunk) for chunk in _citation_chunks(*parts))
    return _ET_AL.search(haystack) is not None


def strip_et_al_markers(value: str) -> str:
    """Drop et-al markers so a quote saved before <etal/> was kept still matches."""
    return re.sub(r"\s+", " ", _ET_AL.sub(" ", _et_al_haystack(value or ""))).strip()


def citation_has_ellipsis(*parts: object) -> bool:
    """True when an ellipsis truncates the printed author list.

    Matches ASCII "...", spaced ". . .", and Unicode "…", including APA
    first-N plus ellipsis plus the final author. An ellipsis that only sits
    in a title, such as "Progress... Shortcomings", is not an author cut.
    """
    chunks = _citation_chunks(*parts)
    for chunk in chunks:
        if _ELLIPSIS_TOKEN.match(chunk.strip()):
            return True
        if _AUTHOR_ELLIPSIS.search(chunk):
            return True
    return False


def citation_abbreviates_authors(*parts: object) -> bool:
    """True when et al. or an ellipsis marks a truncated author list."""
    return citation_has_et_al(*parts) or citation_has_ellipsis(*parts)


def _without_et_al(text: str) -> str:
    cleaned = text or ""
    for space in ("\u00a0", "\u202f", "\u2007", "\u2009", "\u200a"):
        cleaned = cleaned.replace(space, " ")
    return _ET_AL.sub(" ", cleaned).strip(" ,;")


def _split_author(raw: str) -> tuple[str, str]:
    """Surname and initials from a name in any common printed form."""
    text = _without_et_al(raw.strip())
    leftover = re.sub(r"[.]+$", "", text.casefold()).strip()
    if not text or leftover in _ET_AL_LEFTOVER:
        return "", ""
    if _ELLIPSIS_TOKEN.match(text):
        return "", ""
    if "," in text:
        left, right = text.split(",", 1)
        return _norm_name(left), _initial_letters(right)
    parts = _tokens(text)
    if not parts:
        return "", ""
    if all(_initial_at(parts, index) for index in range(len(parts))):
        return "", ""
    if _initial_at(parts, len(parts) - 1):
        index = len(parts) - 1
        while index > 0 and _initial_at(parts, index):
            index -= 1
        surname = _norm_name(" ".join(parts[: index + 1]))
        initials = "".join(_first_letter(part) for part in parts[index + 1 :])
        return surname, initials
    if _initial_at(parts, 0):
        index = 0
        while index < len(parts) - 1 and _initial_at(parts, index):
            index += 1
        initials = "".join(_first_letter(part) for part in parts[:index])
        return _norm_name(" ".join(parts[index:])), initials
    index = len(parts) - 1
    while index > 0 and _surname_continues(parts[index - 1]):
        index -= 1
    surname_parts = parts[index:]
    given = parts[:index]
    return _norm_name(" ".join(surname_parts)), _initial_letters(" ".join(given))


def family_name(raw: str) -> str:
    return _split_author(raw)[0]


def _author_key(surname: str, initials: str) -> str:
    if not surname:
        return ""
    if initials:
        return f"{surname} {initials[0]}"
    return surname


def canonical_author(raw: str) -> str:
    """Surname plus the first initial, when one was printed.

    "Cavender-Bares J", "J. Cavender-Bares", and "Jeannine Cavender-Bares"
    all become "cavender-bares j". A comma or a trailing initial marks the
    surname. Two full words and no comma stay given-name first, so agreement
    between submissions does not flip "Olivia Majer" into "Majer Olivia".
    """
    surname, initials = _split_author(raw)
    return _author_key(surname, initials)


def author_keys(raw: str) -> list[str]:
    """Readings of one printed name, including surname-first with no comma.

    "Majer Olivia" is also "Olivia Majer". Initials and a comma already name
    the surname, so those forms keep a single reading.
    """
    keys: list[str] = []
    primary = canonical_author(raw)
    if primary:
        keys.append(primary)
    text = _without_et_al((raw or "").strip())
    if not text or "," in (raw or ""):
        return keys
    parts = _tokens(text)
    if len(parts) < 2 or any(_initial_at(parts, index) for index in range(len(parts))):
        # "J. Keith Ord" starts with an initial, so the given-name remainder can
        # hide the family. Also read the last word as the surname.
        if parts and _initial_at(parts, 0):
            index = 0
            while index < len(parts) - 1 and _initial_at(parts, index):
                index += 1
            rest = parts[index:]
            if len(rest) >= 2:
                family_at = len(rest) - 1
                while family_at > 0 and _surname_continues(rest[family_at - 1]):
                    family_at -= 1
                extra = _author_key(
                    _norm_name(" ".join(rest[family_at:])),
                    "".join(_first_letter(part) for part in parts[:index]),
                )
                if extra and extra not in keys:
                    keys.append(extra)
        return keys
    for surname, given in _trailing_surnames(parts):
        key = _author_key(surname, _initial_letters(" ".join(given)))
        if key and key not in keys:
            keys.append(key)
    if _token_key(parts[0]) in _PARTICLES:
        return keys
    swapped = _author_key(_norm_name(parts[0]), _initial_letters(" ".join(parts[1:])))
    if swapped and swapped not in keys:
        keys.append(swapped)
    return keys


def _trailing_surnames(parts: list[str]) -> list[tuple[str, list[str]]]:
    """Surname tails of a given-name-first string, with particles kept on the surname.

    "Mega Carensia Gunawan" yields Gunawan and Carensia Gunawan. The tail stops
    at three words, so a long given name is not treated as part of the surname.
    A particle or hyphenated particle surname may run longer, as in
    "Nijhuis‐van der Sanden".
    """
    count = len(parts)
    index = count - 1
    while index > 0 and _surname_continues(parts[index - 1]):
        index -= 1
    found: list[tuple[str, list[str]]] = []
    start = index
    limit = max(3, count - index)
    while start >= 0 and (count - start) <= limit:
        found.append((_norm_name(" ".join(parts[start:])), parts[:start]))
        start -= 1
    return found


def family_set(names: list[str]) -> set[str]:
    found = set()
    for name in names:
        key = canonical_author(name)
        if key:
            found.add(key)
    return found


def _split_key(key: str) -> tuple[str, str]:
    """Surname and the one-letter initial. The surname may contain spaces."""
    surname, sep, initial = key.rpartition(" ")
    if sep and len(initial) == 1 and initial.isalpha():
        return surname, initial
    return key, ""


def _surname_fold(surname: str) -> str:
    """Hyphen, Unicode dash, and space variants of one compound surname."""
    return re.sub(r"[\s\-]+", " ", surname or "").strip()


def _authors_compatible(left: str, right: str) -> bool:
    left_surname, left_initial = _split_key(left)
    right_surname, right_initial = _split_key(right)
    if _surname_fold(left_surname) != _surname_fold(right_surname):
        return False
    if not left_initial or not right_initial:
        return True
    return left_initial[0] == right_initial[0]


_GROUP_AUTHOR = re.compile(
    r"\b("
    r"consortium|collaborat(?:ion|ors)|study group|working group|"
    r"committee|investigators|trialists|network|initiative"
    r")\b",
    re.I,
)


def is_group_author(name: str) -> bool:
    """True for a consortium, collaboration, or other group author string."""
    text = (name or "").strip()
    if not text:
        return False
    if _GROUP_AUTHOR.search(text):
        return True
    folded = text.casefold()
    return folded.startswith("the ") and " " in folded[4:]


def _person_names(names: list[str]) -> list[str]:
    people = [name for name in names if name and not is_group_author(name)]
    return people or list(names)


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


def _title_candidates(work: ResolvedWork) -> list[str]:
    found: list[str] = []
    for title in [work.title, work.container_title, *work.alternate_titles]:
        if isinstance(title, str) and title.strip() and title.strip() not in found:
            found.append(title.strip())
    return found


_PREPRINT_DOI = re.compile(
    r"^10\.(1101|21203|20944|31219|31234|31235|48550|2139/ssrn|22541/au)\b",
    re.I,
)
_PREPRINT_WORD = re.compile(
    r"\b(preprint|medrxiv|biorxiv|arxiv|research\s*square|ssrn|chemrxiv)\b",
    re.I,
)
_PREPRINT_KINDS = frozenset({"preprint", "posted-content", "posted_content", "postedcontent"})


def looks_like_preprint(
    *,
    doi: str | None = None,
    title: str | None = None,
    citation: str | None = None,
    kind: str | None = None,
) -> bool:
    """True when a DOI, title, citation, or record type is a preprint version."""
    if (kind or "").casefold() in _PREPRINT_KINDS:
        return True
    cleaned = norm_doi(doi)
    if cleaned and _PREPRINT_DOI.search(cleaned):
        return True
    haystack = " ".join(part for part in (title, citation) if isinstance(part, str) and part.strip())
    return bool(haystack) and _PREPRINT_WORD.search(haystack) is not None


def preprint_journal_pair(
    extraction: dict,
    work: ResolvedWork,
    *,
    citation: str | None = None,
    quote: str | None = None,
) -> bool:
    """True when one side is a preprint and the other is the journal version."""
    printed_doi = ""
    raw = extraction.get("doi") if isinstance(extraction, dict) else None
    if isinstance(raw, str):
        printed_doi = norm_doi(raw)
    haystack = " ".join(
        part
        for part in (
            quote,
            citation,
            extraction.get("title") if isinstance(extraction, dict) else "",
        )
        if isinstance(part, str) and part.strip()
    )
    printed_preprint = looks_like_preprint(
        doi=printed_doi,
        title=extraction.get("title") if isinstance(extraction, dict) else None,
        citation=haystack,
    )
    record_preprint = looks_like_preprint(
        doi=work.doi,
        title=work.title,
        kind=work.kind,
    )
    if printed_preprint != record_preprint:
        return True
    related = {norm_doi(item) for item in work.related_dois if item}
    if printed_doi and printed_doi in related:
        return True
    if work.doi and printed_doi and printed_doi != norm_doi(work.doi) and related:
        return printed_doi in related or norm_doi(work.doi) in related
    return False


def best_title_match(printed: str, work: ResolvedWork) -> tuple[bool, float]:
    """Best overlap of the printed title with the record title or an alternate."""
    best = 0.0
    matched = False
    for candidate in _title_candidates(work):
        score = title_similarity(printed, candidate)
        if score > best:
            best = score
        if titles_match(printed, candidate):
            matched = True
    return matched, best


def authors_match(
    extracted: list[str],
    record: list[str],
    *,
    et_al: bool,
    prefix: bool = False,
) -> tuple[bool, float, int, int]:
    """Match printed authors to the record, in any list order.

    Returns whether they match, the reported similarity, how many printed
    authors were found, and how many printed authors there were.
    "Smith, Ada" then "Lovelace, Ada" matches "Ada Lovelace" then "Ada Smith".
    An ellipsis-truncated citation matches when every printed author is on
    the record. An "et al." list matches when the printed authors are the
    first authors of the record, in that order. Its similarity is that
    printed count, not the rest of the record.
    """
    extracted_people = _person_names(extracted)
    record_people = _person_names(record)
    left = [keys for keys in (author_keys(name) for name in extracted_people) if keys]
    right = [keys for keys in (author_keys(name) for name in record_people) if keys]
    printed = len(left)
    if not left or not right:
        # A citation that names only the consortium still matches that group.
        if extracted and record and all(is_group_author(name) for name in extracted):
            group_ok = any(
                fold_text(printed_name) in fold_text(record_name)
                or fold_text(record_name) in fold_text(printed_name)
                for printed_name in extracted
                for record_name in record
                if is_group_author(record_name) or is_group_author(printed_name)
            )
            return group_ok, 1.0 if group_ok else 0.0, int(group_ok), len(extracted)
        return False, 0.0, 0, printed
    if _leading_authors_match(left, right):
        return True, 1.0, printed, printed
    if et_al and prefix:
        matched = 0
        for index, keys in enumerate(left):
            if index >= len(right):
                break
            if any(
                _authors_compatible(name, candidate)
                for name in keys
                for candidate in right[index]
            ):
                matched += 1
                continue
            break
        score = matched / printed if printed else 0.0
        return matched == printed and printed <= len(right), score, matched, printed
    used: set[int] = set()
    matched = 0
    for keys in left:
        for index, other in enumerate(right):
            if index in used:
                continue
            if any(_authors_compatible(name, candidate) for name in keys for candidate in other):
                used.add(index)
                matched += 1
                break
    if et_al:
        score = matched / printed if printed else 0.0
        return matched == printed, score, matched, printed
    union = printed + len(right) - matched
    score = matched / union if union else 0.0
    return score >= 0.5, score, matched, printed


def _leading_authors_match(left: list[list[str]], right: list[list[str]]) -> bool:
    """True when the shorter list is the leading authors of the longer one."""
    if not left or not right:
        return False
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    for index, keys in enumerate(shorter):
        if not any(
            _authors_compatible(name, candidate)
            for name in keys
            for candidate in longer[index]
        ):
            return False
    return True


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


_PRINTED_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
_PRINTED_PMID = re.compile(r"\b(?:pmid|pubmed)\s*:?\s*\d{4,9}\b", re.I)
_PRINTED_PMCID = re.compile(r"\bPMC\d+\b", re.I)
_PRINTED_ARXIV = re.compile(
    r"\barxiv\s*:?\s*\d{4}\.\d{4,5}(?:v\d+)?\b|\barxiv\.org/(?:abs|pdf)/",
    re.I,
)
_PRINTED_ISBN = re.compile(r"\bisbn(?:-1[03])?\s*:?\s*[\dXx][\dXx\-\s]{8,20}\b", re.I)
_IDENTIFIER_FIELDS = ("doi", "pmid", "pmcid", "arxiv", "isbn")


def printed_identifier(
    extraction: dict | None = None,
    *,
    quote: str | None = None,
    citation: str | None = None,
) -> bool:
    """True when the citation prints a DOI, PMID, PMCID, arXiv id, or ISBN."""
    data = extraction if isinstance(extraction, dict) else {}
    for key in _IDENTIFIER_FIELDS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, int) and not isinstance(value, bool):
            return True
    haystack = "\n".join(
        part
        for part in (
            quote,
            citation,
            data.get("doi") if isinstance(data.get("doi"), str) else "",
            data.get("title") if isinstance(data.get("title"), str) else "",
        )
        if isinstance(part, str) and part.strip()
    )
    if not haystack:
        return False
    return any(
        pattern.search(haystack)
        for pattern in (_PRINTED_DOI, _PRINTED_PMID, _PRINTED_PMCID, _PRINTED_ARXIV, _PRINTED_ISBN)
    )


def printed_doi_or_pmid(
    extraction: dict | None = None,
    *,
    quote: str | None = None,
    citation: str | None = None,
) -> bool:
    """True when the citation prints a syntactic DOI or a PMID.

    ISBN, PMCID, arXiv, and a bare URL do not keep a lookup miss as a flag.
    """
    data = extraction if isinstance(extraction, dict) else {}
    doi = data.get("doi")
    if isinstance(doi, str) and _PRINTED_DOI.search(doi):
        return True
    pmid = data.get("pmid")
    if isinstance(pmid, int) and not isinstance(pmid, bool):
        return True
    if isinstance(pmid, str) and re.search(r"\d{4,9}", pmid):
        return True
    haystack = "\n".join(
        part
        for part in (
            quote,
            citation,
            doi if isinstance(doi, str) else "",
            data.get("title") if isinstance(data.get("title"), str) else "",
        )
        if isinstance(part, str) and part.strip()
    )
    if not haystack:
        return False
    return _PRINTED_DOI.search(haystack) is not None or _PRINTED_PMID.search(haystack) is not None


def _authors(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ExtractionError(
            "bad_authors",
            "authors must be a list of name strings, or omit the field.",
        )
    return [item.strip() for item in value if item.strip() and not _ELLIPSIS_TOKEN.match(item.strip())]


def reference_result(
    extraction: dict,
    work: ResolvedWork | None,
    *,
    quote: str | None = None,
    citation: str | None = None,
) -> tuple[str, dict]:
    if work is None:
        raise ExtractionError(
            "incomplete",
            "The reference check had no resolved record to compare.",
        )
    title = require_str(extraction.get("title"), "title")
    authors = _authors(extraction.get("authors"))
    year = _year(extraction.get("year"))
    raw_doi = extraction.get("doi")
    if raw_doi is not None and not isinstance(raw_doi, str):
        raise ExtractionError("bad_doi", "doi must be a string such as 10.1000/example, or omit it.")
    doi = norm_doi(raw_doi if isinstance(raw_doi, str) else None)
    et_al = citation_has_et_al(extraction.get("authors"), authors, quote, citation)
    ellipsis = citation_has_ellipsis(extraction.get("authors"), authors, quote, citation)
    abbreviated = et_al or ellipsis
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
        evidence["authors_printed_matched"] = None
        evidence["year_matches"] = False
        if work.identifier_mismatch:
            evidence["doi_matches"] = False
            return REFERENCE_METADATA_MISMATCH, evidence
        if work.miss_reason:
            evidence["miss_reason"] = work.miss_reason
        # A lookup miss is a flag only when a printed DOI or PMID failed.
        # Books, chapters, websites, reports, theses, and other grey literature
        # with no DOI or PMID are notes. They do not count as inconsistencies.
        if not printed_doi_or_pmid(extraction, quote=quote, citation=citation):
            evidence["miss_reason"] = work.miss_reason or "lookup_miss"
            evidence["note"] = REFERENCE_NOT_FOUND_NOTE
            return NOT_APPLICABLE, evidence
        evidence["miss_reason"] = work.miss_reason or "identifier_unresolved"
        return REFERENCE_UNRESOLVED, evidence

    title_ok, similarity = best_title_match(title, work)
    if authors:
        author_ok, jaccard, matched, printed = authors_match(
            authors,
            work.authors,
            et_al=abbreviated,
            prefix=et_al and not ellipsis,
        )
        printed_matched = f"{matched}/{printed}"
    else:
        author_ok, jaccard, printed_matched = True, 1.0, None
    version_pair = preprint_journal_pair(
        extraction, work, citation=citation, quote=quote
    )
    related = {norm_doi(item) for item in work.related_dois if item}
    if work.identifier_mismatch and not version_pair:
        # The printed DOI belongs to a different paper than the citation text.
        doi_ok = False
    elif doi and work.doi and norm_doi(work.doi) != doi:
        # A preprint DOI and the journal DOI of the same work are the same citation.
        doi_ok = version_pair or doi in related or norm_doi(work.doi) in related
    else:
        doi_ok = True
    known_years = [int(item) for item in work.years if item is not None]
    if cited_year is not None and int(cited_year) not in known_years:
        known_years.append(int(cited_year))
    if year is None or not known_years:
        year_ok = True
        year_compared = False
    else:
        printed_year = int(year)
        year_ok = printed_year in known_years or any(
            abs(printed_year - known) <= 1 for known in known_years
        )
        year_compared = True
    # Crossref sometimes indexes only the first author. If that one author is
    # on the printed list, and the title and year match, the short record is
    # not evidence that the other printed authors are wrong.
    if (
        authors
        and len(work.authors) == 1
        and len(authors) > 1
        and matched >= 1
        and title_ok
        and year_ok
    ):
        author_ok = True
        jaccard = 1.0
    if not title_ok:
        title_ok = _chapter_or_container_match(title, work, citation=citation, quote=quote)
    # A preprint title cited with the journal DOI, or the reverse, is the same
    # work when the authors match.
    if not title_ok and version_pair and author_ok:
        title_ok = True
    if version_pair and author_ok:
        year_ok = True
        year_compared = True if year is not None else year_compared
    # A DOI that resolves, with the printed authors and year, is the cited work
    # even when the citation translates the title and the record has no
    # alternate title to compare. Title disagreement alone is not a mismatch.
    translated_title = (
        not title_ok
        and bool(doi)
        and doi_ok
        and bool(authors)
        and author_ok
        and year_compared
        and year_ok
    )
    evidence.update(
        {
            "title_similarity": round(similarity, 4),
            "authors_jaccard": round(jaccard, 4),
            "authors_printed_matched": printed_matched,
            "year_matches": year_ok if year_compared else None,
            "title_matches": title_ok or translated_title,
            "translated_title": translated_title,
            "authors_match": author_ok,
            "doi_matches": doi_ok,
            "preprint_journal_pair": version_pair,
        }
    )
    if work.retracted:
        return RETRACTED_CITATION, evidence
    if (title_ok or translated_title) and author_ok and year_ok and doi_ok:
        return CONSISTENT, evidence
    return REFERENCE_METADATA_MISMATCH, evidence


def _chapter_or_container_match(
    printed: str,
    work: ResolvedWork,
    *,
    citation: str | None = None,
    quote: str | None = None,
) -> bool:
    """True when the citation names the chapter or the containing book."""
    if work.container_title and titles_match(printed, work.container_title):
        return True
    haystack = norm_title(" ".join(part for part in (citation, quote) if part))
    printed_n = norm_title(printed)
    record_n = norm_title(work.title or "")
    container_n = norm_title(work.container_title or "")
    if container_n and len(container_n) >= 12 and container_n in haystack:
        return True
    # Printed chapter title against the book record: the citation names both.
    if (
        printed_n
        and record_n
        and printed_n != record_n
        and printed_n in haystack
        and record_n in haystack
        and (work.kind in {"book", "monograph", "edited-book", "reference-book"} or not work.container_title)
    ):
        return True
    return False
    if work.retracted:
        return RETRACTED_CITATION, evidence
    if (title_ok or translated_title) and author_ok and year_ok and doi_ok:
        return CONSISTENT, evidence
    return REFERENCE_METADATA_MISMATCH, evidence


def _string_list(value: object) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def work_from_crossref(message: dict, retraction_dois: set[str] | None = None) -> ResolvedWork:
    retraction_dois = {norm_doi(item) for item in (retraction_dois or set())}
    doi = norm_doi(str(message.get("DOI") or ""))
    titles = _string_list(message.get("title"))
    title = titles[0] if titles else None
    alternates = titles[1:]
    for key in ("original-title", "subtitle", "short-title"):
        alternates.extend(_string_list(message.get(key)))
    containers = _string_list(message.get("container-title"))
    container_title = containers[0] if containers else ""
    for item in containers:
        if item not in alternates and item != title:
            alternates.append(item)
    authors: list[str] = []
    for author in message.get("author") or []:
        if not isinstance(author, dict):
            continue
        if author.get("family"):
            given = _space_after_period(str(author.get("given") or ""))
            family = _space_after_period(str(author["family"]))
            # Keep family and given apart so a compound surname is not parsed
            # as a trailing particle, as in "Nijhuis‐van der Sanden".
            authors.append(f"{family}, {given}".strip(" ,") if given else family)
        elif author.get("name"):
            authors.append(_space_after_period(str(author["name"])))
    years = _crossref_years(message)
    year = years[0] if years else None
    retracted = doi in retraction_dois or _crossref_retracted(message)
    return ResolvedWork(
        found=True,
        doi=doi or None,
        title=title,
        authors=authors,
        year=year,
        retracted=retracted,
        source="crossref",
        alternate_titles=alternates,
        years=years,
        kind=str(message.get("type") or ""),
        container_title=container_title,
        related_dois=_crossref_related_dois(message),
    )


def _date_year(value: object) -> int | None:
    if not isinstance(value, dict):
        return None
    parts = value.get("date-parts") or []
    if not parts or not parts[0] or parts[0][0] in (None, ""):
        return None
    try:
        return int(parts[0][0])
    except (TypeError, ValueError):
        return None


def _crossref_years(message: dict) -> list[int]:
    """Publication years Crossref stores, print issue first when it has one."""
    found: list[int] = []
    issue = message.get("journal-issue") if isinstance(message.get("journal-issue"), dict) else {}
    for value in (
        message.get("published-print"),
        issue.get("published-print"),
        message.get("published-online"),
        issue.get("published-online"),
        message.get("issued"),
        message.get("published"),
        message.get("posted"),
        message.get("published-other"),
    ):
        year = _date_year(value)
        if year is not None and year not in found:
            found.append(year)
    return found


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


def _crossref_related_dois(message: dict) -> list[str]:
    found: list[str] = []
    relation = message.get("relation") or {}
    if not isinstance(relation, dict):
        return found
    for items in relation.values():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("id-type") or "").casefold() != "doi":
                continue
            doi = norm_doi(str(item.get("id") or ""))
            if doi and doi not in found:
                found.append(doi)
    return found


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
    primary = str(title).strip() if title else ""
    alternates = []
    for item in _string_list(work.get("alternate_titles")):
        if item != primary:
            alternates.append(item)
    container_title = ""
    host = work.get("host_venue") if isinstance(work.get("host_venue"), dict) else {}
    primary_location = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
    source = primary_location.get("source") if isinstance(primary_location.get("source"), dict) else {}
    for candidate in (
        work.get("container_title"),
        host.get("display_name"),
        source.get("display_name"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            container_title = candidate.strip()
            break
    if container_title and container_title != primary and container_title not in alternates:
        if str(work.get("type") or "") in {"book-chapter", "paratext", "book"}:
            alternates.append(container_title)
    years = [year_i] if year_i is not None else []
    raw_date = str(work.get("publication_date") or "")
    if len(raw_date) >= 4 and raw_date[:4].isdigit():
        dated = int(raw_date[:4])
        if dated not in years:
            years.append(dated)
    related = []
    ids = work.get("ids") if isinstance(work.get("ids"), dict) else {}
    for value in ids.values():
        other = norm_doi(str(value or ""))
        if other and other != doi and other not in related:
            related.append(other)
    return ResolvedWork(
        found=True,
        doi=doi or None,
        title=primary or None,
        authors=authors,
        year=year_i,
        retracted=retracted,
        source="openalex",
        years=years,
        kind=str(work.get("type") or ""),
        alternate_titles=alternates,
        container_title=container_title if str(work.get("type") or "") in {"book-chapter", "paratext"} else "",
        related_dois=related,
    )
