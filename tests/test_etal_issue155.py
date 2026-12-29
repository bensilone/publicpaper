"""Issue 155: empty JATS <etal/> tags dropped 'et al.', so correct citations
were stored as reference metadata mismatches.
"""

from datetime import timedelta

from publicpapers.checks.references import (
    citation_has_et_al,
    reference_result,
    work_from_crossref,
)
from publicpapers.etal_restore import restore_dropped_etal, restore_dropped_etal_batched
from publicpapers.intake.jats import parse_jats
from publicpapers.intake.pipeline import ingest_xml
from publicpapers.labels import CONSISTENT, REFERENCE_METADATA_MISMATCH
from publicpapers.models import Item, Lease, Paper, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import make_user

# Real citing paper PMC11765033, reference 40, DOI 10.7150/thno.47408.
# Crossref lists 24 authors. The printed citation names the first 10, then <etal/>.
_THNO_AUTHORS = [
    "Chen M.L.",
    "Hong C.G.",
    "Yue T.",
    "Li H.M.",
    "Duan R.",
    "Hu W.B.",
    "Cao J.",
    "Wang Z.X.",
    "Chen C.Y.",
    "Hu X.K.",
]
_THNO_RECORD = [
    "Meng-Lu Chen",
    "Chun-Gu Hong",
    "Tao Yue",
    "Hong-Ming Li",
    "Ran Duan",
    "Wen-Bao Hu",
    "Jia Cao",
    "Zhen-Xing Wang",
    "Chun-Yuan Chen",
    "Xiong-Ke Hu",
    "Ben Wu",
    "Hao-Ming Liu",
    "Yi-Juan Tan",
    "Jiang-Hua Liu",
    "Zhong-Wei Luo",
    "Yan Zhang",
    "Shan-Shan Rao",
    "Ming-Jie Luo",
    "Hao Yin",
    "Yi-Yi Wang",
    "Kun Xia",
    "Si-Yuan Tang",
    "Hui Xie",
    "Zheng-Zhao Liu",
]
_THNO_TITLE = (
    "Inhibition of miR-331-3p and miR-9-5p ameliorates Alzheimer's disease by enhancing autophagy"
)
_THNO_CROSSREF = {
    "DOI": "10.7150/thno.47408",
    "title": [_THNO_TITLE],
    "author": [
        {"given": name.rsplit(" ", 1)[0], "family": name.rsplit(" ", 1)[1]}
        for name in _THNO_RECORD
    ],
    "issued": {"date-parts": [[2021]]},
}

_ETAL_XML = b"""<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.3390/ijms26020520</article-id>
      <article-id pub-id-type="pmcid">PMC11765033</article-id>
      <title-group><article-title>HERV-W Env Induces Neuron Pyroptosis</article-title></title-group>
      <contrib-group>
        <contrib contrib-type="author">
          <name><surname>Jia</surname><given-names>Chen</given-names></name>
        </contrib>
      </contrib-group>
      <pub-date pub-type="epub"><year>2025</year></pub-date>
      <license license-type="open-access">
        <license-p>This is an open access article under CC-BY.</license-p>
      </license>
    </article-meta>
  </front>
  <back>
    <ref-list>
      <ref id="B40">
        <element-citation publication-type="journal">
          <person-group person-group-type="author">
            <name><surname>Chen</surname><given-names>M.L.</given-names></name>
            <name><surname>Hong</surname><given-names>C.G.</given-names></name>
            <name><surname>Yue</surname><given-names>T.</given-names></name>
            <name><surname>Li</surname><given-names>H.M.</given-names></name>
            <name><surname>Duan</surname><given-names>R.</given-names></name>
            <name><surname>Hu</surname><given-names>W.B.</given-names></name>
            <name><surname>Cao</surname><given-names>J.</given-names></name>
            <name><surname>Wang</surname><given-names>Z.X.</given-names></name>
            <name><surname>Chen</surname><given-names>C.Y.</given-names></name>
            <name><surname>Hu</surname><given-names>X.K.</given-names></name>
            <etal/>
          </person-group>
          <article-title>Inhibition of miR-331-3p and miR-9-5p ameliorates Alzheimer's disease by enhancing autophagy</article-title>
          <source>Theranostics</source>
          <year>2021</year>
          <pub-id pub-id-type="doi">10.7150/thno.47408</pub-id>
        </element-citation>
      </ref>
      <ref id="B41">
        <mixed-citation>Doe J, Roe A, et al. Sleep and serotonin in healthy adults. 2014.</mixed-citation>
      </ref>
    </ref-list>
  </back>
</article>
"""


