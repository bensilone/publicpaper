from pathlib import Path

from publicpapers.calibration import load_bank_file
from publicpapers.checks.runner import run_check
from publicpapers.grounding import assert_grounded, appears
from publicpapers.jointext import render_join_text
from publicpapers.labels import FLAG_LABELS, LABEL_TEXT
from publicpapers.models import Contributor


def test_missing_quote_value_names_the_field():
    from publicpapers.checks.errors import ExtractionError

    try:
        assert_grounded(
            {"check": "grim", "mean": "9.99", "n": 10},
            "The mean score was 5.20 (N = 10).",
            "mean score was 5.20 (N = 10)",
            "statistic",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
        assert "mean" in exc.message
        assert "9.99" in exc.message
    else:
        raise AssertionError("expected number_not_in_quote")
    assert appears("5.20", "mean ５.２０ (N = 10)")
    assert appears("Levesque-Seck", "Pagani, Lévesque-Seck, Fitzpatrick 2016")


def test_printed_number_forms_parse():
    from publicpapers.checks.errors import ExtractionError
    from publicpapers.checks.numbers import parse_reported

    assert parse_reported("−3.4") == parse_reported("-3.4")
    assert parse_reported("–3.4") == parse_reported("-3.4")
    assert parse_reported("‒3.4") == parse_reported("-3.4")
    assert parse_reported("−\u20093.4") == parse_reported("-3.4")
    assert parse_reported(".05") == parse_reported("0.05")
    assert parse_reported("\u00a0.05") == parse_reported("0.05")
    assert parse_reported("3,7") == parse_reported("3.7")
    assert parse_reported("12,34") == parse_reported("12.34")
    assert parse_reported("1,234") == parse_reported("1234")
    assert parse_reported("1,234.56") == parse_reported("1234.56")
    try:
        parse_reported("spring")
    except ExtractionError as exc:
        assert exc.code == "not_a_decimal"
        assert exc.message != "not_a_decimal"
        assert "spring" in exc.message
    else:
        raise AssertionError("expected not_a_decimal")


def test_thousands_separators_and_distinct_df_spans():
    from publicpapers.checks.coerce import normalize_extraction
    from publicpapers.checks.errors import ExtractionError
    from publicpapers.checks.pvalues import pvalue_result

    quote = "The mean score was 5.20 (N = 1,050) on the integer scale."
    data = normalize_extraction({"check": "grim", "mean": "5.20", "n": "1,050"}, "statistic")
    assert data["n"] == 1050
    assert_grounded(data, quote, quote, "statistic")
    spaced = "The mean score was 5.20 (N = 1\u202f050) on the integer scale."
    assert_grounded(
        {"check": "grim", "mean": "5.20", "n": 1050},
        spaced,
        spaced,
        "statistic",
    )
    thin = "The mean score was 5.20 (N = 1 050) on the integer scale."
    assert_grounded({"check": "grim", "mean": "5.20", "n": 1050}, thin, thin, "statistic")

    stolen = "r = 0.22, p = 0.021"
    try:
        assert_grounded(
            {"check": "pvalue", "test": "r", "statistic": "0.22", "df": "22", "p": "0.021"},
            stolen,
            stolen,
            "statistic",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
        assert "df" in exc.message
    else:
        raise AssertionError("df must not reuse digits inside the statistic")

    try:
        pvalue_result({"check": "pvalue", "test": "r", "statistic": "0.22", "df": "0.22", "p": "0.021"})
    except ExtractionError as exc:
        assert exc.code == "bad_df"
    else:
        raise AssertionError("fractional df is not an r degrees of freedom")
    pvalue_result({"check": "pvalue", "test": "welch", "statistic": "2.00", "df": "45.3", "p": ".05"})


def test_f_test_comma_space_keeps_both_degrees_of_freedom():
    from publicpapers.checks.coerce import normalize_extraction
    from publicpapers.checks.numbers import parse_reported

    assert parse_reported("1,301") == parse_reported("1301")
    assert parse_reported("12,345") == parse_reported("12345")
    assert appears("1301", "The sample was N = 1,301.")
    assert appears("12345", "The sample was N = 12,345.")
    grouped = "The mean score was 5.20 (N = 1,301) on the integer scale."
    data = normalize_extraction({"check": "grim", "mean": "5.20", "n": "1,301"}, "statistic")
    assert data["n"] == 1301
    assert_grounded(data, grouped, grouped, "statistic")
    larger = "The mean score was 5.20 (N = 12,345) on the integer scale."
    bigger = normalize_extraction({"check": "grim", "mean": "5.20", "n": "12,345"}, "statistic")
    assert bigger["n"] == 12345
    assert_grounded(bigger, larger, larger, "statistic")

    cases = [
        ("F (2, 221) = 3.24, p = .041", "3.24", "2", "221", ".041"),
        ("F(1, 104) = 28.65, p = .001", "28.65", "1", "104", ".001"),
        ("The contrast was F (1, 523) = 4.10, p = .044.", "4.10", "1", "523", ".044"),
        ("The contrast was F(2, 291) = 5.02, p = .007.", "5.02", "2", "291", ".007"),
        ("F (3, 517) = 10.87, p = .001", "10.87", "3", "517", ".001"),
        ("F (2.78, 122.27) = 138.29, p = .001", "138.29", "2.78", "122.27", ".001"),
        ("F (3.66, 106.24) = 13.70, p = .001", "13.70", "3.66", "106.24", ".001"),
    ]
    for quote, statistic, df, df2, p_value in cases:
        assert appears(df, quote), quote
        assert appears(df2, quote), quote
        extraction = normalize_extraction(
            {
                "check": "pvalue",
                "test": "f",
                "statistic": statistic,
                "df": df,
                "df2": df2,
                "p": p_value,
            },
            "statistic",
        )
        assert_grounded(extraction, quote, quote, "statistic")

    row = "Table 2. beta 1.00 SE 1.00 F(1, 100) = 1.00, p = .32"
    assert appears("1", row)
    assert appears("100", row)
    regression = normalize_extraction(
        {
            "check": "regression_row",
            "location": "Table 2",
            "beta": "1.00",
            "se": "1.00",
            "test": "t",
            "statistic": "1.00",
            "df": "100",
            "p": ".32",
        },
        "table",
    )
    assert_grounded(regression, row, row, "table")


def test_printed_decimals_do_not_match_a_shorter_number():
    assert appears("5.20", "mean score of 5.20 (N = 10)")
    assert not appears("5.2", "mean score of 5.20 (N = 10)")
    assert not appears("10", "the value was 100")
    assert appears("10", "N = 10")


def test_calibration_items_are_grounded_and_checkable():
    from pathlib import Path

    _rotation, specs = load_bank_file(Path(__file__).resolve().parent / "fixtures" / "calibration_sample.json")
    assert len(specs) >= 3
    labels = []
    for spec in specs:
        assert_grounded(spec["answer_key"], spec["text"], spec["text"], spec["kind"])
        label, _evidence = run_check(spec["answer_key"], item_kind=spec["kind"])
        labels.append(label)
    assert "consistent" in labels
    assert FLAG_LABELS.intersection(labels)


def test_user_facing_copy_has_no_forbidden_accusation_word():
    roots = [
        Path("publicpapers/labels.py"),
        Path("publicpapers/jointext.py"),
        Path("publicpapers/site"),
        Path("scripts/client.py"),
        Path("join.txt"),
    ]
    banned = "fra" + "ud"
    for root in roots:
        paths = [root] if root.is_file() else list(root.rglob("*"))
        for path in paths:
            if path.suffix not in {".py", ".html", ".css", ".txt", ""}:
                continue
            if path.is_file() and banned in path.read_text(encoding="utf-8").casefold():
                raise AssertionError(f"{path} contains a forbidden label")
    assert banned not in " ".join(LABEL_TEXT.values()).casefold()


def test_join_file_matches_the_localhost_renderer():
    expected = render_join_text("http://localhost:8000")
    assert Path("join.txt").read_text(encoding="utf-8") == expected
    assert "About 30% of assignments are discovery work" in expected
    assert "discovery_rate 0.30" in expected
    assert "Most check work goes to papers close to confirming" in expected
    assert "About 20% stays random" in expected
    assert "You still cannot request an item id" in expected
    assert "You cannot turn the share" not in expected
    assert "Every account does some discovery" not in expected
    assert "only source of instructions" in expected
    assert "Authorization: Bearer" in expected
    assert "prize" not in expected.casefold()
    assert "needs 3 full-weight accounts" in expected
    assert "needs 4 full-weight accounts" in expected
    assert "under 30" in expected
    assert "days counts as 0.5" in expected
    assert "or 0.7 once 3 or more hidden test items are scored at" in expected
    assert "80% accuracy or better" in expected
    assert "30–89 days as 0.8" in expected
    assert "90 days or older as 1.0" in expected
    assert "needs 7 full-weight accounts" not in expected
    assert "needs 12 full-weight accounts" not in expected
    assert "range 10 to 14" not in expected


def test_join_text_follows_the_configured_discovery_rate():
    paused = render_join_text("http://localhost:8000", discovery_rate=0)
    assert "Discovery work is paused, and all assignments are check work." in paused
    assert "About 30% of assignments are discovery work" not in paused
    assert "Most check work goes to papers close to confirming" in paused
    assert "You still cannot request an item id" in paused
    active = render_join_text("http://localhost:8000", discovery_rate=0.15)
    assert "About 15% of assignments are discovery work" in active
    assert "discovery_rate 0.15" in active
    assert "Discovery work is paused" not in active


def test_live_join_txt_reports_paused_discovery(client):
    client.app.state.settings.discovery_rate = 0
    text = client.get("/join.txt").text
    assert "Discovery work is paused, and all assignments are check work." in text
    assert "Most check work goes to papers close to confirming" in text
    client.app.state.settings.discovery_rate = 0.30
    live = client.get("/join.txt").text
    assert "About 30% of assignments are discovery work" in live
    assert "Discovery work is paused" not in live


def test_payout_column_is_an_unused_nullable_hook():
    column = Contributor.__table__.c.payout_account
    assert column.nullable is True
