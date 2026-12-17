"""Corpus XML reads, and passages that must not be our own instructions."""

import logging

from publicpapers.checks.code_links import claim_is_usable, unit_instructions
from publicpapers.config import Settings
from publicpapers.corpus.materialize import corpus_bucket_name, corpus_storage
from publicpapers.discovery import (
    _stored_corpus_xml,
    passage_is_acceptable,
    question_item_text,
    retire_reference_question_items,
    select_question_passage,
)
from publicpapers.models import Item, Paper
from publicpapers.service import new_id
from publicpapers.textrepair import repair_text
from tests.test_api import add_paper, auth, make_user


def test_corpus_bucket_defaults_when_the_env_var_is_unset(monkeypatch):
    captured = {}

    def fake_build(backend, directory, bucket):
        captured["backend"] = backend
        captured["bucket"] = bucket
        return object()

    monkeypatch.setattr("publicpapers.corpus.materialize.build_storage", fake_build)
    settings = Settings(storage_backend="gcs", gcs_bucket="papers-bucket", corpus_bucket="")
    assert corpus_bucket_name(settings) == "publicpapers-517500-corpus"
    corpus_storage(settings)
    assert captured["bucket"] == "publicpapers-517500-corpus"
    explicit = Settings(storage_backend="gcs", corpus_bucket="other-corpus", gcs_bucket="papers-bucket")
    assert corpus_bucket_name(explicit) == "other-corpus"


def test_xml_read_failure_warns_with_the_error_type(monkeypatch, caplog):
    class Missing:
        xml_key = "corpus/xml/missing.xml"

    class Boom:
        def get_bytes(self, key):
            raise FileNotFoundError(key)

    monkeypatch.setattr(
        "publicpapers.corpus.materialize.corpus_storage",
        lambda settings: Boom(),
    )
    caplog.set_level(logging.WARNING, logger="publicpapers")
    data, error = _stored_corpus_xml(Missing(), Settings())
    assert data == b""
    assert error == "FileNotFoundError"
    assert "question_pool xml_read_failed error=FileNotFoundError" in caplog.text


def test_instruction_text_is_never_a_passage(client, caplog):
    prose = "Results. " + ("The treated group improved after adjustment for age and site. " * 8)
    instructions = unit_instructions(
        claim="The fitted model uses 12 free parameters in the training configuration.",
        host="github",
        url="https://github.com/author/model",
        version="a" * 40,
    )
    assert select_question_passage([("code_consistency", instructions), ("statistic", prose)]) is not None
    assert "Do not run" not in (select_question_passage([("code_consistency", instructions)]) or "")
    assert select_question_passage([("statistic", instructions)]) is None
    assert passage_is_acceptable(instructions) is False
    add_paper(client, doi="10.9/instr", field="biology", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/instr"))
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="question_extraction",
                position=3,
                text=question_item_text(instructions),
                is_hidden_test=False,
            )
        )
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        assert retire_reference_question_items(session) == 1
        session.commit()
        assert "retired_instruction_question_items count=1" in caplog.text
        stored = session.scalar(select(Item).where(Item.kind == "question_extraction"))
        assert stored.retired_at is not None
        assert retire_reference_question_items(session) == 0
    finally:
        session.close()


def test_captions_preamble_and_claims():
    assert select_question_passage(
        [("statistic", "Extended Data Table 1. The fitted value is 12 for the configuration.")]
    ) is None
    assert select_question_passage(
        [("statistic", "( d ) Correlation of the fitted parameter 12 with the model output.")]
    ) is None
    assert claim_is_usable("Figure 15 Results from a post-course survey of 80 participants.") is False
    assert claim_is_usable("Extended Data Table 1 lists the 12 fitted parameters of the model.") is False
    assert claim_is_usable("(a) The fitted model uses 12 parameters in the training configuration.") is False
    assert claim_is_usable(
        "Participants provided consent and ethics approval covered the 12 fitted parameters of the model."
    ) is False
    assert claim_is_usable(
        "The fitted model uses 12 free parameters in the training configuration for the full participant sample."
    ) is True
    preamble = (
        r"\documentclass{article} \usepackage{amsmath,wasysym,amsfonts} "
        r"minimal amsmath wasysym amsfonts amssymb document"
    )
    assert select_question_passage([("statistic", preamble)]) is None
    from publicpapers.discovery import snap_to_sentences

    fragment = "improved after adjustment. " + (
        "The treated group improved after adjustment for age and site. " * 6
    )
    chosen = select_question_passage([("statistic", "Results. " + fragment)])
    assert chosen is not None
    assert not chosen[0].islower()
    assert chosen.endswith(".")
    assert not chosen.lower().startswith("improved after")


