"""Regressions for ALL-CAPS surnames, powers of ten, trailing-zero df, zero F, and spaced minuses."""

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported
from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.references import authors_match, family_name, reference_result, work_from_crossref
from publicpapers.grounding import appears, assert_grounded
from publicpapers.labels import CONSISTENT, REFERENCE_METADATA_MISMATCH
from publicpapers.resolver import ResolvedWork


CAPS_QUOTE = (
    "Li F, Cui Y, Zhao D, Bao H, Hao C. Outcome study of five cases. 2021."
)
POWER_QUOTE = "F (1,40) = 21.55, p < 10 −4"
DF_QUOTE = "t (29.00) = 0.03215, p = 0.9746"


def _crossref_caps() -> ResolvedWork:
    return work_from_crossref(
        {
            "DOI": "10.23736/S0031-0808.20.04247-0",
            "title": ["Outcome study of five cases receiving in-vitro fertilization"],
            "author": [
                {"given": "Fenghua", "family": "LI"},
                {"given": "Yuanqing", "family": "CUI"},
                {"given": "Dongmei", "family": "ZHAO"},
                {"given": "Hongchu", "family": "BAO"},
                {"given": "Cuifang", "family": "HAO"},
            ],
            "issued": {"date-parts": [[2021]]},
        }
    )


def test_all_caps_crossref_families_match_printed_initials():
    printed = ["Li F", "Cui Y", "Zhao D", "Bao H", "Hao C"]
    work = _crossref_caps()
    assert work.authors == ["LI, Fenghua", "CUI, Yuanqing", "ZHAO, Dongmei", "BAO, Hongchu", "HAO, Cuifang"]
    ok, _score, matched, count = authors_match(printed, work.authors, et_al=False)
    assert (ok, matched, count) == (True, 5, 5)
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": work.title,
            "authors": printed,
            "year": 2021,
            "doi": work.doi,
        },
        work,
    )
    assert label == CONSISTENT
    assert evidence["authors_printed_matched"] == "5/5"
    assert family_name("LI F") == "li"
    assert family_name("Fenghua LI") == "li"
    assert family_name("De Oliveira JA") == "de oliveira"
    assert family_name("Goulardins JB") == "goulardins"
    _label, partial = reference_result(
        {
            "check": "reference",
            "title": work.title,
            "authors": ["Li F", "Cui Y", "Zhao D", "Bao H", "Hao Z"],
            "year": 2021,
            "doi": work.doi,
        },
        work,
    )
    assert partial["authors_printed_matched"] == "4/5"
    mismatch, _evidence = reference_result(
        {
            "check": "reference",
            "title": work.title,
            "authors": ["Smith J", "Jones A", "Brown K"],
            "year": 2021,
            "doi": work.doi,
        },
        work,
    )
    assert mismatch == REFERENCE_METADATA_MISMATCH
    ok, _score, matched, count = authors_match(["Ng W"], ["Wei NG"], et_al=False)
    assert (ok, matched, count) == (True, 1, 1)


