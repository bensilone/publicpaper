"""Footnote superscripts, excerpt encoding, international numbers, and bare table labels."""

from __future__ import annotations

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported
from publicpapers.context import methods_excerpts_from_xml
from publicpapers.grounding import appears, assert_grounded, location_in_quote
from publicpapers.intake.jats import parse_jats
from publicpapers.intake.pipeline import ingest_xml
from tests.test_api import auth, make_user
from tests.test_lease_context import _open_lease

JATS_HEAD = """<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.1234/extract.fix</article-id>
      <title-group><article-title>Extraction fixture</article-title></title-group>
      <pub-date><year>2019</year></pub-date>
      <license license-type="open-access"><license-p>CC-BY open access</license-p></license>
    </article-meta>
  </front>
  <body>
"""
JATS_TAIL = """
  </body>
</article>
"""


def _paper_xml(body: str) -> bytes:
    return (JATS_HEAD + body + JATS_TAIL).encode("utf-8")


def test_table_footnote_superscripts_do_not_glue_onto_counts_or_labels():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>Table 1</label>
      <caption><p>Sample sizes</p></caption>
      <table>
        <tr>
          <th>N = 436<sup>1</sup></th>
          <th>N = 411<xref ref-type="table-fn" rid="t1">1</xref></th>
          <th>N = 847<sup><xref ref-type="fn" rid="t1">1</xref></sup></th>
        </tr>
        <tr>
          <td>BMI-SDS<sup>2</sup></td>
          <td>MVPA<sup>3</sup></td>
          <td>Group<sup>a</sup></td>
        </tr>
      </table>
      <table-wrap-foot>
        <fn><label>1</label><p>Sample size footnote.</p></fn>
        <fn><label>2</label><p>BMI footnote.</p></fn>
        <fn><label>3</label><p>Activity footnote.</p></fn>
      </table-wrap-foot>
    </table-wrap>
        """
    )
    tables = [item.text for item in parse_jats(xml).items if item.kind == "table"]
    assert len(tables) == 1
    text = tables[0]
    assert "N = 4361" not in text
    assert "N = 4111" not in text
    assert "N = 8471" not in text
    assert "BMI-SDS2" not in text
    assert "MVPA3" not in text
    assert "N = 436" in text
    assert "N = 411" in text
    assert "N = 847" in text
    assert "BMI-SDS" in text
    assert "MVPA" in text
    assert "Groupa" not in text
    assert "Group" in text


def test_greek_and_math_italic_exponents_are_preserved():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>Table 3</label>
      <caption>
        <title>demographic characteristics</title>
        <p>χ<sup>2</sup> value for the comparison</p>
      </caption>
      <table>
        <tr>
          <td>η<sup>2</sup><sub>p</sub> = 0.34</td>
          <td>ω<sup>2</sup></td>
          <td>ε<sup>2</sup></td>
          <td>σ<sup>2</sup></td>
        </tr>
        <tr>
          <td>τ<sup>2</sup></td>
          <td>𝜒<sup>2</sup></td>
          <td>m<sup>2</sup></td>
          <td>R<sup>2</sup></td>
        </tr>
      </table>
    </table-wrap>
    <sec>
      <title>Outcomes</title>
      <p>The area was m<sup>2</sup> after the adjustment.</p>
    </sec>
        """
    )
    paper = parse_jats(xml)
    table = next(item.text for item in paper.items if item.kind == "table")
    assert "η2" in table
    assert "0.34" in table
    assert "ω2" in table
    assert "ε2" in table
    assert "σ2" in table
    assert "τ2" in table
    assert "𝜒2" in table
    assert "χ 2" in table or "χ2" in table
    assert "characteristics χ value" not in table
    prose = " ".join(item.text for item in paper.items)
    assert "m 2" in prose or "m2" in prose
    caption_xml = _paper_xml(
        """
    <table-wrap>
      <label>Table 4</label>
      <caption><title>Outcomes</title><p>m<sup>2</sup> of treated surface</p></caption>
      <table>
        <tr><th>Arm</th><th>n</th></tr>
        <tr><td>treated</td><td>12</td></tr>
      </table>
    </table-wrap>
        """
    )
    caption_table = next(item.text for item in parse_jats(caption_xml).items if item.kind == "table")
    assert "m 2" in caption_table or "m2" in caption_table
    assert "Outcomes m of" not in caption_table
    assert "Outcomes m\n" not in caption_table