def _thno_work():
    return work_from_crossref(_THNO_CROSSREF)


def _thno_extraction(**kwargs):
    base = {
        "check": "reference",
        "title": _THNO_TITLE,
        "authors": list(_THNO_AUTHORS),
        "year": 2021,
        "doi": "10.7150/thno.47408",
    }
    base.update(kwargs)
    return base


def test_empty_etal_tag_is_kept_as_text():
    paper = parse_jats(_ETAL_XML)
    refs = [item.text for item in paper.items if item.kind == "reference"]
    cited = next(text for text in refs if "10.7150/thno.47408" in text)
    assert "et al." in cited
    assert cited.count("et al.") == 1
    mixed = next(text for text in refs if "Sleep and serotonin" in text)
    assert "et al." in mixed
    assert mixed.count("et al.") == 1


def test_etal_with_printed_text_is_not_doubled():
    xml = _ETAL_XML.replace(b"<etal/>", b"<etal>et al.</etal>")
    paper = parse_jats(xml)
    cited = next(item.text for item in paper.items if "10.7150/thno.47408" in item.text)
    assert cited.count("et al.") == 1


def test_issue_155_example_is_consistent_once_etal_is_kept():
    paper = parse_jats(_ETAL_XML)
    cited = next(item.text for item in paper.items if "10.7150/thno.47408" in item.text)
    work = _thno_work()
    assert len(work.authors) == 24
    dropped = cited.replace(" et al.", "").replace("et al.", "")
    label, evidence = reference_result(
        _thno_extraction(),
        work,
        quote=dropped,
        citation=dropped,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_printed_matched"] == "10/10"
    assert evidence["title_similarity"] == 1.0
    assert evidence["year_matches"] is True
    assert evidence["authors_match"] is False
    assert evidence["authors_jaccard"] == 0.4167
    label, evidence = reference_result(
        _thno_extraction(),
        work,
        quote=cited,
        citation=cited,
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    assert evidence["authors_printed_matched"] == "10/10"
    assert evidence["authors_jaccard"] == 1.0


def test_et_al_variants_are_detected():
    variants = (
        "Chen M.L. et al.",
        "Chen M.L. et al",
        "Chen M.L. et. al.",
        "Chen M.L. et.al.",
        "Chen M.L. and others",
        "Chen M.L. and colleagues",
        "Chen M.L. et\u00a0al.",
        "Chen M.L. et\nal.",
        "Chen M.L. ET AL.",
    )
    for text in variants:
        assert citation_has_et_al(text), text
        label, evidence = reference_result(
            _thno_extraction(authors=["Chen M.L."]),
            _thno_work(),
            quote=text + " " + _THNO_TITLE + " 2021",
            citation=text + " " + _THNO_TITLE + " 2021",
        )
        assert label == CONSISTENT, text
        assert evidence["authors_match"] is True


def test_et_al_requires_the_first_authors_in_order():
    work = _thno_work()
    citation = "Chen M.L. et al. " + _THNO_TITLE + " 2021"
    label, _ = reference_result(
        _thno_extraction(authors=["Chen M.L.", "Hong C.G."]),
        work,
        citation=citation,
        quote=citation,
    )
    assert label == CONSISTENT
    # Same two names, reversed, are not the first authors in order.
    label, evidence = reference_result(
        _thno_extraction(authors=["Hong C.G.", "Chen M.L."]),
        work,
        citation=citation,
        quote="Hong C.G. Chen M.L. et al. " + _THNO_TITLE + " 2021",
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_match"] is False


def test_genuine_mismatches_stay_inconsistent():
    work = _thno_work()
    cited = "Chen M.L. Hong C.G. et al. " + _THNO_TITLE + " Theranostics 2021"
    # Wrong first author.
    label, evidence = reference_result(
        _thno_extraction(authors=["Hong C.G.", "Chen M.L."]),
        work,
        citation=cited,
        quote=cited,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_match"] is False
    # A printed name that is not on the record.
    label, evidence = reference_result(
        _thno_extraction(authors=["Chen M.L.", "Smith Z."]),
        work,
        citation="Chen M.L. Smith Z. et al. " + _THNO_TITLE + " 2021",
        quote="Chen M.L. Smith Z. et al. " + _THNO_TITLE + " 2021",
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_printed_matched"] == "1/2"
    # Wrong year.
    label, evidence = reference_result(
        _thno_extraction(year=2019),
        work,
        citation=cited,
        quote=cited,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["year_matches"] is False
    # Wrong title, and no DOI to carry a translated title.
    label, evidence = reference_result(
        _thno_extraction(title="A different paper about sleep", doi=None),
        work,
        citation=cited,
        quote=cited,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["title_matches"] is False
    # Shortened list with no et al. marker is still not the whole record.
    bare = " ".join(_THNO_AUTHORS) + " " + _THNO_TITLE + " 2021"
    label, evidence = reference_result(
        _thno_extraction(),
        work,
        citation=bare,
        quote=bare,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_printed_matched"] == "10/10"
    assert evidence["authors_jaccard"] == 0.4167


def _store_mismatch(session, item_id: str, contributor_id: str, quote: str) -> str:
    now = utcnow()
    lease = Lease(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item_id,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
        submitted_at=now,
    )
    session.add(lease)
    session.flush()
    row = Submission(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item_id,
        lease_id=lease.id,
        model="test",
        quote=quote,
        extraction=_thno_extraction(),
        bot_label="reference_metadata_mismatch",
        server_label=REFERENCE_METADATA_MISMATCH,
        server_evidence={
            "check": "reference",
            "resolved": True,
            "doi": "10.7150/thno.47408",
            "retracted": False,
            "record_title": _THNO_TITLE,
            "printed_year": 2021,
            "cited_work_year": 2021,
            "record_year": 2021,
            "record_authors": list(_THNO_RECORD),
            "source": "crossref",
            "title_similarity": 1.0,
            "authors_jaccard": 0.4167,
            "authors_printed_matched": "10/10",
            "year_matches": True,
            "title_matches": True,
            "authors_match": False,
            "doi_matches": True,
        },
        fingerprint="etal-mismatch",
        in_confirmed_result=False,
        created_at=now,
    )
    session.add(row)
    session.commit()
    return row.id


def test_restore_etal_dry_run_then_corrects_stored_mismatch(client):
    make_user(client, "etal-bot")
    storage = client.app.state.storage
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Contributor

        paper = ingest_xml(session, storage, pmcid="PMC11765033", xml=_ETAL_XML)
        session.commit()
        item = session.scalar(
            select(Item).where(
                Item.paper_id == paper.id,
                Item.kind == "reference",
                Item.text.contains("10.7150/thno.47408"),
            )
        )
        assert item is not None
        assert "et al." in item.text
        dropped = item.text.replace(" et al.", "").replace("et al. ", "").replace("et al.", "")
        item.text = dropped
        session.commit()
        person = session.scalar(select(Contributor).where(Contributor.github_login == "etal-bot"))
        submission_id = _store_mismatch(session, item.id, person.id, dropped)
        settings = client.app.state.settings
        preview = restore_dropped_etal(session, storage, settings, dry_run=True)
        session.rollback()
        assert preview["dry_run"] is True
        assert preview["items_updated"] == 1
        assert preview["submissions_corrected"] == 1
        stored_item = session.get(Item, item.id)
        stored_row = session.get(Submission, submission_id)
        assert "et al." not in stored_item.text
        assert stored_row.server_label == REFERENCE_METADATA_MISMATCH
        result = restore_dropped_etal_batched(session, storage, settings, batch_size=1, sleep_seconds=0)
        session.commit()
        assert result["items_updated"] == 1
        assert result["submissions_corrected"] == 1
        stored_item = session.get(Item, item.id)
        stored_row = session.get(Submission, submission_id)
        assert "et al." in stored_item.text
        assert stored_row.server_label == CONSISTENT
        assert stored_row.server_evidence["authors_match"] is True
        again = restore_dropped_etal_batched(session, storage, settings, batch_size=1, sleep_seconds=0)
        session.commit()
        assert again["items_updated"] == 0
        assert again["submissions_corrected"] == 0
    finally:
        session.close()


def test_restore_etal_leaves_a_real_author_mismatch(client):
    make_user(client, "etal-real")
    storage = client.app.state.storage
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Contributor

        paper = ingest_xml(session, storage, pmcid="PMC11765033", xml=_ETAL_XML)
        session.commit()
        item = session.scalar(
            select(Item).where(
                Item.paper_id == paper.id,
                Item.kind == "reference",
                Item.text.contains("10.7150/thno.47408"),
            )
        )
        person = session.scalar(select(Contributor).where(Contributor.github_login == "etal-real"))
        now = utcnow()
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=item.id,
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            submitted_at=now,
        )
        session.add(lease)
        session.flush()
        row = Submission(
            id=new_id(),
            contributor_id=person.id,
            item_id=item.id,
            lease_id=lease.id,
            model="test",
            quote=item.text,
            extraction=_thno_extraction(authors=["Hong C.G.", "Chen M.L."]),
            bot_label="reference_metadata_mismatch",
            server_label=REFERENCE_METADATA_MISMATCH,
            server_evidence={
                "check": "reference",
                "resolved": True,
                "doi": "10.7150/thno.47408",
                "record_title": _THNO_TITLE,
                "record_year": 2021,
                "record_authors": list(_THNO_RECORD),
                "title_matches": True,
                "year_matches": True,
                "doi_matches": True,
                "authors_match": False,
                "authors_printed_matched": "1/2",
                "authors_jaccard": 0.5,
            },
            fingerprint="etal-real-mismatch",
            created_at=now,
        )
        session.add(row)
        session.commit()
        result = restore_dropped_etal_batched(
            session, storage, client.app.state.settings, batch_size=1, sleep_seconds=0
        )
        session.commit()
        assert result["submissions_corrected"] == 0
        assert session.get(Submission, row.id).server_label == REFERENCE_METADATA_MISMATCH
    finally:
        session.close()


def test_historical_quote_still_grounds_after_etal_is_restored():
    from publicpapers.grounding import quote_in_item

    old = "Chen M.L. Hong C.G. Inhibition of autophagy 2021"
    new = "Chen M.L. Hong C.G. et al. Inhibition of autophagy 2021"
    assert quote_in_item(old, new)
    assert quote_in_item(new, new)
    assert not quote_in_item("Smith Z. Hong C.G. Inhibition of autophagy 2021", new)


def _prepare_dropped(client, login: str, pmcid: str):
    """Store one citing paper whose reference lost 'et al.', plus a mismatch row."""
    from sqlalchemy import select

    from publicpapers.models import Contributor

    make_user(client, login)
    storage = client.app.state.storage
    session = client.app.state.Session()
    xml = _ETAL_XML.replace(b"PMC11765033", pmcid.encode()).replace(
        b"10.3390/ijms26020520", f"10.3390/test.{pmcid[3:]}".encode()
    )
    paper = ingest_xml(session, storage, pmcid=pmcid, xml=xml)
    session.commit()
    item = session.scalar(
        select(Item).where(
            Item.paper_id == paper.id,
            Item.kind == "reference",
            Item.text.contains("10.7150/thno.47408"),
        )
    )
    dropped = item.text.replace(" et al.", "").replace("et al. ", "").replace("et al.", "")
    item.text = dropped
    session.commit()
    person = session.scalar(select(Contributor).where(Contributor.github_login == login))
    submission_id = _store_mismatch(session, item.id, person.id, dropped)
    return session, paper.id, item.id, submission_id


def test_batched_apply_matches_dry_run_and_is_idempotent(client):
    from sqlalchemy import select

    prepared = [
        _prepare_dropped(client, f"etal-batch-{n}", f"PMC9000000{n}") for n in range(3)
    ]
    session = prepared[0][0]
    storage = client.app.state.storage
    settings = client.app.state.settings
    try:
        preview = restore_dropped_etal(session, storage, settings, dry_run=True)
        session.rollback()
        assert preview["submissions_corrected"] == 3
        seen = []
        result = restore_dropped_etal_batched(
            session,
            storage,
            settings,
            batch_size=1,
            sleep_seconds=0,
            progress=lambda batches, done, total, counts: seen.append((batches, done, total)),
        )
        assert result["items_updated"] == preview["items_updated"]
        assert result["submissions_corrected"] == preview["submissions_corrected"]
        assert result["batches"] >= 3
        assert len(seen) == result["batches"]
        for _session, _paper_id, item_id, submission_id in prepared:
            session.expire_all()
            assert "et al." in session.get(Item, item_id).text
            assert session.get(Submission, submission_id).server_label == CONSISTENT
        again = restore_dropped_etal_batched(
            session, storage, settings, batch_size=2, sleep_seconds=0
        )
        assert again["items_updated"] == 0
        assert again["submissions_corrected"] == 0
        assert again["items_recomputed"] == 0
        after = restore_dropped_etal(session, storage, settings, dry_run=True)
        session.rollback()
        assert after["items_updated"] == 0
        assert after["submissions_corrected"] == 0
        assert session.scalar(select(Paper.id).limit(1)) is not None
    finally:
        session.close()


def test_batched_apply_resumes_after_an_interrupted_batch(client, monkeypatch):
    import publicpapers.etal_restore as module

    prepared = [
        _prepare_dropped(client, f"etal-resume-{n}", f"PMC9100000{n}") for n in range(3)
    ]
    session = prepared[0][0]
    storage = client.app.state.storage
    settings = client.app.state.settings
    original = module._apply_batch
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        original(*args, **kwargs)
        if calls["n"] == 2:
            raise KeyboardInterrupt

    try:
        monkeypatch.setattr(module, "_apply_batch", flaky)
        try:
            restore_dropped_etal_batched(
                session, storage, settings, batch_size=1, sleep_seconds=0
            )
        except KeyboardInterrupt:
            session.rollback()
        monkeypatch.setattr(module, "_apply_batch", original)
        session.expire_all()
        labels = [session.get(Submission, sid).server_label for _s, _p, _i, sid in prepared]
        assert labels.count(CONSISTENT) == 1
        rest = restore_dropped_etal_batched(
            session, storage, settings, batch_size=1, sleep_seconds=0
        )
        assert rest["submissions_corrected"] == 2
        session.expire_all()
        for _session, _paper_id, item_id, submission_id in prepared:
            assert "et al." in session.get(Item, item_id).text
            assert session.get(Submission, submission_id).server_label == CONSISTENT
        final = restore_dropped_etal(session, storage, settings, dry_run=True)
        session.rollback()
        assert final["submissions_corrected"] == 0
        assert final["items_updated"] == 0
    finally:
        session.close()
