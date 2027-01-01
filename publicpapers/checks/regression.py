"""A regression row: coefficient, standard error, t or z, p, and interval.

The server recomputes t or z as beta / SE, the two-tailed p that implies,
and the 95% interval beta ± 1.96·SE, or beta ± t-critical·SE when df is
printed. Each comparison uses the printed rounding bins.
"""

from __future__ import annotations

import re
from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported, split_p_operator
from publicpapers.checks.rounding import as_location, as_printed, meets_printed, printed_bin, quotient_image
from publicpapers.checks.special import normal_two_tailed, student_t_two_tailed
from publicpapers.checks.truncation import agrees_with_printed, mark_truncation, point_ratio, truncation_accepts
from publicpapers.labels import CONSISTENT, INCONSISTENT, NOT_APPLICABLE

_Z95 = Decimal("1.96")
_METHODS = {
    "bootstrap": "bootstrap",
    "percentile": "percentile",
    "wald": "wald",
    "z": "z",
    "large sample": "large-sample",
    "large-sample": "large-sample",
    "largesample": "large-sample",
    "asymptotic": "large-sample",
    "satterthwaite": "satterthwaite",
    "kenward roger": "kenward-roger",
    "kenward-roger": "kenward-roger",
    "welch": "welch",
}
_LARGE_SAMPLE = re.compile(r"large[\s\-]*sample|asymptotic", re.IGNORECASE)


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
        "test": test,
    }
    if data.get("se") not in (None, ""):
        out["se"] = as_printed(data.get("se"), "se")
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
        if Decimal(shown) <= 0:
            raise ExtractionError("bad_df", "df must be positive.")
        # Whole df stays an int so an existing fingerprint does not change.
        out["df"] = int(shown) if "." not in shown else shown
    if ("ci_low" in out) ^ ("ci_high" in out):
        raise ExtractionError("incomplete", "Send both ci_low and ci_high, or neither.")
    if "se" not in out and "ci_low" not in out:
        raise ExtractionError(
            "incomplete",
            "A regression row needs se, or both ci_low and ci_high so SE can be derived.",
        )
    method = _normalize_method(data.get("method"))
    if method:
        out["method"] = method
    return out


def _normalize_method(value: object) -> str | None:
    if value in (None, ""):
        return None
    token = " ".join(str(value).strip().lower().replace("_", "-").split())
    method = _METHODS.get(token) or _METHODS.get(token.replace("-", " "))
    if method is None:
        raise ExtractionError(
            "bad_method",
            "method is wald, z, large-sample, satterthwaite, kenward-roger, welch, bootstrap, or percentile.",
        )
    return method


def large_sample_documented(quote: str | None) -> bool:
    return bool(quote) and _LARGE_SAMPLE.search(quote) is not None


def _df_value(extraction: dict) -> float | None:
    df = extraction.get("df")
    if df in (None, ""):
        return None
    return float(df)


def _use_normal(extraction: dict, quote: str | None) -> bool:
    """Normal approximation when df is absent.

    A printed df, including a fractional Satterthwaite or Kenward-Roger df,
    uses the t distribution. With no df, z / Wald uses the normal curve.
    large-sample does too only when the quote documents it. Otherwise the
    p part is left not_applicable.
    """
    if (extraction.get("test") or "z") != "t":
        return True
    if _df_value(extraction) is not None:
        return False
    method = str(extraction.get("method") or "")
    if method in {"z", "wald"}:
        return True
    if method == "large-sample" and large_sample_documented(quote):
        return True
    return False


def _critical(df: float | None) -> Decimal:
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


def _p_span(stat_low: Decimal, stat_high: Decimal, *, test: str, df: float | None) -> tuple[float, float]:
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

    center = float(parse_reported(number, p_value=True))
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


def _se_image(extraction: dict, crit: Decimal) -> tuple[Decimal, Decimal] | None:
    """Printed SE bin, or the bin implied by the CI and the critical value."""
    if extraction.get("se"):
        low, high = printed_bin(extraction["se"])
        if high <= 0:
            return None
        return low, high
    if not extraction.get("ci_low") or not extraction.get("ci_high") or crit is None or crit <= 0:
        return None
    low_lo, low_hi = printed_bin(extraction["ci_low"])
    high_lo, high_hi = printed_bin(extraction["ci_high"])
    width_lo = high_lo - low_hi
    width_hi = high_hi - low_lo
    if width_hi <= 0:
        return None
    span = Decimal(2) * crit
    low = width_lo / span
    high = width_hi / span
    if high <= 0:
        return None
    if low <= 0:
        low = high / Decimal(1000)
    return low, high


def _clearly_asymmetric(beta: str, ci_low: str, ci_high: str) -> bool:
    """True when no rounding of the printed interval is symmetric around beta."""
    b_low, b_high = printed_bin(beta)
    low_lo, low_hi = printed_bin(ci_low)
    high_lo, high_hi = printed_bin(ci_high)
    left_lo, left_hi = b_low - low_hi, b_high - low_lo
    right_lo, right_hi = high_lo - b_high, high_hi - b_low
    return not (left_lo < right_hi and right_lo < left_hi)