def test_ordinal_superscripts_are_preserved():
    xml = _paper_xml(
        """
    <p>The mean score was M = 5.23 (N = 10) at the 1<sup>st</sup> interview.</p>
    <table-wrap>
      <label>Table 6</label>
      <caption><p>Follow-up visits</p></caption>
      <table>
        <tr><th>Visit</th><th>n</th></tr>
        <tr><td>1<sup>st</sup></td><td>10</td></tr>
        <tr><td>2<sup>nd</sup></td><td>11</td></tr>
        <tr><td>3<sup>rd</sup></td><td>12</td></tr>
        <tr><td>5<sup>th</sup> min</td><td>13</td></tr>
      </table>
    </table-wrap>
        """
    )
    paper = parse_jats(xml)
    blob = "\n".join(item.text for item in paper.items)
    assert "1 st" in blob or "1st" in blob
    table = next(item.text for item in paper.items if item.kind == "table")
    assert "1st" in table
    assert "2nd" in table
    assert "3rd" in table
    assert "5th min" in table
    assert "1 interview" not in blob


def test_reference_text_keeps_main_joining_when_markup_is_present():
    xml = _paper_xml(
        """
    <p>The groups differed, t(18) = 2.10, p = .050, which we report directly.</p>
        """
    ).replace(
        b"</article>",
        b"""<back><ref-list><ref id="r1"><element-citation>
          <article-title>Sleep and serotonin in healthy adults</article-title>
          <year>2014</year>
          <person-group><name><surname>Doe</surname><given-names>Jane</given-names></name></person-group>
          <pub-id pub-id-type="doi">10.5555/sleep</pub-id>
        </element-citation></ref></ref-list></back></article>""",
    )
    references = [item.text for item in parse_jats(xml).items if item.kind == "reference"]
    assert references
    assert "Sleep and serotonin in healthy adults" in references[0]
    assert "10.5555/sleep" in references[0]


def test_squared_regression_terms_keep_their_exponents():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>Table 7</label>
      <caption><p>Squared predictors</p></caption>
      <table>
        <tr><th>Term</th><th>Value</th></tr>
        <tr><td>ΔR<sup>2</sup></td><td>0.12</td></tr>
        <tr><td>Δχ<sup>2</sup></td><td>4.10</td></tr>
        <tr><td>η<sub>p</sub><sup>2</sup></td><td>0.34</td></tr>
        <tr><td>ηp<sup>2</sup></td><td>0.31</td></tr>
        <tr><td>Pη<sup>2</sup></td><td>0.08</td></tr>
        <tr><td>Age<sup>2</sup></td><td>1.20</td></tr>
        <tr><td>N = 436<sup>1</sup></td><td>1.000<sup>1</sup></td></tr>
        <tr><td>BMI-SDS<sup>2</sup></td><td>MVPA<sup>3</sup></td></tr>
      </table>
    </table-wrap>
        """
    )
    text = next(item.text for item in parse_jats(xml).items if item.kind == "table")
    assert "ΔR2" in text
    assert "Δχ2" in text
    assert "ηp2" in text
    assert "Pη2" in text
    assert "Age2" in text
    assert "N = 4361" not in text
    assert "N = 436" in text
    assert "1.0001" not in text
    assert "1.000" in text
    assert "BMI-SDS2" in text
    assert "MVPA3" in text
    assert "4361" not in text


def test_superscript_citations_and_declared_word_footnotes_are_stripped():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>Table 8</label>
      <caption><p>Cited counts from Cole et al.<sup><xref ref-type="bibr" rid="b54">54</xref></sup></p></caption>
      <table>
        <tr><th>Source</th><th>n</th></tr>
        <tr><td>Martin<sup><xref ref-type="bibr" rid="b75">75</xref></sup></td><td>20</td></tr>
        <tr><td>Pre-test<sup>1</sup></td><td>18</td></tr>
        <tr><td>Unipolar depressive episode<sup>2</sup></td><td>12</td></tr>
      </table>
      <table-wrap-foot>
        <fn id="fn1"><p>1. Baseline visit.</p></fn>
        <fn><label>2</label><p>Diagnosis footnote.</p></fn>
      </table-wrap-foot>
    </table-wrap>
        """
    )
    text = next(item.text for item in parse_jats(xml).items if item.kind == "table")
    assert "Cole et al.54" not in text
    assert "Cole et al." in text
    assert "Martin75" not in text
    assert "Martin" in text
    assert "Pre-test1" not in text
    assert "Pre-test" in text
    assert "episode2" not in text
    assert "Unipolar depressive episode" in text


