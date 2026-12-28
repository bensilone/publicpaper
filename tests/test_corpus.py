"""Corpus manifests, dedupe, checkpoint resume, and the assignment probe."""

from __future__ import annotations

import gzip
import io
import os
import tarfile
import time
import tracemalloc
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql

from publicpapers.config import Settings
from publicpapers.corpus.checkpoint import clear_checkpoint, load_checkpoint, save_checkpoint
from publicpapers.corpus.dedupe import clean_doi, clean_pmcid, clean_pmid, same_study
from publicpapers.corpus.http import PoliteClient, _ChunkReader
from publicpapers.corpus.license import classify_license
from publicpapers.corpus.materialize import corpus_storage
from publicpapers.corpus.metadata import enrich_drafts
from publicpapers.corpus.parse import (
    archives_from,
    draft_from_biorxiv,
    draft_from_plos,
    draft_from_pmc_metadata,
    iter_archive_members,
    iter_article_xml,
    parse_inventory_csv,
    parse_list_objects,
    parse_oa_listing,
    pmc_oa_https_url,
    plos_xml_url,
    scan_flags,
    supplementary_files,
    supplementary_from_urls,
)
from publicpapers.corpus.pipeline import run_source
from publicpapers.corpus.records import CorpusDraft
from publicpapers.corpus.sample import sample_indexed, sample_statement
from publicpapers.corpus.sources import (
    ArchiveParseMiss,
    EuropePmcBackfill,
    PmcOaBackfill,
    _pmc_draft,
    archive_may_finish,
    iter_limited_batches,
)
from publicpapers.corpus.store import accept_draft
from publicpapers.db import _INDEXES, init_db, make_engine, make_session_factory
from publicpapers.models import CorpusPaper, Item
from publicpapers.service import utcnow
from publicpapers.storage import LocalStorage

ARTICLE = b"""<?xml version="1.0"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
  <front>
    <journal-meta><journal-title>Example Journal</journal-title></journal-meta>
    <article-meta>
      <article-id pub-id-type="pmcid">PMC4242</article-id>
      <article-id pub-id-type="pmid">4242</article-id>
      <article-id pub-id-type="doi">10.1000/example.assign</article-id>
      <title-group><article-title>Example study of a treated group</article-title></title-group>
      <pub-date pub-type="epub"><year>2020</year></pub-date>
      <permissions>
        <license xlink:href="https://creativecommons.org/licenses/by/4.0/">
          <license-p>CC BY 4.0</license-p>
        </license>
      </permissions>
    </article-meta>
  </front>
  <body>
    <p>The treated group had a mean score of 5.20 (N = 10) on the integer scale.</p>
    <table-wrap>
      <caption><p>Table 1 results for the treated arm</p></caption>
      <table><tr><td>Group</td><td>12</td></tr></table>
    </table-wrap>
    <supplementary-material xlink:href="https://example.test/data/table_s1.csv">
      <label>Data S1</label>
    </supplementary-material>
  </body>
  <back>
    <ref-list>
      <ref><mixed-citation>Ada Lovelace. A long enough article title. Journal. 2018.</mixed-citation></ref>
    </ref-list>
  </back>
</article>
"""


def _settings(tmp_path) -> Settings:
    return Settings(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path / "store"),
        dev_auth=False,
        public_base_url="http://localhost:8000",
    )


def _draft(i: int, **overrides) -> CorpusDraft:
    raw = dict(
        pmcid=None,
        pmid=None,
        doi=f"10.1000/corpus.{i}",
        title=f"Study {i}",
        journal="Journal",
        year=2020,
        field="biology",
        subject=None,
        license_raw="CC BY",
        license_code="cc-by",
        redistributable=False,
        source="europepmc",
        source_url=f"https://doi.org/10.1000/corpus.{i}",
        xml_url=None,
        has_tables=True,
        has_statistics=True,
        has_supplementary=False,
        n_refs=4,
    )
    raw.update(overrides)
    return CorpusDraft(**raw)


class MemorySource:
    name = "memory"

    def __init__(self, drafts: list[CorpusDraft], *, fail_after: int | None = None):
        self.drafts = drafts
        self.fail_after = fail_after
        self.yielded = 0

    def batches(self, cursor: str, known=None):
        del known
        start = int(cursor or "0")
        while start < len(self.drafts):
            if self.fail_after is not None and self.yielded >= self.fail_after:
                raise RuntimeError("stopped")
            chunk = self.drafts[start : start + 2]
            start += len(chunk)
            self.yielded += 1
            yield str(start), chunk


