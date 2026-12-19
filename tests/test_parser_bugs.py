"""Regressions for ALL-CAPS surnames, powers of ten, and trailing-zero df."""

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
    assert work.authors == ["Fenghua LI", "Yuanqing CUI", "Dongmei ZHAO", "Hongchu BAO", "Cuifang HAO"]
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
