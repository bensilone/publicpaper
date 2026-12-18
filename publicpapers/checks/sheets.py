"""Patterns in a public CSV or XLSX supplement.

The file is read and not stored. A column or row is reported only when the
same identity holds on enough distinct values. A labeled mean, total, or
unit conversion is left alone.
"""

from __future__ import annotations

import re
from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported
from publicpapers.checks.rounding import as_location
from publicpapers.checks.rng.sources import fetch_public_url, tables_from_payload
from publicpapers.labels import (
    COLUMN_OFFSET_DUPLICATE,
    COLUMN_SCALE_DUPLICATE,
    CONSISTENT,
    NOT_APPLICABLE,
    REPLICATE_MEAN_MATCH,
)

_MIN_ROWS = 8
_MIN_DISTINCT = 4
_SUMMARY = re.compile(
    r"\b(mean|average|avg|median|midpoint|total|sum|sd|std|se|sem|var|variance|percent|percentage|pct|ratio|fold|log|ln)\b",
    re.IGNORECASE,
)
_UNIT = re.compile(
    r"(?:^|[^a-z])(?:mg|kg|ug|µg|μg|ng|pg|g|mmol|umol|µmol|μmol|mol|ml|cm|mm|nm|lb|oz|inch|inches|gram|grams|liter|litre)(?:$|[^a-z])",
    re.IGNORECASE,
)
_UNIT_SCALES = {
    Decimal("10"),
    Decimal("100"),
    Decimal("1000"),
    Decimal("10000"),
    Decimal("1000000"),
    Decimal("0.1"),
    Decimal("0.01"),
    Decimal("0.001"),
    Decimal("0.0001"),
    Decimal("0.000001"),
    Decimal("2.54"),
    Decimal("2.2"),
    Decimal("28.35"),
}


def normalize_sheet(data: dict, item_kind: str | None) -> dict:
    if item_kind not in {None, "statistic", "table"}:
        raise ExtractionError(
            "bad_check",
            "sheet_pattern is for a statistic or a table, not a cited work.",
        )
    url = data.get("file_url")
    if not isinstance(url, str) or not url.strip().lower().startswith("https://"):
        raise ExtractionError(
            "bad_file_url",
            "file_url must be an https URL of the public CSV or XLSX file.",
        )
    columns = data.get("columns")
    clean: list[str] = []
    if columns not in (None, ""):
        if not isinstance(columns, list) or not columns:
            raise ExtractionError("bad_columns", "columns must be a list of header names, or omit it.")
        if len(columns) > 40:
            raise ExtractionError("bad_columns", "Send at most 40 column names.")
        for name in columns:
            if not isinstance(name, str) or not name.strip():
                raise ExtractionError("bad_columns", "Each column name must be a string.")
            clean.append(" ".join(name.split()))
    out = {
        "check": "sheet_pattern",
        "location": as_location(data.get("location")),
        "file_url": url.strip(),
    }
    if clean:
        out["columns"] = clean
    return out


def sheet_result(extraction: dict) -> tuple[str, dict]:
    evidence = {
        "check": "sheet_pattern",
        "location": extraction.get("location"),
        "file_url": extraction.get("file_url"),
    }
    try:
        payload = fetch_public_url(str(extraction.get("file_url") or ""))
    except ExtractionError:
        return _na(evidence, "source_unavailable", "The public supplement could not be read.")
    except Exception:
        return _na(evidence, "source_unavailable", "The public supplement could not be read.")
    tables = tables_from_payload(payload)
    if not tables:
        return _na(evidence, "not_a_table", "The public file is not a CSV or XLSX table.")
    wanted = [name.casefold() for name in extraction.get("columns") or []]
    for table in tables:
        found = pattern_in_table(table, wanted)
        if found is None:
            continue
        evidence["summary"] = found["summary"]
        evidence["columns"] = found.get("columns")
        evidence["consistent"] = False
        return found["label"], evidence
    if not any(_enough(table, wanted) for table in tables):
        return _na(
            evidence,
            "too_few_values",
            "The table does not have enough distinct numeric values to compare.",
        )
    evidence["summary"] = "The supplement has no mean-replicate or duplicate-column pattern."
    evidence["consistent"] = True
    return CONSISTENT, evidence


def pattern_in_table(rows: list[list[str]], columns: list[str] | None = None) -> dict | None:
    """The first mean, offset, or scale pattern, or None."""
    headers, body = _split_header(rows)
    if not body:
        return None
    indexes = _indexes(headers, columns or [])
    if len(indexes) < 2:
        return None
    mean = _mean_pattern(headers, body, indexes)
    if mean is not None:
        return mean
    duplicate = _duplicate_pattern(headers, body, indexes)
    if duplicate is not None:
        return duplicate
    return _row_mean(body)


def _enough(rows: list[list[str]], columns: list[str]) -> bool:
    headers, body = _split_header(rows)
    indexes = _indexes(headers, columns)
    if len(indexes) < 2:
        return False
    for left, right in _pairs(indexes):
        usable = sum(1 for row in body if _cell(row, left) is not None and _cell(row, right) is not None)
        if usable >= _MIN_ROWS:
            return True
    return False


