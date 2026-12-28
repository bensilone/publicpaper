"""JATS UTF-8 titles, front-matter authors, trans-title, and Layer 2 full text."""

import httpx
from sqlalchemy import select

from publicpapers.article import readable_article, readable_review_article
from publicpapers.config import Settings
from publicpapers.intake.fetch import fetch_pmc_xml
from publicpapers.intake.jats import parse_jats
from publicpapers.intake.pipeline import ingest_xml
from publicpapers.intake.repair import (
    metadata_looks_garbled,
    paper_needs_metadata_repair,
    repair_jats_metadata,
    repair_paper_metadata,
)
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


def _author_xml(pmcid: str, doi: str, authors: list[tuple[str, str]], title: str = "Author metadata study") -> bytes:
    contribs = "\n".join(
        (
            "        <contrib contrib-type=\"author\">"
            f"<name><surname>{surname}</surname><given-names>{given}</given-names></name>"
            "</contrib>"
        )
        for given, surname in authors
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">{doi}</article-id>
      <article-id pub-id-type="pmcid">{pmcid}</article-id>
      <title-group><article-title>{title}</article-title></title-group>
      <contrib-group>
{contribs}
      </contrib-group>
      <abstract><p>This abstract describes a small integer study of treated scores.</p></abstract>
    </article-meta>
  </front>
  <body>
    <p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p>
  </body>
</article>
""".encode("utf-8")


NESTED_DUPLICATE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.1186/s11689-026-09722-z</article-id>
      <article-id pub-id-type="pmcid">PMC13772524</article-id>
      <title-group><article-title>Consortium author study</article-title></title-group>
      <contrib-group>
        <contrib contrib-type="author">
          <name><surname>Wanniarachchi</surname><given-names>Sadali</given-names></name>
        </contrib>
        <contrib contrib-type="author">
          <collab>the STAARS and EDEN Teams
            <contrib-group>
              <contrib contrib-type="author">
                <name><surname>Agyapong</surname><given-names>Mary</given-names></name>
              </contrib>
              <contrib contrib-type="author">
                <name><surname>Tomkins</surname><given-names>Helen</given-names></name>
              </contrib>
            </contrib-group>
          </collab>
        </contrib>
        <contrib contrib-type="author">
          <name><surname>Tomkins</surname><given-names>Helen</given-names></name>
        </contrib>
      </contrib-group>
      <abstract><p>This abstract describes a consortium author list.</p></abstract>
    </article-meta>
  </front>
  <body>
    <p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p>
  </body>
</article>
"""


def _confirm(session, paper):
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


def test_repair_jats_metadata_rewrites_garbled_authors_when_count_is_unchanged(client, tmp_path):
    storage = LocalStorage(tmp_path / "snap")
    cases = [
        (
            "PMC13804053",
            "10.3390/jcm15228771",
            [("Javier", "Amigó-Bardají"), ("Raúl", "Minoves Sabanés")],
            ["Javier AmigÃ³-BardajÃ­", "RaÃºl Minoves SabanÃ©s"],
            ["Javier Amigó-Bardají", "Raúl Minoves Sabanés"],
        ),
        (
            "PMC11774973",
            "10.9/marie-eve",
            [("Marie-Ève", "Tremblay")],
            ["Marie-Ãˆve Tremblay"],
            ["Marie-Ève Tremblay"],
        ),
        (
            "PMC12608469",
            "10.9/oconnell",
            [("Flynn P.", "O’Connell")],
            ["Flynn P. Oâ€™Connell"],
            ["Flynn P. O’Connell"],
        ),
        (
            "PMC13164368",
            "10.9/turkish-authors",
            [("Altuğ", "Güner"), ("İlknur", "Aykurt Karlıbel")],
            ["AltuÄŸ GÃ¼ner", "Ä°lknur Aykurt KarlÄ±bel"],
            ["Altuğ Güner", "İlknur Aykurt Karlıbel"],
        ),
    ]
    session = client.app.state.Session()
    paper_ids = []
    try:
        for pmcid, doi, xml_authors, garbled, clean in cases:
            paper = ingest_xml(
                session,
                storage,
                pmcid=pmcid,
                xml=_author_xml(pmcid, doi, xml_authors),
            )
            paper.authors = list(garbled)
            session.commit()
            paper_ids.append((paper.id, garbled, clean, pmcid))
    finally:
        session.close()

    session = client.app.state.Session()
    try:
        for paper_id, garbled, clean, pmcid in paper_ids:
            paper = session.get(Paper, paper_id)
            assert paper.authors == garbled
            assert len(paper.authors) == len(clean)
            assert len(set(paper.authors)) == len(paper.authors)
        reports = repair_jats_metadata(session, storage, limit=20)
        session.commit()
        for paper_id, garbled, clean, pmcid in paper_ids:
            repaired = session.get(Paper, paper_id)
            assert repaired.authors == clean
            assert any(row["pmcid"] == pmcid and "authors" in row["fields"] for row in reports)
    finally:
        session.close()


def test_repair_jats_metadata_falls_back_to_repair_text_without_xml(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/no-xml-authors", title="No XML author study", confirmed=False)
        paper.authors = ["Javier AmigÃ³-BardajÃ­", "Marie-Ãˆve Tremblay"]
        paper.storage_key = ""
        session.commit()
        paper_id = paper.id
        report = repair_paper_metadata(session, None, paper)
        session.commit()
        repaired = session.get(Paper, paper_id)
        assert report["changed"] is True
        assert repaired.authors == ["Javier Amigó-Bardají", "Marie-Ève Tremblay"]
    finally:
        session.close()


def test_display_and_api_repair_garbled_authors_without_changing_unicode(client):
    session = client.app.state.Session()
    try:
        garbled = _paper(session, doi="10.9/garbled-authors", title="Garbled author display", confirmed=False)
        garbled.authors = ["Javier AmigÃ³-BardajÃ­", "Flynn P. Oâ€™Connell", "Marie-Ãˆve Tremblay"]
        _confirm(session, garbled)
        clean = _paper(session, doi="10.9/clean-unicode-authors", title="Clean unicode authors", confirmed=False)
        clean.authors = ["José Müller", "François O’Connell", "İlknur Aykurt Karlıbel", "Søren Kierkegaard"]
        _confirm(session, clean)
    finally:
        session.close()

    garbled_api = client.get("/api/papers", params={"doi": "10.9/garbled-authors"}).json()
    assert garbled_api["authors"] == [
        "Javier Amigó-Bardají",
        "Flynn P. O’Connell",
        "Marie-Ève Tremblay",
    ]
    html = client.get("/lookup", params={"doi": "10.9/garbled-authors"}).text
    assert "Javier Amigó-Bardají" in html
    assert "AmigÃ³" not in html
    assert "Oâ€™Connell" not in html

    clean_api = client.get("/api/papers", params={"doi": "10.9/clean-unicode-authors"}).json()
    assert clean_api["authors"] == [
        "José Müller",
        "François O’Connell",
        "İlknur Aykurt Karlıbel",
        "Søren Kierkegaard",
    ]
    clean_html = client.get("/lookup", params={"doi": "10.9/clean-unicode-authors"}).text
    assert "François O’Connell" in clean_html
    assert "İlknur Aykurt Karlıbel" in clean_html


def test_duplicate_consortium_authors_are_deduped_preserving_order(client, tmp_path):
    parsed = parse_jats(NESTED_DUPLICATE_XML)
    assert parsed.authors == ["Sadali Wanniarachchi", "Mary Agyapong", "Helen Tomkins"]

    storage = LocalStorage(tmp_path / "snap")
    session = client.app.state.Session()
    try:
        paper = ingest_xml(session, storage, pmcid="PMC13772524", xml=NESTED_DUPLICATE_XML)
        paper.authors = [
            "Sadali Wanniarachchi",
            "Helen Tomkins",
            "Mary Agyapong",
            "Helen Tomkins",
        ]
        session.commit()
        paper_id = paper.id
        reports = repair_jats_metadata(session, storage, limit=10)
        session.commit()
        repaired = session.get(Paper, paper_id)
        assert repaired.authors == ["Sadali Wanniarachchi", "Mary Agyapong", "Helen Tomkins"]
        assert any(row["changed"] and "authors" in row["fields"] for row in reports)
    finally:
        session.close()


def test_candidate_filter_ignores_clean_accents_and_catches_mojibake(client, tmp_path):
    assert metadata_looks_garbled("José Müller") is False
    assert metadata_looks_garbled("François O’Connell") is False
    assert metadata_looks_garbled("Male–Female-Dependent") is False
    assert metadata_looks_garbled("Émile Zola") is False
    assert metadata_looks_garbled("Søren Kierkegaard") is False
    assert metadata_looks_garbled("Javier AmigÃ³-BardajÃ­") is True
    assert metadata_looks_garbled("Marie-Ãˆve") is True
    assert metadata_looks_garbled("Oâ€™Connell") is True
    assert metadata_looks_garbled("AltuÄŸ GÃ¼ner") is True

    storage = LocalStorage(tmp_path / "snap")
    session = client.app.state.Session()
    try:
        clean = ingest_xml(
            session,
            storage,
            pmcid="PMC9000001",
            xml=_author_xml(
                "PMC9000001",
                "10.9/clean-accents",
                [("François", "O’Connell"), ("José", "García")],
                title="Male–Female-Dependent scores in São Paulo",
            ),
        )
        clean.authors = ["François O’Connell", "José García"] + [f"Author {index}" for index in range(12)]
        session.commit()
        garbled = ingest_xml(
            session,
            storage,
            pmcid="PMC9000002",
            xml=_author_xml(
                "PMC9000002",
                "10.9/garbled-candidate",
                [("Javier", "Amigó-Bardají")],
            ),
        )
        garbled.authors = ["Javier AmigÃ³-BardajÃ­"]
        session.commit()
        clean_id = clean.id
        garbled_id = garbled.id
        assert paper_needs_metadata_repair(clean) is False
        assert paper_needs_metadata_repair(garbled) is True
        reports = repair_jats_metadata(session, storage, limit=20)
        session.commit()
        assert session.get(Paper, clean_id).authors[0] == "François O’Connell"
        assert session.get(Paper, garbled_id).authors == ["Javier Amigó-Bardají"]
        reported = {row["paper_id"] for row in reports}
        assert garbled_id in reported
        assert clean_id not in reported
    finally:
        session.close()


def test_repair_jats_metadata_prints_progress(client, tmp_path, capsys):
    storage = LocalStorage(tmp_path / "snap")
    session = client.app.state.Session()
    try:
        ingest_xml(
            session,
            storage,
            pmcid="PMC9000003",
            xml=_author_xml("PMC9000003", "10.9/progress", [("Ada", "Lovelace")]),
        )
        session.commit()
        repair_jats_metadata(session, storage, limit=5, progress_every=1)
    finally:
        session.close()
    output = capsys.readouterr().out
    assert "repair_jats_metadata start" in output
    assert "repair_jats_metadata progress scanned=" in output
    assert "repair_jats_metadata scanned=" in output

