"""Percentages and participant-flow arithmetic.

A printed percent is compared with 100 × count / total. A printed total is
compared with the sum of the printed parts. Each input and each result may
move inside its own rounding bin. The outcome is inconsistent only when no
combination inside those bins reconciles.
"""

from __future__ import annotations

from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported
from publicpapers.checks.rounding import as_location, as_printed, meets_printed, printed_bin, quotient_image, scale_image, sum_image
from publicpapers.checks.truncation import agrees_with_printed, mark_truncation, percent_exact
from publicpapers.labels import CONSISTENT, INCONSISTENT, NOT_APPLICABLE

_HUNDRED = Decimal(100)


def _rows(value: object) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise ExtractionError("bad_rows", "rows is a list of count and percent objects.")
    if len(value) > 40:
        raise ExtractionError("bad_rows", "Send at most 40 rows.")
    rows = []
    for row in value:
        if not isinstance(row, dict):
            raise ExtractionError("bad_rows", "Each row is an object with count and, when printed, percent.")
        count = as_printed(row.get("count"), "count")
        percent = row.get("percent")
        item = {"count": count}
        if percent not in (None, ""):
            item["percent"] = as_printed(percent, "percent")
        rows.append(item)
    return rows


def normalize_pct(data: dict, item_kind: str | None) -> dict:
    if item_kind == "reference":
        raise ExtractionError("bad_check", "pct_count is for a statistic or a table, not a reference.")
    location = as_location(data.get("location"))
    if isinstance(data.get("rows"), list):
        rows = _rows(data.get("rows"))
    else:
        rows = [{"count": as_printed(data.get("count"), "count")}]
        if data.get("percent") not in (None, ""):
            rows[0]["percent"] = as_printed(data.get("percent"), "percent")
    total = data.get("total")
    out: dict = {"check": "pct_count", "location": location, "rows": rows}
    if total not in (None, ""):
        out["total"] = as_printed(total, "total")
    if "total" not in out and not any("percent" in row for row in rows):
        raise ExtractionError(
            "incomplete",
            "A percent check needs total, or rows that print both a count and a percent.",
        )
    if any("percent" in row for row in rows) and "total" not in out:
        raise ExtractionError("incomplete", "A printed percent needs the total it was taken from.")
    return out


def normalize_flow(data: dict, item_kind: str | None) -> dict:
    if item_kind == "reference":
        raise ExtractionError("bad_check", "flow_count is for a statistic or a table, not a reference.")
    location = as_location(data.get("location"))
    relations = data.get("relations") or []
    sums = data.get("sums") or []
    if not isinstance(relations, list) or not isinstance(sums, list):
        raise ExtractionError("incomplete", "relations and sums must be lists.")
    clean_relations = []
    for relation in relations:
        if not isinstance(relation, dict):
            raise ExtractionError("bad_relations", "Each relation has count, percent, and of.")
        clean_relations.append(
            {
                "count": as_printed(relation.get("count"), "count"),
                "percent": as_printed(relation.get("percent"), "percent"),
                "of": as_printed(relation.get("of"), "of"),
            }
        )
    clean_sums = []
    for group in sums:
        if not isinstance(group, dict):
            raise ExtractionError("bad_sums", "Each sum has parts and total.")
        parts = group.get("parts")
        if not isinstance(parts, list) or len(parts) < 2:
            raise ExtractionError("bad_sums", "parts lists at least two printed counts.")
        clean_sums.append(
            {
                "parts": [as_printed(part, "parts") for part in parts],
                "total": as_printed(group.get("total"), "total"),
            }
        )
    if not clean_relations and not clean_sums:
        return {"check": "flow_count", "location": location, "relations": [], "sums": []}
    return {
        "check": "flow_count",
        "location": location,
        "relations": clean_relations,
        "sums": clean_sums,
    }


