"""License classes for the corpus.

CC-BY, CC-BY-SA, CC0, and public domain may be copied into the private corpus
bucket. CC-BY-NC and CC-BY-ND stay in the index with a source link; the full
text is not copied. Anything that is not openly readable is dropped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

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

_REDISTRIBUTABLE = {"cc-by", "cc-by-sa", "cc0"}
_OPEN_RESTRICTED = {"cc-by-nc", "cc-by-nd", "cc-by-nc-nd", "cc-by-nc-sa", "tdm"}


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
    if code == "cc0" or "cc0" in folded:
        # cc0_ng is the bioRxiv spelling of CC0.
        if code == "unknown":
            code = "cc0"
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
