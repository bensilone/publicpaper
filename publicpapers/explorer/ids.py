"""Normalize OpenAlex ids, funder names, and grant ids."""

from __future__ import annotations

import re
import unicodedata

_OPENALEX_ID = re.compile(r"([A-Z]\d+)$", re.I)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_NIH = re.compile(
    r"\b([A-Z]\d{2}[A-Z]{2}\d{6}(?:-\d{2}[A-Z]?\d?)?)\b",
    re.I,
)
_NSF = re.compile(r"\b(\d{7})\b")
_EU = re.compile(r"\b(\d{6,9})\b")


def short_openalex(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = text.rsplit("/", 1)[-1]
    match = _OPENALEX_ID.search(text)
    return match.group(1).upper() if match else text[:32]


def name_key(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return _NON_ALNUM.sub(" ", text.casefold()).strip()


def country_code(value: object) -> str:
    text = str(value or "").strip().upper()
    if len(text) == 2 and text.isalpha():
        return text
    return ""


def funder_id_for(*, openalex_id: str = "", crossref_doi: str = "", name: str = "") -> str:
    if openalex_id:
        return short_openalex(openalex_id) or openalex_id[:64]
    doi = (crossref_doi or "").strip().lower()
    if doi.startswith("https://doi.org/"):
        doi = doi[len("https://doi.org/") :]
    if doi.startswith("10."):
        return ("xref:" + doi)[:64]
    key = name_key(name).replace(" ", "-")
    return ("name:" + key)[:64] if key else ""


def normalize_grant_id(raw: object, *, funder_name: str = "") -> str:
    """Stable grant key. NIH activity codes stay compact; others lose punctuation."""
    text = str(raw or "").strip()
    if not text:
        return ""
    compact = re.sub(r"\s+", "", text).upper()
    nih = _NIH.search(compact.replace("-", ""))
    funder = name_key(funder_name)
    if nih and ("nih" in funder or "national institutes of health" in funder or not funder):
        return nih.group(1).upper()
    if nih and re.match(r"^[A-Z]\d{2}", compact):
        return nih.group(1).upper()
    if "nsf" in funder or "national science foundation" in funder:
        nsf = _NSF.search(compact)
        if nsf:
            return nsf.group(1)
    if any(token in funder for token in ("european", "horizon", "erc", "eu ")):
        eu = _EU.search(compact)
        if eu:
            return eu.group(1)
    cleaned = re.sub(r"[^A-Z0-9]+", "", compact)
    return cleaned[:80]
