"""Printed-number identities that do not need an outside record.

Each printed number stands for its rounding bin. A result is inconsistent
only when no value inside those bins satisfies the identity. Missing inputs
are not applicable. A rate printed above 1 and at most 100 is read as a
percent, so 90 and 90% are the same proportion as 0.90.
"""

from __future__ import annotations

from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported
from publicpapers.checks.rounding import as_location, as_printed, meets_printed, printed_bin, quotient_image, sum_image
from publicpapers.checks.truncation import exact_on_printed_scale, mark_truncation, truncation_accepts
from publicpapers.labels import (
    ACCURACY_OUTSIDE_BOUNDS,
    ARM_SUM_MISMATCH,
    CONSISTENT,
    CONFUSION_INFEASIBLE,
    DIAGNOSTIC_MISMATCH,
    EFFECT_OUTSIDE_CI,
    F1_EXCEEDS_HARMONIC_BOUND,
    IOU_EXCEEDS_DICE,
    LR_MISMATCH,
    NOT_APPLICABLE,
    POOLED_OUTSIDE_SUBGROUPS,
    REVERSED_CI,
    YOUDEN_MISMATCH,
)

CHECKS = frozenset({"effect_ci", "arm_sum", "pooled_effect", "diagnostic", "f1", "segmentation"})

_HUNDRED = Decimal(100)
_ONE = Decimal(1)
_TWO = Decimal(2)
_WIDE = Decimal("1e18")
_UNIT_RATES = ("sens", "spec", "ppv", "npv", "prevalence", "accuracy")
_MAX_TERMS = 40


def _count_span(raw: str) -> tuple[Decimal, Decimal]:
    """An integer count is that integer. A printed decimal keeps its rounding bin."""
    if "." not in raw:
        value = parse_reported(raw)
        return value, value
    return printed_bin(raw)


def _optional(data: dict, field: str) -> str | None:
    if data.get(field) in (None, ""):
        return None
    return as_printed(data.get(field), field)


def _printed_list(value: object, field: str) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ExtractionError(f"bad_{field}", f"{field} must be a list of printed numbers.")
    if len(value) > _MAX_TERMS:
        raise ExtractionError(f"bad_{field}", f"Send at most {_MAX_TERMS} {field}.")
    return [as_printed(item, field) for item in value]


def _require_table(item_kind: str | None, check: str) -> None:
    if item_kind == "reference":
        raise ExtractionError("bad_check", f"{check} is for a statistic or a table, not a reference.")


def _base(check: str, location: str) -> dict:
    return {"check": check, "location": location}


def _na(check: str, reason: str, summary: str) -> tuple[str, dict]:
    return NOT_APPLICABLE, {"check": check, "reason": reason, "summary": summary}


def _done(label: str, evidence: dict) -> tuple[str, dict]:
    evidence["consistent"] = label == CONSISTENT
    return label, evidence


def _below(left: tuple[Decimal, Decimal], right: tuple[Decimal, Decimal]) -> bool:
    """Every value in left is strictly below every value in right."""
    return left[1] <= right[0]


def _above(left: tuple[Decimal, Decimal], right: tuple[Decimal, Decimal]) -> bool:
    """Every value in left is strictly above every value in right."""
    return left[0] >= right[1]


def _meets(image: tuple[Decimal, Decimal] | None, bin_: tuple[Decimal, Decimal]) -> bool:
    if image is None:
        return False
    low, high = image
    if high < low:
        low, high = high, low
    return low < bin_[1] and high >= bin_[0]


def _unit_bin(raw: str) -> tuple[Decimal, Decimal]:
    """Rounding bin of a proportion. Values outside (1, 100] are percents."""
    low, high = printed_bin(raw)
    value = parse_reported(raw)
    if (value > 1 and value <= 100) or (value < -1 and value >= -100):
        return low / _HUNDRED, high / _HUNDRED
    return low, high


def _outside(bin_: tuple[Decimal, Decimal], low: Decimal, high: Decimal) -> bool:
    return bin_[1] <= low or bin_[0] > high


def normalize_effect(data: dict, item_kind: str | None) -> dict:
    _require_table(item_kind, "effect_ci")
    out = _base("effect_ci", as_location(data.get("location")))
    for field in ("estimate", "ci_low", "ci_high"):
        value = _optional(data, field)
        if value is not None:
            out[field] = value
    return out


