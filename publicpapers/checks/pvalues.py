"""Recompute a p-value from a test statistic, statcheck-style.

Supported tests are two-tailed t, z, and r by default, and one-tailed F and
chi-square. Equality is consistent when the p-value interval implied by the
statistic's rounding overlaps the rounding bin of the reported p. An
inequality is consistent when some statistic inside the rounding bin
satisfies it. When both the report and the recomputation are decisive about
the 0.05 threshold and they disagree, the label is
significance_threshold_mismatch. Otherwise a failed match is p_value_mismatch.
"""

from __future__ import annotations

import math
from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import (
    ascii_number,
    decimal_places,
    parse_reported,
    require_number_str,
    rounding_bin,
    split_p_operator,
)
from publicpapers.checks.special import (
    chi2_survival,
    f_survival,
    normal_one_tailed_upper,
    normal_two_tailed,
    student_t_one_tailed_upper,
    student_t_two_tailed,
)
from publicpapers.labels import (
    CONSISTENT,
    P_VALUE_MISMATCH,
    SIGNIFICANCE_THRESHOLD_MISMATCH,
)

_ALPHA = Decimal("0.05")
_TEST_ALIASES = {
    "t": "t",
    "t_test": "t",
    "ttest": "t",
    "student_t": "t",
    "students_t": "t",
    "student": "t",
    "welch": "welch",
    "welch_t": "welch",
    "welchs_t": "welch",
    "z": "z",
    "z_test": "z",
    "ztest": "z",
    "f": "f",
    "f_test": "f",
    "ftest": "f",
    "anova": "f",
    "r": "r",
    "correlation": "r",
    "pearson": "r",
    "pearson_r": "r",
    "chi_square": "chi_square",
    "chi_squared": "chi_square",
    "chisquare": "chi_square",
    "chisquared": "chi_square",
    "chi2": "chi_square",
    "chisq": "chi_square",
    "chi_sq": "chi_square",
}


def canonical_test_name(raw: object) -> str | None:
    """Map a printed or submitted test name onto t, welch, z, f, chi_square, or r."""
    token = str(raw or "").strip().lower()
    if not token:
        return None
    token = (
        token.replace("χ", "chi")
        .replace("²", "2")
        .replace("^2", "2")
        .replace("'", "")
        .replace("’", "")
    )
    token = "_".join(part for part in token.replace("-", "_").replace(" ", "_").split("_") if part)
    return _TEST_ALIASES.get(token)


def _as_float(raw: str) -> float:
    return float(parse_reported(raw))


