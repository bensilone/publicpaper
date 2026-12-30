"""Before/after presentation for a confirmed inconsistent finding.

The card is built from stored evidence. It does not re-run a check and it
does not change labels. User-facing copy names the paper and the journal,
never the authors.
"""

from __future__ import annotations

import math

from publicpapers.impact import changes_conclusion, discrepancy_size
from publicpapers.labels import LABEL_DETAIL, label_text as _label_text

# One plain-English line per check kind that exists on public findings.
CHECK_EXPLANATIONS = {
    "grim": "The printed mean cannot occur for integer scores of this sample size.",
    "grimmer": "The printed mean and standard deviation cannot occur together for integer scores of this sample size.",
    "pvalue": "The reported p-value does not match the p-value recomputed from the printed test statistic.",
    "reference": "The printed reference does not match the public record for that citation.",
    "rng_match": "The printed values match a seeded generator, and the paper does not say they were simulated.",
    "pct_count": "The printed percentage does not match the printed counts.",
    "flow_count": "The printed participant-flow figures do not match each other.",
    "regression_row": "The printed regression row does not match its coefficient, standard error, or interval.",
    "ratio_ci": "The printed ratio interval does not match the printed ratio on the log scale.",
    "sig_stars": "The printed significance marker does not match the table note's own legend.",
    "effect_ci": "The printed estimate does not sit inside its printed interval.",
    "arm_sum": "The printed group counts do not add up to the printed total.",
    "pooled_effect": "The printed pooled estimate sits outside the range of its subgroup estimates.",
    "diagnostic": "A printed diagnostic rate does not match the printed counts.",
    "f1": "The printed F1 does not match the harmonic mean of the printed precision and recall.",
    "segmentation": "The printed IoU does not match the printed Dice coefficient.",
    "trial_registry": "A printed trial figure does not match the public registry record.",
    "editorial_notice": "The publisher record for this paper does not match a clean publication history.",
    "sheet_pattern": "A supplement table contains a computed replicate or a duplicated column.",
    "code_consistency": "The quoted code or output does not match the printed values.",
}

def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _fmt_p(value: object) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _text(value)
    if number == 0.0:
        return "0"
    if abs(number) < 1e-16:
        return "< 1e-16"
    if abs(number) < 1e-3:
        return f"{number:.3e}"
    if abs(number) < 1:
        return f"{number:.2f}"
    return f"{number:.4g}"


def _fmt_num(value: object) -> str:
    text = _text(value)
    if not text:
        return ""
    try:
        number = float(text.replace(",", ""))
    except (TypeError, ValueError):
        return text
    if abs(number) >= 1000:
        return f"{number:,.4g}"
    return f"{number:.6g}"


def explanation_for(check: str, label: str, evidence: dict | None = None) -> str:
    evidence = evidence if isinstance(evidence, dict) else {}
    summary = evidence.get("summary")
    if isinstance(summary, str) and summary.strip() and check not in {"grim", "grimmer", "pvalue"}:
        # Prefer the stored recomputation sentence when it is already plain.
        cleaned = " ".join(summary.split())
        if cleaned:
            return cleaned
    if check in CHECK_EXPLANATIONS:
        return CHECK_EXPLANATIONS[check]
    detail = LABEL_DETAIL.get(label or "")
    if detail:
        return detail
    return "The printed values do not match the values recomputed from the paper."