@pytest.mark.parametrize(
    ("raw", "source_open", "code", "keep", "redistributable"),
    [
        ("CC BY 4.0", False, "cc-by", True, True),
        ("https://creativecommons.org/licenses/by-nc-nd/4.0/", False, "cc-by-nc-nd", True, False),
        ("cc_by_nc", False, "cc-by-nc", True, False),
        ("cc_by", False, "cc-by", True, True),
        ("cc_no", False, "all-rights-reserved", False, False),
        ("cc0_ng", False, "cc0", True, True),
        ("TDM", True, "tdm", True, False),
        ("CC BY-ND", False, "cc-by-nd", True, False),
        ("all rights reserved", True, "all-rights-reserved", False, False),
        ("", True, "unknown", True, False),
        ("", False, "unknown", False, False),
    ],
)
def test_license_classes(raw, source_open, code, keep, redistributable):
    decision = classify_license(raw, source_open=source_open)
    assert decision.code == code
    assert decision.keep is keep
    assert decision.redistributable is redistributable


def test_scan_flags_and_supplementary_manifest():
    tables, suppl, stats, n_refs = scan_flags(ARTICLE)
    assert tables is True
    assert suppl is True
    assert stats is True
    assert n_refs == 1
    files = supplementary_files(ARTICLE)
    assert files == [
        {
            "name": "Data S1",
            "url": "https://example.test/data/table_s1.csv",
            "role": "supplementary",
        }
    ]
    from_urls = supplementary_from_urls(
        [
            "https://example.test/figure1.jpg",
            "https://example.test/mmc1.xlsx",
        ]
    )
    assert len(from_urls) == 1
    assert from_urls[0]["name"] == "mmc1.xlsx"


def test_oa_listing_cursor_and_articleset():
    html = """
    <a href="PMC100_PMC200.xml.gz">old</a>
    <a href="PMC300_PMC400.xml.gz">new</a>
    <a href="PMC300_PMC400.xml.gz">dup</a>
    """
    names = parse_oa_listing(html)
    assert names == ["PMC300_PMC400.xml.gz", "PMC100_PMC200.xml.gz"]
    pending, index = archives_from(names, "PMC300_PMC400.xml.gz#12")
    assert pending[0] == "PMC300_PMC400.xml.gz"
    assert index == 12
    pending, index = archives_from(names, "PMC300_PMC400.xml.gz#done")
    assert pending == ["PMC100_PMC200.xml.gz"]
    assert index == 0
    payload = (
        b"<?xml version='1.0'?><pmc-articleset>"
        b"<article><front><article-title>One</article-title></front></article>"
        b"<article><front><article-title>Two</article-title></front>"
        b"<sub-article><article><front><article-title>Inner</article-title></front></article></sub-article>"
        b"</article></pmc-articleset>"
    )
    articles = list(iter_article_xml(gzip.compress(payload)))
    assert len(articles) == 2
    assert b"One" in articles[0]
    assert b"Two" in articles[1]


def test_articles_root_yields_each_child(capsys):
    payload = b"""<?xml version="1.0"?>
    <articles>
      <article><front><article-title>Alpha paper</article-title></front></article>
      <article><front><article-title>Beta paper</article-title></front>
        <sub-article><article><front><article-title>Inner</article-title></front></article></sub-article>
      </article>
    </articles>
    """
    articles = list(iter_article_xml(payload))
    assert len(articles) == 2
    assert b"Alpha paper" in articles[0]
    assert b"Beta paper" in articles[1]
    assert b"Inner" not in articles[1]
    assert "not a known set" not in capsys.readouterr().out


def test_unknown_root_is_logged_and_still_split(capsys):
    payload = b"<collection><article><front><article-title>Zed</article-title></front></article></collection>"
    articles = list(iter_article_xml(payload))
    assert len(articles) == 1
    assert b"Zed" in articles[0]
    assert "collection" in capsys.readouterr().out


def test_pmc_inventory_and_metadata():
    rows = parse_inventory_csv(
        '"pmc-oa-opendata","metadata/PMC10000002.1.json","2026-01-08T11:47:59.000Z","abc"\n'
        '"pmc-oa-opendata","PMC10000002.1/PMC10000002.1.xml","2026-01-08T11:47:59.000Z","def"\n'
    )
    assert rows == [("metadata/PMC10000002.1.json", "2026-01-08T11:47:59.000Z")]
    keys, token = parse_list_objects(
        b"""<?xml version="1.0"?>
        <ListBucketResult>
          <Contents><Key>metadata/PMC1.1.json</Key></Contents>
          <IsTruncated>true</IsTruncated>
          <NextContinuationToken>next-page</NextContinuationToken>
        </ListBucketResult>"""
    )
    assert keys == ["metadata/PMC1.1.json"]
    assert token == "next-page"
    draft = draft_from_pmc_metadata(
        {
            "pmcid": "PMC1",
            "pmid": "99",
            "doi": "10.1000/pmc.1",
            "title": "A biology paper",
            "citation": "PLoS Biol. 2020;1:1",
            "is_pmc_openaccess": True,
            "license_code": "cc-by",
            "xml_url": "https://pmc-oa-opendata.s3.amazonaws.com/PMC1.1/PMC1.1.xml?md5=abc",
            "media_urls": ["https://example.test/supplement-s1.csv"],
            "is_retracted": False,
        },
        require_checkable=True,
    )
    assert draft is not None
    assert draft.redistributable is True
    assert draft.xml_url.endswith("PMC1.1.xml")
    assert draft.has_supplementary is True
    assert draft.pmcid == "PMC1"
    closed = draft_from_pmc_metadata(
        {"pmcid": "PMC2", "license_code": "all-rights-reserved", "is_pmc_openaccess": False},
        require_checkable=True,
    )
    assert closed is None


