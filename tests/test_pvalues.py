from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.special import student_t_two_tailed
from publicpapers.labels import (
    CONSISTENT,
    P_VALUE_MISMATCH,
    SIGNIFICANCE_THRESHOLD_MISMATCH,
)


def _printed_p(statistic: str, df: int, places: int = 3) -> str:
    from decimal import Decimal, ROUND_HALF_UP

    p = student_t_two_tailed(float(statistic), df)
    quant = Decimal(10) ** -places
    rounded = Decimal(str(p)).quantize(quant, rounding=ROUND_HALF_UP)
    return format(rounded, f".{places}f")


def test_a_small_f_p_is_not_rounded_to_one_millionth():
    from publicpapers.service import _format_p_for_display, sanitize_evidence

    _label, evidence = pvalue_result(
        {"check": "pvalue", "test": "f", "statistic": "11.06", "df": 4, "df2": 55, "p": "0.001"}
    )
    stored = evidence["p_recomputed"]
    assert stored != 1e-6
    assert 1e-7 < stored < 1e-5
    assert evidence["p_interval"][0] != evidence["p_interval"][1]
    shown = sanitize_evidence(evidence)
    assert shown["p_recomputed"] == stored
    assert shown["p_interval"][0] != shown["p_interval"][1]
    text = _format_p_for_display(stored)
    assert "e" in text
    assert text != "1e-06"


def test_matching_t_is_consistent_and_a_far_p_on_the_same_side_is_not():
    reported = _printed_p("1.00", 60, places=2)
    # t(60) = 1 is near p = 0.32, safely above 0.05.
    assert float(reported) > 0.2
    label, evidence = pvalue_result(
        {
            "test": "t",
            "statistic": "1.00",
            "df": 60,
            "p": reported,
            "comparison": "=",
            "tails": 2,
        }
    )
    assert label == CONSISTENT
    assert evidence["test"] == "t"

    label, evidence = pvalue_result(
        {
            "test": "t",
            "statistic": "1.00",
            "df": 60,
            "p": ".80",
            "comparison": "=",
            "tails": 2,
        }
    )
    assert label == P_VALUE_MISMATCH
    assert evidence["p_recomputed"] == student_t_two_tailed(1.0, 60)


def test_significance_threshold_disagreement():
    # t(18) = 4 is far below 0.05. Reporting p = .80 crosses the threshold.
    label, _ = pvalue_result(
        {
            "test": "t",
            "statistic": "4.00",
            "df": 18,
            "p": ".80",
            "comparison": "=",
        }
    )
    assert label == SIGNIFICANCE_THRESHOLD_MISMATCH


def test_zero_f_and_chi_square_recompute_to_one():
    for test, extra in (("f", {"df": 1, "df2": 75}), ("chi_square", {"df": 1})):
        for statistic in (".00", "0.00", "0"):
            label, evidence = pvalue_result(
                {"test": test, "statistic": statistic, "p": "1.00", "comparison": "=", **extra}
            )
            assert evidence["p_recomputed"] == 1.0
            assert label == CONSISTENT


def test_f_chi_square_z_and_r():
    from publicpapers.checks.special import (
        chi2_survival,
        f_survival,
        normal_two_tailed,
        student_t_two_tailed,
    )
    from decimal import Decimal, ROUND_HALF_UP

    def show(p, places=3):
        quant = Decimal(10) ** -places
        # Decimal(float) is binary; format through a rounded string first.
        text = format(p, f".{places + 6}f")
        rounded = Decimal(text).quantize(quant, rounding=ROUND_HALF_UP)
        return format(rounded, f".{places}f")

    f_p = show(f_survival(1.5, 2, 40))
    label, _ = pvalue_result(
        {"test": "F", "statistic": "1.50", "df": 2, "df2": 40, "p": f_p, "comparison": "="}
    )
    assert label == CONSISTENT

    chi_p = show(chi2_survival(3.0, 4))
    label, _ = pvalue_result(
        {"test": "chi_square", "statistic": "3.00", "df": 4, "p": chi_p, "comparison": "="}
    )
    assert label == CONSISTENT

    z_p = show(normal_two_tailed(1.0))
    label, _ = pvalue_result(
        {"test": "z", "statistic": "1.00", "p": z_p, "comparison": "="}
    )
    assert label == CONSISTENT

    # r = .30 with df = 40. A badly matched p is a mismatch.
    t_stat = 0.30 * (40 / (1 - 0.30**2)) ** 0.5
    r_p = show(student_t_two_tailed(t_stat, 40))
    label, _ = pvalue_result(
        {"test": "r", "statistic": ".30", "df": 40, "p": r_p, "comparison": "="}
    )
    assert label == CONSISTENT
    label, _ = pvalue_result(
        {"test": "r", "statistic": ".30", "df": 40, "p": ".90", "comparison": "="}
    )
    assert label == P_VALUE_MISMATCH


def test_printed_p_bounds_are_inequalities():
    from publicpapers.checks.coerce import normalize_extraction

    forms = ["<0.001", "< .05", "p<.001", "≤0.01", "> 0.10"]
    for printed in forms:
        data = normalize_extraction(
            {"check": "pvalue", "test": "t", "statistic": "4.00", "df": 18, "p": printed},
            "statistic",
        )
        assert data["comparison"] in {"<", ">", "≤", "≥"}
        assert not any(mark in data["p"] for mark in "<>≤≥=")
    low = pvalue_result(
        {"test": "t", "statistic": "4.00", "df": 18, "p": "<0.001"}
    )
    assert low[0] == CONSISTENT
    assert low[1]["comparison"] == "<"
    high = pvalue_result(
        {"test": "t", "statistic": "4.00", "df": 18, "p": "> 0.10"}
    )
    assert high[0] == SIGNIFICANCE_THRESHOLD_MISMATCH
    assert high[1]["comparison"] == ">"
    inclusive = pvalue_result(
        {"test": "t", "statistic": "4.00", "df": 18, "p": "≤0.01"}
    )
    assert inclusive[0] == CONSISTENT
    assert inclusive[1]["comparison"] == "≤"


def test_inequality_holds_when_the_recomputed_p_is_under_the_bound():
    label, _ = pvalue_result(
        {
            "test": "t",
            "statistic": "4.00",
            "df": 18,
            "p": ".05",
            "comparison": "<",
        }
    )
    assert label == CONSISTENT
    label, _ = pvalue_result(
        {
            "test": "t",
            "statistic": "0.20",
            "df": 40,
            "p": ".05",
            "comparison": "<",
        }
    )
    assert label == SIGNIFICANCE_THRESHOLD_MISMATCH