def _present(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def fill_reported_values(evidence: dict | None, quote: str | None = None) -> dict:
    """Copy evidence and fill mean, n, and sd from structured aliases only.

    Quote text is ignored. A label such as M694V is not a printed mean.
    ``quote`` is accepted so older callers keep working.
    """
    del quote
    filled = dict(evidence) if isinstance(evidence, dict) else {}
    if filled.get("mean") is None:
        for key in ("reported_mean", "printed_mean", "mean_reported"):
            if filled.get(key) is not None:
                filled["mean"] = filled[key]
                break
    if filled.get("n") is None:
        for key in ("sample_size", "N", "n_reported"):
            if filled.get(key) is not None:
                filled["n"] = filled[key]
                break
    if filled.get("sd") is None:
        for key in ("reported_sd", "printed_sd"):
            if filled.get(key) is not None:
                filled["sd"] = filled[key]
                break
    return filled


def has_concrete_values(evidence: dict | None, label: str | None = None, quote: str | None = None) -> bool:
    """True when the reported side of the card shows a structured printed number."""
    del quote
    line = before_after_line(fill_reported_values(evidence), label)
    reported = line.split("→", 1)[0]
    return any(ch.isdigit() for ch in reported)


def has_structured_display_values(evidence: dict | None, label: str | None = None) -> bool:
    """True when featured cards can show this finding from stored check fields.

    GRIM and GRIMMER need the mean, n, and sd the check used. Other kinds
    may use a generic before/after line when they do not print a guessed number.
    """
    filled = fill_reported_values(evidence)
    check = str(filled.get("check") or "")
    if check == "grim":
        return _present(filled.get("mean")) is not None and _present(filled.get("n")) is not None
    if check == "grimmer":
        return (
            _present(filled.get("mean")) is not None
            and _present(filled.get("sd")) is not None
            and _present(filled.get("n")) is not None
        )
    if check == "pvalue" or filled.get("p_reported") is not None:
        return filled.get("p_reported") is not None
    if check == "arm_sum":
        parts = filled.get("parts") if isinstance(filled.get("parts"), list) else []
        return bool(parts) and filled.get("total") is not None
    if check == "effect_ci":
        return filled.get("estimate") is not None and filled.get("ci_low") is not None and filled.get("ci_high") is not None
    if check == "ratio_ci":
        ratio = filled.get("ratio") or filled.get("estimate")
        return ratio is not None and filled.get("ci_low") is not None and filled.get("ci_high") is not None
    if check == "f1":
        return filled.get("f1") is not None and filled.get("precision") is not None and filled.get("recall") is not None
    if check == "segmentation":
        return filled.get("iou") is not None and filled.get("dice") is not None
    if check == "trial_registry":
        printed = filled.get("enrollment") or filled.get("arm_count") or filled.get("primary_outcome_count")
        registry = filled.get("registry_enrollment") or filled.get("registry_arms") or filled.get("registry_outcomes")
        return printed is not None and registry is not None
    if check == "pooled_effect":
        subgroups = filled.get("subgroups") if isinstance(filled.get("subgroups"), list) else []
        return filled.get("pooled") is not None and bool(subgroups)
    if check == "regression_row":
        return filled.get("beta") is not None and filled.get("se") is not None
    # Kinds whose card does not invent a number from the quote may still feature.
    line = before_after_line(filled, label)
    reported = line.split("→", 1)[0]
    if any(ch.isdigit() for ch in reported):
        return True
    return check not in {"grim", "grimmer", "pvalue"}


def before_after_line(evidence: dict | None, label: str | None = None) -> str:
    """Two-second before/after sentence."""
    evidence = fill_reported_values(evidence)
    check = str(evidence.get("check") or "")
    name = label or ""

    if check == "pvalue" or evidence.get("p_reported") is not None:
        reported = evidence.get("p_reported")
        recomputed = evidence.get("p_recomputed")
        test = _text(evidence.get("test")) or "statistic"
        statistic = evidence.get("statistic")
        df = evidence.get("df")
        df2 = evidence.get("df2")
        stat_bit = ""
        if statistic is not None:
            if df is not None and df2 is not None:
                stat_bit = f"{test}({_fmt_num(df)}, {_fmt_num(df2)}) = {_fmt_num(statistic)}"
            elif df is not None:
                stat_bit = f"{test}({_fmt_num(df)}) = {_fmt_num(statistic)}"
            else:
                stat_bit = f"{test} = {_fmt_num(statistic)}"
        left = f"Reported p = {_fmt_p(reported)}" if reported is not None else "Reported p-value"
        if recomputed is not None and stat_bit:
            return f"{left} → p = {_fmt_p(recomputed)} from {stat_bit}"
        if recomputed is not None:
            return f"{left} → p = {_fmt_p(recomputed)}"
        return left

    if check == "grim":
        mean = _present(evidence.get("mean"))
        n = _present(evidence.get("n"))
        if mean is not None and n is not None:
            return f"Reported mean = {mean} with n = {n} → this mean cannot occur for integer scores"
        if mean is not None:
            return f"Reported mean = {mean} → this mean cannot occur for integer scores of this sample size"
        if n is not None:
            return f"Reported n = {n} → this mean cannot occur for integer scores of this sample size"
        return "Reported mean → this mean cannot occur for integer scores of this sample size"

    if check == "grimmer":
        mean = _present(evidence.get("mean"))
        sd = _present(evidence.get("sd"))
        n = _present(evidence.get("n"))
        bits = []
        if mean is not None:
            bits.append(f"mean = {mean}")
        if sd is not None:
            bits.append(f"sd = {sd}")
        if n is not None:
            bits.append(f"n = {n}")
        shown = ", ".join(bits) if bits else "mean and sd"
        return f"Reported {shown} → these values cannot occur together for integer scores"

    if check == "arm_sum":
        parts = evidence.get("parts") if isinstance(evidence.get("parts"), list) else []
        total = evidence.get("total")
        if parts and total is not None:
            summed = _sum_printed(parts)
            shown = " + ".join(str(part) for part in parts)
            if summed is not None:
                return f"Reported total = {total} → {shown} = {_fmt_num(summed)}"
            return f"Reported total = {total} → sum of {shown}"
        return "Reported total → the group counts do not add up"

    if check == "effect_ci":
        estimate = evidence.get("estimate")
        low = evidence.get("ci_low")
        high = evidence.get("ci_high")
        if estimate is not None and low is not None and high is not None:
            return (
                f"Reported estimate = {estimate} with interval {low} to {high} → "
                "the estimate does not sit inside that interval"
            )
        return "Reported estimate → outside its printed interval"

    if check == "ratio_ci":
        ratio = evidence.get("ratio") or evidence.get("estimate")
        low = evidence.get("ci_low")
        high = evidence.get("ci_high")
        if ratio is not None and low is not None and high is not None:
            return f"Reported ratio = {ratio} with interval {low} to {high} → the interval does not match on the log scale"
        return "Reported ratio interval → the interval does not match on the log scale"

    if check == "pct_count":
        total = evidence.get("total")
        if total is not None:
            return f"Reported percentage against total {total} → the printed counts give a different percentage"
        return "Reported percentage → the printed counts give a different percentage"

    if check == "flow_count":
        return "Reported participant-flow figures → the printed counts do not match"

    if check == "regression_row":
        beta = evidence.get("beta")
        se = evidence.get("se")
        reported = evidence.get("p_reported")
        recomputed = evidence.get("p_recomputed")
        if beta is not None and se is not None and reported is not None and recomputed is not None:
            return (
                f"Reported p = {_fmt_p(reported)} → p = {_fmt_p(recomputed)} from beta = {beta}, se = {se}"
            )
        if beta is not None and se is not None:
            return f"Reported regression row → beta = {beta}, se = {se}"
        return "Reported regression row → the printed coefficient and standard error do not match"

    if check == "sig_stars":
        stars = evidence.get("stars")
        reported = evidence.get("p_reported")
        if stars is not None and reported is not None:
            return f"Reported marker {stars} with p = {reported} → the table legend gives a different marker"
        return "Reported significance marker → the table note's legend gives a different marker"

    if check == "pooled_effect":
        pooled = evidence.get("pooled")
        subgroups = evidence.get("subgroups") if isinstance(evidence.get("subgroups"), list) else []
        if pooled is not None and subgroups:
            shown = ", ".join(str(item) for item in subgroups)
            return f"Reported pooled estimate = {pooled} → outside the subgroup range {shown}"
        return "Reported pooled estimate → outside the subgroup estimates"

    if check == "diagnostic":
        return "Reported diagnostic rate → the printed counts give a different rate"

    if check == "f1":
        printed = evidence.get("f1")
        precision = evidence.get("precision")
        recall = evidence.get("recall")
        if printed is not None and precision is not None and recall is not None:
            return (
                f"Reported F1 = {printed} → precision = {precision} and recall = {recall} give a different F1"
            )
        return "Reported F1 → the printed precision and recall give a different F1"

    if check == "segmentation":
        iou = evidence.get("iou")
        dice = evidence.get("dice")
        if iou is not None and dice is not None:
            return f"Reported IoU = {iou} → Dice = {dice} gives a different IoU"
        return "Reported overlap score → the printed Dice coefficient gives a different IoU"

    if check == "trial_registry":
        printed = evidence.get("enrollment") or evidence.get("arm_count") or evidence.get("primary_outcome_count")
        registry = (
            evidence.get("registry_enrollment")
            or evidence.get("registry_arms")
            or evidence.get("registry_outcomes")
        )
        nct = evidence.get("nct_id")
        if printed is not None and registry is not None:
            prefix = f"Registry {nct}: " if nct else ""
            return f"Reported {printed} → {prefix}registry value {registry}"
        return "Reported trial figure → the public registry record differs"

    if check == "reference":
        title = evidence.get("record_title")
        if evidence.get("retracted") is True:
            return "Printed citation → the cited work is marked retracted"
        if evidence.get("resolved") is False:
            return "Printed citation → the cited identifier did not resolve"
        if title:
            return f"Printed citation → public record: {title}"
        return "Printed citation → the public record does not match"

    if check == "rng_match":
        generator = evidence.get("generator")
        if generator:
            return f"Printed values → they match the seeded generator {generator}"
        return "Printed values → they match a seeded generator"

    if check == "editorial_notice":
        return "Publication record → the publisher notice differs"

    if check == "sheet_pattern":
        pattern = evidence.get("pattern")
        if pattern:
            return f"Printed supplement → pattern: {pattern}"
        return "Printed supplement → the table values do not match"

    if check == "code_consistency":
        return "Printed values → the quoted code or output does not match"

    if name:
        return f"Reported values → {_label_text(name)}"
    return "Reported values → the paper's own numbers do not match"


def _sum_printed(parts: list) -> float | None:
    total = 0.0
    for part in parts:
        try:
            total += float(str(part).replace(",", ""))
        except (TypeError, ValueError):
            return None
    return total


def math_steps(evidence: dict | None, label: str | None = None) -> list[str]:
    """Step-by-step recomputation from the paper's own reported numbers."""
    evidence = evidence if isinstance(evidence, dict) else {}
    check = str(evidence.get("check") or "")
    steps: list[str] = []

    if check == "pvalue" or evidence.get("p_reported") is not None:
        if evidence.get("p_reported") is not None:
            steps.append(f"The paper reports p = {evidence.get('p_reported')}.")
        test = _text(evidence.get("test")) or "test statistic"
        if evidence.get("statistic") is not None:
            df = evidence.get("df")
            df2 = evidence.get("df2")
            if df is not None and df2 is not None:
                steps.append(
                    f"The paper reports {test}({_fmt_num(df)}, {_fmt_num(df2)}) = {_fmt_num(evidence.get('statistic'))}."
                )
            elif df is not None:
                steps.append(f"The paper reports {test}({_fmt_num(df)}) = {_fmt_num(evidence.get('statistic'))}.")
            else:
                steps.append(f"The paper reports {test} = {_fmt_num(evidence.get('statistic'))}.")
        tails = evidence.get("tails")
        if tails is not None:
            steps.append(f"The comparison uses {tails} tail{'s' if str(tails) != '1' else ''}.")
        if evidence.get("p_recomputed") is not None:
            steps.append(f"Recomputing from that statistic gives p = {_fmt_p(evidence.get('p_recomputed'))}.")
        if evidence.get("p_interval") is not None:
            steps.append(f"Allowing for rounding, the statistic implies the p-value range {evidence.get('p_interval')}.")
        reported = evidence.get("p_reported")
        recomputed = evidence.get("p_recomputed")
        try:
            if reported is not None and recomputed is not None:
                if (float(reported) < 0.05) != (float(recomputed) < 0.05):
                    steps.append("The reported p-value and the recomputed p-value fall on opposite sides of 0.05.")
        except (TypeError, ValueError):
            pass
        return steps or ["The p-value was recomputed from the printed test statistic."]

    if check == "grim":
        if evidence.get("mean") is not None:
            steps.append(f"The paper reports mean = {evidence.get('mean')}.")
        if evidence.get("n") is not None:
            steps.append(f"The paper reports n = {evidence.get('n')}.")
        if evidence.get("decimal_places") is not None:
            steps.append(f"The mean is printed to {evidence.get('decimal_places')} decimal places.")
        steps.append("GRIM asks whether any integer total with this n can round to that mean.")
        if evidence.get("consistent") is False or (label or "") == "statistically_impossible":
            steps.append("No integer total produces the printed mean, so the mean cannot occur.")
        return steps

    if check == "grimmer":
        if evidence.get("mean") is not None:
            steps.append(f"The paper reports mean = {evidence.get('mean')}.")
        if evidence.get("sd") is not None:
            steps.append(f"The paper reports sd = {evidence.get('sd')}.")
        if evidence.get("n") is not None:
            steps.append(f"The paper reports n = {evidence.get('n')}.")
        steps.append("GRIMMER asks whether integer scores can produce both the printed mean and the printed sd.")
        if evidence.get("consistent") is False:
            steps.append("No integer sample produces both printed values.")
        return steps

    if check == "arm_sum":
        parts = evidence.get("parts") if isinstance(evidence.get("parts"), list) else []
        if parts:
            steps.append("The paper reports group counts " + ", ".join(str(part) for part in parts) + ".")
            summed = _sum_printed(parts)
            if summed is not None:
                steps.append(f"Those counts sum to {_fmt_num(summed)}.")
        if evidence.get("total") is not None:
            steps.append(f"The paper reports total = {evidence.get('total')}.")
        steps.append("The printed group counts do not add up to the printed total.")
        return steps

    if check == "effect_ci":
        if evidence.get("estimate") is not None:
            steps.append(f"The paper reports estimate = {evidence.get('estimate')}.")
        if evidence.get("ci_low") is not None and evidence.get("ci_high") is not None:
            steps.append(f"The paper reports the interval {evidence.get('ci_low')} to {evidence.get('ci_high')}.")
        steps.append("The printed estimate is compared with its printed interval, after allowing for rounding.")
        return steps

    if check == "pct_count":
        if evidence.get("total") is not None:
            steps.append(f"The paper reports total = {evidence.get('total')}.")
        summary = evidence.get("summary")
        if isinstance(summary, str) and summary.strip():
            steps.append(summary.strip())
        else:
            steps.append("Each printed percentage is recomputed from its printed count and total.")
        return steps

    # Generic path: quote the stored numbers, then the recomputation sentence.
    skip = {"check", "consistent", "summary", "reason", "location", "permalink", "file"}
    for key, value in evidence.items():
        if key in skip or value in (None, "", [], {}):
            continue
        if isinstance(value, (dict, list)):
            continue
        steps.append(f"The paper's stored {key.replace('_', ' ')} is {value}.")
        if len(steps) >= 8:
            break
    summary = evidence.get("summary")
    if isinstance(summary, str) and summary.strip():
        steps.append(summary.strip())
    else:
        summary_fallback = evidence.get("reason")
        if isinstance(summary_fallback, str) and summary_fallback.strip():
            steps.append(f"Recomputed: {summary_fallback.strip()}.")
        else:
            steps.append("The values were recomputed from the numbers printed in the paper.")
    if not steps:
        steps.append("The values were recomputed from the numbers printed in the paper.")
    return steps


def _scale(value: float, low: float, high: float, left: float = 16.0, right: float = 304.0) -> float:
    if high <= low:
        return (left + right) / 2
    clamped = min(high, max(low, value))
    return left + (clamped - low) / (high - low) * (right - left)


def visual_for(evidence: dict | None, label: str | None = None) -> dict | None:
    """Geometry for a small inline SVG. Positions are SVG user units, not CSS."""
    evidence = evidence if isinstance(evidence, dict) else {}
    check = str(evidence.get("check") or "")

    reported_p = _maybe_float(evidence.get("p_reported"))
    recomputed_p = _maybe_float(evidence.get("p_recomputed"))
    if (check == "pvalue" or reported_p is not None) and reported_p is not None and recomputed_p is not None:
        # Plot on a 0..1 line, with a mark at 0.05.
        return {
            "kind": "number_line",
            "alt": (
                f"Number line comparing reported p = {_fmt_p(reported_p)} "
                f"with recomputed p = {_fmt_p(recomputed_p)}"
            ),
            "axis_y": 28,
            "x1": 16,
            "x2": 304,
            "threshold_x": round(_scale(0.05, 0.0, 1.0), 2),
            "threshold_label": "0.05",
            "reported_x": round(_scale(min(reported_p, 1.0), 0.0, 1.0), 2),
            "recomputed_x": round(_scale(min(recomputed_p, 1.0), 0.0, 1.0), 2),
            "reported_label": f"reported {_fmt_p(reported_p)}",
            "recomputed_label": f"recomputed {_fmt_p(recomputed_p)}",
            "min_label": "0",
            "max_label": "1",
        }

    if check == "arm_sum":
        parts = evidence.get("parts") if isinstance(evidence.get("parts"), list) else []
        total = _maybe_float(evidence.get("total"))
        summed = _sum_printed(parts) if parts else None
        if total is not None and summed is not None:
            peak = max(abs(total), abs(summed), 1.0)
            return {
                "kind": "bars",
                "alt": f"Bars comparing printed total { _fmt_num(total) } with the sum of parts { _fmt_num(summed) }",
                "reported_label": "printed total",
                "recomputed_label": "sum of parts",
                "reported_width": round(220 * abs(total) / peak, 2),
                "recomputed_width": round(220 * abs(summed) / peak, 2),
                "reported_value": _fmt_num(total),
                "recomputed_value": _fmt_num(summed),
            }

    if check == "effect_ci":
        estimate = _maybe_float(evidence.get("estimate"))
        low = _maybe_float(evidence.get("ci_low"))
        high = _maybe_float(evidence.get("ci_high"))
        if estimate is not None and low is not None and high is not None:
            lo, hi = (low, high) if low <= high else (high, low)
            span_low = min(lo, estimate)
            span_high = max(hi, estimate)
            pad = max((span_high - span_low) * 0.15, 0.05)
            axis_low = span_low - pad
            axis_high = span_high + pad
            return {
                "kind": "interval",
                "alt": f"Interval {low} to {high} with estimate {estimate}",
                "low_x": round(_scale(lo, axis_low, axis_high), 2),
                "high_x": round(_scale(hi, axis_low, axis_high), 2),
                "estimate_x": round(_scale(estimate, axis_low, axis_high), 2),
                "null_x": round(_scale(0.0, axis_low, axis_high), 2) if axis_low < 0 < axis_high else None,
                "estimate_label": f"estimate {evidence.get('estimate')}",
                "interval_label": f"{evidence.get('ci_low')} to {evidence.get('ci_high')}",
            }

    if check == "f1":
        printed = _maybe_float(evidence.get("f1"))
        precision = _maybe_float(evidence.get("precision"))
        recall = _maybe_float(evidence.get("recall"))
        if printed is not None and precision is not None and recall is not None and (precision + recall):
            harmonic = 2 * precision * recall / (precision + recall)
            peak = max(abs(printed), abs(harmonic), 1.0)
            return {
                "kind": "bars",
                "alt": f"Bars comparing reported F1 {printed} with recomputed F1 {_fmt_num(harmonic)}",
                "reported_label": "reported F1",
                "recomputed_label": "recomputed F1",
                "reported_width": round(220 * abs(printed) / peak, 2),
                "recomputed_width": round(220 * abs(harmonic) / peak, 2),
                "reported_value": _fmt_num(printed),
                "recomputed_value": _fmt_num(harmonic),
            }

    if check in {"grim", "grimmer"}:
        return _grim_number_line(evidence)
    return None


def _decimal_places(text: str) -> int:
    cleaned = text.strip()
    if "." not in cleaned:
        return 0
    return len(cleaned.split(".", 1)[1])


def _grim_number_line(evidence: dict) -> dict | None:
    """Printed mean against the nearest means an integer sample of size n can produce."""
    mean_text = _text(evidence.get("mean"))
    n_value = _maybe_float(evidence.get("n"))
    mean = _maybe_float(mean_text)
    if not mean_text or mean is None or n_value is None or n_value < 1:
        return None
    n = int(n_value)
    places = _decimal_places(mean_text)
    scaled = mean * n
    low_k = math.floor(scaled + 1e-9)
    high_k = math.ceil(scaled - 1e-9)
    if low_k == high_k:
        low_k -= 1
        high_k += 1
    low = low_k / n
    high = high_k / n
    pad = max((high - low) * 0.35, 10 ** (-places) if places else 0.05)
    axis_low = low - pad
    axis_high = high + pad

    def shown(value: float) -> str:
        return f"{value:.{places}f}" if places else f"{value:.4g}"

    return {
        "kind": "grim_line",
        "alt": (
            f"Printed mean {mean_text} with n = {n} sits between the nearest "
            f"possible means {shown(low)} and {shown(high)}"
        ),
        "low_x": round(_scale(low, axis_low, axis_high), 2),
        "high_x": round(_scale(high, axis_low, axis_high), 2),
        "printed_x": round(_scale(mean, axis_low, axis_high), 2),
        "low_label": shown(low),
        "high_label": shown(high),
        "printed_label": mean_text,
    }


def _maybe_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def source_href(paper) -> str:
    if getattr(paper, "doi", None):
        return f"https://doi.org/{paper.doi}"
    pmcid = (getattr(paper, "pmcid", None) or "").strip()
    if pmcid:
        cleaned = pmcid if pmcid.upper().startswith("PMC") else f"PMC{pmcid}"
        return f"https://www.ncbi.nlm.nih.gov/pmc/articles/{cleaned}/"
    return ""


def finding_permalink(item_id: str) -> str:
    return f"/findings/{item_id}"


def share_image_path(item_id: str) -> str:
    return f"/findings/{item_id}/share.png"


def share_text(*, title: str, journal: str | None, year: int | None, line: str) -> str:
    venue = ", ".join(part for part in (journal or "", str(year) if year else "") if part)
    paper = title.strip() or "a public study"
    if venue:
        return f"{line} — {paper} ({venue}). Confirmed on Public Paper."
    return f"{line} — {paper}. Confirmed on Public Paper."


def decorate_card(row: dict, *, paper=None) -> dict:
    """Attach card fields to a public finding dict."""
    evidence = fill_reported_values(
        row.get("evidence") if isinstance(row.get("evidence"), dict) else {},
    )
    row["evidence"] = evidence
    check = str(row.get("check") or evidence.get("check") or "")
    label = str(row.get("label") or "")
    item_id = str(row.get("item_id") or row.get("id") or "")
    line = before_after_line(evidence, label)
    explanation = explanation_for(check, label, evidence)
    visual = visual_for(evidence, label)
    permalink = finding_permalink(item_id) if item_id else ""
    source = ""
    if paper is not None:
        source = source_href(paper)
    elif row.get("doi"):
        source = f"https://doi.org/{row['doi']}"
    title = str(row.get("title") or "")
    journal = row.get("journal")
    year = row.get("year")
    text = share_text(title=title, journal=journal, year=year, line=line)
    row.update(
        {
            "item_id": item_id,
            "before_after": line,
            "explanation": explanation,
            "visual": visual,
            "math_steps": math_steps(evidence, label),
            "permalink": permalink,
            "share_image": share_image_path(item_id) if item_id else "",
            "source_href": source,
            "share_text": text,
            "discrepancy": discrepancy_size(evidence, label),
            "changes_conclusion": changes_conclusion(evidence, label),
            "check_label": row.get("check_label") or check.replace("_", " ") or "item",
            "label_text": row.get("label_text") or _label_text(label),
        }
    )
    return row


def kinds_with_explanations() -> frozenset[str]:
    """Every public check kind has a one-line explanation."""
    return COVERED_CHECKS


# Imported by tests to assert coverage of every stored check kind.
COVERED_CHECKS = frozenset(CHECK_EXPLANATIONS)