def test_power_of_ten_p_value_grounds_and_parses():
    assert parse_reported("1e-4") == parse_reported("0.0001")
    assert parse_reported("10^-4") == parse_reported("0.0001")
    assert parse_reported("10 −4") == parse_reported("0.0001")
    assert parse_reported("10⁻⁴") == parse_reported("0.0001")
    assert parse_reported("10 -4") == parse_reported("0.0001")
    try:
        parse_reported("10 - 4")
    except ExtractionError as exc:
        assert exc.code == "not_a_decimal"
    else:
        raise AssertionError("10 - 4 is subtraction, not a power of ten")

    for reported in ("<1e-4", "<0.0001", "<10^-4", "<10 −4"):
        extraction = {
            "check": "pvalue",
            "test": "f",
            "statistic": "21.55",
            "df": 1,
            "df2": 40,
            "p": reported,
        }
        from publicpapers.checks.coerce import normalize_extraction

        normalized = normalize_extraction(extraction, "statistic")
        assert_grounded(normalized, POWER_QUOTE, POWER_QUOTE, "statistic")
        label, evidence = pvalue_result(normalized)
        assert evidence["p_reported"].startswith("<")
        assert label == CONSISTENT

    assert appears("0.0001", POWER_QUOTE)
    assert not appears("1e-4", "the difference 10 - 4 = 6")
    assert not appears("0.0001", "the difference 10 - 4 = 6")
    try:
        assert_grounded(
            {
                "check": "pvalue",
                "test": "f",
                "statistic": "21.55",
                "df": 1,
                "df2": 40,
                "p": "<0.05",
            },
            POWER_QUOTE,
            POWER_QUOTE,
            "statistic",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
    else:
        raise AssertionError("a p value that is not in the quote was accepted")


def test_numeric_df_matches_trailing_zeros_in_the_quote():
    for df in (29, 29.0, "29.00"):
        extraction = {
            "check": "pvalue",
            "test": "t",
            "statistic": "0.03215",
            "df": df,
            "p": "0.9746",
        }
        assert_grounded(extraction, DF_QUOTE, DF_QUOTE, "statistic")
        label, _evidence = pvalue_result(extraction)
        assert label == CONSISTENT

    try:
        assert_grounded(
            {"check": "pvalue", "test": "t", "statistic": "0.03215", "df": 28, "p": "0.9746"},
            DF_QUOTE,
            DF_QUOTE,
            "statistic",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
        assert "df" in exc.message
    else:
        raise AssertionError("df 28 matched a quote that prints 29.00")

    assert appears("5.20", "mean score of 5.20")
    assert not appears("5.2", "mean score of 5.20")
    try:
        assert_grounded(
            {"check": "pvalue", "test": "t", "statistic": "0.03", "df": 29, "p": "0.9746"},
            DF_QUOTE,
            DF_QUOTE,
            "statistic",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
        assert "statistic" in exc.message
    else:
        raise AssertionError("a shorter statistic matched the printed statistic")


_FOODS_AUTHORS = [
    "Xiaodong Zhai",
    "Yuhong Xue",
    "Yue Sun",
    "Xingdan Ma",
    "Wanwan Ban",
    "Gobinath Marappan",
    "Haroon Elrasheid Tahir",
    "Xiaowei Huang",
    "Kunlong Wu",
    "Zhilong Chen",
    "Wenwu Zou",
    "Biao Liu",
    "Liang Zhang",
    "Zhikun Yang",
    "Jaroslav Katona",
]
_FOODS_PRINTED = [
    "Zhai X.",
    "Xue Y.",
    "Sun Y.",
    "Ma X.",
    "Ban W.",
    "Marappan G.",
    "Katona J.",
]
_FOODS_TITLE = (
    "Colorimetric Food Freshness Indicators for Intelligent Packaging: "
    "Progress, Shortcomings, and Promising Solutions"
)


def _foods_work():
    return work_from_crossref(
        {
            "DOI": "10.3390/foods14162813",
            "title": [_FOODS_TITLE],
            "author": [
                {"given": name.rsplit(" ", 1)[0], "family": name.rsplit(" ", 1)[1]}
                for name in _FOODS_AUTHORS
            ],
            "issued": {"date-parts": [[2025]]},
        }
    )


def test_apa_ellipsis_author_list_is_not_a_jaccard_mismatch():
    """DOI 10.3390/foods14162813 printed 7 of 15 authors with an ellipsis, not et al."""
    from publicpapers.checks.references import citation_has_ellipsis

    work = _foods_work()
    assert len(work.authors) == 15
    quotes = (
        "Zhai X., Xue Y., Sun Y., Ma X., Ban W., Marappan G., ... Katona J. "
        + _FOODS_TITLE
        + ". 2025.",
        "Zhai X., Xue Y., Sun Y., Ma X., Ban W., Marappan G., . . . Katona J. "
        + _FOODS_TITLE
        + ". 2025.",
        "Zhai X., Xue Y., Sun Y., Ma X., Ban W., Marappan G., … Katona J. "
        + _FOODS_TITLE
        + ". 2025.",
        "Zhai X. ... Marappan G. Katona J. " + _FOODS_TITLE + ". 2025.",
    )
    for quote in quotes:
        assert citation_has_ellipsis(quote)
        label, evidence = reference_result(
            {
                "check": "reference",
                "title": _FOODS_TITLE,
                "authors": _FOODS_PRINTED,
                "year": 2025,
                "doi": "10.3390/foods14162813",
            },
            work,
            quote=quote,
            citation=quote,
        )
        assert label == CONSISTENT, quote
        assert evidence["authors_printed_matched"] == "7/7"
        assert evidence["authors_match"] is True
        assert evidence["authors_jaccard"] == 1.0

    # The same seven names, with no ellipsis or et al., are not the whole record.
    bare = "Zhai X., Xue Y., Sun Y., Ma X., Ban W., Marappan G., Katona J. " + _FOODS_TITLE + ". 2025."
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": _FOODS_TITLE,
            "authors": _FOODS_PRINTED,
            "year": 2025,
            "doi": "10.3390/foods14162813",
        },
        work,
        quote=bare,
        citation=bare,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_printed_matched"] == "7/7"
    assert evidence["authors_jaccard"] == 0.4667

    fabricated = list(_FOODS_PRINTED)
    fabricated[2] = "Smith Z."
    bad_quote = quotes[0].replace("Sun Y.", "Smith Z.")
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": _FOODS_TITLE,
            "authors": fabricated,
            "year": 2025,
            "doi": "10.3390/foods14162813",
        },
        work,
        quote=bad_quote,
        citation=bad_quote,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_match"] is False
    assert evidence["authors_printed_matched"] == "6/7"

    # An ellipsis that only sits in a title does not abbreviate the author list.
    titled = "Zhai X., Xue Y. Progress... Shortcomings. 2025."
    assert citation_has_ellipsis(titled) is False
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": "Progress... Shortcomings",
            "authors": ["Zhai X.", "Xue Y."],
            "year": 2025,
            "doi": "10.3390/foods14162813",
        },
        work,
        quote=titled,
        citation=titled,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_jaccard"] == 0.1333


