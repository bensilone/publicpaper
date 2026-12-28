"""JATS UTF-8 titles, front-matter authors, trans-title, and Layer 2 full text."""

import httpx
from sqlalchemy import select

from publicpapers.article import readable_article, readable_review_article
from publicpapers.config import Settings
from publicpapers.intake.fetch import fetch_pmc_xml
from publicpapers.intake.jats import parse_jats
from publicpapers.intake.pipeline import ingest_xml
from publicpapers.intake.repair import repair_jats_metadata, repair_paper_metadata
from publicpapers.models import Paper
from publicpapers.reviews import _flatten_article, capped_review_full_text
from publicpapers.service import utcnow
from publicpapers.storage import LocalStorage
from publicpapers.textrepair import decode_xml_bytes
from tests.test_findings import _item, _paper
from tests.test_reviews import (
    LIMIT_QUOTE,
    QUESTION_QUOTE,
    QUOTE,
    add_review_paper,
    force_reviews,
    qualified,
    review_body,
)
from tests.test_api import auth

JA_TITLE = "日本の小学校算数と中学校数学における達成されたカリキュラム－全国学力・学習状況調査のアラインメント分析－"
EN_TITLE = (
    "Attained Curriculum in Japanese Elementary School Arithmetic and Junior High School "
    "Mathematics: An Alignment Analysis of the National Assessment of Academic Ability"
)

CJK_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<article xml:lang="ja">
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.12688/f1000research.175939.2</article-id>
      <article-id pub-id-type="pmcid">PMC13644845</article-id>
      <title-group>
        <article-title>{JA_TITLE}</article-title>
        <trans-title-group xml:lang="en">
          <trans-title xml:lang="en">{EN_TITLE}</trans-title>
        </trans-title-group>
      </title-group>
      <contrib-group>
        <contrib contrib-type="author">
          <name><surname>Makinae</surname><given-names>Naomichi</given-names></name>
        </contrib>
      </contrib-group>
      <abstract><p>抄録 本稿では，日本の小学校算数および中学校数学における達成されたカリキュラムを分析する.</p></abstract>
    </article-meta>
  </front>
  <body>
    <sec><title>Results</title><p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p></sec>
  </body>
  <sub-article article-type="reviewer-report">
    <front>
      <article-meta>
        <title-group><article-title>Reviewer report</article-title></title-group>
        <contrib-group>
          <contrib contrib-type="author">
            <name><surname>Sato</surname><given-names>Toshihito</given-names></name>
          </contrib>
          <contrib contrib-type="author">
            <name><surname>Kuroda</surname><given-names>Yasufumi</given-names></name>
          </contrib>
          <contrib contrib-type="author">
            <name><surname>Makinae</surname><given-names>Naomichi</given-names></name>
          </contrib>
        </contrib-group>
      </article-meta>
    </front>
  </sub-article>
  <sub-article article-type="author-comment">
    <front>
      <article-meta>
        <contrib-group>
          <contrib contrib-type="author">
            <name><surname>Makinae</surname><given-names>Naomichi</given-names></name>
          </contrib>
        </contrib-group>
      </article-meta>
    </front>
  </sub-article>
</article>
""".encode("utf-8")

FLOATS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<article>
  <front>
    <article-meta>
      <title-group><article-title>Float table study</article-title></title-group>
      <abstract><p>This abstract describes a table stored outside the body.</p></abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Results</title>
      <p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p>
    </sec>
  </body>
  <floats-group>
    <table-wrap>
      <label>Table 1</label>
      <caption><p>Scores by group</p></caption>
      <table>
        <thead><tr><th>Group</th><th>Mean</th></tr></thead>
        <tbody><tr><td>Treated</td><td>5.20</td></tr></tbody>
      </table>
      <table-wrap-foot><fn><p>SD = 1.58, N = 10.</p></fn></table-wrap-foot>
    </table-wrap>
    <fig>
      <label>Figure 1</label>
      <caption><p>See long description.</p></caption>
      <long-desc><p>Box plot means were 58.6 and 67.1.</p></long-desc>
    </fig>
  </floats-group>
</article>
"""

NBSP_XML = (
    "<?xml version='1.0' encoding='UTF-8'?>"
    "<article><front><article-meta>"
    "<title-group><article-title>NBSP study</article-title></title-group>"
    "<abstract><p>Screening for metabolic disease.\u00a0There are limitations.</p></abstract>"
    "</article-meta></front>"
    "<body><p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p></body>"
    "</article>"
).encode("utf-8")


def test_utf8_cjk_xml_without_charset_stays_clean():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/PMC13644845/fullTextXML")
        return httpx.Response(200, headers={"content-type": "application/xml"}, content=CJK_XML)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        body = fetch_pmc_xml(client, "PMC13644845", contact="agents@publicpapers.io")
    assert body == CJK_XML
    parsed = parse_jats(body)
    assert parsed.title == JA_TITLE
    assert "æ" not in parsed.title
    assert parsed.abstract.startswith("抄録")
    assert "小学校" in parsed.abstract


def test_latin1_roundtrip_snapshot_recovers_cjk_title():
    garbled = CJK_XML.decode("utf-8").encode("latin-1", "replace")
    # A true Latin-1 round trip of the UTF-8 file, stored again as UTF-8.
    misdecoded = CJK_XML.decode("latin-1").encode("utf-8")
    assert decode_xml_bytes(misdecoded) == CJK_XML
    parsed = parse_jats(misdecoded)
    assert parsed.title == JA_TITLE
    assert parsed.authors == ["Naomichi Makinae"]
    article = readable_article(misdecoded)
    assert article is not None
    assert "小学校" in article["abstract"]
    assert "æ" not in article["abstract"]
    del garbled