def test_inline_bibliographic_xrefs_in_table_cells_are_preserved():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>Table 11</label>
      <caption><p>Cited sources from Cole et al.<sup><xref ref-type="bibr" rid="b54">54</xref></sup></p></caption>
      <table>
        <tr><th>Source</th><th>n</th></tr>
        <tr><td><xref ref-type="bibr" rid="k1">Kline (2016)</xref></td><td>20</td></tr>
        <tr><td>(<xref ref-type="bibr" rid="l1">Li, 2005</xref>, p. 3)</td><td>18</td></tr>
        <tr><td><xref ref-type="bibr" rid="h1">Hu and Bentler (1999)</xref></td><td>12</td></tr>
      </table>
    </table-wrap>
        """
    )
    text = next(item.text for item in parse_jats(xml).items if item.kind == "table")
    assert "Kline (2016)" in text
    assert "(Li, 2005, p. 3)" in text
    assert "Hu and Bentler (1999)" in text
    assert "Cole et al.54" not in text
    assert "Cole et al." in text
    assert "(, p. 3)" not in text

    nested = _paper_xml(
        """
    <table-wrap>
      <label>Table 12</label>
      <caption><p>Cited counts from Cole et al.<xref ref-type="bibr" rid="b54"><sup>54</sup></xref></p></caption>
      <table>
        <tr><th>Source</th><th>n</th></tr>
        <tr><td><xref ref-type="bibr" rid="k1">Kline (2016)</xref></td><td>20</td></tr>
      </table>
    </table-wrap>
        """
    )
    nested_text = next(item.text for item in parse_jats(nested).items if item.kind == "table")
    assert "Cole et al.54" not in nested_text
    assert "Cole et al." in nested_text
    assert "Kline (2016)" in nested_text


def test_footnote_prose_and_fn_ids_do_not_declare_squared_terms():
    prose = _paper_xml(
        """
    <table-wrap>
      <label>Table 9</label>
      <caption><p>Regression model</p></caption>
      <table>
        <tr><th>Term</th><th>Value</th></tr>
        <tr><td>Age<sup>2</sup></td><td>1.20</td></tr>
        <tr><td>Age<sup>2</sup></td><td>1.10</td></tr>
        <tr><td>Age<sup>2</sup></td><td>0.90</td></tr>
      </table>
      <table-wrap-foot>
        <fn><p>Model includes Age<sup>2</sup> as a squared predictor.</p></fn>
      </table-wrap-foot>
    </table-wrap>
        """
    )
    prose_text = next(item.text for item in parse_jats(prose).items if item.kind == "table")
    assert prose_text.count("Age2") == 3

    unlabeled = _paper_xml(
        """
    <table-wrap>
      <label>Table 10</label>
      <caption><p>Age and fit</p></caption>
      <table>
        <tr><th>Term</th><th>Value</th></tr>
        <tr><td>age<sup>2</sup></td><td>0.44</td></tr>
        <tr><td>R<sup>2</sup></td><td>0.31</td></tr>
      </table>
      <table-wrap-foot>
        <fn id="tfn2"><p>Note text without numeric label</p></fn>
      </table-wrap-foot>
    </table-wrap>
        """
    )
    unlabeled_text = next(item.text for item in parse_jats(unlabeled).items if item.kind == "table")
    assert "age2" in unlabeled_text
    assert "R2" in unlabeled_text


def test_math_superscripts_and_units_stay_readable():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>Table 2</label>
      <caption><p>Units and exponents</p></caption>
      <table>
        <tr>
          <td>10<sup>-4</sup></td>
          <td>10<sup>−3</sup></td>
          <td>10<sup>6</sup></td>
          <td>m<sup>2</sup></td>
        </tr>
        <tr>
          <td>kg/m<sup>2</sup></td>
          <td>cm<sup>3</sup></td>
          <td>R<sup>2</sup></td>
          <td>χ<sup>2</sup></td>
        </tr>
      </table>
    </table-wrap>
        """
    )
    text = next(item.text for item in parse_jats(xml).items if item.kind == "table")
    assert "10-4" in text
    assert "10−3" in text or "10-3" in text
    assert "106" in text
    assert "m2" in text
    assert "kg/m2" in text
    assert "cm3" in text
    assert "R2" in text
    assert "χ2" in text