def effect_result(extraction: dict) -> tuple[str, dict]:
    estimate = extraction.get("estimate")
    low = extraction.get("ci_low")
    high = extraction.get("ci_high")
    evidence = {
        "check": "effect_ci",
        "estimate": estimate,
        "ci_low": low,
        "ci_high": high,
    }
    if not estimate or not low or not high:
        return _na(
            "effect_ci",
            "missing_interval",
            "The extraction needs the estimate and both interval bounds.",
        )
    estimate_bin = printed_bin(estimate)
    low_bin = printed_bin(low)
    high_bin = printed_bin(high)
    if _above(low_bin, high_bin):
        evidence["summary"] = f"The interval {low} to {high} has its lower bound above its upper bound."
        return _done(REVERSED_CI, evidence)
    if _below(estimate_bin, low_bin) or _above(estimate_bin, high_bin):
        evidence["summary"] = f"The estimate {estimate} lies outside the interval {low} to {high}."
        return _done(EFFECT_OUTSIDE_CI, evidence)
    evidence["summary"] = f"The estimate {estimate} lies inside the interval {low} to {high}."
    return _done(CONSISTENT, evidence)


def normalize_arm(data: dict, item_kind: str | None) -> dict:
    _require_table(item_kind, "arm_sum")
    out = _base("arm_sum", as_location(data.get("location")))
    out["parts"] = _printed_list(data.get("parts"), "parts")
    total = _optional(data, "total")
    if total is not None:
        out["total"] = total
    return out


def arm_result(extraction: dict) -> tuple[str, dict]:
    parts = list(extraction.get("parts") or [])
    total = extraction.get("total")
    evidence = {"check": "arm_sum", "parts": parts, "total": total}
    if len(parts) < 2 or not total:
        return _na(
            "arm_sum",
            "missing_arms",
            "The extraction needs at least two mutually exclusive counts and their total.",
        )
    image = sum_image([_count_span(part) for part in parts])
    shown = " + ".join(parts)
    if not meets_printed(image[0], image[1], total):
        evidence["summary"] = f"{shown} does not sum to {total}."
        return _done(ARM_SUM_MISMATCH, evidence)
    evidence["summary"] = f"{shown} sums to {total}."
    return _done(CONSISTENT, evidence)


def normalize_pooled(data: dict, item_kind: str | None) -> dict:
    _require_table(item_kind, "pooled_effect")
    out = _base("pooled_effect", as_location(data.get("location")))
    pooled = _optional(data, "pooled")
    if pooled is not None:
        out["pooled"] = pooled
    out["subgroups"] = _printed_list(data.get("subgroups"), "subgroups")
    return out


def pooled_result(extraction: dict) -> tuple[str, dict]:
    pooled = extraction.get("pooled")
    subgroups = list(extraction.get("subgroups") or [])
    evidence = {"check": "pooled_effect", "pooled": pooled, "subgroups": subgroups}
    if not pooled or len(subgroups) < 2:
        return _na(
            "pooled_effect",
            "missing_subgroups",
            "The extraction needs a pooled estimate and at least two subgroup estimates.",
        )
    bins = [printed_bin(value) for value in subgroups]
    span = (min(item[0] for item in bins), max(item[1] for item in bins))
    pooled_bin = printed_bin(pooled)
    if _below(pooled_bin, span) or _above(pooled_bin, span):
        evidence["summary"] = (
            f"The pooled estimate {pooled} lies outside the subgroup estimates "
            + ", ".join(subgroups)
            + "."
        )
        return _done(POOLED_OUTSIDE_SUBGROUPS, evidence)
    evidence["summary"] = f"The pooled estimate {pooled} lies within its subgroup estimates."
    return _done(CONSISTENT, evidence)


def normalize_diagnostic(data: dict, item_kind: str | None) -> dict:
    _require_table(item_kind, "diagnostic")
    out = _base("diagnostic", as_location(data.get("location")))
    for field in ("tp", "fp", "tn", "fn", "n", "sens", "spec", "ppv", "npv", "lr_pos", "lr_neg", "youden", "prevalence", "accuracy"):
        value = _optional(data, field)
        if value is not None:
            out[field] = value
    return out


