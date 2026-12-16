"""Clinical medicine stays medicine. The bad parent-id moves do not."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from publicpapers.fields import clinical_medicine_text, reclassify_field
from publicpapers.jobs.papers import _parse_since, _primary_destination, revert_reclassify
from publicpapers.models import CorpusPaper, MetadataChange
from publicpapers.service import new_id, utcnow


def _row(**kwargs):
    base = dict(
        topics_json=None,
        field_override=None,
        field_source=None,
        topic_field_id=None,
        topic_subfield_id=None,
        topic_field="",
        topic_subfield="",
        subject="",
        title="",
        abstract_text="",
        field="medicine",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_clinical_and_veterinary_medicine_are_not_rewritten():
    """Fixture counts for the pairs the live run moved.

    A biochemistry or cell parent does not override a clinical title.
    Veterinary field id 34 is medicine. A non-clinical cell-culture row can
    still move medicine to biology.
    """
    cases = [
        ("breast cancer response", "13", "medicine", None),
        ("sterile lymphadenitis in a cat", "13", "medicine", None),
        ("serum creatinine in dogs", "34", "medicine", None),
        ("yeast cell culture assay", "13", "medicine", "biology"),
        ("classroom achievement and schools", "27", "social_science", "medicine"),
        ("breast cancer cohort in hospital", "27", "social_science", "medicine"),
        ("breast cancer cohort in hospital", "33", "medicine", None),
        ("polymer synthesis", "16", "medicine", "chemistry"),
        ("breast cancer drug serum", "16", "medicine", None),
        ("plant hydraulics of leaves", "22", "other", None),
        ("crop physiology and food security", "11", "other", "biology"),
    ]
    counts: dict[tuple[str, str], int] = {}
    for title, field_id, stored, expected in cases:
        row = _row(title=title, field=stored, topic_field_id=field_id)
        got = _primary_destination(row, None, title, "biology")
        assert got == expected, (title, got)
        if expected and expected != stored:
            counts[(stored, expected)] = counts.get((stored, expected), 0) + 1
    assert counts[("medicine", "biology")] == 1
    assert counts[("social_science", "medicine")] == 2
    assert counts[("medicine", "chemistry")] == 1
    assert counts[("other", "biology")] == 1
    assert ("medicine", "engineering") not in counts
    assert ("other", "engineering") not in counts
    dental = reclassify_field(
        "math",
        title="A dental registry trial of serum creatinine",
    )
    assert dental == "medicine"
    assert clinical_medicine_text("plant hydraulics of leaves") is False


def test_revert_since_is_idempotent_and_dry_run_prints_counts(client, capsys):
    now = utcnow()
    session = client.app.state.Session()
    try:
        corpus = CorpusPaper(
            id=new_id(),
            doi="10.9/revert-med",
            title="Breast cancer response",
            field="biology",
            source_url="https://doi.org/10.9/revert-med",
            created_at=now,
            updated_at=now,
        )
        session.add(corpus)
        session.flush()
        session.add(
            MetadataChange(
                id=new_id(),
                paper_id=None,
                corpus_id=corpus.id,
                suggestion_id=None,
                kind="wrong_field",
                old_value="medicine",
                new_value="biology",
                suggester_login=None,
                confirmer_count=0,
                suggested_at=now - timedelta(hours=1),
                applied_at=now - timedelta(minutes=5),
                source="reclassify",
            )
        )
        session.commit()
        corpus_id = corpus.id
    finally:
        session.close()
    since = datetime.now(timezone.utc) - timedelta(hours=2)
    session = client.app.state.Session()
    try:
        assert revert_reclassify(
            since=since,
            from_field="medicine",
            to_field="biology",
            dry_run=True,
            session=session,
        ) == 0
        dry = capsys.readouterr().out
        assert "dry_run=True" in dry
        assert "revert=1" in dry
        assert session.get(CorpusPaper, corpus_id).field == "biology"
        assert revert_reclassify(
            since=since,
            from_field="medicine",
            to_field="biology",
            dry_run=False,
            session=session,
        ) == 0
        session.commit()
        assert session.get(CorpusPaper, corpus_id).field == "medicine"
        assert revert_reclassify(
            since=since,
            from_field="medicine",
            to_field="biology",
            dry_run=True,
            session=session,
        ) == 0
        again = capsys.readouterr().out
        assert "already=1" in again
        assert "revert=0" in again
    finally:
        session.close()
    assert _parse_since("2026-12-16T16:20:00Z").tzinfo is not None
