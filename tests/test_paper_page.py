"""Paper detail pages stay readable on a phone and keep findings collapsed."""

from datetime import timedelta

from sqlalchemy import select

from publicpapers.article import readable_article
from publicpapers.models import CorpusPaper, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper
from tests.test_findings import _item, _paper

HASH = "a1b2c3d4e5f60718293a4b5c6d7e8f90112233445566778899aabbccddeeff00"
LONG_HASH = "sha256:" + HASH

JATS = b"""<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.9/readable-paper</article-id>
      <article-id pub-id-type="pmcid">PMC5550001</article-id>
      <title-group><article-title>Readable integer study</article-title></title-group>
      <abstract>
        <p>This abstract describes a small integer study of treated scores.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Introduction</title>
      <p>The introduction explains why the printed mean needs a check.</p>
    </sec>
    <sec>
      <title>Results</title>
      <p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p>
      <table-wrap>
        <label>1</label>
        <caption><p>Scores by group</p></caption>
        <table>
          <tr><th>Group</th><th>Mean</th></tr>
          <tr><td>Treated</td><td>5.20</td></tr>
        </table>
      </table-wrap>
    </sec>
  </body>
  <back>
    <ref-list>
      <ref id="r1">
        <element-citation>
          <article-title>Sleep and serotonin in healthy adults</article-title>
          <year>2014</year>
        </element-citation>
      </ref>
    </ref-list>
  </back>
</article>
"""


def _confirm_paper(session, paper, items):
    now = utcnow()
    paper.confirmed_at = now
    paper.content_hash = LONG_HASH
    for item, label, quote, evidence in items:
        item.confirmed_label = label
        item.confirmed_quote = quote
        item.confirmed_evidence = evidence
        item.confirmed_at = now
        item.supporter_count = 5
    session.commit()


def test_readable_article_formats_jats_headings_and_tables():
    article = readable_article(JATS)
    assert article is not None
    assert "integer study" in article["abstract"]
    headings = [section["heading"] for section in article["sections"]]
    assert "Introduction" in headings
    assert "Results" in headings
    assert "References" in headings
    results = next(section for section in article["sections"] if section["heading"] == "Results")
    kinds = [block["kind"] for block in results["blocks"]]
    assert "p" in kinds
    assert "table" in kinds
    table = next(block for block in results["blocks"] if block["kind"] == "table")
    assert table["headers"] == ["Group", "Mean"]
    assert table["rows"] == [["Treated", "5.20"]]
    assert table["caption"].startswith("Table 1")


def test_paper_page_wraps_sha256_and_collapses_findings(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/collapse-findings", title="Collapsed findings study", confirmed=False)
        paper.pmcid = "PMC5550002"
        paper.openalex_id = "W5550002"
        paper.authors = ["Ada Lovelace"]
        paper.field = "biology"
        paper.abstract_text = "Stored abstract for a paper whose full text is not on this page."
        paper.license = "CC-BY-4.0"
        flagged = _item(
            session,
            paper,
            text="Flagged quote on the paper page.",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow(),
        )
        consistent = _item(
            session,
            paper,
            text="Consistent quote on the paper page.",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow() + timedelta(minutes=1),
        )
        consistent.position = 1
        now = utcnow()
        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid=paper.pmcid,
                doi=paper.doi,
                title=paper.title,
                journal="Journal of Readable Studies",
                year=2018,
                field="biology",
                license="CC BY 4.0",
                license_code="cc-by",
                redistributable=True,
                source="europepmc",
                source_url="https://example.test/paper",
                paper_id=paper.id,
                created_at=now,
                updated_at=now,
            )
        )
        _confirm_paper(
            session,
            paper,
            [
                (
                    flagged,
                    "statistically_impossible",
                    "Flagged quote on the paper page.",
                    {"check": "grim", "consistent": False, "mean": "4.51", "n": 10, "summary": "The printed mean cannot occur."},
                ),
                (
                    consistent,
                    "consistent",
                    "Consistent quote on the paper page.",
                    {"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
                ),
            ],
        )
    finally:
        session.close()

    page = client.get("/lookup", params={"doi": "10.9/collapse-findings"})
    assert page.status_code == 200
    html = page.text
    assert LONG_HASH in html
    assert 'class="mono snapshot-hash"' in html
    assert "Journal of Readable Studies" in html
    assert "Ada Lovelace" in html
    assert "1 substantive flag" in html
    assert "Statistics · 1 flag · 1 consistent" in html
    assert html.index("Flagged for review") < html.index("1 consistent item")
    assert html.count("<details") >= 2
    assert "finding-fold" in html
    assert "Flagged quote on the paper page." in html
    assert "Consistent quote on the paper page." in html
    assert "Statistically impossible" in html
    assert "Flagged for review" in html
    assert "Consistent" in html
    assert "PMC article" in html
    assert "Download PDF" in html
    assert "https://doi.org/10.9/collapse-findings" in html
    assert "https://openalex.org/W5550002" in html
    assert "Stored abstract for a paper whose full text is not on this page." in html
    assert "does not include the full text" in html
    assert "fraud" not in html.casefold()
    assert "prize" not in html.casefold()
    assert "PublicPapers" not in html

    css = client.get("/static/style.css").text
    assert ".snapshot-hash" in css
    assert "word-break: break-all" in css
    assert "overflow-wrap: anywhere" in css


def test_paper_page_renders_stored_full_text(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/readable-paper", title="Readable integer study", confirmed=False)
        paper.pmcid = "PMC5550001"
        paper.license = "CC-BY-4.0"
        paper.abstract_text = "This abstract describes a small integer study of treated scores."
        item = _item(
            session,
            paper,
            text="The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow(),
        )
        digest = HASH
        key = f"snapshots/{paper.id}/{digest}.xml"
        paper.storage_key = client.app.state.storage.put_bytes(key, JATS, "application/xml")
        paper.content_hash = "sha256:" + digest
        _confirm_paper(
            session,
            paper,
            [
                (
                    item,
                    "consistent",
                    "The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
                    {"check": "grim", "consistent": True, "mean": "5.20", "n": 10},
                )
            ],
        )
        paper.content_hash = "sha256:" + digest
        session.commit()
    finally:
        session.close()

    html = client.get("/lookup", params={"doi": "10.9/readable-paper"}).text
    assert "Full paper" in html
    assert "Introduction" in html
    assert "The introduction explains why the printed mean needs a check." in html
    assert "Results" in html
    assert "Scores by group" in html
    assert "Agrees with the printed values" in html
    assert "Treated" in html
    assert "Sleep and serotonin in healthy adults" in html
    assert "does not include the full text" not in html
    assert 'id="full-paper"' in html
    assert 'href="#findings"' in html
    assert 'href="#full-paper"' in html


def test_unconfirmed_paper_page_wraps_snapshot_hash(client):
    add_paper(client, doi="10.9/open-hash", field="biology", texts=[("statistic", "A mean of 5.20 (N = 10).")])
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/open-hash"))
        paper.content_hash = LONG_HASH
        paper.pmcid = "PMC5550003"
        session.commit()
    finally:
        session.close()
    html = client.get("/lookup", params={"doi": "10.9/open-hash"}).text
    assert "no confirmed findings" in html
    assert LONG_HASH in html
    assert 'class="mono snapshot-hash"' in html
    assert "PMC article" in html
    assert "<details" not in html
