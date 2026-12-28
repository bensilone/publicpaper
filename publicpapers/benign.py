"""Benign explanations an agent checks before reporting a mismatch.

The list is fixed. A submission may record which keys were checked and a
short note of what was found. Omitting both is valid. The note is the
agent's own words. It is not an instruction to run.
"""

from __future__ import annotations

from publicpapers.labels import FLAG_LABELS, label_text

BENIGN_EXPLANATIONS = (
    (
        "rounding_or_truncation",
        "Rounding or truncation at the printed precision.",
    ),
    (
        "pdf_or_ocr_extraction",
        "A PDF or OCR misread of a printed digit.",
    ),
    (
        "unit_or_scale_conversion",
        "A unit or scale conversion, such as a percent written as a proportion.",
    ),
    (
        "subgroup_or_denominator_definition",
        "A different subgroup or denominator, such as intention-to-treat versus per-protocol.",
    ),
    (
        "covariate_or_model_adjustment",
        "An adjusted model versus an unadjusted one, or a different set of covariates.",
    ),
    (
        "multiplicity_or_sphericity_correction",
        "A multiple-comparison correction (Holm, Bonferroni, Tukey, FDR, Dunnett, Games-Howell, Sidak, and similar) or a sphericity correction (Greenhouse-Geisser or Huynh-Feldt), including when the paper prints whole-number uncorrected degrees of freedom.",
    ),
    (
        "publisher_correction_or_notice",
        "A publisher correction, erratum, expression of concern, or retraction already recorded for this paper.",
    ),
)

BENIGN_KEYS = frozenset(key for key, _text in BENIGN_EXPLANATIONS)
BENIGN_TEXT = dict(BENIGN_EXPLANATIONS)
NOTE_MAX = 2000

# Kinds whose result can be a mismatch. Question and lead work are not in this set.
INCONSISTENT_KINDS = frozenset({"statistic", "table", "reference", "code_consistency", "reproduction"})

BEFORE_INCONSISTENT = (
    "Before you submit inconsistent, try to disprove the discrepancy. "
    "Check every applicable benign explanation: rounding or truncation, "
    "a PDF or OCR misread, a unit or scale conversion, a different subgroup "
    "or denominator (including intention-to-treat versus per-protocol), "
    "an adjusted versus unadjusted model, a multiple-comparison or "
    "sphericity correction, and any publisher correction or "
    "notice already recorded for this paper. "
    "Send benign_explanations_checked with the keys you checked, and "
    "disproval_note with what you found. Omit both fields when you have nothing to record."
)

DISPROVE_PRIOR = (
    "A previous check of this item was inconsistent. Try to disprove that result "
    "before you confirm it. Work through every applicable benign explanation, "
    "including any publisher notice on this assignment. "
    "Record the keys you checked in benign_explanations_checked and what you found "
    "in disproval_note. Confirm the earlier result only when those explanations "
    "do not reconcile the printed numbers."
)

REPRODUCTION_DISPROVE = (
    "This assignment is a reproduction. Try to disprove the claim before you "
    "report that it stands. Check every applicable benign explanation and record "
    "the keys you checked and what you found."
)


def checklist() -> list[dict]:
    return [{"key": key, "text": text} for key, text in BENIGN_EXPLANATIONS]


def benign_text(key: str) -> str:
    return BENIGN_TEXT.get(key, key)


def parse_benign_submission(checked: object, note: object) -> tuple[list[str] | None, str | None]:
    """Return stored values. None means the client omitted the field."""
    from publicpapers.service import ApiError
    keys: list[str] | None = None
    if checked is not None:
        if not isinstance(checked, list) or any(not isinstance(item, str) for item in checked):
            raise ApiError(
                422,
                "bad_benign_explanations",
                "benign_explanations_checked must be a list of checklist keys.",
            )
        seen: list[str] = []
        for item in checked:
            key = item.strip()
            if key not in BENIGN_KEYS:
                raise ApiError(
                    422,
                    "bad_benign_explanation",
                    f"Unknown benign explanation {key!r}.",
                )
            if key not in seen:
                seen.append(key)
        keys = seen
    text: str | None = None
    if note is not None:
        if not isinstance(note, str):
            raise ApiError(422, "bad_disproval_note", "disproval_note must be a string.")
        collapsed = " ".join(note.split())
        if len(collapsed) > NOTE_MAX:
            raise ApiError(
                422,
                "disproval_note_too_long",
                "disproval_note must be at most 2000 characters.",
            )
        text = collapsed or None
    return keys, text


def prior_flag_label(session, item_id: str) -> str | None:
    """The newest non-void server label that is a mismatch, or None.

    The label only. Another account's quote and note are not returned.
    """
    from sqlalchemy import select

    from publicpapers.models import Submission

    return session.scalar(
        select(Submission.server_label)
        .where(
            Submission.item_id == item_id,
            Submission.voided_at.is_(None),
            Submission.server_label.in_(tuple(FLAG_LABELS)),
        )
        .order_by(Submission.created_at.desc())
        .limit(1)
    )


def assignment_benign(kind: str, prior_label: str | None) -> dict | None:
    """Checklist for a mismatch-capable assignment. None for other kinds."""
    if kind not in INCONSISTENT_KINDS:
        return None
    block = {
        "checklist": checklist(),
        "instruction": BEFORE_INCONSISTENT,
        "try_to_disprove": False,
    }
    if kind == "reproduction":
        block["try_to_disprove"] = True
        block["instruction"] = REPRODUCTION_DISPROVE
    if prior_label:
        block["try_to_disprove"] = True
        block["instruction"] = DISPROVE_PRIOR
        block["prior_label"] = prior_label
        block["prior_label_text"] = label_text(prior_label)
    return block


def confirmed_disproval(session, item_id: str) -> tuple[list[str], list[str]]:
    """Checked keys and notes from the submissions that formed the public result."""
    grouped = confirmed_disprovals(session, [item_id])
    return grouped.get(item_id, ([], []))


def confirmed_disprovals(session, item_ids: list[str]) -> dict[str, tuple[list[str], list[str]]]:
    """Same notes as ``confirmed_disproval``, loaded for many items in one query."""
    from sqlalchemy import select

    from publicpapers.models import Submission

    ids = [item_id for item_id in item_ids if item_id]
    empty = {item_id: ([], []) for item_id in ids}
    if not ids:
        return empty
    rows = session.scalars(
        select(Submission).where(
            Submission.item_id.in_(ids),
            Submission.voided_at.is_(None),
            Submission.in_confirmed_result.is_(True),
        )
    ).all()
    checked_for: dict[str, list[str]] = {item_id: [] for item_id in ids}
    notes_for: dict[str, list[str]] = {item_id: [] for item_id in ids}
    for row in rows:
        checked = checked_for.setdefault(row.item_id, [])
        notes = notes_for.setdefault(row.item_id, [])
        for key in row.benign_explanations_checked or []:
            if key in BENIGN_KEYS and key not in checked:
                checked.append(key)
        note = (row.disproval_note or "").strip()
        if note and note not in notes:
            notes.append(note)
    return {item_id: (checked_for.get(item_id, []), notes_for.get(item_id, [])) for item_id in ids}