def test_a_mid_sentence_passage_is_aligned_or_skipped(client):
    """A question passage starts at a sentence. A fragment that cannot is skipped."""
    from publicpapers.discovery import (
        passage_from_item,
        passage_is_acceptable,
        passage_starts_at_sentence,
        question_item_text,
        retire_reference_question_items,
        select_question_passage,
    )
    from publicpapers.models import Paper

    sentence = (
        "The treated group improved after adjustment for age and site in the primary analysis. "
        "The control group did not show the same change over the follow-up window of the trial. "
    )
    good = sentence * 3
    assert passage_is_acceptable(good) is True
    broken = good[0].lower() + good[1:]
    assert passage_starts_at_sentence(broken) is False
    chosen = select_question_passage([("statistic", "Results. " + broken)])
    assert chosen is not None
    assert passage_starts_at_sentence(chosen) is True
    assert chosen.startswith("The control")
    nowhere = broken.replace("The ", "the ")
    assert select_question_passage([("statistic", nowhere)]) is None
    assert passage_is_acceptable(nowhere) is False

    add_paper(client, doi="10.9/mid-sentence", field="biology", texts=[("statistic", "A short note.")])
    add_paper(client, doi="10.9/mid-sentence-skip", field="biology", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/mid-sentence"))
        other = session.scalar(select(Paper).where(Paper.doi == "10.9/mid-sentence-skip"))
        aligned_id = new_id()
        skipped_id = new_id()
        session.add(
            Item(
                id=aligned_id,
                paper_id=paper.id,
                kind="question_extraction",
                position=4,
                text=question_item_text(broken),
                is_hidden_test=False,
            )
        )
        session.add(
            Item(
                id=skipped_id,
                paper_id=other.id,
                kind="question_extraction",
                position=4,
                text=question_item_text(nowhere),
                is_hidden_test=False,
            )
        )
        session.commit()
        retired = retire_reference_question_items(session)
        session.commit()
        aligned = session.get(Item, aligned_id)
        skipped = session.get(Item, skipped_id)
        assert aligned.retired_at is None
        assert passage_starts_at_sentence(passage_from_item(aligned.text)) is True
        assert passage_from_item(aligned.text).startswith("The control")
        assert skipped.retired_at is not None
        assert retired >= 1
    finally:
        session.close()


def test_a_passage_does_not_stitch_disjoint_snippets():
    anxiety = (
        "Results. The Beck Anxiety Inventory factor analysis used 12 items and a two-factor solution. "
        "The confirmatory fit for the anxiety scale was acceptable in the student sample of 240 participants. "
        "The second factor explained a smaller share of the variance after the rotation was applied. "
    )
    treatment = (
        "The ordinal logistic regression of the intravenous treatment used 8 ordered outcomes. "
        "The treatment coefficient was estimated with a proportional-odds model in the trial cohort. "
        "The confidence interval for the treatment effect excluded the null after adjustment for site. "
    )
    anxiety = (anxiety * 3).strip()
    treatment = (treatment * 3).strip()
    chosen = select_question_passage([("statistic", anxiety), ("statistic", treatment)])
    assert chosen is not None
    assert ("Beck" in chosen) != ("intravenous" in chosen)
    same_item = anxiety + "\n\n" + treatment
    from_one = select_question_passage([("statistic", same_item)])
    assert from_one is not None
    assert ("Beck" in from_one) != ("intravenous" in from_one)


def test_a_stitched_question_passage_is_retired(client, caplog):
    import logging

    from publicpapers.discovery import passage_from_item, question_item_text, retire_reference_question_items
    from publicpapers.models import Paper

    anxiety = (
        "Results. The Beck Anxiety Inventory factor analysis used 12 items and a two-factor solution. "
        "The confirmatory fit for the anxiety scale was acceptable in the student sample of 240 participants. "
    ) * 3
    treatment = (
        "The ordinal logistic regression of the intravenous treatment used 8 ordered outcomes. "
        "The treatment coefficient was estimated with a proportional-odds model in the trial cohort. "
    ) * 3
    add_paper(
        client,
        doi="10.9/stitched",
        field="biology",
        texts=[("statistic", anxiety), ("statistic", treatment)],
    )
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/stitched"))
        stitched = question_item_text(anxiety.strip() + " " + treatment.strip())
        item = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=8,
            text=stitched,
            is_hidden_test=False,
        )
        session.add(item)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        assert retire_reference_question_items(session) >= 1
        session.commit()
        assert session.get(Item, item.id).retired_at is not None
        assert "retired_stitched_question_items count=1" in caplog.text
        caplog.clear()
        assert retire_reference_question_items(session) == 0
        assert "retired_stitched_question_items count=0" in caplog.text
        open_rows = list(
            session.scalars(
                select(Item).where(
                    Item.paper_id == paper.id,
                    Item.kind == "question_extraction",
                    Item.retired_at.is_(None),
                )
            )
        )
        for row in open_rows:
            passage = passage_from_item(row.text)
            assert ("Beck" in passage) != ("intravenous" in passage)
    finally:
        session.close()