def _df(extraction: dict, field: str, *, required: bool) -> float | None:
    value = extraction.get(field)
    if value is None:
        if required:
            raise ExtractionError("incomplete", f"{field} is required for this test.")
        return None
    if isinstance(value, bool):
        raise ExtractionError("incomplete", f"{field} must be a number.")
    if isinstance(value, int):
        return float(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return _as_float(ascii_number(value))
    raise ExtractionError("incomplete", f"{field} must be a number.")


def _require_sample_size(value: float, field: str, *, allow_fraction: bool) -> None:
    if value <= 0:
        raise ExtractionError("bad_df", f"{field} must be positive.")
    whole = abs(value - round(value)) <= 1e-9
    if not whole and not allow_fraction:
        raise ExtractionError(
            "bad_df",
            f"{field} must be a positive integer. A fractional df is accepted "
            'for a Welch t test (test "welch") and for an F test.',
        )


def _p_of(test: str, statistic: float, df1: float | None, df2: float | None, tails: int) -> float:
    if test in {"t", "welch"}:
        if df1 is None or df1 <= 0:
            raise ExtractionError("incomplete", "df is required for a t test and must be positive.")
        if tails == 1:
            return student_t_one_tailed_upper(statistic, df1)
        return student_t_two_tailed(statistic, df1)
    if test == "z":
        if tails == 1:
            return normal_one_tailed_upper(statistic)
        return normal_two_tailed(statistic)
    if test == "f":
        if df1 is None or df2 is None or df1 <= 0 or df2 <= 0 or statistic < 0:
            raise ExtractionError(
                "incomplete",
                "An F test needs positive df and df2, and a non-negative statistic.",
            )
        return f_survival(statistic, df1, df2)
    if test == "chi_square":
        if df1 is None or df1 <= 0 or statistic < 0:
            raise ExtractionError(
                "incomplete",
                "A chi-square test needs a positive df and a non-negative statistic.",
            )
        return chi2_survival(statistic, df1)
    if test == "r":
        if df1 is None or df1 <= 0:
            raise ExtractionError("incomplete", "An r test needs df or n, and df must be positive.")
        # Rounding bins can step slightly past ±1. Clip only the evaluated point.
        if abs(statistic) > 1:
            statistic = math.copysign(1.0, statistic)
        if abs(statistic) == 1:
            p_two = 0.0
        else:
            t_stat = statistic * (df1 / (1.0 - statistic * statistic)) ** 0.5
            p_two = student_t_two_tailed(t_stat, df1)
        if tails == 1:
            return p_two / 2.0 if statistic >= 0 else 1.0 - p_two / 2.0
        return p_two
    raise ExtractionError("incomplete", "test must be t, z, f, chi_square, or r.")


def pvalue_result(extraction: dict) -> tuple[str, dict]:
    test = canonical_test_name(extraction.get("test"))
    if test is None:
        raise ExtractionError("incomplete", "test must be t, welch, z, f, chi_square, or r.")
    statistic_s = require_number_str(extraction.get("statistic"), "statistic")
    p_raw = extraction.get("p")
    comparison = str(extraction.get("comparison") or "=").strip()
    comparison = {"<=": "≤", ">=": "≥"}.get(comparison, comparison)
    if isinstance(p_raw, str):
        operator, number = split_p_operator(p_raw)
        if operator is not None:
            explicit = extraction.get("comparison")
            if explicit not in (None, "") and {"<=": "≤", ">=": "≥"}.get(str(explicit).strip(), str(explicit).strip()) != operator:
                raise ExtractionError(
                    "bad_comparison",
                    f"p is printed with {operator}, which does not match comparison {explicit!r}.",
                )
            comparison = operator
            p_raw = number
    if comparison not in {"=", "<", ">", "≤", "≥"}:
        raise ExtractionError("incomplete", "comparison must be =, <, >, ≤, or ≥.")
    reported = require_number_str(p_raw, "p")
    df1 = _df(extraction, "df", required=test in {"t", "welch", "f", "chi_square"})
    df2 = _df(extraction, "df2", required=test == "f")
    allow_fraction = test in {"welch", "f"}
    if df1 is not None:
        _require_sample_size(df1, "df", allow_fraction=allow_fraction)
    if df2 is not None:
        _require_sample_size(df2, "df2", allow_fraction=test == "f")
    n_raw = extraction.get("n")
    if n_raw not in (None, ""):
        n_parsed = _df({"n": n_raw}, "n", required=True)
        if n_parsed is None or abs(n_parsed - round(n_parsed)) > 1e-9 or n_parsed <= 0:
            raise ExtractionError(
                "bad_n",
                "n must be a positive integer. Thousands separators such as 1,050 are accepted.",
            )
    if test == "r" and df1 is None:
        n_value = extraction.get("n")
        if isinstance(n_value, int) and not isinstance(n_value, bool) and n_value > 0:
            df1 = float(n_value - 2)
        elif isinstance(n_value, str):
            parsed = _df({"n": n_value}, "n", required=True)
            if parsed is None or abs(parsed - round(parsed)) > 1e-9 or parsed <= 1:
                raise ExtractionError("bad_n", "n must be a positive integer greater than 1.")
            df1 = float(int(round(parsed)) - 2)
        else:
            raise ExtractionError("incomplete", "An r test needs df or n.")
    default_tails = 1 if test in {"f", "chi_square"} else 2
    tails = extraction.get("tails", default_tails)
    if tails not in (1, 2):
        raise ExtractionError("incomplete", "tails must be 1 or 2.")
    if test in {"f", "chi_square"}:
        tails = 1

    stat_lo, stat_hi = rounding_bin(statistic_s)
    # A two-tailed probability depends on |t|. Evaluate the printed sign's bin.
    reported_stat = _as_float(statistic_s)
    points = [float(stat_lo), float(stat_hi), reported_stat]
    if stat_lo < 0 < stat_hi:
        points.append(0.0)
    # F and chi-square cannot be negative. A printed 0, 0.00, or .00 has a
    # rounding bin that dips below zero; those endpoints are evaluated at 0.
    # A reported negative statistic is left unchanged so _p_of still rejects it.
    if test in {"f", "chi_square"} and reported_stat >= 0:
        points = [max(point, 0.0) for point in points]
    probabilities = [
        _p_of(test, point, df1, df2, int(tails)) for point in points
    ]
    p_point = _p_of(test, _as_float(statistic_s), df1, df2, int(tails))
    p_lo = min(probabilities)
    p_hi = max(probabilities)
    rep_lo, rep_hi = rounding_bin(reported, p_value=True)
    target = parse_reported(reported, p_value=True)

    if comparison == "=":
        consistent = p_lo < float(rep_hi) and float(rep_lo) <= p_hi
    elif comparison == "<":
        consistent = p_lo < float(target)
    elif comparison == "≤":
        consistent = p_lo <= float(target)
    elif comparison == ">":
        consistent = p_hi > float(target)
    else:
        consistent = p_hi >= float(target)

    reported_sig: bool | None
    if comparison in {"<", "≤"}:
        reported_sig = bool(target <= _ALPHA and target > 0)
    elif comparison in {">", "≥"}:
        reported_sig = False if target >= _ALPHA else None
    else:
        if target < _ALPHA:
            reported_sig = True
        elif target > _ALPHA:
            reported_sig = False
        else:
            reported_sig = None
    if p_hi < 0.05:
        recomputed_sig: bool | None = True
    elif p_lo >= 0.05:
        recomputed_sig = False
    else:
        recomputed_sig = None

    if consistent:
        label = CONSISTENT
    elif (
        reported_sig is not None
        and recomputed_sig is not None
        and reported_sig != recomputed_sig
    ):
        label = SIGNIFICANCE_THRESHOLD_MISMATCH
    else:
        label = P_VALUE_MISMATCH

    evidence = {
        "check": "pvalue",
        "test": test,
        "statistic": statistic_s,
        "df": df1,
        "df2": df2,
        "tails": int(tails),
        "p_reported": f"{comparison}{format(target, 'f')}" if comparison not in {"", "="} else format(target, "f"),
        "comparison": comparison,
        "p_recomputed": p_point,
        "p_interval": [p_lo, p_hi],
        "alpha": 0.05,
        "intervals_overlap": comparison == "=" and consistent,
        "decimal_places_p": decimal_places(reported, p_value=True),
    }
    return label, evidence