def test_pmc_oa_s3_urls_become_https():
    assert pmc_oa_https_url(
        "s3://pmc-oa-opendata/PMC10000000.1/PMC10000000.1.xml?md5=a332a3d562c0f8576fbc075a72cec512"
    ) == "https://pmc-oa-opendata.s3.amazonaws.com/PMC10000000.1/PMC10000000.1.xml"
    assert pmc_oa_https_url(
        "https://pmc-oa-opendata.s3.amazonaws.com/PMC1.1/PMC1.1.xml?md5=abc"
    ) == "https://pmc-oa-opendata.s3.amazonaws.com/PMC1.1/PMC1.1.xml"
    assert pmc_oa_https_url("s3://other-bucket/PMC1.1/PMC1.1.xml") == "s3://other-bucket/PMC1.1/PMC1.1.xml"
    draft = draft_from_pmc_metadata(
        {
            "pmcid": "PMC10000000",
            "pmid": "37471719",
            "title": "Editorial",
            "citation": "Chic Med Exam. 1867 Jan;8(1):54-64.",
            "is_pmc_openaccess": True,
            "license_code": "CC0",
            "xml_url": "s3://pmc-oa-opendata/PMC10000000.1/PMC10000000.1.xml?md5=a332a3d562c0f8576fbc075a72cec512",
            "media_urls": [
                "s3://pmc-oa-opendata/PMC10000000.1/supplement-s1.csv?md5=83ffa86a228d7eca6e9e44e6243412ca"
            ],
            "is_retracted": False,
        },
        require_checkable=True,
    )
    assert draft is not None
    assert draft.xml_url == "https://pmc-oa-opendata.s3.amazonaws.com/PMC10000000.1/PMC10000000.1.xml"
    assert draft.manifest[0]["url"] == (
        "https://pmc-oa-opendata.s3.amazonaws.com/PMC10000000.1/supplement-s1.csv"
    )


def _pmc_meta(**overrides):
    payload = {
        "pmcid": "PMC4242",
        "pmid": "4242",
        "doi": "10.1000/example.assign",
        "title": "Example study of a treated group",
        "citation": "Example Journal. 2020;1:1",
        "is_pmc_openaccess": True,
        "license_code": "cc-by",
        "xml_url": "s3://pmc-oa-opendata/PMC4242.1/PMC4242.1.xml?md5=abc",
        "media_urls": [],
        "is_retracted": False,
    }
    payload.update(overrides)
    return payload


def test_pmc_draft_fetches_https_for_s3_xml_url():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert request.url.scheme == "https"
        assert request.url.host == "pmc-oa-opendata.s3.amazonaws.com"
        return httpx.Response(200, content=ARTICLE)

    http = PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=False,
    )
    draft = _pmc_draft(http, _pmc_meta(), require_checkable=True, known=None)
    assert draft is not None
    assert draft.xml_url == "https://pmc-oa-opendata.s3.amazonaws.com/PMC4242.1/PMC4242.1.xml"
    assert draft.has_tables is True
    assert seen == ["https://pmc-oa-opendata.s3.amazonaws.com/PMC4242.1/PMC4242.1.xml"]


def test_pmc_draft_skips_unsupported_xml_url_scheme():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected fetch {request.url}")

    http = PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=False,
    )
    skipped = _pmc_draft(
        http,
        _pmc_meta(xml_url="ftp://example.test/PMC4242.1.xml"),
        require_checkable=True,
        known=None,
    )
    assert skipped is None
    kept = _pmc_draft(
        http,
        _pmc_meta(xml_url="s3://other-bucket/PMC4242.1/PMC4242.1.xml"),
        require_checkable=False,
        known=None,
    )
    assert kept is not None
    assert kept.xml_url == "s3://other-bucket/PMC4242.1/PMC4242.1.xml"
    assert kept.xml is None


