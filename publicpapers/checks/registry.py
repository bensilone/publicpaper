"""Compare a printed trial with the public ClinicalTrials.gov record.

The lookup is read-only. A timeout or a missing field is not applicable.
It is not a failed check and it does not raise.
"""

from __future__ import annotations

import re
from decimal import Decimal

import httpx

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.rounding import as_printed, meets_printed
from publicpapers.labels import (
    CONSISTENT,
    NOT_APPLICABLE,
    REGISTRY_ARM_MISMATCH,
    REGISTRY_ENROLLMENT_MISMATCH,
    REGISTRY_OUTCOME_MISMATCH,
)

_NCT = re.compile(r"\b(NCT\d{8})\b", re.IGNORECASE)
_STUDY_URL = "https://clinicaltrials.gov/api/v2/studies/{nct_id}"
_TIMEOUT = 8.0

_ACTUAL = {"actual", "enrolled", "randomized", "randomised", "analysed", "analyzed"}
_ANTICIPATED = {"anticipated", "planned", "expected", "target", "prospective"}


def nct_ids(text: str) -> list[str]:
    """NCT identifiers in printed order, without duplicates."""
    found: list[str] = []
    for match in _NCT.finditer(text or ""):
        nct = match.group(1).upper()
        if nct not in found:
            found.append(nct)
    return found


def normalize_trial(data: dict, item_kind: str | None) -> dict:
    if item_kind not in {None, "statistic", "table"}:
        raise ExtractionError(
            "bad_check",
            "trial_registry is for a statistic or a table in the paper, not a cited work.",
        )
    nct = data.get("nct_id")
    if not isinstance(nct, str) or not _NCT.fullmatch(nct.strip()):
        raise ExtractionError(
            "bad_nct_id",
            "nct_id must be a public identifier such as NCT01234567.",
        )
    out: dict = {"check": "trial_registry", "nct_id": nct.strip().upper()}
    for field in ("enrollment", "arm_count", "primary_outcome_count"):
        if data.get(field) not in (None, ""):
            out[field] = as_printed(data.get(field), field)
    kind = data.get("enrollment_type")
    if kind not in (None, ""):
        if not isinstance(kind, str):
            raise ExtractionError(
                "bad_enrollment_type",
                "enrollment_type must be actual or anticipated, or omit it.",
            )
        token = kind.strip().casefold()
        if token not in _ACTUAL | _ANTICIPATED:
            raise ExtractionError(
                "bad_enrollment_type",
                "enrollment_type must be actual or anticipated, or omit it.",
            )
        out["enrollment_type"] = "actual" if token in _ACTUAL else "anticipated"
    if not any(out.get(field) for field in ("enrollment", "arm_count", "primary_outcome_count")):
        raise ExtractionError(
            "incomplete",
            "Send the printed enrollment, arm count, or primary outcome count.",
        )
    return out


def fetch_study(nct_id: str, client: httpx.Client | None = None) -> tuple[bool, dict | None]:
    """Return (available, study). A network failure is available False.

    ``study`` is None when the registry has no record. The caller does not
    see the exception.
    """
    owns = client is None
    http = client or httpx.Client(timeout=_TIMEOUT)
    try:
        response = http.get(
            _STUDY_URL.format(nct_id=nct_id),
            headers={"User-Agent": "PublicPaper/0.1", "Accept": "application/json"},
            timeout=_TIMEOUT,
        )
    except httpx.HTTPError:
        return False, None
    finally:
        if owns:
            http.close()
    if response.status_code == 404:
        return True, None
    if response.status_code != 200:
        return False, None
    try:
        payload = response.json()
    except ValueError:
        return False, None
    if not isinstance(payload, dict):
        return False, None
    return True, parse_study(payload)