def test_subarticle_review_authors_do_not_leak_into_paper_metadata():
    parsed = parse_jats(CJK_XML)
    assert parsed.title == JA_TITLE
    assert parsed.authors == ["Naomichi Makinae"]
    assert "Toshihito Sato" not in parsed.authors
    assert "Yasufumi Kuroda" not in parsed.authors
    assert parsed.doi == "10.12688/f1000research.175939.2"
    assert parsed.pmcid == "PMC13644845"


def test_english_trans_title_is_extracted_and_shown_on_lookup(client):
    parsed = parse_jats(CJK_XML)
    assert parsed.trans_title == EN_TITLE
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/trans-title", title=JA_TITLE, confirmed=False)
        paper.trans_title = EN_TITLE
        paper.authors = ["Naomichi Makinae"]
        item = _item(
            session,
            paper,
            text="The treated group had a mean score of 5.20 (N = 10).",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow(),
        )
        now = utcnow()
        paper.confirmed_at = now
        item.confirmed_at = now
        item.confirmed_label = "consistent"
        item.confirmed_quote = item.text
        item.confirmed_evidence = {"check": "grim"}
        item.supporter_count = 5
        session.commit()
    finally:
        session.close()

    html = client.get("/lookup", params={"doi": "10.9/trans-title"}).text
    assert JA_TITLE in html
    assert EN_TITLE in html
    assert 'class="trans-title"' in html
    api = client.get("/api/papers", params={"doi": "10.9/trans-title"}).json()
    assert api["title"] == JA_TITLE
    assert api["trans_title"] == EN_TITLE


def test_repair_jats_metadata_fixes_garbled_title_and_leaked_authors(client, tmp_path):
    storage = LocalStorage(tmp_path / "snap")
    session = client.app.state.Session()
    try:
        paper = ingest_xml(session, storage, pmcid="PMC13644845", xml=CJK_XML)
        paper.title = "日本の小学æ ¡算数と中学æ ¡数学における達成されたカリキュラム"
        paper.authors = [
            "Naomichi Makinae",
            "Toshihito Sato",
            "Yasufumi Kuroda",
            "Naomichi Makinae",
        ]
        paper.trans_title = None
        paper.storage_key = paper.storage_key
        session.commit()
        paper_id = paper.id
        clean = ingest_xml(
            session,
            storage,
            pmcid="PMC9990001",
            xml=CJK_XML.replace(b"PMC13644845", b"PMC9990001").replace(
                b"10.12688/f1000research.175939.2", b"10.9/clean-jats"
            ),
        )
        clean_title = clean.title
        clean_authors = list(clean.authors)
        session.commit()
        clean_id = clean.id
    finally:
        session.close()

    session = client.app.state.Session()
    try:
        reports = repair_jats_metadata(session, storage, pmcid="PMC13644845", limit=5)
        session.commit()
        repaired = session.get(Paper, paper_id)
        untouched = session.get(Paper, clean_id)
        assert repaired.title == JA_TITLE
        assert repaired.authors == ["Naomichi Makinae"]
        assert repaired.trans_title == EN_TITLE
        assert any(row["changed"] for row in reports)
        assert untouched.title == clean_title
        assert untouched.authors == clean_authors
        again = repair_paper_metadata(session, storage, repaired)
        assert again["changed"] is False
    finally:
        session.close()


def test_full_text_includes_floats_tables_and_figure_long_desc():
    article = readable_review_article(FLOATS_XML)
    text = _flatten_article(article)
    assert "Table 1" in text
    assert "Scores by group" in text
    assert "Treated" in text and "5.20" in text
    assert "SD = 1.58" in text
    assert "Box plot means were 58.6 and 67.1." in text
    assert "|" in text


def test_nbsp_mojibake_is_cleaned_in_full_text():
    clean = _flatten_article(readable_review_article(NBSP_XML))
    assert "Â" not in clean
    assert "disease." in clean
    misdecoded = NBSP_XML.decode("latin-1").encode("utf-8")
    recovered = _flatten_article(readable_review_article(misdecoded))
    assert "Â" not in recovered
    assert "metabolic disease." in recovered


def test_review_full_text_cap_is_250000_and_quotes_use_the_same_text(client):
    assert Settings.model_fields["review_full_text_chars"].default == 250000
    paper_id = add_review_paper(client, doi="10.9/full-text-cap")
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.id == paper_id))
        full_text, truncated = capped_review_full_text(
            client.app.state.storage, paper, client.app.state.settings
        )
        assert truncated is False
        assert QUOTE in full_text
        assert len(full_text) <= 250000
    finally:
        session.close()

    join = client.get("/join.txt").text
    assert "250,000" in join
    assert "40 rows" in join
    assert "8 to 400 characters" in join
    assert "bad_review" in join
    how = client.get("/how-it-works").text
    assert "250,000" in how
    assert "400" in how


def test_bad_review_names_the_limitation_note_limit(client):
    paper_id = add_review_paper(client, doi="10.9/note-limit")
    qualified(client, "note-limit-bot")
    force_reviews(client)
    body = review_body(paper_id)
    body["key_limitations"][0]["note"] = "x" * 514
    response = client.post("/api/reviews", headers=auth("note-limit-bot"), json=body)
    assert response.status_code == 422
    payload = response.json()
    assert payload["error"] == "bad_review"
    assert "note" in payload["message"]
    assert "400" in payload["message"]
    body["key_limitations"][0]["note"] = LIMIT_QUOTE
    # keep a valid quote already in the fixture paper
    ok = client.post("/api/reviews", headers=auth("note-limit-bot"), json=review_body(paper_id))
    assert ok.status_code == 200, ok.text
