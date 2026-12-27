"""Presentation helpers for public findings pages.

These functions group and phrase already-confirmed results. They do not
change consensus thresholds, FLAG_LABELS, trust weights, or scoring.
"""

from __future__ import annotations

import re

from publicpapers.labels import (
    FINDING_TIER_CITATION_NOTE,
    FINDING_TIER_CONSISTENT,
    FINDING_TIER_SUBSTANTIVE,
    finding_summary,
    finding_tier,
)

_LEADING_ABSTRACT = re.compile(r"^\s*abstract(?:\s*:\s*|\s+)", re.I)

_CHECK_TYPE_ORDER = (
    "statistics",
    "tables",
    "code",
    "references",
    "publisher_notices",
    "other",
)
_CHECK_TYPE_TITLES = {
    "statistics": "Statistics",
    "tables": "Tables",
    "code": "Code",
    "references": "References",
    "publisher_notices": "Publisher notices",
    "other": "Other checks",
}


def strip_leading_abstract_heading(text: str | None) -> str:
    """Drop a redundant leading Abstract heading from stored abstract text."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    stripped = _LEADING_ABSTRACT.sub("", cleaned, count=1).strip()
    return stripped or cleaned


def check_type_key(finding: dict) -> str:
    kind = str(finding.get("kind") or "")
    check = str(finding.get("check") or "")
    label = str(finding.get("label") or "")
    if kind == "reference" or check == "reference":
        return "references"
    if kind == "table":
        return "tables"
    if kind == "code_consistency" or check == "code_consistency":
        return "code"
    if check == "editorial_notice" or label.startswith("publisher_"):
        return "publisher_notices"
    if kind in {"statistic", ""}:
        return "statistics"
    return "other"


def check_group_heading(
    title: str,
    *,
    substantive: int,
    citation_notes: int,
    consistent: int,
) -> str:
    parts = [title]
    if substantive == 1:
        parts.append("1 flag")
    elif substantive > 1:
        parts.append(f"{substantive} flags")
    if citation_notes == 1:
        parts.append("1 note")
    elif citation_notes > 1:
        parts.append(f"{citation_notes} notes")
    if consistent:
        parts.append(f"{consistent} consistent")
    return " · ".join(parts)


def _tier_of(finding: dict) -> str:
    tier = finding.get("tier")
    if isinstance(tier, str) and tier:
        return tier
    return finding_tier(str(finding.get("label") or ""))


def present_findings(findings: list[dict]) -> dict:
    """Split confirmed findings into presentation tiers and check-type groups."""
    rows = []
    for finding in findings:
        row = dict(finding)
        row["tier"] = _tier_of(row)
        rows.append(row)
    substantive = [row for row in rows if row["tier"] == FINDING_TIER_SUBSTANTIVE]
    citation_notes = [row for row in rows if row["tier"] == FINDING_TIER_CITATION_NOTE]
    consistent = [row for row in rows if row["tier"] == FINDING_TIER_CONSISTENT]
    grouped: dict[str, dict] = {}
    for row in rows:
        if row["tier"] not in {
            FINDING_TIER_SUBSTANTIVE,
            FINDING_TIER_CITATION_NOTE,
            FINDING_TIER_CONSISTENT,
        }:
            continue
        key = check_type_key(row)
        group = grouped.get(key)
        if group is None:
            group = {
                "key": key,
                "title": _CHECK_TYPE_TITLES.get(key, "Other checks"),
                "substantive": [],
                "citation_notes": [],
                "consistent": [],
            }
            grouped[key] = group
        if row["tier"] == FINDING_TIER_SUBSTANTIVE:
            group["substantive"].append(row)
        elif row["tier"] == FINDING_TIER_CITATION_NOTE:
            group["citation_notes"].append(row)
        else:
            group["consistent"].append(row)
    check_groups = []
    for key in _CHECK_TYPE_ORDER:
        group = grouped.get(key)
        if group is None:
            continue
        group["substantive_count"] = len(group["substantive"])
        group["citation_note_count"] = len(group["citation_notes"])
        group["consistent_count"] = len(group["consistent"])
        group["heading"] = check_group_heading(
            group["title"],
            substantive=group["substantive_count"],
            citation_notes=group["citation_note_count"],
            consistent=group["consistent_count"],
        )
        check_groups.append(group)
    return {
        "findings": rows,
        "substantive": substantive,
        "citation_notes": citation_notes,
        "consistent": consistent,
        "substantive_count": len(substantive),
        "citation_note_count": len(citation_notes),
        "consistent_count": len(consistent),
        "summary": finding_summary(
            substantive=len(substantive),
            citation_notes=len(citation_notes),
        ),
        "check_groups": check_groups,
    }
