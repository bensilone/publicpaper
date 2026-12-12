"""Odds, risk, and hazard ratio intervals.

On the log scale a Wald interval is symmetric: the log of the estimate is
the midpoint of the log bounds. The same interval implies a two-tailed p
from z = log(estimate) / SE, with SE = (log high − log low) / (2 × 1.96).
"""

from __future__ import annotations

from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported, split_p_operator
from publicpapers.checks.regression import _p_matches
from publicpapers.checks.rounding import as_location, as_printed, ln_image, printed_bin
from publicpapers.checks.special import normal_two_tailed
from publicpapers.labels import CONSISTENT, INCONSISTENT, NOT_APPLICABLE

_WIDTH = Decimal("3.92")  # 2 × 1.96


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
    method = str(data.get("method") or "").strip().lower().replace("_", "-")
    if method in {"exact", "firth", "profile", "profile-likelihood"}:
        out["method"] = "profile" if method.startswith("profile") else method
    elif method not in {"", "wald"}:
        raise ExtractionError("bad_method", "method is wald, exact, firth, or profile.")
    return out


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


def ratio_result(extraction: dict) -> tuple[str, dict]:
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
    if not (est_ln[0] < mid[1] and est_ln[1] >= mid[0]):
        failures.append("the interval is not symmetric around the estimate on the log scale")
    evidence: dict = {
        "check": "ratio_ci",
        "ratio": extraction.get("ratio") or "OR",
        "estimate": estimate,
        "ci_low": extraction["ci_low"],
        "ci_high": extraction["ci_high"],
    }
    if extraction.get("p"):
        high_ln = ln_image(high_bin)
        low_ln = ln_image(low_bin)
        if high_ln is None or low_ln is None:
            failures.append("the interval is not positive, so p was not recomputed")
        else:
            # SE = (log high − log low) / 3.92, over the bins.
            gaps = (
                (high_ln[0] - low_ln[1]) / _WIDTH,
                (high_ln[1] - low_ln[0]) / _WIDTH,
            )
            se_low, se_high = min(gaps), max(gaps)
            if se_high <= 0:
                failures.append("the interval does not have a positive width, so p was not recomputed")
            else:
                # z = log(estimate) / SE. Sample the corners.
                z_values = []
                for log_est in est_ln:
                    for se in (se_low, se_high):
                        if se > 0:
                            z_values.append(float(log_est / se))
                if not z_values:
                    failures.append("the interval does not have a positive width, so p was not recomputed")
                else:
                    probabilities = [normal_two_tailed(z) for z in z_values]
                    # Two-tailed p is largest near z = 0. Include 0 when the z image crosses it.
                    if min(z_values) < 0 < max(z_values):
                        probabilities.append(1.0)
                    p_low, p_high = min(probabilities), max(probabilities)
                    evidence["p_recomputed"] = (p_low + p_high) / 2.0
                    evidence["p_interval"] = [p_low, p_high]
                    evidence["p_reported"] = extraction["p"]
                    if not _p_matches(p_low, p_high, extraction["p"]):
                        failures.append("the p implied by the interval does not meet the printed p")
    summary = "Recomputed the ratio interval on the log scale."
    if failures:
        summary = "Recomputed ratio interval: " + "; ".join(failures) + "."
    evidence["consistent"] = not failures
    evidence["summary"] = summary
    return (INCONSISTENT if failures else CONSISTENT), evidence