def test_a_passage_does_not_start_with_a_section_label():
    body = "The treated group improved after adjustment for age and site. " * 8
    introduced = select_question_passage([("statistic", "Introduction " + body)])
    assert introduced is not None
    assert not introduced.lower().startswith("introduction")
    assert introduced.startswith("The treated")
    highlights = select_question_passage(
        [("statistic", "Highlights What are the main findings? " + body)]
    )
    assert highlights is not None
    assert not highlights.lower().startswith("highlight")
    assert not highlights.lower().startswith("what are the main")
    showed = select_question_passage([("statistic", "Results showed " + body)])
    assert showed is not None
    assert showed.lower().startswith("results showed")


def test_real_utf8_is_not_rewritten_and_mojibake_still_is():
    intact = (
        "Nguy\u1ec5n V\u0103n D\u00e2n",
        "Tr\u1ea7n Th\u1ecb V\u00e2n",
        "M\u00e2ncare \u0219i p\u00e2ine, Rom\u00e2nia",
        "ch\u00e2teau",
        "p\u00e2ncreas",
        "\u201cquoted\u201d",
        "\u03bb\u03cc\u03b3\u03bf\u03c2",
        "\u8bba\u6587\u6458\u8981",
    )
    for sample in intact:
        assert repair_text(sample).encode("utf-8") == sample.encode("utf-8")
        assert repair_text(repair_text(sample)) == sample
    passage = (
        "Results. The cohort included "
        + " ".join(intact)
        + ". "
        + ("The treated group improved after adjustment for age and site. " * 8)
    )
    chosen = select_question_passage([("statistic", passage)])
    assert chosen is not None
    for sample in intact:
        assert sample in chosen
    children = "children\u00e2\u20ac\u2122s"
    human = "human\u00e2\u20ac\u201cmachine"
    brand = "W&B\u00e2\u20ac\u2122s"
    gamma = "\u00ce\u00b3"
    assert repair_text(children) == "children\u2019s"
    assert repair_text(human) == "human\u2013machine"
    assert repair_text(brand) == "W&B\u2019s"
    assert repair_text(gamma) == "\u03b3"
    assert repair_text(repair_text(children)) == "children\u2019s"