def _split_header(rows: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    if not rows:
        return [], []
    if any(_parse(cell) is None and cell.strip() for cell in rows[0]):
        return rows[0], rows[1:]
    width = max(len(row) for row in rows)
    return [f"column {index + 1}" for index in range(width)], rows


def _indexes(headers: list[str], columns: list[str]) -> list[int]:
    if not columns:
        return list(range(len(headers)))
    wanted = {name.casefold() for name in columns}
    return [index for index, header in enumerate(headers) if header.casefold() in wanted]


def _parse(cell: str) -> Decimal | None:
    text = (cell or "").strip()
    if not text or text in {"NA", "NaN", "na", ".", "—", "-"}:
        return None
    try:
        return parse_reported(text)
    except ExtractionError:
        return None


def _cell(row: list[str], index: int) -> tuple[Decimal, str] | None:
    if index >= len(row):
        return None
    raw = row[index]
    value = _parse(raw)
    if value is None:
        return None
    return value, raw.strip()


def _pairs(indexes: list[int]):
    for left in range(len(indexes)):
        for right in range(left + 1, len(indexes)):
            yield indexes[left], indexes[right]


def _mean_pattern(headers: list[str], body: list[list[str]], indexes: list[int]) -> dict | None:
    if len(indexes) < 3:
        return None
    for left, right in _pairs(indexes):
        for derived in indexes:
            if derived in {left, right}:
                continue
            if _is_summary(headers[derived]):
                continue
            rows = []
            for row in body:
                a = _cell(row, left)
                b = _cell(row, right)
                c = _cell(row, derived)
                if a is None or b is None or c is None:
                    continue
                if not _is_mean(a[0], b[0], c[0]):
                    rows = []
                    break
                rows.append((a[0], b[0], c[0]))
            if _varied(rows):
                return {
                    "label": REPLICATE_MEAN_MATCH,
                    "columns": [headers[left], headers[right], headers[derived]],
                    "summary": (
                        f"{headers[derived]} is the mean of {headers[left]} and {headers[right]} "
                        f"on {len(rows)} rows."
                    ),
                }
    return None


def _is_mean(left: Decimal, right: Decimal, derived: Decimal) -> bool:
    """Exact mean. A value that only rounds to the mean is not a match."""
    return (left + right) / 2 == derived


def _varied(rows: list[tuple]) -> bool:
    if len(rows) < _MIN_ROWS:
        return False
    distinct = {tuple(row[:-1]) for row in rows}
    return len(distinct) >= _MIN_DISTINCT


def _duplicate_pattern(headers: list[str], body: list[list[str]], indexes: list[int]) -> dict | None:
    for left, right in _pairs(indexes):
        paired: list[tuple[Decimal, Decimal]] = []
        for row in body:
            a = _cell(row, left)
            b = _cell(row, right)
            if a is None or b is None:
                continue
            paired.append((a[0], b[0]))
        if len(paired) < _MIN_ROWS:
            continue
        if len({item[0] for item in paired}) < _MIN_DISTINCT:
            continue
        offset = _constant_offset(paired)
        if offset is not None and not (_is_summary(headers[left]) or _is_summary(headers[right])):
            return {
                "label": COLUMN_OFFSET_DUPLICATE,
                "columns": [headers[left], headers[right]],
                "summary": (
                    f"{headers[right]} is {headers[left]} plus {offset} on {len(paired)} rows."
                ),
            }
        scale = _constant_scale(paired)
        if (
            scale is not None
            and scale != 1
            and not _unit_conversion(headers[left], headers[right], scale)
            and not (_is_summary(headers[left]) or _is_summary(headers[right]))
        ):
            return {
                "label": COLUMN_SCALE_DUPLICATE,
                "columns": [headers[left], headers[right]],
                "summary": (
                    f"{headers[right]} is {headers[left]} times {scale} on {len(paired)} rows."
                ),
            }
    return None


def _constant_offset(pairs: list[tuple[Decimal, Decimal]]) -> Decimal | None:
    diffs = {right - left for left, right in pairs}
    if len(diffs) != 1:
        return None
    return diffs.pop()


def _constant_scale(pairs: list[tuple[Decimal, Decimal]]) -> Decimal | None:
    if any(left == 0 for left, _right in pairs):
        return None
    ratios = {right / left for left, right in pairs}
    if len(ratios) != 1:
        return None
    scale = ratios.pop()
    if scale == 0:
        return None
    return scale


def _is_summary(header: str) -> bool:
    return bool(_SUMMARY.search(header or ""))


def _unit_conversion(left: str, right: str, scale: Decimal) -> bool:
    if scale not in _UNIT_SCALES and -scale not in _UNIT_SCALES:
        return False
    return bool(_UNIT.search(left or "") or _UNIT.search(right or ""))


def _row_mean(body: list[list[str]]) -> dict | None:
    if len(body) > 40:
        return None
    parsed: list[list[tuple[Decimal, str] | None]] = []
    width = 0
    for row in body:
        cells = [_cell(row, index) if index < len(row) else None for index in range(len(row))]
        parsed.append(cells)
        width = max(width, len(cells))
    limit = min(len(parsed), 40)
    for left in range(limit):
        for right in range(left + 1, limit):
            for derived in range(limit):
                if derived in {left, right}:
                    continue
                matched: list[tuple[Decimal, Decimal, Decimal]] = []
                for index in range(width):
                    a = parsed[left][index] if index < len(parsed[left]) else None
                    b = parsed[right][index] if index < len(parsed[right]) else None
                    c = parsed[derived][index] if index < len(parsed[derived]) else None
                    if a is None or b is None or c is None:
                        continue
                    if not _is_mean(a[0], b[0], c[0]):
                        matched = []
                        break
                    matched.append((a[0], b[0], c[0]))
                if _varied(matched):
                    return {
                        "label": REPLICATE_MEAN_MATCH,
                        "columns": [],
                        "summary": (
                            f"Row {derived + 1} is the mean of rows {left + 1} and {right + 1} "
                            f"across {len(matched)} values."
                        ),
                    }
    return None


def _na(evidence: dict, reason: str, summary: str) -> tuple[str, dict]:
    evidence["reason"] = reason
    evidence["summary"] = summary
    return NOT_APPLICABLE, evidence