def parse_study(payload: dict) -> dict:
    protocol = payload.get("protocolSection") if isinstance(payload.get("protocolSection"), dict) else payload
    if not isinstance(protocol, dict):
        protocol = {}
    identity = protocol.get("identificationModule") if isinstance(protocol.get("identificationModule"), dict) else {}
    design = protocol.get("designModule") if isinstance(protocol.get("designModule"), dict) else {}
    info = design.get("enrollmentInfo") if isinstance(design.get("enrollmentInfo"), dict) else {}
    study = {
        "nct_id": str(identity.get("nctId") or "").upper(),
        "enrollment": _count(info.get("count")),
        "enrollment_type": str(info.get("type") or "").strip().upper(),
        "arm_count": None,
        "primary_outcome_count": None,
    }
    arms = protocol.get("armsInterventionsModule")
    if isinstance(arms, dict) and isinstance(arms.get("armGroups"), list):
        study["arm_count"] = len(arms["armGroups"])
    outcomes = protocol.get("outcomesModule")
    if isinstance(outcomes, dict) and isinstance(outcomes.get("primaryOutcomes"), list):
        study["primary_outcome_count"] = len(outcomes["primaryOutcomes"])
    return study


def _count(value: object) -> int | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _types_comparable(printed: str | None, registry: str) -> bool:
    """False when one side is prospective and the other is the count that happened."""
    if not printed:
        return True
    reg = (registry or "").casefold()
    reg_actual = "actual" in reg
    reg_anticipated = "antic" in reg or "expect" in reg or "estimat" in reg
    if printed == "actual" and reg_anticipated and not reg_actual:
        return False
    if printed == "anticipated" and reg_actual and not reg_anticipated:
        return False
    return True


def _meets_count(printed: str, registry: int) -> bool:
    point = Decimal(registry)
    return meets_printed(point, point, printed)


def trial_result(extraction: dict, available: bool, study: dict | None) -> tuple[str, dict]:
    evidence = {
        "check": "trial_registry",
        "nct_id": extraction.get("nct_id"),
        "enrollment": extraction.get("enrollment"),
        "enrollment_type": extraction.get("enrollment_type"),
        "arm_count": extraction.get("arm_count"),
        "primary_outcome_count": extraction.get("primary_outcome_count"),
    }
    if not available:
        return _na(evidence, "registry_unavailable", "The public trial registry did not answer.")
    if not study:
        return _na(evidence, "registry_not_found", "The public trial registry has no record for this identifier.")
    failures: list[tuple[str, str]] = []
    checked = 0
    enrollment = extraction.get("enrollment")
    if enrollment:
        evidence["registry_enrollment"] = study.get("enrollment")
        evidence["registry_enrollment_type"] = study.get("enrollment_type") or None
        if study.get("enrollment") is None or not _types_comparable(
            extraction.get("enrollment_type"), str(study.get("enrollment_type") or "")
        ):
            pass
        else:
            checked += 1
            if not _meets_count(enrollment, int(study["enrollment"])):
                failures.append(
                    (
                        REGISTRY_ENROLLMENT_MISMATCH,
                        f"printed enrollment {enrollment} does not match the registry count {study['enrollment']}",
                    )
                )
    for printed_key, registry_key, evidence_key, label, noun in (
        ("arm_count", "arm_count", "registry_arms", REGISTRY_ARM_MISMATCH, "arm count"),
        (
            "primary_outcome_count",
            "primary_outcome_count",
            "registry_outcomes",
            REGISTRY_OUTCOME_MISMATCH,
            "primary outcome count",
        ),
    ):
        printed = extraction.get(printed_key)
        if not printed:
            continue
        registry = study.get(registry_key)
        evidence[evidence_key] = registry
        if registry is None:
            continue
        checked += 1
        if not _meets_count(printed, int(registry)):
            failures.append((label, f"printed {noun} {printed} does not match the registry count {registry}"))
    if checked == 0:
        return _na(
            evidence,
            "nothing_comparable",
            "The registry record has no field that can be compared with the printed numbers.",
        )
    if failures:
        evidence["summary"] = "Recomputed against the public trial registry: " + "; ".join(
            sentence for _label, sentence in failures
        ) + "."
        evidence["consistent"] = False
        return failures[0][0], evidence
    evidence["summary"] = "The printed trial numbers match the public registry record."
    evidence["consistent"] = True
    return CONSISTENT, evidence


def trial_outcome(extraction: dict, client: httpx.Client | None = None) -> tuple[str, dict]:
    try:
        available, study = fetch_study(str(extraction.get("nct_id") or ""), client)
    except Exception:
        available, study = False, None
    return trial_result(extraction, available, study)


def _na(evidence: dict, reason: str, summary: str) -> tuple[str, dict]:
    evidence["reason"] = reason
    evidence["summary"] = summary
    return NOT_APPLICABLE, evidence

