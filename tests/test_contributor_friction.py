"""Regression tests for rejected quotes, lease text, intake, and decimal errors."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import parse_reported
from publicpapers.grounding import assert_grounded, number_spans, quote_in_item
from publicpapers.incomplete_repair import repair_incomplete_items
from publicpapers.intake.jats import parse_jats, sentences
from publicpapers.intake.pipeline import ingest_xml
from publicpapers.item_quality import incomplete_reason
from publicpapers.models import Item, Lease, Paper
from publicpapers.service import utcnow
from tests.test_api import add_paper, auth, make_user
from tests.test_extraction_grounding_fixes import _paper_xml
from tests.test_lease_context import _open_lease


STAT = "The treated group had a mean score of 5.20 (N = 10) on the integer scale."
CODE_STORED = (
    "Claim: The pattern is shown in <xref>Figure 1</xref> with n = 12.\n"
    "Repository: https://github.com/example/repo\n"
    "Version: abcdef1"
)


def test_quote_matching_ignores_bracket_spacing_and_keeps_inequalities():
    stored = "... patterns [ 60 ], confirming ... ( Figure S4C )."
    assert quote_in_item("[60]", stored)
    assert quote_in_item("(Figure S4C)", stored)
    assert quote_in_item("patterns [60]", stored)
    assert not quote_in_item("p < 0.05", "the bound is p > 0.05 in this sentence")
    assert quote_in_item("Kendall τ equals 0.42 here", "Kendall 𝜏 equals 0.42 here")
    assert quote_in_item('"quoted span here"', "the “quoted span here” is printed")


def test_scientific_notation_and_spaced_negatives_ground():
    quote = "the value 2.23e−5 was reported in the table"
    assert number_spans("2.23e-5", quote)
    assert number_spans("2.23e−5", quote)
    assert number_spans("0.0000223", quote)
    assert not number_spans("2.23", quote)
    assert not number_spans("5", quote)
    assert not number_spans("2.23e-4", quote)
    row = "5.88 -0.28 2.78"
    assert number_spans("-0.28", row)
    assert not number_spans("-3", "range 1 - 3 here")
    assert not number_spans("-3", "range 1-3 here")
    assert not number_spans("-0.28", "sign is +0.28 only")
    assert number_spans("0.339", "mean 0,339 on the printed row")
    assert number_spans("0.10", "p 0·10 in the Lancet table")
    assert number_spans("0.257", "interval (0.257,0.550) is printed")
    assert number_spans("0.550", "interval (0.257,0.550) is printed")
    assert parse_reported("0,339") == parse_reported("0.339")
    assert parse_reported("0·10") == parse_reported("0.10")
    assert parse_reported("1,234") == parse_reported("1234")


def test_decimal_parser_rejects_non_finite_and_overflow():
    for raw in ("NaN", "Infinity", "-Infinity", "1e999999", "9" * 400, "", "1e-999999"):
        try:
            parse_reported(raw)
        except ExtractionError as exc:
            assert exc.code == "not_a_decimal"
        else:
            raise AssertionError(f"{raw!r} was accepted")


def test_jats_preserves_xrefs_cells_decimals_and_table_bodies():
    xml = _paper_xml(
        """
    <p>The groups differed, t(18) = 2.10, p = .050, as shown in (<xref ref-type="fig" rid="F1"/>).</p>
    <fig id="F1"><label>Figure 1</label><caption><p>Pattern</p></caption></fig>
    <p>The result was P &lt; 0. 01 after correction, t(18) = 2.10, p = 0.01.</p>
    <p>The groups differed, t(18) = 2.10, p=0.<italic>00454</italic> in the model.</p>
    <table-wrap id="T1">
      <label>Table 1</label>
      <caption><p>Counts by arm</p></caption>
      <table>
        <tr><th>Arm</th><th>n</th></tr>
        <tr><td><p>12</p><p>30</p></td><td>4</td></tr>
      </table>
    </table-wrap>
    <table-wrap>
      <label>Table 2</label>
      <caption><p>Caption only table with digits 12 and no body</p></caption>
    </table-wrap>
    <table-wrap>
      <label>Table 3</label>
      <caption><p>Alternative body</p></caption>
      <alternatives>
        <table>
          <tr><th>n</th></tr>
          <tr><td>18</td></tr>
        </table>
      </alternatives>
    </table-wrap>
        """
    ).replace(
        b"</article>",
        b"""<back><ref-list>
      <ref id="r1"><mixed-citation>Smith J. Nature. 2014.</mixed-citation></ref>
      <ref id="r2"><element-citation>
        <article-title>Sleep and serotonin in healthy adults</article-title>
        <year>2014</year>
        <person-group><name><surname>Doe</surname><given-names>Jane</given-names></name></person-group>
      </element-citation></ref>
    </ref-list></back></article>""",
    )
    paper = parse_jats(xml)
    stats = [item.text for item in paper.items if item.kind == "statistic"]
    tables = [item.text for item in paper.items if item.kind == "table"]
    refs = [item.text for item in paper.items if item.kind == "reference"]
    assert any("Figure 1" in text and "( )" not in text for text in stats)
    assert any("P < 0.01" in text or "P < 0. 01" not in text and "0.01" in text for text in stats)
    assert any("0.00454" in text for text in stats)
    assert not any(text.rstrip().endswith("0.") for text in stats)
    assert any("12 30" in text or "12 | 30" in text or "12 30 |" in text for text in tables)
    assert not any("1230" in text for text in tables)
    assert not any(text.startswith("Table 2") for text in tables)
    assert any("Table 3" in text and "18" in text for text in tables)
    assert any("Sleep and serotonin" in text for text in refs)
    assert not any(text.startswith("Smith J. Nature") for text in refs)
    assert sentences("The result was P < 0. 01 in the model.") == [
        "The result was P < 0.01 in the model."
    ]


def test_incomplete_items_are_detected():
    assert incomplete_reason("statistic", "") == "empty"
    assert incomplete_reason("table", "Table 2\nCaption only table with digits 12") == "caption_only_table"
    assert incomplete_reason("statistic", "The result was P < 0.") == "truncated_number"
    assert incomplete_reason("statistic", "t(18) = 2.10, p=00454 in the model.") == "malformed_p_value"
    assert incomplete_reason("reference", "Smith J. Nature. 2014.") == "untitled_reference"
    assert incomplete_reason("statistic", STAT) is None


def test_leases_return_item_text_only_to_the_holder(client):
    item_id = add_paper(client, doi="10.9/lease-text", field="biology", texts=[("statistic", STAT)])[0]
    make_user(client, "lease-owner")
    make_user(client, "lease-other")
    assigned = client.post("/api/assignments", headers=auth("lease-owner"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["item"]["text"]
    assert body["item"]["id"] == item_id
    listed = client.get("/api/me/leases", headers=auth("lease-owner"))
    assert listed.status_code == 200, listed.text
    row = listed.json()["open_leases"][0]
    assert row["item"]["text"] == body["item"]["text"]
    assert row["item"]["id"] == item_id
    assert row["context_url"] == body["context_url"]
    other = client.get("/api/me/leases", headers=auth("lease-other"))
    assert other.json()["open_leases"] == []
    public = client.get(f"/api/items/{item_id}", headers=auth("lease-owner"))
    assert public.status_code == 200
    assert "text" not in public.json()
    lease_id = body["lease_id"]
    session = client.app.state.Session()
    try:
        lease = session.get(Lease, lease_id)
        lease.expires_at = utcnow() - timedelta(minutes=1)
        session.commit()
    finally:
        session.close()
    expired = client.get("/api/me/leases", headers=auth("lease-owner"))
    assert expired.json()["open_leases"] == []

    item_id = add_paper(client, doi="10.9/lease-release", field="biology", texts=[("statistic", STAT)])[0]
    make_user(client, "lease-release")
    assigned = client.post("/api/assignments", headers=auth("lease-release"), json={})
    lease_id = assigned.json()["lease_id"]
    released = client.post(f"/api/assignments/{lease_id}/release", headers=auth("lease-release"), json={})
    assert released.status_code == 200, released.text
    listed = client.get("/api/me/leases", headers=auth("lease-release"))
    assert listed.json()["open_leases"] == []


def test_hidden_lease_list_does_not_include_answer_keys(client):
    make_user(client, "hidden-lease", calibrated=False)
    assigned = client.post("/api/assignments", headers=auth("hidden-lease"), json={})
    assert assigned.status_code == 200, assigned.text
    listed = client.get("/api/me/leases", headers=auth("hidden-lease"))
    blob = listed.text
    assert "answer_key" not in blob
    assert listed.json()["open_leases"][0]["item"]["text"]
    session = client.app.state.Session()
    try:
        item = session.get(Item, assigned.json()["item"]["id"])
        assert item.is_hidden_test is True
        if item.answer_key:
            assert str(item.answer_key) not in blob
    finally:
        session.close()


def test_copied_assignment_quote_submits_including_code_and_brackets(client):
    table = (
        "Table 4. Coefficients far below the header\n"
        "Term | beta\n"
        "age | 5.88\n"
        "dose | -0.28\n"
        "score | 2.78\n"
        "note | 2.23e-5"
    )
    add_paper(
        client,
        doi="10.9/quote-copy",
        field="biology",
        texts=[
            ("statistic", "The printed patterns [ 60 ] confirm the earlier result ( Figure S4C )."),
            ("table", table),
        ],
    )
    make_user(client, "quote-copy")
    client.put("/api/me/preferences", headers=auth("quote-copy"), json={"fields": ["biology"], "kinds": ["statistic"]})
    assigned = client.post("/api/assignments", headers=auth("quote-copy"), json={})
    assert assigned.status_code == 200, assigned.text
    text = assigned.json()["item"]["text"]
    quote = "printed patterns [60] confirm the earlier result (Figure S4C)"
    assert quote_in_item(quote, text)
    sibling = client.post(
        "/api/submissions",
        headers=auth("quote-copy"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": "Table 4. Coefficients far below the header Term | beta",
            "extraction": {"check": "not_applicable", "reason": "This sentence is descriptive only."},
            "label": "not_applicable",
        },
    )
    assert sibling.status_code == 422
    posted = client.post(
        "/api/submissions",
        headers=auth("quote-copy"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": quote,
            "extraction": {"check": "not_applicable", "reason": "This sentence is descriptive only."},
            "label": "not_applicable",
        },
    )
    assert posted.status_code == 200, posted.text

    make_user(client, "table-rows")
    client.put("/api/me/preferences", headers=auth("table-rows"), json={"fields": ["biology"], "kinds": ["table"]})
    table_assigned = client.post("/api/assignments", headers=auth("table-rows"), json={})
    assert table_assigned.status_code == 200, table_assigned.text
    rows_quote = "score | 2.78"
    grounded = client.post(
        "/api/submissions",
        headers=auth("table-rows"),
        json={
            "lease_id": table_assigned.json()["lease_id"],
            "model": "test-model",
            "quote": rows_quote,
            "extraction": {
                "check": "pct_count",
                "location": "Table 4",
                "total": "2.78",
                "rows": [{"count": "2.78"}],
            },
            "label": "consistent",
        },
    )
    assert grounded.status_code == 200, grounded.text


def test_malformed_submission_numbers_return_422(client):
    add_paper(client, doi="10.9/bad-decimal", field="biology", texts=[("statistic", STAT)])
    make_user(client, "bad-decimal")
    assigned = client.post("/api/assignments", headers=auth("bad-decimal"), json={})
    lease_id = assigned.json()["lease_id"]
    for mean in ("NaN", "Infinity", "9" * 80, "1e999999", ""):
        response = client.post(
            "/api/submissions",
            headers=auth("bad-decimal"),
            json={
                "lease_id": lease_id,
                "model": "test-model",
                "quote": "mean score of 5.20 (N = 10)",
                "extraction": {"check": "grim", "mean": mean or " ", "n": 10},
                "label": "consistent",
            },
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"] != "internal_error"


def test_incomplete_items_are_not_assigned_and_repair_is_idempotent(client):
    add_paper(
        client,
        doi="10.9/incomplete-skip",
        field="biology",
        texts=[
            ("statistic", STAT),
            ("table", "Table 9\nCaption only table with digits 12"),
            ("statistic", "The result was P < 0."),
        ],
    )
    make_user(client, "incomplete-skip")
    client.put(
        "/api/me/preferences",
        headers=auth("incomplete-skip"),
        json={"fields": ["biology"], "kinds": ["table", "statistic"], "recency": "any"},
    )
    seen = set()
    for _ in range(4):
        assigned = client.post("/api/assignments", headers=auth("incomplete-skip"), json={})
        if assigned.status_code != 200:
            break
        seen.add(assigned.json()["item"]["text"])
        client.post(
            f"/api/assignments/{assigned.json()['lease_id']}/release",
            headers=auth("incomplete-skip"),
            json={},
        )
    assert STAT in seen
    assert not any("Caption only" in text for text in seen)
    assert not any(text.endswith("P < 0.") for text in seen)

    session = client.app.state.Session()
    try:
        dry = repair_incomplete_items(session, client.app.state.storage, dry_run=True, batch_size=2)
        assert dry.incomplete >= 2
        session.expire_all()
        still = list(session.scalars(select(Item).where(Item.retired_at.is_(None))))
        assert any(item.text.endswith("P < 0.") for item in still)
        first = repair_incomplete_items(session, client.app.state.storage, dry_run=False, batch_size=2)
        second = repair_incomplete_items(session, client.app.state.storage, dry_run=False, batch_size=2)
        assert first.retired >= 1
        assert second.retired == 0
        assert second.rebuilt == 0
    finally:
        session.close()


def test_location_error_names_the_item_label():
    item = (
        "Table 7. Long table\n"
        "header | n\n"
        + "\n".join(f"row{i} | {i}" for i in range(20))
    )
    quote = "row18 | 18"
    try:
        assert_grounded(
            {
                "check": "pct_count",
                "location": "Table 7",
                "total": "18",
                "rows": [{"count": "18", "percent": "100"}],
            },
            item,
            quote,
            "table",
        )
    except ExtractionError as exc:
        # Numbers still have to be in the quote. Location itself may come from the item.
        assert exc.code in {"number_not_in_quote", "quote_not_in_source"}
    else:
        pass
    try:
        assert_grounded(
            {
                "check": "pct_count",
                "location": "Table 99",
                "total": "18",
                "rows": [{"count": "18"}],
            },
            item,
            quote,
            "table",
        )
    except ExtractionError as exc:
        assert exc.code == "quote_not_in_source"
        assert "location label" in exc.message
        assert "Table 7" in exc.message
    else:
        raise AssertionError("an invented location was accepted")


REPAIR_XML = b"""<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.1234/repair.match</article-id>
      <article-id pub-id-type="pmcid">PMC88001</article-id>
      <title-group><article-title>Repair matching fixture</article-title></title-group>
      <pub-date><year>2019</year></pub-date>
      <license license-type="open-access"><license-p>CC-BY open access</license-p></license>
    </article-meta>
  </front>
  <body>
    <p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p>
    <table-wrap>
      <label>Table 1</label>
      <caption><p>Demographics of the enrolled sample</p></caption>
      <table>
        <tr><th>Arm</th><th>n</th></tr>
        <tr><td>control</td><td>40</td></tr>
      </table>
    </table-wrap>
    <table-wrap>
      <label>Table 2</label>
      <caption><p>Vaccine effectiveness by age group</p></caption>
      <table>
        <tr><th>Age</th><th>VE</th></tr>
        <tr><td>18-64</td><td>0.72</td></tr>
      </table>
    </table-wrap>
    <table-wrap>
      <label>Table 3</label>
      <caption><p>Adverse events after vaccination</p></caption>
      <table>
        <tr><th>Event</th><th>n</th></tr>
        <tr><td>fever</td><td>6</td></tr>
      </table>
    </table-wrap>
    <table-wrap>
      <label>Table 4</label>
      <caption><p>Follow-up completion by site</p></caption>
      <table>
        <tr><th>Site</th><th>n</th></tr>
        <tr><td>north</td><td>22</td></tr>
      </table>
    </table-wrap>
  </body>
  <back>
    <ref-list>
      <ref id="r1">
        <element-citation>
          <person-group>
            <name><surname>Bushman</surname><given-names>Brad</given-names></name>
            <name><surname>Wang</surname><given-names>Morgan</given-names></name>
          </person-group>
          <article-title>Vote counting procedures in meta-analysis</article-title>
          <year>2009</year>
        </element-citation>
      </ref>
      <ref id="r2">
        <element-citation>
          <person-group>
            <name><surname>Cramer</surname><given-names>Harald</given-names></name>
          </person-group>
          <article-title>Mathematical methods of statistics</article-title>
          <year>1946</year>
        </element-citation>
      </ref>
      <ref id="r3">
        <element-citation>
          <person-group>
            <name><surname>Higgins</surname><given-names>Julian</given-names></name>
          </person-group>
          <article-title>Measuring inconsistency in meta-analyses</article-title>
          <year>2003</year>
        </element-citation>
      </ref>
      <ref id="r4">
        <element-citation>
          <person-group>
            <name><surname>DerSimonian</surname><given-names>Rebecca</given-names></name>
          </person-group>
          <article-title>Meta-analysis in clinical trials</article-title>
          <year>1986</year>
        </element-citation>
      </ref>
      <ref id="r5">
        <element-citation>
          <person-group>
            <name><surname>Cohen</surname><given-names>Jacob</given-names></name>
          </person-group>
          <article-title>Statistical power analysis for the behavioral sciences</article-title>
          <year>1988</year>
        </element-citation>
      </ref>
      <ref id="r6">
        <element-citation>
          <person-group>
            <name><surname>Rosenthal</surname><given-names>Robert</given-names></name>
          </person-group>
          <article-title>Meta-analytic procedures for social research</article-title>
          <year>1991</year>
        </element-citation>
      </ref>
    </ref-list>
  </back>