def _count_span(raw: str) -> tuple[Decimal, Decimal]:
    """An integer count is that integer. A printed decimal keeps its rounding bin.

    printed_bin("43") is [42.5, 43.5). 43.5/47 is about 92.55, which meets a
    printed 92.5 even though 43/47 is 91.5. Only a count the paper rounded
    deserves that bin.
    """
    if "." not in raw:
        value = parse_reported(raw)
        return value, value
    return printed_bin(raw)


def _percent_image(count: str, total: str) -> tuple[Decimal, Decimal] | None:
    ratio = quotient_image(_count_span(count), _count_span(total))
    if ratio is None:
        return None
    return scale_image(ratio, _HUNDRED)


def pct_result(extraction: dict) -> tuple[str, dict]:
    rows = extraction.get("rows") or []
    total = extraction.get("total")
    if not rows:
        return NOT_APPLICABLE, {"check": "pct_count", "reason": "no rows", "summary": "No counts were sent."}
    failures: list[str] = []
    checked = 0
    used_truncation = False
    if total not in (None, ""):
        for row in rows:
            percent = row.get("percent")
            if not percent:
                continue
            image = _percent_image(row["count"], total)
            checked += 1
            agreed = False
            if image is not None:
                agreed, truncated = agrees_with_printed(
                    image[0], image[1], percent, percent_exact(row["count"], total)
                )
                used_truncation = used_truncation or truncated
            if not agreed:
                failures.append(f"{percent}% of {total} does not meet count {row['count']}")
        if len(rows) >= 2:
            image = sum_image([_count_span(row["count"]) for row in rows])
            checked += 1
            if not meets_printed(image[0], image[1], str(total)):
                failures.append(f"the counts do not sum to {total}")
    percents = [row["percent"] for row in rows if row.get("percent")]
    if len(percents) >= 2:
        image = sum_image([printed_bin(percent) for percent in percents])
        checked += 1
        if not meets_printed(image[0], image[1], "100"):
            failures.append("the printed percentages do not sum to 100")
    if checked == 0:
        return NOT_APPLICABLE, {
            "check": "pct_count",
            "reason": "nothing to recompute",
            "summary": "The extraction has no percentage or total to recompute.",
        }
    summary = "Recomputed percentages and totals from the printed counts."
    if failures:
        summary = "Recomputed percentages: " + "; ".join(failures) + "."
    evidence = {
        "check": "pct_count",
        "consistent": not failures,
        "total": total,
        "summary": summary,
    }
    if not failures and used_truncation:
        mark_truncation(evidence)
    return (INCONSISTENT if failures else CONSISTENT), evidence


def flow_result(extraction: dict) -> tuple[str, dict]:
    relations = extraction.get("relations") or []
    sums = extraction.get("sums") or []
    if not relations and not sums:
        return NOT_APPLICABLE, {
            "check": "flow_count",
            "reason": "nothing to recompute",
            "summary": "The extraction has no flow relation or subgroup sum.",
        }
    failures: list[str] = []
    used_truncation = False
    for relation in relations:
        image = _percent_image(relation["count"], relation["of"])
        agreed = False
        if image is not None:
            agreed, truncated = agrees_with_printed(
                image[0],
                image[1],
                relation["percent"],
                percent_exact(relation["count"], relation["of"]),
            )
            used_truncation = used_truncation or truncated
        if not agreed:
            failures.append(
                f"{relation['count']} is not {relation['percent']}% of {relation['of']}"
            )
    for group in sums:
        image = sum_image([_count_span(part) for part in group["parts"]])
        if not meets_printed(image[0], image[1], group["total"]):
            shown = " + ".join(group["parts"])
            failures.append(f"{shown} does not sum to {group['total']}")
    summary = "Recomputed the flow counts from the printed figures."
    if failures:
        summary = "Recomputed flow: " + "; ".join(failures) + "."
    evidence = {
        "check": "flow_count",
        "consistent": not failures,
        "summary": summary,
    }
    if not failures and used_truncation:
        mark_truncation(evidence)
    return (INCONSISTENT if failures else CONSISTENT), evidence
