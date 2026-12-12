from publicpapers.intake.jats import parse_jats
from publicpapers.intake.pipeline import VersionFixed, ingest_xml
from publicpapers.storage import LocalStorage

FIXTURE = b"""<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.1234/example.paper</article-id>
      <article-id pub-id-type="pmcid">PMC123</article-id>
      <title-group><article-title>Example study of integer scores</article-title></title-group>
      <contrib-group>
        <contrib contrib-type="author">
          <name><surname>Smith</surname><given-names>Ada</given-names></name>
        </contrib>
      </contrib-group>
      <pub-date pub-type="epub"><year>2019</year></pub-date>
      <license license-type="open-access">
        <license-p>This is an open access article under CC-BY.</license-p>
      </license>
    </article-meta>
  </front>
  <body>
    <p>The groups differed, t(18) = 2.10, p = .050, which we report directly.</p>
    <p>The mean score was M = 5.23 (N = 10) in the sample.</p>
    <table-wrap>
      <caption><p>Scores by group</p></caption>
      <table>
        <tr><th>Group</th><th>Mean</th></tr>
        <tr><td>A</td><td>5.23</td></tr>
      </table>
    </table-wrap>
  </body>
  <back>
    <ref-list>
      <ref id="r1">
        <element-citation>
          <article-title>Sleep and serotonin in healthy adults</article-title>
          <year>2014</year>
          <person-group><name><surname>Doe</surname><given-names>Jane</given-names></name></person-group>
          <pub-id pub-id-type="doi">10.5555/sleep</pub-id>
        </element-citation>
      </ref>
    </ref-list>
  </back>
</article>
"""


def test_parser_splits_statistic_table_and_reference():
    paper = parse_jats(FIXTURE)
    assert paper.doi == "10.1234/example.paper"
    assert paper.year == 2019
    assert paper.authors == ["Ada Smith"]
    assert paper.closed is False
    kinds = [item.kind for item in paper.items]
    assert kinds.count("statistic") == 2
    assert kinds.count("table") == 1
    assert kinds.count("reference") == 1
    assert any("t(18)" in item.text for item in paper.items)
    assert any("10.5555/sleep" in item.text for item in paper.items)


def test_id_only_and_url_only_references_are_not_items():
    from publicpapers.intake.jats import reference_is_assignable

    truncated = "Cho CT, Wenner HA. Bacteriol. 1973. p. 1. COI…"
    accession = "[EMBL:SRP017681] [https://www.ebi.ac.uk/ena/browser/view/SRP017681]"
    url_only = "https://www.ncbi.nlm.nih.gov/bioproject/PRJNA1234567"
    titled = "Jane Doe. Sleep and serotonin in healthy adults. 2014. doi:10.5555/sleep"
    journal_page = [
        "Cecic I, Korbelik M. Cancer Lett. 2002. p. 43. COI number [...]",
        "Xie HY ... Small. 2005. p. 506",
        "Masala O, Seshadri R. Annu. 2004. p. 41",
    ]
    assert reference_is_assignable(truncated) is False
    assert reference_is_assignable(accession) is False
    assert reference_is_assignable(url_only) is False
    assert reference_is_assignable(titled) is True
    assert all(reference_is_assignable(text) is False for text in journal_page)

    xml = FIXTURE.replace(
        b"</ref-list>",
        (
            "<ref><mixed-citation>" + accession + "</mixed-citation></ref>"
            "<ref><mixed-citation>" + truncated + "</mixed-citation></ref>"
            "</ref-list>"
        ).encode(),
    )
    paper = parse_jats(xml)
    references = [item.text for item in paper.items if item.kind == "reference"]
    assert any("10.5555/sleep" in text for text in references)
    assert not any("Wenner" in text for text in references)
    assert not any("SRP017681" in text for text in references)


def test_table_notes_are_part_of_the_item_text():
    xml = FIXTURE.replace(
        b"</table>\n    </table-wrap>",
        b"""</table>
      <table-wrap-foot><fn><p>SD = 1.58, N = 10.</p></fn></table-wrap-foot>
    </table-wrap>""",
    )
    paper = parse_jats(xml)
    tables = [item.text for item in paper.items if item.kind == "table"]
    assert len(tables) == 1
    assert "Scores by group" in tables[0]
    assert "SD = 1.58" in tables[0]
    assert "5.23" in tables[0]


def test_closed_license_is_detected():
    xml = FIXTURE.replace(
        b'<license license-type="open-access">\n        <license-p>This is an open access article under CC-BY.</license-p>\n      </license>',
        b"<license><license-p>All rights reserved.</license-p></license>",
    )
    paper = parse_jats(xml)
    assert paper.closed is True


def test_ingest_fixes_the_first_hash(tmp_path, client):
    storage = LocalStorage(tmp_path / "snap")
    session = client.app.state.Session()
    try:
        first = ingest_xml(session, storage, pmcid="PMC123", xml=FIXTURE)
        session.commit()
        again = ingest_xml(session, storage, pmcid="PMC123", xml=FIXTURE)
        session.commit()
        assert again.id == first.id
        assert first.content_hash.startswith("sha256:")
        changed = FIXTURE.replace(b"Example study", b"Example report")
        try:
            ingest_xml(session, storage, pmcid="PMC123", xml=changed)
            raise AssertionError("expected the first snapshot to stay fixed")
        except VersionFixed:
            session.rollback()
        session.expire_all()
        stored = session.get(type(first), first.id)
        assert stored.content_hash == first.content_hash
    finally:
        session.close()