def test_markup_claims_are_plain_and_a_model_mention_is_not_checkable(client):
    from datetime import datetime, timezone

    from publicpapers.checks.code_links import jats_to_plain, plain_unit_text
    from publicpapers.discovery import repair_garbled_units
    from publicpapers.service import assignment_payload

    markup = (
        '</label><caption><xref rid="b1">The fitted model uses 12 free parameters '
        "in the training configuration for the full participant sample.</xref>"
    )
    stored = unit_instructions(
        claim=markup,
        host="github",
        url="https://github.com/author/model",
        version="a" * 40,
    )
    assert "<" not in stored
    assert "xref" not in stored
    assert "fitted model" in stored
    assert jats_to_plain(markup) == jats_to_plain(jats_to_plain(markup))
    dirty = stored.replace(
        "The fitted model uses 12 free parameters in the training configuration for the full participant sample.",
        markup,
    )
    shown = plain_unit_text(dirty)
    assert "<" not in shown
    assert plain_unit_text(shown) == shown
    payload = assignment_payload(
        type("Lease", (), {"id": "lease", "expires_at": datetime.now(timezone.utc)})(),
        type("Item", (), {"id": "item", "kind": "code_consistency", "text": dirty, "paper_id": "paper"})(),
        type("Paper", (), {"public": True, "field": "biology", "year": 2020})(),
    )
    assert "<" not in payload["item"]["text"]
    assert "xref" not in payload["item"]["text"]
    si = (
        "Additional model definitions and the remaining notation for this analysis are in the SI."
    )
    numbered = (
        "Additional model definitions numbered 12 are described in the supplement for this analysis."
    )
    assert claim_is_usable(si) is False
    assert claim_is_usable(numbered) is False
    assert claim_is_usable(
        "The fitted model uses 12 free parameters in the training configuration for the full participant sample."
    ) is True
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        add_paper(client, doi="10.9/markup-claim", field="biology", texts=[("statistic", "A short note.")])
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/markup-claim"))
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="code_consistency",
                position=4,
                text=dirty,
                is_hidden_test=False,
            )
        )
        session.commit()
        from publicpapers.checks.code_links import retire_unusable_code_units

        retire_unusable_code_units(session)
        session.commit()
        row = session.scalar(select(Item).where(Item.kind == "code_consistency"))
        assert "<" not in row.text
        assert row.retired_at is None
        again = row.text
        retire_unusable_code_units(session)
        session.commit()
        assert session.scalar(select(Item).where(Item.kind == "code_consistency")).text == again

        garbled = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="question_extraction",
            position=5,
            text="Passage: " + children_text(),
            is_hidden_test=False,
        )
        session.add(garbled)
        session.commit()

        def blocked(active):
            return False

        import publicpapers.discovery as discovery

        original = discovery._retire_question_lock
        discovery._retire_question_lock = blocked
        try:
            repaired, retired = repair_garbled_units(session)
        finally:
            discovery._retire_question_lock = original
        assert repaired == 0
        assert retired == 0
        assert "\u00e2" in session.get(Item, garbled.id).text
        repaired, retired = repair_garbled_units(session)
        assert repaired == 1
        assert "\u2019" in session.get(Item, garbled.id).text
    finally:
        session.close()


def children_text():
    return "The children\u00e2\u20ac\u2122s cohort had 12 participants after the move from the first site."


