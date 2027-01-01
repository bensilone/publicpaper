"""Odds, risk, and hazard ratio intervals.

On the log scale a Wald interval is symmetric: the log of the estimate is
the midpoint of the log bounds. The same interval implies a two-tailed p
from z = log(estimate) / SE, with SE = (log high − log low) / (2 × 1.96).
"""

from __future__ import annotations

import re
from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported, split_p_operator
from publicpapers.checks.regression import _p_matches
from publicpapers.checks.rounding import as_location, as_printed, ln_image, printed_bin
from publicpapers.checks.special import normal_two_tailed
from publicpapers.checks.truncation import mark_truncation, truncation_accepts
from publicpapers.labels import CONSISTENT, INCONSISTENT, NOT_APPLICABLE

_WIDTH = Decimal("3.92")  # 2 × 1.96
_P_METHODS = {
    "wald": "wald",
    "chi2": "chi2",
    "chi-square": "chi2",
    "chi square": "chi2",
    "chisq": "chi2",
    "chi-sq": "chi2",
    "yates": "chi2",
    "fisher": "fisher",
    "fisher-exact": "fisher",
    "fisher exact": "fisher",
    "lr": "lr",
    "likelihood": "lr",
    "likelihood-ratio": "lr",
    "likelihood ratio": "lr",
    "unknown": "unknown",
}
_OTHER_P_TEST = re.compile(
    r"yates|chi[\s\-]*squares?|chisq|chi2|fisher|likelihood[\s\-]*ratio",
    re.IGNORECASE,
)


def normalize_ratio(data: dict, item_kind: str | None) -> dict:
    if item_kind == "reference":
        raise ExtractionError("bad_check", "ratio_ci is for a statistic or a table, not a reference.")
    ratio = str(data.get("ratio") or "OR").strip().upper()
    if ratio not in {"OR", "RR", "HR"}:
        raise ExtractionError("bad_ratio", "ratio must be OR, RR, or HR.")
    out: dict = {
        "check": "ratio_ci",
        "location": as_location(data.get("location")),
        "ratio": ratio,
        "estimate": as_printed(data.get("estimate"), "estimate"),
    }
    for field in ("ci_low", "ci_high"):
        if data.get(field) not in (None, ""):
            out[field] = as_printed(data.get(field), field)
    if ("ci_low" in out) ^ ("ci_high" in out):
        raise ExtractionError("incomplete", "Send both ci_low and ci_high, or neither.")
    if data.get("p") not in (None, ""):
        operator, number = split_p_operator(str(data.get("p")))
        printed = as_printed(number, "p")
        out["p"] = f"{operator}{printed}" if operator else printed
    p_method = _normalize_p_method(data.get("p_method"))
    if p_method:
        out["p_method"] = p_method
    method = str(data.get("method") or "").strip().lower().replace("_", "-")
    if method in {"exact", "firth", "profile", "profile-likelihood"}:
        out["method"] = "profile" if method.startswith("profile") else method
    elif method not in {"", "wald"}:
        raise ExtractionError("bad_method", "method is wald, exact, firth, or profile.")
    return out


def _normalize_p_method(value: object) -> str | None:
    if value in (None, ""):
        return None
    token = " ".join(str(value).strip().lower().replace("_", "-").split())
    folded = token.replace("-", " ")
    method = _P_METHODS.get(token) or _P_METHODS.get(folded)
    if method is None:
        raise ExtractionError(
            "bad_p_method",
            "p_method is wald, chi2, fisher, lr, or unknown.",
        )
    return method


def quote_names_wald(quote: str | None) -> bool:
    return bool(quote) and re.search(r"wald", quote, re.IGNORECASE) is not None


def p_method_in_quote(method: str, quote: str) -> bool:
    """The quote has to name the test the submission claims for p."""
    if method in {"", "unknown"}:
        return True
    if method == "wald":
        return quote_names_wald(quote)
    if method == "chi2":
        return re.search(r"yates|chi[\s\-]*squares?|chisq|chi2|χ", quote, re.IGNORECASE) is not None
    if method == "fisher":
        return re.search(r"fisher", quote, re.IGNORECASE) is not None
    if method == "lr":
        return re.search(r"likelihood", quote, re.IGNORECASE) is not None
    return False


def quote_names_other_p_test(quote: str | None) -> bool:
    return bool(quote) and _OTHER_P_TEST.search(quote) is not None


def p_comparison(extraction: dict, quote: str | None) -> tuple[bool, str]:
    """Whether the printed p is the Wald p of this interval.

    A missing test is not a mismatch. Chi-square, Fisher, and likelihood-ratio
    p values are not compared with the interval. Wald is compared when
    p_method says so, or when the quote itself says the p is Wald and does
    not name a different test.
    """
    method = str(extraction.get("p_method") or "")
    if method in {"chi2", "fisher", "lr", "unknown"}:
        return False, f"p_method_{method}"
    other = quote_names_other_p_test(quote)
    wald = quote_names_wald(quote)
    if method == "wald":
        if other and not wald:
            return False, "quote_names_a_different_test"
        return True, "wald"
    if wald and not other:
        return True, "quote_wald"
    if other:
        return False, "quote_names_a_different_test"
    return False, "p_test_not_stated"