def regression_result(extraction: dict, quote: str | None = None) -> tuple[str, dict]:
    beta = extraction["beta"]
    if extraction.get("method") in {"bootstrap", "percentile"}:
        return NOT_APPLICABLE, {
            "check": "regression_row",
            "reason": "not_wald",
            "method": extraction.get("method"),
            "summary": "Bootstrap and percentile intervals are not compared with beta ± critical·SE.",
        }
    if (
        extraction.get("ci_low")
        and extraction.get("ci_high")
        and _clearly_asymmetric(beta, extraction["ci_low"], extraction["ci_high"])
    ):
        return NOT_APPLICABLE, {
            "check": "regression_row",
            "reason": "asymmetric_interval",
            "summary": "The interval is not symmetric around the coefficient once rounding is allowed.",
        }
    se = extraction.get("se")
    test = extraction.get("test") or "z"
    df = extraction.get("df")
    df_value = _df_value(extraction)
    use_normal = _use_normal(extraction, quote)
    # A t row with no df and no stated z, Wald, or documented large-sample
    # method cannot pick a critical value. beta/SE itself does not need one.
    skip_tail = test == "t" and df_value is None and not use_normal
    derived = not se
    crit = None if skip_tail else _critical(df_value if test == "t" and not use_normal else None)
    se_image = _se_image(extraction, crit) if crit is not None or se else None
    ratio = None if se_image is None or se_image[0] <= 0 else quotient_image(printed_bin(beta), se_image)
    failures: list[str] = []
    checked = 0
    used_truncation = False
    evidence: dict = {
        "check": "regression_row",
        "beta": beta,
        "se": se,
        "test": test,
        "df": df,
    }
    if derived and se_image is not None:
        evidence["se_low"] = format(se_image[0], "f")
        evidence["se_high"] = format(se_image[1], "f")
        evidence["se_from_ci"] = True
    if extraction.get("statistic"):
        checked += 1
        agreed = False
        if ratio is not None:
            agreed, truncated = agrees_with_printed(
                ratio[0],
                ratio[1],
                extraction["statistic"],
                point_ratio(beta, se) if se else None,
            )
            used_truncation = used_truncation or truncated
        # A printed SE can itself be truncated from beta / t. Accept that
        # identity when the relative gap is inside the tolerance.
        if not agreed and se and truncation_accepts(se, point_ratio(beta, extraction["statistic"])):
            agreed = True
            used_truncation = True
        if not agreed:
            failures.append(f"{test} is not beta / SE")
        else:
            evidence["statistic"] = extraction["statistic"]
    if extraction.get("p"):
        evidence["p_reported"] = extraction["p"]
        if skip_tail:
            evidence["p_part"] = NOT_APPLICABLE
            evidence["p_reason"] = "df_not_printed"
        else:
            checked += 1
            if ratio is None:
                failures.append("SE is not a positive number, so p was not recomputed")
            else:
                p_df = None if use_normal or test != "t" else df_value
                p_low, p_high = _p_span(ratio[0], ratio[1], test="z" if p_df is None else "t", df=p_df)
                evidence["p_recomputed"] = (p_low + p_high) / 2.0
                evidence["p_interval"] = [p_low, p_high]
                if not _p_matches(p_low, p_high, extraction["p"]):
                    failures.append("the p implied by beta / SE does not meet the printed p")
    if extraction.get("ci_low") and extraction.get("ci_high"):
        evidence["ci_low"] = extraction["ci_low"]
        evidence["ci_high"] = extraction["ci_high"]
        if skip_tail:
            evidence["ci_part"] = NOT_APPLICABLE
            evidence["ci_reason"] = "df_not_printed"
        elif derived:
            evidence["crit"] = format(crit, "f")
            # The interval is the source of SE. Checking it against itself adds nothing.
            checked += 1
        else:
            evidence["crit"] = format(crit, "f")
            checked += 1
            if se_image is None or se_image[0] <= 0:
                failures.append("SE is not a positive number, so the interval was not recomputed")
            else:
                se_low, se_high = se_image
                b_low, b_high = printed_bin(beta)
                low_image = (b_low - crit * se_high, b_high - crit * se_low)
                high_image = (b_low + crit * se_low, b_high + crit * se_high)
                beta_point = parse_reported(beta)
                se_point = parse_reported(se) if se else None
                low_exact = None if se_point is None else beta_point - crit * se_point
                high_exact = None if se_point is None else beta_point + crit * se_point
                low_ok, low_cut = agrees_with_printed(
                    low_image[0], low_image[1], extraction["ci_low"], low_exact
                )
                high_ok, high_cut = agrees_with_printed(
                    high_image[0], high_image[1], extraction["ci_high"], high_exact
                )
                used_truncation = used_truncation or low_cut or high_cut
                if not low_ok:
                    failures.append("the lower interval bound does not meet beta − critical·SE")
                if not high_ok:
                    failures.append("the upper interval bound does not meet beta + critical·SE")
    if checked == 0:
        reason = "df_not_printed" if skip_tail else "nothing to recompute"
        summary = (
            "df is not printed, and the row does not state a z, Wald, or documented large-sample method, so p was not compared."
            if skip_tail
            else "The row has a coefficient and SE but no t, z, p, or interval to compare."
        )
        return NOT_APPLICABLE, {
            "check": "regression_row",
            "reason": reason,
            "summary": summary,
        }
    summary = "Recomputed the regression row from the coefficient and its standard error."
    if failures:
        summary = "Recomputed regression row: " + "; ".join(failures) + "."
    evidence["consistent"] = not failures
    evidence["summary"] = summary
    if not failures and used_truncation:
        mark_truncation(evidence)
    return (INCONSISTENT if failures else CONSISTENT), evidence