def test_pmc_oa_backfill_continues_after_unsupported_xml_url():
    listing = b"""<?xml version="1.0"?>
    <ListBucketResult>
      <Contents><Key>metadata/PMC4242.1.json</Key></Contents>
      <Contents><Key>metadata/PMC4243.1.json</Key></Contents>
      <IsTruncated>false</IsTruncated>
    </ListBucketResult>"""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in {"", "/"}:
            return httpx.Response(200, content=listing)
        if path.endswith("metadata/PMC4242.1.json"):
            return httpx.Response(200, json=_pmc_meta(xml_url="ftp://example.test/bad.xml"))
        if path.endswith("metadata/PMC4243.1.json"):
            return httpx.Response(
                200,
                json=_pmc_meta(
                    pmcid="PMC4243",
                    pmid="4243",
                    doi="10.1000/example.assign.2",
                    xml_url="s3://pmc-oa-opendata/PMC4243.1/PMC4243.1.xml?md5=def",
                ),
            )
        if path.endswith("PMC4243.1/PMC4243.1.xml"):
            return httpx.Response(200, content=ARTICLE)
        return httpx.Response(404)

    http = PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=False,
    )
    source = PmcOaBackfill(http, batch_size=10, require_checkable=True)
    batches = list(source.batches(""))
    drafts = [draft for _cursor, batch in batches for draft in batch]
    assert [draft.pmcid for draft in drafts] == ["PMC4243"]
    assert drafts[0].xml_url == "https://pmc-oa-opendata.s3.amazonaws.com/PMC4243.1/PMC4243.1.xml"


def test_preprint_and_plos_parsers():
    assert draft_from_biorxiv({"doi": "10.1101/2020.01.01.1", "license": "cc_no", "title": "No"}, server="biorxiv") is None
    kept = draft_from_biorxiv(
        {
            "doi": "10.1101/2020.01.01.1",
            "license": "cc_by",
            "title": "Neural populations",
            "category": "neuroscience",
            "date": "2020-02-02",
            "version": "2",
            "jatsxml": "/content/10.1101/2020.01.01.1v2.source.xml",
        },
        server="biorxiv",
    )
    assert kept is not None
    assert kept.redistributable is True
    assert kept.field == "biology"
    assert kept.xml_url.startswith("https://www.biorxiv.org/")
    plos = draft_from_plos(
        {
            "id": "10.1371/journal.pbio.1000001",
            "title_display": "Cells",
            "journal": "PLoS Biology",
            "publication_date": "2019-05-01T00:00:00Z",
        }
    )
    assert plos is not None
    assert plos.field == "biology"
    assert plos_xml_url(plos.doi or "") == (
        "https://journals.plos.org/plosbiology/article/file?id=10.1371/journal.pbio.1000001&type=manuscript"
    )


def test_identity_normalization():
    assert clean_doi("https://doi.org/10.1000/ABC") == "10.1000/abc"
    assert clean_pmcid("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC12/") == "PMC12"
    assert clean_pmid("PMID: 00042") == "42"
    assert same_study(("10.1/a", None, None), (None, "PMC1", "10.1/a")) is False
    assert same_study(("10.1/a", "PMC1", None), ("10.1/a", None, "5")) is True
    assert same_study((None, None, "5"), (None, "PMC9", "5")) is True


def test_dedupe_merges_ids_and_skips_closed_full_text(tmp_path):
    settings = _settings(tmp_path)
    engine = make_engine(settings.database_url)
    init_db(engine)
    storage = LocalStorage(tmp_path / "corpus")
    factory = make_session_factory(engine)
    with factory() as session:
        first = accept_draft(session, storage, _draft(1, pmcid="PMC1", pmid=None), settings=settings, require_checkable=True)
        second = accept_draft(
            session,
            storage,
            _draft(1, pmcid=None, pmid="77", doi="10.1000/corpus.1"),
            settings=settings,
            require_checkable=True,
        )
        third = accept_draft(session, storage, _draft(2, pmcid="PMC2"), settings=settings, require_checkable=True)
        restricted = _draft(
            3,
            pmcid="PMC3",
            doi="10.1000/corpus.3",
            license_code="cc-by-nc-nd",
            redistributable=False,
            xml=ARTICLE,
            manifest=[{"name": "s1.csv", "url": "https://example.test/s1.csv", "role": "supplementary"}],
        )
        assert accept_draft(session, storage, restricted, settings=settings, require_checkable=True) == "stored"
        session.commit()
        assert first == "stored"
        assert second == "duplicate"
        assert third == "stored"
        row = session.scalar(select(CorpusPaper).where(CorpusPaper.pmcid == "PMC1"))
        assert row is not None
        assert row.pmid == "77"
        assert row.doi == "10.1000/corpus.1"
        kept = session.scalar(select(CorpusPaper).where(CorpusPaper.pmcid == "PMC3"))
        assert kept is not None
        assert kept.xml_key is None
        assert kept.manifest_key is not None
        assert kept.redistributable is False
        assert storage.get_bytes(kept.manifest_key)
        xml_files = list((tmp_path / "corpus").rglob("*.xml"))
        assert xml_files == []


