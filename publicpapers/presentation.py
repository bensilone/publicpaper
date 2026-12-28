"""Presentation helpers for public findings pages.

These functions group and phrase already-confirmed results. They do not
change consensus thresholds, FLAG_LABELS, trust weights, or scoring.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from publicpapers.labels import (
    FINDING_TIER_CITATION_NOTE,
    FINDING_TIER_CONSISTENT,
    FINDING_TIER_SUBSTANTIVE,
    LABEL_DETAIL,
    finding_summary,
    finding_tier,
    label_text,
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

_TABLE_CAPTION = re.compile(r"^(?:table|tab\.?)\s*[0-9ivxlcdm]+\b", re.I)
_SEPARATOR_CELL = re.compile(r"^:?-{3,}:?$")
_NUMERIC_CELL = re.compile(
    r"^[<>≤≥]=?\s*[+\-−]?\s*(?:\d+(?:[.,]\d+)?|\.\d+)(?:\s*[eE][+\-]?\d+)?%?$"
    r"|^[+\-−]?\s*(?:\d+(?:[.,]\d+)?|\.\d+)\s*%?$"
)
_SNIPPET_LIMIT = 140


def paper_lookup_href(*, doi: str | None = None, pmcid: str | None = None) -> str:
    """Public paper detail URL. Prefer DOI, then PMCID."""
    cleaned_doi = (doi or "").strip()
    if cleaned_doi:
        return f"/lookup?doi={quote(cleaned_doi, safe='/')}"
    cleaned_pmcid = (pmcid or "").strip()
    if cleaned_pmcid:
        return f"/lookup?pmcid={quote(cleaned_pmcid, safe='')}"
    return "/lookup"


def top_finding_label(presented: dict) -> str:
    """One high-level outcome label for a compact findings feed."""
    for key in ("substantive", "citation_notes"):
        rows = presented.get(key) or []
        if not rows:
            continue
        row = rows[0] if isinstance(rows[0], dict) else {}
        text = str(row.get("label_text") or "").strip()
        if text:
            return text
        label = str(row.get("label") or "").strip()
        if label:
            return label_text(label)
    return ""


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


def quote_snippet(text: str | None, limit: int = _SNIPPET_LIMIT) -> str:
    """Short single-line excerpt for a collapsed finding summary."""
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    clipped = cleaned[: limit - 1].rsplit(" ", 1)[0].rstrip()
    return (clipped or cleaned[: limit - 1]) + "…"


def table_summary_line(table: dict | None, limit: int = _SNIPPET_LIMIT) -> str:
    """Caption or title line shown on a collapsed table finding."""
    if not table:
        return ""
    caption = " ".join(str(table.get("caption") or "").split())
    if caption:
        return quote_snippet(caption, limit)
    headers = [str(cell).strip() for cell in table.get("headers") or [] if str(cell).strip()]
    if headers:
        return quote_snippet(" · ".join(headers), limit)
    rows = table.get("rows") or []
    if rows:
        first = [str(cell).strip() for cell in rows[0] if str(cell).strip()]
        if first:
            return quote_snippet(" · ".join(first), limit)
    return ""


def parse_pipe_table(text: str | None) -> dict | None:
    """Parse stored pipe-delimited table text into caption, headers, rows, and notes.

    Returns None when the text does not look like a table, so callers can fall
    back to the original quote.
    """
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned or "|" not in cleaned:
        return None
    if "\n" in cleaned:
        parsed = _parse_multiline_table(cleaned)
        if parsed is not None:
            return parsed
    return _parse_inline_table(cleaned)


def decorate_finding_display(finding: dict) -> dict:
    """Attach table structure and a short snippet used by public finding pages."""
    row = finding
    quote = str(row.get("quote") or "")
    kind = str(row.get("kind") or "")
    table = parse_pipe_table(quote) if kind == "table" else None
    row["table"] = table
    if table:
        row["snippet"] = table_summary_line(table) or quote_snippet(quote)
    elif not row.get("snippet"):
        row["snippet"] = quote_snippet(quote)
    if not row.get("summary"):
        evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
        summary = evidence.get("summary") if isinstance(evidence.get("summary"), str) else ""
        row["summary"] = summary or LABEL_DETAIL.get(str(row.get("label") or ""), "")
    return row


def _parse_multiline_table(text: str) -> dict | None:
    lines = [line.strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    pipe_indexes = [index for index, line in enumerate(lines) if "|" in line]
    if not pipe_indexes:
        return None
    start, end = pipe_indexes[0], pipe_indexes[-1]
    caption_lines = lines[:start]
    notes: list[str] = []
    raw_rows: list[list[str]] = []
    for line in lines[start : end + 1]:
        if "|" not in line:
            notes.append(line)
            continue
        cells = _split_pipe_cells(line)
        if _is_separator_row(cells):
            continue
        raw_rows.append(cells)
    notes.extend(lines[end + 1 :])
    return _assemble_table(caption_lines, raw_rows, notes)


def _parse_inline_table(text: str) -> dict | None:
    flat = " ".join(text.split())
    if flat.count("|") < 2:
        return None
    parts = _split_pipe_cells(flat)
    if len(parts) < 4:
        return None
    caption_lines: list[str] = []
    cells = parts
    notes: list[str] = []
    peeled = False
    if _looks_like_caption(parts[0]) and len(parts) >= 5:
        caption_lines = [parts[0]]
        cells = parts[1:]
        peeled = True
    cells, trailing = _split_trailing_note(cells)
    if trailing:
        notes.append(trailing)
    width = _infer_inline_width(cells)
    if (width is None or len(cells) % width != 0) and not peeled and len(parts) >= 5:
        caption_lines = [parts[0]]
        cells = parts[1:]
        cells, trailing = _split_trailing_note(cells)
        notes = [trailing] if trailing else []
        width = _infer_inline_width(cells)
    if width is None:
        return None
    if len(cells) % width != 0:
        return None
    raw_rows = [cells[index : index + width] for index in range(0, len(cells), width)]
    if len(raw_rows) < 2:
        return None
    return _assemble_table(caption_lines, raw_rows, notes)


def _assemble_table(
    caption_lines: list[str],
    raw_rows: list[list[str]],
    notes: list[str],
) -> dict | None:
    rows = [row for row in raw_rows if any(cell.strip() for cell in row)]
    if not rows:
        return None
    width = max(len(row) for row in rows)
    if width < 2:
        return None
    aligned = [_align_row(row, width, rows) for row in rows]
    if _looks_like_header(aligned[0]) and len(aligned) >= 2:
        headers = aligned[0]
        body = aligned[1:]
    elif _looks_like_header(aligned[0]) and caption_lines:
        headers = aligned[0]
        body = []
    else:
        headers = []
        body = aligned
    if not headers and not body:
        return None
    caption = _format_caption(caption_lines)
    table = {
        "caption": caption,
        "headers": headers,
        "rows": body,
        "notes": [note for note in notes if note],
    }
    table["summary"] = table_summary_line(table)
    return table


def _format_caption(lines: list[str]) -> str:
    cleaned = [" ".join(line.split()) for line in lines if line.strip()]
    if not cleaned:
        return ""
    if len(cleaned) >= 2 and _TABLE_CAPTION.match(cleaned[0]):
        return f"{cleaned[0]} — {' '.join(cleaned[1:])}"
    return " ".join(cleaned)


def _split_pipe_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(_SEPARATOR_CELL.fullmatch(cell or "") for cell in cells)


def _looks_like_caption(text: str) -> bool:
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return False
    if _TABLE_CAPTION.match(cleaned):
        return True
    words = cleaned.split()
    return len(words) >= 3 and len(cleaned) >= 18 and not _looks_numeric(cleaned)


def _looks_numeric(cell: str) -> bool:
    cleaned = (cell or "").strip()
    if not cleaned:
        return False
    return _NUMERIC_CELL.match(cleaned) is not None


def _looks_like_header(cells: list[str]) -> bool:
    nonempty = [cell for cell in cells if cell.strip()]
    if len(nonempty) < 2:
        return False
    numeric = sum(1 for cell in nonempty if _looks_numeric(cell))
    return numeric == 0


def _infer_inline_width(cells: list[str]) -> int | None:
    count = len(cells)
    best: tuple[int, int] | None = None
    for width in range(2, min(16, count // 2) + 1):
        if count % width != 0:
            continue
        rows = [cells[index : index + width] for index in range(0, count, width)]
        score = 0
        if _looks_like_header(rows[0]):
            score += 3
        type_matches = 0
        type_total = 0
        for column in range(width):
            values = [row[column] for row in rows[1:] if column < len(row)]
            flags = [_looks_numeric(value) for value in values if value]
            if len(flags) >= 2:
                type_total += 1
                if all(flags) or not any(flags):
                    type_matches += 1
        score += type_matches
        score += min(len(rows), 6)
        candidate = (score, width)
        if best is None or candidate > best:
            best = candidate
    return None if best is None else best[1]


def _split_trailing_note(cells: list[str]) -> tuple[list[str], str]:
    if not cells:
        return cells, ""
    last = cells[-1]
    match = re.match(
        r"^([<>≤≥+\-−]?\s*(?:\d+(?:[.,]\d+)?|\.\d+)\S*)\s+([A-Z].{20,})$",
        last,
    )
    if not match:
        return cells, ""
    trimmed = list(cells)
    trimmed[-1] = match.group(1)
    return trimmed, match.group(2)


def _align_row(row: list[str], width: int, rows: list[list[str]]) -> list[str]:
    if len(row) == width:
        return row
    if len(row) > width:
        return row[:width]
    pad = width - len(row)
    left = ([""] * pad) + row
    right = row + ([""] * pad)
    if _row_alignment_score(left, rows, width) >= _row_alignment_score(right, rows, width):
        return left
    return right


def _row_alignment_score(row: list[str], rows: list[list[str]], width: int) -> int:
    score = 0
    full_rows = [candidate for candidate in rows if len(candidate) == width]
    if not full_rows:
        return 0
    for column in range(width):
        expected_numeric = _column_prefers_numeric(full_rows, column)
        value = row[column] if column < len(row) else ""
        if not value:
            continue
        if expected_numeric is None:
            continue
        if _looks_numeric(value) == expected_numeric:
            score += 1
        else:
            score -= 1
    return score


def _column_prefers_numeric(rows: list[list[str]], column: int) -> bool | None:
    flags = []
    for row in rows:
        if column >= len(row):
            continue
        value = row[column].strip()
        if not value:
            continue
        flags.append(_looks_numeric(value))
    if len(flags) < 2:
        return None
    if all(flags):
        return True
    if not any(flags):
        return False
    return None


def present_findings(findings: list[dict]) -> dict:
    """Split confirmed findings into presentation tiers and check-type groups."""
    rows = []
    for finding in findings:
        row = decorate_finding_display(dict(finding))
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