</article>
"""


def _ingest_repair_paper(client, xml: bytes = REPAIR_XML):
    session = client.app.state.Session()
    try:
        paper = ingest_xml(session, client.app.state.storage, pmcid="PMC88001", xml=xml)
        session.commit()
        items = list(
            session.scalars(select(Item).where(Item.paper_id == paper.id).order_by(Item.position))
        )
        return paper.id, items
    finally:
        session.close()


def test_repair_matches_replacements_by_content_not_cross_kind_position(client):
    paper_id, items = _ingest_repair_paper(client)
    kinds = [item.kind for item in items]
    assert kinds.count("table") == 4
    assert kinds.count("reference") == 6
    table2 = next(item for item in items if item.kind == "table" and "Vaccine effectiveness" in item.text)
    bushman = next(item for item in items if item.kind == "reference" and "Bushman" in item.text)
    table1 = next(item for item in items if item.kind == "table" and "Demographics" in item.text)
    cramer = next(item for item in items if item.kind == "reference" and "Cramer" in item.text)
    # position counts across kinds, so it is not the index among items of the same kind.
    table_index = [item.id for item in items if item.kind == "table"].index(table2.id)
    ref_index = [item.id for item in items if item.kind == "reference"].index(bushman.id)
    assert table2.position != table_index
    assert bushman.position != ref_index
    assert table2.position < kinds.count("table")
    assert bushman.position < kinds.count("reference")

    session = client.app.state.Session()
    try:
        stored_table = session.get(Item, table2.id)
        stored_ref = session.get(Item, bushman.id)
        stored_table.text = "Table 2\nVaccine effectiveness by age group"
        stored_ref.text = "Bushman BJ, Wang MC. 2009."
        session.commit()
        dry = repair_incomplete_items(session, client.app.state.storage, dry_run=True)
        assert dry.rebuilt == 2
        preview = {row.item_id: row for row in dry.rebuilds}
        assert "Vaccine effectiveness" in preview[table2.id].new_text
        assert "Demographics" not in preview[table2.id].new_text
        assert "Bushman" in preview[bushman.id].new_text
        assert "Cramer" not in preview[bushman.id].new_text
        assert preview[table2.id].old_text.startswith("Table 2")
        session.expire_all()
        assert session.get(Item, table2.id).text.startswith("Table 2\nVaccine")
        applied = repair_incomplete_items(session, client.app.state.storage, dry_run=False)
        assert applied.rebuilt == 2
        session.expire_all()
        rebuilt_table = session.get(Item, table2.id)
        rebuilt_ref = session.get(Item, bushman.id)
        assert "0.72" in rebuilt_table.text
        assert "Vaccine effectiveness" in rebuilt_table.text
        assert rebuilt_table.text != session.get(Item, table1.id).text
        assert "Bushman" in rebuilt_ref.text
        assert "meta-analysis" in rebuilt_ref.text
        assert rebuilt_ref.text != session.get(Item, cramer.id).text
        live = [
            row.text
            for row in session.scalars(
                select(Item).where(Item.paper_id == paper_id, Item.retired_at.is_(None))
            )
        ]
        assert len(live) == len(set(live))
    finally:
        session.close()


def test_repair_refuses_a_rebuild_that_would_duplicate_a_live_item(client):
    paper_id, items = _ingest_repair_paper(
        client,
        REPAIR_XML.replace(b"PMC88001", b"PMC88002").replace(b"10.1234/repair.match", b"10.1234/repair.dup"),
    )
    bushman = next(item for item in items if item.kind == "reference" and "Bushman" in item.text)
    session = client.app.state.Session()
    try:
        stored = session.get(Item, bushman.id)
        full = stored.text
        stored.text = "Bushman BJ, Wang MC. 2009."
        session.add(
            Item(
                id="dup-bushman-item-00000000000001",
                paper_id=paper_id,
                kind="reference",
                position=99,
                text=full,
                is_hidden_test=False,
            )
        )
        session.commit()
        result = repair_incomplete_items(session, client.app.state.storage, dry_run=False)
        session.expire_all()
        stored = session.get(Item, bushman.id)
        assert stored.text != full
        assert stored.retired_at is not None
        assert result.rebuilt == 0
    finally:
        session.close()
