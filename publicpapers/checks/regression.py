"""A regression row: coefficient, standard error, t or z, p, and interval.

The server recomputes t or z as beta / SE, the two-tailed p that implies,
and the 95% interval beta ± 1.96·SE, or beta ± t-critical·SE when df is
printed. Each comparison uses the printed rounding bins.
"""

from __future__ import annotations

from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import split_p_operator
from publicpapers.checks.rounding import as_location, as_printed, meets_printed, printed_bin, quotient_image
from publicpapers.checks.special import normal_two_tailed, student_t_two_tailed
from publicpapers.labels import CONSISTENT, INCONSISTENT, NOT_APPLICABLE

_Z95 = Decimal("1.96")


def _optional(data: dict, field: str) -> str | None:
    if data.get(field) in (None, ""):
        return None
    return as_printed(data.get(field), field)


def normalize_regression(data: dict, item_kind: str | None) -> dict:
    if item_kind == "reference":
        raise ExtractionError("bad_check", "regression_row is for a statistic or a table, not a reference.")
    test = str(data.get("test") or "z").strip().lower()
    if test not in {"t", "z"}:
        raise ExtractionError("bad_test", "test must be t or z.")
    out: dict = {
        "check": "regression_row",
        "location": as_location(data.get("location")),
        "beta": as_printed(data.get("beta"), "beta"),
        "se": as_printed(data.get("se"), "se"),
        "test": test,
    }
    for field in ("statistic", "ci_low", "ci_high"):
        value = _optional(data, field)
        if value is not None:
            out[field] = value
    if data.get("p") not in (None, ""):
        operator, number = split_p_operator(str(data.get("p")))
        printed = as_printed(number, "p")
        out["p"] = f"{operator}{printed}" if operator else printed
    df = data.get("df")
    if df not in (None, ""):
        shown = as_printed(df, "df")
        if "." in shown:
            raise ExtractionError("bad_df", "df must be a positive integer.")
        number = int(shown)
        if number <= 0:
            raise ExtractionError("bad_df", "df must be a positive integer.")
        out["df"] = number
    if test == "t" and "df" not in out and any(field in out for field in ("statistic", "p", "ci_low", "ci_high")):
        # A z interval is still defined. A t without df cannot pick a critical value,
        # but beta/SE itself does not need df. Require df only when a t p or t interval is sent.
        if "p" in out or "ci_low" in out or "ci_high" in out:
            raise ExtractionError("incomplete", "A t row needs df when p or a confidence interval is printed.")
    if ("ci_low" in out) ^ ("ci_high" in out):
        raise ExtractionError("incomplete", "Send both ci_low and ci_high, or neither.")
    return out


def _critical(df: int | None) -> Decimal:
    if df is None:
        return _Z95
    lo, hi = 0.0, 50.0
    for _ in range(60):
        mid = (lo + hi) / 2.0
        if student_t_two_tailed(mid, float(df)) > 0.05:
            lo = mid
        else:
            hi = mid
    return Decimal(str((lo + hi) / 2.0))


def _p_span(stat_low: Decimal, stat_high: Decimal, *, test: str, df: int | None) -> tuple[float, float]:
    points = [float(stat_low), float(stat_high)]
    if stat_low < 0 < stat_high:
        points.append(0.0)

    def one(value: float) -> float:
        if test == "t" and df is not None:
            return student_t_two_tailed(value, float(df))
        return normal_two_tailed(value)

    probabilities = [one(point) for point in points]
    return min(probabilities), max(probabilities)


def _p_matches(p_low: float, p_high: float, printed: str) -> bool:
    operator, number = split_p_operator(printed)
    if operator is None:
        return meets_printed(Decimal(str(p_low)), Decimal(str(p_high)), number)
    from publicpapers.checks.numbers import parse_reported

    center = float(parse_reported(number))
    if operator == "<":
        return p_low < center
    if operator == "≤":
        return p_low <= center
    if operator == ">":
        return p_high > center
    if operator == "≥":
        return p_high >= center
    return meets_printed(Decimal(str(p_low)), Decimal(str(p_high)), number)


def _ratio(beta: str, se: str) -> tuple[Decimal, Decimal] | None:
    se_low, se_high = printed_bin(se)
    if se_low <= 0:
        return None
    return quotient_image(printed_bin(beta), (se_low, se_high))


def regression_result(extraction: dict) -> tuple[str, dict]:
    beta = extraction["beta"]
    se = extraction["se"]
    test = extraction.get("test") or "z"
    df = extraction.get("df")
    ratio = _ratio(beta, se)
    failures: list[str] = []
    checked = 0
    evidence: dict = {
        "check": "regression_row",
        "beta": beta,
        "se": se,
        "test": test,
        "df": df,
    }
    if extraction.get("statistic"):
        checked += 1
        if ratio is None or not meets_printed(ratio[0], ratio[1], extraction["statistic"]):
            failures.append(f"{test} is not beta / SE")
        else:
            evidence["statistic"] = extraction["statistic"]
    if extraction.get("p"):
        checked += 1
        if ratio is None:
            failures.append("SE is not a positive number, so p was not recomputed")
        else:
            p_low, p_high = _p_span(ratio[0], ratio[1], test=test, df=df if test == "t" else None)
            evidence["p_recomputed"] = (p_low + p_high) / 2.0
            evidence["p_interval"] = [p_low, p_high]
            evidence["p_reported"] = extraction["p"]
            if not _p_matches(p_low, p_high, extraction["p"]):
                failures.append("the p implied by beta / SE does not meet the printed p")
    if extraction.get("ci_low") and extraction.get("ci_high"):
        checked += 1
        crit = _critical(df if test == "t" else None)
        evidence["crit"] = format(crit, "f")
        se_low, se_high = printed_bin(se)
        b_low, b_high = printed_bin(beta)
        if se_low <= 0:
            failures.append("SE is not a positive number, so the interval was not recomputed")
        else:
            low_image = (b_low - crit * se_high, b_high - crit * se_low)
            high_image = (b_low + crit * se_low, b_high + crit * se_high)
            evidence["ci_low"] = extraction["ci_low"]
            evidence["ci_high"] = extraction["ci_high"]
            if not meets_printed(low_image[0], low_image[1], extraction["ci_low"]):
                failures.append("the lower interval bound does not meet beta − critical·SE")
            if not meets_printed(high_image[0], high_image[1], extraction["ci_high"]):
                failures.append("the upper interval bound does not meet beta + critical·SE")
    if checked == 0:
        return NOT_APPLICABLE, {
            "check": "regression_row",
            "reason": "nothing to recompute",
            "summary": "The row has a coefficient and SE but no t, z, p, or interval to compare.",
        }
    summary = "Recomputed the regression row from the coefficient and its standard error."
    if failures:
        summary = "Recomputed regression row: " + "; ".join(failures) + "."
    evidence["consistent"] = not failures
    evidence["summary"] = summary
    return (INCONSISTENT if failures else CONSISTENT), evidence