def _point_p(estimate: str, ci_low: str, ci_high: str) -> float | None:
    """Two-tailed p from the printed centers, not from the rounding-bin corners."""
    est = parse_reported(estimate)
    low = parse_reported(ci_low)
    high = parse_reported(ci_high)
    if est <= 0 or low <= 0 or high <= low:
        return None
    se = (high.ln() - low.ln()) / _WIDTH
    if se <= 0:
        return None
    return normal_two_tailed(float(est.ln() / se))


def _midpoint(low: tuple[Decimal, Decimal], high: tuple[Decimal, Decimal]) -> tuple[Decimal, Decimal] | None:
    left = ln_image(low)
    right = ln_image(high)
    if left is None or right is None:
        return None
    corners = (
        (left[0] + right[0]) / 2,
        (left[0] + right[1]) / 2,
        (left[1] + right[0]) / 2,
        (left[1] + right[1]) / 2,
    )
    return min(corners), max(corners)


def ratio_result(extraction: dict, quote: str | None = None) -> tuple[str, dict]:
    if "ci_low" not in extraction or "ci_high" not in extraction:
        return NOT_APPLICABLE, {
            "check": "ratio_ci",
            "reason": "no interval",
            "summary": "The ratio has no interval to recompute.",
        }
    method = str(extraction.get("method") or "")
    if method in {"exact", "firth", "profile"}:
        return NOT_APPLICABLE, {
            "check": "ratio_ci",
            "reason": "not_wald",
            "method": method,
            "summary": "Exact, Firth, and profile-likelihood intervals are not log-symmetric, so they are not compared.",
        }
    low = parse_reported(extraction["ci_low"])
    high = parse_reported(extraction["ci_high"])
    if low > 0 and high / low > 20:
        return NOT_APPLICABLE, {
            "check": "ratio_ci",
            "reason": "wide_interval",
            "summary": "The interval is too wide for a log-symmetric comparison.",
        }
    estimate = extraction["estimate"]
    low_bin = printed_bin(extraction["ci_low"])
    high_bin = printed_bin(extraction["ci_high"])
    est_ln = ln_image(printed_bin(estimate))
    mid = _midpoint(low_bin, high_bin)
    if est_ln is None or mid is None:
        return NOT_APPLICABLE, {
            "check": "ratio_ci",
            "reason": "non_positive",
            "summary": "A ratio and its interval have to be positive.",
        }
    failures: list[str] = []
    used_truncation = False
    if not (est_ln[0] < mid[1] and est_ln[1] >= mid[0]):
        low_pt = parse_reported(extraction["ci_low"])
        high_pt = parse_reported(extraction["ci_high"])
        geomean = (low_pt * high_pt).sqrt() if low_pt > 0 and high_pt > 0 else None
        if truncation_accepts(estimate, geomean):
            used_truncation = True
        else:
            failures.append("the interval is not symmetric around the estimate on the log scale")
    evidence: dict = {
        "check": "ratio_ci",
        "ratio": extraction.get("ratio") or "OR",
        "estimate": estimate,
        "ci_low": extraction["ci_low"],
        "ci_high": extraction["ci_high"],
    }
    if extraction.get("p"):
        compare, why = p_comparison(extraction, quote)
        evidence["p_reported"] = extraction["p"]
        if extraction.get("p_method"):
            evidence["p_method"] = extraction["p_method"]
        if not compare:
            evidence["p_part"] = NOT_APPLICABLE
            evidence["p_reason"] = why
        else:
            high_ln = ln_image(high_bin)
            low_ln = ln_image(low_bin)
            if high_ln is None or low_ln is None:
                failures.append("the interval is not positive, so p was not recomputed")
            else:
                # Point SE uses the printed centers. Bin corners are only the range:
                # a lower bound of 1.00 includes values just below 1, and averaging
                # those extreme p-values is not the p of the printed estimate.
                point = _point_p(estimate, extraction["ci_low"], extraction["ci_high"])
                gaps = (
                    (high_ln[0] - low_ln[1]) / _WIDTH,
                    (high_ln[1] - low_ln[0]) / _WIDTH,
                )
                se_low, se_high = min(gaps), max(gaps)
                probabilities: list[float] = []
                if se_high > 0:
                    for log_est in est_ln:
                        for se in (se_low, se_high):
                            if se > 0:
                                probabilities.append(normal_two_tailed(float(log_est / se)))
                    if probabilities and min(log_est / se for log_est in est_ln for se in (se_low, se_high) if se > 0) < 0 < max(
                        log_est / se for log_est in est_ln for se in (se_low, se_high) if se > 0
                    ):
                        probabilities.append(1.0)
                if point is None and not probabilities:
                    failures.append("the interval does not have a positive width, so p was not recomputed")
                else:
                    if probabilities:
                        evidence["p_interval"] = [min(probabilities), max(probabilities)]
                    if point is not None:
                        evidence["p_recomputed"] = point
                    elif probabilities:
                        evidence["p_recomputed"] = probabilities[0]
                    compared_low, compared_high = evidence.get("p_interval", [point, point])
                    if not _p_matches(float(compared_low), float(compared_high), extraction["p"]):
                        failures.append("the p implied by the interval does not meet the printed p")
    summary = "Recomputed the ratio interval on the log scale."
    if failures:
        summary = "Recomputed ratio interval: " + "; ".join(failures) + "."
    evidence["consistent"] = not failures
    evidence["summary"] = summary
    if not failures and used_truncation:
        mark_truncation(evidence)
    return (INCONSISTENT if failures else CONSISTENT), evidence