def test_bare_numeric_table_label_is_stored_as_table_n():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>5</label>
      <caption><p>Outcomes by arm with printed counts</p></caption>
      <table>
        <tr><th>Arm</th><th>n</th></tr>
        <tr><td>treated</td><td>48</td></tr>
      </table>
    </table-wrap>
        """
    )
    text = next(item.text for item in parse_jats(xml).items if item.kind == "table")
    assert text.splitlines()[0] == "Table 5"
    assert "Outcomes by arm" in text


def test_list_item_labels_inside_a_cell_are_not_rewritten_as_table_numbers():
    xml = _paper_xml(
        """
    <table-wrap>
      <label>6</label>
      <caption><p>Numbered steps inside one cell</p></caption>
      <table>
        <tr><th>Step</th><th>n</th></tr>
        <tr>
          <td>
            <list>
              <list-item><label>1.</label><p>First</p></list-item>
              <list-item><label>2.</label><p>Second</p></list-item>
            </list>
          </td>
          <td>12</td>
        </tr>
      </table>
    </table-wrap>
        """
    )
    text = next(item.text for item in parse_jats(xml).items if item.kind == "table")
    lines = text.splitlines()
    assert lines[0] == "Table 6"
    assert "Table 1" not in lines
    assert "Table 2" not in lines
    assert "First" in text
    assert "Second" in text


BARE_TABLE = (
    "5\n"
    "Outcomes by arm with printed counts\n"
    "Arm | n | events\n"
    "treated | 48 | 12\n"
    "control | 52 | 20"
)


def test_existing_bare_numeric_header_accepts_table_location():
    extraction = normalize_extraction(
        {
            "check": "pct_count",
            "location": "Table 5",
            "total": "100",
            "rows": [{"count": "48", "percent": "48"}, {"count": "52", "percent": "52"}],
        },
        "table",
    )
    item = (
        "5\n"
        "Outcomes by arm with printed counts\n"
        "treated 48 (48%) control 52 (52%) of 100"
    )
    quote = item
    assert_grounded(extraction, item, quote, "table")
    assert location_in_quote("Table 5", quote)
    assert location_in_quote("Table 5", BARE_TABLE)
    assert not appears("Table 5", quote)
    assert not appears("Table 5", "5 patients were enrolled in the trial.")


def test_bare_location_and_wrong_table_number_stay_rejected():
    try:
        normalize_extraction(
            {"check": "pct_count", "location": "5", "total": "100", "rows": [{"count": "48"}]},
            "table",
        )
    except ExtractionError as exc:
        assert exc.code == "bad_location"
    else:
        raise AssertionError("a bare 5 must stay bad_location")
    try:
        normalize_extraction(
            {"check": "pct_count", "location": "x", "total": "100", "rows": [{"count": "48"}]},
            "table",
        )
    except ExtractionError as exc:
        assert exc.code == "bad_location"
    else:
        raise AssertionError("a one-letter location must stay bad_location")
    quote = "5\nOutcomes by arm with printed counts\ntreated 48 (48%) of 100"
    try:
        assert_grounded(
            {
                "check": "pct_count",
                "location": "Table 9",
                "total": "100",
                "rows": [{"count": "48", "percent": "48"}],
            },
            quote,
            quote,
            "table",
        )
    except ExtractionError as exc:
        assert exc.code == "quote_not_in_source"
    else:
        raise AssertionError("Table 9 must not match a bare header of 5")
    patients = "5 patients were enrolled and 48 (48%) of 100 completed follow-up."
    try:
        assert_grounded(
            {
                "check": "pct_count",
                "location": "Table 5",
                "total": "100",
                "rows": [{"count": "48", "percent": "48"}],
            },
            patients,
            patients,
            "table",
        )
    except ExtractionError as exc:
        assert exc.code == "quote_not_in_source"
    else:
        raise AssertionError("Table 5 must not match a sentence that starts with 5")
    assert not location_in_quote("Table 5", patients)
    assert location_in_quote("Table 5", "5\nOutcomes by arm with printed counts")


def _grim(mean: str, n: str | int, quote: str) -> None:
    assert_grounded({"check": "grim", "mean": mean, "n": n}, quote, quote, "statistic")


def test_international_number_formats_ground_against_printed_quotes():
    _grim("78.79", 10, "The mean score was 78,79 (N = 10) on the integer scale.")
    _grim("78,79", 10, "The mean score was 78,79 (N = 10) on the integer scale.")
    _grim("1.91", 10, "The mean score was 1,91 (N = 10) on the integer scale.")
    _grim("2.68", 10, "The mean score was 2·68 (N = 10) on the integer scale.")
    _grim("2·68", 10, "The mean score was 2·68 (N = 10) on the integer scale.")
    _grim("5.20", "1854", "The sample was N = 1, 854 and the mean score was 5.20.")
    _grim("5.20", "1854", "The sample was N = 1 854 and the mean score was 5.20.")
    _grim("5.20", 1854, "The sample was N = 1,854 and the mean score was 5.20.")
    _grim("477696.09", 10, "The total was 477.696,09 and the mean score was 5.20 (N = 10).")
    _grim("477.696,09", 10, "The total was 477.696,09 and the mean score was 5.20 (N = 10).")
    _grim("5.20", "209266", "The sample was N = 2,09,266 and the mean score was 5.20.")
    _grim("5.20", "2,09,266", "The sample was N = 2,09,266 and the mean score was 5.20.")
    assert parse_reported("78,79") == parse_reported("78.79")
    assert parse_reported("2·68") == parse_reported("2.68")
    assert parse_reported("1, 854") == parse_reported("1854")
    assert parse_reported("477.696,09") == parse_reported("477696.09")
    assert parse_reported("2,09,266") == parse_reported("209266")


def test_international_formats_still_reject_the_wrong_number():
    cases = [
        ("78.80", "The mean score was 78,79 (N = 10) on the integer scale."),
        ("1.92", "The mean score was 1,91 (N = 10) on the integer scale."),
        ("2.69", "The mean score was 2·68 (N = 10) on the integer scale."),
        ("5.20", "The sample was N = 1, 854 and the mean score was 5.21."),
        ("477696.08", "The total was 477.696,09 and the mean score was 5.20 (N = 10)."),
        ("5.20", "The sample was N = 2,09,266 and the mean score was 5.21."),
    ]
    for mean, quote in cases:
        n = 10 if "N = 10" in quote else (1854 if "1, 854" in quote else 209266)
        try:
            _grim(mean, n, quote)
        except ExtractionError as exc:
            assert exc.code == "number_not_in_quote"
        else:
            raise AssertionError(f"{mean!r} matched {quote!r}")
    try:
        _grim("5.20", 1855, "The sample was N = 1, 854 and the mean score was 5.20.")
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
    else:
        raise AssertionError("1855 matched 1, 854")
    try:
        _grim("5.20", 209267, "The sample was N = 2,09,266 and the mean score was 5.20.")
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
    else:
        raise AssertionError("209267 matched 2,09,266")
    assert not appears("477.696", "The total was 477.696,09.")
    assert not appears("696.09", "The total was 477.696,09.")
    assert not appears("209", "N = 2,09,266")


LATIN1_METHODS_XML = (
    "<?xml version='1.0' encoding='ISO-8859-1'?>"
    "<article>"
    "<front><article-meta>"
    "<article-id pub-id-type='doi'>10.1234/excerpt.utf8</article-id>"
    "<article-id pub-id-type='pmcid'>PMC888</article-id>"
    "<title-group><article-title>Encoding fixture</article-title></title-group>"
    "<pub-date><year>2019</year></pub-date>"
    "<license><license-p>CC-BY open access</license-p></license>"
    "</article-meta></front>"
    "<body>"
    "<sec sec-type='methods'>"
    "<title>Materials and methods</title>"
    "<p>The protocol recorded mean ± SD, a χ² test, and the children’s scores after enrollment.</p>"
    "</sec>"
    "<p>The mean score was M = 5.20 (N = 10) in the sample.</p>"
    "<table-wrap><label>Table 1</label><caption><p>Scores by group</p></caption>"
    "<table><tr><th>Group</th><th>Mean</th></tr><tr><td>A</td><td>5.20</td></tr></table>"
    "</table-wrap>"
    "</body></article>"
).encode("utf-8")


def test_methods_excerpts_decode_utf8_declared_as_latin1():
    excerpts = methods_excerpts_from_xml(LATIN1_METHODS_XML)
    blob = " ".join(row["text"] for row in excerpts)
    assert "±" in blob
    assert "χ²" in blob
    assert "children’s" in blob or "children's" in blob
    assert "Â±" not in blob
    assert "Ï" not in blob
    assert "â€™" not in blob


def test_methods_excerpts_repair_stored_mojibake():
    broken = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<article><body><sec sec-type='methods'><title>Methods</title>"
        "<p>The protocol recorded mean "
        + "±".encode("utf-8").decode("latin-1")
        + " SD, a "
        + "χ²".encode("utf-8").decode("latin-1")
        + " test, and the children"
        + "’".encode("utf-8").decode("cp1252")
        + "s scores after enrollment.</p>"
        "</sec></body></article>"
    ).encode("utf-8")
    excerpts = methods_excerpts_from_xml(broken)
    blob = " ".join(row["text"] for row in excerpts)
    assert "±" in blob
    assert "χ²" in blob
    assert "children’s" in blob
    assert "Â±" not in blob
    assert "â€™" not in blob


def test_context_endpoint_returns_clean_utf8_excerpts(client):
    session = client.app.state.Session()
    try:
        paper = ingest_xml(session, client.app.state.storage, pmcid="PMC888", xml=LATIN1_METHODS_XML)
        session.commit()
        from sqlalchemy import select
        from publicpapers.models import Item

        items = list(session.scalars(select(Item).where(Item.paper_id == paper.id)))
        leased = next(item for item in items if item.kind == "statistic")
        leased_id = leased.id
        sibling_blob = "\n".join(item.text for item in items if item.id != leased_id)
    finally:
        session.close()

    make_user(client, "excerpt-owner")
    lease_id = _open_lease(client, "excerpt-owner", leased_id)
    response = client.get(f"/api/assignments/{lease_id}/context", headers=auth("excerpt-owner"))
    assert response.status_code == 200, response.text
    body = response.json()
    excerpt_blob = "\n".join(row["heading"] + " " + row["text"] for row in body["excerpts"])
    sibling_served = "\n".join(row["text"] for row in body["siblings"])
    assert body["excerpts"]
    assert "±" in excerpt_blob
    assert "χ²" in excerpt_blob
    assert "children" in excerpt_blob
    assert "Â±" not in excerpt_blob
    assert "Ï" not in excerpt_blob
    assert "â€™" not in excerpt_blob
    assert "Â±" not in sibling_served
    assert "Scores by group" in sibling_blob or "Scores by group" in sibling_served


def test_stored_mojibake_snapshot_is_repaired_on_the_context_endpoint(client):
    broken_xml = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<article>"
        "<front><article-meta>"
        "<article-id pub-id-type='doi'>10.1234/excerpt.moji</article-id>"
        "<article-id pub-id-type='pmcid'>PMC889</article-id>"
        "<title-group><article-title>Stored mojibake fixture</article-title></title-group>"
        "<pub-date><year>2019</year></pub-date>"
        "<license><license-p>CC-BY open access</license-p></license>"
        "</article-meta></front>"
        "<body>"
        "<sec sec-type='methods'><title>Statistical analysis</title>"
        "<p>The protocol recorded mean "
        + "±".encode("utf-8").decode("latin-1")
        + " SD, a "
        + "χ²".encode("utf-8").decode("latin-1")
        + " test, and the children"
        + "’".encode("utf-8").decode("cp1252")
        + "s scores after enrollment.</p>"
        "</sec>"
        "<p>The mean score was M = 5.20 (N = 10) in the sample.</p>"
        "</body></article>"
    ).encode("utf-8")
    session = client.app.state.Session()
    try:
        paper = ingest_xml(session, client.app.state.storage, pmcid="PMC889", xml=broken_xml)
        session.commit()
        from sqlalchemy import select
        from publicpapers.models import Item

        leased = next(
            item
            for item in session.scalars(select(Item).where(Item.paper_id == paper.id))
            if item.kind == "statistic"
        )
        leased_id = leased.id
    finally:
        session.close()
    make_user(client, "moji-owner")
    lease_id = _open_lease(client, "moji-owner", leased_id)
    response = client.get(f"/api/assignments/{lease_id}/context", headers=auth("moji-owner"))
    assert response.status_code == 200, response.text
    excerpt_blob = "\n".join(row["text"] for row in response.json()["excerpts"])
    assert "±" in excerpt_blob
    assert "χ²" in excerpt_blob
    assert "children’s" in excerpt_blob
    assert "Â±" not in excerpt_blob
    assert "â€™" not in excerpt_blob