def test_checkpoint_resumes_after_a_crash(tmp_path):
    settings = _settings(tmp_path)
    engine = make_engine(settings.database_url)
    init_db(engine)
    storage = LocalStorage(tmp_path / "corpus")
    factory = make_session_factory(engine)
    drafts = [_draft(i) for i in range(6)]
    with factory() as session:
        with pytest.raises(RuntimeError, match="stopped"):
            run_source(
                session,
                storage,
                MemorySource(drafts, fail_after=1),
                settings=settings,
                mode="backfill",
                limit=100,
                require_checkable=True,
                enrich=None,
            )
        checkpoint = load_checkpoint(session, "memory", "backfill")
        assert checkpoint.cursor == "2"
        assert checkpoint.stored == 2
        result = run_source(
            session,
            storage,
            MemorySource(drafts),
            settings=settings,
            mode="backfill",
            limit=100,
            require_checkable=True,
            enrich=None,
        )
        session.commit()
        assert result["stored"] == 4
        assert result["cumulative"] == 6
        assert session.scalar(select(func.count()).select_from(CorpusPaper)) == 6
        again = accept_draft(session, storage, drafts[0], settings=settings, require_checkable=True)
        assert again == "duplicate"


def test_sample_statement_does_not_order_by_random():
    statement = sample_statement(
        fields=["biology"],
        eras=["newer", "unknown"],
        band="rich",
        probe=100,
        wrap=False,
    )
    sql = str(statement.compile(dialect=postgresql.dialect())).lower()
    assert "random()" not in sql
    assert "sample_key" in sql
    assert "order by" in sql


def test_sample_indexed_row(tmp_path):
    settings = _settings(tmp_path)
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    now = datetime.now(timezone.utc)
    with factory() as session:
        session.add(
            CorpusPaper(
                id="1",
                doi="10.1000/only",
                title="Only",
                year=2020,
                field="biology",
                redistributable=True,
                source="europepmc",
                source_url="https://doi.org/10.1000/only",
                has_tables=True,
                has_supplementary=False,
                has_statistics=True,
                n_refs=2,
                checkable=True,
                rich=True,
                priority=8,
                status="indexed",
                sample_key=50,
                era="newer",
                retracted=False,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        found = sample_indexed(session, fields=["biology"], eras=["newer", "unknown"])
        assert found is not None
        assert found.doi == "10.1000/only"
        missed = sample_indexed(session, fields=["physics"], eras=["newer", "unknown"])
        assert missed is None


def test_openalex_retraction_and_crossref_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        if host == "api.openalex.org":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W1",
                            "doi": "https://doi.org/10.1000/known",
                            "is_retracted": True,
                            "publication_year": 2018,
                            "ids": {"pmcid": "PMC55", "pmid": "https://pubmed.ncbi.nlm.nih.gov/55"},
                            "topics": [{"display_name": "Molecular biology", "field": {"display_name": "Biology"}}],
                        }
                    ]
                },
            )
        if host == "api.crossref.org":
            return httpx.Response(
                200,
                json={"message": {"DOI": "10.1000/missing", "title": ["Retracted: something"], "update-to": [{"type": "retraction"}]}},
            )
        return httpx.Response(404)

    http = PoliteClient("agents@publicpapers.io", client=httpx.Client(transport=httpx.MockTransport(handler)), pace=False)
    known = _draft(1, doi="10.1000/known", pmcid=None, pmid=None, field="other")
    missing = _draft(2, doi="10.1000/missing", field="other")
    enrich_drafts(http, [known, missing], contact="agents@publicpapers.io")
    assert known.retracted is True
    assert known.pmcid == "PMC55"
    assert known.pmid == "55"
    assert known.field == "biology"
    assert known.openalex_id == "https://openalex.org/W1"
    assert missing.retracted is True