def test_spaced_scientific_notation_p_values_parse_and_ground():
    from publicpapers.checks.coerce import normalize_extraction
    from publicpapers.fingerprint import fingerprint

    assert parse_reported("10 −16", p_value=True) == parse_reported("1e-16")
    assert parse_reported("10 − 16", p_value=True) == parse_reported("1e-16")
    assert parse_reported("10 - 16", p_value=True) == parse_reported("1e-16")
    assert parse_reported("10\u2009−\u200916", p_value=True) == parse_reported("1e-16")
    assert parse_reported("10 -9", p_value=True) == parse_reported("1e-9")
    assert parse_reported("3.3 × 10 −6") == parse_reported("0.0000033")
    assert parse_reported("3.3 × 10 − 6") == parse_reported("0.0000033")
    assert parse_reported("3.3x10^-6") == parse_reported("0.0000033")
    assert parse_reported("3.3 * 10^{-6}") == parse_reported("0.0000033")
    try:
        parse_reported("10 - 4")
    except ExtractionError as exc:
        assert exc.code == "not_a_decimal"
    else:
        raise AssertionError("10 - 4 is subtraction, not a power of ten")
    try:
        parse_reported("10 − 16")
    except ExtractionError as exc:
        assert exc.code == "not_a_decimal"
    else:
        raise AssertionError("a bare spaced power is a p-value form, not a general decimal")

    cases = (
        (
            "z = 9.10, p < 10 −16",
            {"check": "pvalue", "test": "z", "statistic": "9.10", "p": "p < 10 −16"},
        ),
        (
            "z = 9.10, p < 10 − 12",
            {"check": "pvalue", "test": "z", "statistic": "9.10", "p": "< 10 − 12"},
        ),
        (
            "z = 9.10, p < 10\u2009−\u20099",
            {"check": "pvalue", "test": "z", "statistic": "9.10", "p": "<10 −9"},
        ),
        (
            "z = 9.10, p < 10 - 16",
            {"check": "pvalue", "test": "z", "statistic": "9.10", "p": "10 - 16", "comparison": "<"},
        ),
        (
            "t (20) = 8.10, P = 3.3 × 10 −6",
            {"check": "pvalue", "test": "t", "statistic": "8.10", "df": 20, "p": "P = 3.3 × 10 −6"},
        ),
        (
            "t (20) = 8.10, P = 3.3 × 10 −6",
            {"check": "pvalue", "test": "t", "statistic": "8.10", "df": 20, "p": "3.3 × 10 −6"},
        ),
        (
            "t (20) = 8.10, P = 3.3 × 10 −6",
            {"check": "pvalue", "test": "t", "statistic": "8.10", "df": 20, "p": "0.0000033"},
        ),
    )
    for quote, extraction in cases:
        normalized = normalize_extraction(extraction, "statistic")
        assert_grounded(normalized, quote, quote, "statistic")
        label, evidence = pvalue_result(normalized)
        assert evidence["p_reported"]
        fingerprint(normalized, "statistic")
        assert label in {CONSISTENT, "p_value_mismatch", "significance_threshold_mismatch"}

    assert appears("1e-16", "z = 9.10, p < 10 − 16", p_value=True)
    assert appears("0.0000033", "t (20) = 8.10, P = 3.3 × 10 −6")
    assert not appears("0.0001", "the difference 10 - 4 = 6")
    try:
        assert_grounded(
            {
                "check": "pvalue",
                "test": "z",
                "statistic": "9.10",
                "p": "<0.05",
            },
            "z = 9.10, p < 10 −16",
            "z = 9.10, p < 10 −16",
            "statistic",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
    else:
        raise AssertionError("a p value that is not in the quote was accepted")


ZERO_F_QUOTE = "(F (1, 75) =.00, p= .99, ηp 2 = .00)"
SPACED_MINUS_QUOTE = "Table 2. Mean difference − 0.86 (95% CI − 1.48 to − 0.24)."


def test_zero_f_statistic_is_accepted_and_recomputes():
    from publicpapers.checks.coerce import normalize_extraction
    from publicpapers.checks.special import chi2_survival, f_survival

    assert f_survival(0.0, 1, 75) == 1.0
    assert chi2_survival(0.0, 1) == 1.0

    for statistic in (".00", "0.00"):
        extraction = {
            "check": "pvalue",
            "test": "f",
            "statistic": statistic,
            "df": 1,
            "df2": 75,
            "p": ".99",
        }
        normalized = normalize_extraction(extraction, "statistic")
        assert_grounded(normalized, ZERO_F_QUOTE, ZERO_F_QUOTE, "statistic")
        label, evidence = pvalue_result(normalized)
        assert evidence["p_recomputed"] == 1.0
        assert evidence["p_interval"][1] == 1.0
        assert evidence["p_interval"][0] < 0.995
        assert label == CONSISTENT

    integer_zero = {
        "check": "pvalue",
        "test": "f",
        "statistic": "0",
        "df": 1,
        "df2": 75,
        "p": ".99",
    }
    label, evidence = pvalue_result(integer_zero)
    assert evidence["p_recomputed"] == 1.0
    assert evidence["p_interval"][1] == 1.0
    zero_quote = "(F (1, 75) = 0, p= .99)"
    assert_grounded(integer_zero, zero_quote, zero_quote, "statistic")

    chi_quote = "The test gave χ2 (1) = 0.00, p = 1.00."
    for statistic in (".00", "0.00"):
        extraction = {
            "check": "pvalue",
            "test": "chi_square",
            "statistic": statistic,
            "df": 1,
            "p": "1.00",
        }
        normalized = normalize_extraction(extraction, "statistic")
        assert_grounded(normalized, chi_quote, chi_quote, "statistic")
        label, evidence = pvalue_result(normalized)
        assert evidence["p_recomputed"] == 1.0
        assert label == CONSISTENT

    chi_zero = {
        "check": "pvalue",
        "test": "chi_square",
        "statistic": "0",
        "df": 1,
        "p": "1.00",
    }
    label, evidence = pvalue_result(chi_zero)
    assert evidence["p_recomputed"] == 1.0
    assert label == CONSISTENT
    chi_zero_quote = "The test gave χ2 (1) = 0, p = 1.00."
    assert_grounded(chi_zero, chi_zero_quote, chi_zero_quote, "statistic")

    try:
        pvalue_result(
            {"check": "pvalue", "test": "f", "statistic": "-0.01", "df": 1, "df2": 75, "p": ".99"}
        )
    except ExtractionError as exc:
        assert exc.code == "incomplete"
        assert "non-negative" in exc.message
    else:
        raise AssertionError("a negative F statistic was accepted")

    try:
        pvalue_result(
            {"check": "pvalue", "test": "chi_square", "statistic": "-0.01", "df": 1, "p": "1.00"}
        )
    except ExtractionError as exc:
        assert exc.code == "incomplete"
        assert "non-negative" in exc.message
    else:
        raise AssertionError("a negative chi-square statistic was accepted")


def test_spaced_unicode_minus_matches_the_printed_negative():
    from publicpapers.checks.coerce import normalize_extraction
    from publicpapers.checks.runner import run_check
    from publicpapers.grounding import number_spans

    assert appears("-0.86", "− 0.86")
    assert appears("-1.48", "− 1.48")
    assert appears("−0.86", "− 0.86")
    assert appears("-0.86", "- 0.86")
    assert appears("-0.86", "– 0.86")
    assert appears("-0.42", "beta was −0.42 in the row.")
    assert number_spans("-0.86", SPACED_MINUS_QUOTE)
    assert number_spans("-1.48", SPACED_MINUS_QUOTE)

    assert not appears("-0.86", "0.86")
    assert not appears("-0.86", "1-0.86")
    assert not appears("-0.86", "1 - 0.86")
    assert not appears("-0.86", "1–0.86")
    assert not appears("-0.86", "1 – 0.86")
    assert not appears("-12", "pages 10-12")
    assert not appears("-12", "pages 10 - 12")

    extraction = normalize_extraction(
        {
            "check": "effect_ci",
            "location": "Table 2",
            "estimate": "-0.86",
            "ci_low": "-1.48",
            "ci_high": "-0.24",
        },
        "table",
    )
    assert_grounded(extraction, SPACED_MINUS_QUOTE, SPACED_MINUS_QUOTE, "table")
    label, _evidence = run_check(extraction)
    assert label == CONSISTENT

    submitted_spaced = normalize_extraction(
        {
            "check": "effect_ci",
            "location": "Table 2",
            "estimate": "− 0.86",
            "ci_low": "− 1.48",
            "ci_high": "− 0.24",
        },
        "table",
    )
    assert_grounded(submitted_spaced, SPACED_MINUS_QUOTE, SPACED_MINUS_QUOTE, "table")

    unsigned_quote = "Table 2. Mean difference 0.86 (95% CI 1.48 to 0.24)."
    try:
        assert_grounded(
            {
                "check": "effect_ci",
                "location": "Table 2",
                "estimate": "-0.86",
                "ci_low": "-1.48",
                "ci_high": "-0.24",
            },
            unsigned_quote,
            unsigned_quote,
            "table",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
    else:
        raise AssertionError("an unsigned quote matched a submitted negative interval")