def _ratio_bounds(
    n_low: Decimal,
    n_high: Decimal,
    d_low: Decimal,
    d_high: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """Image of numerator / denominator. None when the denominator is never positive."""
    n_low = max(n_low, Decimal(0))
    n_high = max(n_high, Decimal(0))
    if d_high <= 0:
        return None
    low = n_low / d_high
    high = _WIDE if d_low <= 0 else n_high / d_low
    if high < low:
        low, high = high, low
    return low, high


def _lr_plus_image(
    sens: tuple[Decimal, Decimal],
    spec: tuple[Decimal, Decimal],
) -> tuple[Decimal, Decimal] | None:
    if spec[0] >= 1:
        return None
    upper = spec[1] if spec[1] <= 1 else _ONE
    return _ratio_bounds(sens[0], sens[1], _ONE - upper, _ONE - spec[0])


def _lr_minus_image(
    sens: tuple[Decimal, Decimal],
    spec: tuple[Decimal, Decimal],
) -> tuple[Decimal, Decimal] | None:
    if spec[1] <= 0:
        return None
    numer_low = max(_ONE - sens[1], Decimal(0))
    numer_high = max(_ONE - sens[0], Decimal(0))
    return _ratio_bounds(numer_low, numer_high, spec[0], spec[1])


def _harmonic_image(
    precision: tuple[Decimal, Decimal],
    recall: tuple[Decimal, Decimal],
) -> tuple[Decimal, Decimal]:
    values: list[Decimal] = []
    for left in precision:
        for right in recall:
            p = max(left, Decimal(0))
            r = max(right, Decimal(0))
            values.append(Decimal(0) if p + r == 0 else (2 * p * r) / (p + r))
    return min(values), max(values)


def _iou_image(dice: tuple[Decimal, Decimal]) -> tuple[Decimal, Decimal] | None:
    low = max(dice[0], Decimal(0))
    if low >= 2:
        return None

    def convert(value: Decimal) -> Decimal:
        return value / (_TWO - value)

    if dice[1] >= 2:
        return convert(low), _WIDE
    return convert(low), convert(dice[1])


def _as_proportion(raw: str) -> Decimal:
    value = parse_reported(raw)
    if (value > 1 and value <= 100) or (value < -1 and value >= -100):
        return value / _HUNDRED
    return value


def _point_sum(extraction: dict, names: list[str]) -> Decimal | None:
    total = Decimal(0)
    for name in names:
        raw = extraction.get(name)
        if raw in (None, ""):
            return None
        total += parse_reported(raw)
    return total


def _point_rate(extraction: dict, numer: list[str], denom: list[str]) -> Decimal | None:
    bottom = _point_sum(extraction, denom)
    top = _point_sum(extraction, numer)
    if bottom is None or top is None or bottom == 0:
        return None
    return top / bottom


def _cell(extraction: dict, field: str) -> tuple[Decimal, Decimal] | None:
    raw = extraction.get(field)
    if not raw:
        return None
    return _count_span(raw)


def _sum_cells(parts: list[tuple[Decimal, Decimal]]) -> tuple[Decimal, Decimal]:
    return sum_image(parts)


def diagnostic_result(extraction: dict) -> tuple[str, dict]:
    evidence = {"check": "diagnostic"}
    for field in ("tp", "fp", "tn", "fn", "n", "sens", "spec", "ppv", "npv", "lr_pos", "lr_neg", "youden", "prevalence", "accuracy"):
        if extraction.get(field) not in (None, ""):
            evidence[field] = extraction[field]
    if len(evidence) == 1:
        return _na("diagnostic", "missing_diagnostic", "The extraction has no diagnostic counts or rates.")

    failures: list[tuple[int, str, str]] = []
    checked = 0
    used_truncation = False

    def fail(priority: int, label: str, sentence: str) -> None:
        failures.append((priority, label, sentence))

    def rate_agrees(printed: str, image: tuple[Decimal, Decimal] | str, exact: Decimal | None) -> bool:
        nonlocal used_truncation
        if image == "wide":
            return True
        if image != "undefined" and isinstance(image, tuple) and _meets(image, _unit_bin(printed)):
            return True
        scaled = None if exact is None else exact_on_printed_scale(printed, exact)
        if truncation_accepts(printed, scaled):
            used_truncation = True
            return True
        return False

    for field in ("tp", "fp", "tn", "fn", "n"):
        raw = extraction.get(field)
        if raw and parse_reported(raw) < 0:
            checked += 1
            fail(0, CONFUSION_INFEASIBLE, f"{field} {raw} is negative")

    cells = {name: _cell(extraction, name) for name in ("tp", "fp", "tn", "fn")}
    present = {name: span for name, span in cells.items() if span is not None}
    total = extraction.get("n")
    if present and total and not any(parse_reported(extraction.get(name) or "0") < 0 for name in present):
        image = _sum_cells(list(present.values()))
        if len(present) == 4:
            checked += 1
            if not meets_printed(image[0], image[1], total):
                fail(0, CONFUSION_INFEASIBLE, f"the cells do not sum to {total}")
        elif _above(image, printed_bin(total)):
            checked += 1
            fail(0, CONFUSION_INFEASIBLE, f"the printed cells already exceed {total}")

    def count_rate(numer: list[str], denom: list[str]) -> tuple[Decimal, Decimal] | None | str:
        if any(extraction.get(name) in (None, "") for name in numer + denom):
            return None
        if any(parse_reported(extraction[name]) < 0 for name in numer + denom):
            return None
        numerator = _sum_cells([_count_span(extraction[name]) for name in numer])
        denominator = _sum_cells([_count_span(extraction[name]) for name in denom])
        if denominator[1] <= 0:
            return "undefined"
        if denominator[0] <= 0:
            return "wide"
        return quotient_image(numerator, denominator)

    formulas = {
        "sens": (["tp"], ["tp", "fn"]),
        "spec": (["tn"], ["tn", "fp"]),
        "ppv": (["tp"], ["tp", "fp"]),
        "npv": (["tn"], ["tn", "fn"]),
        "prevalence": (["tp", "fn"], ["n"] if total else ["tp", "fp", "tn", "fn"]),
        "accuracy": (["tp", "tn"], ["n"] if total else ["tp", "fp", "tn", "fn"]),
    }
    for field, (numer, denom) in formulas.items():
        printed = extraction.get(field)
        if not printed:
            continue
        if _outside(_unit_bin(printed), Decimal(0), _ONE):
            checked += 1
            fail(4, DIAGNOSTIC_MISMATCH, f"{field} {printed} is outside 0 to 1")
            continue
        image = count_rate(numer, denom)
        if image is None:
            continue
        checked += 1
        if image == "undefined":
            fail(0, CONFUSION_INFEASIBLE, f"{field} is printed but its denominator is zero")
        elif not rate_agrees(printed, image, _point_rate(extraction, numer, denom)):
            fail(4, DIAGNOSTIC_MISMATCH, f"{field} {printed} does not match the printed counts")

    sens = extraction.get("sens")
    spec = extraction.get("spec")
    if sens and spec and not _outside(_unit_bin(sens), Decimal(0), _ONE) and not _outside(_unit_bin(spec), Decimal(0), _ONE):
        sens_bin = _unit_bin(sens)
        spec_bin = _unit_bin(spec)
        accuracy = extraction.get("accuracy")
        if accuracy and not _outside(_unit_bin(accuracy), Decimal(0), _ONE):
            span = (min(sens_bin[0], spec_bin[0]), max(sens_bin[1], spec_bin[1]))
            checked += 1
            if _below(_unit_bin(accuracy), span) or _above(_unit_bin(accuracy), span):
                fail(
                    1,
                    ACCURACY_OUTSIDE_BOUNDS,
                    f"accuracy {accuracy} lies outside sensitivity {sens} and specificity {spec}",
                )
        youden = extraction.get("youden")
        if youden and not _outside(_unit_bin(youden), Decimal(-1), _ONE):
            image = (sens_bin[0] + spec_bin[0] - 1, sens_bin[1] + spec_bin[1] - 1)
            checked += 1
            youden_exact = exact_on_printed_scale(
                youden, _as_proportion(sens) + _as_proportion(spec) - 1
            )
            if not _meets(image, _unit_bin(youden)):
                if truncation_accepts(youden, youden_exact):
                    used_truncation = True
                else:
                    fail(3, YOUDEN_MISMATCH, f"youden {youden} does not match sensitivity {sens} and specificity {spec}")
        for field, image_of in (("lr_pos", _lr_plus_image), ("lr_neg", _lr_minus_image)):
            printed = extraction.get(field)
            if not printed or _outside(printed_bin(printed), Decimal(0), _WIDE):
                continue
            image = image_of(sens_bin, spec_bin)
            if image is None:
                continue
            checked += 1
            if not _meets(image, printed_bin(printed)):
                sens_p = _as_proportion(sens)
                spec_p = _as_proportion(spec)
                if field == "lr_pos":
                    lr_exact = None if spec_p == 1 else sens_p / (1 - spec_p)
                else:
                    lr_exact = None if spec_p == 0 else (1 - sens_p) / spec_p
                if truncation_accepts(printed, lr_exact):
                    used_truncation = True
                else:
                    fail(2, LR_MISMATCH, f"{field} {printed} does not match sensitivity {sens} and specificity {spec}")

    youden = extraction.get("youden")
    if youden and _outside(_unit_bin(youden), Decimal(-1), _ONE):
        checked += 1
        fail(4, DIAGNOSTIC_MISMATCH, f"youden {youden} is outside -1 to 1")
    for field in ("lr_pos", "lr_neg"):
        printed = extraction.get(field)
        if printed and _outside(printed_bin(printed), Decimal(0), _WIDE):
            checked += 1
            fail(4, DIAGNOSTIC_MISMATCH, f"{field} {printed} is negative")

    if checked == 0:
        return _na(
            "diagnostic",
            "nothing_to_recompute",
            "The extraction does not include a diagnostic identity to recompute.",
        )
    if failures:
        label = min(failures, key=lambda item: item[0])[1]
        evidence["summary"] = "Recomputed diagnostic counts: " + "; ".join(item[2] for item in failures) + "."
        return _done(label, evidence)
    evidence["summary"] = "Recomputed diagnostic counts from the printed figures."
    if used_truncation:
        mark_truncation(evidence)
    return _done(CONSISTENT, evidence)


def normalize_f1(data: dict, item_kind: str | None) -> dict:
    _require_table(item_kind, "f1")
    out = _base("f1", as_location(data.get("location")))
    for field in ("f1", "precision", "recall"):
        value = _optional(data, field)
        if value is not None:
            out[field] = value
    return out


def f1_result(extraction: dict) -> tuple[str, dict]:
    score = extraction.get("f1")
    precision = extraction.get("precision")
    recall = extraction.get("recall")
    evidence = {"check": "f1", "f1": score, "precision": precision, "recall": recall}
    if not score or not precision or not recall:
        return _na("f1", "missing_f1", "The extraction needs F1, precision, and recall.")
    if any(_outside(_unit_bin(value), Decimal(0), _ONE) for value in (score, precision, recall)):
        evidence["summary"] = "F1, precision, or recall lies outside 0 to 1."
        return _done(F1_EXCEEDS_HARMONIC_BOUND, evidence)
    image = _harmonic_image(_unit_bin(precision), _unit_bin(recall))
    used_truncation = False
    if not _meets(image, _unit_bin(score)):
        p = _as_proportion(precision)
        r = _as_proportion(recall)
        harmonic = Decimal(0) if p + r == 0 else (2 * p * r) / (p + r)
        if truncation_accepts(score, exact_on_printed_scale(score, harmonic)):
            used_truncation = True
        else:
            evidence["summary"] = f"F1 {score} does not match precision {precision} and recall {recall}."
            return _done(F1_EXCEEDS_HARMONIC_BOUND, evidence)
    evidence["summary"] = f"F1 {score} matches precision {precision} and recall {recall}."
    if used_truncation:
        mark_truncation(evidence)
    return _done(CONSISTENT, evidence)


def normalize_segmentation(data: dict, item_kind: str | None) -> dict:
    _require_table(item_kind, "segmentation")
    out = _base("segmentation", as_location(data.get("location")))
    for field in ("iou", "dice"):
        value = _optional(data, field)
        if value is not None:
            out[field] = value
    return out


def segmentation_result(extraction: dict) -> tuple[str, dict]:
    iou = extraction.get("iou")
    dice = extraction.get("dice")
    evidence = {"check": "segmentation", "iou": iou, "dice": dice}
    if not iou or not dice:
        return _na("segmentation", "missing_overlap", "The extraction needs both IoU and Dice.")
    if _outside(_unit_bin(iou), Decimal(0), _ONE) or _outside(_unit_bin(dice), Decimal(0), _ONE):
        evidence["summary"] = "IoU or Dice lies outside 0 to 1."
        return _done(IOU_EXCEEDS_DICE, evidence)
    iou_bin = _unit_bin(iou)
    dice_bin = _unit_bin(dice)
    if _above(iou_bin, dice_bin):
        evidence["summary"] = f"IoU {iou} is above Dice {dice}."
        return _done(IOU_EXCEEDS_DICE, evidence)
    image = _iou_image(dice_bin)
    used_truncation = False
    if image is not None and not _meets(image, iou_bin):
        dice_p = _as_proportion(dice)
        iou_exact = None if dice_p >= 2 else dice_p / (_TWO - dice_p)
        scaled = None if iou_exact is None else exact_on_printed_scale(iou, iou_exact)
        if truncation_accepts(iou, scaled):
            used_truncation = True
        else:
            evidence["summary"] = f"IoU {iou} does not match Dice {dice}."
            return _done(IOU_EXCEEDS_DICE, evidence)
    evidence["summary"] = f"IoU {iou} matches Dice {dice}."
    if used_truncation:
        mark_truncation(evidence)
    return _done(CONSISTENT, evidence)
