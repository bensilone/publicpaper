"""Hidden test items with known extractions.

These are original arithmetic examples, not papers, and they are never public.
Assignment mixes them in so a contributor's weight can depend on accuracy.
The answer key is stored on the item and is not part of any API response.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.special import student_t_two_tailed
from publicpapers.labels import CONSISTENT, FLAG_LABELS


def _p_string(statistic: float, df: int, places: int = 3) -> str:
    p = student_t_two_tailed(statistic, df)
    text = format(p, f".{places + 8}f")
    quant = Decimal(10) ** -places
    rounded = Decimal(text).quantize(quant, rounding=ROUND_HALF_UP)
    return format(rounded, f".{places}f")


def calibration_specs() -> list[dict]:
    consistent_p = _p_string(2.10, 18, 3)
    consistent_text = f"The contrast was t(18) = 2.10, p = {consistent_p} in the reported test."
    consistent_extraction = {
        "check": "pvalue",
        "test": "t",
        "statistic": "2.10",
        "df": 18,
        "p": consistent_p,
        "comparison": "=",
        "tails": 2,
    }
    # Planting refuses to ship a "consistent" item whose recomputation disagrees.
    label, _ = pvalue_result(consistent_extraction)
    if label != CONSISTENT:
        raise RuntimeError("calibration p-value does not round back to the printed p")
    mismatch_extraction = {
        "check": "pvalue",
        "test": "t",
        "statistic": "4.00",
        "df": 18,
        "p": ".80",
        "comparison": "=",
        "tails": 2,
    }
    mismatch_label, _ = pvalue_result(mismatch_extraction)
    if mismatch_label not in FLAG_LABELS:
        raise RuntimeError("calibration mismatch item did not flag")
    return [
        {
            "kind": "statistic",
            "text": "The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
            "answer_key": {"check": "grim", "mean": "5.20", "n": 10},
        },
        {
            "kind": "statistic",
            "text": "The treated group had a mean score of 5.23 (N = 10) on the integer scale.",
            "answer_key": {"check": "grim", "mean": "5.23", "n": 10},
        },
        {
            "kind": "statistic",
            "text": consistent_text,
            "answer_key": consistent_extraction,
        },
        {
            "kind": "statistic",
            "text": "The contrast was t(18) = 4.00, p = .80 in the first analysis.",
            "answer_key": mismatch_extraction,
        },
    ]
