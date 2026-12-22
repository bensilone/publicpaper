"""Footnote superscripts, excerpt encoding, international numbers, and bare table labels."""

from __future__ import annotations

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported
from publicpapers.context import methods_excerpts_from_xml
from publicpapers.grounding import appears, assert_grounded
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
    assert "Group" in text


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
    assert appears("Table 5", quote)
    assert appears("Table 5", BARE_TABLE)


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