def test_assignment_parses_corpus_on_first_open(client):
    settings = client.app.state.settings
    storage = corpus_storage(settings)
    storage.put_bytes("corpus/xml/PMC4242.xml", ARTICLE, "application/xml")
    now = utcnow()
    session = client.app.state.Session()
    session.add(
        CorpusPaper(
            id="corpus-4242",
            pmcid="PMC4242",
            doi="10.1000/example.assign",
            title="Example study of a treated group",
            year=2020,
            field="biology",
            license="CC BY 4.0",
            license_code="cc-by",
            redistributable=True,
            source="europepmc",
            source_url="https://europepmc.org/articles/PMC4242",
            xml_url="https://www.ebi.ac.uk/europepmc/webservices/rest/PMC4242/fullTextXML",
            xml_key="corpus/xml/PMC4242.xml",
            has_tables=True,
            has_supplementary=True,
            has_statistics=True,
            n_refs=1,
            checkable=True,
            rich=True,
            priority=9,
            status="indexed",
            sample_key=10,
            era="newer",
            retracted=False,
            created_at=now,
            updated_at=now,
        )
    )
    session.commit()
    session.close()
    headers = {
        "Authorization": "Bearer dev:corpus-reader",
        "X-Dev-Github-Created-At": "2018-01-01T00:00:00+00:00",
        "X-Dev-Github-Id": "corpus-reader",
    }
    assert client.get("/api/me", headers=headers).status_code == 200
    session = client.app.state.Session()
    from publicpapers.models import Contributor

    row = session.scalar(select(Contributor).where(Contributor.github_login == "corpus-reader"))
    row.test_total = 3
    row.test_correct = 3
    session.commit()
    session.close()
    assigned = client.post("/api/assignments", headers=headers, json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["item"]["kind"] in {"statistic", "table", "reference"}
    assert "Example study" not in body["item"]["text"]
    session = client.app.state.Session()
    stored = session.get(CorpusPaper, "corpus-4242")
    assert stored.status == "parsed"
    assert stored.paper_id
    items = session.scalars(select(Item).where(Item.paper_id == stored.paper_id)).all()
    assert items
    session.close()


def test_assignment_probe_on_one_million_rows(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("synthetic 1M assignment probe runs on Postgres")
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_sample_field"))
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_sample_any"))
        conn.execute(
            text(
                """
                INSERT INTO corpus_papers (
                  id, title, journal, year, field, license_code, redistributable,
                  source, source_url, has_tables, has_supplementary, has_statistics,
                  n_refs, checkable, rich, priority, status, sample_key, era,
                  retracted, created_at, updated_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  'Paper ' || i,
                  'Journal',
                  1990 + (i % 40),
                  (ARRAY['biology','medicine','chemistry','physics','math','psychology','social_science','other'])[1 + (i % 8)],
                  'cc-by',
                  true,
                  'europepmc',
                  'https://europepmc.org/articles/PMC' || i,
                  (i % 2 = 0),
                  (i % 5 = 0),
                  (i % 3 = 0),
                  (i % 17),
                  (i % 2 = 0 OR i % 5 = 0 OR i % 3 = 0 OR (i % 17) > 0),
                  (i % 2 = 0 OR i % 3 = 0),
                  0,
                  'indexed',
                  mod((i::bigint * 1103515245 + 12345), 2147483647)::integer,
                  CASE WHEN (1990 + (i % 40)) < 2015 THEN 'older' ELSE 'newer' END,
                  false,
                  NOW(),
                  NOW()
                FROM generate_series(1, 1000000) AS s(i)
                """
            )
        )
        for statement in _INDEXES:
            if "corpus_papers" in statement:
                conn.execute(text(statement))
        conn.execute(text("ANALYZE corpus_papers"))
    statement = sample_statement(
        fields=["biology"],
        eras=["newer", "unknown"],
        band="rich",
        probe=100,
        wrap=False,
    )
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    with engine.connect() as conn:
        plan_rows = conn.execute(text("EXPLAIN " + sql)).all()
    plan = "\n".join(row[0] for row in plan_rows)
    assert "Seq Scan on corpus_papers" not in plan, plan
    assert "ix_corpus_sample" in plan, plan
    session = client.app.state.Session()
    try:
        for _ in range(2):
            assert sample_indexed(session, fields=["biology"], eras=["newer", "unknown"]) is not None
        samples = []
        for _ in range(11):
            started = time.perf_counter()
            row = sample_indexed(session, fields=["biology"], eras=["newer", "unknown"])
            samples.append(time.perf_counter() - started)
            assert row is not None
            assert row.field == "biology"
        samples.sort()
        median = samples[len(samples) // 2]
        assert median < 1.0, f"median {median:.3f}s plan:\n{plan}"
    finally:
        session.close()


_ERA_INDEXES = (
    "ix_corpus_sample_older",
    "ix_corpus_sample_newer",
    "ix_corpus_sample_field_older",
    "ix_corpus_sample_field_newer",
    "ix_corpus_sample_era_older",
    "ix_corpus_sample_era_newer",
)


def test_corpus_era_sample_indexes_exist(tmp_path):
    settings = _settings(tmp_path)
    engine = make_engine(settings.database_url)
    init_db(engine)
    with engine.connect() as conn:
        if engine.dialect.name == "postgresql":
            names = {
                row[0]
                for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'corpus_papers'"))
            }
        else:
            names = {
                row[0]
                for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))
            }
    for name in _ERA_INDEXES:
        assert name in names


def _explain_sample(engine, statement) -> str:
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    with engine.connect() as conn:
        return "\n".join(row[0] for row in conn.execute(text("EXPLAIN " + sql)))


def test_recency_sample_probes_use_era_partial_indexes(client):
    """Older and newer draws must not scan the other era's sample_key range."""
    from publicpapers.assignment_filters import parse_assignment_filter

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("era sample plans are a postgres check")
    init_db(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO corpus_papers (
                  id, title, year, field, redistributable, source, source_url,
                  has_tables, has_supplementary, has_statistics, n_refs, checkable,
                  rich, priority, status, sample_key, era, retracted, enrichment_pending,
                  topic_subfield_id, cited_by_count, created_at, updated_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  'Paper ' || i,
                  CASE WHEN i % 25 = 0 THEN 2004 WHEN i % 40 = 0 THEN NULL ELSE 2020 END,
                  (ARRAY['biology','medicine','chemistry','physics','math'])[1 + (i % 5)],
                  false,
                  'europepmc',
                  'https://example.test/' || i,
                  (i % 2 = 0),
                  (i % 7 = 0),
                  (i % 3 = 0),
                  (i % 11),
                  (i % 13 <> 0),
                  (i % 2 = 0 OR i % 3 = 0),
                  0,
                  'indexed',
                  mod((i::bigint * 1103515245 + 12345), 2147483647)::integer,
                  CASE WHEN i % 25 = 0 THEN 'older' WHEN i % 40 = 0 THEN 'unknown' ELSE 'newer' END,
                  false,
                  false,
                  CASE WHEN i % 6 = 0 THEN '2730' ELSE '2705' END,
                  (i % 250),
                  NOW(),
                  NOW()
                FROM generate_series(1, 80000) AS s(i)
                """
            )
        )
        conn.execute(text("ANALYZE corpus_papers"))

    probes = []
    era_indexes = {
        "older": (
            "ix_corpus_sample_older",
            "ix_corpus_sample_field_older",
            "ix_corpus_sample_era_older",
        ),
        "newer": (
            "ix_corpus_sample_newer",
            "ix_corpus_sample_field_newer",
            "ix_corpus_sample_era_newer",
        ),
    }
    for eras, tag in ((["older", "unknown"], "older"), (["newer", "unknown"], "newer")):
        for band in ("rich", "checkable", "other"):
            for wrap in (False, True):
                probes.append(
                    (
                        f"{tag} {band} wrap={wrap}",
                        sample_statement(
                            fields=None,
                            eras=eras,
                            band=band,
                            probe=100,
                            wrap=wrap,
                        ),
                        tag,
                    )
                )
        probes.append(
            (
                f"{tag} rich biology",
                sample_statement(
                    fields=["biology"],
                    eras=eras,
                    band="rich",
                    probe=100,
                    wrap=False,
                ),
                tag,
            )
        )
        probes.append(
            (
                f"{tag} rich oncology cited",
                sample_statement(
                    fields=None,
                    eras=eras,
                    band="rich",
                    probe=100,
                    wrap=False,
                    assignment_filter=parse_assignment_filter("oncology", "highly_cited"),
                ),
                tag,
            )
        )

    for label, statement, tag in probes:
        plan = _explain_sample(engine, statement)
        assert "Seq Scan on corpus_papers" not in plan, f"{label}\n{plan}"
        assert any(name in plan for name in era_indexes[tag]), f"{label}\n{plan}"
        assert "Sort" not in plan, f"{label}\n{plan}"
        # Era belongs in the partial-index predicate, not a residual filter
        # that walks the other recency's rows.
        assert "Filter: ((era)" not in plan, f"{label}\n{plan}"

    session = client.app.state.Session()
    try:
        started = time.perf_counter()
        older = sample_indexed(session, fields=None, eras=["older", "unknown"])
        older_s = time.perf_counter() - started
        started = time.perf_counter()
        newer = sample_indexed(session, fields=None, eras=["newer", "unknown"])
        newer_s = time.perf_counter() - started
        assert older is not None and older.era in {"older", "unknown"}
        assert newer is not None and newer.era in {"newer", "unknown"}
        assert older_s < 1.0, older_s
        assert newer_s < 1.0, newer_s
    finally:
        session.close()

    # A rich probe with no matching older row used to walk every rich newer
    # paper. The partial index finishes that miss without a table scan.
    with engine.begin() as conn:
        conn.execute(text("UPDATE corpus_papers SET rich = false WHERE era IN ('older', 'unknown')"))
        conn.execute(text("ANALYZE corpus_papers"))
    miss = sample_statement(
        fields=None,
        eras=["older", "unknown"],
        band="rich",
        probe=1,
        wrap=False,
    )
    miss_sql = str(miss.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    with engine.connect() as conn:
        miss_plan = "\n".join(row[0] for row in conn.execute(text("EXPLAIN ANALYZE " + miss_sql)))
    assert "Seq Scan on corpus_papers" not in miss_plan, miss_plan
    assert "ix_corpus_sample_older" in miss_plan, miss_plan
    session = client.app.state.Session()
    try:
        started = time.perf_counter()
        row = session.scalars(miss).first()
        elapsed = time.perf_counter() - started
        assert row is None
        assert elapsed < 1.0, f"empty older rich probe took {elapsed:.3f}s\n{miss_plan}"
    finally:
        session.close()


class _Blob:
    def __init__(self, xml: bytes):
        self.xml = xml


def test_nontrivial_archive_without_articles_is_not_done():
    assert archive_may_finish(0, 100) is True
    assert archive_may_finish(0, 64 * 1024) is False
    assert archive_may_finish(2, 64 * 1024) is True
    body = b"<articles><not-an-article>" + os.urandom(80_000) + b"</not-an-article></articles>"
    compressed = gzip.compress(body)
    assert len(compressed) >= 64 * 1024
    source = EuropePmcBackfill(http=None, batch_size=25, require_checkable=True)
    produced = []
    with pytest.raises(ArchiveParseMiss, match="PMC13790001"):
        produced.extend(source._walk("PMC13790001_PMC13800000.xml.gz", io.BytesIO(compressed), 0, None))
    assert produced == []


def test_articles_gzip_is_finished():
    xml = (
        b"<articles>"
        b"<article><front><article-title>Alpha paper</article-title></front></article>"
        b"<article><front><article-title>Beta paper</article-title></front></article>"
        b"</articles>"
    )
    source = EuropePmcBackfill(http=None, batch_size=25, require_checkable=True)
    steps = list(source._walk("PMC1_PMC2.xml.gz", io.BytesIO(gzip.compress(xml)), 0, None))
    assert steps[-1][0] == "PMC1_PMC2.xml.gz#done"


def test_clear_checkpoint_drops_the_cursor_only(tmp_path):
    settings = _settings(tmp_path)
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        save_checkpoint(
            session,
            "europepmc",
            "backfill",
            cursor="PMC13790001_PMC13800000.xml.gz#done",
            seen=647,
            stored=0,
        )
        session.commit()
        assert clear_checkpoint(session, "europepmc", "backfill") is True
        session.commit()
        row = load_checkpoint(session, "europepmc", "backfill")
        assert row.cursor == ""
        assert row.seen == 0
        assert row.stored == 0
        assert clear_checkpoint(session, "plos", "backfill") is False


def test_reset_checkpoint_command(tmp_path, monkeypatch):
    database = tmp_path / "corpus.db"
    monkeypatch.setenv("PUBLICPAPERS_DATABASE_URL", f"sqlite+pysqlite:///{database}")
    monkeypatch.setenv("PUBLICPAPERS_DEV_AUTH", "0")
    from publicpapers.config import get_settings
    from publicpapers.jobs.corpus import main

    get_settings.cache_clear()
    try:
        engine = make_engine(f"sqlite+pysqlite:///{database}")
        init_db(engine)
        factory = make_session_factory(engine)
        with factory() as session:
            save_checkpoint(
                session,
                "europepmc",
                "backfill",
                cursor="PMC1_PMC2.xml.gz#done",
                seen=5,
                stored=0,
            )
            session.commit()
        assert main(["reset-checkpoint", "--source", "europepmc", "--mode", "backfill"]) == 0
        with factory() as session:
            row = load_checkpoint(session, "europepmc", "backfill")
            assert row.cursor == ""
            assert row.seen == 0
    finally:
        get_settings.cache_clear()


def test_archive_checkpoint_moves_inside_the_file():
    blobs = [b"<article/>"] * 5
    steps = list(
        iter_limited_batches(
            iter(blobs),
            start_index=2,
            batch_size=2,
            build=lambda xml: _Blob(xml),
        )
    )
    assert [seen for seen, _batch in steps] == [4, 5]
    assert sum(len(batch) for _seen, batch in steps) == 3
    resumed = list(
        iter_limited_batches(
            iter(blobs),
            start_index=4,
            batch_size=2,
            build=lambda xml: _Blob(xml),
        )
    )
    assert sum(len(batch) for _seen, batch in resumed) == 1
    assert resumed[-1][0] == 5


def test_large_archive_streams_under_a_memory_bound(tmp_path):
    """A multi-megabyte Europe PMC-style gzip must not be resident all at once."""
    path = tmp_path / "PMC9000000_PMC9000030.xml.gz"
    pad = 400_000
    count = 30
    with gzip.open(path, "wb") as handle:
        handle.write(b"<pmc-articleset>")
        for index in range(count):
            handle.write(b"<article><front><article-title>T%d</article-title></front><body><p>" % index)
            handle.write(b"A" * pad)
            handle.write(b"</p></body></article>")
        handle.write(b"</pmc-articleset>")
    uncompressed = count * pad
    assert uncompressed > 10_000_000

    def chunks():
        with path.open("rb") as raw:
            while True:
                block = raw.read(8 * 1024)
                if not block:
                    break
                yield block

    tracemalloc.start()
    seen = 0
    try:
        for xml in iter_archive_members(_ChunkReader(chunks()), path.name):
            seen += 1
            assert len(xml) < pad + 2_000
            del xml
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert seen == count
    # One article plus the parser, not the 12 MB of article text.
    assert peak < 8_000_000, peak


def test_tar_gz_streams_one_xml_member():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in (
            ("a.xml", b"<article><front><article-title>A</article-title></front></article>"),
            ("skip.pdf", b"%PDF" + b"x" * 50_000),
            ("c.nxml", b"<article><front><article-title>C</article-title></front></article>"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    members = list(iter_archive_members(buffer, "oa_package.tar.gz"))
    assert len(members) == 2
    assert b">A<" in members[0]
    assert b">C<" in members[1]