def test_mojibake_is_repaired_and_item_status_is_public(client):
    assert "â" not in repair_text("childrenâ€™s")
    assert repair_text("childrenâ€™s").startswith("children")
    assert "â" not in repair_text("humanâ€“machine")
    assert "â" not in repair_text("W&Bâ€™s")
    assert repair_text("Î³") == "γ"
    assert repair_text(repair_text("childrenâ€™s")) == repair_text("childrenâ€™s")
    add_paper(
        client,
        doi="10.9/chateau",
        field="biology",
        texts=[("question_extraction", "Passage: The château housed 12 samples after the move.")],
    )
    session = client.app.state.Session()
    try:
        from publicpapers.discovery import repair_garbled_units

        repaired, retired = repair_garbled_units(session)
        assert repaired == 0
        assert retired == 0
    finally:
        session.close()
    item_id = add_paper(
        client,
        doi="10.9/status-item",
        field="biology",
        texts=[("statistic", "The mean was 5.20 (N = 10).")],
    )[0]
    make_user(client, "status-reader")
    body = client.get(f"/api/items/{item_id}", headers=auth("status-reader")).json()
    assert body["status"] == "open"
    assert "text" not in body
    session = client.app.state.Session()
    try:
        from publicpapers.service import utcnow

        item = session.get(Item, item_id)
        item.retired_at = utcnow()
        session.commit()
    finally:
        session.close()
    again = client.get(f"/api/items/{item_id}", headers=auth("status-reader")).json()
    assert again["status"] == "retired"


def test_flattened_math_code_claim_is_retired(client):
    """The live claim lost its subscripts and left a broken exponent."""
    from publicpapers.checks.code_links import claim_is_usable, retire_unusable_code_units

    stored = (
        "Global fit was applied for k\u2090, k d , R max , and tc parameters "
        "with default initial values 10e5, 10\u2013e, Y max , 10e8 initial values."
    )
    assert claim_is_usable(stored) is False
    derivative = (
        "The fitted model uses 12 parameters and the growth rate for function diversity "
        "( d D / d t ) is reported for the training configuration of the full sample."
    )
    equation = (
        "The fitted model uses 12 parameters when joining an existing function with k individuals, "
        "q k , is [2] q k = k in the training configuration of the full sample."
    )
    assert claim_is_usable(derivative) is True
    assert claim_is_usable(equation) is True
    assert claim_is_usable(
        "The fitted model uses 12 free parameters and a 10-fold split in the training configuration."
    )
    assert claim_is_usable(
        "The fitted model uses 12 free parameters and initial value 10e5 in the training configuration."
    )
    add_paper(client, doi="10.9/flat-math", field="math", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/flat-math"))
        item = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=4,
            text=unit_instructions(
                claim=stored,
                host="github",
                url="https://github.com/example/fit",
                version="abc123",
            ),
            is_hidden_test=False,
        )
        session.add(item)
        session.commit()
        retire_unusable_code_units(session)
        session.commit()
        assert session.get(Item, item.id).retired_at is not None
    finally:
        session.close()


def test_startup_repairs_or_retires_a_mojibake_code_claim(client):
    """The live claim still has kâ‚ and 10â€e. Startup scans stored code units."""
    from publicpapers.checks.code_links import retire_unusable_code_units
    from publicpapers.textrepair import still_garbled

    repaired_claim = (
        "The fitted model sets k\u00e2\u201a\u201a to 12 and the scale 10\u00e2\u20ace3 "
        "parameters in the training configuration for the full participant sample."
    )
    broken_claim = (
        "The fitted model sets k\u00e2\u201a to 12 and keeps the broken sequence "
        "in the training configuration for the full participant sample."
    )
    assert "\u2082" in repair_text(repaired_claim)
    assert still_garbled(repair_text(broken_claim)) is True
    add_paper(client, doi="10.9/live-mojibake", field="math", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/live-mojibake"))
        whole = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=4,
            text=unit_instructions(
                claim=repaired_claim,
                host="github",
                url="https://github.com/example/study",
                version="abc123",
            ),
            is_hidden_test=False,
        )
        broken = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=5,
            text=unit_instructions(
                claim=broken_claim,
                host="github",
                url="https://github.com/example/study",
                version="abc123",
            ),
            is_hidden_test=False,
        )
        session.add_all([whole, broken])
        session.commit()
        retire_unusable_code_units(session)
        session.commit()
        kept = session.get(Item, whole.id)
        assert kept.retired_at is None
        assert "\u2082" in kept.text
        assert "\u00e2\u201a" not in kept.text
        assert session.get(Item, broken.id).retired_at is not None
    finally:
        session.close()
