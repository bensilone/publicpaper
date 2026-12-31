"""License classes for the corpus.

CC-BY, CC-BY-SA, CC0, and public domain may be copied into the private corpus
bucket. CC-BY-NC and CC-BY-ND stay in the index with a source link; the full
text is not copied. Anything that is not openly readable is dropped.

The same classes decide whether a stored snapshot may be shown or
redistributed. Unknown or missing licenses are not allowed. When the intake
and corpus records disagree, the stricter decision wins.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

# Longest match wins. URLs often say "by-nc-nd" without a "cc-" prefix.
_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cc-by-nc-nd", ("cc-by-nc-nd", "by-nc-nd", "ccbyncnd")),
    ("cc-by-nc-sa", ("cc-by-nc-sa", "by-nc-sa", "ccbyncsa")),
    ("cc-by-nc", ("cc-by-nc", "by-nc", "ccbync")),
    ("cc-by-nd", ("cc-by-nd", "by-nd", "ccbynd")),
    ("cc-by-sa", ("cc-by-sa", "by-sa", "ccbysa")),
    ("cc-by", ("cc-by", "licenses/by", "ccby")),
    ("cc0", ("cc0", "cc-zero", "public-domain", "publicdomain")),
    ("tdm", ("tdm-only", "license-code-tdm", "tdm")),
    ("all-rights-reserved", ("all-rights-reserved", "allrightsreserved", "cc-no")),
)

_REDISTRIBUTABLE = {"cc-by", "cc-by-sa", "cc0", "public-domain"}
_OPEN_RESTRICTED = {"cc-by-nc", "cc-by-nd", "cc-by-nc-nd", "cc-by-nc-sa", "tdm"}
FULL_TEXT_CODES = frozenset(_REDISTRIBUTABLE)

FULL_TEXT_LICENSE_NOTE = (
    "The full text is not available on Public Paper because of its license. "
    "See the original source."
)

_NC_MARKERS = (
    "noncommercial",
    "non-commercial",
    "non commercial",
    "by-nc",
    "by nc",
)
_ND_MARKERS = (
    "noderivatives",
    "noderivs",
    "no-derivatives",
    "no derivatives",
    "by-nd",
    "by nd",
)
_SA_MARKERS = (
    "sharealike",
    "share-alike",
    "share alike",
    "by-sa",
    "by sa",
)


@dataclass(frozen=True)
class LicenseDecision:
    code: str
    keep: bool
    redistributable: bool


def _fold(raw: str) -> str:
    text = raw.casefold().replace("_", "-")
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-{2,}", "-", text)
    return text


def _compact(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (raw or "").casefold())


def _has_marker(text: str, compact: str, markers: tuple[str, ...]) -> bool:
    for marker in markers:
        if marker in text:
            return True
        packed = re.sub(r"[^a-z0-9]+", "", marker)
        if packed and packed in compact:
            return True
    return False


def _spelled_creative_commons_code(raw: str) -> str | None:
    """Map spelled-out Creative Commons wording to a license code.

    NC, ND, NonCommercial, and NoDerivatives never map to an allowed code.
    ShareAlike maps to CC-BY-SA. Attribution with none of those qualifiers
    maps to CC-BY.
    """
    text = (raw or "").casefold()
    compact = _compact(raw)
    if "creativecommons" not in compact and "creative-commons" not in _fold(raw):
        return None
    nc = _has_marker(text, compact, _NC_MARKERS)
    nd = _has_marker(text, compact, _ND_MARKERS)
    sa = _has_marker(text, compact, _SA_MARKERS)
    if nc and nd:
        return "cc-by-nc-nd"
    if nc and sa:
        return "cc-by-nc-sa"
    if nc:
        return "cc-by-nc"
    if nd:
        return "cc-by-nd"
    if "cc0" in compact or "creativecommonszero" in compact or "creative-commons-zero" in _fold(raw):
        return "cc0"
    if sa:
        return "cc-by-sa"
    if "attribution" in text:
        return "cc-by"
    return None


def classify_license(raw: str | None, *, source_open: bool) -> LicenseDecision:
    """Map a license string to keep / redistribute.

    `source_open` is true when the file came from an open-access subset
    (Europe PMC OA, PMC OA, PLOS) even if the XML itself has no license node.
    Unknown licenses from those subsets are kept and not copied. A document
    that is not from an open subset and has no open license is dropped.
    """
    folded = _fold(raw or "")
    code = "unknown"
    if folded:
        for name, needles in _PATTERNS:
            if any(needle in folded for needle in needles):
                code = name
                break
        if code == "unknown":
            spelled = _spelled_creative_commons_code(raw or "")
            if spelled:
                code = spelled
        elif code == "cc-by":
            # A short "cc-by" needle must not hide spelled-out NC/ND wording
            # that sat next to a Creative Commons Attribution phrase.
            spelled = _spelled_creative_commons_code(raw or "")
            if spelled in _OPEN_RESTRICTED:
                code = spelled
    if code == "cc0" or "cc0" in folded:
        # cc0_ng is the bioRxiv spelling of CC0.
        if code == "unknown":
            code = "cc0"
    if "publicdomain" in folded.replace("-", "") and code == "unknown":
        code = "public-domain"
    if code in _REDISTRIBUTABLE:
        return LicenseDecision(code, True, True)
    if code in _OPEN_RESTRICTED:
        return LicenseDecision(code, True, False)
    if code == "all-rights-reserved":
        return LicenseDecision(code, False, False)
    if source_open:
        return LicenseDecision("unknown", True, False)
    return LicenseDecision("unknown", False, False)


def stricter(left: LicenseDecision, right: LicenseDecision) -> LicenseDecision:
    """Keep the decision that copies less."""
    if not left.keep or not right.keep:
        code = left.code if left.code != "unknown" else right.code
        return LicenseDecision(code, False, False)
    if left.redistributable and not right.redistributable:
        return right
    if right.redistributable and not left.redistributable:
        return left
    return left if left.code != "unknown" else right


def license_allows_full_text(raw: str | None, code: str | None = None) -> bool:
    """True only for CC-BY, CC-BY-SA, CC0, and public domain.

    Unknown or missing values are not allowed. NC, ND, NonCommercial, and
    NoDerivatives wording is never allowed. When both a raw string and a
    stored code are present, the stricter classification wins.
    """
    raw_text = (raw or "").strip()
    code_text = (code or "").strip()
    if raw_text:
        decision = classify_license(raw_text, source_open=False)
        return decision.code in FULL_TEXT_CODES and decision.redistributable
    if not code_text:
        return False
    folded_code = code_text.casefold().replace("_", "-")
    if folded_code in FULL_TEXT_CODES:
        return True
    decision = classify_license(code_text, source_open=False)
    return decision.code in FULL_TEXT_CODES and decision.redistributable


def _corpus_row_for_paper(session: Session, paper) -> object | None:
    from publicpapers.models import CorpusPaper

    clauses = [CorpusPaper.paper_id == paper.id]
    if paper.doi:
        clauses.append(CorpusPaper.doi == paper.doi)
    if paper.pmcid:
        clauses.append(CorpusPaper.pmcid == paper.pmcid)
    return session.execute(
        select(CorpusPaper.license, CorpusPaper.license_code)
        .where(or_(*clauses))
        .limit(1)
    ).first()


def paper_license_override_allowed(session: Session, paper_id: str) -> bool | None:
    from publicpapers.models import PaperLicenseOverride

    row = session.get(PaperLicenseOverride, paper_id)
    if row is None:
        return None
    return bool(row.allowed)


def paper_may_show_full_text(session: Session, paper) -> bool:
    """Whether this paper's stored full text may be displayed or redistributed.

    An admin override wins. Otherwise the intake license must allow display.
    When a corpus row exists, that record must also allow display. Unknown or
    missing licenses are not allowed.
    """
    if paper is None:
        return False
    override = paper_license_override_allowed(session, paper.id)
    if override is not None:
        return override
    if not license_allows_full_text(getattr(paper, "license", None)):
        return False
    corpus = _corpus_row_for_paper(session, paper)
    if corpus is None:
        return True
    corpus_license, corpus_code = corpus
    return license_allows_full_text(corpus_license, corpus_code)


def paper_license_records(session: Session, paper) -> dict[str, str | None]:
    """License strings from the intake and corpus rows, for operator reports."""
    corpus = _corpus_row_for_paper(session, paper)
    corpus_license = None
    corpus_code = None
    if corpus is not None:
        corpus_license, corpus_code = corpus
    return {
        "intake_license": getattr(paper, "license", None),
        "corpus_license": corpus_license,
        "corpus_license_code": corpus_code,
    }
